"""Provenance: a fact carries its source and age; weak or stale facts count as missing, never false."""

import copy
import csv
import io
import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dishari import api, db, registry as registry_module
from dishari.batch import BookError, parse_book, to_csv
from dishari.compare import flag_rows
from dishari.evaluate import InvalidApplicantInput, build_evaluator
from dishari.prepass import book_prepass
from dishari.provenance import InvalidProvenance, apply_provenance
from dishari.registry import RegistryLoadError
from test_api_integration import SCHEME, compile_scheme, database, synthetic_adapters, synthetic_compiler  # noqa: F401
from test_db import TEST_SALT, url
from test_prepass import CAP, KCC_FIELDS, cap_rule
from test_review import approve

DATE = "2026-11-29"
TAX = "income_tax_payer_ever"
INCOME = "annual_family_income"


def days_ago(days: int) -> str:
    return (date.fromisoformat(DATE) - timedelta(days=days)).isoformat()


# ---- pure: apply_provenance + evaluate ---------------------------------------------------

FIELDS = {
    "bank_only": {"type": "boolean", "classification": "mutable", "label": "Needs a bank record",
                  "min_source": "bank_record"},
    "fresh_only": {"type": "boolean", "classification": "mutable", "label": "Needs a recent fact",
                   "max_age_days": 365},
    "plain": {"type": "integer", "classification": "mutable", "label": "No rules", "minimum": 0},
}
REGISTRY = {"version": "2", "fields": FIELDS, "document_fields": {}, "documents": []}
EVALUATE = build_evaluator(REGISTRY)


def leaf(field, op="is_true", value=None):
    node = {"field": field, "op": op, "source": f"Synthetic clause on {field}."}
    if value is not None:
        node["value"] = value
    return {"rule": node}


def run(facts, provenance, rule):
    trusted, notes = apply_provenance(facts, provenance, REGISTRY, DATE)
    result = EVALUATE(trusted, rule, DATE)
    return {**result, "info": notes + result["info"]}


def test_self_declared_fact_below_min_source_is_missing_with_a_note():
    result = run({"bank_only": True}, {"bank_only": {"source": "self_declared"}}, leaf("bank_only"))
    assert (result["verdict"], result["missing"]) == ("insufficient_data", ["bank_only"])
    assert result["info"] == ["bank_only: self_declared fact; needs source bank_record or stronger."]


def test_a_failing_fact_is_never_treated_as_false():
    # not(bank_only) would be eligible if the distrusted fact were read as false.
    rule = {"rule": {"not": leaf("bank_only")["rule"]}}
    result = run({"bank_only": True}, {"bank_only": {"source": "self_declared"}}, rule)
    assert result["verdict"] == "insufficient_data"


@pytest.mark.parametrize("source", ["bank_record", "verified_document"])
def test_bank_record_or_stronger_is_used(source):
    result = run({"bank_only": True}, {"bank_only": {"source": source}}, leaf("bank_only"))
    assert (result["verdict"], result["info"]) == ("eligible", [])


def test_missing_provenance_counts_as_failing():
    result = run({"bank_only": True}, None, leaf("bank_only"))
    assert result["missing"] == ["bank_only"]
    assert result["info"] == ["bank_only: fact with no source; needs source bank_record or stronger."]


@pytest.mark.parametrize("age, verdict", [(400, "insufficient_data"), (366, "insufficient_data"),
                                          (365, "eligible"), (364, "eligible"), (0, "eligible")])
def test_max_age_days_boundary(age, verdict):
    result = run({"fresh_only": True}, {"fresh_only": {"as_of": days_ago(age)}}, leaf("fresh_only"))
    assert result["verdict"] == verdict
    if verdict == "insufficient_data":
        assert result["missing"] == ["fresh_only"]
        assert result["info"] == [
            f"fresh_only: fact with no source is {age} days old; "
            "needs as_of within 365 days of the evaluation date."]


def test_field_without_rules_is_unchanged_with_or_without_provenance():
    rule = leaf("plain", "gte", 10)
    bare = EVALUATE({"plain": 12}, rule, DATE)
    assert run({"plain": 12}, None, rule) == bare
    assert run({"plain": 12}, {"plain": {"source": "self_declared", "as_of": days_ago(4000)}}, rule) == bare


def test_inputs_are_not_mutated():
    facts, provenance = {"bank_only": True, "plain": 1}, {"bank_only": {"source": "self_declared"}}
    before = copy.deepcopy((facts, provenance))
    trusted, _ = apply_provenance(facts, provenance, REGISTRY, DATE)
    assert trusted == {"plain": 1}
    assert (facts, provenance) == before


@pytest.mark.parametrize("provenance, message", [
    ({"nope": {"source": "bank_record"}}, "Provenance for an unregistered field: nope."),
    ({"plain": {"source": "rumour"}}, "Provenance source for plain must be one of"),
    ({"plain": {"as_of": "29-11-2026"}}, "Provenance as_of for plain must be a valid date"),
    ({"plain": {"as_of": "2026-02-30"}}, "Provenance as_of for plain must be a valid date"),
    ({"plain": {"as_of": "2026-11-30"}}, "Provenance as_of for plain cannot be after the evaluation date."),
    ({"plain": {}}, "Provenance for plain must be an object"),
    ({"plain": {"source": "bank_record", "by": "x"}}, "Provenance for plain must be an object"),
    ([], "provenance must be a JSON object."),
])
def test_invalid_provenance_is_rejected(provenance, message):
    with pytest.raises(InvalidProvenance, match=message.replace(".", r"\.").replace("(", r"\(")):
        apply_provenance({"plain": 1}, provenance, REGISTRY, DATE)


def test_removal_cannot_hide_an_invalid_value():
    with pytest.raises(InvalidApplicantInput, match="Invalid applicant fact: bank_only."):
        apply_provenance({"bank_only": "yes"}, None, REGISTRY, DATE)


# ---- registry validation -----------------------------------------------------------------

def structure(**metadata):
    field = {"type": "boolean", "classification": "mutable", "label": "Field", **metadata}
    return {"version": "2", "fields": {"field": field}, "document_fields": {}, "documents": []}


@pytest.mark.parametrize("metadata", [
    {"min_source": "self_declared"}, {"min_source": "verified_document"}, {"max_age_days": 1},
    {"min_source": "bank_record", "max_age_days": 365},
])
def test_registry_accepts_valid_provenance_rules(metadata):
    registry_module._validate_structure(structure(**metadata))


@pytest.mark.parametrize("metadata", [
    {"min_source": "rumour"}, {"min_source": None}, {"max_age_days": 0}, {"max_age_days": -5},
    {"max_age_days": True}, {"max_age_days": 365.0}, {"max_age_days": "365"},
    {"min_source": "bank_record", "applicant_supplied": False},
])
def test_registry_rejects_invalid_provenance_rules(metadata):
    with pytest.raises(ValueError):
        registry_module._validate_structure(structure(**metadata))


def test_registry_rejects_provenance_rules_on_a_computed_field():
    fields = copy.deepcopy(KCC_FIELDS)
    fields["farmer_account_count"]["max_age_days"] = 30
    with pytest.raises(ValueError):
        registry_module._validate_structure({"version": "2", "fields": fields, "document_fields": {},
                                             "documents": []})


def test_apply_provenance_rejects_an_unvalidated_bad_rule():
    bad = {**REGISTRY, "fields": {"x": {**FIELDS["plain"], "max_age_days": 0}}}
    with pytest.raises(RegistryLoadError):
        apply_provenance({"x": 1}, None, bad, DATE)


# ---- pre-pass: only trusted facts reach the book totals ----------------------------------

KCC_STALE_FIELDS = copy.deepcopy(KCC_FIELDS)
KCC_STALE_FIELDS["sanctioned_limit_inr"]["max_age_days"] = 365
KCC_REGISTRY = {"version": "2", "fields": KCC_STALE_FIELDS, "document_fields": {}, "documents": []}
KCC_BOOK = "\n".join([
    "account_id,person_key,land_parcel_id,sanctioned_limit_inr,sanctioned_limit_inr__as_of",
    f"a1,F1,P-1,120000,{days_ago(30)}",
    f"a2,F1,P-1,100000,{days_ago(400)}",
    f"b1,F2,P-2,250000,{days_ago(10)}",
]) + "\n"


def test_a_stale_amount_blanks_its_farmers_total_only():
    rows = []
    for row in parse_book(KCC_BOOK, KCC_REGISTRY):
        facts, _ = apply_provenance(row["facts"], row["provenance"], KCC_REGISTRY, DATE)
        rows.append({"id": row["id"], "facts": facts})
    prepared = book_prepass(rows, KCC_REGISTRY)
    assert [row["facts"].get("farmer_total_sanctioned_inr") for row in prepared] == [None, None, 250000]
    result = flag_rows(cap_rule(), rows, DATE, evaluator=build_evaluator(KCC_REGISTRY),
                       prepare=lambda batch: book_prepass(batch, KCC_REGISTRY))
    assert [(row["id"], row["verdict"], row["missing"]) for row in result["flagged"]] == [
        ("a1", "insufficient_data", ["farmer_total_sanctioned_inr"]),
        ("a2", "insufficient_data", ["farmer_total_sanctioned_inr"]),
    ]
    assert result["summary"]["verdicts"]["eligible"] == 1


# ---- CSV ---------------------------------------------------------------------------------

def test_parse_book_reads_provenance_columns():
    registry = registry_module.load()
    text = (f"account_id,{TAX},{TAX}__source,{TAX}__as_of,{INCOME}\n"
            f"A1,false,self_declared,{days_ago(400)},200000\n"
            "A2,true,,,\n"
            f"A3,false,bank_record,,100\n")
    rows = parse_book(text, registry)
    assert rows == [
        {"id": "A1", "facts": {TAX: False, INCOME: 200000},
         "provenance": {TAX: {"source": "self_declared", "as_of": days_ago(400)}}},
        {"id": "A2", "facts": {TAX: True}, "provenance": {}},
        {"id": "A3", "facts": {TAX: False, INCOME: 100}, "provenance": {TAX: {"source": "bank_record"}}},
    ]


def test_books_without_provenance_columns_keep_their_row_shape():
    rows = parse_book(f"account_id,{INCOME}\nA1,5\n", registry_module.load())
    assert rows == [{"id": "A1", "facts": {INCOME: 5}}]


@pytest.mark.parametrize("header, cells, message", [
    ("not_a_field__source", "bank_record", "Unknown column: not_a_field__source. Its field not_a_field"),
    (f"{TAX}__source", "rumour", "Row 2, column income_tax_payer_ever__source: expected one of"),
    (f"{TAX}__as_of", "2026-13-01", "Row 2, column income_tax_payer_ever__as_of: expected a date"),
])
def test_parse_book_rejects_bad_provenance_columns(header, cells, message):
    with pytest.raises(BookError, match=message.replace(".", r"\.")):
        parse_book(f"account_id,{header}\nA1,{cells}\n", registry_module.load())


# ---- API ---------------------------------------------------------------------------------

TAX_SOURCE = "The applicant must not be, or have been, an income-tax payer."
INCOME_SOURCE = "Annual family income must not exceed Rs 2,50,000."
TAX_RULE = {"rule": {"all": [
    {"field": TAX, "op": "eq", "value": False, "source": TAX_SOURCE},
    {"field": INCOME, "op": "lte", "value": 250000, "source": INCOME_SOURCE},
]}}
FACTS = {TAX: False, INCOME: 200000}
STALE = {TAX: {"source": "self_declared", "as_of": days_ago(400)}}
FRESH = {TAX: {"source": "bank_record", "as_of": days_ago(30)}}
DEMO_NOTE = (f"{TAX}: self_declared fact is 400 days old; needs source bank_record or stronger "
             "and as_of within 365 days of the evaluation date.")


def patch_registry(monkeypatch, tmp_path, fields):
    live = json.loads(Path(registry_module._REGISTRY_PATH).read_text(encoding="utf-8"))
    for name, extra in fields.items():
        live["fields"].setdefault(name, {}).update(extra)
    path = tmp_path / "provenance-registry.json"
    path.write_text(json.dumps(live), encoding="utf-8")
    monkeypatch.setattr(registry_module, "_REGISTRY_PATH", path)


@pytest.fixture
def api_database(tmp_path):
    return db.Database(url(tmp_path / "provenance.sqlite3"), facts_salt=TEST_SALT)


@pytest.fixture
def client(api_database, monkeypatch, tmp_path):
    """Live registry with min_source bank_record and max_age_days 365 on income_tax_payer_ever."""
    patch_registry(monkeypatch, tmp_path, {TAX: {"min_source": "bank_record", "max_age_days": 365}})

    def compiler(source_text, scheme_id):
        return {**synthetic_compiler(source_text, scheme_id), **TAX_RULE}

    adapters = replace(synthetic_adapters(), compiler=compiler)
    with TestClient(api.create_app(database=api_database, compilation=adapters)) as test_client:
        assert compile_scheme(test_client).status_code == 200
        assert approve(test_client, version=1).status_code == 200
        yield test_client


def evaluate(client, facts=FACTS, provenance=None):
    body = {"scheme_id": SCHEME, "facts": facts, "evaluation_date": DATE}
    if provenance is not None:
        body["provenance"] = provenance
    return client.post("/evaluate", json=body)


def test_api_planted_demo_stale_self_declared_fact_is_not_trusted(client, api_database):
    response = evaluate(client, provenance=STALE)
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"verdict", "decided_by", "missing", "info"}
    assert (body["verdict"], body["missing"], body["decided_by"]) == ("insufficient_data", [TAX], [])
    assert body["info"] == [DEMO_NOTE]
    [stored] = api_database.list_evaluations()
    assert (stored["verdict"], stored["missing"]) == ("insufficient_data", [TAX])


def test_api_fresh_bank_record_is_used(client):
    response = evaluate(client, provenance=FRESH)
    assert response.status_code == 200, response.text
    assert (response.json()["verdict"], response.json()["info"]) == ("eligible", [])


@pytest.mark.parametrize("provenance, message", [
    ({"no_such_field": {"source": "bank_record"}}, "Provenance for an unregistered field: no_such_field."),
    ({TAX: {"source": "rumour"}}, f"Provenance source for {TAX} must be one of"),
    ({TAX: {"as_of": "yesterday"}}, f"Provenance as_of for {TAX} must be a valid date"),
    ({TAX: {"source": "bank_record", "as_of": "2026-11-30"}},
     f"Provenance as_of for {TAX} cannot be after the evaluation date."),
    ("bank_record", "provenance must be a JSON object."),
])
def test_api_invalid_provenance_is_422_and_stores_nothing(client, api_database, provenance, message):
    response = evaluate(client, provenance=provenance)
    assert response.status_code == 422
    assert response.json()["error"].startswith(message)
    assert api_database.list_evaluations() == []


def replay(client, evaluation_id, facts=FACTS, provenance=None):
    body = {"facts": facts}
    if provenance is not None:
        body["provenance"] = provenance
    return client.post(f"/evaluations/{evaluation_id}/replay", json=body)


@pytest.mark.parametrize("provenance", [STALE, FRESH])
def test_replay_same_facts_and_provenance_is_identical(client, api_database, provenance):
    assert evaluate(client, provenance=provenance).status_code == 200
    [stored] = api_database.list_evaluations()
    response = replay(client, stored["id"], provenance=provenance)
    assert response.status_code == 200, response.text
    assert response.json()["identical"] is True


@pytest.mark.parametrize("other", [FRESH, None, {TAX: {"source": "self_declared", "as_of": days_ago(399)}}])
def test_replay_with_different_provenance_is_409(client, api_database, other):
    assert evaluate(client, provenance=STALE).status_code == 200
    [stored] = api_database.list_evaluations()
    response = replay(client, stored["id"], provenance=other)
    assert (response.status_code, response.json()) == (409, {"error": "facts do not match the stored decision"})


def test_evaluation_stored_without_provenance_hashes_and_replays_as_before(client, api_database):
    assert evaluate(client).status_code == 200
    [stored] = api_database.list_evaluations()
    # The facts-only hash every row stored before provenance existed.
    assert stored["facts_hash"] == db.hash_facts(FACTS, TEST_SALT)
    assert replay(client, stored["id"]).json()["identical"] is True
    assert replay(client, stored["id"], provenance={}).json()["identical"] is True
    assert replay(client, stored["id"], provenance=FRESH).status_code == 409


def test_provenance_hash_differs_from_the_facts_only_hash():
    assert db.hash_evaluation_input(FACTS, None, TEST_SALT) == db.hash_facts(FACTS, TEST_SALT)
    assert db.hash_evaluation_input(FACTS, {}, TEST_SALT) == db.hash_facts(FACTS, TEST_SALT)
    with_provenance = db.hash_evaluation_input(FACTS, FRESH, TEST_SALT)
    assert with_provenance != db.hash_facts(FACTS, TEST_SALT)
    assert with_provenance == db.hash_evaluation_input(dict(reversed(FACTS.items())), FRESH, TEST_SALT)


def compare_body(rows):
    return {"scheme_a": {"scheme_id": SCHEME, "version": 1}, "scheme_b": {"scheme_id": SCHEME, "version": 1},
            "rows": rows, "evaluation_date": DATE}


def test_api_compare_applies_row_provenance(client):
    rows = [{"id": "r1", "facts": FACTS, "provenance": STALE}, {"id": "r2", "facts": FACTS, "provenance": FRESH}]
    response = client.post("/compare", json=compare_body(rows))
    assert response.status_code == 200, response.text
    assert response.json()["provenance_notes"] == [{"id": "r1", "info": [DEMO_NOTE]}]
    bad = client.post("/compare", json=compare_body([{"id": "r1", "facts": FACTS,
                                                      "provenance": {TAX: {"as_of": "2027-01-01"}}}]))
    assert bad.status_code == 422
    assert bad.json()["error"] == f"Row r1: Provenance as_of for {TAX} cannot be after the evaluation date."


def test_api_compare_bad_fact_value_stays_a_row_error(client):
    rows = [{"id": "r1", "facts": {TAX: "no"}}, {"id": "r2", "facts": FACTS, "provenance": FRESH}]
    response = client.post("/compare", json=compare_body(rows))
    assert response.status_code == 200, response.text
    assert response.json()["errors"] == [{"id": "r1", "message": f"Invalid applicant fact: {TAX}."}]


def post_book(client, text, scheme=SCHEME):
    query = {"scheme_a": scheme, "version_a": 1, "evaluation_date": DATE}
    return client.post("/batch", params=query, content=text.encode("utf-8"), headers={"Content-Type": "text/csv"})


def test_api_batch_reads_provenance_columns(client):
    book = (f"account_id,{TAX},{TAX}__source,{TAX}__as_of,{INCOME}\n"
            f"A1,false,self_declared,{days_ago(400)},200000\n"
            f"A2,false,bank_record,{days_ago(364)},200000\n"
            f"A3,false,bank_record,{days_ago(365)},200000\n"
            f"A4,false,,,200000\n")
    response = post_book(client, book)
    assert response.status_code == 200, response.text
    body = response.json()
    assert [(row["account_id"], row["verdict_a"], row["missing"]) for row in body["rows"]] == [
        ("A1", "insufficient_data", [TAX]), ("A4", "insufficient_data", [TAX])]
    assert body["summary"]["verdicts"]["eligible"] == 2
    assert body["provenance_notes"] == [
        {"id": "A1", "info": [DEMO_NOTE]},
        {"id": "A4", "info": [f"{TAX}: fact with no source; needs source bank_record or stronger "
                              "and as_of within 365 days of the evaluation date."]},
    ]


def test_api_batch_rejects_provenance_for_an_unregistered_base_field(client):
    response = post_book(client, f"account_id,{INCOME},wealth__source\nA1,5,bank_record\n")
    assert response.status_code == 422
    assert response.json()["error"].startswith("Unknown column: wealth__source.")


def test_api_batch_rejects_future_as_of(client):
    response = post_book(client, f"account_id,{TAX},{TAX}__as_of\nA1,false,2026-12-01\n")
    assert (response.status_code, response.json()) == (
        422, {"error": f"Row A1: Provenance as_of for {TAX} cannot be after the evaluation date."})


@pytest.fixture
def kcc_client(database, monkeypatch, tmp_path):  # noqa: F811
    patch_registry(monkeypatch, tmp_path, {**KCC_FIELDS, "sanctioned_limit_inr": {
        **KCC_FIELDS["sanctioned_limit_inr"], "max_age_days": 365}})

    def compiler(source_text, scheme_id):
        return {**synthetic_compiler(source_text, scheme_id), **cap_rule(CAP)}

    adapters = replace(synthetic_adapters(), compiler=compiler)
    with TestClient(api.create_app(database=database, compilation=adapters)) as test_client:
        assert compile_scheme(test_client).status_code == 200
        assert approve(test_client, version=1).status_code == 200
        yield test_client


def test_api_batch_prepass_sees_only_trusted_amounts(kcc_client):
    response = post_book(kcc_client, KCC_BOOK)
    assert response.status_code == 200, response.text
    body = response.json()
    assert [(row["account_id"], row["verdict_a"], row["missing"]) for row in body["rows"]] == [
        ("a1", "insufficient_data", ["farmer_total_sanctioned_inr"]),
        ("a2", "insufficient_data", ["farmer_total_sanctioned_inr"]),
    ]
    assert body["provenance_notes"] == [{"id": "a2", "info": [
        "sanctioned_limit_inr: fact with no source is 400 days old; "
        "needs as_of within 365 days of the evaluation date."]}]


def test_api_batch_csv_notes_column(client):
    book = (f"account_id,{TAX},{TAX}__source,{TAX}__as_of,{INCOME}\n"
            f"A1,false,self_declared,{days_ago(400)},200000\n"
            f"A2,false,bank_record,{days_ago(30)},900000\n"
            f"A3,false,self_declared,{days_ago(10)},200000\n")
    response = client.post("/batch", params={"scheme_a": SCHEME, "version_a": 1, "evaluation_date": DATE,
                                             "format": "csv"},
                           content=book.encode("utf-8"), headers={"Content-Type": "text/csv"})
    assert response.status_code == 200, response.text
    lines = list(csv.DictReader(io.StringIO(response.text, newline="")))
    assert list(lines[0])[-1] == "notes"
    assert [(line["account_id"], line["verdict_a"], line["notes"]) for line in lines] == [
        ("A1", "insufficient_data", DEMO_NOTE),
        ("A2", "not_eligible", ""),
        ("A3", "insufficient_data",
         f"{TAX}: self_declared fact is 10 days old; needs source bank_record or stronger."),
    ]


def test_to_csv_joins_several_notes_and_fills_error_rows():
    rows = [{"account_id": "A1", "verdict_a": "insufficient_data", "verdict_b": None, "changed": None,
             "decided_by_a": [], "decided_by_b": None, "missing": ["x", "y"]}]
    errors = [{"account_id": "A2", "message": "Invalid applicant fact: z."}]
    text = to_csv(rows, errors, {"A1": ["x: first.", "y: second."], "A2": ["w: third."]})
    lines = list(csv.DictReader(io.StringIO(text, newline="")))
    assert [(line["account_id"], line["notes"]) for line in lines] == [
        ("A1", "x: first. | y: second."), ("A2", "w: third.")]
    assert to_csv(rows, []).splitlines()[1].endswith(",")  # No notes: an empty last cell.
