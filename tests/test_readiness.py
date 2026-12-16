"""Readiness: which approved rules a bank's fields can run, and exactly what the rest need."""

import copy
import json

import pytest

from dishari.batch import parse_book
from dishari.mapping import MappingError, TemplateError, apply_template, validate_template
from dishari.readiness import (
    BANK_RECORD, SEPARATE_SOURCE, HeaderError, fields_from_header, fields_from_template, readiness,
)
from test_api_integration import SCHEME, database  # noqa: F401
from test_joins import RULE as JOINED_RULE, loan_registry, template as joined_template
from test_prepass import kcc_client  # noqa: F401  live registry + KCC fields, v1 approved, v2 awaiting
from test_review import approve

SRC = "Synthetic source sentence."


def fixture_registry():
    """The v3 loan-field registry fixture plus a parcel count and provenance rules on outstanding_inr."""
    registry = loan_registry()
    registry["fields"]["parcel_person_count"] = {
        "type": "integer", "classification": "not_suggestible", "label": "People on parcel",
        "computed_by": "book_prepass", "group_by": "land_parcel_id", "reduce": "count_distinct",
        "of": "person_key"}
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
    "OUTSTANDING": "outstanding_inr", "CUST_NAME": None},
    "transforms": {"dob": {"date_format": "DD-MM-YYYY"}}, "value_maps": {}}


def template(*files, joins=(), validate=True, **primary_columns):
    """A template validate_template accepts: PRIMARY (with extra columns) plus joined files."""
    first = copy.deepcopy(PRIMARY)
    first["columns"].update(primary_columns)
    spec = {"name": "t", "source_system": "s", "version": 1, "required_fields": [],
            "files": [first, *files], **({"joins": list(joins)} if joins else {})}
    if validate:
        validate_template(spec, fixture_registry())
    return spec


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


def test_related_party_rule_is_ready_when_the_template_joins_a_related_party_list():
    """test_joins' real three-file template: loans, customers (one_to_one) and a related-party list
    (membership, "field": "related_party"), with test_joins' own rule."""
    joined = joined_template()
    validate_template(joined, loan_registry())
    rules = [scheme("joined-rule", JOINED_RULE)]
    assert fields_from_template(joined) == {"account_id", "person_key", "sanctioned_limit_inr", "dob",
                                            "related_party"}
    assert readiness(fields_from_template(joined), rules, loan_registry())["schemes"] == [
        {"scheme_id": "joined-rule", "version": 1, "status": "ready"}]

    unjoined = joined_template()
    unjoined["files"].pop()  # the related-party file and its membership join
    unjoined["joins"].pop()
    validate_template(unjoined, loan_registry())
    result = readiness(fields_from_template(unjoined), rules, loan_registry())
    assert by_id(result)["joined-rule"]["blocked_by"] == ["related_party"]
    assert missing(result)["related_party"]["suggested_source"] == SEPARATE_SOURCE


def test_fields_from_a_one_to_one_file_count():
    customers = {"role": "customers", "columns": {"CID": None, "KHATA": "land_parcel_id"}}
    spec = template(customers, joins=[{"file": "customers", "on": ["CUST_ID", "CID"], "kind": "one_to_one"}])
    assert by_id(readiness(fields_from_template(spec), SCHEMES, fixture_registry()))["one-per-parcel"]["status"] == "ready"


def test_suggested_sources_follow_the_table():
    result = readiness({"account_id"}, [scheme("mix", {"all": [
        leaf("social_category", "eq", "SC"), leaf("annual_family_income"), leaf("land_holding_acres"),
        leaf("land_parcel_id", "eq", "x"), {"field": "related_party", "op": "is_true", "source": SRC}]})],
        fixture_registry())
    assert {name: entry["suggested_source"] for name, entry in missing(result).items()} == {
        "social_category": BANK_RECORD, "annual_family_income": SEPARATE_SOURCE,
        "land_holding_acres": SEPARATE_SOURCE, "land_parcel_id": SEPARATE_SOURCE,
        "related_party": SEPARATE_SOURCE}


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


# ---- provenance columns in templates -------------------------------------------------------

PROVENANCE_COLUMNS = {"OS_SRC": "outstanding_inr__source", "OS_DATE": "outstanding_inr__as_of"}


def provenance_template(**changes):
    spec = template(validate=False, **PROVENANCE_COLUMNS)
    spec["files"][0]["transforms"]["outstanding_inr__as_of"] = {"date_format": "DD-MM-YYYY"}
    spec["files"][0]["value_maps"]["outstanding_inr__source"] = {"CBS": "bank_record", "SELF": "self_declared"}
    for key, value in changes.items():
        spec["files"][0][key] = value
    return spec


def test_a_template_with_provenance_columns_makes_the_provenance_rule_ready():
    spec = provenance_template()
    validate_template(spec, fixture_registry())
    result = readiness(fields_from_template(spec), SCHEMES, fixture_registry())
    assert by_id(result)["low-dues"]["status"] == "ready"
    assert "outstanding_inr" not in missing(result)


def test_applied_provenance_columns_are_read_by_batch_as_provenance():
    export = ("ACCT_NO,CUST_ID,SANC_LMT,DOB,OUTSTANDING,CUST_NAME,OS_SRC,OS_DATE\n"
              "0001,7,1000,01-02-1980,500,Asha,CBS,15-11-2026\n"
              "0002,8,2000,01-02-1981,600,Ravi,verified_document,\n"
              "0003,9,3000,01-02-1982,700,Gita,,\n")
    applied = apply_template({"primary": export}, provenance_template(), fixture_registry())
    assert applied.csv.splitlines()[0] == ("account_id,person_key,sanctioned_limit_inr,dob,outstanding_inr,"
                                           "outstanding_inr__source,outstanding_inr__as_of")
    rows = parse_book(applied.csv, fixture_registry())
    assert [row["provenance"] for row in rows] == [
        {"outstanding_inr": {"source": "bank_record", "as_of": "2026-11-15"}},
        {"outstanding_inr": {"source": "verified_document"}},
        {},
    ]


@pytest.mark.parametrize(("change", "message"), [
    (lambda spec: spec["files"][0]["transforms"].pop("outstanding_inr__as_of"),
     "Field outstanding_inr__as_of needs an explicit date_format"),
    (lambda spec: spec["files"][0]["columns"].update(OS_SRC="no_such_field__source"), "maps to an unknown field"),
    (lambda spec: spec["files"][0]["columns"].update(OS_SRC="outstanding_inr__origin"), "maps to an unknown field"),
    (lambda spec: spec["files"][0]["value_maps"].update(outstanding_inr__source={"CBS": "core_banking"}),
     "target not in the registry"),
    (lambda spec: spec["files"][0]["columns"].update(CUST_NAME="outstanding_inr__source"),
     "mapped from more than one column"),
])
def test_invalid_provenance_mappings_are_rejected(change, message):
    spec = provenance_template()
    change(spec)
    with pytest.raises(TemplateError, match=message):
        validate_template(spec, fixture_registry())


def test_a_bad_provenance_cell_names_the_row_and_column_never_the_value():
    export = ("ACCT_NO,CUST_ID,SANC_LMT,DOB,OUTSTANDING,CUST_NAME,OS_SRC,OS_DATE\n"
              "0001,7,1000,01-02-1980,500,Asha,ZQX,2026-11-15\n")
    with pytest.raises(MappingError) as caught:
        apply_template({"primary": export}, provenance_template(), fixture_registry())
    assert caught.value.errors == [
        "Row 2, column OS_SRC: code is not in the value map for outstanding_inr__source.",
        "Row 2, column OS_DATE: expected a date in DD-MM-YYYY format."]
    assert not any("ZQX" in error or "2026" in error for error in caught.value.errors)


def test_a_membership_join_cannot_set_a_provenance_column():
    related = {"role": "related", "columns": {"CID": None}}
    with pytest.raises(TemplateError, match="not a boolean field"):
        template(related, joins=[{"file": "related", "on": ["CUST_ID", "CID"], "kind": "membership",
                                  "field": "outstanding_inr__source"}])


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


def test_api_saves_a_template_with_a_provenance_column_and_reads_its_readiness(kcc_client):  # noqa: F811
    from conftest import ADMIN_HEADERS
    assert approve(kcc_client, version=2).status_code == 200
    spec = {"name": "with-as-of", "source_system": "s", "version": 1, "required_fields": [],
            "files": [{"role": "primary",
                       "columns": {"ACCT": "account_id", "CUST": "person_key", "LMT": "sanctioned_limit_inr",
                                   "LMT_DATE": "sanctioned_limit_inr__as_of"},
                       "transforms": {"sanctioned_limit_inr__as_of": {"date_format": "YYYY-MM-DD"}}}]}
    saved = kcc_client.post("/mappings", headers=ADMIN_HEADERS, json={
        "template": spec, "created_by": "Synthetic Officer", "confirmed_columns": list(spec["files"][0]["columns"])})
    assert saved.status_code == 201, saved.text
    body = kcc_client.get("/mappings/with-as-of/readiness").json()
    assert body["schemes"] == [{"scheme_id": SCHEME, "version": 2, "status": "ready"}]
    assert body["unrecognized_columns"] == []
