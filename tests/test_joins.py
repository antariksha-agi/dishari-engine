"""Multi-file exports: loans + customers + related parties joined into the one canonical book /batch reads."""

import copy
import json
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import TEST_ADMIN_KEY
from dishari import api, registry as registry_module
from dishari.mapping import MappingError, TemplateError, apply_template, require_confirmed, validate_template
from test_api_integration import SCHEME, compile_scheme, database, synthetic_adapters, synthetic_compiler  # noqa: F401
from test_batch import post_book
from test_review import approve

DATE = "2026-11-29"
# Loan fields as registry v3 will carry them, with valid classifications. Merged over the live
# registry, so these tests read the same before and after v3 lands; contracts/registry.json is untouched.
LOAN_FIELDS = Path(__file__).resolve().parent / "fixtures" / "layouts" / "registry_loan_fields.json"
RULE = {"all": [
    {"field": "age", "op": "gte", "value": 18, "source": "The borrower must be at least 18 years old."},
    {"not": {"field": "related_party", "op": "is_true",
             "source": "No loan under this scheme to a related party of the bank."}},
    {"field": "farmer_total_sanctioned_inr", "op": "lte", "value": 300000,
     "source": "The total KCC limit per farmer shall not exceed Rs 3,00,000."},
]}

LOANS = ('LOAN_NO,CUST_ID,SANC_LMT,BRANCH\n'
         '000101,007,"1,20,000",B1\n'
         '000102, 007 ,"1,00,000",B1\n'
         '000103,012,"2,00,000",B2\n'
         '000104,099,"50,000",B2\n'
         '000105,7,"10,000",B3\n')
CUSTOMERS = ('CUST_ID,DOB,NAME\n'
             ' 007 ,01-02-1980,Asha Das\n'
             '7,01-01-2015,Minor Pal\n'
             '012,15-06-1975,Ravi Sen\n')
RELATED = "CUST_ID,REMARK\n012,Director\n"
CANONICAL = ("account_id,person_key,sanctioned_limit_inr,dob,related_party\n"
             "000101,007,120000,1980-02-01,false\n"
             "000102,007,100000,1980-02-01,false\n"
             "000103,012,200000,1975-06-15,true\n"
             "000104,099,50000,,false\n"
             "000105,7,10000,2015-01-01,false\n")
FILES = {"primary": LOANS, "customers": CUSTOMERS, "related": RELATED}


def template():
    return {
        "name": "cbs-joined", "source_system": "Synthetic CBS, three files", "version": 1,
        "files": [
            {"role": "primary",
             "columns": {"LOAN_NO": "account_id", "CUST_ID": "person_key", "SANC_LMT": "sanctioned_limit_inr",
                         "BRANCH": None},
             "transforms": {"sanctioned_limit_inr": {"number_format": "indian_commas"}}, "value_maps": {}},
            {"role": "customers", "columns": {"CUST_ID": None, "DOB": "dob", "NAME": None},
             "transforms": {"dob": {"date_format": "DD-MM-YYYY"}}},
            {"role": "related", "columns": {"CUST_ID": None, "REMARK": None}},
        ],
        "joins": [
            {"file": "customers", "on": ["CUST_ID", "CUST_ID"], "kind": "one_to_one"},
            {"file": "related", "on": ["CUST_ID", "CUST_ID"], "kind": "membership", "field": "related_party"},
        ],
        "required_fields": ["account_id", "sanctioned_limit_inr"],
    }


def loan_registry():
    registry = registry_module.load()
    registry["fields"].update(json.loads(LOAN_FIELDS.read_text(encoding="utf-8")))
    return registry


def canonical(applied):
    return applied.csv.replace("\r\n", "\n")


@pytest.fixture
def client(database, monkeypatch, tmp_path):  # noqa: F811
    live = json.loads(Path(registry_module._REGISTRY_PATH).read_text(encoding="utf-8"))
    live["fields"].update(json.loads(LOAN_FIELDS.read_text(encoding="utf-8")))
    path = tmp_path / "loan-registry.json"
    path.write_text(json.dumps(live), encoding="utf-8")
    monkeypatch.setattr(registry_module, "_REGISTRY_PATH", path)

    def compiler(source_text, scheme_id):
        return {**synthetic_compiler(source_text, scheme_id), "rule": RULE}

    adapters = replace(synthetic_adapters(), compiler=compiler)
    with TestClient(api.create_app(database=database, compilation=adapters)) as test_client:
        assert compile_scheme(test_client).status_code == 200
        assert approve(test_client, version=1).status_code == 200
        yield test_client


def all_columns(body_template):
    """Every column of every file, confirmed under its own file's role."""
    return {spec["role"]: list(spec["columns"]) for spec in body_template["files"]}


def save(client, body_template=None, confirmed=None):
    body_template = body_template or template()
    confirmed = all_columns(body_template) if confirmed is None else confirmed
    return client.post("/mappings", json={"template": body_template, "confirmed_columns": confirmed},
                       headers={"X-Admin-Key": TEST_ADMIN_KEY})


def post_files(client, files, **params):
    query = {"scheme_a": SCHEME, "version_a": 1, "evaluation_date": DATE, "mapping": "cbs-joined", **params}
    return client.post("/batch", params=query, json={"files": files})


# ---- apply_template ----------------------------------------------------------------------

def test_customer_dob_is_on_every_account_of_that_customer():
    applied = apply_template(FILES, template(), loan_registry())
    assert canonical(applied) == CANONICAL
    assert applied.unmapped_columns == ["BRANCH"]  # CUST_ID is used: it is the join key
    assert applied.joined == {"customers": {"unmapped_columns": ["NAME"], "unmatched_accounts": 1},
                              "related": {"unmapped_columns": ["REMARK"]}}


def test_keys_are_trimmed_text_so_leading_zeros_matter():
    # " 007 " in either file is 007; 7 is another customer (a minor), never 007.
    rows = canonical(apply_template(FILES, template(), loan_registry())).splitlines()
    assert rows[1].endswith(",1980-02-01,false") and rows[2].endswith(",1980-02-01,false")
    assert rows[5] == "000105,7,10000,2015-01-01,false"


def test_an_account_without_a_customer_row_keeps_the_row_with_the_facts_missing():
    applied = apply_template(FILES, template(), loan_registry())
    assert "000104,099,50000,,false" in canonical(applied).splitlines()


def test_a_duplicate_customer_key_lists_the_key_only():
    customers = CUSTOMERS + "012,20-07-1990,Ravi Sen Jr\n 007,03-03-1983,Other\n"
    with pytest.raises(MappingError) as caught:
        apply_template({**FILES, "customers": customers}, template(), loan_registry())
    assert caught.value.errors == [
        "File customers: Join column CUST_ID must name each key once; these keys are on more than one row: "
        "012, 007. No row was picked."]
    text = json.dumps(caught.value.errors)
    assert "1990" not in text and "Ravi" not in text and "Other" not in text


def test_a_repeated_key_in_a_membership_list_is_harmless():
    applied = apply_template({**FILES, "related": RELATED + "012,Again\n"}, template(), loan_registry())
    assert canonical(applied) == CANONICAL


def test_membership_is_false_for_unlisted_accounts_and_an_empty_list_sets_all_false():
    applied = apply_template({**FILES, "related": "CUST_ID,REMARK\n"}, template(), loan_registry())
    assert [line.rsplit(",", 1)[1] for line in canonical(applied).splitlines()[1:]] == ["false"] * 5


def test_every_file_of_the_template_must_be_given_and_no_other():
    with pytest.raises(MappingError) as caught:
        apply_template({"primary": LOANS, "customers": CUSTOMERS, "land": "x\n"}, template(), loan_registry())
    assert caught.value.errors == ["No file role land in the template.", "No file was given for role related."]


def test_bad_cells_in_a_joined_file_name_the_file_row_and_column():
    customers = CUSTOMERS.replace("15-06-1975", "1975-06-15")
    with pytest.raises(MappingError) as caught:
        apply_template({**FILES, "customers": customers}, template(), loan_registry())
    assert caught.value.errors == ["File customers: Row 4, column DOB: expected a date in DD-MM-YYYY format."]


def test_a_missing_join_column_is_an_error():
    with pytest.raises(MappingError) as caught:
        apply_template({**FILES, "related": "ID\n012\n"}, template(), loan_registry())
    assert caught.value.errors == ["File related: Join column CUST_ID is not in the export."]


# ---- validate_template -------------------------------------------------------------------

@pytest.mark.parametrize(("change", "message"), [
    (lambda t: t["joins"][1].update(field="farmer_total_sanctioned_inr"), "derived by the engine and cannot be joined"),
    (lambda t: t["files"][1]["columns"].update(NAME="farmer_total_sanctioned_inr"), "derived by the engine"),
    (lambda t: t["files"][1]["columns"].update(NAME="age"), "derived by the engine"),
    (lambda t: t["joins"][1].update(field="no_such_field"), "sets an unknown field"),
    (lambda t: t["files"][1]["columns"].update(NAME="no_such_field"), "maps to an unknown field"),
    (lambda t: (t["files"][1]["columns"].update(NAME="bpl"), t["joins"][1].update(field="bpl")),
     "Field bpl is mapped from more than one column"),
    (lambda t: t["joins"][1].update(field="dob"), "sets dob, which is not a boolean field"),
    (lambda t: t["joins"][1].update(field="sanctioned_limit_inr"), "not a boolean field"),
    (lambda t: t["files"][1]["columns"].update(NAME="sanctioned_limit_inr"), "mapped from more than one column"),
    (lambda t: t["files"][1]["columns"].update(NAME="account_id"), "account_id comes from the primary file only"),
    (lambda t: t["files"][2]["columns"].update(REMARK="bpl"), "membership list"),
    (lambda t: t["joins"][0].update(kind="many_to_one"), "group totals come from the book pre-pass"),
    (lambda t: t["joins"].pop(), "File related has no join"),
    (lambda t: t["joins"].append(copy.deepcopy(t["joins"][0])), "joined more than once"),
    (lambda t: t["joins"][0].update(file="primary"), "other than primary"),
    (lambda t: t["joins"][0].update(on=["CUSTOMER", "CUST_ID"]), "not listed in the primary file's columns"),
    (lambda t: t["joins"][0].update(on=["CUST_ID"]), r"on must be \[primary_column, file_column\]"),
    (lambda t: t["joins"][0].update(field="related_party"), "a one_to_one join does not"),
    (lambda t: t["files"][0].update(role="loans"), "One file must have role primary"),
    (lambda t: t["files"][1].update(role="Customers!"), "role must be"),
    (lambda t: t["files"][1]["transforms"].pop("dob"), "File customers: Field dob needs an explicit date_format"),
])
def test_invalid_joined_templates_are_rejected(change, message):
    bad = template()
    change(bad)
    with pytest.raises(TemplateError, match=message):
        validate_template(bad, loan_registry())


def test_required_fields_may_come_from_any_file():
    validate_template({**template(), "required_fields": ["account_id", "dob", "related_party"]}, loan_registry())


# ---- API ---------------------------------------------------------------------------------

def test_joined_files_give_the_same_flags_as_the_equivalent_canonical_book(client):
    assert save(client).status_code == 201
    joined = post_files(client, FILES)
    single = post_book(client, CANONICAL)
    assert joined.status_code == single.status_code == 200, joined.text
    assert joined.json()["rows"] == single.json()["rows"]
    assert joined.json()["summary"] == single.json()["summary"]
    verdicts = {row["account_id"]: row["verdict_a"] for row in joined.json()["rows"]}
    # 000103 is a related party; 000104 has no customer row, so no DOB: insufficient_data, still
    # listed; 000105 is customer 7 (a minor), not 007. 000101/000102 (007, Rs 2.2 lakh) pass.
    assert verdicts == {"000103": "not_eligible", "000104": "insufficient_data", "000105": "not_eligible"}
    missing = next(row for row in joined.json()["rows"] if row["account_id"] == "000104")["missing"]
    assert missing == ["dob"]
    assert joined.json()["mapping"] == {
        "name": "cbs-joined", "version": 1, "unmapped_columns": ["BRANCH"],
        "joined_files": {"customers": {"unmapped_columns": ["NAME"], "unmatched_accounts": 1},
                         "related": {"unmapped_columns": ["REMARK"]}}}
    as_csv = post_files(client, FILES, format="csv")
    assert as_csv.text == post_book(client, CANONICAL, format="csv").text


def test_related_party_flag_decides_the_verdict(client):
    assert save(client).status_code == 201
    response = post_files(client, {**FILES, "related": "CUST_ID\n007\n"})
    assert response.status_code == 200
    verdicts = {row["account_id"]: row["verdict_a"] for row in response.json()["rows"]}
    assert verdicts == {"000101": "not_eligible", "000102": "not_eligible",
                        "000104": "insufficient_data", "000105": "not_eligible"}


def test_duplicate_customer_key_is_a_422_naming_the_key(client):
    assert save(client).status_code == 201
    response = post_files(client, {**FILES, "customers": CUSTOMERS + "012,20-07-1990,Ravi Sen Jr\n"})
    assert response.status_code == 422
    assert response.json()["errors"] == [
        "File customers: Join column CUST_ID must name each key once; these keys are on more than one row: "
        "012. No row was picked."]
    assert "1990" not in response.text and "Ravi" not in response.text


def test_a_multi_file_template_given_one_csv_is_a_422(client):
    assert save(client).status_code == 201
    response = post_book(client, LOANS, mapping="cbs-joined")
    assert response.status_code == 422
    assert response.json()["errors"] == ["No file was given for role customers.",
                                         "No file was given for role related."]


@pytest.mark.parametrize("body", [
    [], {"files": []}, {"files": {}}, {"files": {"primary": 1}}, {"files": {"Primary!": "x"}},
    {"files": {"primary": "x"}, "extra": 1},
])
def test_a_malformed_files_body_is_a_422(client, body):
    assert save(client).status_code == 201
    response = client.post("/batch", params={"scheme_a": SCHEME, "version_a": 1, "evaluation_date": DATE,
                                             "mapping": "cbs-joined"}, json=body)
    assert response.status_code == 422 and response.json()["error"].startswith("Body must be a JSON object")


def test_a_files_body_needs_a_mapping(client):
    # Without a mapping a JSON body is {"book": csv, "bank_profile"?}; "files" needs a mapping to join them.
    response = client.post("/batch", params={"scheme_a": SCHEME, "version_a": 1, "evaluation_date": DATE},
                           json={"files": FILES})
    assert (response.status_code, response.json()) == (
        422, {"error": 'Body must be a JSON object {"book": "<csv text>", "bank_profile": {...}}.'})


def test_a_multi_file_body_over_five_megabytes_is_a_413(client):
    assert api.MAX_BOOK_BYTES == 5 * 1024 * 1024
    assert save(client).status_code == 201
    padding = "000200,007,\"1,000\",B1\n" * (api.MAX_BOOK_BYTES // 20)
    body = json.dumps({"files": {**FILES, "primary": LOANS + padding}}).encode()
    assert len(body) > api.MAX_BOOK_BYTES
    query = {"scheme_a": SCHEME, "version_a": 1, "evaluation_date": DATE, "mapping": "cbs-joined"}
    headers = {"Content-Type": "application/json"}
    response = client.post("/batch", params=query, content=body, headers=headers)
    assert (response.status_code, response.json()) == (413, {"error": f"Book is larger than {api.MAX_BOOK_BYTES:,} bytes."})
    streamed = client.post("/batch", params=query, content=iter([body[:1024], body[1024:]]), headers=headers)
    assert streamed.status_code == 413


def test_saving_a_join_onto_a_computed_field_is_a_422_and_needs_the_admin_key(client):
    bad = template()
    bad["joins"][1]["field"] = "farmer_total_sanctioned_inr"
    response = save(client, bad)
    assert response.status_code == 422 and "derived by the engine" in response.json()["error"]
    unconfirmed = save(client, confirmed={"primary": ["LOAN_NO", "CUST_ID", "SANC_LMT", "BRANCH"],
                                          "customers": ["CUST_ID", "DOB"], "related": ["CUST_ID", "REMARK"]})
    assert unconfirmed.status_code == 422 and "File customers: Column NAME is not confirmed" in unconfirmed.json()["error"]
    no_key = client.post("/mappings", json={"template": template(), "confirmed_columns": all_columns(template())})
    assert no_key.status_code == 401
    assert client.get("/mappings").json() == []
    assert save(client).status_code == 201
    assert client.get("/mappings/cbs-joined").json()["template"] == template()


def test_suggest_works_per_file_role(client):
    response = client.post("/mappings/suggest", params={"role": "customers"}, content=CUSTOMERS.encode(),
                           headers={"Content-Type": "text/csv"})
    assert response.status_code == 200
    body = response.json()
    assert body["role"] == "customers" and "draft_template" not in body
    assert body["draft_file"]["role"] == "customers"
    assert body["draft_file"]["columns"]["DOB"] == "dob"
    assert all(item["field"] != "account_id" for entry in body["columns"] for item in entry["candidates"])
    assert "Asha" not in response.text and "1980" not in response.text
    primary = client.post("/mappings/suggest", content=LOANS.encode(), headers={"Content-Type": "text/csv"})
    assert primary.status_code == 200 and primary.json()["draft_template"]["files"][0]["role"] == "primary"
    bad = client.post("/mappings/suggest", params={"role": "Bad Role"}, content=CUSTOMERS.encode(),
                      headers={"Content-Type": "text/csv"})
    assert (bad.status_code, bad.json()) == (422, {"error": api.QUERY_ERRORS["role"]})


# ---- confirmation is per file ------------------------------------------------------------

def amt_in_two_files():
    """Both files have a column AMT, mapped to different fields."""
    both = template()
    both["files"][0]["columns"]["AMT"] = "outstanding_inr"
    both["files"][1]["columns"]["AMT"] = "annual_individual_income"
    return both


def test_a_column_confirmed_under_one_role_is_not_confirmed_in_another():
    both = amt_in_two_files()
    validate_template(both, loan_registry())
    confirmed = all_columns(both)
    confirmed["customers"].remove("AMT")
    with pytest.raises(TemplateError, match="File customers: Column AMT is not confirmed"):
        require_confirmed(both, confirmed)  # primary's AMT does not stand in for the customers' AMT
    confirmed = all_columns(both)
    confirmed["primary"].remove("AMT")
    with pytest.raises(TemplateError, match="^Column AMT is not confirmed"):
        require_confirmed(both, confirmed)
    require_confirmed(both, all_columns(both))


def test_saving_fails_until_amt_is_confirmed_in_both_files(client):
    both = amt_in_two_files()
    only_primary, only_customers = all_columns(both), all_columns(both)
    only_primary["customers"].remove("AMT")
    only_customers["primary"].remove("AMT")
    response = save(client, both, only_primary)
    assert response.status_code == 422 and response.json()["error"].startswith("File customers: Column AMT is not confirmed")
    response = save(client, both, only_customers)
    assert response.status_code == 422 and response.json()["error"].startswith("Column AMT is not confirmed")
    assert client.get("/mappings").json() == []
    assert save(client, both).status_code == 201


def test_a_flat_list_is_only_for_a_single_file_template(client):
    flat = sorted({column for columns in all_columns(template()).values() for column in columns})
    response = save(client, confirmed=flat)
    assert response.status_code == 422 and "confirmed_columns must be an object" in response.json()["error"]
    single = {**template(), "name": "loans-only", "joins": [], "files": [template()["files"][0]]}
    assert save(client, single, list(single["files"][0]["columns"])).status_code == 201
    assert save(client, {**single, "name": "loans-only-2"}, {"primary": list(single["files"][0]["columns"])}).status_code == 201


@pytest.mark.parametrize(("confirmed", "status", "message"), [
    ({**all_columns(template()), "land": ["KHATA"]}, 422, "confirmed_columns names land, which is not a file role"),
    ({**all_columns(template()), "Bad Role": ["X"]}, 422, "confirmed_columns names a role the template does not have"),
    ({"primary": "LOAN_NO"}, 422, "confirmed_columns must be an object"),
    ({"primary": [1]}, 422, "confirmed_columns must be an object"),
])
def test_malformed_or_unknown_confirmed_roles_are_rejected(client, confirmed, status, message):
    response = save(client, confirmed=confirmed)
    assert response.status_code == status and response.json()["error"].startswith(message)
    assert client.get("/mappings").json() == []
