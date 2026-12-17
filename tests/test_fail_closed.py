"""Fail closed: no check passes a leaf by skipping a value it cannot read.

The guard leaf compares a field to an arithmetic expression ({"mul": [0.15, "x"]}), which no check
understands yet. Every check and advisory that reads leaf values must reject it with a reason
starting "unsupported_value:", and evaluate() must refuse it, wherever the leaf sits in the rule.
"""

import copy

import pytest

from dishari import verify_backup as vb
from dishari.advisories import verify as verify_with_advisories
from dishari.boundary import check_boundary
from dishari.canonical import UnreadableReading, canonical, compare_readings, same_reading
from dishari.evaluate import UnsupportedRuleError, evaluate
from dishari.field_unit import check_field_unit

SENTENCE = "The total sanctioned to a borrower group shall not exceed 15 per cent of the capital funds."
MUL = {"mul": [0.15, "x"]}
GUARD = {"field": "group_total_sanctioned_inr", "op": "lte", "value": MUL, "source": SENTENCE}
AGE = {"field": "age", "op": "gte", "value": 18, "source": "Applicants must be at least 18 years old."}
TEXT = SENTENCE + " " + AGE["source"]

PLACEMENTS = {
    "alone": lambda leaf: leaf,
    "in all": lambda leaf: {"all": [AGE, leaf]},
    "in any": lambda leaf: {"any": [AGE, leaf]},
    "under not": lambda leaf: {"all": [AGE, {"not": leaf}]},
}


def env(rule):
    return {"scheme_id": "guard", "version": 1, "source_hash": "sha256:x", "fact_schema_version": "3",
            "compiled_with": {"model": "m", "prompt_version": "p"}, "reference_date": None,
            "valid_from": None, "valid_to": None, "conversions": [], "rule": copy.deepcopy(rule)}


def unsupported(text):
    return isinstance(text, str) and text.startswith("unsupported_value:")


# ---- each check on its own --------------------------------------------------------------------

def test_number_grounding_rejects():
    result = vb._number_grounding([GUARD], [])
    assert not result["passed"] and unsupported(result["detail"])


def test_direction_rejects():
    result = vb._direction([GUARD])
    assert not result["passed"] and unsupported(result["detail"])


def test_structural_sanity_rejects_a_leaf_outside_any_all_list():
    result = vb._structural_sanity([], [GUARD])
    assert not result["passed"] and unsupported(result["detail"])


def test_structural_sanity_rejects_inside_an_all_list():
    result = vb._structural_sanity([[AGE, GUARD]], [AGE, GUARD])
    assert not result["passed"] and unsupported(result["detail"])


def test_boundary_flag_rejects():
    flags = vb._boundary_flags([GUARD], [])
    assert len(flags) == 1 and unsupported(flags[0])


def test_unit_flag_rejects():
    flags = vb._unit_flags([GUARD], [])
    assert len(flags) == 1 and unsupported(flags[0])


@pytest.mark.parametrize("place", PLACEMENTS.values(), ids=PLACEMENTS.keys())
def test_field_unit_rejects(place):
    result = check_field_unit(env(place(GUARD)), TEXT)
    assert result["passed"] is False
    failed = [item for item in result["detail"] if item["status"] == "failed"]
    assert [item["kind"] for item in failed] == ["unsupported_value"]
    assert unsupported(failed[0]["message"])


@pytest.mark.parametrize("place", PLACEMENTS.values(), ids=PLACEMENTS.keys())
def test_boundary_probes_reject(place):
    result = check_boundary(env(place(GUARD)), TEXT)
    assert result["passed"] is False
    assert [item["kind"] for item in result["detail"]] == ["unsupported_value"]
    assert unsupported(result["detail"][0]["reason"])


@pytest.mark.parametrize("place", PLACEMENTS.values(), ids=PLACEMENTS.keys())
def test_canonical_rejects(place):
    envelope = env(place(GUARD))
    with pytest.raises(UnreadableReading, match="^unsupported_value:"):
        canonical(envelope)
    # Two identical readings with an unreadable value are still never the same reading.
    assert same_reading(envelope, copy.deepcopy(envelope)) is False
    compared = compare_readings(envelope, copy.deepcopy(envelope))
    assert compared["agreed"] is False and compared["structure_differs"] is False
    assert len(compared["unreadable"]) == 2 and all("unsupported_value:" in r for r in compared["unreadable"])


def test_compare_readings_names_only_the_unreadable_side():
    compared = compare_readings(env(AGE), env(GUARD))
    assert compared["agreed"] is False and [r[:10] for r in compared["unreadable"]] == ["reading b:"]
    assert compare_readings(env(AGE), env(AGE))["unreadable"] == []


@pytest.mark.parametrize("place", PLACEMENTS.values(), ids=PLACEMENTS.keys())
@pytest.mark.parametrize("facts", [{}, {"group_total_sanctioned_inr": 1, "dob": "1990-01-01"}],
                         ids=["no facts", "with facts"])
def test_evaluate_rejects(place, facts):
    # Refused before any fact is looked at: never insufficient_data, never a verdict.
    with pytest.raises(UnsupportedRuleError):
        evaluate(facts, {"rule": place(GUARD)}, "2026-01-01")


# ---- the whole verifier -----------------------------------------------------------------------

@pytest.mark.parametrize("place", PLACEMENTS.values(), ids=PLACEMENTS.keys())
def test_verify_quarantines_wherever_the_leaf_sits(place):
    result = verify_with_advisories(env(place(GUARD)), TEXT)
    assert result["status"] == "quarantined"
    failed = {check["check"] for check in result["checks"] if not check["passed"]}
    assert {"number_grounding", "direction", "structural_sanity"} <= failed
    reasons = [reason for reason in result["review_reasons"] if reason.startswith("unsupported_value:")]
    assert len(reasons) == 1  # the boundary and unit flags name it once between them
    assert any(item.get("kind") == "unsupported_value"
               for advisory in result["advisories"] for item in advisory["detail"])


def test_the_same_rule_without_the_expression_is_not_rejected():
    plain = dict(GUARD, value=300000)
    reasons = verify_with_advisories(env({"all": [AGE, plain]}), TEXT)["review_reasons"]
    assert not any("unsupported_value" in reason for reason in reasons)


# ---- other unreadable shapes ------------------------------------------------------------------

UNREADABLE = {
    "string on a numeric field": {"field": "age", "op": "lte", "value": "40"},
    "boolean on a numeric field": {"field": "age", "op": "eq", "value": True},
    "NaN": {"field": "annual_family_income", "op": "lte", "value": float("nan")},
    "infinity": {"field": "annual_family_income", "op": "lte", "value": float("inf")},
    "between with an expression": {"field": "age", "op": "between", "value": [18, MUL]},
    "between with three ends": {"field": "age", "op": "between", "value": [18, 30, 40]},
    "in with a nested list": {"field": "social_category", "op": "in", "value": [["SC"]]},
    "in with an object": {"field": "social_category", "op": "in", "value": [{"x": 1}]},
    "eq with an object": {"field": "gender", "op": "eq", "value": {"x": "female"}},
    "is_true with a value": {"field": "bpl", "op": "is_true", "value": True},
    "missing value": {"field": "age", "op": "gte"},
    "unknown operator": {"field": "age", "op": "approx", "value": 40},
    "issued_within a fraction": {"field": "issued_on.income_certificate", "op": "issued_within", "value": 1.5},
}


@pytest.mark.parametrize("leaf", UNREADABLE.values(), ids=UNREADABLE.keys())
def test_unreadable_shapes_fail_grounding_and_evaluation(leaf):
    leaf = dict(leaf, source="Age 18 to 40 years, income up to 2 lakh, SC or ST, female, BPL.")
    assert unsupported(vb._unreadable(leaf))
    assert not vb._number_grounding([leaf], [])["passed"]
    assert not vb._structural_sanity([], [leaf])["passed"]
    with pytest.raises(UnsupportedRuleError):
        evaluate({}, {"rule": leaf}, "2026-01-01")


READABLE = {
    "number": {"field": "age", "op": "lte", "value": 40},
    "float on a decimal field": {"field": "marks_percent", "op": "gte", "value": 60.5},
    "ordered enum word": {"field": "education_level", "op": "gte", "value": "class_12"},
    "ordered enum between": {"field": "education_level", "op": "between", "value": ["class_10", "ug"]},
    "enum list": {"field": "social_category", "op": "in", "value": ["SC", "ST"]},
    "boolean eq": {"field": "bpl", "op": "eq", "value": True},
    "is_true": {"field": "bpl", "op": "is_true"},
    "issued_within": {"field": "issued_on.income_certificate", "op": "issued_within", "value": 6},
}


@pytest.mark.parametrize("leaf", READABLE.values(), ids=READABLE.keys())
def test_readable_shapes_are_not_rejected(leaf):
    assert vb._unreadable(dict(leaf, source="S.")) is None


# ---- direction cues ---------------------------------------------------------------------------

CUES = {
    "shall not exceed 15 per cent of capital funds": "lte",
    "the loan does not exceed rs 2 lakh": "lte",
    "exposure must not exceed 10 per cent": "lte",
    "loans in excess of 5 lakh": "gt",
    "income not exceeding 2 lakh": "lte",  # unchanged
    "income exceeding 2 lakh": "gt",  # unchanged
}


@pytest.mark.parametrize("sentence, op", CUES.items(), ids=CUES.keys())
def test_direction_cues(sentence, op):
    cues = vb._cues(vb._normalise(sentence))
    assert [cue for _, cue in cues] == [op]


def test_not_exceed_decides_direction():
    sentence = "The loan amount shall not exceed Rs. 2,00,000."
    good = {"field": "loan_amount_requested", "op": "lte", "value": 200000, "source": sentence}
    assert vb._direction([good])["passed"]
    assert vb._direction([dict(good, op="gt")])["passed"]  # the exact negation is polarity, judged elsewhere
    assert not vb._direction([dict(good, op="gte")])["passed"]
    assert vb._boundary_flags([good], []) == []  # the bound is now confirmed by its wording


def test_in_excess_of_decides_direction():
    sentence = "Loans in excess of Rs. 5 lakh are not eligible."
    leaf = {"field": "loan_amount_requested", "op": "gt", "value": 500000, "source": sentence}
    assert vb._direction([leaf])["passed"]
    assert not vb._direction([dict(leaf, op="lt")])["passed"]
