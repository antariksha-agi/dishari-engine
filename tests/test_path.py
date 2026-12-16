"""Path to eligible: honest advice from the registry's field classification; never stored."""

import copy
import json
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dishari import api, db
from dishari.evaluate import FactSchemaVersionUnavailable, build_evaluator
from dishari.path import path_to_eligible
from dishari.registry import load
from test_db import TEST_SALT, scheme_record, store, url
from test_prepass import KCC_FIELDS

DATE = "2026-11-29"
REGISTRY = load()
APY = json.loads((Path(__file__).resolve().parents[1] / "rules" / "FIN-04.json").read_text(encoding="utf-8"))
ELIGIBLE = {"indian_citizen": True, "has_savings_bank_account": True, "dob": "1990-01-01",
            "income_tax_payer_ever": False}
# Registry v3: income_tax_payer_ever needs a bank_record within 365 days. Tests not about provenance supply one.
TAX_FROM_BANK = {"income_tax_payer_ever": {"source": "bank_record", "as_of": "2026-11-19"}}
AGE_CLAUSE = "The minimum age of joining APY is 18 years and maximum age is 40 years."
TAX_CLAUSE = ("Provided that from 1st October,2022, any citizen who is or has been an income-tax payer, "
              "is not eligible to join APY.")
# Words that would advise changing a fact the applicant must never be told to change.
ADVICE_WORDS = ("change", "become", "stop", "fix", "switch", "should", "could", "instead", "avoid", "arrange")


def path(facts, envelope=APY, registry=REGISTRY, **options):
    return path_to_eligible(facts, envelope, DATE, registry, **options)


def only_blocker(answer):
    assert answer["verdict"] == "not_eligible"
    [blocker] = answer["blockers"]
    return blocker


# ---- pure: APY ---------------------------------------------------------------------------

def test_eligible_applicant_gets_only_eligible():
    assert path(ELIGIBLE, provenance=TAX_FROM_BANK) == {"eligible": True}


def test_apy_age_43_is_cannot_change_with_its_clause():
    blocker = only_blocker(path({**ELIGIBLE, "dob": "1983-06-01"}))
    assert blocker["field"] == "age" and blocker["fact"] == 43 and blocker["value"] == [18, 40]
    assert (blocker["kind"], blocker["classification"], blocker["source"]) == ("cannot_change", "immutable", AGE_CLAUSE)
    assert blocker["requirement"] == "Age must be between 18 and 40; you have 43."
    assert "advice" not in blocker and "boundary" not in blocker


def test_income_tax_payer_is_requirement_not_met_with_no_advice():
    blocker = only_blocker(path({**ELIGIBLE, "income_tax_payer_ever": True}, provenance=TAX_FROM_BANK))
    assert blocker["field"] == "income_tax_payer_ever" and blocker["fact"] is True and blocker["negated"] is True
    assert (blocker["kind"], blocker["classification"], blocker["source"]) == (
        "requirement_not_met", "not_suggestible", TAX_CLAUSE)
    assert blocker["requirement"] == "This exclusion applies to you: Is or has been an income-tax payer."
    assert "advice" not in blocker and "boundary" not in blocker
    words = " ".join(str(value) for key, value in blocker.items() if key != "source").lower()
    assert not any(word in words for word in ADVICE_WORDS)


def test_missing_savings_account_is_a_provide_item():
    facts = {key: value for key, value in ELIGIBLE.items() if key != "has_savings_bank_account"}
    answer = path(facts, provenance=TAX_FROM_BANK)
    assert (answer["verdict"], answer["blockers"]) == ("insufficient_data", [])
    assert answer["provide"] == [{
        "field": "has_savings_bank_account", "label": "Has a savings bank or Post Office account",
        "classification": "actionable", "message": "Provide Has a savings bank or Post Office account.",
    }]


def test_missing_tax_status_under_not_is_provide_never_a_blocker():
    facts = {key: value for key, value in ELIGIBLE.items() if key != "income_tax_payer_ever"}
    answer = path(facts)
    assert (answer["verdict"], answer["blockers"]) == ("insufficient_data", [])
    assert [item["field"] for item in answer["provide"]] == ["income_tax_payer_ever"]


def test_no_savings_account_is_fix_with_advice():
    blocker = only_blocker(path({**ELIGIBLE, "has_savings_bank_account": False}))
    assert (blocker["kind"], blocker["classification"]) == ("fix", "actionable")
    assert blocker["advice"] == "Arrange this, then provide it again: Has a savings bank or Post Office account."


def test_all_reports_every_failing_child_and_still_missing_facts():
    answer = path({"indian_citizen": False, "has_savings_bank_account": False, "dob": "1983-06-01"})
    assert answer["verdict"] == "not_eligible"
    assert [(item["field"], item["kind"]) for item in answer["blockers"]] == [
        ("indian_citizen", "cannot_change"), ("has_savings_bank_account", "fix"), ("age", "cannot_change")]
    assert [item["field"] for item in answer["provide"]] == ["income_tax_payer_ever"]


# ---- pure: synthetic registry for numbers and any-nodes ----------------------------------

def field(classification, kind="boolean", **extra):
    return {"type": kind, "classification": classification, "label": f"Synthetic {classification}", **extra}


SYNTHETIC = {"version": "2", "document_fields": {}, "documents": [], "fields": {
    "a": field("actionable"), "b": field("actionable"), "c": field("actionable"), "d": field("actionable"),
    "fixed": field("immutable"), "secret": field("not_suggestible"),
    "months_saved": field("actionable", "integer", minimum=0),
    "income": field("not_suggestible", "integer", minimum=0),
}}


def leaf(name, op="is_true", value=None):
    node = {"field": name, "op": op, "source": f"Clause on {name}."}
    if value is not None:
        node["value"] = value
    return node


def synthetic(facts, rule, **options):
    return path(facts, {"rule": rule}, SYNTHETIC, **options)


@pytest.mark.parametrize("op, value, fact, boundary", [
    ("gte", 18, 16, "at least 18"),
    ("lt", 12, 30, "less than 12"),
    ("between", [6, 24], 2, "at least 6"),
    ("between", [6, 24], 30, "at most 24"),
])
def test_actionable_numeric_leaf_is_fix_with_its_passing_boundary(op, value, fact, boundary):
    blocker = only_blocker(synthetic({"months_saved": fact}, leaf("months_saved", op, value)))
    assert (blocker["kind"], blocker["boundary"]) == ("fix", boundary)
    assert blocker["advice"] == f"Synthetic actionable must be {boundary}; you have {fact}."


def test_not_suggestible_numeric_leaf_states_the_requirement_only():
    blocker = only_blocker(synthetic({"income": 900000}, leaf("income", "lte", 250000)))
    assert blocker["kind"] == "requirement_not_met"
    assert blocker["requirement"] == "Synthetic not_suggestible must be at most 250000; you have 900000."
    assert "advice" not in blocker and "boundary" not in blocker


ALL_FALSE = {"a": False, "b": False, "c": False, "d": False, "fixed": False, "secret": False}


def fields_of(rule):
    return [item["field"] for item in synthetic(ALL_FALSE, rule)["blockers"]]


def test_any_all_fix_branch_beats_a_shorter_branch_that_cannot_be_fixed():
    assert fields_of({"any": [leaf("fixed"), {"all": [leaf("a"), leaf("b")]}]}) == ["a", "b"]
    assert fields_of({"any": [leaf("secret"), {"all": [leaf("a"), leaf("b")]}]}) == ["a", "b"]


def test_any_among_all_fix_branches_picks_fewer_blockers():
    assert fields_of({"any": [{"all": [leaf("a"), leaf("b")]}, leaf("c")]}) == ["c"]


def test_any_among_unfixable_branches_picks_fewer_blockers():
    assert fields_of({"any": [{"all": [leaf("fixed"), leaf("secret")]}, {"all": [leaf("secret"), leaf("a")]},
                              leaf("fixed")]}) == ["fixed"]


def test_any_tie_goes_to_rule_order():
    assert fields_of({"any": [leaf("d"), leaf("c")]}) == ["d"]
    assert fields_of({"any": [leaf("secret"), leaf("fixed")]}) == ["secret"]


def test_exclusion_on_an_actionable_field_is_never_advised_away():
    blocker = only_blocker(synthetic({"a": True}, {"not": leaf("a")}))
    assert (blocker["kind"], blocker["negated"]) == ("requirement_not_met", True)
    assert "advice" not in blocker


# ---- provenance --------------------------------------------------------------------------

def strict_registry():
    registry = copy.deepcopy(REGISTRY)
    registry["fields"]["has_savings_bank_account"].update(min_source="bank_record", max_age_days=365)
    return registry


def days_ago(days):
    return (date.fromisoformat(DATE) - timedelta(days=days)).isoformat()


def test_stale_self_declared_fact_asks_for_the_stronger_source():
    stale = {"has_savings_bank_account": {"source": "self_declared", "as_of": days_ago(400)}, **TAX_FROM_BANK}
    answer = path(ELIGIBLE, registry=strict_registry(), provenance=stale)
    assert (answer["verdict"], answer["blockers"]) == ("insufficient_data", [])
    [item] = answer["provide"]
    assert item["field"] == "has_savings_bank_account"
    assert item["message"] == ("Provide Has a savings bank or Post Office account again, from a bank_record "
                               "or stronger source and dated within 365 days of the evaluation date.")
    assert item["provenance_note"] == (
        "has_savings_bank_account: self_declared fact is 400 days old; needs source bank_record or stronger "
        "and as_of within 365 days of the evaluation date.")
    assert answer["info"] == [item["provenance_note"]]


def test_fresh_bank_record_is_trusted():
    fresh = {"has_savings_bank_account": {"source": "bank_record", "as_of": days_ago(10)}, **TAX_FROM_BANK}
    assert path(ELIGIBLE, registry=strict_registry(), provenance=fresh) == {"eligible": True}


def test_tax_status_without_provenance_is_insufficient_data_and_asked_for():
    """Registry v3: income_tax_payer_ever needs a bank_record within 365 days; a bare fact is not trusted."""
    answer = path(ELIGIBLE)
    assert (answer["verdict"], answer["blockers"]) == ("insufficient_data", [])
    [item] = [item for item in answer["provide"] if item["field"] == "income_tax_payer_ever"]
    assert item["provenance_note"] == (
        "income_tax_payer_ever: fact with no source; needs source bank_record or stronger "
        "and as_of within 365 days of the evaluation date.")


# ---- other rules -------------------------------------------------------------------------

OTHER_RULES = (
    ("zz-citizens", 2, {"rule": leaf("indian_citizen")}),
    ("mm-unchecked", 1, {"rule": leaf("indian_citizen", "eq", "yes")}),
    ("aa-bpl", 1, {"rule": leaf("bpl")}),
    ("bb-young", 1, {"rule": {"field": "age", "op": "lt", "value": 30, "source": "Under 30."}}),
)


AGE_43 = {**ELIGIBLE, "dob": "1983-06-01"}


def others(answer):
    return [(entry["scheme_id"], entry["version"]) for entry in answer["other_schemes"]["ranked"]]


def entry_for(answer, scheme_id, version=None):
    [entry] = [entry for entry in answer["other_schemes"]["ranked"]
               if entry["scheme_id"] == scheme_id and version in (None, entry["version"])]
    return entry


def test_a_not_eligible_other_scheme_is_listed_with_its_blockers():
    young = entry_for(path(AGE_43, other_rules=OTHER_RULES), "bb-young")
    assert (young["verdict"], young["provide"]) == ("not_eligible", [])
    [blocker] = young["blockers"]
    assert (blocker["field"], blocker["fact"], blocker["kind"]) == ("age", 43, "cannot_change")
    assert blocker["requirement"] == "Age must be less than 30; you have 43."
    assert "advice" not in blocker


NOT_YET_OPEN = "2027-01-01"
RANKING_RULES = (
    ("x-tie", 1, {"rule": leaf("c")}),
    ("closed", 1, {"rule": {"not": leaf("d")}, "valid_from": NOT_YET_OPEN}),  # would be eligible
    ("unfix-one", 1, {"rule": leaf("secret")}),
    ("fix-two", 1, {"rule": {"all": [leaf("a"), leaf("b")]}}),
    ("insuf-two", 1, {"rule": {"all": [leaf("months_saved", "gte", 6), leaf("income", "lte", 5)]}}),
    ("w-tie", 2, {"rule": leaf("c")}),
    ("w-tie", 1, {"rule": leaf("c")}),
    ("insuf-one", 1, {"rule": leaf("months_saved", "gte", 6)}),
    ("fix-one", 1, {"rule": leaf("d")}),
    ("elig", 1, {"rule": {"not": leaf("b")}}),
)


def test_ranking_eligible_then_insufficient_then_all_fix_then_fewest_blockers_and_not_open_last():
    answer = synthetic(ALL_FALSE, leaf("fixed"), other_rules=RANKING_RULES)
    assert others(answer) == [
        ("elig", 1),
        ("insuf-one", 1), ("insuf-two", 1),                          # fewer facts to provide first
        ("fix-one", 1), ("w-tie", 1), ("w-tie", 2), ("x-tie", 1),    # one fix: scheme id, then version
        ("fix-two", 1),                                              # all fixes beat one that cannot be
        ("unfix-one", 1),
        ("closed", 1),
    ]
    assert entry_for(answer, "closed")["scheme_not_open"]["reason"] == "Scheme is not open on the evaluation date."
    assert entry_for(answer, "elig") == {"scheme_id": "elig", "version": 1, "verdict": "eligible",
                                         "blockers": [], "provide": []}


@pytest.mark.parametrize("facts, envelope, registry, rules", [
    (ALL_FALSE, {"rule": leaf("fixed")}, SYNTHETIC, RANKING_RULES),
    (AGE_43, APY, REGISTRY, [rule for rule in OTHER_RULES if rule[0] != "mm-unchecked"]),
])
def test_each_other_scheme_is_explained_exactly_as_if_it_were_the_main_scheme(facts, envelope, registry, rules):
    answer = path(facts, envelope, registry, other_rules=rules)
    for scheme_id, version, other in rules:
        alone = path(facts, other, registry)
        entry = entry_for(answer, scheme_id, version)
        if alone == {"eligible": True}:
            assert entry["verdict"] == "eligible"
            continue
        assert entry["verdict"] == alone["verdict"]
        assert (entry["blockers"], entry["provide"]) == (alone["blockers"], alone["provide"])
        assert entry.get("scheme_not_open") == alone.get("scheme_not_open")


def test_other_schemes_see_the_same_trusted_facts_after_provenance():
    stale = {"has_savings_bank_account": {"source": "self_declared", "as_of": days_ago(400)}, **TAX_FROM_BANK}
    account = ("account", 1, {"rule": leaf("has_savings_bank_account")})
    answer = path(AGE_43, registry=strict_registry(), provenance=stale, other_rules=[account])
    entry = entry_for(answer, "account")
    assert (entry["verdict"], entry["blockers"]) == ("insufficient_data", [])
    [item] = entry["provide"]
    assert item["field"] == "has_savings_bank_account" and "bank_record" in item["message"]
    assert item["provenance_note"].startswith("has_savings_bank_account:")


def test_a_rule_from_an_old_registry_is_skipped_with_the_recompile_message():
    plain = build_evaluator(REGISTRY)

    def pinned(facts, envelope, evaluation_date):
        if envelope.get("fact_schema_version") == "2":
            raise FactSchemaVersionUnavailable("2", "3")
        return plain(facts, envelope, evaluation_date)

    old = ("old-scheme", 4, {"fact_schema_version": "2", "rule": leaf("indian_citizen")})
    answer = path(AGE_43, other_rules=[*OTHER_RULES[:1], old], evaluator=pinned)
    assert answer["other_schemes"]["skipped"] == [{
        "scheme_id": "old-scheme", "version": 4, "reason": "recompile",
        "message": "Scheme old-scheme was compiled against fact registry version 2, which the current registry "
                   "(version 3) does not support. Recompile the scheme."}]
    assert others(answer) == [("zz-citizens", 2)]
    without = path(AGE_43, other_rules=OTHER_RULES[:1])
    assert {key: value for key, value in answer.items() if key != "other_schemes"} == {
        key: value for key, value in without.items() if key != "other_schemes"}


def test_an_unsupported_other_rule_is_skipped_not_guessed():
    answer = path(AGE_43, other_rules=OTHER_RULES)
    assert answer["other_schemes"]["skipped"] == [{
        "scheme_id": "mm-unchecked", "version": 1, "reason": "unsupported",
        "message": "Scheme mm-unchecked version 1 could not be checked."}]
    assert ("mm-unchecked", 1) not in others(answer)
    assert others(answer) == [("zz-citizens", 2), ("aa-bpl", 1), ("bb-young", 1)]


def test_other_schemes_never_advise_a_not_suggestible_fact_or_an_exclusion_away():
    rules = [("income-cap", 1, {"rule": leaf("income", "lte", 250000)}),
             ("not-a", 1, {"rule": {"not": leaf("a")}})]
    answer = synthetic({"fixed": False, "income": 900000, "a": True}, leaf("fixed"), other_rules=rules)
    [cap] = entry_for(answer, "income-cap")["blockers"]
    [exclusion] = entry_for(answer, "not-a")["blockers"]
    assert cap["kind"] == "requirement_not_met" and "advice" not in cap and "boundary" not in cap
    assert (exclusion["kind"], exclusion["negated"]) == ("requirement_not_met", True)
    assert "advice" not in exclusion
    for blocker in (cap, exclusion):
        words = " ".join(str(value) for key, value in blocker.items() if key != "source").lower()
        assert not any(word in words for word in ADVICE_WORDS)


def test_inputs_are_not_mutated_and_output_is_deterministic():
    facts = {**ELIGIBLE, "dob": "1983-06-01", "income_tax_payer_ever": True}
    provenance = {"has_savings_bank_account": {"source": "bank_record", "as_of": days_ago(1)}, **TAX_FROM_BANK}
    arguments = (facts, copy.deepcopy(APY), strict_registry(), provenance, list(OTHER_RULES))
    before = copy.deepcopy(arguments)
    first = path_to_eligible(arguments[0], arguments[1], DATE, arguments[2], provenance=arguments[3],
                             other_rules=arguments[4])
    second = path_to_eligible(*before[:2], DATE, before[2], provenance=before[3], other_rules=before[4])
    assert arguments == before and first == second
    assert [item["field"] for item in first["blockers"]] == ["age", "income_tax_payer_ever"]
    shuffled = path_to_eligible(*before[:2], DATE, before[2], provenance=before[3], other_rules=before[4][::-1])
    assert shuffled == first


# ---- API ---------------------------------------------------------------------------------

def apy_record(scheme_id="apy", version=1, **options):
    return scheme_record(scheme_id, version, rule=APY["rule"], **options)


@pytest.fixture
def setup(tmp_path):
    database = db.Database(url(tmp_path / "path.sqlite3"), facts_salt=TEST_SALT)
    with TestClient(api.create_app(database=database)) as client:
        store(database, apy_record())
        database.decide("apy", 1, reviewer="Officer", decision="approved")
        yield client, database


def approved(database, scheme_id, rule, version=1):
    store(database, scheme_record(scheme_id, version, rule=rule))
    database.decide(scheme_id, version, reviewer="Officer", decision="approved")


def ask(client, facts, scheme_id="apy", **extras):
    return client.post("/path-to-eligible",
                       json={"scheme_id": scheme_id, "facts": facts, "evaluation_date": DATE, **extras})


def test_api_lists_only_approved_other_schemes_and_writes_nothing(setup):
    client, database = setup
    citizens = leaf("indian_citizen")
    approved(database, "citizens", citizens)
    store(database, scheme_record("quarantined", rule=citizens, status="quarantined"))
    store(database, scheme_record("awaiting", rule=citizens))
    store(database, scheme_record("rejected", rule=citizens))
    database.decide("rejected", 1, reviewer="Officer", decision="rejected", reason="Wrong clause.")
    approved(database, "superseded", citizens)
    store(database, scheme_record("superseded", 2, rule=citizens))  # latest revision not approved
    head = database.proof_head()

    response = ask(client, {**ELIGIBLE, "dob": "1983-06-01"})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["blockers"][0]["kind"] == "cannot_change"
    # Quarantined, awaiting, rejected and superseded-by-unapproved would all be eligible; none is listed.
    assert body["other_schemes"] == {"ranked": [{"scheme_id": "citizens", "version": 1, "verdict": "eligible",
                                                 "blockers": [], "provide": []}], "skipped": []}
    assert database.list_evaluations() == [] and database.proof_head() == head


def test_api_eligible_and_provenance(setup, monkeypatch):
    client, _ = setup
    assert ask(client, ELIGIBLE, provenance=TAX_FROM_BANK).json() == {"eligible": True}
    stale = {"has_savings_bank_account": {"source": "self_declared", "as_of": days_ago(400)}, **TAX_FROM_BANK}
    monkeypatch.setattr(api, "load_registry", strict_registry)
    body = ask(client, ELIGIBLE, provenance=stale).json()
    assert body["verdict"] == "insufficient_data" and "bank_record" in body["provide"][0]["message"]


def test_api_rejects_computed_facts_and_bad_provenance(setup, monkeypatch):
    client, database = setup
    bad = ask(client, ELIGIBLE, provenance={"dob": {"source": "rumour"}})
    assert bad.status_code == 422 and "Provenance source for dob" in bad.json()["error"]
    with_computed = copy.deepcopy(REGISTRY)
    with_computed["fields"].update(copy.deepcopy(KCC_FIELDS))
    monkeypatch.setattr(api, "load_registry", lambda: with_computed)
    response = ask(client, {**ELIGIBLE, "farmer_total_sanctioned_inr": 1})
    assert response.json() == {"error": "Computed field cannot be supplied: farmer_total_sanctioned_inr."}
    assert response.status_code == 422 and database.list_evaluations() == []


def test_api_refuses_an_unapproved_latest_revision_and_unknown_schemes(setup):
    client, database = setup
    store(database, apy_record(version=2))
    response = ask(client, ELIGIBLE)
    assert (response.status_code, response.json()) == (409, {"error": "Scheme is not live: awaiting officer approval."})
    assert ask(client, ELIGIBLE, scheme_id="missing").status_code == 404
    assert database.list_evaluations() == []
