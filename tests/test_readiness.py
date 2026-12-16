"""Readiness: which approved rules a bank's fields can run, and exactly what the rest need."""

import copy
import json

import pytest

from dishari.readiness import (
    BANK_RECORD, SEPARATE_SOURCE, HeaderError, fields_from_header, fields_from_template, readiness,
)
from test_api_integration import SCHEME, database  # noqa: F401
from test_mapping import loan_registry
from test_prepass import kcc_client  # noqa: F401  live registry + KCC fields, v1 approved, v2 awaiting
from test_review import approve

SRC = "Synthetic source sentence."


def fixture_registry():
    """The loan-field registry plus a computed total, a parcel count, a membership flag and a
    field with provenance rules (registry v3 is not merged yet)."""
    registry = loan_registry()
    registry["fields"].update({
        "farmer_total_sanctioned_inr": {
            "type": "integer", "classification": "mutable", "label": "Farmer total sanctioned",
            "computed_by": "book_prepass", "group_by": "person_key", "reduce": "sum", "of": "sanctioned_limit_inr"},
        "parcel_person_count": {
            "type": "integer", "classification": "mutable", "label": "People on parcel",
            "computed_by": "book_prepass", "group_by": "land_parcel_id", "reduce": "count_distinct",
            "of": "person_key"},
        "related_party": {"type": "boolean", "classification": "immutable", "label": "Related party of the bank"},
    })
    registry["fields"]["outstanding_inr"].update(min_source="bank_record", max_age_days=30)
    return registry


def leaf(field, op="lte", value=1):
    return {"field": field, "op": op, "value": value, "source": SRC}


def scheme(scheme_id, rule, version=1, state="approved"):
    return {"scheme_id": scheme_id, "version": version, "review_state": state, "envelope": {"rule": rule}}


SCHEMES = [
    scheme("kcc-cap", leaf("farmer_total_sanctioned_inr", value=300000)),
    scheme("one-per-parcel", {"all": [leaf("parcel_person_count"), leaf("sanctioned_limit_inr", "gt", 0)]}),
    scheme("senior", leaf("age", "gte", 60)),
    scheme("no-related", {"not": {"field": "related_party", "op": "is_true", "source": SRC}}),
    scheme("low-dues", leaf("outstanding_inr", value=50000)),
]
PRIMARY = {"role": "primary", "columns": {
    "ACCT_NO": "account_id", "CUST_ID": "person_key", "SANC_LMT": "sanctioned_limit_inr", "DOB": "dob",
    "OUTSTANDING": "outstanding_inr", "CUST_NAME": None}}


def template(*files):
    return {"name": "t", "source_system": "s", "version": 1, "required_fields": [],
            "files": [copy.deepcopy(PRIMARY), *files]}


def by_id(result):
    return {entry["scheme_id"]: entry for entry in result["schemes"]}


def missing(result):
    return {entry["field"]: entry for entry in result["missing_fields"]}


def test_missing_parcel_blocks_only_the_parcel_rule():
    result = readiness(fields_from_template(template()), SCHEMES, fixture_registry())
    schemes = by_id(result)
    assert schemes["one-per-parcel"] == {"scheme_id": "one-per-parcel", "version": 1, "status": "blocked",
                                         "blocked_by": ["land_parcel_id"]}
    assert schemes["kcc-cap"]["status"] == "ready" and schemes["senior"]["status"] == "ready"
    parcel = missing(result)["land_parcel_id"]
    assert parcel == {"field": "land_parcel_id", "label": "Land parcel", "classification": "immutable",
                      "suggested_source": SEPARATE_SOURCE, "provide": ["land_parcel_id"],
                      "needed_by": ["one-per-parcel"]}


def test_computed_total_whose_of_field_is_missing_is_blocked():
    spec = template()
    del spec["files"][0]["columns"]["SANC_LMT"]
    result = readiness(fields_from_template(spec), SCHEMES, fixture_registry())
    assert by_id(result)["kcc-cap"]["blocked_by"] == ["sanctioned_limit_inr"]
    entry = missing(result)["sanctioned_limit_inr"]
    assert entry["needed_by"] == ["kcc-cap", "one-per-parcel"]
    assert entry["suggested_source"] == BANK_RECORD and entry["label"] == "Sanctioned limit"


def test_age_is_satisfied_by_dob_and_blocked_without_it():
    assert by_id(readiness({"account_id", "dob"}, SCHEMES, fixture_registry()))["senior"]["status"] == "ready"
    result = readiness({"account_id", "age"}, SCHEMES, fixture_registry())
    assert by_id(result)["senior"]["blocked_by"] == ["dob"]
    assert missing(result)["dob"]["suggested_source"] == BANK_RECORD


def test_related_party_rule_is_ready_only_when_a_related_party_list_is_joined():
    without = readiness(fields_from_template(template()), SCHEMES, fixture_registry())
    assert by_id(without)["no-related"]["blocked_by"] == ["related_party"]
    assert missing(without)["related_party"]["suggested_source"] == SEPARATE_SOURCE
    related = {"role": "related", "columns": {"CUST_ID": None}, "join": {"on": ["CUST_ID", "CUST_ID"]},
               "sets": "related_party"}
    joined = fields_from_template(template(related))
    assert "related_party" in joined
    assert by_id(readiness(joined, SCHEMES, fixture_registry()))["no-related"]["status"] == "ready"


def test_fields_from_every_file_of_a_template_count():
    customers = {"role": "customers", "columns": {"CUST_ID": None, "KHATA": "land_parcel_id"}}
    result = readiness(fields_from_template(template(customers)), SCHEMES, fixture_registry())
    assert by_id(result)["one-per-parcel"]["status"] == "ready"


@pytest.mark.parametrize("state", ["quarantined", "awaiting_approval", "rejected"])
def test_unapproved_latest_revision_is_never_listed_even_with_an_older_approval(state):
    schemes = [scheme("kcc-cap", leaf("farmer_total_sanctioned_inr")),
               scheme("kcc-cap", leaf("land_parcel_id", "eq", "x"), version=2, state=state),
               scheme("other", leaf("dob", "lte", "2000-01-01"), state=state)]
    result = readiness({"account_id"}, schemes, fixture_registry())
    assert result["schemes"] == [] and result["missing_fields"] == []
    assert result["summary"] == {"ready": 0, "blocked": 0, "needs_human_review": 0}


def test_provenance_rules_need_source_and_as_of_columns():
    available = fields_from_template(template())
    result = readiness(available, SCHEMES, fixture_registry())
    assert by_id(result)["low-dues"]["blocked_by"] == ["outstanding_inr"]
    entry = missing(result)["outstanding_inr"]
    assert entry["provide"] == ["outstanding_inr__source", "outstanding_inr__as_of"]
    assert entry["note"] == "needs outstanding_inr__source and outstanding_inr__as_of columns"

    header = fields_from_header("account_id,outstanding_inr,outstanding_inr__source\n")
    entry = missing(readiness(header, SCHEMES, fixture_registry()))["outstanding_inr"]
    assert entry["provide"] == ["outstanding_inr__as_of"]
    assert entry["note"] == "needs outstanding_inr__as_of columns"

    header = fields_from_header("account_id,outstanding_inr,outstanding_inr__source,outstanding_inr__as_of")
    assert by_id(readiness(header, SCHEMES, fixture_registry()))["low-dues"]["status"] == "ready"

    entry = missing(readiness({"account_id"}, SCHEMES, fixture_registry()))["outstanding_inr"]
    assert entry["provide"] == ["outstanding_inr", "outstanding_inr__source", "outstanding_inr__as_of"]


def test_human_review_rules_are_reported_not_ready():
    schemes = [scheme("manual", {"needs_human_review": "previous loan repaid", "source": SRC})]
    result = readiness({"account_id"}, schemes, fixture_registry())
    assert result["schemes"] == [{"scheme_id": "manual", "version": 1, "status": "needs_human_review"}]


def test_output_is_identical_across_runs_and_input_orders():
    available = fields_from_template(template())
    first = readiness(available, SCHEMES, fixture_registry())
    second = readiness(sorted(available, reverse=True), list(reversed(SCHEMES)), fixture_registry())
    assert json.dumps(first) == json.dumps(second)
    assert first["summary"] == {"ready": 2, "blocked": 3, "needs_human_review": 0}
    assert [entry["scheme_id"] for entry in first["schemes"]] == sorted(entry["scheme_id"] for entry in SCHEMES)


def test_unknown_header_columns_are_listed_and_data_rows_are_refused():
    result = readiness(fields_from_header("account_id,dob,FOO\n"), SCHEMES, fixture_registry())
    assert result["unrecognized_columns"] == ["FOO"]
    for text, message in [("", "header line"), ("account_id,dob\n1,1990-01-01\n", "without data rows"),
                          ("account_id,,dob", "blank")]:
        with pytest.raises(HeaderError, match=message):
            fields_from_header(text)


# ---- API --------------------------------------------------------------------------------

def post_header(client, text, content_type="text/csv"):
    return client.post("/readiness", content=text.encode("utf-8"), headers={"Content-Type": content_type})


def test_api_lists_only_approved_latest_revisions(kcc_client):  # noqa: F811
    response = post_header(kcc_client, "account_id,person_key\n")
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json()["schemes"] == []  # v1 approved, but the latest (v2) awaits approval

    assert approve(kcc_client, version=2).status_code == 200
    body = post_header(kcc_client, "account_id,person_key\n").json()
    assert body["schemes"] == [{"scheme_id": SCHEME, "version": 2, "status": "blocked",
                                "blocked_by": ["sanctioned_limit_inr"]}]
    assert body["missing_fields"][0]["needed_by"] == [SCHEME]
    ready = post_header(kcc_client, "﻿account_id,person_key,sanctioned_limit_inr").json()
    assert ready["schemes"][0]["status"] == "ready"


def test_api_mapping_readiness_reads_the_saved_template(kcc_client, database):  # noqa: F811
    assert approve(kcc_client, version=2).status_code == 200
    spec = template()
    del spec["files"][0]["columns"]["SANC_LMT"]
    database.save_mapping_template(spec, created_by="Synthetic Officer")
    response = kcc_client.get("/mappings/t/readiness")
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json()["schemes"][0]["blocked_by"] == ["sanctioned_limit_inr"]
    assert kcc_client.get("/mappings/nope/readiness").status_code == 404
    assert database.list_evaluations() == []


def test_api_refuses_data_rows_wrong_type_and_oversized_bodies(kcc_client):  # noqa: F811
    response = post_header(kcc_client, "account_id,dob\n0001,1990-01-01\n")
    assert response.status_code == 422 and "0001" not in response.text and "1990" not in response.text
    assert post_header(kcc_client, "account_id", content_type="application/json").status_code == 415
    from dishari.api import MAX_BODY_BYTES
    assert post_header(kcc_client, "a" * (MAX_BODY_BYTES + 1)).status_code == 413
