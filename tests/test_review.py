"""Officer sign-off: a verifier-passed rule decides no one until a named officer approves it."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from dishari import api, db
from conftest import ADMIN_HEADERS, OFFICER_KEYS, officer_headers
from test_api_integration import (  # Synthetic fake compiler, verifier and source index; no network.
    BASE_FACTS, NAME, SCHEME, TEST_SALT, compile_scheme, evaluate_scheme, synthetic_adapters, synthetic_verifier,
)

OFFICER = "Officer A. Sen"
ELIGIBLE = {**BASE_FACTS, "annual_family_income": 200000}


@pytest.fixture
def database(tmp_path):
    path = (tmp_path / "review.sqlite3").as_posix()
    return db.Database(f"sqlite:///{quote(path, safe='/:')}", facts_salt=TEST_SALT)


@pytest.fixture
def client(database):
    with TestClient(api.create_app(database=database, compilation=synthetic_adapters())) as test_client:
        yield test_client


@pytest.fixture
def quarantining_client(database):
    def verifier(envelope, source):
        return synthetic_verifier(envelope, source, failed=True)

    adapters = replace(synthetic_adapters(), verifier=verifier)
    with TestClient(api.create_app(database=database, compilation=adapters)) as test_client:
        yield test_client


def approve(client, version=1, reviewer=OFFICER, scheme_id=SCHEME):
    return client.post(f"/schemes/{scheme_id}/{version}/approve", json={"reviewer": reviewer},
                       headers=_headers(reviewer))


def reject(client, version=1, reviewer=OFFICER, reason="Income limit does not match the notification."):
    return client.post(f"/schemes/{SCHEME}/{version}/reject", json={"reviewer": reviewer, "reason": reason},
                       headers=_headers(reviewer))


def _headers(reviewer):
    """The named officer's own key; a name that is not a configured officer (validation tests) uses OFFICER's."""
    return officer_headers(reviewer if reviewer in OFFICER_KEYS else OFFICER)


def review_state(client):
    return client.get(f"/schemes/{SCHEME}").json()["review_state"]


def test_verified_rule_waits_for_officer_then_evaluates(client, database):
    assert compile_scheme(client).json()["verification"]["status"] == "live"

    summary = {"scheme_id": SCHEME, "name": NAME, "version": 1, "status": "live"}
    assert client.get("/schemes").json() == [{**summary, "review_state": "awaiting_approval"}]
    assert review_state(client) == "awaiting_approval"
    # The synthetic verifier returns no advisories (the pre-v4 shape), so the queue shows none.
    assert client.get("/review/queue").json() == [{**summary, "review_state": "awaiting_approval", "advisories": [],
                                                         "method": "model", "author": None, "based_on_version": None}]

    refused = evaluate_scheme(client, ELIGIBLE)
    assert (refused.status_code, refused.json()) == (409, {"error": "Scheme is not live: awaiting officer approval."})
    assert database.list_evaluations() == []

    approved = approve(client)
    assert approved.status_code == 200
    body = approved.json()
    assert {key: body[key] for key in ("scheme_id", "version", "reviewer", "decision", "reason")} == {
        "scheme_id": SCHEME, "version": 1, "reviewer": OFFICER, "decision": "approved", "reason": None,
    }
    assert body["decided_at"]
    assert client.get("/review/queue").json() == []
    assert client.get("/schemes").json() == [{**summary, "review_state": "approved"}]

    response = evaluate_scheme(client, ELIGIBLE)
    assert response.status_code == 200
    assert response.json()["verdict"] == "eligible"
    assert [row["version"] for row in database.list_evaluations()] == [1]


def test_rejected_rule_never_evaluates_and_names_the_officer(client, database):
    compile_scheme(client)
    response = reject(client)
    assert response.status_code == 200
    assert (response.json()["decision"], response.json()["reason"]) == (
        "rejected", "Income limit does not match the notification.",
    )
    assert review_state(client) == "rejected"
    assert client.get("/review/queue").json() == []

    refused = evaluate_scheme(client, ELIGIBLE)
    assert (refused.status_code, refused.json()) == (409, {"error": f"Scheme is not live: rejected by {OFFICER}."})
    assert database.list_evaluations() == []


def test_quarantined_rule_cannot_be_approved_or_rejected(quarantining_client, database):
    client = quarantining_client
    assert compile_scheme(client).json()["verification"]["status"] == "quarantined"
    assert review_state(client) == "quarantined"
    assert client.get("/review/queue").json() == []

    for response in (approve(client), reject(client)):
        assert (response.status_code, response.json()) == (
            409, {"error": "Quarantined revisions cannot be approved or rejected."},
        )
    refused = evaluate_scheme(client, ELIGIBLE)
    assert (refused.status_code, refused.json()) == (409, {"error": "Scheme is not live: quarantined by the verifier."})
    assert database.list_evaluations() == []


@pytest.mark.parametrize("second", [approve, reject])
@pytest.mark.parametrize("first", [approve, reject])
def test_second_decision_is_a_conflict_and_first_stands(client, first, second):
    compile_scheme(client)
    assert first(client).status_code == 200
    state = review_state(client)
    response = second(client, reviewer="Another Officer")
    assert (response.status_code, response.json()) == (
        409, {"error": "Scheme revision already has an officer decision."},
    )
    assert review_state(client) == state


@pytest.mark.parametrize(
    ("path", "body", "message"),
    [
        ("approve", {"reviewer": ""}, "reviewer must be nonempty text."),
        ("approve", {"reviewer": "   "}, "reviewer must be nonempty text."),
        ("approve", {"reviewer": 7}, "reviewer must be nonempty text."),
        ("reject", {}, "reason is required."),  # approve needs no body: the reviewer comes from the key
        ("reject", {"reviewer": "", "reason": "Wrong limit."}, "reviewer must be nonempty text."),
        ("reject", {"reviewer": OFFICER}, "reason is required."),
        ("reject", {"reviewer": OFFICER, "reason": "  "}, "reason must be nonempty text."),
        ("approve", {"reviewer": OFFICER, "decision": "rejected"}, "Request body must be a valid JSON object."),
    ],
)
def test_invalid_decisions_are_422_and_record_nothing(client, path, body, message):
    compile_scheme(client)
    response = client.post(f"/schemes/{SCHEME}/1/{path}", json=body, headers=officer_headers(OFFICER))
    assert (response.status_code, response.json()) == (422, {"error": message})
    assert review_state(client) == "awaiting_approval"


def test_unknown_revision_and_invalid_version(client):
    compile_scheme(client)
    assert (approve(client, version=2).status_code, approve(client, scheme_id="unknown").status_code) == (404, 404)
    response = approve(client, version=0)
    assert (response.status_code, response.json()) == (422, {"error": "version must be a positive integer."})
    assert review_state(client) == "awaiting_approval"


def test_new_revision_needs_its_own_approval_with_no_fallback(client):
    compile_scheme(client)
    assert approve(client).status_code == 200
    assert evaluate_scheme(client, ELIGIBLE).status_code == 200
    assert compile_scheme(client).json()["envelope"]["version"] == 2
    assert [row["version"] for row in client.get("/review/queue").json()] == [2]
    refused = evaluate_scheme(client, ELIGIBLE)
    assert (refused.status_code, refused.json()) == (409, {"error": "Scheme is not live: awaiting officer approval."})
    assert approve(client, version=2).status_code == 200
    assert evaluate_scheme(client, ELIGIBLE).status_code == 200


def test_sqlite_constraints_hold_without_the_api(client, database):
    compile_scheme(client)
    with closing(sqlite3.connect(database._path)) as connection:
        for reviewer, decision, reason in (
            (" ", "approved", None), (OFFICER, "rejected", None), (OFFICER, "rejected", " "), (OFFICER, "maybe", None),
        ):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO approvals VALUES (?, 1, ?, ?, ?, '2026-12-13T00:00:00+00:00')",
                    (SCHEME, reviewer, decision, reason),
                )


def test_development_app_has_no_review_routes():
    with TestClient(api.create_development_app()) as client:
        assert client.get("/review/queue").status_code == 404
        assert approve(client).status_code == 404
        assert client.get("/schemes").status_code == 501
