"""Verifier v4 advisories: boundary findings the officer sees (never a quarantine); a failed field_unit
item is promoted to a "field_unit: ..." review reason and quarantines the rule."""

import copy
import hashlib
import json
import random
import sys
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from dishari import api, db, registry
from dishari.advisories import advisories, stored_advisories, verify
from dishari.compilation import ApprovedSource, CompilationAdapters, CompilationError, _verification_result
from dishari.field_unit import check_field_unit
from test_api_integration import SCHEME, TEST_SALT, compile_scheme, synthetic_adapters
from conftest import ADMIN_HEADERS, officer_headers

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import mutation_test as mt  # noqa: E402

FIN04_TEXT = (ROOT / "sources" / "text" / "FIN-04.txt").read_text(encoding="utf-8")
FIN04 = json.loads((ROOT / "rules" / "FIN-04.json").read_text(encoding="utf-8"))
AGE_SENTENCE = "The minimum age of joining APY is 18 years and maximum age is 40 years."
OFFICER = "Officer A. Sen"


# --- a test registry: the live one plus fields with and without unit/keywords ------

@pytest.fixture
def test_registry():
    data = registry.load()
    data = copy.deepcopy(data)
    data["fields"]["age"]["keywords"] = ["age", "aged", "years old"]
    data["fields"]["land_holding_acres"]["keywords"] = ["land", "acres", "cultivable"]
    data["fields"]["plot_size"] = {"type": "decimal", "classification": "actionable", "label": "Plot size"}
    registry._validate_structure(data)
    return data


def own_keywords(data):
    """Keywords from the test registry alone, not contracts/field_keywords.json."""
    return {name: meta["keywords"] for name, meta in data["fields"].items() if "keywords" in meta}


def leaf_envelope(*leaves, conversions=()):
    return {"rule": {"all": list(leaves)}, "conversions": list(conversions)}


def failed(result, kind=None):
    return [item for item in result["detail"] if item["status"] == "failed" and kind in (None, item["kind"])]


# --- boundary advisory: shown, never quarantining -----------------------------------

def gt_40_envelope():
    """FIN-04 with "maximum age is 40" compiled as an un-negated age gt 40.

    direction accepts gt as the negation of "maximum"; the five core checks pass it."""
    envelope = copy.deepcopy(FIN04)
    envelope["rule"]["all"][2:3] = [{"field": "age", "op": "gte", "value": 18, "source": AGE_SENTENCE},
                                    {"field": "age", "op": "gt", "value": 40, "source": AGE_SENTENCE}]
    return envelope


def test_boundary_failure_is_an_advisory_and_status_stays_live():
    result = verify(gt_40_envelope(), FIN04_TEXT)
    assert result["status"] == "live"
    assert result["review_reasons"] == []
    assert all(check["passed"] for check in result["checks"])
    by_check = {item["check"]: item for item in result["advisories"]}
    assert list(by_check) == ["boundary", "field_unit", "value_mismatch"]
    boundary = by_check["boundary"]
    assert boundary["passed"] is False
    messages = [item["message"] for item in boundary["detail"] if item["status"] == "failed"]
    assert "an applicant aged exactly 40 is refused; the sentence says up to 40" in messages
    assert _verification_result(result) == result  # the compilation contract accepts it as live


def test_advisories_do_not_change_core_output():
    from dishari.verify_backup import verify as verify_core

    # C6 requires a taxpayer although the sentence refuses one, so value_mismatch adds its own reason.
    for name, added in (("C2_direction", []), ("C6_inverted", ["value_mismatch"])):
        envelope = json.loads((ROOT / "tests" / "planted" / f"{name}.json").read_text(encoding="utf-8"))
        v4, core = verify(envelope, FIN04_TEXT), verify_core(envelope, FIN04_TEXT)
        assert {key: v4[key] for key in ("status", "checks")} == {key: core[key] for key in ("status", "checks")}
        kept = len(core["review_reasons"])
        assert v4["review_reasons"][:kept] == core["review_reasons"]
        assert [reason.split(":")[0] for reason in v4["review_reasons"][kept:]] == added


def test_correct_rule_has_passing_advisories():
    result = verify(FIN04, FIN04_TEXT)
    assert [(item["check"], item["passed"]) for item in result["advisories"]] == [
        ("boundary", True), ("field_unit", True), ("value_mismatch", True)]


def test_a_layer_that_crashes_reports_an_error_not_a_502(monkeypatch):
    import dishari.advisories as module

    def broken(envelope, source_text):
        raise ValueError("boom")

    monkeypatch.setattr(module, "_LAYERS", (("boundary", broken), ("field_unit", check_field_unit)))
    out = advisories(FIN04, FIN04_TEXT)
    assert out[0] == {"check": "boundary", "passed": False, "detail": [
        {"status": "error", "message": "boundary advisory could not run (ValueError)"}]}


# --- field_unit failures are review reasons ----------------------------------------

def wrong_field_envelope():
    """FIN-04 with the age bounds put on loan_amount_requested: the five core checks pass it."""
    envelope = copy.deepcopy(FIN04)
    envelope["rule"]["all"][2] = {"field": "loan_amount_requested", "op": "between", "value": [18, 40],
                                  "source": AGE_SENTENCE}
    return envelope


def test_field_unit_failure_quarantines_with_a_field_unit_reason():
    from dishari.verify_backup import verify as verify_core

    envelope = wrong_field_envelope()
    assert verify_core(envelope, FIN04_TEXT)["status"] == "live"  # nothing else catches it
    result = verify(envelope, FIN04_TEXT)
    assert result["status"] == "quarantined"
    assert all(check["passed"] for check in result["checks"])  # the five checks are unchanged
    assert result["review_reasons"] and all(r.startswith("field_unit: rule.all[2]: loan_amount_requested")
                                            for r in result["review_reasons"])
    assert any("wrong field" in r for r in result["review_reasons"])
    assert any("unit mismatch" in r for r in result["review_reasons"])
    field_unit = next(item for item in result["advisories"] if item["check"] == "field_unit")
    assert field_unit["passed"] is False  # still shown as an advisory too
    assert _verification_result(result) == result  # a valid quarantined verification


def test_field_unit_reason_follows_core_reasons():
    envelope = wrong_field_envelope()
    envelope["rule"]["all"].append({"needs_human_review": "unclear", "source": AGE_SENTENCE})
    reasons = verify(envelope, FIN04_TEXT)["review_reasons"]
    assert reasons[0] == "needs_human_review: unclear"
    assert all(r.startswith("field_unit: ") for r in reasons[1:]) and len(reasons) > 1


def test_field_unit_error_stays_advisory(monkeypatch):
    import dishari.advisories as module

    def broken(envelope, source_text):
        raise ValueError("boom")

    monkeypatch.setattr(module, "_LAYERS", (("boundary", module._boundary_advisory), ("field_unit", broken)))
    result = verify(FIN04, FIN04_TEXT)
    assert result["status"] == "live" and result["review_reasons"] == []
    assert result["advisories"][1]["detail"][0]["status"] == "error"


def test_correct_rule_stays_live():
    result = verify(FIN04, FIN04_TEXT)
    assert result["status"] == "live" and result["review_reasons"] == []


# --- officer sees advisories and can still approve -----------------------------------

def fin04_adapters(envelope):
    raw = hashlib.sha256(FIN04_TEXT.encode()).hexdigest()
    normalized = hashlib.sha256(FIN04_TEXT.lower().encode()).hexdigest()

    def source(scheme_id):
        return ApprovedSource("apy", "compile_now", "test", raw, normalized) if scheme_id == "apy" else None

    def compiler(text, scheme_id):
        return {**envelope, "scheme_id": scheme_id, "source_hash": f"sha256:{normalized}"}

    return CompilationAdapters(compiler, verify, source)


@pytest.fixture
def database(tmp_path):
    path = (tmp_path / "advisories.sqlite3").as_posix()
    return db.Database(f"sqlite:///{quote(path, safe='/:')}", facts_salt=TEST_SALT)


def test_officer_sees_boundary_advisory_in_queue_and_can_approve(database):
    app = api.create_app(database=database, compilation=fin04_adapters(gt_40_envelope()))
    with TestClient(app) as client:
        compiled = client.post("/compile", json={"name": "APY", "source_text": FIN04_TEXT, "scheme_id": "apy"},
                               headers=ADMIN_HEADERS)
        assert compiled.status_code == 200, compiled.json()
        assert compiled.json()["verification"]["status"] == "live"

        queue = client.get("/review/queue").json()
        assert [(row["scheme_id"], row["status"]) for row in queue] == [("apy", "live")]
        boundary = next(item for item in queue[0]["advisories"] if item["check"] == "boundary")
        assert boundary["passed"] is False
        assert any(item["message"] == "an applicant aged exactly 40 is refused; the sentence says up to 40"
                   for item in boundary["detail"])

        details = client.get("/schemes/apy").json()
        assert details["advisories"] == queue[0]["advisories"]
        assert details["verification"]["advisories"] == queue[0]["advisories"]

        approved = client.post("/schemes/apy/1/approve", json={"reviewer": OFFICER}, headers=officer_headers(OFFICER))
        assert approved.status_code == 200
        assert approved.json()["decision"] == "approved"
        assert client.get("/schemes/apy").json()["review_state"] == "approved"


def test_old_verification_without_advisories_still_loads_and_queues(database):
    # The synthetic verifier returns the pre-v4 shape: no "advisories" key.
    with TestClient(api.create_app(database=database, compilation=synthetic_adapters())) as client:
        assert compile_scheme(client).status_code == 200
        stored = database.get_scheme(SCHEME)
        assert "advisories" not in stored["verification"]
        queue = client.get("/review/queue")
        assert queue.status_code == 200
        assert [(row["scheme_id"], row["advisories"]) for row in queue.json()] == [(SCHEME, [])]
        assert client.get(f"/schemes/{SCHEME}").json()["advisories"] == []
        assert client.post(f"/schemes/{SCHEME}/1/approve", json={"reviewer": OFFICER},
                           headers=officer_headers(OFFICER)).status_code == 200


def test_stored_advisories_tolerates_old_and_odd_shapes():
    assert stored_advisories({"status": "live"}) == []
    assert stored_advisories({"advisories": "not a list"}) == []
    assert stored_advisories(None) == []


@pytest.mark.parametrize("bad", ["x", [1], [{"check": "boundary", "passed": "no", "detail": []}],
                                 [{"check": "boundary", "passed": True, "detail": "text"}]])
def test_verification_result_rejects_malformed_advisories(bad):
    result = verify(FIN04, FIN04_TEXT)
    result["advisories"] = bad
    with pytest.raises(CompilationError):
        _verification_result(result)


# --- field_unit -------------------------------------------------------------------

def test_land_holding_with_an_age_sentence_is_flagged(test_registry):
    leaf = {"field": "land_holding_acres", "op": "lte", "value": 40, "source": "The maximum age is 40 years."}
    result = check_field_unit(leaf_envelope(leaf), data=test_registry, keywords=own_keywords(test_registry))
    assert result["passed"] is False
    wrong = failed(result, "wrong_field")
    assert len(wrong) == 1 and wrong[0]["message"].startswith("number may be on the wrong field")
    assert wrong[0]["path"] == "rule.all[0]"
    unit = failed(result, "unit_mismatch")
    assert [item["message"] for item in unit] == [
        "unit mismatch: land_holding_acres is in acres, but the sentence gives 40 in years"]


def test_hectares_in_text_on_an_acres_field_is_a_unit_mismatch(test_registry):
    leaf = {"field": "land_holding_acres", "op": "lte", "value": 2,
            "source": "A farmer who owns cultivable land up to 2 hectares."}
    result = check_field_unit(leaf_envelope(leaf), data=test_registry, keywords={})
    assert failed(result, "wrong_field") == []
    assert [item["message"] for item in failed(result, "unit_mismatch")] == [
        "unit mismatch: land_holding_acres is in acres, but the sentence gives 2 in hectares"]


def test_declared_conversion_is_not_a_unit_mismatch(test_registry):
    leaf = {"field": "land_holding_acres", "op": "lte", "value": 4.94,
            "source": "A farmer who owns cultivable land up to 2 hectares."}
    envelope = leaf_envelope(leaf, conversions=[{"from": 2, "to": 4.94, "unit": "hectare->acre"}])
    assert check_field_unit(envelope, data=test_registry, keywords={})["passed"] is True


@pytest.mark.parametrize("field, sentence", [
    ("age", "Annual family income should be up to Rs. 40 or less."),
    ("age", "Annual family income up to 2 lakh."),
    ("disability_percent", "Applicants up to 40 years may apply."),
])
def test_rupee_and_year_words_on_other_fields_mismatch(test_registry, field, sentence):
    value = 200000 if "lakh" in sentence else 40
    leaf = {"field": field, "op": "lte", "value": value, "source": sentence}
    assert failed(check_field_unit(leaf_envelope(leaf), data=test_registry, keywords={}), "unit_mismatch")


@pytest.mark.parametrize("raw, joined", [
    ("rs 1, 20,000/-", "rs 1,20,000/-"),          # space after the first comma
    ("2,00, 000", "2,00,000"),                    # space after a later comma
    ("1 ,50,000", "1,50,000"),                    # space before a comma
    ("12, 34,567", "12,34,567"),                  # Indian, two-digit lead group
    ("1, 234,567", "1,234,567"),                  # Western grouping
    ("1,20,000", "1,20,000"),                     # already whole
    ("aged 18, 40 or 65", "aged 18, 40 or 65"),   # a list: last group is not three digits
    ("18, 400 and 500", "18, 400 and 500"),       # every comma spaced: read as a list
    ("1, 2,000", "1, 2,000"),                     # "2" is not a digit group
    ("1,20, 00", "1,20, 00"),                     # last group not three digits
])
def test_join_split_numbers(raw, joined):
    from dishari.field_unit import join_split_numbers

    assert join_split_numbers(raw) == joined


@pytest.mark.parametrize("sentence, value", [
    ("Annual income of the family should be Rs. 1, 20,000/- or less.", 120000),
    ("Annual income should be Rs. 2,00, 000/- or less than that.", 200000),
    ("Income not exceeding ₹ 1 ,50,000 per annum.", 150000),
])
def test_split_rupee_amount_is_read_for_the_unit_check(test_registry, sentence, value):
    on_age = {"field": "age", "op": "lte", "value": value, "source": sentence}
    assert [item["message"] for item in failed(check_field_unit(leaf_envelope(on_age), data=test_registry,
                                                                keywords={}), "unit_mismatch")] == [
        f"unit mismatch: age is in years, but the sentence gives {value} in rupees"]
    on_income = dict(on_age, field="annual_family_income")
    assert failed(check_field_unit(leaf_envelope(on_income), data=test_registry, keywords={})) == []


def test_a_spaced_list_is_not_joined_into_one_number(test_registry):
    leaf = {"field": "age", "op": "between", "value": [18, 40], "source": "Ages 18, 400 rupees aside."}
    # "18, 400" stays two numbers, so 18 is not taken as 18400 rupees.
    assert failed(check_field_unit(leaf_envelope(leaf), data=test_registry, keywords={})) == []


def test_range_end_takes_the_unit_after_the_upper_end(test_registry):
    leaf = {"field": "land_holding_acres", "op": "between", "value": [18, 40],
            "source": "Persons aged 18 to 40 years with land."}
    messages = [item["message"] for item in failed(check_field_unit(leaf_envelope(leaf), data=test_registry,
                                                                    keywords={}), "unit_mismatch")]
    assert len(messages) == 2  # both 18 and 40 are in years


def test_matching_unit_and_keyword_pass(test_registry):
    leaf = {"field": "age", "op": "between", "value": [18, 40], "source": AGE_SENTENCE}
    assert check_field_unit(leaf_envelope(leaf), data=test_registry, keywords=own_keywords(test_registry)) == {
        "check": "field_unit", "passed": True, "detail": []}


def test_field_without_keywords_or_unit_is_undetermined_not_failed(test_registry):
    leaf = {"field": "plot_size", "op": "lte", "value": 2, "source": "A plot of up to 2 hectares."}
    result = check_field_unit(leaf_envelope(leaf), data=test_registry, keywords={})
    assert result["passed"] is True
    assert [(item["status"], item["kind"]) for item in result["detail"]] == [
        ("undetermined", "wrong_field"), ("undetermined", "unit_mismatch")]


def test_unregistered_field_is_undetermined(test_registry):
    leaf = {"field": "nonexistent", "op": "lte", "value": 2, "source": "Up to 2 acres."}
    result = check_field_unit(leaf_envelope(leaf), data=test_registry, keywords={})
    assert result["passed"] is True
    assert result["detail"][0]["status"] == "undetermined"


def test_non_numeric_leaves_are_ignored(test_registry):
    leaf = {"field": "indian_citizen", "op": "is_true", "source": "Citizens of India."}
    assert check_field_unit(leaf_envelope(leaf), data=test_registry, keywords={})["detail"] == []


# --- registry: unit and keywords validation, keywords file ---------------------------

@pytest.fixture
def registry_files(tmp_path, monkeypatch):
    live = json.loads(registry._REGISTRY_PATH.read_text(encoding="utf-8"))
    reg_path, kw_path = tmp_path / "registry.json", tmp_path / "field_keywords.json"
    monkeypatch.setattr(registry, "_REGISTRY_PATH", reg_path)
    monkeypatch.setattr(registry, "_KEYWORDS_PATH", kw_path)

    def write(registry_data=None, keywords=None):
        reg_path.write_text(json.dumps(live if registry_data is None else registry_data), encoding="utf-8")
        if keywords is not None:
            kw_path.write_text(json.dumps(keywords), encoding="utf-8")
        return live

    return write


def test_live_registry_units_load_including_rupee_names():
    fields = registry.load()["fields"]
    assert {fields[name]["unit"] for name in ("annual_family_income", "project_cost")} == {"rupees_per_year", "rupees"}
    assert registry.unit_family("rupees_per_year") == registry.unit_family("rupees") == "inr"


def test_live_keywords_file_is_valid_and_covers_every_numeric_field():
    data = registry.load()
    keywords = registry.load_keywords(data)
    numeric = [name for name, meta in data["fields"].items() if meta["type"] in ("integer", "decimal")]
    assert numeric and all(keywords.get(name) for name in numeric)


@pytest.mark.parametrize("change", [{"unit": "furlongs"}, {"keywords": []}, {"keywords": "age"},
                                    {"keywords": ["age", "AGE"]}, {"keywords": ["age", " "]}])
def test_invalid_unit_or_keywords_in_registry_are_rejected(registry_files, change):
    live = registry_files()
    bad = copy.deepcopy(live)
    bad["fields"]["age"].update(change)
    registry_files(bad)
    with pytest.raises(registry.RegistryLoadError):
        registry.load()


def test_registry_keywords_merge_with_the_keywords_file(registry_files):
    live = registry_files()
    data = copy.deepcopy(live)
    data["fields"]["age"]["keywords"] = ["age", "umar"]
    registry_files(data, {"age": ["Age", "aged"], "marks_percent": ["marks"]})
    merged = registry.load_keywords()
    assert merged["age"] == ["Age", "aged", "umar"]
    assert merged["marks_percent"] == ["marks"]


def test_missing_keywords_file_means_no_file_keywords(registry_files):
    registry_files()
    assert registry.load_keywords() == {}


@pytest.mark.parametrize("keywords", [{"not_a_field": ["x"]}, {"age": []}, ["age"], {"age": ["age", "age"]}])
def test_invalid_keywords_file_is_rejected(registry_files, keywords):
    registry_files(keywords=keywords)
    with pytest.raises(registry.RegistryLoadError):
        registry.load_keywords()


# --- mutation test: field_swap ------------------------------------------------------

def test_field_swap_moves_a_numeric_value_onto_another_numeric_field():
    mutant, change = mt.mutate_field_swap(FIN04["rule"], random.Random(0))
    leaf = mutant["all"][2]
    assert leaf["value"] == [18, 40] and leaf["source"] == AGE_SENTENCE
    assert leaf["field"] != "age" and registry.field_type(leaf["field"]) in ("integer", "decimal")
    assert change.startswith("rule.all[2]: age between [18, 40] -> ")
    assert FIN04["rule"]["all"][2]["field"] == "age"  # original untouched


def test_field_swap_is_not_in_the_default_run():
    assert "field_swap" not in mt.MUTATION_TYPES


def test_design_set_excludes_every_held_out_rule():
    from heldout_eval import HELDOUT

    ids = {rule_id for rule_id, _, _ in mt.design_rules()}
    assert ids and not ids & set(HELDOUT)
