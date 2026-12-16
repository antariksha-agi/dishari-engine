"""DMN 1.3 export: well-formed, faithful to Dishari, refuses what it cannot express, never drops a condition."""

import copy
import itertools
import json
import re
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dishari import api
from dishari.dmn import DMN_NS, DmnExportRefused, dmn_variable, to_dmn
from dishari.evaluate import build_evaluator
from dishari.registry import load as load_live
from test_api_integration import SCHEME, compile_approved, compile_scheme, synthetic_adapters
from test_db import approve, scheme_record, store
from test_review import database  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parents[1]
# A fixed registry with no provenance rules, so the DMN translation stays covered whatever provenance
# the live registry adds. Live v3 puts min_source/max_age_days on income_tax_payer_ever, which DMN
# cannot express: see test_api_refuses_fin04_under_the_live_registry_naming_provenance.
FIXTURE_REGISTRY = json.loads((ROOT / "tests" / "fixtures" / "registry_dmn.json").read_text(encoding="utf-8"))


def load():
    return copy.deepcopy(FIXTURE_REGISTRY)

APY = json.loads((ROOT / "rules" / "FIN-04.json").read_text(encoding="utf-8"))
N = {"d": DMN_NS}
DAY = "2026-12-02"


def parse(xml):
    return ET.fromstring(xml.encode("utf-8"))


def table_of(xml):
    root = parse(xml)
    decisions = root.findall("d:decision", N)
    assert len(decisions) == 1
    tables = decisions[0].findall("d:decisionTable", N)
    assert len(tables) == 1
    return tables[0]


def inputs(table):
    return [(clause.get("label"), clause.find("d:inputExpression", N).get("typeRef"),
             clause.find("d:inputExpression/d:text", N).text) for clause in table.findall("d:input", N)]


def rows(table):
    return [([entry.find("d:text", N).text for entry in rule.findall("d:inputEntry", N)],
             rule.find("d:outputEntry/d:text", N).text,
             rule.find("d:annotationEntry/d:text", N).text) for rule in table.findall("d:rule", N)]


def envelope(rule, **extra):
    return {"rule": rule, **extra}


def leaf(field, op, value=None, source="Clause."):
    node = {"field": field, "op": op, "source": source}
    if value is not None:
        node["value"] = value
    return node


# --- a tiny interpreter for exactly the FEEL cells the exporter writes -------------

def _feel_literal(text):
    text = text.strip()
    if text in ("true", "false"):
        return text == "true"
    if text == "null":
        return None
    if text.startswith('"'):
        return json.loads(text)
    return float(text)


def _split(text):
    return [part for part in re.split(r',\s*(?=(?:[^"]*"[^"]*")*[^"]*$)', text) if part.strip()]


def _matches(cell, value):
    cell = cell.strip()
    if cell == "-":
        return True
    if cell.startswith("not(") and cell.endswith(")"):
        return not _matches(cell[4:-1], value)
    for test in _split(cell):
        test = test.strip()
        if test == "null":
            if value is None:
                return True
            continue
        if value is None:
            continue
        if test.startswith("["):
            low, high = test[1:-1].split("..")
            if float(low) <= value <= float(high):
                return True
            continue
        found = re.fullmatch(r"(<=|>=|<|>) (.+)", test)
        if found:
            bound = float(found[2])
            if {"<": value < bound, "<=": value <= bound, ">": value > bound, ">=": value >= bound}[found[1]]:
                return True
            continue
        literal = _feel_literal(test)
        if literal == value and isinstance(literal, bool) == isinstance(value, bool):
            return True
    return False


def run_table(xml, variables):
    table = table_of(xml)
    assert table.get("hitPolicy") == "FIRST"
    names = [clause.find("d:inputExpression/d:text", N).text for clause in table.findall("d:input", N)]
    for cells, output, _ in rows(table):
        if all(_matches(cell, variables.get(name)) for cell, name in zip(cells, names)):
            return json.loads(output)
    raise AssertionError("no row matched; the catch-all row is missing")


def age_on(dob, on):
    born, day = date.fromisoformat(dob), date.fromisoformat(on)
    return day.year - born.year - ((day.month, day.day) < (born.month, born.day))


def dmn_inputs(facts, on):
    variables = {dmn_variable(name): value for name, value in facts.items() if name != "dob"}
    if "dob" in facts:
        variables["age"] = age_on(facts["dob"], on)
    return variables


# --- APY ----------------------------------------------------------------------------

def test_apy_exports_well_formed_dmn_with_inputs_range_and_exclusion_row():
    xml = to_dmn(APY, load(), name="Atal Pension Yojana")
    root = parse(xml)
    assert root.tag == f"{{{DMN_NS}}}definitions"
    decision = root.find("d:decision", N)
    assert decision.get("name") == "Atal Pension Yojana"
    table = table_of(xml)
    assert table.get("hitPolicy") == "FIRST"
    assert sorted(inputs(table)) == sorted([
        ("indian_citizen", "boolean", "indian_citizen"),
        ("has_savings_bank_account", "boolean", "has_savings_bank_account"),
        ("age", "number", "age"),
        ("income_tax_payer_ever", "boolean", "income_tax_payer_ever"),
    ])
    output = table.find("d:output", N)
    assert (output.get("name"), output.get("typeRef")) == ("verdict", "string")
    assert table.find("d:annotation", N).get("name") == "source"

    labels = [label for label, _, _ in inputs(table)]
    table_rows = rows(table)
    exclusion, eligible, unknown, catch_all = table_rows
    assert exclusion[1] == '"not_eligible"'
    assert exclusion[0][labels.index("income_tax_payer_ever")] == "true"
    assert [cell for i, cell in enumerate(exclusion[0]) if labels[i] != "income_tax_payer_ever"] == ["-"] * 3
    assert eligible[1] == '"eligible"'
    assert eligible[0][labels.index("age")] == "[18..40]"
    assert eligible[0][labels.index("income_tax_payer_ever")] == "false"
    assert eligible[0][labels.index("indian_citizen")] == "true"
    assert unknown[1] == '"insufficient_data"'
    assert unknown[0][labels.index("age")] == "[18..40], null"
    assert unknown[0][labels.index("income_tax_payer_ever")] == "false, null"
    assert unknown[2].startswith("Missing input: ")
    assert catch_all == (["-"] * 4, '"not_eligible"', "No eligible row matched.")
    values = output.find("d:outputValues/d:text", N).text
    assert values == '"eligible","not_eligible","insufficient_data"'

    age_input = table.findall("d:input", N)[labels.index("age")]
    assert "computes it from dob" in age_input.find("d:description", N).text
    assert "insufficient_data" in decision.find("d:description", N).text


def test_every_source_clause_appears_as_an_annotation():
    table = table_of(to_dmn(APY, load()))
    annotations = "\n".join(note for _, _, note in rows(table))
    sources = {node["source"] for node in APY["rule"]["all"] if "source" in node}
    sources.add(APY["rule"]["all"][3]["not"]["source"])
    for source in sources:
        assert source in annotations
    assert "NOT: Provided that from 1st October,2022" in annotations
    assert rows(table)[0][2].startswith("Exclusion: Provided that")


def test_age_note_uses_the_reference_date_when_the_scheme_has_one():
    xml = to_dmn({**APY, "reference_date": "2025-04-01"}, load())
    assert "whole years at the scheme reference date 2025-04-01" in xml


def test_output_is_identical_across_runs():
    first = to_dmn(copy.deepcopy(APY), load())
    assert all(to_dmn(copy.deepcopy(APY), load()) == first for _ in range(3))


def applicants_with_missing(**choices):
    """Every combination of the given values, with None meaning the fact is missing."""
    names = list(choices)
    for values in itertools.product(*(list(options) + [None] for options in choices.values())):
        yield {name: value for name, value in zip(names, values) if value is not None}


def assert_same_verdicts(rule, facts_list):
    evaluate = build_evaluator(load())
    xml = to_dmn(rule, load())
    seen = set()
    for facts in facts_list:
        expected = evaluate(facts, rule, DAY)["verdict"]
        assert run_table(xml, dmn_inputs(facts, DAY)) == expected, facts
        seen.add(expected)
    return seen


def test_apy_table_agrees_with_dishari_including_missing_facts():
    seen = assert_same_verdicts(APY, applicants_with_missing(
        dob=("1996-04-12", "2008-12-03", "2008-12-02", "1985-12-02", "1985-12-03", "1976-01-01"),
        indian_citizen=(True, False), has_savings_bank_account=(True, False), income_tax_payer_ever=(True, False)))
    assert seen == {"eligible", "not_eligible", "insufficient_data"}


def test_a_false_fact_or_a_true_branch_beats_a_missing_one():
    # Age 50 decides APY even with the account fact missing, as evaluate() does.
    facts = {"dob": "1976-01-01", "indian_citizen": True, "income_tax_payer_ever": False}
    assert run_table(to_dmn(APY, load()), dmn_inputs(facts, DAY)) == "not_eligible"
    # One true `any` branch decides even when the other branch's fact is missing.
    wb = json.loads((ROOT / "contracts/examples/wb-post-matric-sc.envelope.json").read_text(encoding="utf-8"))
    facts = {"state_of_residence": "WB", "social_category": "SC", "annual_family_income": 1}
    assert run_table(to_dmn(wb, load()), dmn_inputs(facts, DAY)) == "eligible"
    # Unknown only when nothing decides.
    assert run_table(to_dmn(APY, load()), dmn_inputs({"dob": "1996-04-12"}, DAY)) == "insufficient_data"


# --- semantics on any / not / enums ---------------------------------------------------

NESTED = envelope({"all": [
    {"any": [leaf("annual_family_income", "lte", 250000), leaf("parent_occupation", "eq", "agriculture")]},
    {"not": {"all": [leaf("bpl", "is_true"), leaf("disability_percent", "between", [40, 100])]}},
    {"not": leaf("social_category", "in", ["GEN", "EWS"])},
    leaf("education_level", "gte", "class_12"),
    leaf("state_of_residence", "not_in", ["DL"]),
]})


def test_any_not_and_ordered_enum_agree_with_dishari_on_every_applicant_including_missing_facts():
    table_rows = rows(table_of(to_dmn(NESTED, load())))
    outputs = [output for _, output, _ in table_rows]
    assert outputs.count('"eligible"') == 4  # any(2) x not-all(2)
    # 4 terms; the not("DL", null) cell cannot share a list with null, so each term has 2 alternatives.
    assert outputs.count('"insufficient_data"') == 8
    facts_list = list(applicants_with_missing(
        annual_family_income=(250000, 250001), parent_occupation=("agriculture", "labour"), bpl=(True, False),
        disability_percent=(39, 40, 100), social_category=("GEN", "SC"),
        education_level=("class_10", "class_12", "phd"), state_of_residence=("DL", "WB")))
    assert len(facts_list) == 3 * 3 * 3 * 4 * 3 * 4 * 3
    assert assert_same_verdicts(NESTED, facts_list) == {"eligible", "not_eligible", "insufficient_data"}


def test_tests_no_value_can_pass_are_still_unknown_when_missing():
    rule = envelope({"any": [leaf("state_of_residence", "in", []), {"not": leaf("gender", "not_in", [])}]})
    seen = assert_same_verdicts(rule, applicants_with_missing(state_of_residence=("WB",), gender=("male",)))
    assert seen == {"not_eligible", "insufficient_data"}


def test_same_field_twice_in_one_row_gets_a_second_column():
    rule = envelope({"all": [leaf("annual_family_income", "gte", 1000), leaf("annual_family_income", "lt", 5000)]})
    table = table_of(to_dmn(rule, load()))
    assert [label for label, _, _ in inputs(table)] == ["annual_family_income", "annual_family_income (2)"]
    assert rows(table)[0][0] == [">= 1000", "< 5000"]


def test_document_fields_use_a_feel_safe_variable_name():
    table = table_of(to_dmn(envelope(leaf("holds.income_certificate", "is_true")), load()))
    assert inputs(table) == [("holds.income_certificate", "boolean", "holds__income_certificate")]


# --- refusal ------------------------------------------------------------------------

def registry_with(**changes):
    registry = load()
    for name, metadata in changes.items():
        registry["fields"][name] = metadata
    return registry


def test_a_rule_with_a_computed_field_is_refused_naming_it():
    registry = registry_with(
        person_key={"type": "string", "classification": "immutable", "label": "Person key"},
        total_limit={"type": "integer", "classification": "not_suggestible", "label": "Total limit",
                     "computed_by": "book_prepass", "group_by": "person_key", "reduce": "sum",
                     "of": "annual_family_income"},
    )
    rule = envelope({"all": [leaf("total_limit", "lte", 500000), leaf("bpl", "is_true")]})
    with pytest.raises(DmnExportRefused) as refused:
        to_dmn(rule, registry)
    assert refused.value.reasons == [
        "rule.all[0]: field total_limit is computed by the book pre-pass across a batch of rows"]


def test_refusal_lists_every_unsupported_part():
    registry = load()
    registry["fields"]["bpl"] = {**registry["fields"]["bpl"], "min_source": "bank_record"}
    rule = envelope({"all": [
        leaf("bpl", "is_true"),
        {"needs_human_review": "unclear", "source": "Some clause."},
        {"discretion": "District officer decides.", "source": "District officer decides."},
        {"any": [{"preference": "Women preferred.", "source": "Women preferred."},
                 leaf("issued_on.income_certificate", "issued_within", 6)]},
        leaf("age", "gte", 18),
    ]}, valid_to="2030-03-31")
    with pytest.raises(DmnExportRefused) as refused:
        to_dmn(rule, registry)
    reasons = refused.value.reasons
    assert len(reasons) == 6
    assert reasons[0].startswith("valid_to 2030-03-31")
    assert any("rule.all[0]" in r and "provenance rules" in r for r in reasons)
    assert any("rule.all[1]" in r and "needs_human_review" in r for r in reasons)
    assert any("rule.all[2]" in r and "discretion" in r for r in reasons)
    assert any("rule.all[3].any[0]" in r and "preference" in r for r in reasons)
    assert any("rule.all[3].any[1]" in r and "issued_within" in r for r in reasons)
    assert not any(r.startswith("rule.all[4]") for r in reasons)  # age itself is supported


def test_invalid_operands_are_refused_by_dishari_own_validation():
    with pytest.raises(DmnExportRefused) as refused:
        to_dmn(envelope(leaf("age", "between", [40, 18])), load())
    assert refused.value.reasons == ["rule: Rule range has reversed bounds."]


# --- escaping -----------------------------------------------------------------------

def test_special_characters_are_escaped():
    source = 'Income < Rs. 2,50,000 & "rural" > urban — \\ <b>bold</b>\x0c end'
    rule = envelope({"all": [leaf("state_of_residence", "eq", "WB", source=source),
                             leaf("annual_family_income", "lt", 250000, source=source)]},
                    **{key: value for key, value in APY.items() if key != "rule"})
    rule["scheme_id"] = 'a&b"<c>'
    xml = to_dmn(rule, load(), name='Scheme <"A&B">')
    assert "<b>" not in xml and "\x0c" not in xml
    root = parse(xml)  # raises if anything is unescaped
    assert root.find("d:decision", N).get("name") == 'Scheme <"A&B">'
    assert root.find("d:decision", N).get("id") == "decision_a_b__c_"
    table = table_of(xml)
    expected = 'Income < Rs. 2,50,000 & "rural" > urban — \\ <b>bold</b> end'
    assert rows(table)[0][2] == expected
    assert rows(table)[0][0] == ['"WB"', "< 250000"]


def test_feel_string_literals_escape_quotes_and_backslashes():
    registry = registry_with(nickname={"type": "string", "classification": "immutable", "label": "Nickname"})
    table = table_of(to_dmn(envelope(leaf("nickname", "eq", 'say "hi" \\ now')), registry))
    cell = rows(table)[0][0][0]
    assert cell == '"say \\"hi\\" \\\\ now"'
    assert json.loads(cell) == 'say "hi" \\ now'


# --- API ----------------------------------------------------------------------------

@pytest.fixture
def client(database):  # noqa: F811
    with TestClient(api.create_app(database=database, compilation=synthetic_adapters())) as test_client:
        yield test_client


def test_api_exports_an_approved_revision(client):
    compile_approved(client)
    response = client.get(f"/schemes/{SCHEME}/1/dmn")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/xml")
    assert response.headers["content-disposition"] == f'attachment; filename="{SCHEME}-v1.dmn"'
    table = table_of(response.text)
    assert [label for label, _, _ in inputs(table)] == [
        "state_of_residence", "social_category", "annual_family_income", "parent_occupation"]
    assert parse(response.text).find("d:decision", N).get("name") == "Synthetic Scholarship"


def test_api_refuses_an_unapproved_version_with_its_review_state(client):
    assert compile_scheme(client).status_code == 200
    response = client.get(f"/schemes/{SCHEME}/1/dmn")
    assert response.status_code == 409
    assert response.json() == {"error": "Scheme is not live: awaiting officer approval.",
                               "review_state": "awaiting_approval"}


def test_api_unknown_version_is_404(client):
    compile_approved(client)
    assert client.get(f"/schemes/{SCHEME}/2/dmn").status_code == 404
    assert client.get(f"/schemes/{SCHEME}/0/dmn").status_code == 422


def test_api_refuses_fin04_under_the_live_registry_naming_provenance(client, database):  # noqa: F811
    assert "min_source" in load_live()["fields"]["income_tax_payer_ever"]
    store(database, scheme_record(rule=APY["rule"]))
    approve(database)
    response = client.get(f"/schemes/{scheme_record()['scheme_id']}/1/dmn")
    assert response.status_code == 422
    body = response.json()
    assert body["error"] == "Rule cannot be exported to DMN."
    assert body["reasons"] == [
        "rule.all[3].not: field income_tax_payer_ever has provenance rules (min_source/max_age_days); "
        "Dishari drops facts that fail them"]


def test_api_returns_422_with_reasons_when_the_rule_cannot_be_exported(client, monkeypatch):
    compile_approved(client)
    registry = load()
    registry["fields"]["social_category"] = {**registry["fields"]["social_category"], "max_age_days": 365}
    monkeypatch.setattr(api, "load_registry", lambda: copy.deepcopy(registry))
    response = client.get(f"/schemes/{SCHEME}/1/dmn")
    assert response.status_code == 422
    body = response.json()
    assert body["error"] == "Rule cannot be exported to DMN."
    assert len(body["reasons"]) == 1 and "social_category has provenance rules" in body["reasons"][0]
