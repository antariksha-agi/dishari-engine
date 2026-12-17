"""Officer attestation on officer revisions (dishari/attestation.py).

Uses the real RBI-11 text, the real source index and the real verifier (dishari.advisories.verify).
The officer's rule and attestations are the ones scripts/demo_flow.py sends, so the demo is what
these tests check. Revision 1 comes from a stub compiler returning that rule, as /compile would store it.
"""

import copy
import csv
import importlib.util
import json
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from conftest import ADMIN_HEADERS, officer_headers
from dishari import api, compiler, db
from dishari.adapters import lookup_source
from dishari.advisories import verify
from dishari.compilation import CompilationAdapters

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("demo_flow", ROOT / "scripts" / "demo_flow.py")
demo = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(demo)

MAKER, CHECKER = "Officer R. Das", "Officer A. Sen"
SCHEME = "rbi-11"
TEXT = (ROOT / "sources" / "text" / "RBI-11.txt").read_text(encoding="utf-8")
RULE = demo.RBI_11_RULE
ATTESTATIONS = demo.ATTESTATIONS[SCHEME]
REVISIONS = f"/schemes/{SCHEME}/revisions"
ALL_REASONS = [
    "number_grounding",
    "boundary_unconfirmed: farmer_total_sanctioned_inr lte 300000",
    "boundary_unconfirmed: interest_rate_charged_pa lte 7",
    "field_unit: rule.all[1].any[0].not.all[1]",
    "field_unit: rule.all[3]",
]


def stub_compiler(text, scheme_id):
    source = lookup_source(scheme_id)
    return {"rule": copy.deepcopy(demo.RULES[scheme_id]), "scheme_id": scheme_id, "version": 1,
            "source_hash": f"sha256:{source.normalized_sha256}", "fact_schema_version": "3",
            "compiled_with": {"model": "stub", "prompt_version": compiler.PROMPT_VERSION},
            "reference_date": None, "valid_from": None, "valid_to": None, "conversions": []}


@pytest.fixture
def database(tmp_path):
    path = (tmp_path / "attestation.sqlite3").as_posix()
    database = db.Database(f"sqlite:///{quote(path, safe='/:')}", facts_salt="fictional-attestation-salt")
    database.init_db()
    proposed = database.propose_extension({**demo.EKYC_PROPOSAL, "proposed_by": MAKER})
    database.decide_extension(proposed["seq"], reviewer=CHECKER, decision="approved")
    return database


@pytest.fixture
def client(database):
    app = api.create_app(database=database, compilation=CompilationAdapters(stub_compiler, verify, lookup_source))
    with TestClient(app) as test_client:
        compiled = test_client.post("/compile", json={"name": "MISS", "source_text": TEXT, "scheme_id": SCHEME},
                                    headers=ADMIN_HEADERS)
        assert compiled.status_code == 200, compiled.json()
        yield test_client


def envelope():
    return {"rule": copy.deepcopy(RULE), "reference_date": None, "valid_from": None, "valid_to": None,
            "conversions": []}


def post(client, attestations=None, officer=MAKER):
    body = {"envelope": envelope(), "based_on_version": 1}
    if attestations is not None:
        body["attestations"] = attestations
    return client.post(REVISIONS, json=body, headers=officer_headers(officer))


def prefixes(reasons):
    return [reason for reason in ALL_REASONS if any(r.startswith(reason) for r in reasons)]


# --- existing flows are unchanged ---------------------------------------------------------------------

def test_compile_flow_is_unchanged(client):
    """A compiled revision stores the verifier's result as it is: no attestation keys at all."""
    stored = client.get(f"/schemes/{SCHEME}").json()
    assert stored["envelope"]["compiled_with"]["model"] == "stub"
    assert stored["verification"]["status"] == "quarantined"
    assert prefixes(stored["verification"]["review_reasons"]) == ALL_REASONS
    assert "verifier_status" not in stored["verification"] and "attested_reasons" not in stored["verification"]
    assert stored["review_state"] == "quarantined"
    assert not {"attestations", "attested_reasons", "verifier_status"} & stored.keys()  # shown as before


def test_revision_without_attestations_is_quarantined_exactly_as_before(client):
    response = post(client)
    assert response.status_code == 200, response.json()
    body = response.json()
    assert body["envelope"]["compiled_with"] == {"author": MAKER, "method": "officer", "based_on_version": 1}
    assert body["verification"]["status"] == "quarantined"
    assert prefixes(body["verification"]["review_reasons"]) == ALL_REASONS
    assert "attested_reasons" not in body["verification"]


def test_empty_attestation_list_is_the_same_as_none(client):
    body = post(client, []).json()
    assert "attestations" not in body["envelope"]["compiled_with"]
    assert body["verification"]["status"] == "quarantined"


# --- a fully attested revision --------------------------------------------------------------------------

def test_every_reason_attested_makes_it_live_and_nothing_is_removed(client):
    plain = post(client).json()["verification"]
    response = post(client, ATTESTATIONS)
    assert response.status_code == 200, response.json()
    body = response.json()
    verification = body["verification"]
    assert (verification["status"], verification["verifier_status"]) == ("live", "quarantined")
    # The verifier's own result is kept whole: same checks, same reasons, number_grounding still failed.
    assert verification["review_reasons"] == plain["review_reasons"]
    assert verification["checks"] == plain["checks"]
    assert [c["check"] for c in verification["checks"] if not c["passed"]] == ["number_grounding"]
    records = verification["attested_reasons"]
    assert [r["reason"] for r in records] == verification["review_reasons"]
    assert all(r["attested"] and r["attestable"] for r in records)
    by_reason = {r["reason"].split(":")[0] + ":" + ",".join(r["leaf_paths"]): r for r in records}
    assert by_reason["number_grounding:rule.all[1].any[0].not.all[1]"]["attestations"][0]["evidence"] == demo.ALLIED_CAP
    for record in records:
        for item in record["attestations"]:
            assert item["attested_by"] == MAKER and item["justification"].strip()
    # Stamped into the rule itself, with the author from the key.
    stamped = body["envelope"]["compiled_with"]["attestations"]
    assert [{k: v for k, v in item.items() if k != "attested_by"} for item in stamped] == ATTESTATIONS
    assert {item["attested_by"] for item in stamped} == {MAKER}


def test_get_and_review_queue_show_attestations(client):
    version = post(client, ATTESTATIONS).json()["envelope"]["version"]
    details = client.get(f"/schemes/{SCHEME}").json()
    assert (details["version"], details["review_state"], details["verifier_status"]) == (
        version, "awaiting_approval", "quarantined")
    assert len(details["attestations"]) == len(ATTESTATIONS)
    assert all(record["attested"] for record in details["attested_reasons"])
    (queued,) = [row for row in client.get("/review/queue").json() if row["version"] == version]
    assert queued["author"] == MAKER and queued["verifier_status"] == "quarantined"
    assert queued["attestations"] == details["attestations"]
    assert queued["attested_reasons"] == details["attested_reasons"]


def test_attested_revision_needs_a_second_officer(client):
    version = post(client, ATTESTATIONS).json()["envelope"]["version"]
    refused = client.post(f"/schemes/{SCHEME}/{version}/approve", json={}, headers=officer_headers(MAKER))
    assert (refused.status_code, refused.json()) == (409, {"error": "The author of a revision cannot approve it."})
    assert client.get(f"/schemes/{SCHEME}").json()["review_state"] == "awaiting_approval"
    approved = client.post(f"/schemes/{SCHEME}/{version}/approve", json={}, headers=officer_headers(CHECKER))
    assert approved.status_code == 200, approved.json()
    assert (approved.json()["reviewer"], approved.json()["author"]) == (CHECKER, MAKER)


def test_attestations_are_part_of_the_rule_hash(client, database):
    plain = post(client).json()["envelope"]
    attested = post(client, ATTESTATIONS).json()["envelope"]
    strip = lambda env: {**env, "version": 0, "compiled_with": {k: v for k, v in env["compiled_with"].items()
                                                                if k != "attestations"}}
    assert strip(plain) == strip(attested)  # the only difference is the attestations
    hashes = [db._rule_hash(json.dumps(env)) for env in (plain, {**attested, "version": plain["version"]})]
    assert hashes[0] != hashes[1]


# --- refusals ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("code", ["quote_in_source", "direction", "coverage", "needs_human_review",
                                  "respectively_mismatch", "unit_mismatch", "unsupported_value", ""])
def test_a_non_attestable_reason_code_is_422(client, code):
    item = {**ATTESTATIONS[0], "reason_code": code}
    response = post(client, [item])
    assert response.status_code == 422
    assert "reason_code must be one of" in response.json()["error"] or "non-empty" in response.json()["error"]


def test_a_reason_the_verifier_cannot_tie_to_a_leaf_stays_unattested(client):
    """A made-up quote is quote_in_source (never attestable): attesting everything else leaves it quarantined."""
    rule = copy.deepcopy(RULE)
    rule["all"][4]["source"] = "Aadhaar authentication is optional."  # not in the circular
    body = {"envelope": {**envelope(), "rule": rule}, "based_on_version": 1, "attestations": ATTESTATIONS}
    response = client.post(REVISIONS, json=body, headers=officer_headers(MAKER))
    assert response.status_code == 200, response.json()
    verification = response.json()["verification"]
    assert verification["status"] == "quarantined"
    (left,) = [r for r in verification["attested_reasons"] if not r["attested"]]
    assert left["reason_code"] == "quote_in_source" and left["attestable"] is False and left["leaf_paths"] == []


@pytest.mark.parametrize("evidence", [
    "Interest subvention will be available on any loan amount.",                 # made up
    demo.LENDING_RATE_TABLE.replace("7%", "9%"),                                  # one character off
    "2025-26 | 7% | 1.50% | approved",                                           # verbatim row plus extra text
])
def test_evidence_not_verbatim_in_the_source_is_422(client, evidence):
    items = copy.deepcopy(ATTESTATIONS)
    items[1]["evidence"] = evidence
    response = post(client, items)
    assert response.status_code == 422
    assert response.json()["error"] == "attestations[1]: evidence does not appear in the scheme's source text."
    assert client.get(f"/schemes/{SCHEME}").json()["version"] == 1  # nothing stored


def test_evidence_is_matched_with_whitespace_collapsed_like_quote_in_source(client):
    items = copy.deepcopy(ATTESTATIONS)
    items[1]["evidence"] = items[1]["evidence"].replace(" | ", "  |\n ")
    assert post(client, items).json()["verification"]["status"] == "live"


def test_partial_attestation_stays_quarantined(client):
    response = post(client, ATTESTATIONS[:-1])  # field_unit on the allied-only leaf left out
    assert response.status_code == 200, response.json()
    verification = response.json()["verification"]
    assert (verification["status"], verification["verifier_status"]) == ("quarantined", "quarantined")
    unattested = [r["reason"] for r in verification["attested_reasons"] if not r["attested"]]
    assert prefixes(unattested) == ["field_unit: rule.all[1].any[0].not.all[1]"]
    assert client.get(f"/schemes/{SCHEME}").json()["review_state"] == "quarantined"
    refused = client.post(f"/schemes/{SCHEME}/2/approve", json={}, headers=officer_headers(CHECKER))
    assert refused.status_code == 409


def test_attesting_one_code_does_not_attest_another_on_the_same_leaf(client):
    items = [item for item in ATTESTATIONS if not (item["leaf_path"] == demo.RATE_LEAF
                                                   and item["reason_code"] == "field_unit")]
    verification = post(client, items).json()["verification"]
    unattested = [r["reason"] for r in verification["attested_reasons"] if not r["attested"]]
    assert prefixes(unattested) == ["field_unit: rule.all[3]"] and verification["status"] == "quarantined"


@pytest.mark.parametrize("change, message", [
    ({"leaf_path": "rule.all[9]"}, "attestations[0]: leaf_path 'rule.all[9]' is not a condition of the rule."),
    ({"leaf_path": "rule.all[4]"},  # ekyc leaf: real, but the verifier has nothing against it
     "Attestation of boundary_unconfirmed on rule.all[4] matches no review reason of the verifier."),
    ({"justification": "  "}, "attestations[0]: every value must be non-empty text."),
])
def test_bad_or_unmatched_attestations_are_422(client, change, message):
    response = post(client, [{**ATTESTATIONS[0], **change}] + ATTESTATIONS[1:])
    assert (response.status_code, response.json()) == (422, {"error": message})


@pytest.mark.parametrize("items", [
    "not a list", [{"leaf_path": "rule.all[0]"}], [{**ATTESTATIONS[0], "attested_by": MAKER}],
    [ATTESTATIONS[0], ATTESTATIONS[0]],
])
def test_malformed_attestations_are_422(client, items):
    response = post(client, items)
    assert response.status_code == 422


def test_attestation_on_an_already_live_rule_is_422(client):
    """RBI-12-A1 para 10 verifies live: there is no reason to attest, so any attestation is refused."""
    database = client.app.state.database
    text = (ROOT / "sources" / "text" / "RBI-12-A1.txt").read_text(encoding="utf-8")
    assert client.post("/compile", json={"name": "SFB", "source_text": text, "scheme_id": "rbi-12-a1"},
                       headers=ADMIN_HEADERS).status_code == 200
    item = {"leaf_path": "rule.all[0]", "reason_code": "boundary_unconfirmed", "evidence": demo.GROUP_CAP,
            "justification": "Not needed."}
    body = {"envelope": {**envelope(), "rule": demo.RBI_12_A1_RULE}, "attestations": [item]}
    response = client.post("/schemes/rbi-12-a1/revisions", json=body, headers=officer_headers(MAKER))
    assert response.status_code == 422
    assert database.get_latest_version("rbi-12-a1") == 1


# --- the database refuses a live record whose attestations do not cover its reasons ----------------------

def test_database_refuses_live_with_attestations_stripped_from_the_rule(client, database):
    stored = client.get(f"/schemes/{SCHEME}").json()
    attested = post(client, ATTESTATIONS).json()
    record = dict(scheme_id=SCHEME, name="MISS", source_text=TEXT, source_hash=stored["envelope"]["source_hash"],
                  channel="official_page", compiled_at="2026-12-17T00:00:00+00:00", source_use="compile_now",
                  status="live")
    tampered = copy.deepcopy(attested["envelope"])
    del tampered["compiled_with"]["attestations"]
    tampered["version"] = 9
    with pytest.raises(db.InvalidSchemeRecordError):
        database.save_scheme(version=9, envelope=tampered, verification=attested["verification"], **record)
    forged = copy.deepcopy(attested["verification"])
    forged["attested_reasons"][0]["attested"] = False
    with pytest.raises(db.InvalidSchemeRecordError):
        database.save_scheme(version=9, envelope={**attested["envelope"], "version": 9}, verification=forged,
                             **record)
    ok = database.save_scheme(version=9, envelope={**attested["envelope"], "version": 9},
                              verification=attested["verification"], **record)
    assert ok["status"] == "live"


# --- end to end: the attested revision screens the book ---------------------------------------------------

def test_approved_attested_rbi_11_flags_exactly_the_planted_mis_rows(client):
    version = post(client, ATTESTATIONS).json()["envelope"]["version"]
    assert client.post(f"/schemes/{SCHEME}/{version}/approve", json={},
                       headers=officer_headers(CHECKER)).status_code == 200
    book = (ROOT / "data" / "loan_book" / "kcc_book.csv").read_text(encoding="utf-8")
    profile = json.loads((ROOT / "data" / "loan_book" / "bank_profile.json").read_text(encoding="utf-8"))
    response = client.post("/batch", params={"scheme_a": SCHEME, "version_a": version,
                                             "evaluation_date": profile["evaluation_date"]},
                           json={"book": book, "bank_profile": profile["bank_profile"]})
    assert response.status_code == 200, response.json()
    flagged = {row["account_id"]: row["verdict_a"] for row in response.json()["rows"]}
    with (ROOT / "data" / "loan_book" / "expected_flags.csv").open(encoding="utf-8") as handle:
        expected = {row["account_id"]: row["expected_verdict"] for row in csv.DictReader(handle)
                    if row["case_id"] != "P8" and row["expected_verdict"] != "eligible"}
    assert flagged == expected
