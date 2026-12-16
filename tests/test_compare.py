"""compare(): two rules over the same people, who changes, and which clause did it."""

import copy
import json
import random
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dishari import api, db, registry
from dishari.compare import MAX_ROWS, InvalidRowsError, compare, rule_diff
from dishari.evaluate import UnsupportedRuleError, recompile_message
from test_api_integration import (  # Synthetic compiler, verifier and source index; no network.
    BASE_FACTS, SCHEME, compile_scheme, database, synthetic_adapters, synthetic_compiler, synthetic_verifier,
)
from test_db import TEST_SALT, scheme_record, store, url
from test_review import approve

DATE = "2026-11-29"
APY = json.loads((Path(__file__).resolve().parents[1] / "rules" / "FIN-04.json").read_text(encoding="utf-8"))


def apy_max_age(maximum):
    envelope = copy.deepcopy(APY)
    age_leaf = envelope["rule"]["all"][2]
    assert age_leaf["field"] == "age"
    age_leaf["value"] = [18, maximum]
    return envelope


def applicant(age, **facts):
    # Born on 1 January, so the age on DATE is exactly `age`.
    return {"id": f"age-{age:02d}", "facts": {
        "dob": f"{2026 - age}-01-01", "indian_citizen": True, "has_savings_bank_account": True,
        "income_tax_payer_ever": False, **facts,
    }}


AGES = [30, 40, 41, 42, 43, 44, 45, 46, 50]


def test_amendment_flips_ages_41_to_45_only():
    result = compare(APY, apy_max_age(45), [applicant(age) for age in AGES], DATE)

    assert [change["id"] for change in result["changes"]] == ["age-41", "age-42", "age-43", "age-44", "age-45"]
    assert result["summary"] == {
        "total": 9, "unchanged": 4, "changed": 5, "errors": 0,
        "transitions": {"not_eligible->eligible": 5},
    }
    first = result["changes"][0]
    assert (first["verdict_a"], first["verdict_b"]) == ("not_eligible", "eligible")
    assert [(leaf["field"], leaf["fact"]) for leaf in first["decided_by_a"]] == [("age", 41)]
    assert first["missing_a"] == first["missing_b"] == []
    assert result["errors"] == []

    source = "The minimum age of joining APY is 18 years and maximum age is 40 years."
    assert result["rule_diff"] == {"added": [], "removed": [], "changed": [{
        "field": "age", "op": "between",
        "before": {"field": "age", "op": "between", "value": [18, 40], "negated": False, "source": source},
        "after": {"field": "age", "op": "between", "value": [18, 45], "negated": False, "source": source},
    }], "dates": []}


def test_same_verdict_with_a_different_reason_is_not_a_change():
    taxpayer = applicant(43, income_tax_payer_ever=True)
    result = compare(APY, apy_max_age(45), [taxpayer], DATE)
    assert result["changes"] == [] and result["summary"]["unchanged"] == 1


def test_identical_rules_have_no_changes():
    result = compare(APY, copy.deepcopy(APY), [applicant(age) for age in AGES], DATE)
    assert result["summary"] == {
        "total": 9, "unchanged": 9, "changed": 0, "errors": 0, "transitions": {},
    }
    assert result["changes"] == []
    assert result["rule_diff"] == {"added": [], "removed": [], "changed": [], "dates": []}


def test_one_bad_row_is_reported_and_the_rest_still_compare():
    bad = {"id": "bad", "facts": {"dob": "1983-01-01", "indian_citizen": "yes"}}
    unknown = {"id": "unknown-field", "facts": {"shoe_size": 9}}
    rows = [applicant(30), bad, applicant(43), unknown]
    result = compare(APY, apy_max_age(45), rows, DATE)

    assert result["errors"] == [
        {"id": "bad", "message": "Invalid applicant fact: indian_citizen."},
        {"id": "unknown-field", "message": "Unregistered applicant field: shoe_size."},
    ]
    assert [change["id"] for change in result["changes"]] == ["age-43"]
    assert result["summary"]["total"] == 4
    assert (result["summary"]["unchanged"], result["summary"]["changed"], result["summary"]["errors"]) == (1, 1, 2)


@pytest.mark.parametrize(("rows", "message"), [
    ([applicant(30), applicant(30)], "Duplicate row ids: age-30."),
    ([{"id": 7, "facts": {}}], "Row 0 id must be a nonempty string."),
    ([{"id": "a"}], "Row 0 must be an object with exactly id and facts."),
    ("not a list", "rows must be a list."),
    ([{"id": str(i), "facts": {}} for i in range(MAX_ROWS + 1)],
     f"rows may contain at most {MAX_ROWS} entries; got {MAX_ROWS + 1}."),
])
def test_malformed_batches_are_rejected(rows, message):
    with pytest.raises(InvalidRowsError, match=message):
        compare(APY, APY, rows, DATE)


def test_broken_rule_fails_the_batch_even_with_no_rows():
    broken = copy.deepcopy(APY)
    broken["rule"]["all"][2]["op"] = "contains"
    with pytest.raises(UnsupportedRuleError):
        compare(APY, broken, [], DATE)


def test_output_is_byte_identical_across_runs_and_row_order():
    rows = [applicant(age) for age in AGES] + [{"id": "bad", "facts": {"indian_citizen": 1}}]
    shuffled = rows[:]
    random.Random(4).shuffle(shuffled)
    first = json.dumps(compare(APY, apy_max_age(45), rows, DATE))
    second = json.dumps(compare(copy.deepcopy(APY), apy_max_age(45), copy.deepcopy(shuffled), DATE))
    assert first == second


def test_prepare_hook_sees_a_copy_and_must_keep_ids():
    rows = [applicant(30), applicant(43)]
    original = copy.deepcopy(rows)

    def mark_taxpayers(batch):
        for row in batch:
            row["facts"]["income_tax_payer_ever"] = True
        return batch

    result = compare(APY, apy_max_age(45), rows, DATE, prepare=mark_taxpayers)
    assert result["changes"] == [] and rows == original

    with pytest.raises(InvalidRowsError, match="same row ids"):
        compare(APY, APY, rows, DATE, prepare=lambda batch: batch[:1])


def test_rule_diff_reports_added_and_removed_leaves():
    without_tax_clause = copy.deepcopy(APY)
    removed_leaf = without_tax_clause["rule"]["all"].pop()
    with_extra = copy.deepcopy(APY)
    with_extra["rule"]["all"].append({"field": "state_of_residence", "op": "eq", "value": "WB", "source": "WB only."})

    assert rule_diff(APY, without_tax_clause)["removed"] == [{
        "field": "income_tax_payer_ever", "op": "is_true", "value": None, "negated": True,
        "source": removed_leaf["not"]["source"],
    }]
    assert rule_diff(APY, with_extra)["added"] == [
        {"field": "state_of_residence", "op": "eq", "value": "WB", "negated": False, "source": "WB only."},
    ]


def test_row_cap_is_inclusive_and_applies_after_prepare():
    at_cap = [{"id": f"{i:05d}", "facts": {}} for i in range(MAX_ROWS)]
    assert compare(APY, APY, at_cap, DATE)["summary"]["total"] == MAX_ROWS
    with pytest.raises(InvalidRowsError, match="at most"):
        compare(APY, APY, at_cap[:1], DATE, prepare=lambda batch: batch * (MAX_ROWS + 1))


def test_rule_diff_reports_envelope_date_changes():
    amended = copy.deepcopy(APY)
    amended["valid_from"] = "2027-01-01"
    amended["reference_date"] = "2026-12-31"
    assert rule_diff(APY, amended)["dates"] == [
        {"key": "reference_date", "before": None, "after": "2026-12-31"},
        {"key": "valid_from", "before": None, "after": "2027-01-01"},
    ]
    assert rule_diff(APY, copy.deepcopy(APY))["dates"] == []
    compact = {"rule": APY["rule"], "valid_to": "2030-03-31"}  # Compact envelopes may omit date keys.
    assert rule_diff({"rule": APY["rule"]}, compact)["dates"] == [
        {"key": "valid_to", "before": None, "after": "2030-03-31"},
    ]


def test_validity_change_shows_in_both_dates_and_verdicts():
    closed = copy.deepcopy(APY)
    closed["valid_to"] = "2026-06-30"
    result = compare(APY, closed, [applicant(30)], DATE)
    assert result["summary"]["transitions"] == {"eligible->not_eligible": 1}
    assert result["changes"][0]["decided_by_b"][0]["reason"] == "Scheme is not open on the evaluation date."
    assert result["rule_diff"]["dates"] == [{"key": "valid_to", "before": None, "after": "2026-06-30"}]
    assert result["rule_diff"]["changed"] == []


# ---- POST /compare ------------------------------------------------------------------------

@pytest.fixture
def client(database):
    """v1 live, v2 quarantined, v3 live with the income limit raised to 3,00,000."""
    compiled = []

    def compiler(source_text, scheme_id):
        envelope = synthetic_compiler(source_text, scheme_id)
        compiled.append(scheme_id)
        if len(compiled) == 3:
            envelope["rule"]["all"][2]["any"][0]["value"] = 300000
        return envelope

    def verifier(envelope, source):
        return synthetic_verifier(envelope, source, failed=envelope["version"] == 2)

    adapters = replace(synthetic_adapters(), compiler=compiler, verifier=verifier)
    with TestClient(api.create_app(database=database, compilation=adapters)) as test_client:
        for _ in range(3):
            assert compile_scheme(test_client).status_code == 200
        assert approve(test_client, version=1).status_code == 200
        yield test_client


def compare_request(version_a, version_b, rows):
    return {"scheme_a": {"scheme_id": SCHEME, "version": version_a},
            "scheme_b": {"scheme_id": SCHEME, "version": version_b},
            "rows": rows, "evaluation_date": DATE}


def test_compare_api_reports_changes_and_stores_nothing(client, database):
    rows = [{"id": "low", "facts": {**BASE_FACTS, "annual_family_income": 200000}},
            {"id": "mid", "facts": {**BASE_FACTS, "annual_family_income": 280000}}]
    response = client.post("/compare", json=compare_request(1, 3, rows))

    assert response.status_code == 200, response.text
    body = response.json()
    assert response.headers["cache-control"] == "no-store"
    assert [(c["id"], c["verdict_b"]) for c in body["changes"]] == [("mid", "eligible")]
    assert body["summary"]["unchanged"] == 1
    assert [(c["field"], c["before"]["value"], c["after"]["value"]) for c in body["rule_diff"]["changed"]] == [
        ("annual_family_income", 250000, 300000),
    ]
    assert body["scheme_a"] == {"scheme_id": SCHEME, "version": 1, "review_state": "approved"}
    assert body["scheme_b"] == {"scheme_id": SCHEME, "version": 3, "review_state": "awaiting_approval"}
    assert database.list_evaluations() == []


@pytest.mark.parametrize(("version_a", "version_b"), [(1, 2), (2, 3)])
def test_compare_api_refuses_quarantined_and_stores_nothing(client, database, version_a, version_b):
    response = client.post("/compare", json=compare_request(version_a, version_b, [
        {"id": "x", "facts": {**BASE_FACTS, "annual_family_income": 200000}},
    ]))
    assert (response.status_code, response.json()) == (
        409, {"error": f"Scheme {SCHEME} version 2 is quarantined by the verifier."})
    assert database.list_evaluations() == []


def test_compare_api_rejects_duplicates_and_unknown_versions(client):
    duplicate = client.post("/compare", json=compare_request(1, 3, [{"id": "a", "facts": {}}] * 2))
    assert (duplicate.status_code, duplicate.json()) == (422, {"error": "Duplicate row ids: a."})
    too_many = client.post("/compare", json=compare_request(1, 3, [
        {"id": str(i), "facts": {}} for i in range(MAX_ROWS + 1)]))
    assert (too_many.status_code, too_many.json()) == (
        422, {"error": f"rows may contain at most {MAX_ROWS} entries; got {MAX_ROWS + 1}."})
    missing = client.post("/compare", json=compare_request(1, 9, []))
    assert (missing.status_code, missing.json()) == (404, {"error": f"Scheme not found: {SCHEME} version 9."})


def test_development_app_has_no_compare_route():
    with TestClient(api.create_development_app()) as client:
        assert client.post("/compare", json={}).status_code == 404


# ---- POST /compare/cross-issuer ----------------------------------------------------------

ROOT = Path(__file__).resolve().parents[1]
CROSS = "/compare/cross-issuer"
ADULT = {"id": "age-40", "facts": {"dob": "1986-01-01"}}  # ages on DATE
CHILD = {"id": "age-10", "facts": {"dob": "2016-01-01"}}
SENIOR = {"id": "age-70", "facts": {"dob": "1956-01-01"}}


def approvable(node):
    """The rule without its needs_human_review leaves. A live revision may not hold any
    (db._trusted_leaves), so this is the most an officer could approve from these compilations."""
    if "needs_human_review" in node:
        return None
    if "not" in node:
        inner = approvable(node["not"])
        return None if inner is None else {"not": inner}
    for key in ("all", "any"):
        if key in node:
            kept = [child for child in map(approvable, node[key]) if child is not None]
            return None if not kept else kept[0] if len(kept) == 1 else {key: kept}
    return node


def issuer_record(source_id, version=1, *, status="live", fact_schema_version="3", rule=None):
    """A stored revision as the API would compile it: id = lowercase source_id, real rule and text."""
    scheme_id = source_id.lower()
    compiled = json.loads((ROOT / "rules" / f"{source_id}.json").read_text(encoding="utf-8"))
    record = scheme_record(scheme_id, version, status=status)
    record["source_text"] = (ROOT / "sources" / "text" / f"{source_id}.txt").read_text(encoding="utf-8")
    record["source_hash"] = compiled["source_hash"]
    record["envelope"] = {**compiled, "scheme_id": scheme_id, "version": version,
                          "fact_schema_version": fact_schema_version,
                          "rule": approvable(compiled["rule"]) if rule is None else rule}
    return record


def stored(database, record, decision="approved"):
    store(database, record)
    if decision:
        database.decide(record["scheme_id"], record["version"], reviewer="Officer", decision=decision,
                        reason=None if decision == "approved" else "Wrong clause.")


@pytest.fixture
def issuers(tmp_path):
    database = db.Database(url(tmp_path / "issuers.sqlite3"), facts_salt=TEST_SALT)
    with TestClient(api.create_app(database=database)) as test_client:
        stored(database, issuer_record("INS-03"))
        stored(database, issuer_record("INS-07"))
        yield test_client, database


def cross(client, a, b, rows=(ADULT,), version_a=1, version_b=1):
    return client.post(CROSS, json={"scheme_a": {"scheme_id": a, "version": version_a},
                                    "scheme_b": {"scheme_id": b, "version": version_b},
                                    "rows": list(rows), "evaluation_date": DATE})


def test_cross_issuer_reports_flips_clauses_and_fields_and_stores_nothing(issuers):
    client, database = issuers
    head = database.proof_head()
    response = cross(client, "ins-03", "ins-07", rows=(ADULT, CHILD, SENIOR))

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["summary"]["transitions"] == {"not_eligible->eligible": 2} and body["summary"]["unchanged"] == 1
    flips = {change["id"]: change["decided_by_b"] for change in body["changes"]}
    # Who flips, and which clause did it: the child is let in by INS-07's dependent-children clause,
    # the 70-year-old by its bariatric "18 years or older" treatment condition.
    assert "Dependent Children" in json.dumps(flips["age-10"])
    assert "The member has to be 18 years of age or older" in json.dumps(flips["age-70"])
    assert body["fields"] == {"shared": ["age"], "only_a": [], "only_b": []}
    assert body["scheme_a"] == {"scheme_id": "ins-03", "version": 1, "review_state": "approved",
                                "latest_version": 1, "product": "arogya_sanjeevani"}
    assert body["scheme_b"]["scheme_id"] == "ins-07"
    clauses = body["clauses"]
    assert clauses["catalog"] == "arogya_sanjeevani" and body["clauses_note"] is None
    assert [(a["clause"], a["encoding"]) for a in clauses["agreed"]] == [
        ("proposer_age_18_65", "age between [18, 65]")]
    # The same findings as results/cross_issuer.csv: INS-03's prospectus does not state the child
    # range (b), and INS-07 compiled the bariatric condition as an entry condition (d).
    assert [(r["clause"], r["class"], r["side"]) for r in clauses["differences"]] == [
        ("child_3m_25", "b", "a"), ("bariatric_surgery", "d", "b")]
    assert database.list_evaluations() == [] and database.proof_head() == head


def test_cross_issuer_reports_disjoint_fields_instead_of_refusing(issuers):
    client, database = issuers
    citizens = {"field": "indian_citizen", "op": "eq", "value": True, "source": "Synthetic citizenship clause."}
    stored(database, issuer_record("INS-04", rule=citizens))
    response = cross(client, "ins-03", "ins-04")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["fields"] == {"shared": [], "only_a": ["age"], "only_b": ["indian_citizen"]}
    assert body["changes"][0]["missing_b"] == ["indian_citizen"]
    assert body["clauses"]["untagged"] == [
        {"side": "b", "encoding": "indian_citizen eq true", "sentence": "Synthetic citizenship clause."}]


@pytest.mark.parametrize("side", ["a", "b"])
@pytest.mark.parametrize(("status", "decision", "message"), [
    ("quarantined", None, "is not live: quarantined by the verifier."),
    ("live", None, "is not live: awaiting officer approval."),
    ("live", "rejected", "is not live: rejected by Officer."),
])
def test_cross_issuer_refuses_any_unapproved_side(issuers, side, status, decision, message):
    client, database = issuers
    stored(database, issuer_record("INS-04", status=status), decision=decision)
    pair = ("ins-04", "ins-03") if side == "a" else ("ins-03", "ins-04")
    response = cross(client, *pair)
    assert (response.status_code, response.json()) == (409, {"error": f"Scheme ins-04 version 1 {message}"})
    assert database.list_evaluations() == []


def test_cross_issuer_gives_the_same_recompile_409_as_evaluate(issuers, monkeypatch):
    client, database = issuers
    legacy = {**registry.load(), "version": "2"}  # stands in for the registry before v3 was merged
    with monkeypatch.context() as before_v3:
        before_v3.setattr(registry, "load", lambda: copy.deepcopy(legacy))
        stored(database, issuer_record("INS-04", fact_schema_version="2"))

    response = cross(client, "ins-03", "ins-04")
    expected = recompile_message("ins-04", "2", "3")
    assert (response.status_code, response.json()) == (409, {"error": expected})
    evaluated = client.post("/evaluate", json={"scheme_id": "ins-04", "facts": ADULT["facts"],
                                               "evaluation_date": DATE})
    assert (evaluated.status_code, evaluated.json()) == (409, {"error": expected})


@pytest.mark.parametrize(("a", "b", "message"), [
    ("ins-03", "fin-04", "Schemes ins-03 (arogya_sanjeevani) and fin-04 (apy) are not versions of the same product."),
    ("ins-03", "ins-03", "Both revisions belong to one scheme; use /compare for revisions of one scheme."),
    ("ins-03", SCHEME, f"Scheme {SCHEME} has no product in the source index."),
])
def test_cross_issuer_refuses_nonsense_pairs(issuers, a, b, message):
    client, _ = issuers  # The product check comes first: fin-04 need not be stored.
    response = cross(client, a, b, version_b=2 if a == b else 1)
    assert (response.status_code, response.json()) == (422, {"error": message})


def test_cross_issuer_without_a_catalog_still_compares(issuers):
    client, database = issuers
    for scheme_id in ("js-07", "js-08"):
        stored(database, scheme_record(scheme_id, rule={"field": "age", "op": "gte", "value": 18, "source": "x"}))
    body = cross(client, "js-07", "js-08").json()
    assert body["clauses"] is None
    assert body["clauses_note"] == "No clause catalog for product pm_svanidhi."
    assert body["summary"]["unchanged"] == 1 and body["fields"]["shared"] == ["age"]


def test_cross_issuer_flags_a_superseded_revision_and_404s_unknown_ones(issuers):
    client, database = issuers
    stored(database, issuer_record("INS-03", version=2), decision=None)
    body = cross(client, "ins-03", "ins-07").json()
    assert (body["scheme_a"]["version"], body["scheme_a"]["latest_version"]) == (1, 2)
    missing = cross(client, "ins-03", "ins-07", version_b=7)
    assert (missing.status_code, missing.json()) == (404, {"error": "Scheme not found: ins-07 version 7."})


def test_development_app_has_no_cross_issuer_route():
    with TestClient(api.create_development_app()) as client:
        assert client.post(CROSS, json={}).status_code == 404
