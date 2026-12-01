import json
import socket
from copy import deepcopy
from pathlib import Path

import pytest

from dishari.evaluate import InvalidApplicantInput, UnsupportedRuleError, build_evaluator, evaluate
from dishari.registry import RegistryLoadError, load


CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"
SCHEME = "wb-post-matric-sc"
DATE = "2026-11-29"


def example(name):
    path = CONTRACTS / "examples" / f"{SCHEME}.{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))


ENVELOPE = example("envelope")
SAMPLE_FACTS = example("facts")
STATE = "state_of_residence"
CATEGORY = "social_category"
INCOME = "annual_family_income"
OCCUPATION = "parent_occupation"
STUDENT = {STATE: "WB", CATEGORY: "SC"}


def leaf(field, op, value):
    return {"field": field, "op": op, "value": value, "source": "Example source sentence"}


@pytest.mark.parametrize(
    ("field", "op", "operand", "facts", "verdict"),
    [
        (STATE, "eq", "WB", {STATE: "WB"}, "eligible"),
        (STATE, "eq", "WB", {STATE: "MH"}, "not_eligible"),
        (STATE, "eq", "WB", {}, "insufficient_data"),
        (CATEGORY, "in", ["SC", "ST"], {CATEGORY: "SC"}, "eligible"),
        (CATEGORY, "in", ["SC", "ST"], {CATEGORY: "OBC"}, "not_eligible"),
        (CATEGORY, "in", ["SC", "ST"], {}, "insufficient_data"),
        (INCOME, "lte", 250000, {INCOME: 200000}, "eligible"),
        (INCOME, "lte", 250000, {INCOME: 250000}, "eligible"),
        (INCOME, "lte", 250000, {INCOME: 250001}, "not_eligible"),
        (INCOME, "lte", 250000, {}, "insufficient_data"),
        (INCOME, "lte", 0, {INCOME: 0}, "eligible"),
    ],
)
def test_basic_operators(field, op, operand, facts, verdict):
    rule = leaf(field, op, operand)
    result = evaluate(facts, {"rule": rule}, DATE)
    assert result == {
        "verdict": verdict,
        "missing": [] if facts else [field],
        "decided_by": [{**rule, "fact": facts[field]}] if facts else [],
        "info": [],
    }


@pytest.mark.parametrize(
    ("group", "facts", "verdict", "evidence", "missing"),
    [
        ("all", STUDENT, "eligible", [STATE, CATEGORY], []),
        ("all", {STATE: "WB", CATEGORY: "OBC"}, "not_eligible", [CATEGORY], []),
        ("all", {STATE: "WB"}, "insufficient_data", [], [CATEGORY]),
        ("all", {CATEGORY: "OBC"}, "not_eligible", [CATEGORY], []),
        ("any", {CATEGORY: "SC"}, "eligible", [CATEGORY], []),
        ("any", {CATEGORY: "OBC"}, "insufficient_data", [], [STATE]),
        ("any", {STATE: "MH", CATEGORY: "OBC"}, "not_eligible", [STATE, CATEGORY], []),
        ("any", STUDENT, "eligible", [STATE], []),
        ("all", {STATE: "MH", CATEGORY: "OBC"}, "not_eligible", [STATE], []),
    ],
)
def test_three_valued_group_decisions(group, facts, verdict, evidence, missing):
    rule = {group: [leaf(STATE, "eq", "WB"), leaf(CATEGORY, "in", ["SC", "ST"])]}
    result = evaluate(facts, {"rule": rule}, DATE)
    assert result["verdict"] == verdict
    assert [item["field"] for item in result["decided_by"]] == evidence
    assert result["missing"] == missing


def test_nested_groups_report_only_decisive_missing_fields_in_rule_order():
    rule = {"any": [
        {"all": [leaf(INCOME, "lte", 250000), leaf(STATE, "eq", "WB")]},
        {"all": [leaf(OCCUPATION, "eq", "agriculture"), leaf(CATEGORY, "eq", "SC")]},
        leaf(OCCUPATION, "eq", "labour"),
    ]}
    result = evaluate({STATE: "MH"}, {"rule": rule}, DATE)
    assert result == {
        "verdict": "insufficient_data",
        "missing": [OCCUPATION, CATEGORY],
        "decided_by": [],
        "info": [],
    }


@pytest.mark.parametrize(
    ("facts", "name"),
    [
        (SAMPLE_FACTS, "eligible"),
        ({**STUDENT, CATEGORY: "OBC", INCOME: 200000}, "not_eligible"),
        (STUDENT, "insufficient_data"),
    ],
)
def test_sample_matches_entire_pdf_output(facts, name):
    assert evaluate(facts, ENVELOPE, DATE) == example(name)


@pytest.mark.parametrize(
    ("facts", "verdict", "decisive_fields", "missing"),
    [
        ({**STUDENT, INCOME: 200000}, "eligible", [INCOME], []),
        ({**STUDENT, INCOME: 250000}, "eligible", [INCOME], []),
        ({**STUDENT, INCOME: 250001, OCCUPATION: "labour"}, "not_eligible", [INCOME, OCCUPATION], []),
        ({**STUDENT, INCOME: 300000, OCCUPATION: "agriculture"}, "eligible", [OCCUPATION], []),
        ({**STUDENT, STATE: "MH", INCOME: 200000}, "not_eligible", [STATE], []),
        ({**STUDENT, CATEGORY: "GEN"}, "not_eligible", [CATEGORY], []),
        ({**STUDENT, OCCUPATION: "agriculture"}, "eligible", [OCCUPATION], []),
        ({**STUDENT, OCCUPATION: "labour"}, "insufficient_data", [], [INCOME]),
        ({**STUDENT, INCOME: 300000}, "insufficient_data", [], [OCCUPATION]),
    ],
)
def test_sample_scenarios(facts, verdict, decisive_fields, missing):
    result = evaluate(facts, ENVELOPE, DATE)
    assert result["verdict"] == verdict
    assert [item["field"] for item in result["decided_by"]] == decisive_fields
    assert result["missing"] == missing


@pytest.mark.parametrize(
    ("rule", "message"),
    [
        (leaf(INCOME, "issued_within", 6), "unsupported operator"),
        (leaf(CATEGORY, "lte", "SC"), "unsupported operator"),
        (leaf("age", "eq", "18"), "invalid operand"),
        (leaf(INCOME, "lte", True), "invalid operand"),
        (leaf(INCOME, "lte", float("inf")), "invalid operand"),
        (leaf(INCOME, "lte", float("nan")), "invalid operand"),
        (leaf(CATEGORY, "in", ["INVALID"]), "invalid operand"),
        (leaf(STATE, "eq", "WB\n"), "invalid operand"),
        ({"not": [leaf(STATE, "eq", "WB")]}, "must be an object"),
        ({"preference": "", "source": "Text"}, "requires text and a source"),
        ({"discretion": "Discretion", "source": None}, "requires text and a source"),
        ({"needs_human_review": "Review", "source": "Text"}, "requires human review"),
        ({"all": []}, "at least one child"),
        ({"any": {}}, "at least one child"),
    ],
)
def test_unsupported_or_malformed_rules_fail_even_when_fact_is_missing(rule, message):
    with pytest.raises(UnsupportedRuleError, match=message):
        evaluate({}, {"rule": rule}, DATE)


@pytest.mark.parametrize(
    ("group", "facts", "unsupported", "message"),
    [
        ("any", STUDENT, leaf("issued_on.income_certificate", "issued_within", -1), "invalid operand"),
        ("all", {STATE: "MH"}, {"needs_human_review": "Review", "source": "Text"}, "requires human review"),
    ],
)
def test_unsupported_nodes_cannot_be_hidden_in_a_decided_group(group, facts, unsupported, message):
    rule = {group: [leaf(STATE, "eq", "WB"), {"any": [unsupported]}]}
    with pytest.raises(UnsupportedRuleError, match=message):
        evaluate(facts, {"rule": rule}, DATE)


@pytest.mark.parametrize("field", ["reference_date", "valid_from", "valid_to"])
def test_invalid_envelope_calendar_date_is_rejected(field):
    with pytest.raises(UnsupportedRuleError, match=f"{field} must be a valid date"):
        evaluate(SAMPLE_FACTS, {**ENVELOPE, field: "2026-02-30"}, DATE)


def test_future_fact_schema_version_is_unsupported():
    with pytest.raises(UnsupportedRuleError, match="schema version"):
        evaluate(SAMPLE_FACTS, {**ENVELOPE, "fact_schema_version": "3"}, DATE)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        (STATE, "wb"), (STATE, "WB\n"), (STATE, 23),
        (CATEGORY, "UNKNOWN"), (CATEGORY, []),
        (INCOME, True), (INCOME, "200000"), (INCOME, 200000.0),
        (INCOME, float("nan")), (INCOME, None),
        (OCCUPATION, "unknown"),
    ],
)
def test_present_malformed_facts_are_rejected(field, value):
    with pytest.raises(InvalidApplicantInput, match=f"^Invalid applicant fact: {field}[.]$"):
        evaluate({**STUDENT, field: value}, ENVELOPE, DATE)


@pytest.mark.parametrize("value", ["2026-02-29", "2026-1-01", None, "2026-11-29T00:00:00Z"])
def test_evaluation_requires_an_explicit_calendar_date(value):
    with pytest.raises(InvalidApplicantInput, match="evaluation_date"):
        evaluate(SAMPLE_FACTS, ENVELOPE, value)


def test_supported_enum_validation_matches_registry():
    registry = json.loads((CONTRACTS / "registry.json").read_text(encoding="utf-8"))
    for field in (CATEGORY, OCCUPATION):
        for value in registry["fields"][field]["allowed_values"]:
            rule = leaf(field, "eq", value)
            assert evaluate({field: value}, {"rule": rule}, DATE)["verdict"] == "eligible"


def test_evaluation_is_pure_and_returned_evidence_does_not_alias_inputs(monkeypatch):
    facts = {**STUDENT, CATEGORY: "OBC"}
    envelope = deepcopy(ENVELOPE)
    original = deepcopy((facts, envelope))

    def external_access(*args, **kwargs):
        pytest.fail("The evaluator attempted external access.")

    with monkeypatch.context() as patch:
        patch.setattr("builtins.open", external_access)
        patch.setattr(Path, "read_text", external_access)
        patch.setattr(socket, "create_connection", external_access)
        first = evaluate(facts, envelope, DATE)
        assert first == evaluate(facts, envelope, DATE)
        assert first == evaluate(facts, envelope, "2040-01-01")
    first["decided_by"][0]["value"].append("EWS")
    assert (facts, envelope) == original


@pytest.mark.parametrize(
    ("field", "op", "operand", "values", "outcomes"),
    [
        (INCOME, "lt", 250000, [249999, 250000, 250001], [True, False, False]),
        (INCOME, "lte", 250000, [249999, 250000, 250001], [True, True, False]),
        ("marks_percent", "gt", 60, [59.99, 60, 60.01], [False, False, True]),
        ("marks_percent", "gte", 60, [59.99, 60, 60.01], [False, True, True]),
        ("marks_percent", "between", [60, 100], [59, 60, 75.5, 100, 101], [False, True, True, True, False]),
        (OCCUPATION, "not_in", ["salaried"], ["agriculture", "student", "salaried"], [True, True, False]),
        ("bpl", "is_true", None, [True, False], [True, False]),
        ("bpl", "eq", False, [True, False], [False, True]),
        ("bpl", "in", [True], [True, False], [True, False]),
        ("education_level", "gte", "class_12", ["class_10", "class_12", "ug"], [False, True, True]),
        ("education_level", "between", ["class_8", "ug"], ["below_8", "class_8", "class_10", "ug", "pg"],
         [False, True, True, True, False]),
        ("disability_percent", "between", [0, 100], [0, 50, 100], [True, True, True]),
        (INCOME, "eq", 200000.0, [200000, 200001], [True, False]),
        (INCOME, "lte", 100.5, [100, 101], [True, False]),
    ],
)
def test_core_operators_cover_boundaries_and_missing(field, op, operand, values, outcomes):
    condition = leaf(field, op, operand)
    if op == "is_true":
        del condition["value"]
    envelope = {"rule": condition}
    for value, passed in zip(values, outcomes, strict=True):
        result = evaluate({field: value}, envelope, DATE)
        assert result == {
            "verdict": "eligible" if passed else "not_eligible",
            "decided_by": [{**condition, "fact": value}],
            "missing": [],
            "info": [],
        }
    assert evaluate({}, envelope, DATE) == {
        "verdict": "insufficient_data", "decided_by": [], "missing": [field], "info": [],
    }


@pytest.mark.parametrize(
    ("left", "right", "and_verdict", "or_verdict"),
    [
        (True, True, "eligible", "eligible"),
        (True, False, "not_eligible", "eligible"),
        (True, None, "insufficient_data", "eligible"),
        (False, True, "not_eligible", "eligible"),
        (False, False, "not_eligible", "not_eligible"),
        (False, None, "not_eligible", "insufficient_data"),
        (None, True, "insufficient_data", "eligible"),
        (None, False, "not_eligible", "insufficient_data"),
        (None, None, "insufficient_data", "insufficient_data"),
    ],
)
@pytest.mark.parametrize("group", ["all", "any"])
def test_complete_and_or_truth_tables(left, right, and_verdict, or_verdict, group):
    names = ("bpl", "prior_govt_subsidy")
    children = [{"field": name, "op": "is_true", "source": "Synthetic flag condition"} for name in names]
    facts = {name: value for name, value in zip(names, (left, right)) if value is not None}
    result = evaluate(facts, {"rule": {group: children}}, DATE)
    expected = and_verdict if group == "all" else or_verdict
    assert result["verdict"] == expected
    assert result["missing"] == (
        [name for name in names if name not in facts] if expected == "insufficient_data" else []
    )


@pytest.mark.parametrize(
    ("facts", "verdict", "missing", "info"),
    [
        ({"bpl": True}, "not_eligible", [], ["Evidence item 1 comes from a negated rule branch."]),
        ({"bpl": False}, "eligible", [], ["Evidence item 1 comes from a negated rule branch."]),
        ({}, "insufficient_data", ["bpl"], []),
    ],
)
def test_not_truth_table_and_evidence(facts, verdict, missing, info):
    condition = {"field": "bpl", "op": "is_true", "source": "Synthetic flag condition"}
    assert evaluate(facts, {"rule": {"not": condition}}, DATE) == {
        "verdict": verdict,
        "decided_by": [{**condition, "fact": facts["bpl"], "negated": True}] if facts else [],
        "missing": missing, "info": info,
    }
    assert evaluate(facts, {"rule": {"not": {"not": condition}}}, DATE) == evaluate(
        facts, {"rule": condition}, DATE
    )


def test_nested_not_keeps_only_relevant_missing_and_explains_decisive_branch():
    flag = {"field": "bpl", "op": "is_true", "source": "Synthetic flag condition"}
    other = leaf(CATEGORY, "in", ["ST"])
    rule = {"all": [leaf(STATE, "eq", "WB"), {"not": {"any": [flag, other, other]}}]}
    assert evaluate({STATE: "WB", "bpl": False}, {"rule": rule}, DATE)["missing"] == [CATEGORY]
    result = evaluate({STATE: "WB", "bpl": True}, {"rule": rule}, DATE)
    assert result == {
        "verdict": "not_eligible", "decided_by": [{**flag, "fact": True, "negated": True}], "missing": [],
        "info": ["Evidence item 1 comes from a negated rule branch."],
    }


def test_fin04_income_tax_payer_is_rejected_by_negated_branch():
    envelope = json.loads(
        (Path(__file__).resolve().parents[1] / "rules" / "FIN-04.json").read_text(encoding="utf-8")
    )
    facts = {
        "indian_citizen": True, "has_savings_bank_account": True, "dob": "1995-05-05",
        "income_tax_payer_ever": True,
    }
    result = evaluate(facts, envelope, DATE)
    assert result["verdict"] == "not_eligible"
    assert result["decided_by"][0]["field"] == "income_tax_payer_ever"
    assert result["decided_by"][0]["negated"] is True


@pytest.mark.parametrize("document", load()["documents"])
@pytest.mark.parametrize(("value", "verdict"), [(True, "eligible"), (False, "not_eligible"), (None, "insufficient_data")])
def test_all_registered_document_possession_fields(document, value, verdict):
    field = f"holds.{document}"
    condition = {"field": field, "op": "is_true", "source": "Synthetic document condition"}
    facts = {} if value is None else {field: value}
    assert evaluate(facts, {"rule": condition}, DATE)["verdict"] == verdict


@pytest.mark.parametrize(
    ("field", "op", "operand", "bad_fact", "bad_operand"),
    [
        (INCOME, "eq", 2, True, False),
        (CATEGORY, "in", ["SC"], 1, ["INVALID"]),
        (INCOME, "lte", 2, "1", "2"),
        (INCOME, "lt", 2, 1.0, float("inf")),
        ("marks_percent", "gt", 2, True, False),
        ("marks_percent", "gte", 2, float("nan"), []),
        ("marks_percent", "between", [0, 100], "50", [0, True]),
        (OCCUPATION, "not_in", ["salaried"], None, ["INVALID"]),
        ("bpl", "is_true", None, 1, True),
    ],
)
def test_invalid_types_for_every_core_operator(field, op, operand, bad_fact, bad_operand):
    condition = leaf(field, op, operand)
    if op == "is_true":
        del condition["value"]
    with pytest.raises(InvalidApplicantInput):
        evaluate({field: bad_fact}, {"rule": condition}, DATE)
    with pytest.raises(UnsupportedRuleError, match="invalid operand"):
        evaluate({}, {"rule": {**condition, "value": bad_operand}}, DATE)


@pytest.mark.parametrize(
    ("facts", "error"),
    [
        ({"age": 18}, "Derived applicant field cannot be supplied: age."),
        ({"favorite_color": "example"}, "Unregistered applicant field: favorite_color."),
        ({"contains private text": "example"}, "Unregistered applicant field."),
        ({"holds.random_certificate": True}, "Unregistered applicant field: holds.random_certificate."),
        ({"holds.income_certificate": 1}, "Invalid applicant fact: holds.income_certificate."),
        ({"dob": "2026-02-30"}, "Invalid applicant fact: dob."),
        ({"issued_on.income_certificate": "2026-11-29T00:00:00"}, "Invalid applicant fact: issued_on.income_certificate."),
        ({"disability_percent": 101}, "Invalid applicant fact: disability_percent."),
        ({"disability_percent": -1}, "Invalid applicant fact: disability_percent."),
        ({"land_holding_acres": float("inf")}, "Invalid applicant fact: land_holding_acres."),
    ],
)
def test_registry_validation_checks_unreferenced_facts(facts, error):
    with pytest.raises(InvalidApplicantInput) as exc:
        evaluate(facts, ENVELOPE, DATE)
    assert str(exc.value) == error


@pytest.mark.parametrize(
    "condition",
    [
        leaf("favorite_color", "eq", "blue"),
        leaf("dob", "eq", "2026-02-30"),
        leaf("bpl", "gt", 0),
        leaf(CATEGORY, "between", ["SC", "ST"]),
        leaf("education_level", "gte", 3),
        leaf("education_level", "between", ["ug", "class_10"]),
        leaf("disability_percent", "between", [0, 101]),
        leaf("marks_percent", "between", [100, 60]),
        leaf("marks_percent", "between", [60]),
        leaf("marks_percent", "between", "60,100"),
        {"field": INCOME, "op": "is_true", "source": "Synthetic condition"},
        {"field": INCOME, "op": "eq", "source": "Synthetic condition"},
        {"field": INCOME, "op": "eq", "value": 123},
        {"not": {}, "any": []},
        {"all": [leaf(INCOME, "eq", 0), None]},
    ],
)
def test_malformed_ranges_nodes_and_incompatible_operations_rejected(condition):
    with pytest.raises(UnsupportedRuleError):
        evaluate({}, {"rule": condition}, DATE)


@pytest.mark.parametrize(
    "change",
    [
        {"version": True}, {"version": "1"}, {"fact_schema_version": 1},
        {"source_hash": "missing-prefix"}, {"compiled_with": {"model": "example"}},
        {"conversions": [{"from": 1, "to": 2}]}, {"unknown_key": []},
    ],
)
def test_malformed_envelope_metadata_rejected(change):
    with pytest.raises(UnsupportedRuleError):
        evaluate(SAMPLE_FACTS, {**ENVELOPE, **change}, DATE)


def test_scheme_version_is_revision_and_compiled_envelope_requires_metadata():
    assert evaluate(SAMPLE_FACTS, {**ENVELOPE, "version": 2}, DATE) == example("eligible")
    missing_version = {key: value for key, value in ENVELOPE.items() if key != "version"}
    with pytest.raises(UnsupportedRuleError, match="metadata"):
        evaluate(SAMPLE_FACTS, missing_version, DATE)


def test_explicit_snapshot_is_isolated_from_mutation_and_uses_registry_order(monkeypatch):
    registry = load()
    registry["fields"]["education_level"]["allowed_values"] = ["ug", "class_12", "class_10"]
    selected = build_evaluator(registry)
    registry["fields"]["education_level"]["allowed_values"].reverse()
    registry["documents"].clear()
    rule = {"rule": leaf("education_level", "gt", "ug")}
    monkeypatch.setattr(Path, "read_text", lambda *args, **kwargs: pytest.fail("Unexpected registry read"))
    assert selected({"education_level": "class_12"}, rule, DATE)["verdict"] == "eligible"
    assert evaluate({"education_level": "class_12"}, rule, DATE)["verdict"] == "not_eligible"
    flag = {"field": "holds.ration_card", "op": "is_true", "source": "Synthetic condition"}
    assert selected({"holds.ration_card": True}, {"rule": flag}, DATE)["verdict"] == "eligible"


def test_registry_version_must_be_supported():
    with pytest.raises(RegistryLoadError, match="registry version"):
        build_evaluator({**load(), "version": "3"})


@pytest.mark.parametrize("name", ("indian_citizen", "income_tax_payer_ever", "has_savings_bank_account"))
def test_v2_boolean_fields_are_evaluated(name):
    rule = {"rule": {"field": name, "op": "is_true", "source": "Synthetic v2 condition"}}
    assert evaluate({name: True}, rule, DATE)["verdict"] == "eligible"
    assert evaluate({name: False}, rule, DATE)["verdict"] == "not_eligible"
    assert evaluate({}, rule, DATE)["missing"] == [name]


ISSUANCE = "issued_on.income_certificate"
POSSESSION = "holds.income_certificate"
AUTHORITY = {"discretion": "Authority approval is required.", "source": "Synthetic authority clause."}
PREFERENCE = {"preference": "Rural applicants are preferred.", "source": "Synthetic rural clause."}
PREFERENCE_NOTES = ["Rural applicants are preferred.", "Source: Synthetic rural clause."]
AUTHORITY_NOTE = "decided by the issuing authority"
PASS = leaf(STATE, "eq", "WB")
FAIL = leaf(STATE, "eq", "MH")
REVIEW = {"needs_human_review": "Synthetic review case.", "source": "Synthetic review clause."}


@pytest.mark.parametrize(
    ("dob", "evaluation", "reference", "age"),
    [
        ("2008-11-28", DATE, None, 18),
        ("2008-11-29", DATE, None, 18),
        ("2008-11-30", DATE, None, 17),
        ("1989-11-29", DATE, None, 37),
        ("2008-06-15", DATE, "2026-01-01", 17),
        ("2008-06-15", DATE, "2026-06-15", 18),
        ("2008-02-29", "2026-02-28", None, 17),
        ("2008-02-29", "2026-03-01", None, 18),
        ("2008-02-29", "2024-02-29", None, 16),
    ],
)
def test_completed_age_uses_calendar_and_reference_date(dob, evaluation, reference, age):
    condition = leaf("age", "gte", 18)
    facts = {"dob": dob}
    assert evaluate(facts, {"rule": condition, "reference_date": reference}, evaluation) == {
        "verdict": "eligible" if age >= 18 else "not_eligible",
        "decided_by": [{**condition, "fact": age}], "missing": [], "info": [],
    }
    assert facts == {"dob": dob}


@pytest.mark.parametrize(
    ("op", "operand"),
    [
        ("eq", 18), ("in", [18, 35]), ("not_in", [17, 19]), ("lt", 19),
        ("lte", 18), ("gt", 17), ("gte", 18), ("between", [18, 35]),
    ],
)
def test_age_supports_each_schema_compatible_operator(op, operand):
    condition = leaf("age", op, operand)
    result = evaluate({"dob": "2008-11-29"}, {"rule": {"all": [condition]}}, DATE)
    assert result["verdict"] == "eligible"
    assert result["decided_by"] == [{**condition, "fact": 18}]
    assert evaluate({}, {"rule": condition}, DATE)["missing"] == ["dob"]


def test_dob_after_reference_is_unresolved_and_cannot_satisfy_not():
    rule = {"not": leaf("age", "lt", 18)}
    result = evaluate(
        {"dob": "2026-04-01"}, {"rule": rule, "reference_date": "2026-01-01"}, DATE,
    )
    assert result == {
        "verdict": "insufficient_data", "decided_by": [], "missing": [],
        "info": ["Age cannot be evaluated because the date of birth is after the reference date."],
    }


def test_dob_after_evaluation_date_is_invalid_even_with_a_later_reference_date():
    with pytest.raises(InvalidApplicantInput, match="Date of birth cannot be after the evaluation date"):
        evaluate({"dob": "2026-11-30"}, {"rule": leaf("age", "eq", 0), "reference_date": "2026-12-01"}, DATE)


@pytest.mark.parametrize(
    ("issued_on", "evaluation", "months", "verdict"),
    [
        ("2026-05-30", DATE, 6, "eligible"),
        ("2026-05-29", DATE, 6, "eligible"),
        ("2026-05-28", DATE, 6, "not_eligible"),
        ("2025-01-01", DATE, 6, "not_eligible"),
        (None, DATE, 6, "insufficient_data"),
        ("2026-11-30", DATE, 6, "not_eligible"),
        (DATE, DATE, 0, "eligible"),
        ("2026-11-28", DATE, 0, "not_eligible"),
        ("2026-02-28", "2026-03-31", 1, "eligible"),
        ("2026-02-27", "2026-03-31", 1, "not_eligible"),
        ("2024-02-29", "2024-03-31", 1, "eligible"),
        ("2024-02-28", "2024-03-31", 1, "not_eligible"),
        ("2026-08-31", "2027-02-28", 6, "eligible"),
        ("2026-12-31", "2027-01-31", 1, "eligible"),
        ("2026-12-30", "2027-01-31", 1, "not_eligible"),
        ("0001-01-01", "0001-01-02", 1000000, "eligible"),
        ("2026-05-29", DATE, 6.0, "eligible"),
    ],
)
def test_calendar_certificate_boundaries_keep_original_evidence(issued_on, evaluation, months, verdict):
    condition = leaf(ISSUANCE, "issued_within", months)
    facts = {} if issued_on is None else {ISSUANCE: issued_on}
    assert evaluate(facts, {"rule": condition}, evaluation) == {
        "verdict": verdict,
        "decided_by": [] if issued_on is None else [{**condition, "fact": issued_on}],
        "missing": [ISSUANCE] if issued_on is None else [],
        "info": [],
    }


@pytest.mark.parametrize("document", load()["documents"])
def test_issued_within_resolves_each_registered_document(document):
    field = f"issued_on.{document}"
    assert evaluate({field: DATE}, {"rule": leaf(field, "issued_within", 0)}, DATE)["verdict"] == "eligible"


@pytest.mark.parametrize("operand", [-1, 1.25, True, "6", None, float("inf"), float("nan")])
def test_invalid_certificate_month_operands_cannot_be_hidden(operand):
    rule = {"any": [PASS, leaf(ISSUANCE, "issued_within", operand)]}
    with pytest.raises(UnsupportedRuleError, match="invalid operand"):
        evaluate(STUDENT, {"rule": rule}, DATE)


@pytest.mark.parametrize("field", ["dob", POSSESSION, "issued_on.random_certificate"])
def test_issued_within_requires_registered_issuance_field(field):
    with pytest.raises(UnsupportedRuleError):
        evaluate({}, {"rule": leaf(field, "issued_within", 6)}, DATE)


def test_certificate_ignores_age_reference_date():
    facts = {"dob": "2008-06-15", ISSUANCE: "2026-06-15"}
    rule = {"all": [leaf("age", "eq", 17), leaf(ISSUANCE, "issued_within", 6)]}
    result = evaluate(facts, {"rule": rule, "reference_date": "2026-01-01"}, DATE)
    assert result["verdict"] == "eligible"
    assert [item["fact"] for item in result["decided_by"]] == [17, "2026-06-15"]


@pytest.mark.parametrize(
    ("possession", "issued_on", "verdict", "missing"),
    [
        (True, "2026-06-15", "eligible", []),
        (True, "2026-05-28", "not_eligible", []),
        (True, None, "insufficient_data", [ISSUANCE]),
        (False, None, "not_eligible", []),
        (None, "2026-06-15", "insufficient_data", [POSSESSION]),
        (False, "2026-06-15", "not_eligible", []),
    ],
)
def test_certificate_possession_and_issuance_are_independent(possession, issued_on, verdict, missing):
    facts = {k: v for k, v in ((POSSESSION, possession), (ISSUANCE, issued_on)) if v is not None}
    rule = {"all": [
        {"field": POSSESSION, "op": "is_true", "source": "Synthetic possession clause."},
        leaf(ISSUANCE, "issued_within", 6),
    ]}
    result = evaluate(facts, {"rule": rule}, DATE)
    assert (result["verdict"], result["missing"]) == (verdict, missing)


@pytest.mark.parametrize("field", ["dob", ISSUANCE])
@pytest.mark.parametrize(
    ("op", "value", "verdict"),
    [
        ("eq", "2000-02-29", "eligible"), ("eq", "2000-03-01", "not_eligible"),
        ("in", ["2000-02-29"], "eligible"), ("in", ["2000-03-01"], "not_eligible"),
        ("not_in", ["2000-03-01"], "eligible"), ("not_in", ["2000-02-29"], "not_eligible"),
    ],
)
def test_date_set_comparisons_keep_original_dates(field, op, value, verdict):
    condition = leaf(field, op, value)
    result = evaluate({field: "2000-02-29"}, {"rule": condition}, DATE)
    assert result == {
        "verdict": verdict, "decided_by": [{**condition, "fact": "2000-02-29"}],
        "missing": [], "info": [],
    }


@pytest.mark.parametrize("op", ["lt", "lte", "gt", "gte", "between", "is_true"])
def test_date_field_ordering_and_boolean_operations_stay_unsupported(op):
    with pytest.raises(UnsupportedRuleError, match="unsupported operator"):
        condition = leaf(ISSUANCE, op, ["2026-01-01", DATE] if op == "between" else DATE)
        if op == "is_true":
            del condition["value"]
        evaluate({}, {"rule": condition}, DATE)


@pytest.mark.parametrize(
    ("start", "end", "evaluation", "open"),
    [
        ("2026-01-01", "2026-12-31", "2025-12-31", False),
        ("2026-01-01", "2026-12-31", "2026-01-01", True),
        ("2026-01-01", "2026-12-31", "2026-06-15", True),
        ("2026-01-01", "2026-12-31", "2026-12-31", True),
        ("2026-01-01", "2026-12-31", "2027-01-01", False),
        (None, None, DATE, True),
        (None, "2026-11-28", DATE, False),
        ("2026-11-30", None, DATE, False),
        (DATE, DATE, DATE, True),
        (None, DATE, DATE, True),
        (DATE, None, DATE, True),
    ],
)
def test_scheme_window_is_inclusive_and_supports_open_ends(start, end, evaluation, open):
    result = evaluate(STUDENT, {"rule": PASS, "valid_from": start, "valid_to": end}, evaluation)
    assert result == {
        "verdict": "eligible" if open else "not_eligible",
        "decided_by": [{**PASS, "fact": "WB"}] if open else [{
            "reason": "Scheme is not open on the evaluation date.", "evaluation_date": evaluation,
            "valid_from": start, "valid_to": end,
        }],
        "missing": [], "info": [],
    }


def test_reversed_scheme_dates_are_invalid():
    with pytest.raises(UnsupportedRuleError, match="reversed dates"):
        evaluate(STUDENT, {"rule": PASS, "valid_from": "2026-01-02", "valid_to": "2026-01-01"}, DATE)


@pytest.mark.parametrize(
    ("rule", "closing"),
    [
        ({"all": [FAIL, REVIEW]}, None),
        ({"any": [PASS, {"not": {"all": [PASS, REVIEW]}}]}, None),
        ({"not": REVIEW}, "2026-01-01"),
        ({"any": [PASS, REVIEW]}, "2026-01-01"),
    ],
)
def test_human_review_rejected_in_nested_decided_and_closed_rules(rule, closing):
    with pytest.raises(UnsupportedRuleError, match="requires human review"):
        evaluate(STUDENT, {"rule": rule, "valid_to": closing}, DATE)


def test_closed_scheme_rejects_invalid_leaves_before_suppressing_missing_facts():
    envelope = {"rule": {"all": [leaf("age", "gte", 18), leaf(ISSUANCE, "issued_within", -1)]},
                "valid_to": "2026-01-01"}
    with pytest.raises(UnsupportedRuleError, match="invalid operand"):
        evaluate({}, envelope, DATE)
    envelope["rule"]["all"].pop()
    result = evaluate({}, envelope, DATE)
    assert (result["verdict"], result["missing"]) == ("not_eligible", [])


@pytest.mark.parametrize(
    ("rule", "verdict", "missing"),
    [
        ({"all": [PASS, PREFERENCE]}, "eligible", []),
        ({"all": [FAIL, PREFERENCE]}, "not_eligible", []),
        ({"any": [FAIL, PREFERENCE]}, "not_eligible", []),
        ({"any": [PASS, {"not": PREFERENCE}]}, "eligible", []),
        ({"any": [PREFERENCE, leaf("age", "gte", 18)]}, "insufficient_data", ["dob"]),
        ({"all": [{"any": [PREFERENCE]}, PASS]}, "eligible", []),
        ({"not": {"any": [PREFERENCE]}}, "insufficient_data", []),
        (PREFERENCE, "insufficient_data", []),
    ],
)
def test_preference_is_non_gating_under_all_any_and_not(rule, verdict, missing):
    result = evaluate(STUDENT, {"rule": rule}, DATE)
    assert (result["verdict"], result["missing"], result["info"]) == (verdict, missing, PREFERENCE_NOTES)


@pytest.mark.parametrize(
    ("rule", "verdict", "missing"),
    [
        (AUTHORITY, "insufficient_data", []),
        ({"all": [PASS, AUTHORITY]}, "insufficient_data", []),
        ({"all": [FAIL, AUTHORITY]}, "not_eligible", []),
        ({"any": [PASS, AUTHORITY]}, "eligible", []),
        ({"any": [FAIL, AUTHORITY]}, "insufficient_data", []),
        ({"not": AUTHORITY}, "insufficient_data", []),
        ({"any": [AUTHORITY, {"not": leaf("age", "gte", 18)}]}, "insufficient_data", ["dob"]),
    ],
)
def test_discretion_is_unknown_without_inventing_missing_fields(rule, verdict, missing):
    result = evaluate(STUDENT, {"rule": rule}, DATE)
    assert (result["verdict"], result["missing"], result["info"]) == (verdict, missing, [AUTHORITY_NOTE])


def test_preference_discretion_and_not_notes_keep_deterministic_order():
    second = {"preference": "Another preference.", "source": "Another preference."}
    rule = {"all": [PREFERENCE, {"any": [AUTHORITY, PASS]}, second, {"not": FAIL}]}
    result = evaluate(STUDENT, {"rule": rule}, DATE)
    assert result == {
        "verdict": "eligible", "decided_by": [{**PASS, "fact": "WB"}], "missing": [],
        "info": [*PREFERENCE_NOTES, AUTHORITY_NOTE, "Another preference."],
    }
    rule["all"][1] = {"all": [{"any": [AUTHORITY, FAIL]}, PASS]}
    assert evaluate(STUDENT, {"rule": rule}, DATE)["info"] == result["info"]
