"""Cross-insurer comparison of compiled Arogya Sanjeevani rules.

Run from the repository root:

    python scripts/cross_issuer.py

Selects every sources/index.csv row whose title mentions "Arogya Sanjeevani"
and that has a compiled rules/<source_id>.json. Each rule is flattened into
leaf conditions: (field, op, value) for machine-checkable leaves, or a
"review" marker for needs_human_review leaves, plus whether the leaf sits
under an odd number of `not` wrappers.

Leaves are matched across insurers by clause: each leaf's source sentence is
tagged with the CLAUSES patterns below. The same patterns are searched in
each insurer's own sources/text/<id>.txt (whitespace-collapsed, NFKC) to tell
whether an insurer's wording states a clause its rule left out.

Entry-eligibility clauses:
  agreed  every insurer's rule has it, with the identical encoding.
  Otherwise each insurer whose encoding differs from the reference (the most
  common encoding among rules that have the clause) gets one difference row:
    a  compiler inconsistency: both rules encode the clause, encodings differ
    b  genuine wording difference: the other insurer's text does not state it
    c  missed condition: the other insurer's text states it, its rule omits it

Coverage/treatment clauses (scope "coverage"), e.g. bariatric surgery:
    d  scope error: one row per rule that compiled the clause as an entry
       condition. Rules that leave it out are correct and get no row.

Two further sections:
  polarity_check  for the financially-independent-child clause, each rule
                  that encodes it: its sentence, encoding, and whether
                  dishari.verify_backup.verify fails coverage on that sentence.
  document        each insurer's document type and version/date from the index.

Writes results/cross_issuer.csv (one table, a `section` column tells the
row kinds apart) and prints a summary.
"""

import csv
import json
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dishari.verify_backup import verify  # noqa: E402

INDEX = ROOT / "sources" / "index.csv"
RULES = ROOT / "rules"
TEXTS = ROOT / "sources" / "text"
OUT = ROOT / "results" / "cross_issuer.csv"

TITLE_PATTERN = re.compile(r"arogya\s+sanjeevani", re.IGNORECASE)

ELIGIBILITY, COVERAGE = "eligibility", "coverage"
POLARITY_CLAUSE = "independent_child_ineligible"

# clause id -> (label, pattern, scope, note). One pattern serves both the rule
# leaf's source sentence and the insurer's full text. The patterns tolerate
# the PDF-extraction noise seen in these texts ("65years", "3months",
# "financially in dependent", a dropped "fi" ligature, "Parents- in -law").
CLAUSES = {
    "proposer_age_18_65": (
        "Proposer / insured person aged 18-65",
        r"\b18\b(?: years)? (?:and|to) 65", ELIGIBILITY, "",
    ),
    "child_3m_25": (
        "Dependent children 3 months to 25 years",
        r"\b3 ?months? (?:to|-|–) ?25\b", ELIGIBILITY, "",
    ),
    "child_3m_18_with_parent": (
        "Children 3 months-18 years covered if a parent is covered",
        r"\b3 months and 18 years\b", ELIGIBILITY, "",
    ),
    "child_18_25_dependent": (
        "Children 18-25 covered if financially dependent and a parent is covered",
        r"\b18 years to 25 years\b", ELIGIBILITY, "",
    ),
    POLARITY_CLAUSE: (
        "Financially independent child above 18 ineligible at renewal",
        r"child above 18 years of age is \W?\w{0,2}nancially", ELIGIBILITY,
        "Polarity: the wording is an ineligibility, so NOT review is the faithful encoding; a bare review "
        "leaf in an any-branch reads it as a route to eligibility. The reference is the majority, not the correct one.",
    ),
    "spouse": (
        "Legally wedded spouse may be covered",
        r"wedded spouse|\byour spouse\b|\b\d+ spouse\b", ELIGIBILITY, "",
    ),
    "parents_in_law": (
        "Parents and parents-in-law may be covered",
        r"parents\s*-?\s*in\s*-?\s*law", ELIGIBILITY, "",
    ),
    "older_proposer_family_only": (
        "Proposer above 65 may buy for family without covering self",
        r"higher age can obtain", ELIGIBILITY, "",
    ),
    "upper_age_exemption": (
        "Upper age limit waived for mentally challenged children / unmarried daughters",
        r"upper age limit will not apply", ELIGIBILITY, "",
    ),
    "continue_beyond_65": (
        "Persons beyond 65 may continue if insured without break",
        r"beyond 65 years can continue", ELIGIBILITY, "",
    ),
    "bariatric_surgery": (
        "Bariatric surgery: member 18 or older; BMI >= 40, or >= 35 with comorbidities",
        r"member has to be 18 years|body mass index", COVERAGE,
        "Bariatric-surgery treatment condition compiled as an entry condition.",
    ),
}
COMPILED = {cid: re.compile(spec[1], re.IGNORECASE) for cid, spec in CLAUSES.items()}

CLASS_NAMES = {
    "a": "compiler inconsistency",
    "b": "genuine wording difference",
    "c": "missed condition",
    "d": "scope error",
}

DOC_KIND_NAMES = {
    "policy_wording": "policy wording",
    "prospectus": "prospectus",
    "product_page": "product page",
    "cis": "CIS",
}
UIN_PATTERN = re.compile(r"\bUIN[:\s]+([A-Z0-9]+)")


def normalise(text):
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text or "")).strip()


def load_rows():
    with INDEX.open(encoding="utf-8", newline="") as f:
        rows = [r for r in csv.DictReader(f) if TITLE_PATTERN.search(r["title"])]
    return [r for r in rows if (RULES / f"{r['source_id']}.json").exists()]


def flatten(node, negated=False):
    """Yield (leaf, negated) for every condition leaf in a rule tree."""
    if isinstance(node, list):
        for child in node:
            yield from flatten(child, negated)
    elif isinstance(node, dict):
        if "not" in node:
            yield from flatten(node["not"], not negated)
        elif "all" in node or "any" in node:
            yield from flatten(node.get("all", node.get("any")), negated)
        else:
            yield node, negated


def encode(leaf, negated):
    if "field" in leaf:
        body = f"{leaf['field']} {leaf.get('op')} {json.dumps(leaf.get('value'))}"
    else:
        body = "review"
    return f"NOT {body}" if negated else body


def tag(sentence):
    text = normalise(sentence)
    return [cid for cid, pattern in COMPILED.items() if pattern.search(text)]


def evidence(text, clause_id):
    """Return the sentence-ish window around the clause in an insurer's text."""
    m = COMPILED[clause_id].search(text)
    if not m:
        return None
    start = text.rfind(". ", max(0, m.start() - 220), m.start())
    start = start + 2 if start >= 0 else max(0, m.start() - 120)
    end = text.find(". ", m.end(), m.end() + 260)
    end = end + 1 if end >= 0 else min(len(text), m.end() + 160)
    return text[start:end].strip()


def version_of(row):
    parts = []
    uin = UIN_PATTERN.search(row["doc_date_text"])
    if uin:
        parts.append(f"UIN {uin.group(1)}")
    if row["doc_valid_from"]:
        parts.append(f"effective {row['doc_valid_from']}")
    dated = re.search(r"updated (\d{2}-\d{2}-\d{4})", row["doc_date_text"])
    if dated:
        parts.append(f"updated {dated.group(1)}")
    return "; ".join(parts) or row["doc_date_text"]


def analyse(rows):
    insurers, unmatched = [], []
    for row in rows:
        sid = row["source_id"]
        envelope = json.loads((RULES / f"{sid}.json").read_text(encoding="utf-8"))
        text_path = TEXTS / f"{sid}.txt"
        raw_text = text_path.read_text(encoding="utf-8") if text_path.exists() else ""
        clauses = {}  # clause id -> list of (encoding, source sentence, other clause ids in same leaf)
        for leaf, negated in flatten(envelope.get("rule")):
            sentence = normalise(leaf.get("source", ""))
            ids = tag(sentence)
            if not ids:
                unmatched.append((sid, encode(leaf, negated), sentence))
            for cid in ids:
                clauses.setdefault(cid, []).append(
                    (encode(leaf, negated), sentence, [c for c in ids if c != cid]))
        insurers.append({
            "id": sid, "issuer": row["issuer"], "doc_kind": row["doc_kind"],
            "doc_type": DOC_KIND_NAMES.get(row["doc_kind"], row["doc_kind"]),
            "doc_title": row["title"], "version": version_of(row),
            "envelope": envelope, "raw_text": raw_text, "text": normalise(raw_text),
            "clauses": clauses,
        })
    return insurers, unmatched


def encoding_of(entries):
    return " | ".join(sorted({e for e, _, _ in entries}))


def compare(insurers):
    agreed, diffs, coverage, correct_omissions = [], [], [], []
    for cid, (label, _, scope, clause_note) in CLAUSES.items():
        have = [ins for ins in insurers if cid in ins["clauses"]]
        enc = {ins["id"]: encoding_of(ins["clauses"][cid]) for ins in have}
        counts = Counter(enc.values())
        coverage.append((cid, scope, len(have), counts.most_common(1)[0][1] if have else 0))
        if not have:
            continue

        if scope == COVERAGE:
            for ins in have:
                sentences = " / ".join(dict.fromkeys(s for _, s, _ in ins["clauses"][cid]))
                diffs.append(diff_row(cid, label, "d", ins, enc[ins["id"]], sentences,
                                      None, "", "(should not be an entry condition)", clause_note))
            correct_omissions += [(cid, ins["id"]) for ins in insurers if cid not in ins["clauses"]]
            continue

        ref_enc = counts.most_common(1)[0][0]
        ref = next(ins for ins in have if enc[ins["id"]] == ref_enc)
        ref_sentence = ref["clauses"][cid][0][1]
        if len(have) == len(insurers) and len(counts) == 1:
            agreed.append({"clause": cid, "label": label, "encoding": ref_enc,
                           "rule_ids": ";".join(i["id"] for i in insurers), "sentence": ref_sentence})
            continue
        for ins in insurers:
            if ins is ref or enc.get(ins["id"]) == ref_enc:
                continue
            notes = [clause_note] if clause_note else []
            if ins["id"] in enc:
                cls, other_enc = "a", enc[ins["id"]]
                other_sentence = ins["clauses"][cid][0][1]
                merged = sorted({o for _, _, others in ins["clauses"][cid] for o in others})
                if merged:
                    notes.append(f"{ins['id']} encodes this in one leaf together with: {', '.join(merged)}.")
            else:
                other_enc = "(absent from rule)"
                found = evidence(ins["text"], cid)
                if found:
                    cls, other_sentence = "c", found
                    notes.append(f"Sentence taken from {ins['id']} source text; its rule omits it.")
                else:
                    cls, other_sentence = "b", "(not stated in source text)"
                    notes.append(f"{ins['id']} source text ({ins['doc_type']}) has no matching wording.")
            diffs.append(diff_row(cid, label, cls, ref, ref_enc, ref_sentence,
                                  ins, other_enc, other_sentence, " ".join(notes)))
    return agreed, diffs, coverage, correct_omissions


def diff_row(cid, label, cls, ref, ref_enc, ref_sentence, other, other_enc, other_sentence, note):
    return {
        "section": "difference", "clause": cid, "label": label, "class": cls,
        "class_name": CLASS_NAMES[cls],
        "ref_rule": ref["id"], "ref_issuer": ref["issuer"], "ref_encoding": ref_enc,
        "ref_sentence": ref_sentence,
        "other_rule": other["id"] if other else "", "other_issuer": other["issuer"] if other else "",
        "other_encoding": other_enc, "other_sentence": other_sentence, "note": note,
    }


# --- polarity check against the verifier -------------------------------------

_FAILURE_SPLIT = re.compile(r"; (?=no leaf or review node covers|exclusion cited only)")


def why_unmatched(rule_sentence, failing):
    """Explain why a source-text exclusion sentence was not matched by the rule's sentence."""
    body = re.sub(r"^(no leaf or review node covers|exclusion cited only by non-negated leaves): ",
                  "", failing).strip("'\"")
    rule_core = rule_sentence.rstrip(". ")
    reasons = []
    if "ﬁ" in body or "�" in body:
        reasons.append("garbled 'fi' in source text")
    repaired = normalise(body).replace("�", "fi")
    if rule_core in repaired:
        if len(repaired.rstrip(". ")) > len(rule_core):
            reasons.append("text sentence runs on (no full stop after 'renewals')")
    else:
        reasons.append("text interleaved with another column")
    if failing.startswith("exclusion cited only"):
        reasons.append("cited only by non-negated leaves")
    return reasons, body


def polarity_check(insurers):
    rows = []
    for ins in insurers:
        if POLARITY_CLAUSE not in ins["clauses"]:
            continue
        encoding, sentence, _ = ins["clauses"][POLARITY_CLAUSE][0]
        result = verify(ins["envelope"], ins["raw_text"])
        cov = next(c for c in result["checks"] if c["check"] == "coverage")
        failures = [] if cov["passed"] else _FAILURE_SPLIT.split(cov["detail"])
        hits = [f for f in failures if COMPILED[POLARITY_CLAUSE].search(normalise(f))]
        explained = [why_unmatched(sentence, f) for f in hits]
        rows.append({
            "rule": ins["id"], "issuer": ins["issuer"], "encoding": encoding, "sentence": sentence,
            "faithful_polarity": encoding.startswith("NOT"),
            "coverage_passed": cov["passed"], "coverage_failures": len(failures),
            "fails_on_clause": bool(hits), "clause_failures": len(hits),
            "reasons": "; ".join(dict.fromkeys(r for rs, _ in explained for r in rs)),
            "failing_text": " || ".join(b for _, b in explained),
        })
    return rows


# --- output ------------------------------------------------------------------

FIELDS = ["section", "clause", "label", "class", "class_name", "ref_rule", "ref_issuer", "ref_encoding",
          "ref_sentence", "other_rule", "other_issuer", "other_encoding", "other_sentence", "note",
          "doc_type", "doc_version", "verifier_coverage_fails_on_clause", "verifier_detail"]


def write_csv(agreed, diffs, polarity, insurers):
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, restval="")
        writer.writeheader()
        for row in agreed:
            writer.writerow({"section": "agreed", "clause": row["clause"], "label": row["label"],
                             "class": "agreed", "class_name": "agreed core", "ref_rule": row["rule_ids"],
                             "ref_encoding": row["encoding"], "ref_sentence": row["sentence"]})
        writer.writerows(diffs)
        label = CLAUSES[POLARITY_CLAUSE][0]
        for p in polarity:
            writer.writerow({
                "section": "polarity_check", "clause": POLARITY_CLAUSE, "label": label,
                "ref_rule": p["rule"], "ref_issuer": p["issuer"], "ref_encoding": p["encoding"],
                "ref_sentence": p["sentence"],
                "note": "faithful polarity (NOT)" if p["faithful_polarity"] else "wrong polarity (bare review in any-branch)",
                "verifier_coverage_fails_on_clause": "yes" if p["fails_on_clause"] else "no",
                "verifier_detail": (f"coverage passed={p['coverage_passed']}; {p['coverage_failures']} coverage "
                                    f"failures, {p['clause_failures']} on this clause; {p['reasons']}; "
                                    f"failing text: {p['failing_text']}"),
            })
        for ins in insurers:
            writer.writerow({"section": "document", "ref_rule": ins["id"], "ref_issuer": ins["issuer"],
                             "label": ins["doc_title"], "doc_type": ins["doc_type"],
                             "doc_version": ins["version"]})


def clip(text, width):
    return text if len(text) <= width else text[: width - 1] + "…"


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    rows = load_rows()
    insurers, unmatched = analyse(rows)
    agreed, diffs, coverage, correct_omissions = compare(insurers)
    polarity = polarity_check(insurers)
    write_csv(agreed, diffs, polarity, insurers)

    by_class = Counter(d["class"] for d in diffs)
    print(f"Insurers compared: {len(insurers)}  ({', '.join(i['id'] for i in insurers)})")
    print(f"Agreed conditions (in every rule, identical encoding): {len(agreed)}")
    for a in agreed:
        print(f"  - {a['clause']}: {a['encoding']}")
    print(f"Differences: {len(diffs)}")
    for cls in "abcd":
        print(f"  ({cls}) {CLASS_NAMES[cls]}: {by_class.get(cls, 0)}")
    if correct_omissions:
        omitted = ", ".join(sorted({sid for _, sid in correct_omissions}))
        print(f"  Correctly omitted coverage clauses (not counted): {len(correct_omissions)}  ({omitted})")

    print()
    print("Clause coverage (rules with clause / largest group with identical encoding):")
    for cid, scope, n, same in coverage:
        print(f"  {cid:30s} {scope:11s} {n}/{len(insurers)}  same={same}")
    if unmatched:
        print()
        print("Leaves matching no clause pattern (not compared):")
        for sid, enc, sentence in unmatched:
            print(f"  {sid}  {enc}  {clip(sentence, 90)}")

    print()
    print("Documents (from sources/index.csv):")
    for ins in insurers:
        print(f"  {ins['id']:7s} {ins['doc_type']:15s} {ins['version']:40s} {ins['issuer']}")
    kinds = Counter(i["doc_type"] for i in insurers)
    ins03 = next((i for i in insurers if i["id"] == "INS-03"), None)
    if ins03:
        others = sorted({i["doc_type"] for i in insurers if i["id"] != "INS-03"})
        verdict = "different from" if ins03["doc_type"] not in others else "shared with some of"
        print(f"  INS-03 is a {ins03['doc_type']}: {verdict} the others ({', '.join(others)}). "
              f"Types: {dict(kinds)}. No CIS among them.")

    print()
    print(f"Polarity check: '{CLAUSES[POLARITY_CLAUSE][0]}'")
    print(f"  {'rule':7s} {'encoding':11s} {'polarity':9s} {'coverage fails on it':21s} reason")
    for p in polarity:
        print(f"  {p['rule']:7s} {p['encoding']:11s} {'ok' if p['faithful_polarity'] else 'WRONG':9s} "
              f"{('yes (' + str(p['clause_failures']) + ')') if p['fails_on_clause'] else 'no':21s} "
              f"{p['reasons'] or '-'}")
        print(f"          sentence: {p['sentence']}")

    print()
    print("Differences:")
    header = f"{'cls':3} {'clause':28} {'ref':6} {'ref encoding':22} {'other':6} {'other encoding':22}"
    print(header)
    print("-" * len(header))
    for d in diffs:
        print(f"{d['class']:3} {d['clause']:28} {d['ref_rule']:6} {clip(d['ref_encoding'], 22):22} "
              f"{d['other_rule'] or '-':6} {clip(d['other_encoding'], 22):22}")
        print(f"      ref:   {clip(d['ref_sentence'], 110)}")
        print(f"      other: {clip(d['other_sentence'], 110)}")
        if d["note"]:
            print(f"      note:  {clip(d['note'], 110)}")
    print()
    total = len(agreed) + len(diffs) + len(polarity) + len(insurers)
    print(f"Wrote {OUT.relative_to(ROOT)} ({total} rows: {len(diffs)} differences, {len(agreed)} agreed, "
          f"{len(polarity)} polarity_check, {len(insurers)} document)")


if __name__ == "__main__":
    main()
