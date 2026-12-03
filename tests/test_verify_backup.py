import json
from copy import deepcopy
from pathlib import Path

import pytest

from dishari import db
from dishari.verify_backup import CHECK_ORDER, verify


ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "sources" / "text" / "FIN-04.txt").read_text(encoding="utf-8")
FIN04 = json.loads((ROOT / "rules" / "FIN-04.json").read_text(encoding="utf-8"))
PLANTED = {
    "C1_threshold": "number_grounding",
    "C2_direction": "direction",
    "C3_coverage": "coverage",
    "C4_schema": "schema",
    "C5_sanity": "structural_sanity",
    "C6_inverted": "coverage",
}


def failed(verification):
    return [check["check"] for check in verification["checks"] if not check["passed"]]


def envelope(*leaves):
    return {"rule": {"all": list(leaves)}}


def test_fin04_is_live_and_accepted_by_db():
    result = verify(FIN04, SOURCE)
    assert result["status"] == "live"
    assert result["review_reasons"] == []
    assert [c["check"] for c in result["checks"]] == list(CHECK_ORDER)
    assert set(CHECK_ORDER) == db._CHECKS
    assert all(isinstance(c["detail"], str) and c["detail"] for c in result["checks"])
    assert db._pass_checks(result)


@pytest.mark.parametrize("name, check", PLANTED.items())
def test_each_planted_error_fails_exactly_its_check(name, check):
    rule = json.loads((ROOT / "tests" / "planted" / f"{name}.json").read_text(encoding="utf-8"))
    result = verify(rule, SOURCE)
    assert failed(result) == [check]
    assert result["status"] == "quarantined"
    assert result["review_reasons"] == [check]
    assert not db._pass_checks(result)


def test_whitespace_in_source_is_collapsed():
    squashed = "  ".join(SOURCE.split())
    assert verify(FIN04, squashed.replace(" ", "\n  "))["status"] == "live"


def test_needs_human_review_quarantines_even_when_checks_pass():
    rule = deepcopy(FIN04)
    rule["rule"]["all"].append({"needs_human_review": "No field for bank type.", "source": "x"})
    result = verify(rule, SOURCE)
    assert failed(result) == []
    assert result["status"] == "quarantined"
    assert result["review_reasons"] == ["needs_human_review: No field for bank type."]


def test_document_fields_are_registered():
    text = "Issued within 6 months."
    leaf = {"field": "issued_on.income_certificate", "op": "issued_within", "value": 6, "source": text}
    result = verify(envelope(leaf), text)
    assert failed(result) == []


def test_number_grounding_ignores_digits_inside_other_numbers():
    leaf = {"field": "age", "op": "lte", "value": 45, "source": "Age up to 450."}
    assert failed(verify(envelope(leaf), "Age up to 450.")) == ["number_grounding"]


def test_number_grounding_accepts_indian_comma_grouping():
    text = "Income up to Rs. 2,50,000 per year."
    leaf = {"field": "annual_family_income", "op": "lte", "value": 250000, "source": text}
    assert failed(verify(envelope(leaf), text)) == []


@pytest.mark.parametrize("op, ok", [("lte", True), ("lt", False), ("gte", False)])
def test_direction_requires_inclusive_maximum(op, ok):
    text = "The maximum age is 60 years."
    leaf = {"field": "age", "op": op, "value": 60, "source": text}
    assert failed(verify(envelope(leaf), text)) == ([] if ok else ["direction"])


def test_coverage_accepts_any_leaf_inside_not():
    text = "BPL families are not eligible."
    rule = {"rule": {"not": {"field": "bpl", "op": "is_true", "source": text}}}
    assert failed(verify(rule, text)) == []


@pytest.mark.parametrize("second, ok", [
    ({"op": "lte", "value": 17}, False),
    ({"op": "lt", "value": 18}, False),
    ({"op": "gt", "value": 40}, False),
    ({"op": "lte", "value": 18}, True),
    ({"op": "gte", "value": 30}, True),
])
def test_structural_sanity(second, ok):
    text = "Age 17 18 30 40."
    first = {"field": "age", "op": "between", "value": [18, 40], "source": text}
    result = verify(envelope(first, {"field": "age", "source": text, **second}), text)
    assert failed(result) == ([] if ok else ["structural_sanity"])


def test_structural_sanity_only_compares_within_one_all_list():
    text = "Age 17 18 40."
    rule = {"rule": {"any": [
        {"field": "age", "op": "between", "value": [18, 40], "source": text},
        {"field": "age", "op": "lte", "value": 17, "source": text},
    ]}}
    assert failed(verify(rule, text)) == []


# --- number_grounding: own sentence, Indian formats ---------------------------

def test_number_grounding_requires_the_leafs_own_sentence():
    text = "Age up to 40 years. Income up to Rs. 60,000."
    leaf = {"field": "age", "op": "lte", "value": 60000, "source": "Age up to 40 years."}
    result = verify(envelope(leaf), text)
    assert failed(result) == ["number_grounding"]
    assert "own source sentence" in result["checks"][1]["detail"]


@pytest.mark.parametrize("sentence, value", [
    ("Income up to Rs. 1,20,000 per year.", 120000),
    ("Income up to Rs.1,20,000 per year.", 120000),
    ("Income up to ₹1.2 lakh per year.", 120000),
    ("Income up to Rs.1.20 lakh per year.", 120000),
    ("Loan up to ₹25 lakh.", 2500000),
    ("Turnover up to 10 lakhs.", 1000000),
    ("Project cost up to 2 crore.", 20000000),
    ("Income up to INR 50 thousand.", 50000),
    ("Before she attains the age of ten years.", 10),
    ("Within forty five days.", 45),
    ("Within forty-five days.", 45),
    ("Income up to 7.5 lakh.", 750000),
])
def test_number_grounding_normalises_indian_formats(sentence, value):
    leaf = {"field": "annual_family_income", "op": "eq", "value": value, "source": sentence}
    assert failed(verify(envelope(leaf), sentence)) == []


def test_number_grounding_does_not_accept_unscaled_lakh_figure():
    text = "Loan up to ₹25 lakh."
    leaf = {"field": "loan_amount_requested", "op": "lte", "value": 25, "source": text}
    assert failed(verify(envelope(leaf), text)) == ["number_grounding"]


def test_number_grounding_checks_both_ends_of_between():
    text = "Persons aged 18 to 60 years."
    leaf = {"field": "age", "op": "between", "value": [18, 65], "source": text}
    assert failed(verify(envelope(leaf), text)) == ["number_grounding"]


MONTHLY = "Households earning more than Rs. 10,000 per month are not eligible."
MONTHLY_TO_ANNUAL = [{"from": 10000, "to": 120000, "kind": "monthly_to_annual"}]


def income_rule(value, conversions, source=MONTHLY):
    leaf = {"field": "annual_family_income", "op": "gt", "value": value, "source": source}
    return {"conversions": conversions, "rule": {"not": leaf}}


def test_number_grounding_accepts_a_declared_conversion():
    assert failed(verify(income_rule(120000, MONTHLY_TO_ANNUAL), MONTHLY)) == []


def test_number_grounding_rejects_an_undeclared_conversion():
    assert failed(verify(income_rule(120000, []), MONTHLY)) == ["number_grounding"]


def test_number_grounding_rejects_a_value_that_differs_from_the_conversion():
    assert failed(verify(income_rule(150000, MONTHLY_TO_ANNUAL), MONTHLY)) == ["number_grounding"]


def test_number_grounding_conversion_needs_its_from_value_in_the_leafs_sentence():
    other = "Households owning a car are not eligible."
    rule = income_rule(120000, MONTHLY_TO_ANNUAL, source=other)
    assert failed(verify(rule, f"{MONTHLY} {other}")) == ["number_grounding", "coverage"]


@pytest.mark.parametrize("conversions", [None, "x", [{"from": "10000", "to": 120000}], [{"to": 120000}], [7]])
def test_number_grounding_ignores_malformed_conversions(conversions):
    assert failed(verify(income_rule(120000, conversions), MONTHLY)) == ["number_grounding"]


# --- direction: boundary wording next to the number ---------------------------

NEGATION = {"gte": "lt", "lt": "gte", "gt": "lte", "lte": "gt"}


def direction_of(sentence, op, value):
    leaf = {"field": "age", "op": op, "value": value, "source": sentence}
    return next(c for c in verify(envelope(leaf), sentence)["checks"] if c["check"] == "direction")


@pytest.mark.parametrize("sentence, expected", [
    ("Minimum age is 18 years.", "gte"),
    ("Applicants must be at least 18 years old.", "gte"),
    ("Age not less than 18 years.", "gte"),
    ("Persons aged 18 years and above.", "gte"),
    ("Persons aged 18 years or more.", "gte"),
    ("Persons aged more than 18 years.", "gt"),
    ("Persons with age exceeding 18 years.", "gt"),
    ("Maximum age is 18 years.", "lte"),
    ("Persons aged up to 18 years.", "lte"),
    ("Persons aged upto 18 years.", "lte"),
    ("Age not more than 18 years.", "lte"),
    ("Age not exceeding 18 years.", "lte"),
    ("Persons aged 18 years or less.", "lte"),
    ("Persons aged less than 18 years.", "lt"),
    ("Persons aged below 18 years.", "lt"),
    ("Persons under 18 years.", "lt"),
])
@pytest.mark.parametrize("op", ["lt", "lte", "gt", "gte"])
def test_direction_follows_boundary_wording(sentence, expected, op):
    result = direction_of(sentence, op, 18)
    assert result["passed"] == (op in (expected, NEGATION[expected])), result["detail"]


def test_direction_accepts_the_negated_bound():
    # "minimum 18" may be written as gte 18 or as its negation lt 18 (e.g. inside an exclusion).
    assert direction_of("Minimum age is 18 years.", "lt", 18)["passed"]
    assert not direction_of("Minimum age is 18 years.", "gt", 18)["passed"]


@pytest.mark.parametrize("sentence", [
    "Persons aged above 18 years.",
    "Persons aged over 18 years.",
    "Persons aged 18 years.",
    "Minimum age 18 or more than 18 depending on the state.",  # conflicting cues
    "Persons above 18 years or less.",  # conflicting cues around one number
])
@pytest.mark.parametrize("op", ["lt", "lte", "gt", "gte"])
def test_direction_has_no_opinion_without_clear_wording(sentence, op):
    result = direction_of(sentence, op, 18)
    assert result["passed"]
    assert result["detail"] == "no clear boundary wording"


def test_direction_accepts_between_wording():
    assert direction_of("Persons between 18 and 40 years of age.", "between", [18, 40])["passed"]
    assert direction_of("Persons aged between 18 years to 40 years.", "between", [18, 40])["passed"]


@pytest.mark.parametrize("sentence, ok", [
    ("Minimum age is 18 years and maximum age is 40 years.", True),
    ("Persons aged 18 years and above and upto the age of 40 years.", True),
    ("Persons aged more than 18 years and up to 40 years.", False),
    ("Persons aged at least 18 years and less than 40 years.", False),
])
def test_direction_checks_each_end_of_between(sentence, ok):
    assert direction_of(sentence, "between", [18, 40])["passed"] == ok


def test_direction_between_wording_on_separate_bounds():
    sentence = "Persons between 18 and 40 years of age."
    assert direction_of(sentence, "gte", 18)["passed"]
    assert direction_of(sentence, "lte", 40)["passed"]
    assert not direction_of(sentence, "gt", 18)["passed"]
    assert not direction_of(sentence, "lt", 40)["passed"]


def test_direction_cue_after_one_number_is_not_used_for_the_next():
    sentence = "Senior Citizens (60 years of age and above) and Super Senior Citizen (80 years and above age)."
    assert direction_of(sentence, "gte", 80)["passed"]
    assert not direction_of(sentence, "gt", 80)["passed"]


def test_direction_reads_indian_amounts():
    sentence = "Households earning more than Rs. 1,20,000 per year are not eligible."
    leaf = {"field": "annual_family_income", "op": "gte", "value": 120000, "source": sentence}
    assert failed(verify({"rule": {"not": leaf}}, sentence)) == ["direction"]


# --- coverage: exclusion wording and polarity ---------------------------------

@pytest.mark.parametrize("wording", [
    "are not eligible", "are ineligible", "shall not be eligible", "shall not be entitled to benefits",
    "are excluded", "are disqualified",
])
def test_coverage_finds_each_exclusion_wording(wording):
    text = f"Income tax payers {wording}."
    assert failed(verify(envelope(), text)) == ["coverage"]
    leaf = {"field": "income_tax_payer_ever", "op": "is_true", "source": text}
    assert failed(verify({"rule": {"not": leaf}}, text)) == []


EXCLUSION = "BPL families and salaried persons are not eligible."
BPL = {"field": "bpl", "op": "is_true", "source": EXCLUSION}
NOT_SALARIED = {"field": "occupation", "op": "not_in", "value": ["salaried"], "source": EXCLUSION}


@pytest.mark.parametrize("rule, ok", [
    ({"not": BPL}, True),
    ({"all": [{"not": {"any": [BPL]}}]}, True),
    (NOT_SALARIED, True),
    (BPL, False),
    ({"not": {"not": BPL}}, False),
    ({"not": NOT_SALARIED}, False),
])
def test_coverage_requires_negated_polarity(rule, ok):
    result = verify({"rule": rule}, EXCLUSION)
    assert failed(result) == ([] if ok else ["coverage"])
    if not ok:
        assert "cited only by non-negated leaves" in result["checks"][3]["detail"]


def test_coverage_passes_if_any_citing_leaf_is_negated():
    text = "Salaried persons aged 18 or above are not eligible."
    rule = {"all": [
        {"field": "age", "op": "gte", "value": 18, "source": text},
        {"not": {"field": "occupation", "op": "eq", "value": "salaried", "source": text}},
    ]}
    assert failed(verify({"rule": rule}, text)) == []


REVIEW = {"needs_human_review": "No field for pensioner status.", "source": EXCLUSION}


def test_coverage_accepts_a_negated_review_node_citing_the_exclusion():
    result = verify({"rule": {"all": [{"not": REVIEW}]}}, EXCLUSION)
    assert failed(result) == []
    assert result["status"] == "quarantined"
    assert result["review_reasons"] == ["needs_human_review: No field for pensioner status."]


def test_coverage_judges_review_node_polarity_like_a_leaf():
    # A review node is resolved by a person later; if it sits where the exclusion would
    # become a requirement, the tree has the wrong polarity and the gate says so.
    result = verify({"rule": {"all": [REVIEW]}}, EXCLUSION)
    assert failed(result) == ["coverage"]
    assert "non-negated leaves or review nodes" in result["checks"][3]["detail"]


# --- coverage: exclusion lists, where the "not" lives in the lead-in ----------

LIST_DOC = """Eligibility
Applicants must be Indian citizens.

Exclusion Criteria:-
   1. Own a refrigerator.
   2. Own more than 2.5 acres of irrigated land.
"""
CITIZEN = {"field": "indian_citizen", "op": "is_true", "source": "Applicants must be Indian citizens."}
LAND = {"field": "land_holding_acres", "op": "gt", "value": 2.5, "source": "Own more than 2.5 acres of irrigated land."}
FRIDGE = {"needs_human_review": "No field for refrigerator.", "source": "Own a refrigerator."}


def test_list_items_under_an_exclusion_lead_in_must_be_negated():
    good = {"all": [CITIZEN, {"not": LAND}, {"not": FRIDGE}]}
    assert failed(verify({"rule": good}, LIST_DOC)) == []
    inverted = {"all": [CITIZEN, LAND, {"not": FRIDGE}]}
    result = verify({"rule": inverted}, LIST_DOC)
    assert failed(result) == ["coverage"]
    assert "exclusion-list item cited without negation" in result["checks"][3]["detail"]


def test_exclusion_list_lead_in_needs_no_leaf_of_its_own():
    doc = ("The following households will be automatically excluded:\n"
           "   (a) Households paying income tax.\n")
    leaf = {"field": "income_tax_payer_ever", "op": "is_true", "source": "Households paying income tax."}
    assert failed(verify({"rule": {"not": leaf}}, doc)) == []


def test_uncited_list_items_are_not_flagged():
    # Polarity only: a list item no node cites is a completeness question for the reviewer.
    assert failed(verify({"rule": {"all": [CITIZEN, {"not": LAND}]}}, LIST_DOC)) == []


# --- quotes must come from the document ----------------------------------------

def test_a_made_up_quote_quarantines_the_rule():
    text = "The minimum age of joining APY is 18 years and maximum age is 40 years."
    made_up = {"field": "age", "op": "between", "value": [18, 45],
               "source": "The minimum age of joining APY is 18 years and maximum age is 45 years."}
    result = verify({"rule": made_up}, text)
    assert failed(result) == []          # the five checks read the quote, which is self-consistent
    assert result["status"] == "quarantined"
    assert any(r.startswith("quote_in_source:") for r in result["review_reasons"])
    genuine = dict(made_up, value=[18, 40], source=text)
    assert verify({"rule": genuine}, text)["status"] == "live"


def test_coverage_review_node_must_cite_the_sentence():
    node = {"needs_human_review": "Unrelated.", "source": "Applicants must be Indian citizens."}
    assert failed(verify({"rule": {"all": [node]}}, EXCLUSION)) == ["coverage"]


def test_coverage_ignores_sentences_without_exclusion_wording():
    assert failed(verify(envelope(), "Applicants must be Indian citizens.")) == []


def test_run_planted_script_output(capsys):
    import runpy

    runpy.run_path(str(ROOT / "scripts" / "run_planted.py"), run_name="__main__")
    assert capsys.readouterr().out.splitlines() == [
        "FIN-04: PASS",
        "C1_threshold: number_grounding",
        "C2_direction: direction",
        "C3_coverage: coverage",
        "C4_schema: schema",
        "C5_sanity: structural_sanity",
        "C6_inverted: coverage",
    ]


# --- review flags: what the text cannot settle goes to a person ----------------

def test_a_bound_without_boundary_wording_goes_to_a_person():
    text = "Pension is paid to persons aged 60 years."
    leaf = {"field": "age", "op": "gte", "value": 60, "source": text}
    result = verify({"rule": leaf}, text)
    assert failed(result) == []
    assert result["status"] == "quarantined"
    assert any(r.startswith("boundary_unconfirmed: age gte 60") for r in result["review_reasons"])


def test_a_bound_with_boundary_wording_is_not_flagged():
    text = "Pension is paid to persons aged 60 years and above."
    leaf = {"field": "age", "op": "gte", "value": 60, "source": text}
    assert verify({"rule": leaf}, text)["status"] == "live"


def test_a_number_missing_from_its_sentence_is_left_to_grounding():
    text = "Pension is paid to persons aged 60 years."
    leaf = {"field": "age", "op": "gte", "value": 65, "source": text}
    reasons = verify({"rule": leaf}, text)["review_reasons"]
    assert not any(r.startswith("boundary_unconfirmed") for r in reasons)


def test_hectares_into_an_acres_field_go_to_a_person():
    text = "Farmers with land up to 2 hectare are eligible."
    leaf = {"field": "land_holding_acres", "op": "lte", "value": 2, "source": text}
    reasons = verify({"rule": leaf}, text)["review_reasons"]
    assert any(r.startswith("unit_mismatch: land_holding_acres") for r in reasons)
    converted = {"rule": dict(leaf, value=4.94), "conversions": [{"from": 2, "to": 4.94}]}
    assert not any(r.startswith("unit_mismatch") for r in verify(converted, text)["review_reasons"])


def test_monthly_income_into_an_annual_field_goes_to_a_person():
    text = "Families earning up to Rs. 10,000 per month are eligible."
    leaf = {"field": "annual_family_income", "op": "lte", "value": 10000, "source": text}
    reasons = verify({"rule": leaf}, text)["review_reasons"]
    assert any(r.startswith("unit_mismatch: annual_family_income") for r in reasons)
