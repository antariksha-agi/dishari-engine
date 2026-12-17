"""Officer-authored revisions with maker-checker: POST /schemes/{id}/revisions, then another officer approves.

Identity comes from the officer's own key (DISHARI_OFFICER_KEYS), never from the body. Uses FIN-04 (APY)
with the real verifier (dishari.advisories.verify), so quote_in_source and field_unit run exactly as
they do for /compile.
"""

import copy
import json

import pytest
from fastapi.testclient import TestClient

from conftest import ADMIN_HEADERS, OFFICER_KEYS, officer_headers
from dishari import api
from dishari.evaluate import valid_compiled_with
from test_advisories import AGE_SENTENCE, FIN04, FIN04_TEXT, database, fin04_adapters  # noqa: F401  (fixture)
from test_contracts import VALIDATOR

MAKER = "Officer R. Das"
CHECKER = "Officer A. Sen"
REVISIONS = "/schemes/apy/revisions"
SELF_APPROVAL = {"error": "The author of a revision cannot approve it."}
MISMATCH = {"error": "The name in the request does not match the officer key."}


@pytest.fixture
def client(database):  # noqa: F811
    """An app whose compiler returns the correct FIN-04 rule, with revision 1 (model draft) stored."""
    app = api.create_app(database=database, compilation=fin04_adapters(copy.deepcopy(FIN04)))
    with TestClient(app) as test_client:
        compiled = test_client.post("/compile", json={"name": "APY", "source_text": FIN04_TEXT, "scheme_id": "apy"},
                                    headers=ADMIN_HEADERS)
        assert compiled.status_code == 200, compiled.json()
        assert compiled.json()["verification"]["status"] == "live"
        yield test_client


def officer_rule(**changes):
    """The FIN-04 rule as an officer would post it: the content keys only."""
    envelope = {key: copy.deepcopy(FIN04[key]) for key in ("rule", "reference_date", "valid_from", "valid_to",
                                                           "conversions")}
    return {**envelope, **changes}


def post_revision(client, envelope, headers=None, **extra):
    return client.post(REVISIONS, json={"envelope": envelope, **extra},
                       headers=officer_headers(MAKER) if headers is None else headers)


def approve(client, version, headers, body=None):
    return client.post(f"/schemes/apy/{version}/approve", json=body or {}, headers=headers)


# --- maker-checker by key identity -------------------------------------------------------------------

def test_author_cannot_approve_own_revision_and_another_officer_can(client):
    response = post_revision(client, officer_rule(), based_on_version=1)
    assert response.status_code == 200, response.json()
    envelope = response.json()["envelope"]
    assert envelope["version"] == 2
    assert envelope["compiled_with"] == {"author": MAKER, "method": "officer", "based_on_version": 1}
    assert response.json()["verification"]["status"] == "live"

    queue = {row["version"]: row for row in client.get("/review/queue").json()}
    assert (queue[2]["method"], queue[2]["author"], queue[2]["based_on_version"]) == ("officer", MAKER, 1)
    assert (queue[1]["method"], queue[1]["author"], queue[1]["based_on_version"]) == ("model", None, None)
    details = client.get("/schemes/apy").json()
    assert (details["method"], details["author"], details["based_on_version"]) == ("officer", MAKER, 1)

    refused = approve(client, 2, officer_headers(MAKER))
    assert (refused.status_code, refused.json()) == (409, SELF_APPROVAL)
    assert client.get("/schemes/apy").json()["review_state"] == "awaiting_approval"  # nothing recorded

    approved = approve(client, 2, officer_headers(CHECKER))
    assert approved.status_code == 200, approved.json()
    assert (approved.json()["reviewer"], approved.json()["author"], approved.json()["decision"]) == (
        CHECKER, MAKER, "approved")
    assert client.get("/schemes/apy").json()["review_state"] == "approved"


def test_self_approval_is_blocked_across_two_keys_of_the_same_officer(client, monkeypatch):
    """One officer, two keys (names differing only in case and spacing): still the author."""
    keys = {**OFFICER_KEYS, "officer  r. das": "test-officer-key-das-second-not-a-secret"}
    monkeypatch.setenv("DISHARI_OFFICER_KEYS", json.dumps(keys))
    assert post_revision(client, officer_rule()).status_code == 200  # first key
    refused = approve(client, 2, {"X-Admin-Key": keys["officer  r. das"]})  # second key
    assert (refused.status_code, refused.json()) == (409, SELF_APPROVAL)
    assert client.get("/schemes/apy").json()["review_state"] == "awaiting_approval"
    assert approve(client, 2, officer_headers(CHECKER)).status_code == 200


def test_body_name_must_match_the_key(client):
    # Author: a different body name is refused and nothing is stored.
    response = post_revision(client, officer_rule(), author=CHECKER)
    assert (response.status_code, response.json()) == (422, MISMATCH)
    assert client.get("/schemes/apy").json()["version"] == 1
    # The same name (any case or spacing) is accepted; the stored name is the key's.
    response = post_revision(client, officer_rule(), author="  officer r.  DAS ")
    assert response.status_code == 200 and response.json()["envelope"]["compiled_with"]["author"] == MAKER

    # Reviewer: the author cannot pose as someone else to approve, and a mismatch records nothing.
    for body in ({"reviewer": CHECKER}, {"reviewer": "Somebody Else"}):
        refused = approve(client, 2, officer_headers(MAKER), body)
        assert (refused.status_code, refused.json()) == (422, MISMATCH)
    rejected = client.post("/schemes/apy/2/reject", json={"reviewer": MAKER, "reason": "No."},
                           headers=officer_headers(CHECKER))
    assert (rejected.status_code, rejected.json()) == (422, MISMATCH)
    assert client.get("/schemes/apy").json()["review_state"] == "awaiting_approval"
    accepted = approve(client, 2, officer_headers(CHECKER), {"reviewer": CHECKER})
    assert accepted.status_code == 200 and accepted.json()["reviewer"] == CHECKER


def test_admin_key_cannot_author_approve_or_reject(client):
    forbidden = {"error": "The admin key cannot author, approve or reject. Use an officer key."}
    response = post_revision(client, officer_rule(), headers=ADMIN_HEADERS)
    assert (response.status_code, response.json()) == (403, forbidden)
    assert client.get("/schemes/apy").json()["version"] == 1
    for path, body in (("approve", {}), ("reject", {"reason": "No."})):
        response = client.post(f"/schemes/apy/1/{path}", json=body, headers=ADMIN_HEADERS)
        assert (response.status_code, response.json()) == (403, forbidden)
    assert client.get("/schemes/apy").json()["review_state"] == "awaiting_approval"


def test_unset_officer_keys_fail_closed(client, monkeypatch):
    monkeypatch.delenv("DISHARI_OFFICER_KEYS")
    disabled = {"error": "Officer review is disabled."}
    for response in (post_revision(client, officer_rule()), approve(client, 1, officer_headers(CHECKER)),
                     approve(client, 1, ADMIN_HEADERS)):
        assert (response.status_code, response.json()) == (503, disabled)
    assert client.get("/schemes/apy").json()["review_state"] == "awaiting_approval"


def test_author_may_reject_own_revision(client):
    assert post_revision(client, officer_rule()).status_code == 200
    rejected = client.post("/schemes/apy/2/reject", json={"reason": "Withdrawn by author."},
                           headers=officer_headers(MAKER))
    assert rejected.status_code == 200 and (rejected.json()["reviewer"], rejected.json()["author"]) == (MAKER, MAKER)


# --- the same verifier as /compile -----------------------------------------------------------------

def test_unquoted_sentence_is_quarantined(client):
    rule = officer_rule()
    rule["rule"]["all"][2]["source"] = "Applicants must be between 18 and 40 years of age."  # not in FIN-04
    response = post_revision(client, rule)
    assert response.status_code == 200, response.json()
    verification = response.json()["verification"]
    assert verification["status"] == "quarantined"
    assert any(reason.startswith("quote_in_source:") for reason in verification["review_reasons"])
    assert client.get("/schemes/apy").json()["review_state"] == "quarantined"
    refused = approve(client, 2, officer_headers(CHECKER))
    assert (refused.status_code, refused.json()) == (409, {"error": "Quarantined revisions cannot be approved or rejected."})


def test_wrong_field_number_is_quarantined_by_field_unit(client):
    rule = officer_rule()
    rule["rule"]["all"][2] = {"field": "loan_amount_requested", "op": "between", "value": [18, 40],
                              "source": AGE_SENTENCE}
    response = post_revision(client, rule)
    assert response.status_code == 200, response.json()
    verification = response.json()["verification"]
    assert verification["status"] == "quarantined"
    assert all(check["passed"] for check in verification["checks"])  # only field_unit catches it
    assert verification["review_reasons"]
    assert all(reason.startswith("field_unit: ") for reason in verification["review_reasons"])
    assert approve(client, 2, officer_headers(CHECKER)).status_code == 409


def test_verified_but_unevaluable_rule_is_422_with_the_reason(client):
    """age is_true passes every verifier check, but the evaluator has no is_true for an integer."""
    rule = officer_rule()
    rule["rule"]["all"].append({"field": "age", "op": "is_true", "source": AGE_SENTENCE})
    response = post_revision(client, rule)
    assert (response.status_code, response.json()) == (422, {"error": (
        "Officer revision passed verification but cannot be evaluated: "
        "Rule uses an unsupported operator or field combination.")})
    assert client.get("/schemes/apy").json()["version"] == 1  # nothing stored


# --- what the server stamps, and what it refuses ---------------------------------------------------

def test_server_stamps_provenance_over_what_the_officer_sends(client):
    fetched = client.get("/schemes/apy").json()["envelope"]  # the model draft, edited and posted back
    fetched["compiled_with"] = {"model": "spoofed", "prompt_version": "p9"}
    fetched["version"] = 99
    response = post_revision(client, fetched, based_on_version=1)
    assert response.status_code == 200, response.json()
    envelope = response.json()["envelope"]
    assert envelope["version"] == 2 and envelope["source_hash"] == fetched["source_hash"]
    assert envelope["compiled_with"] == {"author": MAKER, "method": "officer", "based_on_version": 1}


@pytest.mark.parametrize(("path", "body", "status", "error"), [
    ("/schemes/nope/revisions", {"envelope": {"rule": {}}}, 404, "Scheme not found."),
    (REVISIONS, {"envelope": {"rule": {}}, "based_on_version": 7}, 404, "Base revision not found."),
    (REVISIONS, {"envelope": {"rule": {}, "scheme_id": "other"}}, 422,
     "Officer revision envelope names a different scheme."),
    (REVISIONS, {"envelope": {"rule": {}, "notes": "x"}}, 422, "Officer revision envelope is invalid."),
    (REVISIONS, {"envelope": {"rule": []}}, 422, "Officer revision envelope is invalid."),
    (REVISIONS, {"envelope": {"rule": {}, "valid_from": "soon"}}, 422, "Officer revision envelope is invalid."),
])
def test_bad_officer_revisions_are_refused_and_nothing_is_stored(client, database, path, body, status, error):  # noqa: F811
    response = client.post(path, json=body, headers=officer_headers(MAKER))
    assert (response.status_code, response.json()) == (status, {"error": error})
    assert database.get_latest_version("apy") == 1


def test_blank_author_and_missing_or_wrong_key_are_refused(client):
    assert post_revision(client, officer_rule(), author="  ").status_code == 422
    assert post_revision(client, officer_rule(), headers={}).status_code == 401
    assert post_revision(client, officer_rule(), headers={"X-Admin-Key": "wrong"}).status_code == 401


# --- the model compile flow is unchanged -----------------------------------------------------------

def test_model_revision_keeps_model_provenance_and_any_officer_can_approve(client):
    details = client.get("/schemes/apy").json()
    assert details["envelope"]["compiled_with"] == FIN04["compiled_with"]
    assert (details["method"], details["author"], details["based_on_version"]) == ("model", None, None)
    approved = approve(client, 1, officer_headers(MAKER))
    assert approved.status_code == 200 and (approved.json()["reviewer"], approved.json()["author"]) == (MAKER, None)


def test_an_officer_key_can_also_compile(client):
    compiled = client.post("/compile", json={"name": "APY", "source_text": FIN04_TEXT, "scheme_id": "apy"},
                           headers=officer_headers(CHECKER))
    assert compiled.status_code == 200 and compiled.json()["envelope"]["version"] == 2


# --- the shared contract and the evaluator accept both forms ---------------------------------------

def test_contract_and_evaluator_accept_officer_compiled_with():
    for compiled_with in ({"author": MAKER, "method": "officer"},
                          {"author": MAKER, "method": "officer", "based_on_version": 1}):
        assert valid_compiled_with(compiled_with)
        assert VALIDATOR.is_valid({**FIN04, "fact_schema_version": "3", "compiled_with": compiled_with})
    for bad in ({"author": MAKER}, {"author": " ", "method": "officer"}, {"author": MAKER, "method": "model"},
                {"author": MAKER, "method": "officer", "based_on_version": 0},
                {"author": MAKER, "method": "officer", "model": "x"}):
        assert not valid_compiled_with(bad)
        assert not VALIDATOR.is_valid({**FIN04, "fact_schema_version": "3", "compiled_with": bad})
