"""Trace from a flagged /batch account to its rule leaf (leaf_path, unknown_paths, info) and from a
leaf to its place in the circular (GET /schemes/{id}/{version} leaf_quotes)."""

import hashlib

import pytest
from fastapi.testclient import TestClient

from dishari import api, db
from dishari.attestation import leaf_paths
from dishari.evaluate import evaluate, node_paths
from dishari.verify_backup import _collapse, leaf_quotes, quote_spans
from test_api_integration import database  # noqa: F401

SCHEME = "trace-scheme"
DATE = "2026-11-29"
RESIDENCE = "Applicants must reside in West Bengal."
INCOME = "Income must not exceed Rs 2,50,000."
DISCRETION = "Selection is at the discretion of the board."
# The residence sentence twice (the second with irregular whitespace and a line break), so its quote
# has two places; the income sentence once, broken across lines.
SOURCE = (f"Scheme notice.\n{RESIDENCE}\nIncome must not\n   exceed Rs 2,50,000.\n"
          f"Note:  Applicants  must reside\tin\n West Bengal.  {DISCRETION}\n")
RULE = {"all": [
    {"field": "state_of_residence", "op": "eq", "value": "WB", "source": RESIDENCE},
    {"any": [
        {"field": "annual_family_income", "op": "lte", "value": 250000, "source": INCOME},
        {"discretion": DISCRETION, "source": DISCRETION},
    ]},
    {"not": {"field": "social_category", "op": "eq", "value": "GEN", "source": RESIDENCE}},
]}
CHECKS = ("schema", "number_grounding", "direction", "coverage", "structural_sanity")


def envelope(version=1, rule=RULE):
    return {"scheme_id": SCHEME, "version": version, "source_hash": "sha256:" + hashlib.sha256(SOURCE.encode()).hexdigest(),
            "fact_schema_version": "3", "compiled_with": {"model": "synthetic", "prompt_version": "test"},
            "reference_date": None, "valid_from": None, "valid_to": None, "conversions": [], "rule": rule}


def store(database, version=1, rule=RULE):  # noqa: F811
    env = envelope(version, rule)
    verification = {"status": "live", "review_reasons": [],
                    "checks": [{"check": name, "passed": True, "detail": "Synthetic."} for name in CHECKS]}
    database.save_scheme(scheme_id=SCHEME, name="Trace scheme", version=version, source_text=SOURCE,
                         source_hash=env["source_hash"], envelope=env, verification=verification, status="live",
                         channel="synthetic", compiled_at="2026-11-01T00:00:00+00:00", source_use="compile_now")


@pytest.fixture
def client(database):  # noqa: F811
    with TestClient(api.create_app(database=database)) as test_client:
        store(test_client.app.state.database)
        yield test_client


def post_book(client, text, **params):
    query = {"scheme_a": SCHEME, "version_a": 1, "evaluation_date": DATE, **params}
    return client.post("/batch", params=query, content=text.encode(), headers={"Content-Type": "text/csv"})


BOOK = "\n".join([
    "account_id,state_of_residence,annual_family_income,social_category",
    "a-eligible,WB,200000,SC",
    "b-wrong-state,UP,200000,SC",
    "c-over-income,WB,300000,SC",     # income false, discretion unknown -> insufficient_data
    "d-no-income,WB,,SC",             # income unknown and discretion unknown
    "e-general,WB,200000,GEN",        # the negated leaf decides
]) + "\n"


# ---- leaf paths ----------------------------------------------------------------------------

def test_paths_match_attestation_leaf_paths_for_every_leaf():
    by_id = node_paths(RULE)
    # Every leaf attestation knows has the same path here, for the very same node object.
    assert all(by_id[id(node)] == path for path, node in leaf_paths(RULE).items())
    # Notes have paths in the same format, and nothing else does.
    assert sorted(node_paths(RULE).values()) == sorted([*leaf_paths(RULE), "rule.all[1].any[1]"])


def test_untraced_evaluation_is_unchanged():
    facts = {"state_of_residence": "UP"}
    plain = evaluate(facts, {"rule": RULE}, DATE)
    assert "unknown_paths" not in plain and "leaf_path" not in plain["decided_by"][0]
    traced = evaluate(facts, {"rule": RULE}, DATE, paths=node_paths(RULE))
    assert [{k: v for k, v in item.items() if k != "leaf_path"} for item in traced["decided_by"]] == plain["decided_by"]


def test_batch_rows_carry_leaf_paths_unknown_paths_and_info(client):
    response = post_book(client, BOOK)
    assert response.status_code == 200, response.json()
    rows = {row["account_id"]: row for row in response.json()["rows"]}
    assert set(rows) == {"b-wrong-state", "c-over-income", "d-no-income", "e-general"}

    assert [item["leaf_path"] for item in rows["b-wrong-state"]["decided_by_a"]] == ["rule.all[0]"]
    general = rows["e-general"]["decided_by_a"]
    assert [(item["leaf_path"], item.get("negated")) for item in general] == [("rule.all[2].not", True)]
    assert leaf_paths(RULE)["rule.all[2].not"]["field"] == general[0]["field"]
    assert "unknown_paths_a" not in rows["b-wrong-state"] and "info_a" not in rows["b-wrong-state"]

    # P4: a row undecided only by the discretion node links to it.
    over = rows["c-over-income"]
    assert (over["verdict_a"], over["decided_by_a"], over["missing"]) == ("insufficient_data", [], [])
    assert over["unknown_paths_a"] == ["rule.all[1].any[1]"]
    assert "decided by the issuing authority" in over["info_a"]

    no_income = rows["d-no-income"]
    assert no_income["missing"] == ["annual_family_income"]
    assert no_income["unknown_paths_a"] == ["rule.all[1].any[0]", "rule.all[1].any[1]"]


def test_two_rule_rows_trace_each_side(client):
    stricter = {"all": [RULE["all"][0], {"field": "annual_family_income", "op": "lte", "value": 100000,
                                         "source": INCOME}]}
    store(client.app.state.database, 2, stricter)
    rows = {row["account_id"]: row for row in post_book(client, BOOK, scheme_b=SCHEME, version_b=2).json()["rows"]}
    flipped = rows["c-over-income"]  # insufficient_data under v1, not_eligible under v2
    assert flipped["unknown_paths_a"] == ["rule.all[1].any[1]"] and "unknown_paths_b" not in flipped
    assert [item["leaf_path"] for item in flipped["decided_by_b"]] == ["rule.all[1]"]


def test_csv_is_unchanged(client):
    response = post_book(client, BOOK, format="csv")
    header = response.text.splitlines()[0]
    assert header == "account_id,verdict_a,verdict_b,changed,clause_a,clause_b,missing,notes"
    assert "rule.all" not in response.text


# ---- quote offsets -------------------------------------------------------------------------

def test_a_duplicated_quote_returns_both_spans_and_never_picks_one():
    spans = quote_spans(RESIDENCE, SOURCE)
    assert len(spans) == 2
    assert SOURCE[spans[0][0]:spans[0][1]] == RESIDENCE
    assert _collapse(SOURCE[spans[1][0]:spans[1][1]]) == RESIDENCE
    assert spans[0][1] <= spans[1][0]


@pytest.mark.parametrize("quote", [RESIDENCE, INCOME, DISCRETION, "  Income must   not exceed ", "ust reside in"])
def test_offsets_slice_back_to_the_quote(quote):
    spans = quote_spans(quote, SOURCE)
    assert spans
    for start, end in spans:
        assert _collapse(SOURCE[start:end]) == _collapse(quote)
        assert not SOURCE[start].isspace() and not SOURCE[end - 1].isspace()
    # Exactly where the verifier's match occurs: same count as in the collapsed document.
    collapsed, needle = _collapse(SOURCE), _collapse(quote)
    assert len(spans) == sum(collapsed.startswith(needle, i) for i in range(len(collapsed)))


def test_overlapping_occurrences_are_all_returned():
    assert quote_spans("a a", "a  a a") == [[0, 4], [3, 6]]


def test_quote_not_in_text_has_no_spans():
    assert quote_spans("Not in the circular.", SOURCE) == []
    assert quote_spans("", SOURCE) == [] and quote_spans(None, SOURCE) == []


# ---- GET /schemes/{id}/{version} -----------------------------------------------------------

def test_exact_revision_has_the_latest_shape_plus_leaf_quotes(client):
    store(client.app.state.database, 2, {"all": [RULE["all"][0]]})
    latest = client.get(f"/schemes/{SCHEME}").json()
    assert latest["version"] == 2
    assert client.get(f"/schemes/{SCHEME}/2").json() == {
        **latest, "leaf_quotes": {"rule.all[0]": quote_spans(RESIDENCE, SOURCE)}}

    first = client.get(f"/schemes/{SCHEME}/1")
    assert first.status_code == 200
    body = first.json()
    assert (body["version"], body["envelope"]["rule"], body["source_text"]) == (1, RULE, SOURCE)
    assert body["review_state"] == "awaiting_approval"
    assert set(body) == set(latest) | {"leaf_quotes"}
    quotes = body["leaf_quotes"]
    assert quotes == leaf_quotes(envelope(), SOURCE)
    assert set(quotes) == set(node_paths(RULE).values())
    assert len(quotes["rule.all[0]"]) == 2 and len(quotes["rule.all[2].not"]) == 2
    for path, spans in quotes.items():
        node = {**leaf_paths(RULE), "rule.all[1].any[1]": RULE["all"][1]["any"][1]}[path]
        assert spans and all(_collapse(SOURCE[s:e]) == node["source"] for s, e in spans)


@pytest.mark.parametrize(("path", "status"), [(f"/schemes/{SCHEME}/9", 404), ("/schemes/unknown/1", 404),
                                              (f"/schemes/{SCHEME}/0", 422)])
def test_absent_revision(client, path, status):
    response = client.get(path)
    assert response.status_code == status
    assert set(response.json()) == {"error"}


def test_stored_evaluations_never_carry_trace_fields(client, database):  # noqa: F811
    """/evaluate is untouched: no leaf_path or unknown_paths is stored or hashed into the proof log."""
    from conftest import officer_headers
    decision = client.post(f"/schemes/{SCHEME}/1/approve", json={}, headers=officer_headers("Officer A. Sen"))
    assert decision.status_code == 200, decision.json()
    result = client.post("/evaluate", json={"scheme_id": SCHEME, "facts": {"state_of_residence": "UP"},
                                            "evaluation_date": DATE}).json()
    assert "unknown_paths" not in result and "leaf_path" not in result["decided_by"][0]
    assert "leaf_path" not in database.list_evaluations()[-1]["decided_by"][0]


def test_stores_live_only_when_executable(database):  # noqa: F811
    """The fixture rule is a real, runnable live record (sanity for the tests above)."""
    database.init_db()
    store(database)
    assert database.get_scheme(SCHEME, 1)["status"] == "live"
    with pytest.raises(db.DuplicateSchemeVersionError):
        store(database)
