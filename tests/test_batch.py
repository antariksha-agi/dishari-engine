"""POST /batch: a bank's exported loan book (CSV) in, every flagged account and its clause out."""

import csv
import io

import pytest
from fastapi.testclient import TestClient

from dishari import api
from dishari.batch import BookError, clause, escape_cell, parse_book, report_rows, to_csv
from dishari.compare import MAX_ROWS, compare, flag_rows
from dishari.prepass import book_prepass
from test_api_integration import SCHEME, database  # noqa: F401
from test_compare import client as compare_client  # noqa: F401  v1 live, v2 quarantined, v3 live
from test_prepass import CAP, DATE, EVALUATE, REGISTRY, SOURCE, cap_rule, kcc_client  # noqa: F401
from test_review import approve

HEADER = "account_id,person_key,land_parcel_id,sanctioned_limit_inr"
# F1: three accounts totalling Rs 4.2 lakh (over the 3 lakh cap). F2: one clean account.
# F3: two accounts, one amount blank, so the farmer's total is unknown.
BOOK = "\n".join([
    HEADER,
    "a1,F1,P-1,120000",
    "a2,F1,P-1,150000",
    "a3,F1,P-2,150000",
    "b1,F2,P-3,250000",
    "c1,F3,P-4,100000",
    "c2,F3,P-4,",
]) + "\n"


def prepare(rows):
    return book_prepass(rows, REGISTRY)


def post_book(client, text, **params):
    query = {"scheme_a": SCHEME, "version_a": 1, "evaluation_date": DATE, **params}
    return client.post("/batch", params=query, content=text.encode("utf-8"),
                       headers={"Content-Type": "text/csv"})


def read_csv(text):
    return list(csv.DictReader(io.StringIO(text, newline="")))


# ---- flag_rows: the pure one-rule helper -------------------------------------------------

def test_flag_rows_flags_all_three_accounts_of_the_farmer_over_the_cap():
    rows = parse_book(BOOK, REGISTRY)
    result = flag_rows(cap_rule(), rows, DATE, evaluator=EVALUATE, prepare=prepare)
    assert [(row["id"], row["verdict"]) for row in result["flagged"]] == [
        ("a1", "not_eligible"), ("a2", "not_eligible"), ("a3", "not_eligible"),
        ("c1", "insufficient_data"), ("c2", "insufficient_data"),
    ]
    assert result["summary"] == {"total": 6, "flagged": 5, "errors": 0, "verdicts": {
        "eligible": 1, "not_eligible": 3, "insufficient_data": 2}}
    assert result["flagged"][0]["decided_by"][0]["fact"] == 420000


def test_flag_rows_runs_prepare_once_on_a_copy():
    calls = []
    rows = parse_book(BOOK, REGISTRY)

    def counting(batch):
        calls.append(len(batch))
        batch[0]["facts"]["person_key"] = "changed"
        return prepare(batch)

    flag_rows(cap_rule(), rows, DATE, evaluator=EVALUATE, prepare=counting)
    assert calls == [6]
    assert rows[0]["facts"]["person_key"] == "F1"


def test_flag_rows_reports_a_bad_row_and_continues():
    rows = [{"id": "ok", "facts": {"person_key": "F1", "sanctioned_limit_inr": 400000}},
            {"id": "bad", "facts": {"person_key": "F2", "sanctioned_limit_inr": -5}}]  # minimum is 0
    result = flag_rows(cap_rule(), rows, DATE, evaluator=EVALUATE, prepare=prepare)
    assert result["errors"] == [{"id": "bad", "message": "Invalid applicant fact: sanctioned_limit_inr."}]
    assert [row["id"] for row in result["flagged"]] == ["ok"]


# ---- parse_book --------------------------------------------------------------------------

def test_empty_cell_is_a_missing_fact_not_zero():
    rows = parse_book(BOOK, REGISTRY)
    assert rows[-1] == {"id": "c2", "facts": {"person_key": "F3", "land_parcel_id": "P-4"}}
    assert rows[0]["facts"]["sanctioned_limit_inr"] == 120000


def test_empty_cell_gives_insufficient_data_not_eligible():
    # Alone, a blank amount must not read as Rs 0 (which would pass the cap).
    rows = parse_book(f"{HEADER}\nz1,F9,P-9,\n", REGISTRY)
    result = flag_rows(cap_rule(), rows, DATE, evaluator=EVALUATE, prepare=prepare)
    assert [(row["id"], row["verdict"], row["missing"]) for row in result["flagged"]] == [
        ("z1", "insufficient_data", ["farmer_total_sanctioned_inr"])]


def test_cells_convert_by_registry_type():
    fields = {
        "n": {"type": "integer", "classification": "mutable", "label": "N"},
        "x": {"type": "decimal", "classification": "mutable", "label": "X"},
        "ok": {"type": "boolean", "classification": "mutable", "label": "OK"},
        "day": {"type": "date", "classification": "mutable", "label": "Day"},
        "kind": {"type": "enum", "classification": "mutable", "label": "Kind", "allowed_values": ["A", "B"]},
        "name": {"type": "string", "classification": "mutable", "label": "Name"},
    }
    registry = {"version": "2", "fields": fields, "document_fields": {}, "documents": []}
    rows = parse_book("account_id,n,x,ok,day,kind,name\nr1, 7 ,2.5,Yes,2026-01-31,B,0\nr2,-3,.5,0,,,\n", registry)
    assert rows == [
        {"id": "r1", "facts": {"n": 7, "x": 2.5, "ok": True, "day": "2026-01-31", "kind": "B", "name": "0"}},
        {"id": "r2", "facts": {"n": -3, "x": 0.5, "ok": False}},
    ]


@pytest.mark.parametrize(("text", "message"), [
    ("", "Book is empty: the first row must be a header starting with account_id."),
    ("person_key,account_id\nF1,a1\n", "The first column must be account_id."),
    ("account_id,favourite_colour\na1,red\n", "Unknown column: favourite_colour. "
     "Every column after account_id must be a registered field."),
    ("account_id,person_key,person_key\na1,F1,F1\n", "Column appears more than once: person_key."),
    (f"{HEADER}\na1,F1,P-1,120000\na1,F2,P-2,1\n", "Row 3: duplicate account_id (first used in row 2)."),
    (f"{HEADER}\n,F1,P-1,120000\n", "Row 2: account_id is empty."),
    (f"{HEADER}\na1,F1,P-1\n", "Row 2 has 3 cells; the header has 4."),
    (f"{HEADER}\na1,F1,P-1,\"1,20,000\"\n", "Row 2, column sanctioned_limit_inr: "
     "expected a whole number without commas."),
    ('account_id\n"a1\n', "Book is not valid CSV."),
])
def test_malformed_books_are_rejected(text, message):
    with pytest.raises(BookError) as caught:
        parse_book(text, REGISTRY)
    assert str(caught.value) == message


def test_row_cap():
    text = "account_id\n" + "".join(f"r{i}\n" for i in range(MAX_ROWS + 1))
    with pytest.raises(BookError, match=f"at most {MAX_ROWS}"):
        parse_book(text, REGISTRY)
    assert len(parse_book("account_id\n" + "".join(f"r{i}\n" for i in range(MAX_ROWS)), REGISTRY)) == MAX_ROWS


# ---- CSV output --------------------------------------------------------------------------

def test_clause_joins_sources_in_order_once():
    assert clause([{"source": "A."}, {"source": "B."}, {"source": "A."}, {"reason": "Scheme expired."}]) == (
        "A. | B. | Scheme expired.")
    assert clause([]) == ""


@pytest.mark.parametrize("value", ["=1+1", "+1", "-1", "@SUM(A1)", "\tx", "\rx"])
def test_formula_cells_are_escaped(value):
    assert escape_cell(value) == "'" + value
    assert escape_cell("plain =") == "plain ="


def test_csv_round_trips_through_the_csv_module():
    rows = parse_book(BOOK.replace("a1,", '"a1, ""quoted""\nline",'), REGISTRY)
    result = flag_rows(cap_rule(), rows, DATE, evaluator=EVALUATE, prepare=prepare)
    reported = report_rows(result, two_rules=False)
    parsed = read_csv(to_csv(reported, []))
    assert [line["account_id"] for line in parsed] == [row["account_id"] for row in reported]
    assert parsed[0] == {"account_id": 'a1, "quoted"\nline', "verdict_a": "not_eligible", "verdict_b": "",
                         "changed": "", "clause_a": SOURCE, "clause_b": "", "missing": "",
                         "notes": ""}
    assert parsed[-1]["missing"] == "farmer_total_sanctioned_inr"


def test_two_rule_report_rows_mark_changes():
    rows = parse_book(BOOK, REGISTRY)
    result = compare(cap_rule(), cap_rule(500000), rows, DATE, evaluator=EVALUATE, prepare=prepare)
    assert [(row["account_id"], row["verdict_a"], row["verdict_b"], row["changed"])
            for row in report_rows(result, two_rules=True)] == [
        ("a1", "not_eligible", "eligible", True), ("a2", "not_eligible", "eligible", True),
        ("a3", "not_eligible", "eligible", True)]


# ---- API ---------------------------------------------------------------------------------

def test_api_one_rule_flags_the_farmer_over_the_cap_and_not_the_clean_one(kcc_client, database):  # noqa: F811
    response = post_book(kcc_client, BOOK)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    flagged = {row["account_id"]: row for row in body["rows"]}
    assert list(flagged) == ["a1", "a2", "a3", "c1", "c2"]  # b1 (F2, clean) is not listed.
    for account in ("a1", "a2", "a3"):
        assert flagged[account]["verdict_a"] == "not_eligible"
        assert flagged[account]["decided_by_a"][0]["source"] == SOURCE
        assert flagged[account]["decided_by_a"][0]["fact"] == 420000
    for account in ("c1", "c2"):
        assert (flagged[account]["verdict_a"], flagged[account]["missing"]) == (
            "insufficient_data", ["farmer_total_sanctioned_inr"])
    assert body["summary"]["verdicts"] == {"eligible": 1, "not_eligible": 3, "insufficient_data": 2}
    assert body["errors"] == []
    assert body["scheme_a"] == {"scheme_id": SCHEME, "version": 1, "review_state": "approved"}
    assert "scheme_b" not in body
    assert database.list_evaluations() == []


def test_api_two_rules_report_exactly_the_flipped_rows(kcc_client, database):  # noqa: F811
    response = post_book(kcc_client, BOOK, scheme_b=SCHEME, version_b=2)
    assert response.status_code == 200, response.text
    body = response.json()
    assert [(row["account_id"], row["verdict_a"], row["verdict_b"]) for row in body["rows"]] == [
        ("a1", "not_eligible", "eligible"), ("a2", "not_eligible", "eligible"), ("a3", "not_eligible", "eligible")]
    assert body["summary"]["transitions"] == {"not_eligible->eligible": 3}
    assert body["summary"]["unchanged"] == 3
    assert body["scheme_b"]["review_state"] == "awaiting_approval"
    assert [c["after"]["value"] for c in body["rule_diff"]["changed"]] == [500000]
    assert database.list_evaluations() == []


def test_api_csv_output_escapes_formulas_and_round_trips(kcc_client):  # noqa: F811
    evil = '"=HYPERLINK(""http://evil.example"",""click"")"'
    response = post_book(kcc_client, BOOK.replace("a1,", f"{evil},"), format="csv")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["cache-control"] == "no-store"
    lines = read_csv(response.text)
    assert list(lines[0]) == ["account_id", "verdict_a", "verdict_b", "changed", "clause_a", "clause_b", "missing",
                              "notes"]
    ids = [line["account_id"] for line in lines]
    assert ids == sorted(ids)
    assert "'=HYPERLINK(\"http://evil.example\",\"click\")" in ids
    assert not any(cell.startswith(("=", "+", "-", "@")) for line in lines for cell in line.values())
    hyperlink = next(line for line in lines if line["account_id"].startswith("'="))
    assert (hyperlink["verdict_a"], hyperlink["clause_a"]) == ("not_eligible", SOURCE)


def test_api_two_rule_csv(kcc_client):  # noqa: F811
    response = post_book(kcc_client, BOOK, scheme_b=SCHEME, version_b=2, format="csv")
    assert [(line["account_id"], line["changed"], line["clause_a"], line["clause_b"])
            for line in read_csv(response.text)] == [
        (account, "true", SOURCE, SOURCE) for account in ("a1", "a2", "a3")]


@pytest.mark.parametrize(("text", "message"), [
    ("account_id,favourite_colour\na1,red\n",
     "Unknown column: favourite_colour. Every column after account_id must be a registered field."),
    ("account_id,person_key,dob\na1,F1,15/05/1984\n", "Row 2, column dob: expected a date in YYYY-MM-DD format."),
    (f"{HEADER}\na1,F1,P-1,1\na1,F1,P-1,2\n", "Row 3: duplicate account_id (first used in row 2)."),
    ("account_id,person_key,farmer_total_sanctioned_inr\na1,F1,1\n",
     "Computed field cannot be supplied: farmer_total_sanctioned_inr."),
    ("account_id,age\na1,30\n", "Column age is derived by the engine and cannot be supplied."),
])
def test_api_bad_books_are_422_and_store_nothing(kcc_client, database, text, message):  # noqa: F811
    response = post_book(kcc_client, text)
    assert (response.status_code, response.json()) == (422, {"error": message})
    assert response.headers["cache-control"] == "no-store"
    assert database.list_evaluations() == []


@pytest.mark.parametrize(("params", "message"), [
    ({"version_a": 0}, "version_a must be a positive integer."),
    ({"evaluation_date": "29-11-2026"}, "evaluation_date must be a valid date in YYYY-MM-DD format."),
    ({"format": "xlsx"}, "format must be json or csv."),
    ({"scheme_b": SCHEME}, "scheme_b and version_b must be given together."),
])
def test_api_bad_query_parameters(kcc_client, params, message):  # noqa: F811
    response = post_book(kcc_client, BOOK, **params)
    assert (response.status_code, response.json()) == (422, {"error": message})


def test_api_required_query_parameters(kcc_client):  # noqa: F811
    response = kcc_client.post("/batch", params={"scheme_a": SCHEME, "version_a": 1}, content=b"account_id\n",
                               headers={"Content-Type": "text/csv"})
    assert (response.status_code, response.json()) == (422, {"error": "evaluation_date is required."})


def test_api_body_must_be_csv_and_small(kcc_client, monkeypatch):  # noqa: F811
    response = kcc_client.post("/batch", params={"scheme_a": SCHEME, "version_a": 1, "evaluation_date": DATE},
                               json={"rows": []})
    # A JSON body without a mapping is {"book": csv, "bank_profile"?}: anything else is refused.
    assert (response.status_code, response.json()) == (
        422, {"error": 'Body must be a JSON object {"book": "<csv text>", "bank_profile": {...}}.'})
    response = kcc_client.post("/batch", params={"scheme_a": SCHEME, "version_a": 1, "evaluation_date": DATE},
                               content=b"[]", headers={"Content-Type": "application/xml"})
    assert (response.status_code, response.json()) == (415, {"error": "Content-Type must be text/csv."})
    exact = "account_id\na1\n"  # 14 bytes: the cap is inclusive.
    monkeypatch.setattr(api, "MAX_BOOK_BYTES", len(exact))
    assert post_book(kcc_client, exact).status_code == 200
    too_large = post_book(kcc_client, exact + "\n")
    assert (too_large.status_code, too_large.json()) == (413, {"error": "Book is larger than 14 bytes."})


def test_api_reads_excel_utf8_bom_and_rejects_other_encodings(kcc_client):  # noqa: F811
    headers = {"Content-Type": "text/csv; charset=utf-8"}
    query = {"scheme_a": SCHEME, "version_a": 1, "evaluation_date": DATE}
    with_bom = kcc_client.post("/batch", params=query, content=b"\xef\xbb\xbf" + BOOK.encode(), headers=headers)
    assert with_bom.status_code == 200, with_bom.text
    latin = kcc_client.post("/batch", params=query, content=b"account_id\n\xe9\n", headers=headers)
    assert (latin.status_code, latin.json()) == (422, {"error": "Book must be UTF-8 text."})


def test_api_unknown_version_is_404(kcc_client):  # noqa: F811
    response = post_book(kcc_client, BOOK, version_a=9)
    assert (response.status_code, response.json()) == (404, {"error": f"Scheme not found: {SCHEME} version 9."})


def test_api_awaiting_approval_may_be_screened(kcc_client):  # noqa: F811
    response = post_book(kcc_client, BOOK, version_a=2)  # cap 5 lakh, not yet approved
    assert response.status_code == 200
    assert [row["account_id"] for row in response.json()["rows"]] == ["c1", "c2"]


@pytest.mark.parametrize("params", [{"version_a": 2}, {"version_a": 1, "scheme_b": SCHEME, "version_b": 2}])
def test_api_quarantined_is_409(compare_client, database, params):  # noqa: F811
    response = post_book(compare_client, "account_id,annual_family_income\nx,200000\n", **params)
    assert (response.status_code, response.json()) == (
        409, {"error": f"Scheme {SCHEME} version 2 is quarantined by the verifier."})
    assert database.list_evaluations() == []


def test_development_app_has_no_batch_route():
    with TestClient(api.create_development_app()) as client:
        assert post_book(client, BOOK).status_code == 404
