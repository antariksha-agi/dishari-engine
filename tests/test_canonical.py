"""Canonical form: which pairs of readings are the same reading, and which are not."""

import copy

import pytest

from dishari.canonical import canonical, compare_readings, same_reading


def leaf(field, op, value=None, source="S."):
    node = {"field": field, "op": op, "source": source}
    if op != "is_true":
        node["value"] = value
    return node


def env(rule, **changes):
    return {"scheme_id": "demo", "version": 1, "source_hash": "sha256:x", "fact_schema_version": "3",
            "compiled_with": {"model": "m", "prompt_version": "p4"}, "reference_date": None,
            "valid_from": None, "valid_to": None, "conversions": [], "rule": rule, **changes}


AGE = leaf("age", "gte", 18)
SC = leaf("social_category", "in", ["SC", "ST"])
BPL = leaf("bpl", "is_true")
INCOME = leaf("annual_family_income", "lte", 250000)

EQUAL = {
    "identical": ({"all": [AGE, BPL]}, {"all": [AGE, BPL]}),
    "child order": ({"all": [AGE, SC, BPL]}, {"all": [BPL, AGE, SC]}),
    "list order": (leaf("social_category", "in", ["SC", "ST"]), leaf("social_category", "in", ["ST", "SC"])),
    "list duplicates": (leaf("social_category", "not_in", ["SC", "SC"]), leaf("social_category", "not_in", ["SC"])),
    "nested all merged": ({"all": [AGE, {"all": [SC, BPL]}]}, {"all": [AGE, SC, BPL]}),
    "nested any merged": ({"any": [BPL, {"any": [AGE, SC]}]}, {"any": [AGE, BPL, SC]}),
    "single-child group": ({"all": [AGE]}, AGE),
    "double not": ({"not": {"not": BPL}}, BPL),
    "source only": (leaf("age", "gte", 18, "Age 18 or above."), leaf("age", "gte", 18, "Minimum age is 18 years.")),
    "int vs float": (leaf("annual_family_income", "gte", 250000), leaf("annual_family_income", "gte", 250000.0)),
    "decimal trailing zero": (leaf("marks_percent", "gte", 60.5), leaf("marks_percent", "gte", 60.50)),
    "lt = not gte": (leaf("age", "lt", 40), {"not": leaf("age", "gte", 40)}),
    "lt = not gte (decimal field)": (leaf("marks_percent", "lt", 60), {"not": leaf("marks_percent", "gte", 60)}),
    "gt = not lte": (leaf("marks_percent", "gt", 60), {"not": leaf("marks_percent", "lte", 60)}),
    "not lt = gte": ({"not": leaf("age", "lt", 18)}, AGE),
    "any eq = in": ({"any": [leaf("social_category", "eq", "SC"), leaf("social_category", "eq", "ST")]}, SC),
    "eq = single in": (leaf("gender", "eq", "female"), leaf("gender", "in", ["female"])),
    "any of in and eq merged": ({"any": [leaf("social_category", "in", ["SC"]), leaf("social_category", "eq", "ST")]},
                                SC),
    "between = all gte lte": (leaf("age", "between", [18, 40]), {"all": [AGE, leaf("age", "lte", 40)]}),
    "between inside all merged": ({"all": [BPL, leaf("age", "between", [18, 40])]},
                                  {"all": [AGE, leaf("age", "lte", 40), BPL]}),
    "integer lte n = lt n+1": (INCOME, leaf("annual_family_income", "lt", 250001)),
    "integer gt n = gte n+1": (leaf("age", "gt", 17), AGE),
    "integer between = lt high+1": (leaf("age", "between", [18, 40]), {"all": [AGE, leaf("age", "lt", 41)]}),
    "integer not lte = gte n+1": ({"not": leaf("age", "lte", 17)}, AGE),
    "discretion wording case and spaces": ({"discretion": "Decided by  the Collector", "source": "a"},
                                           {"discretion": "decided by the collector", "source": "b"}),
}

DIFFERENT = {
    "value": (leaf("age", "gte", 18), leaf("age", "gte", 21)),
    "field swap": (INCOME, leaf("annual_individual_income", "lte", 250000)),
    "all vs any": ({"all": [AGE, BPL]}, {"any": [AGE, BPL]}),
    "grouping": ({"all": [AGE, {"any": [SC, BPL]}]}, {"any": [{"all": [AGE, SC]}, BPL]}),
    "de morgan": ({"not": {"all": [AGE, BPL]}}, {"all": [{"not": AGE}, {"not": BPL}]}),
    "negation": (BPL, {"not": BPL}),
    "lt vs lte": (leaf("age", "lt", 40), leaf("age", "lte", 40)),
    "decimal lte n is not lt n+1": (leaf("marks_percent", "lte", 60), leaf("marks_percent", "lt", 61)),
    "integer lte with fraction not shifted": (leaf("age", "lte", 17.5), leaf("age", "lt", 18.5)),
    "in vs not_in": (leaf("social_category", "in", ["SC"]), leaf("social_category", "not_in", ["SC"])),
    "list content": (SC, leaf("social_category", "in", ["SC"])),
    "discretion present": ({"all": [AGE, {"discretion": "Collector decides.", "source": "x"}]}, AGE),
    "preference present": ({"all": [AGE, {"preference": "Women preferred.", "source": "x"}]}, AGE),
    "needs human review present": ({"all": [AGE, {"needs_human_review": "unclear", "source": "x"}]}, AGE),
    "extra condition": ({"all": [AGE, BPL]}, {"all": [AGE, BPL, SC]}),
    "eq under all is not merged": ({"all": [leaf("social_category", "eq", "SC"), leaf("social_category", "eq", "ST")]},
                                   SC),
    "bool true vs 1": (leaf("gender", "in", [True]), leaf("gender", "in", [1])),
}


@pytest.mark.parametrize("a, b", EQUAL.values(), ids=EQUAL.keys())
def test_same_reading(a, b):
    assert same_reading(env(a), env(b))
    assert same_reading(env(b), env(a))
    assert compare_readings(env(a), env(b))["agreed"] is True


@pytest.mark.parametrize("a, b", DIFFERENT.values(), ids=DIFFERENT.keys())
def test_different_reading(a, b):
    assert not same_reading(env(a), env(b))
    assert not same_reading(env(b), env(a))


def test_envelope_dates_and_conversions_count():
    rule = {"all": [AGE, BPL]}
    assert not same_reading(env(rule, reference_date="2025-04-01"), env(rule))
    one = {"from": 10000, "to": 120000, "kind": "monthly_to_annual"}
    assert not same_reading(env(rule, conversions=[one]), env(rule))
    other = {"from": 5, "to": 60, "kind": "monthly_to_annual"}
    assert same_reading(env(rule, conversions=[one, other]), env(rule, conversions=[other, {**one, "to": 120000.0}]))


def test_metadata_outside_the_rule_is_ignored():
    rule = {"all": [AGE, BPL]}
    a = env(rule, compiled_with={"model": "openai/gpt-oss-120b", "prompt_version": "p4"}, version=1)
    b = env(rule, compiled_with={"model": "llama-3.3-70b-versatile", "prompt_version": "p4"}, version=2)
    assert same_reading(a, b)


def test_canonical_does_not_change_its_input():
    rule = {"all": [leaf("age", "between", [18, 40]), {"any": [leaf("gender", "eq", "female"), BPL]}]}
    envelope = env(rule)
    before = copy.deepcopy(envelope)
    canonical(envelope)
    assert envelope == before


def test_canonical_form_of_integer_bounds():
    assert canonical(env(leaf("age", "between", [18, 40])))["rule"] == {"all": [
        {"field": "age", "op": "gte", "value": 18},
        {"not": {"field": "age", "op": "gte", "value": 41}},
    ]}


def test_all_vs_any_is_a_structure_difference_rule_diff_misses():
    result = compare_readings(env({"all": [AGE, BPL]}), env({"any": [AGE, BPL]}))
    assert result["agreed"] is False and result["structure_differs"] is True
    assert not any(result["rule_diff"][key] for key in ("added", "removed", "changed", "dates"))


def test_listed_difference_is_not_a_structure_difference():
    result = compare_readings(env(leaf("age", "gte", 18)), env(leaf("age", "gte", 21)))
    assert result["agreed"] is False and result["structure_differs"] is False
    assert [item["field"] for item in result["rule_diff"]["changed"]] == ["age"]


def test_agreed_readings_may_still_differ_in_rule_diff():
    """Source-only differences: rule_diff reports a change, the canonical form agrees."""
    result = compare_readings(env(leaf("age", "gte", 18, "One.")), env(leaf("age", "gte", 18, "Two.")))
    assert result["agreed"] is True and result["structure_differs"] is False
    assert len(result["rule_diff"]["changed"]) == 1
