"""book_prepass: group limits (KCC Rs 3 lakh per farmer, one parcel = one benefit) as ordinary fields."""

import copy
import json
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dishari import api, registry as registry_module
from dishari.compare import compare
from dishari.evaluate import build_evaluator
from dishari.prepass import book_prepass
from dishari.registry import RegistryLoadError, computed_fields
from test_api_integration import SCHEME, compile_scheme, database, synthetic_adapters, synthetic_compiler  # noqa: F401
from test_review import approve

DATE = "2026-11-29"
CAP = 300000

KCC_FIELDS = {
    "person_key": {"type": "string", "classification": "immutable", "label": "Person key"},
    "land_parcel_id": {"type": "string", "classification": "immutable", "label": "Land parcel"},
    "sanctioned_limit_inr": {"type": "integer", "classification": "mutable", "label": "Sanctioned limit",
                             "minimum": 0},
    "farmer_total_sanctioned_inr": {
        "type": "integer", "classification": "mutable", "label": "Farmer total sanctioned",
        "applicant_supplied": False,
        "computed_by": "book_prepass", "group_by": "person_key", "reduce": "sum", "of": "sanctioned_limit_inr",
    },
    "farmer_account_count": {
        "type": "integer", "classification": "mutable", "label": "Farmer accounts",
        "computed_by": "book_prepass", "group_by": "person_key", "reduce": "count", "of": "sanctioned_limit_inr",
    },
    "parcel_person_count": {
        "type": "integer", "classification": "mutable", "label": "People on parcel",
        "computed_by": "book_prepass", "group_by": "land_parcel_id", "reduce": "count_distinct",
        "of": "person_key",
    },
    "parcel_top_sanction": {
        "type": "boolean", "classification": "mutable", "label": "Highest sanction on parcel",
        "computed_by": "book_prepass", "group_by": "land_parcel_id", "reduce": "is_max",
        "of": "sanctioned_limit_inr",
    },
}
REGISTRY = {"version": "2", "fields": KCC_FIELDS, "document_fields": {}, "documents": []}
EVALUATE = build_evaluator(REGISTRY)
SOURCE = "The total KCC limit per farmer shall not exceed Rs 3,00,000."


def cap_rule(limit=CAP):
    return {"rule": {"field": "farmer_total_sanctioned_inr", "op": "lte", "value": limit, "source": SOURCE}}


def account(row_id, person, limit, parcel="P-1"):
    facts = {"person_key": person, "land_parcel_id": parcel}
    if limit is not None:
        facts["sanctioned_limit_inr"] = limit
    return {"id": row_id, "facts": facts}


def verdicts(rows, rule=None):
    rule = rule or cap_rule()
    return {row["id"]: EVALUATE(row["facts"], rule, DATE) for row in book_prepass(rows, REGISTRY)}


def computed(rows, field):
    return {row["id"]: row["facts"].get(field) for row in book_prepass(rows, REGISTRY)}


# ---- sum: Rs 3 lakh per farmer ------------------------------------------------------------

def test_three_accounts_over_the_cap_fail_together_single_account_passes():
    rows = [account("a1", "F1", 120000), account("a2", "F1", 150000), account("a3", "F1", 150000),
            account("b1", "F2", 250000)]
    assert computed(rows, "farmer_total_sanctioned_inr") == {"a1": 420000, "a2": 420000, "a3": 420000,
                                                             "b1": 250000}
    results = verdicts(rows)
    assert {row_id: r["verdict"] for row_id, r in results.items()} == {
        "a1": "not_eligible", "a2": "not_eligible", "a3": "not_eligible", "b1": "eligible"}
    assert results["a1"]["decided_by"][0]["fact"] == 420000


@pytest.mark.parametrize(("total", "verdict"), [(300000, "eligible"), (300001, "not_eligible")])
def test_cap_boundary(total, verdict):
    rows = [account("a1", "F1", 100000), account("a2", "F1", total - 100000)]
    assert {r["verdict"] for r in verdicts(rows).values()} == {verdict}


def test_one_unknown_account_leaves_the_farmer_total_unset():
    rows = [account("a1", "F1", 100000), account("a2", "F1", None), account("b1", "F2", 100000)]
    assert computed(rows, "farmer_total_sanctioned_inr") == {"a1": None, "a2": None, "b1": 100000}
    assert computed(rows, "farmer_account_count") == {"a1": None, "a2": None, "b1": 1}
    results = verdicts(rows)
    for row_id in ("a1", "a2"):
        assert results[row_id]["verdict"] == "insufficient_data"
        assert results[row_id]["missing"] == ["farmer_total_sanctioned_inr"]
    assert results["b1"]["verdict"] == "eligible"


@pytest.mark.parametrize("bad", ["150000", True, None, float("nan"), [1]])
def test_unusable_amounts_count_as_unknown_not_zero(bad):
    rows = [account("a1", "F1", 100000), {"id": "a2", "facts": {"person_key": "F1", "sanctioned_limit_inr": bad}}]
    assert computed(rows, "farmer_total_sanctioned_inr") == {"a1": None, "a2": None}


def test_row_without_group_key_gets_no_value_and_does_not_block_others():
    rows = [account("a1", "F1", 100000), {"id": "x", "facts": {"sanctioned_limit_inr": 50000}}]
    assert computed(rows, "farmer_total_sanctioned_inr") == {"a1": 100000, "x": None}


def test_supplied_computed_value_is_overwritten_or_removed():
    faked = account("a1", "F1", 400000)
    faked["facts"]["farmer_total_sanctioned_inr"] = 1
    unknown = account("b1", "F2", None)
    unknown["facts"]["farmer_total_sanctioned_inr"] = 1
    assert computed([faked, unknown], "farmer_total_sanctioned_inr") == {"a1": 400000, "b1": None}


# ---- count_distinct and is_max: one parcel = one benefit ----------------------------------

def test_count_distinct_people_per_parcel():
    rows = [account("a1", "F1", 100000, "P-1"), account("a2", "F1", 120000, "P-1"),
            account("b1", "F2", 90000, "P-1"), account("c1", "F3", 90000, "P-2")]
    assert computed(rows, "parcel_person_count") == {"a1": 2, "a2": 2, "b1": 2, "c1": 1}


def test_is_max_marks_only_the_higher_sanction_on_a_shared_parcel():
    rows = [account("a1", "F1", 150000, "P-1"), account("b1", "F2", 90000, "P-1"),
            account("c1", "F3", 50000, "P-2")]
    assert computed(rows, "parcel_top_sanction") == {"a1": True, "b1": False, "c1": True}
    rule = {"rule": {"field": "parcel_top_sanction", "op": "is_true", "source": "One benefit per parcel."}}
    assert {k: r["verdict"] for k, r in verdicts(rows, rule).items()} == {
        "a1": "eligible", "b1": "not_eligible", "c1": "eligible"}


def test_is_max_ties_are_unknown():
    # A tie at the top leaves the whole parcel unset so an officer decides; other parcels are unaffected.
    rows = [account("a1", "F1", 150000), account("b1", "F2", 150000), account("c1", "F3", 10),
            account("d1", "F4", 90000, "P-2")]
    assert computed(rows, "parcel_top_sanction") == {"a1": None, "b1": None, "c1": None, "d1": True}
    rule = {"rule": {"field": "parcel_top_sanction", "op": "is_true", "source": "One benefit per parcel."}}
    results = verdicts(rows, rule)
    for row_id in ("a1", "b1", "c1"):
        assert results[row_id]["verdict"] == "insufficient_data"
        assert results[row_id]["missing"] == ["parcel_top_sanction"]
    assert results["d1"]["verdict"] == "eligible"


# ---- purity and determinism ---------------------------------------------------------------

def test_never_mutates_and_is_deterministic_across_runs_and_order():
    rows = [account("a1", "F1", 120000), account("a2", "F1", 150000), account("b1", "F2", None, "P-2")]
    original = copy.deepcopy(rows)
    first = book_prepass(rows, REGISTRY)
    assert rows == original
    assert [row["id"] for row in first] == ["a1", "a2", "b1"]
    assert json.dumps(first) == json.dumps(book_prepass(rows, REGISTRY))
    shuffled = book_prepass(list(reversed(rows)), REGISTRY)
    assert sorted(shuffled, key=lambda r: r["id"]) == first
    assert rows == original


def test_decimal_sum_does_not_depend_on_row_order():
    fields = {**KCC_FIELDS,
              "amount": {"type": "decimal", "classification": "mutable", "label": "Amount"},
              "total": {"type": "decimal", "classification": "mutable", "label": "Total",
                        "computed_by": "book_prepass", "group_by": "person_key", "reduce": "sum", "of": "amount"}}
    reg = {**REGISTRY, "fields": fields}
    rows = [{"id": str(i), "facts": {"person_key": "F", "amount": value}}
            for i, value in enumerate([0.1, 1e16, 0.2, -1e16])]
    totals = {book_prepass(order, reg)[0]["facts"]["total"] for order in (rows, rows[::-1], rows[1:] + rows[:1])}
    assert len(totals) == 1


def test_fits_compare_prepare_hook():
    rows = [account("a1", "F1", 120000), account("a2", "F1", 150000), account("a3", "F1", 150000)]
    result = compare(cap_rule(), cap_rule(500000), rows, DATE, evaluator=EVALUATE,
                     prepare=lambda batch: book_prepass(batch, REGISTRY))
    assert result["summary"]["transitions"] == {"not_eligible->eligible": 3}


# ---- registry validation ------------------------------------------------------------------

def _with(name, **changes):
    fields = copy.deepcopy(KCC_FIELDS)
    fields[name] = {**fields[name], **changes}
    return {k: v for k, v in fields.items()}


@pytest.mark.parametrize("fields", [
    _with("farmer_total_sanctioned_inr", group_by="nobody"),
    _with("farmer_total_sanctioned_inr", of="parcel_person_count"),  # computed from computed
    _with("farmer_total_sanctioned_inr", reduce="average"),
    _with("farmer_total_sanctioned_inr", computed_by="nightly_job"),
    _with("farmer_total_sanctioned_inr", type="boolean"),
    _with("parcel_top_sanction", type="integer"),
    _with("parcel_top_sanction", of="person_key"),
    _with("parcel_person_count", type="decimal"),
    _with("farmer_total_sanctioned_inr", derived_from="sanctioned_limit_inr"),
    {k: ({kk: vv for kk, vv in v.items() if kk != "reduce"} if k == "farmer_account_count" else v)
     for k, v in KCC_FIELDS.items()},
])
def test_invalid_computed_metadata_is_rejected(fields):
    registry = {**REGISTRY, "fields": fields}
    with pytest.raises(ValueError):
        computed_fields(fields)
    with pytest.raises(RegistryLoadError):
        build_evaluator(registry)
    with pytest.raises(RegistryLoadError):
        book_prepass([], registry)
    with pytest.raises(ValueError):
        registry_module._validate_structure(registry)


def test_document_fields_cannot_be_computed():
    template = {"type": "boolean", "classification": "mutable", "label": "Holds {document}",
                "computed_by": "book_prepass", "group_by": "person_key", "reduce": "is_max",
                "of": "sanctioned_limit_inr"}
    registry = {**REGISTRY, "document_fields": {"holds": template}, "documents": ["kcc"]}
    with pytest.raises(ValueError):
        registry_module._validate_structure(registry)
    with pytest.raises(RegistryLoadError):
        build_evaluator(registry)


def test_computed_field_is_accepted_as_a_fact_after_the_prepass_despite_applicant_supplied_false():
    facts = {"person_key": "F1", "farmer_total_sanctioned_inr": 250000}
    assert EVALUATE(facts, cap_rule(), DATE)["verdict"] == "eligible"


# ---- API: clients may not supply computed fields; /compare runs the pre-pass ---------------

@pytest.fixture
def kcc_client(database, monkeypatch, tmp_path):  # noqa: F811
    """Real registry plus the KCC fields; v1 cap 3 lakh (approved), v2 cap 5 lakh (awaiting)."""
    live = json.loads(Path(registry_module._REGISTRY_PATH).read_text(encoding="utf-8"))
    live["fields"].update(KCC_FIELDS)
    path = tmp_path / "kcc-registry.json"
    path.write_text(json.dumps(live), encoding="utf-8")
    monkeypatch.setattr(registry_module, "_REGISTRY_PATH", path)
    limits = iter([CAP, 500000])

    def compiler(source_text, scheme_id):
        return {**synthetic_compiler(source_text, scheme_id), **cap_rule(next(limits))}

    adapters = replace(synthetic_adapters(), compiler=compiler)
    with TestClient(api.create_app(database=database, compilation=adapters)) as client:
        assert compile_scheme(client).status_code == 200
        assert compile_scheme(client).status_code == 200
        assert approve(client, version=1).status_code == 200
        yield client


def compare_body(rows):
    return {"scheme_a": {"scheme_id": SCHEME, "version": 1}, "scheme_b": {"scheme_id": SCHEME, "version": 2},
            "rows": rows, "evaluation_date": DATE}


def test_api_compare_runs_the_prepass(kcc_client, database):  # noqa: F811
    rows = [account("a1", "F1", 120000), account("a2", "F1", 150000), account("a3", "F1", 150000),
            account("b1", "F2", 250000), account("c1", "F3", None)]
    response = kcc_client.post("/compare", json=compare_body(rows))
    assert response.status_code == 200, response.text
    body = response.json()
    assert [(c["id"], c["verdict_a"], c["verdict_b"]) for c in body["changes"]] == [
        ("a1", "not_eligible", "eligible"), ("a2", "not_eligible", "eligible"), ("a3", "not_eligible", "eligible")]
    assert body["summary"]["unchanged"] == 2 and body["errors"] == []
    assert database.list_evaluations() == []


def test_api_evaluate_without_book_returns_insufficient_data(kcc_client):
    assert approve(kcc_client, version=2).status_code == 200  # /evaluate uses the latest revision.
    response = kcc_client.post("/evaluate", json={
        "scheme_id": SCHEME, "facts": {"person_key": "F1", "sanctioned_limit_inr": 100000},
        "evaluation_date": DATE})
    assert response.status_code == 200, response.text
    assert response.json()["verdict"] == "insufficient_data"
    assert response.json()["missing"] == ["farmer_total_sanctioned_inr"]


def test_api_rejects_client_supplied_computed_fields(kcc_client, database):  # noqa: F811
    faked = {"person_key": "F1", "sanctioned_limit_inr": 400000, "farmer_total_sanctioned_inr": 1}
    evaluate = kcc_client.post("/evaluate", json={"scheme_id": SCHEME, "facts": faked, "evaluation_date": DATE})
    assert (evaluate.status_code, evaluate.json()) == (
        422, {"error": "Computed field cannot be supplied: farmer_total_sanctioned_inr."})
    rows = [account("a1", "F1", 100000), {"id": "a2", "facts": faked}]
    compared = kcc_client.post("/compare", json=compare_body(rows))
    assert (compared.status_code, compared.json()) == (
        422, {"error": "Computed field cannot be supplied: farmer_total_sanctioned_inr."})
    assert database.list_evaluations() == []
