"""Officer-approved registry extensions: versioned, append-only, and pinned per compiled rule."""

import copy
import json
import sqlite3
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from conftest import ADMIN_HEADERS, OFFICER_KEYS, officer_headers
from dishari import api, db, registry
from dishari.compilation import CompilationAdapters
from test_db import scheme_record, store
from test_api_integration import (  # Synthetic fake compiler, verifier and source index; no network.
    BASE_FACTS, DATE, SCHEME, SOURCE, TEST_SALT, compile_approved, compile_scheme, evaluate_scheme,
    synthetic_compiler, synthetic_source, synthetic_verifier,
)

FIELD = "fishing_boat_count"
PROPOSAL = {
    "name": FIELD, "type": "integer", "unit": "count", "classification": "not_suggestible",
    "label": "Fishing boats owned", "definition": "Registered fishing boats the applicant owns.",
    "source_sentence": "The applicant must own at least one registered fishing boat.",
    "doc_id": "fis-01", "proposed_by": "Officer R. Das",  # a configured officer: proposals use his key
}
ELIGIBLE = {**BASE_FACTS, "annual_family_income": 200000}
BASE = json.loads((Path(__file__).resolve().parents[1] / "contracts/registry.json").read_text(encoding="utf-8"))
# Flip to make the synthetic compiler add a leaf on the extension field (a rule written after approval).
uses_extension = {"on": False}


def extension_compiler(source_text, scheme_id):
    envelope = synthetic_compiler(source_text, scheme_id)  # stamps the base version "3", as a real compiler would
    if uses_extension["on"]:
        leaf = {"field": FIELD, "op": "gte", "value": 1, "source": PROPOSAL["source_sentence"]}
        envelope["rule"] = {"all": [envelope["rule"], leaf]}
    return envelope


@pytest.fixture
def database(tmp_path):
    path = (tmp_path / "extensions.sqlite3").as_posix()
    return db.Database(f"sqlite:///{quote(path, safe='/:')}", facts_salt=TEST_SALT)


@pytest.fixture
def client(database):
    uses_extension["on"] = False
    adapters = CompilationAdapters(extension_compiler, synthetic_verifier, synthetic_source)
    with TestClient(api.create_app(database=database, compilation=adapters)) as test_client:
        yield test_client


def propose(client, **changes):
    return client.post("/registry/proposals", json={**PROPOSAL, **changes},
                       headers=officer_headers(PROPOSAL["proposed_by"]))


def approve(client, seq, reviewer="Officer A. Sen"):
    """The reviewer's own officer key; the body names the same officer."""
    return client.post(f"/registry/proposals/{seq}/approve", json={"reviewer": reviewer},
                       headers=officer_headers(reviewer))


def reject(client, seq, reason, reviewer="Another Officer"):
    return client.post(f"/registry/proposals/{seq}/reject", json={"reason": reason},
                       headers=officer_headers(reviewer))


def add_field(client, **changes):
    proposed = propose(client, **changes)
    assert proposed.status_code == 201, proposed.text
    approved = approve(client, proposed.json()["seq"])
    assert approved.status_code == 200, approved.text
    return approved.json()


def row(seq, name, **changes):
    return {**PROPOSAL, "seq": seq, "name": name, **changes}


# --- merging and versions ------------------------------------------------------------------------

def test_merging_is_deterministic_and_zero_extensions_is_exactly_the_base():
    base = registry.load()
    rows = [row(4, "boat_count"), row(2, "net_count")]
    first, second = registry.merge_extensions(base, rows), registry.merge_extensions(copy.deepcopy(base), rows)
    assert first == second and json.dumps(first) == json.dumps(second)
    assert (first["version"], first["base_version"]) == ("3.2", "3")
    assert list(first["fields"])[-2:] == ["boat_count", "net_count"]  # approval order, not seq order
    assert registry.merge_extensions(base, []) == base == BASE
    assert base == registry.load()  # never mutated
    assert [registry.extension_count(v, "2") for v in ("2", "2.3", "2.0", "2.03", "3.1", "2.x", 2)] == [
        0, 3, None, None, None, None, None]


def test_zero_extensions_change_nothing(client):
    assert client.get("/registry").json() == BASE
    assert client.get("/registry/proposals").json() == []
    assert compile_approved(client).json()["envelope"]["fact_schema_version"] == "3"


def test_approving_bumps_the_version_and_adds_the_field(client):
    proposed = propose(client)
    assert proposed.status_code == 201
    assert {key: proposed.json()[key] for key in ("seq", "name", "status", "decided_by", "row_hash")} == {
        "seq": 1, "name": FIELD, "status": "proposed", "decided_by": None, "row_hash": None}
    assert client.get("/registry").json()["version"] == "3"  # a proposal alone changes nothing

    decided = approve(client, 1).json()
    assert (decided["status"], decided["decided_by"], decided["approved_index"]) == ("approved", "Officer A. Sen", 1)
    assert len(decided["row_hash"]) == 64
    effective = client.get("/registry").json()
    assert (effective["version"], effective["base_version"]) == ("3.1", "3")
    assert effective["fields"][FIELD] == {
        "type": "integer", "classification": "not_suggestible", "label": "Fishing boats owned", "unit": "count",
        "definition": PROPOSAL["definition"], "source_sentence": PROPOSAL["source_sentence"],
        "doc_id": "fis-01", "extension_seq": 1}
    assert {name: effective["fields"][name] for name in BASE["fields"]} == BASE["fields"]

    add_field(client, name="fishing_net_count")
    assert client.get("/registry").json()["version"] == "3.2"


def test_out_of_order_approval_keeps_every_snapshot_stable(client, database):
    first, second = propose(client).json(), propose(client, name="fishing_net_count").json()
    approve(client, second["seq"])
    assert list(database.registry_snapshot("3.1")["fields"])[-1] == "fishing_net_count"
    approve(client, first["seq"])
    assert list(database.registry_snapshot("3.1")["fields"])[-1] == "fishing_net_count"
    assert list(database.registry_snapshot("3.2")["fields"])[-2:] == ["fishing_net_count", FIELD]
    assert database.registry_snapshot("3") == BASE
    for version in ("3.3", "2", "4", "3.0", None):
        with pytest.raises(registry.RegistryVersionUnavailable):
            database.registry_snapshot(version)


# --- what can never be a field -------------------------------------------------------------------

@pytest.mark.parametrize(("changes", "message"), [
    ({"name": "annual_family_income"}, "name annual_family_income is a base registry field."),
    ({"name": "holds"}, "name holds is a registry document name."),
    ({"classification": "actionable"}, "classification must be not_suggestible or immutable."),
    ({"name": "boat__source"}, "name cannot end in __source or __as_of."),
    ({"name": "boat__as_of"}, "name cannot end in __source or __as_of."),
    ({"name": "Boat Count"}, "name must be lowercase letters, digits and underscores, starting with a letter."),
    ({"type": "enum"}, "type must be one of: boolean, date, decimal, integer, string."),
    ({"type": "boolean"}, "unit must be a registry unit, and only on an integer or decimal field."),
    ({"unit": "furlongs"}, "unit must be a registry unit, and only on an integer or decimal field."),
    ({"label": "  "}, "label must be nonempty text of at most 200 characters."),
])
def test_unacceptable_proposals_are_422(client, changes, message):
    response = propose(client, **changes)
    assert (response.status_code, response.json()) == (422, {"error": message})
    assert client.get("/registry/proposals").json() == []


@pytest.mark.parametrize("extra", [{"computed_by": "book_prepass"}, {"derived_from": "dob"},
                                   {"allowed_values": ["a"]}, {"min_source": "bank_record"}])
def test_computed_derived_or_other_metadata_is_refused(client, extra):
    response = client.post("/registry/proposals", json={**PROPOSAL, **extra},
                           headers=officer_headers(PROPOSAL["proposed_by"]))
    assert response.status_code == 422
    assert client.get("/registry/proposals").json() == []


def test_an_approved_field_cannot_be_changed_or_proposed_again(client, database):
    add_field(client)
    for changes in ({}, {"unit": "years"}, {"type": "decimal"}, {"classification": "immutable"},
                    {"definition": "A different meaning."}):
        response = propose(client, **changes)
        assert response.status_code == 409, changes
        assert response.json() == {"error": f"Field {FIELD} is already approved; a change needs a new field name."}
    assert len(client.get("/registry/proposals").json()) == 1

    path = database._path
    with sqlite3.connect(path) as connection:
        for statement in ("UPDATE registry_extensions SET unit = 'years'",
                          "UPDATE registry_extensions SET status = 'rejected', reason = 'x'",
                          "DELETE FROM registry_extensions"):
            with pytest.raises(sqlite3.IntegrityError, match="Registry extension is immutable|cannot be deleted"):
                connection.execute(statement)
    with sqlite3.connect(path) as connection:  # Even with the trigger dropped, row_hash catches the edit.
        connection.execute("DROP TRIGGER registry_extensions_final")
        connection.execute("UPDATE registry_extensions SET unit = 'years'")
        connection.execute(db._REGISTRY_EXTENSIONS_FINAL_SQL)
    with pytest.raises(registry.RegistryLoadError):
        database.effective_registry()
    assert client.post("/evaluate", json={"scheme_id": SCHEME, "facts": {}, "evaluation_date": DATE}).status_code == 503


def test_pending_duplicates_decisions_and_admin_key(client):
    assert propose(client).status_code == 201
    assert propose(client).json() == {"error": f"Field {FIELD} is already awaiting a decision."}
    rejected = reject(client, 1, "Use a boolean instead.")
    assert (rejected.status_code, rejected.json()["status"], rejected.json()["reason"]) == (
        200, "rejected", "Use a boolean instead.")
    assert rejected.json()["decided_by"] == "Another Officer"  # from the key
    for decide in (lambda: approve(client, 1), lambda: reject(client, 1, "again", reviewer="Officer R. Das")):
        assert decide().json() == {"error": "Registry extension proposal already has a decision."}
    assert client.get("/registry").json()["version"] == "3"
    assert propose(client).status_code == 201  # a rejected name may be proposed again
    assert approve(client, 2).status_code == 200
    assert approve(client, 2).status_code == 409
    assert approve(client, 99).status_code == 404
    assert client.post("/registry/proposals/2/reject", headers=officer_headers("Officer R. Das"),
                       json={}).status_code == 422  # a reason is required
    for path, body in (("/registry/proposals", PROPOSAL), ("/registry/proposals/1/approve", {"reviewer": "x"}),
                       ("/registry/proposals/1/reject", {"reviewer": "x", "reason": "y"})):
        assert client.post(path, json=body).status_code == 401
    assert client.get("/registry/proposals").status_code == 200  # reading needs no key


# --- registry decisions: the officer comes from the key ---------------------------------------------

FORBIDDEN = {"error": "The admin key cannot author, approve or reject. Use an officer key."}
MISMATCH = {"error": "The name in the request does not match the officer key."}


def test_reviewer_is_taken_from_the_officer_key(client, database):
    assert propose(client).status_code == 201
    approved = client.post("/registry/proposals/1/approve", json={}, headers=officer_headers("Another Officer"))
    assert approved.status_code == 200, approved.text
    assert approved.json()["decided_by"] == "Another Officer"
    assert [(row["status"], row["decided_by"]) for row in database.list_extensions()] == [("approved", "Another Officer")]


def test_admin_key_cannot_decide_a_registry_field(client, database):
    assert propose(client).status_code == 201  # proposing still takes the admin key
    for path, body in (("approve", {}), ("approve", {"reviewer": "Officer A. Sen"}), ("reject", {"reason": "No."})):
        response = client.post(f"/registry/proposals/1/{path}", json=body, headers=ADMIN_HEADERS)
        assert (response.status_code, response.json()) == (403, FORBIDDEN)
    assert [row["status"] for row in database.list_extensions()] == ["proposed"]
    assert client.get("/registry").json()["version"] == "3"


def test_body_reviewer_must_match_the_key(client, database):
    assert propose(client).status_code == 201
    sen = officer_headers("Officer A. Sen")
    for path, body in (("approve", {"reviewer": "Officer R. Das"}),
                       ("reject", {"reviewer": "Somebody Else", "reason": "No."})):
        response = client.post(f"/registry/proposals/1/{path}", json=body, headers=sen)
        assert (response.status_code, response.json()) == (422, MISMATCH)
    assert [row["status"] for row in database.list_extensions()] == ["proposed"]  # nothing recorded
    same = client.post("/registry/proposals/1/approve", json={"reviewer": " officer a.  SEN"}, headers=sen)
    assert same.status_code == 200 and same.json()["decided_by"] == "Officer A. Sen"  # stored as the key's name


def test_registry_decisions_fail_closed_without_officer_keys(client, database, monkeypatch):
    assert propose(client).status_code == 201
    monkeypatch.delenv("DISHARI_OFFICER_KEYS")
    for headers in (ADMIN_HEADERS, {"X-Admin-Key": OFFICER_KEYS["Officer A. Sen"]}):
        for path, body in (("approve", {}), ("reject", {"reason": "No."})):
            response = client.post(f"/registry/proposals/1/{path}", json=body, headers=headers)
            assert (response.status_code, response.json()) == (503, {"error": "Officer review is disabled."})
    assert [row["status"] for row in database.list_extensions()] == ["proposed"]


# --- proposals: proposer from the key, no self-approval ---------------------------------------------

SELF_APPROVAL = {"error": "The proposer of a registry field cannot approve it."}
BODY = {key: value for key, value in PROPOSAL.items() if key != "proposed_by"}


def test_proposer_is_taken_from_the_key(client, database):
    by_officer = client.post("/registry/proposals", json=BODY, headers=officer_headers("Officer A. Sen"))
    assert by_officer.status_code == 201, by_officer.text
    assert by_officer.json()["proposed_by"] == "Officer A. Sen"
    assert reject(client, 1, "Duplicate.").status_code == 200
    by_admin = client.post("/registry/proposals", json=BODY, headers=ADMIN_HEADERS)
    assert by_admin.status_code == 201 and by_admin.json()["proposed_by"] == "admin"
    assert client.post("/registry/proposals", json={**BODY, "name": "other_field", "proposed_by": " ADMIN "},
                       headers=ADMIN_HEADERS).json()["proposed_by"] == "admin"
    assert approve(client, by_admin.json()["seq"]).status_code == 200  # any officer may approve an admin proposal
    assert [row["proposed_by"] for row in database.list_extensions()] == ["Officer A. Sen", "admin", "admin"]


@pytest.mark.parametrize(("headers", "claimed"), [
    (officer_headers("Officer R. Das"), "Officer A. Sen"),
    (officer_headers("Officer R. Das"), "admin"),
    (ADMIN_HEADERS, "Officer R. Das"),
])
def test_body_proposer_must_match_the_key(client, database, headers, claimed):
    response = client.post("/registry/proposals", json={**BODY, "proposed_by": claimed}, headers=headers)
    assert (response.status_code, response.json()) == (
        422, {"error": "The name in the request does not match the officer key."})
    assert database.list_extensions() == []


def test_proposer_cannot_approve_own_field(client, database, monkeypatch):
    keys = {**OFFICER_KEYS, "officer  r. DAS": "test-officer-key-das-second-not-a-secret"}
    monkeypatch.setenv("DISHARI_OFFICER_KEYS", json.dumps(keys))
    assert propose(client).json()["proposed_by"] == "Officer R. Das"
    for headers in (officer_headers("Officer R. Das"), {"X-Admin-Key": keys["officer  r. DAS"]}):  # either key
        refused = client.post("/registry/proposals/1/approve", json={}, headers=headers)
        assert (refused.status_code, refused.json()) == (409, SELF_APPROVAL)
    assert [row["status"] for row in database.list_extensions()] == ["proposed"]  # nothing recorded
    assert client.get("/registry").json()["version"] == "3"
    approved = approve(client, 1)  # Officer A. Sen
    assert approved.status_code == 200 and approved.json()["decided_by"] == "Officer A. Sen"


def test_proposer_may_withdraw_own_field_by_rejecting_it(client):
    assert propose(client).status_code == 201
    rejected = reject(client, 1, "Withdrawn.", reviewer="Officer R. Das")
    assert rejected.status_code == 200 and rejected.json()["decided_by"] == "Officer R. Das"


def test_an_officer_named_admin_makes_the_officer_keys_invalid(client, monkeypatch):
    """"admin" records the admin key, so an officer may not share it: review fails closed."""
    monkeypatch.setenv("DISHARI_OFFICER_KEYS", json.dumps({**OFFICER_KEYS, " Admin": "test-officer-key-admin-x"}))
    assert propose(client).status_code == 401  # officer keys are ignored on non-review routes
    assert client.post("/registry/proposals", json=BODY, headers=ADMIN_HEADERS).status_code == 201
    response = client.post("/registry/proposals/1/approve", json={}, headers=officer_headers("Officer A. Sen"))
    assert (response.status_code, response.json()) == (503, {"error": "Officer review is disabled."})


# --- pinning: old rules and old decisions never move ---------------------------------------------

def test_a_rule_compiled_before_an_extension_evaluates_identically_after(client, database):
    compile_approved(client)
    facts_list = [ELIGIBLE, {**BASE_FACTS, "social_category": "OBC"}, BASE_FACTS]
    before = [evaluate_scheme(client, facts).json() for facts in facts_list]
    head = database.proof_head()
    add_field(client)
    after = [evaluate_scheme(client, facts).json() for facts in facts_list]
    assert after == before
    assert evaluate_scheme(client, {**ELIGIBLE, FIELD: 2}).json() == before[0]  # newer fact: checked, not used
    bad = evaluate_scheme(client, {**ELIGIBLE, FIELD: "two"})
    assert (bad.status_code, bad.json()) == (422, {"error": f"Invalid applicant fact: {FIELD}."})
    assert database.get_scheme(SCHEME)["envelope"]["fact_schema_version"] == "3"
    assert database.proof_head()["seq"] == head["seq"] + 4
    assert client.get("/proof/verify").json()["intact"] is True


def test_replay_of_an_old_decision_still_works_after_an_extension(client, database):
    compile_approved(client)
    assert evaluate_scheme(client, ELIGIBLE).status_code == 200
    [stored] = database.list_evaluations()
    add_field(client)
    add_field(client, name="fishing_net_count")
    response = client.post(f"/evaluations/{stored['id']}/replay", json={"facts": ELIGIBLE})
    assert response.status_code == 200, response.text
    assert response.json()["identical"] is True


def test_a_rule_compiled_after_approval_can_use_the_new_field(client, database):
    compile_approved(client)  # revision 1, registry "3"
    add_field(client)
    uses_extension["on"] = True
    envelope = compile_approved(client).json()["envelope"]  # revision 2, registry "3.1"
    assert (envelope["version"], envelope["fact_schema_version"]) == (2, "3.1")

    assert evaluate_scheme(client, {**ELIGIBLE, FIELD: 1}).json()["verdict"] == "eligible"
    assert evaluate_scheme(client, {**ELIGIBLE, FIELD: 0}).json()["verdict"] == "not_eligible"
    missing = evaluate_scheme(client, ELIGIBLE).json()
    assert (missing["verdict"], missing["missing"]) == ("insufficient_data", [FIELD])
    add_field(client, name="fishing_net_count")  # a later approval does not move revision 2 either
    assert evaluate_scheme(client, {**ELIGIBLE, FIELD: 1}).json()["verdict"] == "eligible"

    [*_, last] = database.list_evaluations()
    replay = client.post(f"/evaluations/{last['id']}/replay", json={"facts": {**ELIGIBLE, FIELD: 1}})
    assert replay.json()["identical"] is True

    rows = [{"id": "a", "facts": {**ELIGIBLE, FIELD: 0}}, {"id": "b", "facts": {**ELIGIBLE, FIELD: 3}}]
    compared = client.post("/compare", json={"scheme_a": {"scheme_id": SCHEME, "version": 1},
                                             "scheme_b": {"scheme_id": SCHEME, "version": 2},
                                             "rows": rows, "evaluation_date": DATE})
    assert compared.status_code == 200, compared.text
    assert compared.json()["summary"]["transitions"] == {"eligible->not_eligible": 1}
    book = f"account_id,state_of_residence,social_category,annual_family_income,{FIELD}\na,WB,SC,200000,0\n"
    batch = client.post("/batch", params={"scheme_a": SCHEME, "version_a": 1, "scheme_b": SCHEME, "version_b": 2,
                                          "evaluation_date": DATE}, content=book, headers={"Content-Type": "text/csv"})
    assert batch.status_code == 200, batch.text
    assert batch.json()["summary"]["changed"] == 1
    advice = client.post("/path-to-eligible", json={"scheme_id": SCHEME, "facts": ELIGIBLE, "evaluation_date": DATE})
    assert advice.status_code == 200 and advice.json()["provide"][0]["field"] == FIELD


def test_compile_adapters_see_the_effective_registry(database):
    database.init_db()
    seq = database.propose_extension(PROPOSAL)["seq"]
    database.decide_extension(seq, reviewer="Officer", decision="approved")
    effective = database.effective_registry()
    assert not registry.is_registered(FIELD)
    with registry.using(effective):
        assert registry.is_registered(FIELD) and registry.load()["version"] == "3.1"
        assert registry.field_type(FIELD) == "integer"
    assert registry.load() == BASE


def test_a_version_that_cannot_be_rebuilt_is_still_409_on_replay(client, database, monkeypatch):
    compile_approved(client)
    assert evaluate_scheme(client, ELIGIBLE).status_code == 200
    [stored] = database.list_evaluations()
    monkeypatch.setattr(db.registry, "load", lambda: {**copy.deepcopy(BASE), "version": "4"})
    response = client.post(f"/evaluations/{stored['id']}/replay", json={"facts": ELIGIBLE})
    assert response.status_code == 409


# --- mapping and proof log -------------------------------------------------------------------------

def test_mapping_suggests_and_templates_accept_an_approved_field(client):
    export = "ACCT_NO,FISHING_BOAT_COUNT\n001,2\n002,0\n"
    template = {"name": "boats", "source_system": "core", "version": 1, "required_fields": [FIELD], "files": [{
        "role": "primary", "columns": {"ACCT_NO": "account_id", "FISHING_BOAT_COUNT": FIELD},
        "transforms": {FIELD: {"number_format": "plain"}}}]}
    body = {"template": template, "confirmed_columns": ["ACCT_NO", "FISHING_BOAT_COUNT"]}

    def suggested():
        response = client.post("/mappings/suggest", content=export, headers={"Content-Type": "text/csv"})
        [column] = [entry for entry in response.json()["columns"] if entry["column"] == "FISHING_BOAT_COUNT"]
        return [candidate["field"] for candidate in column["candidates"]]

    assert FIELD not in suggested()
    assert client.post("/mappings", json=body, headers=ADMIN_HEADERS).status_code == 422
    add_field(client)
    assert suggested()[0] == FIELD
    assert client.post("/mappings", json=body, headers=ADMIN_HEADERS).status_code == 201


def test_proof_entries_carry_the_registry_version_and_stay_verifiable(client, database):
    compile_approved(client)
    assert evaluate_scheme(client, ELIGIBLE).status_code == 200
    add_field(client)
    uses_extension["on"] = True
    compile_approved(client)
    assert evaluate_scheme(client, {**ELIGIBLE, FIELD: 1}).status_code == 200

    with sqlite3.connect(database._path) as connection:
        connection.row_factory = sqlite3.Row
        entries = connection.execute(
            f"SELECT p.seq, p.prev_hash, p.entry_hash, e.*, s.source_hash, s.envelope FROM proof_log p "
            f"JOIN evaluations e ON e.id = p.evaluation_id "
            f"JOIN schemes s ON s.scheme_id = e.scheme_id AND s.version = e.version ORDER BY p.seq").fetchall()
    payloads = [db._entry_payload(entry["seq"], entry["prev_hash"], entry) for entry in entries]
    # Registry "3": hashed exactly as before extensions existed, so stored chains still verify.
    assert "registry_version" not in payloads[0]
    assert payloads[1]["registry_version"] == "3.1"
    assert [db._entry_hash(e["seq"], e["prev_hash"], e) for e in entries] == [e["entry_hash"] for e in entries]
    tampered = {**payloads[1], "registry_version": "3"}
    assert db._json_text(tampered, db.DatabaseOperationError, "", canonical=True) != db._json_text(
        payloads[1], db.DatabaseOperationError, "", canonical=True)
    assert client.get("/proof/verify").json() == {
        "intact": True, "entries": 2, "head": entries[-1]["entry_hash"], "first_break": None}


def test_a_scheme_stamped_with_an_unknown_registry_version_is_refused(database):
    database.init_db()
    envelope = {**synthetic_compiler(SOURCE, SCHEME), "fact_schema_version": "3.1"}
    with pytest.raises(db.InvalidSchemeRecordError):
        database.save_scheme(
            scheme_id=SCHEME, name="x", version=1, source_text=SOURCE, source_hash=envelope["source_hash"],
            envelope=envelope, verification=synthetic_verifier(envelope, SOURCE), status="quarantined",
            channel="synthetic", compiled_at="2026-11-29T00:00:00+00:00")


# --- readiness and provenance columns ------------------------------------------------------------

RULE_COLUMNS = {"AC": "account_id", "STATE": "state_of_residence", "CAT": "social_category",
                "INCOME": "annual_family_income", "PARENT": "parent_occupation"}


def save_template(client, name, columns, transforms=None):
    template = {"name": name, "source_system": "core", "version": 1, "required_fields": [], "files": [{
        "role": "primary", "columns": columns,
        "transforms": {"annual_family_income": {"number_format": "plain"}, **(transforms or {})}}]}
    response = client.post("/mappings", headers=ADMIN_HEADERS, json={
        "template": template, "confirmed_columns": list(columns)})
    assert response.status_code == 201, response.text


def test_readiness_uses_the_effective_registry(client):
    add_field(client)
    uses_extension["on"] = True
    compile_approved(client)  # the latest approved revision needs the extension field
    provenance = {"BOATS": FIELD, "BOATS_SRC": f"{FIELD}__source", "BOATS_ASOF": f"{FIELD}__as_of"}
    save_template(client, "with-boats", {**RULE_COLUMNS, **provenance},
                  {FIELD: {"number_format": "plain"}, f"{FIELD}__as_of": {"date_format": "YYYY-MM-DD"}})
    save_template(client, "without-boats", RULE_COLUMNS)

    ready = client.get("/mappings/with-boats/readiness").json()
    assert ready["registry_version"] == "3.1"
    assert ready["schemes"] == [{"scheme_id": SCHEME, "version": 1, "status": "ready"}]
    assert ready["unrecognized_columns"] == []  # the provenance columns are known, like a base field's

    blocked = client.get("/mappings/without-boats/readiness").json()
    assert blocked["schemes"] == [{"scheme_id": SCHEME, "version": 1, "status": "blocked", "blocked_by": [FIELD]}]
    [missing] = blocked["missing_fields"]
    assert (missing["field"], missing["label"], missing["classification"], missing["provide"]) == (
        FIELD, "Fishing boats owned", "not_suggestible", [FIELD])

    header = f"account_id,state_of_residence,social_category,annual_family_income,parent_occupation,{FIELD},{FIELD}__source"
    response = client.post("/readiness", content=header, headers={"Content-Type": "text/csv"}).json()
    assert response["summary"]["ready"] == 1 and response["unrecognized_columns"] == []


def test_without_approval_the_field_is_unknown_to_readiness_and_templates(client):
    response = client.post("/readiness", content=f"account_id,{FIELD},{FIELD}__source",
                           headers={"Content-Type": "text/csv"}).json()
    assert response["unrecognized_columns"] == [FIELD, f"{FIELD}__source"]
    propose(client)  # proposed, not approved: still unknown
    template = {"name": "t", "source_system": "core", "version": 1, "required_fields": [], "files": [{
        "role": "primary", "columns": {"AC": "account_id", "SRC": f"{FIELD}__source"}}]}
    saved = client.post("/mappings", headers=ADMIN_HEADERS,
                        json={"template": template, "confirmed_columns": ["AC", "SRC"]})
    assert saved.status_code == 422


def test_batch_reads_provenance_columns_for_an_extension_field(client):
    add_field(client)
    uses_extension["on"] = True
    compile_approved(client)
    book = (f"account_id,state_of_residence,social_category,annual_family_income,{FIELD},{FIELD}__source,"
            f"{FIELD}__as_of\na,WB,SC,200000,0,bank_record,2026-11-01\n")
    response = client.post("/batch", params={"scheme_a": SCHEME, "version_a": 1, "evaluation_date": DATE},
                           content=book, headers={"Content-Type": "text/csv"})
    assert response.status_code == 200, response.text
    assert [row["verdict_a"] for row in response.json()["rows"]] == ["not_eligible"]


# --- the compiler prompt lists approved extension fields -----------------------------------------

def test_compiler_prompt_lists_approved_extensions_only(database, monkeypatch):
    from dishari import adapters, compiler

    database.init_db()
    approved = database.propose_extension(PROPOSAL)["seq"]
    database.decide_extension(approved, reviewer="Officer", decision="approved")
    rejected = database.propose_extension({**PROPOSAL, "name": "rejected_boat_field"})["seq"]
    database.decide_extension(rejected, reviewer="Officer", decision="rejected", reason="Duplicate.")
    database.propose_extension({**PROPOSAL, "name": "pending_boat_field"})
    effective = database.effective_registry()

    sent = []

    class FakeMessage:
        content = json.dumps({"reference_date": None, "conversions": [], "rule": {
            "field": FIELD, "op": "gte", "value": 1, "source": PROPOSAL["source_sentence"]}})

    class FakeResponse:
        choices = [type("Choice", (), {"message": FakeMessage()})()]

    def fake_call_groq(client, messages, usage, model=compiler.MODEL):
        sent.append(copy.deepcopy(messages))
        return FakeResponse()

    # No network and no .env: the Groq client is a dummy and only call_groq would talk to it.
    monkeypatch.setattr(compiler, "load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("GROQ_API_KEY", "fake-key-for-tests")
    monkeypatch.setattr(compiler, "Groq", lambda api_key: object())
    monkeypatch.setattr(compiler, "call_groq", fake_call_groq)
    monkeypatch.setattr(adapters, "find_eligibility", lambda text: "Eligibility: own a fishing boat.")
    monkeypatch.setattr(adapters, "load_index_row", lambda source_id: {
        "title": "Boat Scheme", "scheme_key": "boat", "doc_valid_from": "", "doc_valid_to": ""})

    with registry.using(effective):
        envelope = adapters.compile_text("Some approved text.", "fis-01")
    prompt = sent[0][0]["content"]
    line = (f"- {FIELD}: integer, count; Fishing boats owned: Registered fishing boats the applicant owns.")
    assert line in prompt.splitlines()
    assert prompt.startswith(compiler.PROMPT_HEAD) and prompt.endswith(compiler.PROMPT_TAIL)
    assert prompt == compiler.system_prompt(effective)
    assert "rejected_boat_field" not in prompt and "pending_boat_field" not in prompt
    assert envelope["fact_schema_version"] == "3.1" and envelope["rule"]["field"] == FIELD

    sent.clear()
    adapters.compile_text("Some approved text.", "fis-01")  # outside /compile: registry.json only
    # No approved extension: the prompt is the one generated from registry.json, byte for byte.
    base_prompt = compiler.system_prompt(registry.load())
    assert sent[0][0]["content"] == base_prompt and FIELD not in base_prompt
    assert compiler.system_prompt() == base_prompt
    assert base_prompt == compiler.PROMPT_HEAD + compiler.registry_section(registry.load()) + compiler.PROMPT_TAIL


def test_dmn_export_uses_the_rule_registry_snapshot(client):
    compile_approved(client)  # revision 1, registry "3"
    add_field(client)
    uses_extension["on"] = True
    compile_approved(client)  # revision 2, registry "3.1", uses the new field
    response = client.get(f"/schemes/{SCHEME}/2/dmn")
    assert response.status_code == 200, response.text
    assert f"<text>{FIELD}</text>" in response.text and 'typeRef="number"' in response.text
    assert FIELD not in client.get(f"/schemes/{SCHEME}/1/dmn").text


# --- no v2 rules under a v3 registry --------------------------------------------------------------

RECOMPILE = (f"Scheme {SCHEME} was compiled against fact registry version 2, which the current registry "
             "(version 3) does not support. Recompile the scheme.")


def compile_approved_under_registry_2(client, monkeypatch):
    """Compile and approve SCHEME while the base registry is still 2, then return to 3."""
    legacy = {**copy.deepcopy(BASE), "version": "2"}  # stands in for the registry before v3 was merged
    with monkeypatch.context() as before_v3:
        before_v3.setattr(registry, "load", lambda: copy.deepcopy(legacy))
        before_v3.setattr(api, "load_registry", lambda: copy.deepcopy(legacy))
        compile_v2 = synthetic_compiler
        before_v3.setitem(globals(), "synthetic_compiler",
                          lambda text, scheme_id: {**compile_v2(text, scheme_id), "fact_schema_version": "2"})
        assert compile_approved(client).json()["envelope"]["fact_schema_version"] == "2"
        assert evaluate_scheme(client, ELIGIBLE).status_code == 200
    assert client.get("/registry").json()["version"] == "3"


def test_a_rule_stored_under_registry_2_is_refused_once_the_base_is_3(client, database, monkeypatch):
    """A rule compiled before v3 is not used against v3: it is refused with a clear error, not a crash.

    v2 rules are not supported under a v3 registry; the scheme must be recompiled. /evaluate,
    /path-to-eligible, /compare, /batch and the DMN export all give the same 409.
    """
    compile_approved_under_registry_2(client, monkeypatch)
    recompile = RECOMPILE
    response = evaluate_scheme(client, ELIGIBLE)
    assert (response.status_code, response.json()) == (409, {"error": recompile})
    assert len(database.list_evaluations()) == 1  # the refusal stored nothing

    advice = client.post("/path-to-eligible", json={"scheme_id": SCHEME, "facts": ELIGIBLE, "evaluation_date": DATE})
    assert (advice.status_code, advice.json()) == (409, {"error": recompile})
    ref = {"scheme_id": SCHEME, "version": 1}
    compared = client.post("/compare", json={"scheme_a": ref, "scheme_b": ref, "rows": [], "evaluation_date": DATE})
    assert (compared.status_code, compared.json()) == (409, {"error": recompile})
    batch = client.post("/batch", params={"scheme_a": SCHEME, "version_a": 1, "evaluation_date": DATE},
                        content="account_id,state_of_residence\na1,WB\n", headers={"Content-Type": "text/csv"})
    assert (batch.status_code, batch.json()) == (409, {"error": recompile})
    exported = client.get(f"/schemes/{SCHEME}/1/dmn")
    assert (exported.status_code, exported.json()) == (409, {"error": recompile, "review_state": "approved"})


def test_an_other_scheme_stored_under_registry_2_is_skipped_by_path_to_eligible(client, database, monkeypatch):
    """The main scheme is v3 and still answered (200); the v2 scheme among the others is skipped, never guessed."""
    compile_approved_under_registry_2(client, monkeypatch)
    main = scheme_record("citizens-only", rule={"field": "indian_citizen", "op": "is_true", "source": "Citizens only."})
    store(database, main)
    database.decide("citizens-only", 1, reviewer="Officer", decision="approved")
    head = database.proof_head()

    advice = client.post("/path-to-eligible",
                         json={"scheme_id": "citizens-only", "facts": ELIGIBLE, "evaluation_date": DATE})
    assert advice.status_code == 200, advice.text
    body = advice.json()
    assert body["verdict"] == "insufficient_data"
    assert body["other_schemes"] == {"ranked": [], "skipped": [
        {"scheme_id": SCHEME, "version": 1, "reason": "recompile", "message": RECOMPILE}]}
    assert database.proof_head() == head
