"""clause_diff(): two issuers' rules for one product, clause by clause; and the offline script on top of it."""

import csv
import importlib.util
from pathlib import Path

import pytest

from dishari.clauses import AROGYA_SANJEEVANI, CATALOGS, clause_diff, product_of

ROOT = Path(__file__).resolve().parents[1]

AGE = "All the persons proposed for this Insurance should be between the age of 18 years and 65 years."
SPOUSE = "Policy can be availed for Self and the following family members legally wedded spouse."
CHILD = "dependent children aged 3 months to 25 years"
IN_LAWS = "Parents and Parents- in -law."
BEYOND_65 = "The persons beyond 65 years can continue their insurance provided they are insured without any break."
BARIATRIC = "The member has to be 18 years of age or older and"
MARS = "Must be a resident of Mars."


def review(source, label="review"):
    return {"needs_human_review": label, "source": source}


def envelope(*leaves):
    return {"rule": {"any": list(leaves)}}


# Side A: age as a field leaf, spouse, a child clause B leaves out, and an untagged leaf. A's rule
# has no in-laws clause but A's text states it (class c, side a).
RULE_A = envelope(
    {"field": "age", "op": "between", "value": [18, 65], "source": AGE},
    review(SPOUSE), review(CHILD), review(MARS),
)
TEXT_A = f"{AGE} {SPOUSE} {CHILD}. {MARS} Parents and parents-in-law may also be covered."
# Side B: age as review (class a), the same spouse leaf (agreed), in-laws, beyond-65 (absent from
# A's text: class b, side a) and a bariatric treatment condition as an entry condition (class d).
RULE_B = envelope(
    review(AGE), review(SPOUSE), review(IN_LAWS), review(BEYOND_65),
    {"not": {"field": "age", "op": "gte", "value": 18, "source": BARIATRIC}},
)
TEXT_B = f"{AGE} {SPOUSE} {IN_LAWS} {BEYOND_65} {BARIATRIC}"


def by_clause(result):
    return {(row["clause"], row["class"], row["side"]): row for row in result["differences"]}


def test_each_class_and_agreed_appear_once():
    result = clause_diff(RULE_A, TEXT_A, RULE_B, TEXT_B, AROGYA_SANJEEVANI)

    assert [(a["clause"], a["encoding"]) for a in result["agreed"]] == [("spouse", "review")]
    rows = by_clause(result)
    assert set(rows) == {
        ("proposer_age_18_65", "a", None),
        ("child_3m_25", "b", "b"),
        ("parents_in_law", "c", "a"),
        ("continue_beyond_65", "b", "a"),
        ("bariatric_surgery", "d", "b"),
    }
    age = rows["proposer_age_18_65", "a", None]
    assert (age["encoding_a"], age["encoding_b"]) == ("age between [18, 65]", "review")
    assert age["class_name"] == "compiler inconsistency"
    # Catalog order, so the output is stable.
    assert [row["clause"] for row in result["differences"]] == [
        "proposer_age_18_65", "child_3m_25", "parents_in_law", "continue_beyond_65", "bariatric_surgery"]


def test_a_clause_missing_on_side_a_is_reported():
    """The N-way script never reports an absence on its reference; the pairwise diff checks both sides."""
    rows = by_clause(clause_diff(RULE_A, TEXT_A, RULE_B, TEXT_B, AROGYA_SANJEEVANI))

    missed = rows["parents_in_law", "c", "a"]
    assert missed["encoding_a"] is None and missed["encoding_b"] == "review"
    assert "parents-in-law" in missed["sentence_a"]  # quoted from A's own text
    assert missed["class_name"] == "missed condition"
    wording = rows["continue_beyond_65", "b", "a"]
    assert (wording["encoding_a"], wording["sentence_a"]) == (None, None)
    assert wording["note"] == "Side a's source text has no matching wording."


def test_coverage_clause_gives_one_d_row_per_side_that_encodes_it():
    rows = by_clause(clause_diff(RULE_A, TEXT_A, RULE_B, TEXT_B, AROGYA_SANJEEVANI))
    scope = rows["bariatric_surgery", "d", "b"]
    assert scope["encoding_b"] == "NOT age gte 18"
    assert scope["note"].startswith("Bariatric-surgery treatment condition")

    # Leaving it out on both sides is correct: no row.
    without = clause_diff(RULE_A, TEXT_A, RULE_A, TEXT_A, AROGYA_SANJEEVANI)
    assert [row for row in without["differences"] if row["clause"] == "bariatric_surgery"] == []
    both = clause_diff(RULE_B, TEXT_B, RULE_B, TEXT_B, AROGYA_SANJEEVANI)
    assert [(r["class"], r["side"]) for r in both["differences"]] == [("d", "a"), ("d", "b")]


def test_review_leaves_match_through_pdf_noise():
    noisy = envelope(
        review("Policy can be availed by persons between the age of 18 years and 65years, as Proposer."),
        review("If the child above 18 years of age is �nancially independent, he or she shall be ineligible."),
        review("Dependent Children between the age 3months to 25 years."),
    )
    result = clause_diff(noisy, "", noisy, "", AROGYA_SANJEEVANI)
    assert [a["clause"] for a in result["agreed"]] == [
        "proposer_age_18_65", "child_3m_25", "independent_child_ineligible"]
    assert result["untagged"] == [] and result["differences"] == []


def test_untagged_leaves_and_merged_clauses_are_reported():
    result = clause_diff(RULE_A, TEXT_A, RULE_B, TEXT_B, AROGYA_SANJEEVANI)
    assert result["untagged"] == [{"side": "a", "encoding": "review", "sentence": MARS}]

    both = f"{SPOUSE} {IN_LAWS}"
    merged = clause_diff(envelope(review(SPOUSE)), "", envelope({"not": review(both)}), "", AROGYA_SANJEEVANI)
    spouse = by_clause(merged)["spouse", "a", None]
    assert spouse["note"] == "Side b encodes this in one leaf together with: parents_in_law."


def test_swapping_sides_only_swaps_the_labels():
    forward = clause_diff(RULE_A, TEXT_A, RULE_B, TEXT_B, AROGYA_SANJEEVANI)
    backward = clause_diff(RULE_B, TEXT_B, RULE_A, TEXT_A, AROGYA_SANJEEVANI)

    def swapped(row):
        """The row as side A would have reported it. Notes name a side in prose, so they are left out."""
        out = {key: value for key, value in row.items() if key != "note"}
        for key in ("encoding", "sentence"):
            if f"{key}_a" in row:
                out[f"{key}_a"], out[f"{key}_b"] = row[f"{key}_b"], row[f"{key}_a"]
        if "side" in row:
            out["side"] = {"a": "b", "b": "a", None: None}[row["side"]]
        return out

    without_note = lambda row: {k: v for k, v in row.items() if k != "note"}  # noqa: E731
    key = lambda row: (row["clause"], row.get("class", ""), str(row.get("side")))  # noqa: E731
    assert (sorted(map(swapped, backward["differences"]), key=key)
            == sorted(map(without_note, forward["differences"]), key=key))
    assert list(map(swapped, backward["agreed"])) == forward["agreed"]
    assert sorted(map(swapped, backward["untagged"]), key=str) == sorted(forward["untagged"], key=str)
    assert clause_diff(RULE_A, TEXT_A, RULE_B, TEXT_B, AROGYA_SANJEEVANI) == forward  # deterministic


def test_product_comes_from_the_source_index():
    assert product_of("ins-03") == product_of("ins-08") == "arogya_sanjeevani"
    assert product_of("js-07") == product_of("js-08") == "pm_svanidhi"
    assert "pm_svanidhi" not in CATALOGS
    assert [product_of(sid) for sid in ("INS-03", "no-such-source", "", None)] == [None] * 4


# ---- scripts/cross_issuer.py ------------------------------------------------------------

VERIFIER_COLUMNS = ("verifier_coverage_fails_on_clause", "verifier_detail")


def test_script_still_writes_the_committed_csv(tmp_path, monkeypatch):
    """Everything the script derives from the rules matches results/cross_issuer.csv. The verifier
    columns are left out (stubbed here), so a verifier change does not fail this test; a rule
    change without a re-run does."""
    spec = importlib.util.spec_from_file_location("cross_issuer_script", ROOT / "scripts" / "cross_issuer.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setattr(script, "OUT", tmp_path / "cross_issuer.csv")
    monkeypatch.setattr(script, "verify", lambda envelope, text: {
        "checks": [{"check": "coverage", "passed": True, "detail": ""}]})

    insurers, _ = script.analyse(script.load_rows())
    agreed, diffs, _, _ = script.compare(insurers)
    script.write_csv(agreed, diffs, script.polarity_check(insurers), insurers)

    def table(path):
        with path.open(encoding="utf-8", newline="") as f:
            return [{k: v for k, v in row.items() if k not in VERIFIER_COLUMNS} for row in csv.DictReader(f)]

    assert table(tmp_path / "cross_issuer.csv") == table(ROOT / "results" / "cross_issuer.csv")


@pytest.mark.parametrize("source_id", ["INS-03", "INS-08"])
def test_api_diff_agrees_with_the_script_on_real_rules(source_id):
    """Pairwise against INS-03 (the script's reference for proposer age): INS-08 omits the age
    clause and its text does not state it, which is the CSV's class b row."""
    import json
    rule = lambda sid: json.loads((ROOT / "rules" / f"{sid}.json").read_text(encoding="utf-8"))  # noqa: E731
    text = lambda sid: (ROOT / "sources" / "text" / f"{sid}.txt").read_text(encoding="utf-8")  # noqa: E731
    result = clause_diff(rule("INS-03"), text("INS-03"), rule(source_id), text(source_id), AROGYA_SANJEEVANI)
    age = [row for row in result["differences"] if row["clause"] == "proposer_age_18_65"]
    if source_id == "INS-03":
        assert result["differences"] == [] and age == []
    else:
        assert [(r["class"], r["side"], r["encoding_a"]) for r in age] == [("b", "b", "age between [18, 65]")]
