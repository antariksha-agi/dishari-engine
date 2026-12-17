"""Tamper-evident proof log: chained entries, verification, backfill, and replay."""

import sqlite3
from contextlib import closing
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from dishari import api, db, registry
from dishari.evaluate import evaluate
from test_api_integration import BASE_FACTS, SCHEME as API_SCHEME, compile_scheme, evaluate_scheme, synthetic_adapters
from test_db import DATE, INCOME, SCHEME, TEST_SALT, approve, scheme_record, store, url
from conftest import ADMIN_HEADERS, officer_headers


def save(database, envelope, income):
    facts = {INCOME: income}
    return database.save_evaluation(SCHEME, 1, DATE, facts, evaluate(facts, envelope, DATE))


def raw(path, sql, *params):
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(sql, params)


@pytest.fixture
def path(tmp_path):
    return tmp_path / "proof.sqlite3"


@pytest.fixture
def database(path):
    database = db.Database(url(path), facts_salt=TEST_SALT)
    database.init_db()
    return database


@pytest.fixture
def fifty(database):
    live = store(database, scheme_record())
    approve(database)
    # Alternate either side of the 250000 limit so both verdicts are chained.
    return [save(database, live["envelope"], 200000 + 2000 * i) for i in range(50)]


def entries(path):
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute("SELECT seq, evaluation_id, prev_hash, entry_hash FROM proof_log ORDER BY seq").fetchall()


def test_fifty_evaluations_verify_intact_with_head_at_last_entry(database, fifty, path):
    log = entries(path)
    assert [row[0] for row in log] == list(range(1, 51))
    assert [row[1] for row in log] == fifty
    assert log[0][2] == db.GENESIS_HASH
    assert all(log[i][2] == log[i - 1][3] for i in range(1, 50))
    assert database.verify_chain() == {"intact": True, "entries": 50, "head": log[-1][3], "first_break": None}
    assert database.proof_head() == {"seq": 50, "head": log[-1][3]}


def test_empty_log_is_intact_at_genesis(database):
    assert database.verify_chain() == {"intact": True, "entries": 0, "head": db.GENESIS_HASH, "first_break": None}
    assert database.proof_head() == {"seq": 0, "head": db.GENESIS_HASH}


def test_edited_verdict_reports_hash_mismatch_at_its_seq(database, fifty, path):
    raw(path, "UPDATE evaluations SET verdict = 'eligible' WHERE id = ?", fifty[39])
    assert database.verify_chain()["first_break"] == {"seq": 40, "reason": "hash_mismatch"}


def test_edited_scheme_source_hash_is_detected(database, fifty, path):
    raw(path, "UPDATE schemes SET source_hash = 'sha256:forged'")
    assert database.verify_chain()["first_break"] == {"seq": 1, "reason": "hash_mismatch"}


def test_edited_stored_rule_is_detected(database, fifty, path):
    # The envelope stays valid JSON with a consistent status; only the rule's limit is loosened.
    raw(path, "UPDATE schemes SET envelope = json_set(envelope, '$.rule.value', 999999)")
    assert database.get_scheme(SCHEME)["envelope"]["rule"]["value"] == 999999
    assert database.verify_chain()["first_break"] == {"seq": 1, "reason": "hash_mismatch"}


def test_deleted_middle_entry_reports_gap(database, fifty, path):
    raw(path, "DELETE FROM proof_log WHERE seq = 20")
    result = database.verify_chain()
    assert not result["intact"]
    assert result["first_break"] in ({"seq": 21, "reason": "gap"}, {"seq": 20, "reason": "missing_entry"})


def test_deleted_last_entry_reports_missing_entry(database, fifty, path):
    raw(path, "DELETE FROM proof_log WHERE seq = 50")
    assert database.verify_chain()["first_break"] == {"seq": 50, "reason": "missing_entry"}


def test_rewritten_prev_hash_reports_broken_link_not_hash_mismatch(database, fifty, path):
    raw(path, "UPDATE proof_log SET prev_hash = ? WHERE seq = 20", "a" * 64)
    assert database.verify_chain()["first_break"] == {"seq": 20, "reason": "broken_link"}


def test_proof_entry_failure_rolls_back_the_evaluation(database, path, monkeypatch):
    live = store(database, scheme_record())
    approve(database)
    first = save(database, live["envelope"], 200000)
    with monkeypatch.context() as patch:
        patch.setattr(db, "_entry_hash", lambda *args: "not a valid hash")
        with pytest.raises(db.DatabaseOperationError):
            save(database, live["envelope"], 210000)
    assert [row["id"] for row in database.list_evaluations()] == [first]
    assert len(entries(path)) == 1
    save(database, live["envelope"], 220000)
    assert database.verify_chain()["intact"] is True


def test_init_db_backfills_existing_database_without_proof_log(database, fifty, path):
    before = database.list_evaluations()
    raw(path, "DROP TABLE proof_log")
    with pytest.raises(db.DatabaseInitializationError):
        database.list_evaluations()  # Startup rejects the old schema until init_db migrates it.
    database.init_db()
    assert database.list_evaluations() == before
    assert [row[1] for row in entries(path)] == fifty
    assert database.verify_chain()["intact"] is True
    database.init_db()  # Idempotent: no duplicate entries.
    assert database.verify_chain()["entries"] == 50


def test_init_db_does_not_heal_a_deleted_entry(database, fifty, path):
    raw(path, "DELETE FROM proof_log WHERE seq = 50")
    database.init_db()
    assert database.verify_chain()["first_break"] == {"seq": 50, "reason": "missing_entry"}


def test_proof_log_hash_columns_require_lowercase_hex(database, fifty, path):
    with pytest.raises(sqlite3.IntegrityError):
        raw(path, "UPDATE proof_log SET entry_hash = ? WHERE seq = 1", "A" * 64)


# --- API -------------------------------------------------------------------------------------------

ELIGIBLE = {**BASE_FACTS, "annual_family_income": 200000}


@pytest.fixture
def api_database(tmp_path):
    return db.Database(url(tmp_path / "api.sqlite3"), facts_salt=TEST_SALT)


@pytest.fixture
def client(api_database):
    with TestClient(api.create_app(database=api_database, compilation=synthetic_adapters())) as test_client:
        assert compile_scheme(test_client).status_code == 200
        assert test_client.post(f"/schemes/{API_SCHEME}/1/approve", json={"reviewer": "Officer A. Sen"},
                                headers=officer_headers("Officer A. Sen")).status_code == 200
        yield test_client


def test_replay_with_original_facts_is_identical_and_stores_nothing(client, api_database):
    assert evaluate_scheme(client, ELIGIBLE).status_code == 200
    [stored] = api_database.list_evaluations()
    head = client.get("/proof/head").json()

    response = client.post(f"/evaluations/{stored['id']}/replay", json={"facts": ELIGIBLE})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["identical"] is True
    assert body["stored"] == body["replayed"]
    assert body["stored"]["verdict"] == "eligible"
    assert response.headers["Cache-Control"] == "no-store"
    assert "200000" not in response.text
    assert api_database.list_evaluations() == [stored]
    assert client.get("/proof/head").json() == head


def test_replay_with_one_changed_fact_is_refused(client, api_database):
    assert evaluate_scheme(client, ELIGIBLE).status_code == 200
    [stored] = api_database.list_evaluations()
    changed = {**ELIGIBLE, "annual_family_income": 200001}
    response = client.post(f"/evaluations/{stored['id']}/replay", json={"facts": changed})
    assert (response.status_code, response.json()) == (409, {"error": "facts do not match the stored decision"})


def test_replay_refuses_after_registry_version_change(client, api_database, monkeypatch):
    assert evaluate_scheme(client, ELIGIBLE).status_code == 200
    [stored] = api_database.list_evaluations()
    current = registry.load()
    monkeypatch.setattr(db.registry, "load", lambda: {**deepcopy(current), "version": "changed"})
    response = client.post(f"/evaluations/{stored['id']}/replay", json={"facts": ELIGIBLE})
    assert response.status_code == 409
    assert "registry version changed" in response.json()["error"]


def test_replay_unknown_evaluation_and_invalid_id(client):
    assert client.post("/evaluations/999/replay", json={"facts": ELIGIBLE}).status_code == 404
    response = client.post("/evaluations/0/replay", json={"facts": ELIGIBLE})
    assert (response.status_code, response.json()) == (422, {"error": "evaluation_id must be a positive integer."})


def test_verify_and_head_never_expose_facts_verdicts_or_sources(client, api_database, tmp_path):
    for income in (200000, 900000):
        assert evaluate_scheme(client, {**BASE_FACTS, "annual_family_income": income}).status_code == 200
    evaluate_scheme(client, BASE_FACTS)  # insufficient_data
    stored = api_database.list_evaluations()
    leaked = ["eligible", "insufficient", "WB", "SC", "200000", "900000", "source", "fact", "decided_by", "missing"]
    leaked += [leaf["source"] for row in stored for leaf in row["decided_by"]]

    verify, head = client.get("/proof/verify"), client.get("/proof/head")
    assert verify.json() == {"intact": True, "entries": 3, "head": head.json()["head"], "first_break": None}
    assert head.json()["seq"] == 3
    raw(tmp_path / "api.sqlite3", "UPDATE evaluations SET verdict = 'not_eligible' WHERE id = ?", stored[0]["id"])
    broken = client.get("/proof/verify")
    assert broken.json()["first_break"] == {"seq": 1, "reason": "hash_mismatch"}
    for response in (verify, head, broken):
        assert response.status_code == 200
        assert set(response.json()) <= {"intact", "entries", "head", "first_break", "seq"}
        for value in leaked:
            assert value not in response.text, value
