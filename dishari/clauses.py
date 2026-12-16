"""Clause-level comparison of two issuers' rules for one standard product.

Pure apart from product_of(), which reads sources/index.csv. No database, network, LLM or clock.

Each rule is flattened into leaves: (field, op, value) for machine-checkable leaves, or "review"
for needs_human_review leaves, prefixed "NOT " under an odd number of `not` wrappers. A leaf is
matched to a clause by tagging its source sentence with the product's catalog patterns. The same
patterns are searched in an issuer's own source text to tell whether a clause its rule leaves
out is stated there.

Difference classes:
    a  compiler inconsistency: both rules encode the clause, the encodings differ
    b  genuine wording difference: one rule omits it and that side's text does not state it
    c  missed condition: one rule omits it, but that side's text states it
    d  scope error: a coverage/treatment clause compiled as an entry condition

scripts/cross_issuer.py uses the same catalog and helpers for its N-way offline report.
"""

import csv
import json
import re
import unicodedata
from collections.abc import Iterator
from pathlib import Path

INDEX = Path(__file__).resolve().parent.parent / "sources" / "index.csv"

ELIGIBILITY, COVERAGE = "eligibility", "coverage"
POLARITY_CLAUSE = "independent_child_ineligible"

# clause id -> (label, pattern, scope, note). One pattern serves both the rule leaf's source
# sentence and the issuer's full text. The patterns tolerate the PDF-extraction noise seen in
# these texts ("65years", "3months", "financially in dependent", a dropped "fi" ligature,
# "Parents- in -law").
AROGYA_SANJEEVANI = {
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

# Product (sources/index.csv scheme_key) -> clause catalog.
CATALOGS = {"arogya_sanjeevani": AROGYA_SANJEEVANI}

CLASS_NAMES = {
    "a": "compiler inconsistency",
    "b": "genuine wording difference",
    "c": "missed condition",
    "d": "scope error",
}


def compile_catalog(catalog: dict) -> dict[str, re.Pattern]:
    return {cid: re.compile(spec[1], re.IGNORECASE) for cid, spec in catalog.items()}


def normalise(text: str | None) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text or "")).strip()


def flatten(node: object, negated: bool = False) -> Iterator[tuple[dict, bool]]:
    """Yield (leaf, negated) for every condition leaf in a rule tree, review leaves included."""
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


def encode(leaf: dict, negated: bool) -> str:
    if "field" in leaf:
        body = f"{leaf['field']} {leaf.get('op')} {json.dumps(leaf.get('value'))}"
    else:
        body = "review"
    return f"NOT {body}" if negated else body


def tag(sentence: str, patterns: dict[str, re.Pattern]) -> list[str]:
    text = normalise(sentence)
    return [cid for cid, pattern in patterns.items() if pattern.search(text)]


def evidence(text: str, pattern: re.Pattern) -> str | None:
    """The sentence-ish window around the clause in an issuer's (normalised) text, or None."""
    m = pattern.search(text)
    if not m:
        return None
    start = text.rfind(". ", max(0, m.start() - 220), m.start())
    start = start + 2 if start >= 0 else max(0, m.start() - 120)
    end = text.find(". ", m.end(), m.end() + 260)
    end = end + 1 if end >= 0 else min(len(text), m.end() + 160)
    return text[start:end].strip()


def clauses_of(envelope: dict, patterns: dict[str, re.Pattern]) -> tuple[dict, list[tuple[str, str]]]:
    """({clause id: [(encoding, sentence, other clause ids in the same leaf)]}, [(encoding, sentence)]
    for leaves that match no clause), both in rule order."""
    clauses: dict[str, list] = {}
    untagged = []
    for leaf, negated in flatten(envelope.get("rule")):
        sentence = normalise(leaf.get("source", ""))
        ids = tag(sentence, patterns)
        if not ids:
            untagged.append((encode(leaf, negated), sentence))
        for cid in ids:
            clauses.setdefault(cid, []).append((encode(leaf, negated), sentence, [c for c in ids if c != cid]))
    return clauses, untagged


def encoding_of(entries: list) -> str:
    return " | ".join(sorted({e for e, _, _ in entries}))


def product_of(scheme_id: str, index: Path = INDEX) -> str | None:
    """The product (index scheme_key) of a stored scheme, or None.

    A scheme compiled through the API has the lowercase source_id as its id ("ins-03"), the same
    convention adapters.lookup_source uses. Read here, not via dishari.compiler, so the API never
    loads the compiler's provider dependencies.
    """
    if not isinstance(scheme_id, str) or not scheme_id or scheme_id != scheme_id.lower():
        return None
    source_id = scheme_id.upper()
    with index.open(encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            if row["source_id"] == source_id:
                return row["scheme_key"].strip() or None
    return None


def clause_diff(envelope_a: dict, text_a: str, envelope_b: dict, text_b: str, catalog: dict) -> dict:
    """Compare two issuers' rules clause by clause. Side A is the reference.

    Returns {"agreed", "differences", "untagged"}. Agreed and difference rows follow catalog
    order; a clause with scope coverage gives one class-d row per side that encodes it.

    Difference rows carry "side": for b and c the side whose rule omits the clause, for d the side
    that compiled it as an entry condition, and None for a (both sides encode it).
    """
    patterns = compile_catalog(catalog)
    sides = {"a": (envelope_a, normalise(text_a)), "b": (envelope_b, normalise(text_b))}
    found, untagged = {}, []
    for side, (envelope, _) in sides.items():
        found[side], leftover = clauses_of(envelope, patterns)
        untagged += [{"side": side, "encoding": enc, "sentence": sentence} for enc, sentence in leftover]

    agreed, differences = [], []
    for cid, (label, _, scope, clause_note) in catalog.items():
        enc = {side: encoding_of(found[side][cid]) for side in sides if cid in found[side]}
        if not enc:
            continue
        sentence = {side: found[side][cid][0][1] for side in enc}

        def row(cls, side, note, **override):
            return {
                "clause": cid, "label": label, "class": cls, "class_name": CLASS_NAMES[cls], "side": side,
                "encoding_a": enc.get("a"), "encoding_b": enc.get("b"),
                "sentence_a": sentence.get("a"), "sentence_b": sentence.get("b"),
                "note": " ".join(part for part in (clause_note, note) if part), **override,
            }

        if scope == COVERAGE:
            differences += [row("d", side, "Should not be an entry condition.") for side in enc]
            continue
        if len(enc) == 2:
            if enc["a"] == enc["b"]:
                agreed.append({"clause": cid, "label": label, "encoding": enc["a"],
                               "sentence_a": sentence["a"], "sentence_b": sentence["b"]})
                continue
            merged = [
                f"Side {side} encodes this in one leaf together with: {', '.join(others)}."
                for side in sides
                if (others := sorted({o for _, _, rest in found[side][cid] for o in rest}))
            ]
            differences.append(row("a", None, " ".join(merged)))
            continue
        (absent,) = set(sides) - set(enc)
        stated = evidence(sides[absent][1], patterns[cid])
        if stated:
            differences.append(row("c", absent, f"Sentence taken from side {absent}'s source text; its rule omits it.",
                                   **{f"sentence_{absent}": stated}))
        else:
            differences.append(row("b", absent, f"Side {absent}'s source text has no matching wording."))
    return {"agreed": agreed, "differences": differences, "untagged": untagged}
