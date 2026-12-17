"""Bank export layouts: suggest a mapping, confirm it, save it as a template, apply it in /batch."""

import copy
import json
import re
import socket
import sqlite3
from pathlib import Path

import pytest

from conftest import OFFICER_KEYS, TEST_ADMIN_KEY
from dishari import api, db, registry as registry_module
from dishari.mapping import (
    MappingError, TemplateError, apply_template, load_keywords, read_sample, require_confirmed,
    suggest_mapping, validate_template,
)
from test_api_integration import SCHEME, database  # noqa: F401
from test_batch import post_book
from test_prepass import DATE, kcc_client  # noqa: F401  live registry + KCC fields, v1 cap 3 lakh approved

LAYOUTS = Path(__file__).resolve().parent / "fixtures" / "layouts"
KEYWORDS = load_keywords()


def loan_registry():
    registry = registry_module.load()
    registry["fields"].update(json.loads((LAYOUTS / "loan_fields.json").read_text(encoding="utf-8")))
    return registry


def suggest(text, registry=None):
    header, rows = read_sample(text)
    return suggest_mapping(header, rows, registry or loan_registry(), KEYWORDS)


def column(result, name):
    return next(entry for entry in result["columns"] if entry["column"] == name)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Mapping is local: name lookups and outbound connections fail the test. (The event loop's own
    loopback socketpair, which Windows builds with connect, is still allowed.)"""
    def refuse(*args, **kwargs):
        raise AssertionError("network access attempted")

    real_connect = socket.socket.connect

    def loopback_only(self, address):
        if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1"):
            refuse()
        return real_connect(self, address)

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket.socket, "connect", loopback_only)


# ---- suggest_mapping ---------------------------------------------------------------------

def test_suggestions_are_ranked_top_three_with_reasons_and_a_status():
    result = suggest((LAYOUTS / "cbs_style.csv").read_text(encoding="utf-8"))
    assert [entry["column"] for entry in result["columns"]][:4] == ["ACCT_NO", "CUST_ID", "CUST_NAME", "DOB"]
    for entry in result["columns"]:
        assert entry["status"] in ("confident", "ambiguous", "unmapped")
        assert len(entry["candidates"]) <= 3
        scores = [item["score"] for item in entry["candidates"]]
        assert scores == sorted(scores, reverse=True) and all(0 <= score <= 1 for score in scores)
        assert all(item["reasons"] for item in entry["candidates"])
    dob = column(result, "DOB")
    assert dob["status"] == "confident" and dob["candidates"][0]["field"] == "dob"
    assert any("name tokens match: date, birth" in reason for reason in dob["candidates"][0]["reasons"])
    assert dob["date_formats_consistent"] == ["DD-MM-YYYY"]
    assert column(result, "ACCT_NO")["candidates"][0]["field"] == "account_id"
    assert column(result, "CUST_NAME")["status"] == "unmapped"


def test_suggestions_never_contain_cell_values():
    text = (LAYOUTS / "cbs_style.csv").read_text(encoding="utf-8")
    header, rows = read_sample(text)
    dumped = json.dumps(suggest(text))
    values = {cell for row in rows for cell in row if len(cell) >= 4}
    # A whole cell value, not digits inside a longer number such as a score (0.608 is not the cell 0.60).
    leaked = [value for value in values
              if re.search(rf"(?<!\w)(?<!\d\.){re.escape(value)}(?!\w)(?!\.\d)", dumped)]
    assert values and not leaked


def test_a_names_column_never_maps_to_an_amount_even_when_named_like_one():
    text = "ACCT_NO,SANC_AMT,LOAN_AMT\n" + "".join(
        f"{i:04d},{name},{name}\n" for i, name in enumerate(["Asha Das", "Bimal Roy", "Gita Sahu", "Hari Pal"]))
    result = suggest(text)
    amounts = {name for name, meta in loan_registry()["fields"].items() if meta["type"] in ("integer", "decimal")}
    for name in ("SANC_AMT", "LOAN_AMT"):
        assert not {item["field"] for item in column(result, name)["candidates"]} & amounts


def test_sanctioned_limit_versus_outstanding_is_ambiguous_unless_the_name_says_which():
    registry = {"version": "2", "document_fields": {}, "documents": [], "fields": {
        name: meta for name, meta in loan_registry()["fields"].items()
        if name in ("sanctioned_limit_inr", "outstanding_inr")}}
    for name in ("Amount", "LIMIT_AMT", "LOAN_BAL"):
        text = f"ACCT_NO,{name}\n" + "".join(f"{i:04d},\"1,{i}0,000\"\n" for i in range(1, 6))
        result = suggest(text, registry)
        entry = column(result, name)
        assert entry["status"] == "ambiguous"
        assert {item["field"] for item in entry["candidates"]} == {"sanctioned_limit_inr", "outstanding_inr"}
        assert any("a human must choose" in reason for reason in entry["reasons"])
        assert isinstance(result["draft_template"]["files"][0]["columns"][name], list)

    text = "ACCT_NO,SANC_LMT,OS_AMT\n" + "".join(f"{i:04d},\"1,50,000\",\"40,000\"\n" for i in range(5))
    result = suggest(text, registry)
    assert column(result, "SANC_LMT")["candidates"][0]["field"] == "sanctioned_limit_inr"
    assert column(result, "OS_AMT")["candidates"][0]["field"] == "outstanding_inr"
    assert {column(result, name)["status"] for name in ("SANC_LMT", "OS_AMT")} == {"confident"}


def test_at_most_one_column_is_confidently_account_id():
    text = "ACCT_NO,ACCOUNT_NO\n" + "".join(f"A{i:03d},B{i:03d}\n" for i in range(6))
    result = suggest(text)
    confident = [entry for entry in result["columns"]
                 if entry["status"] == "confident" and entry["candidates"][0]["field"] == "account_id"]
    assert len(confident) <= 1
    tops = [entry for entry in result["columns"] if entry["candidates"] and entry["candidates"][0]["field"] == "account_id"]
    assert len(tops) == 1 or all(entry["status"] == "ambiguous" for entry in tops)


def test_values_veto_a_field_of_another_type():
    # Dates never go to a number, and a non-unique column is never account_id.
    text = "ACCOUNT_NO,DOB\nA1,01-02-1990\nA1,03-04-1991\n"
    result = suggest(text)
    assert "account_id" not in {item["field"] for item in column(result, "ACCOUNT_NO")["candidates"]}
    assert {item["field"] for item in column(result, "DOB")["candidates"]} <= {
        name for name, meta in db.registry.load()["fields"].items() if meta["type"] == "date"} | {
        f"issued_on.{document}" for document in db.registry.load()["documents"]}


# ---- templates ---------------------------------------------------------------------------

BANK_HEADER = "ACCT_NO,CUST_ID,KHATA,SANC_LMT,DOB,CUST_NAME"
BANK_ROWS = [  # the same farmers as test_batch.BOOK, in the bank's own layout
    ("000101", "F1", "P-1", "1,20,000", "01-01-1980", "Asha Das"),
    ("000102", "F1", "P-1", "1,50,000", "01-01-1980", "Asha Das"),
    ("000103", "F1", "P-2", "1,50,000", "01-01-1980", "Asha Das"),
    ("000201", "F2", "P-3", "2,50,000", "15-08-1975", "Bimal Roy"),
    ("000301", "F3", "P-4", "1,00,000", "", "Gita Sahu"),
    ("000302", "F3", "P-4", "", "", "Gita Sahu"),
]
CANONICAL = "account_id,person_key,land_parcel_id,sanctioned_limit_inr,dob\n" + "".join(
    f"{a},{p},{k},{s.replace(',', '')},{'-'.join(reversed(d.split('-'))) if d else ''}\n"
    for a, p, k, s, d, _ in BANK_ROWS)


def bank_csv(rows=BANK_ROWS, header=BANK_HEADER, order=None):
    names = header.split(",")
    order = order or names
    lines = [",".join(order)]
    for row in rows:
        cells = dict(zip(names, row))
        lines.append(",".join(f'"{cells[name]}"' if "," in cells[name] else cells[name] for name in order))
    return "\n".join(lines) + "\n"


def template(**changes):
    base = {
        "name": "cbs-kcc", "source_system": "Synthetic CBS export", "version": 1,
        "files": [{"role": "primary",
                   "columns": {"ACCT_NO": "account_id", "CUST_ID": "person_key", "KHATA": "land_parcel_id",
                               "SANC_LMT": "sanctioned_limit_inr", "DOB": "dob", "CUST_NAME": None},
                   "transforms": {"sanctioned_limit_inr": {"number_format": "indian_commas"},
                                  "dob": {"date_format": "DD-MM-YYYY"}},
                   "value_maps": {}}],
        "required_fields": ["account_id", "sanctioned_limit_inr"],
    }
    base.update(changes)
    return base


def kcc_registry():
    return registry_module.load()  # kcc_client points the registry path at live + KCC fields


def test_apply_template_gives_canonical_csv_keeping_leading_zeros(kcc_client):  # noqa: F811
    applied = apply_template({"primary": "﻿" + bank_csv().replace(",F1,", ", F1 ,")}, template(), kcc_registry())
    assert applied.csv.replace("\r\n", "\n") == CANONICAL
    assert applied.unmapped_columns == ["CUST_NAME"]


def test_apply_template_converts_codes_booleans_and_multipliers():
    registry = loan_registry()
    spec = {"name": "t", "source_system": "s", "version": 1, "required_fields": [], "files": [{
        "role": "primary",
        "columns": {"AC": "account_id", "SEX": "gender", "BPL_FLG": "bpl", "LMT_LAKH": "sanctioned_limit_inr",
                    "AREA": "land_holding_acres", "BRANCH": None},
        "transforms": {"bpl": {"true_values": ["Y"], "false_values": ["N"]},
                       "sanctioned_limit_inr": {"number_format": "plain", "multiplier": 100000},
                       "land_holding_acres": {"number_format": "plain"}},
        "value_maps": {"gender": {"M": "male", "F": "female"}}}]}
    text = "AC,SEX,BPL_FLG,LMT_LAKH,AREA,BRANCH,EXTRA\n007,M,Y,1.5,2.50,9,x\n008,F,n,0.25,,9,x\n"
    applied = apply_template({"primary": text}, spec, registry)
    assert applied.csv.replace("\r\n", "\n") == (
        "account_id,gender,bpl,sanctioned_limit_inr,land_holding_acres\n007,male,true,150000,2.5\n008,female,false,25000,\n")
    assert applied.unmapped_columns == ["BRANCH", "EXTRA"]


@pytest.mark.parametrize(("text", "message"), [
    ("ACCT_NO,SANC_LMT,DOB\n1,\"1,000\",31-02-1990\n", "Row 2, column DOB: expected a date in DD-MM-YYYY format."),
    ("ACCT_NO,SANC_LMT,DOB\n1,\"1,000\",1990-01-31\n", "Row 2, column DOB: expected a date in DD-MM-YYYY format."),
    ("ACCT_NO,SANC_LMT,DOB\n1,\"1,200,000\",\n", "Row 2, column SANC_LMT: expected a number with Indian commas."),
    ("ACCT_NO,DOB\n1,\n", "Required field sanctioned_limit_inr has no column: column SANC_LMT is not in the export."),
    ("ACCT_NO,SANC_LMT,DOB\n1,5\n", "Row 2 has 2 cells; the header has 3."),
])
def test_apply_template_errors_name_row_and_column_never_the_value(kcc_client, text, message):  # noqa: F811
    with pytest.raises(MappingError) as caught:
        apply_template({"primary": text}, template(), kcc_registry())
    assert caught.value.errors == [message]


def test_unknown_code_is_an_error_without_the_code():
    spec = {"name": "t", "source_system": "s", "version": 1, "required_fields": [], "files": [{
        "role": "primary", "columns": {"AC": "account_id", "SEX": "gender"},
        "value_maps": {"gender": {"M": "male"}}}]}
    with pytest.raises(MappingError) as caught:
        apply_template({"primary": "AC,SEX\n1,M\n2,QZX\n"}, spec, loan_registry())
    assert caught.value.errors == ["Row 3, column SEX: code is not in the value map for gender."]


@pytest.mark.parametrize(("change", "message"), [
    (lambda t: t["files"][0]["columns"].update(SANC_LMT=["sanctioned_limit_inr", "outstanding_inr"]),
     "Column SANC_LMT is ambiguous: choose one field or null."),
    (lambda t: t["files"][0]["transforms"].pop("dob"), "Field dob needs an explicit date_format"),
    (lambda t: t["files"][0]["columns"].update(ACCT_NO=None), "Exactly one column must map to account_id."),
    (lambda t: t["files"][0]["columns"].update(CUST_NAME="account_id"), "Field account_id is mapped from more than one"),
    (lambda t: t["files"].append(copy.deepcopy(t["files"][0])), "File role appears more than once: primary"),
    (lambda t: t["files"][0]["value_maps"].update(dob={"x": "y"}), "Value map for dob"),
    (lambda t: t["files"][0]["columns"].update(CUST_NAME="farmer_total_sanctioned_inr"), "derived by the engine"),
])
def test_invalid_or_ambiguous_templates_cannot_be_saved(kcc_client, change, message):  # noqa: F811
    bad = template()
    change(bad)
    with pytest.raises(TemplateError, match=message):
        validate_template(bad, kcc_registry())


def test_the_draft_template_from_a_suggestion_cannot_be_saved_as_is():
    result = suggest((LAYOUTS / "coop_excel.csv").read_text(encoding="utf-8"))
    draft = {**result["draft_template"], "name": "coop", "source_system": "Coop Excel"}
    with pytest.raises(TemplateError):
        validate_template(draft, loan_registry())


def test_every_column_must_be_confirmed(kcc_client):  # noqa: F811
    require_confirmed(template(), list(template()["files"][0]["columns"]))
    with pytest.raises(TemplateError, match="Column CUST_NAME is not confirmed"):
        require_confirmed(template(), ["ACCT_NO", "CUST_ID", "KHATA", "SANC_LMT", "DOB"])


# ---- storage -----------------------------------------------------------------------------

def test_mapping_templates_table_is_created_and_checked(database):  # noqa: F811
    database.init_db()
    with database._connection() as connection:
        names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(mapping_templates)")}
    assert "mapping_templates" in names
    assert columns == {"name", "source_system", "version", "json", "created_by", "created_at"}
    stored = database.save_mapping_template(template(), created_by="Officer A")
    assert stored["json"] == template() and database.list_mapping_templates()[0]["name"] == "cbs-kcc"
    with pytest.raises(db.DuplicateMappingTemplateError):
        database.save_mapping_template(template(), created_by="Officer B")


def test_init_db_adds_the_table_to_an_older_database(database):  # noqa: F811
    database.init_db()
    with sqlite3.connect(database._path) as connection:
        connection.execute("DROP TABLE mapping_templates")
    with pytest.raises(db.DatabaseError):
        database.list_mapping_templates()
    database.init_db()
    assert database.list_mapping_templates() == []


# ---- API ---------------------------------------------------------------------------------

def save(client, body=None, key=TEST_ADMIN_KEY):
    body = body or {"template": template(), "confirmed_columns": list(template()["files"][0]["columns"])}
    headers = {"X-Admin-Key": key} if key is not None else {}
    return client.post("/mappings", json=body, headers=headers)


@pytest.fixture
def mapped_client(kcc_client):  # noqa: F811
    return kcc_client  # conftest configures DISHARI_ADMIN_KEY for every test


def test_suggest_reads_twenty_rows_stores_nothing_and_is_no_store(mapped_client):
    rows = BANK_ROWS * 10
    response = mapped_client.post("/mappings/suggest", content=bank_csv(rows).encode(),
                                  headers={"Content-Type": "text/csv"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert column(body, "SANC_LMT")["candidates"][0]["field"] == "sanctioned_limit_inr"
    assert "Asha Das" not in response.text and "1,20,000" not in response.text
    assert mapped_client.get("/mappings").json() == []


def test_saving_needs_the_admin_key_and_a_confirmed_unambiguous_template(mapped_client, monkeypatch):
    assert save(mapped_client, key=None).status_code == 401
    assert save(mapped_client, key="wrong").status_code == 401
    ambiguous = template()
    ambiguous["files"][0]["columns"]["SANC_LMT"] = ["sanctioned_limit_inr", "person_key"]
    response = save(mapped_client, {"template": ambiguous,
                                    "confirmed_columns": list(ambiguous["files"][0]["columns"])})
    assert response.status_code == 422 and "ambiguous" in response.json()["error"]
    response = save(mapped_client, {"template": template(), "confirmed_columns": ["ACCT_NO"]})
    assert response.status_code == 422 and "not confirmed" in response.json()["error"]
    assert mapped_client.get("/mappings").json() == []

    response = save(mapped_client)
    assert response.status_code == 201 and response.json()["name"] == "cbs-kcc"
    assert save(mapped_client).status_code == 409
    listed = mapped_client.get("/mappings").json()
    assert [(item["name"], item["version"], item["created_by"]) for item in listed] == [("cbs-kcc", 1, "admin")]  # the admin key's name
    assert mapped_client.get("/mappings/cbs-kcc").json()["template"] == template()
    assert mapped_client.get("/mappings/none").status_code == 404
    monkeypatch.delenv("DISHARI_ADMIN_KEY")
    monkeypatch.delenv("DISHARI_OFFICER_KEYS")  # an officer key also unlocks non-review admin routes
    assert save(mapped_client).status_code == 503


def _save_body(**extra):
    return {"template": template(), "confirmed_columns": list(template()["files"][0]["columns"]), **extra}


def test_created_by_is_taken_from_the_key(mapped_client):
    by_officer = save(mapped_client, _save_body(), key=OFFICER_KEYS["Officer A. Sen"])
    assert by_officer.status_code == 201 and by_officer.json()["created_by"] == "Officer A. Sen"
    second = {**template(), "name": "cbs-kcc-2"}
    by_admin = save(mapped_client, {**_save_body(), "template": second})
    assert by_admin.status_code == 201 and by_admin.json()["created_by"] == "admin"
    third = {**template(), "name": "cbs-kcc-3"}
    same = save(mapped_client, {**_save_body(created_by=" officer A.  SEN"), "template": third},
                key=OFFICER_KEYS["Officer A. Sen"])
    assert same.status_code == 201 and same.json()["created_by"] == "Officer A. Sen"  # stored as the key's name
    assert [(item["name"], item["created_by"]) for item in mapped_client.get("/mappings").json()] == [
        ("cbs-kcc", "Officer A. Sen"), ("cbs-kcc-2", "admin"), ("cbs-kcc-3", "Officer A. Sen")]


@pytest.mark.parametrize(("key", "claimed"), [
    (OFFICER_KEYS["Officer A. Sen"], "Officer R. Das"),
    (OFFICER_KEYS["Officer A. Sen"], "admin"),
    (TEST_ADMIN_KEY, "Officer A. Sen"),
])
def test_body_created_by_must_match_the_key(mapped_client, key, claimed):
    response = save(mapped_client, _save_body(created_by=claimed), key=key)
    assert (response.status_code, response.json()) == (
        422, {"error": "The name in the request does not match the officer key."})
    assert mapped_client.get("/mappings").json() == []


def test_save_mapping_is_503_without_a_configured_key_and_401_on_a_wrong_one(mapped_client, monkeypatch):
    monkeypatch.delenv("DISHARI_ADMIN_KEY")
    monkeypatch.delenv("DISHARI_OFFICER_KEYS")
    assert save(mapped_client).status_code == 503  # fail closed: no key configured, nobody saves
    monkeypatch.setenv("DISHARI_ADMIN_KEY", TEST_ADMIN_KEY)
    assert save(mapped_client, key="wrong-key").status_code == 401
    assert save(mapped_client, key=None).status_code == 401
    assert mapped_client.get("/mappings").json() == []
    assert save(mapped_client).status_code == 201


def test_suggest_and_batch_with_mapping_respect_the_body_size_limits(mapped_client, monkeypatch):
    # BodySizeLimitMiddleware: /mappings/suggest gets the general cap, /batch?mapping= the book cap.
    assert save(mapped_client).status_code == 201
    body = bank_csv().encode()
    monkeypatch.setattr(api, "MAX_BODY_BYTES", len(body) - 1)
    response = mapped_client.post("/mappings/suggest", content=body, headers={"Content-Type": "text/csv"})
    assert (response.status_code, response.json()) == (
        413, {"error": f"Request body is larger than {len(body) - 1:,} bytes."})
    assert post_book(mapped_client, bank_csv(), mapping="cbs-kcc").status_code == 200  # book cap is larger

    monkeypatch.setattr(api, "MAX_BOOK_BYTES", len(body) - 1)
    response = post_book(mapped_client, bank_csv(), mapping="cbs-kcc")
    assert (response.status_code, response.json()) == (
        413, {"error": f"Book is larger than {len(body) - 1:,} bytes."})


def test_suggest_streamed_without_content_length_is_still_capped(mapped_client, monkeypatch):
    body = bank_csv().encode()
    monkeypatch.setattr(api, "MAX_BODY_BYTES", len(body) - 1)
    response = mapped_client.post("/mappings/suggest", content=iter([body[:10], body[10:]]),
                                  headers={"Content-Type": "text/csv"})
    assert response.status_code == 413


def test_batch_with_mapping_gives_the_same_flags_as_the_canonical_book(mapped_client):
    assert save(mapped_client).status_code == 201
    canonical = post_book(mapped_client, CANONICAL)
    mapped = post_book(mapped_client, bank_csv(), mapping="cbs-kcc")
    assert canonical.status_code == mapped.status_code == 200
    assert mapped.json()["rows"] == canonical.json()["rows"]
    assert mapped.json()["summary"] == canonical.json()["summary"]
    assert [row["account_id"] for row in mapped.json()["rows"]][:3] == ["000101", "000102", "000103"]
    assert mapped.json()["mapping"] == {"name": "cbs-kcc", "version": 1, "unmapped_columns": ["CUST_NAME"]}
    as_csv = post_book(mapped_client, bank_csv(), mapping="cbs-kcc", format="csv")
    assert as_csv.text == post_book(mapped_client, CANONICAL, format="csv").text


def test_a_second_export_with_the_same_layout_reuses_the_template(mapped_client):
    assert save(mapped_client).status_code == 201
    second = [("009001", "F9", "P-9", "2,00,000", "02-03-1970", "Hari Pal"),
              ("009002", "F9", "P-9", "1,50,000", "02-03-1970", "Hari Pal")]
    reordered = ["DOB", "CUST_NAME", "SANC_LMT", "ACCT_NO", "KHATA", "CUST_ID"]
    response = post_book(mapped_client, bank_csv(second, order=reordered), mapping="cbs-kcc")
    assert response.status_code == 200
    assert [(row["account_id"], row["verdict_a"]) for row in response.json()["rows"]] == [
        ("009001", "not_eligible"), ("009002", "not_eligible")]  # Rs 3.5 lakh over the 3 lakh cap
    assert len(mapped_client.get("/mappings").json()) == 1


def test_a_bad_date_is_a_422_naming_row_and_column_but_not_the_value(mapped_client):
    assert save(mapped_client).status_code == 201
    rows = list(BANK_ROWS)
    rows[2] = rows[2][:4] + ("31-13-1980",) + rows[2][5:]
    response = post_book(mapped_client, bank_csv(rows), mapping="cbs-kcc")
    assert response.status_code == 422
    assert response.json()["errors"] == ["Row 4, column DOB: expected a date in DD-MM-YYYY format."]
    assert "31-13-1980" not in response.text


def test_batch_with_an_unknown_mapping_is_404(mapped_client):
    response = post_book(mapped_client, bank_csv(), mapping="missing")
    assert response.status_code == 404 and response.json() == {"error": "Mapping template not found."}
