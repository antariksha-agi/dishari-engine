"""value_mismatch (dishari/value_match.py): a yes/no or category value must match its own sentence.

The e-KYC cases use the real RBI-11 circular and the ekyc_completed extension the demo registers. On a
model's draft a contradiction quarantines; on an officer's revision it is shown only.
"""

import copy
import json
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from conftest import ADMIN_HEADERS, officer_headers
from dishari import advisories, api, db, registry
from dishari.adapters import lookup_source
from dishari.compilation import CompilationAdapters
from dishari.value_match import check_value_match, read_yes_no
from test_attestation import CHECKER, MAKER, REVISIONS, SCHEME, TEXT, demo

ROOT = Path(__file__).resolve().parents[1]
EKYC_SENTENCE = demo.EKYC  # "Aadhaar seeding and authentication are mandatory for availing benefits ..."
FARMER_SENTENCE = ("All lending institutions must ensure that e-KYC is completed for every farmer to enable "
                   "seamless access to scheme benefits.")


def leaf(field, op="is_true", source=EKYC_SENTENCE, **value):
    return {"field": field, "op": op, "source": source, **value}


def effective_registry():
    row = {**demo.EKYC_PROPOSAL, "proposed_by": MAKER, "seq": 1}
    return registry.merge_extensions(registry.load_base(), [row])


def check(rule):
    with registry.using(effective_registry()):
        return check_value_match({"rule": rule})


def statuses(rule):
    return [item["status"] for item in check(rule)["detail"]]


def verify(rule, **envelope):
    with registry.using(effective_registry()):
        return advisories.verify({"rule": rule, **envelope}, TEXT)


def layer(result):
    return next(item for item in result["advisories"] if item["check"] == "value_mismatch")


# --- yes/no on the real circular -----------------------------------------------------------------

def test_correct_ekyc_rule_is_live():
    for rule in (leaf("ekyc_completed"), leaf("ekyc_completed", "eq", value=True),
                 leaf("ekyc_completed", source=FARMER_SENTENCE)):
        result = verify(rule)
        assert (result["status"], result["review_reasons"]) == ("live", [])
        assert layer(result) == {"check": "value_mismatch", "passed": True, "detail": []}


@pytest.mark.parametrize("flipped", [
    leaf("ekyc_completed", "eq", value=False),
    {"not": leaf("ekyc_completed")},
    leaf("ekyc_completed", "in", value=[False]),
    leaf("ekyc_completed", "not_in", value=[True]),
    leaf("ekyc_completed", "eq", value=False, source=FARMER_SENTENCE),
])
def test_flipped_yes_no_is_held_and_nothing_else_catches_it(flipped):
    from dishari.verify_backup import verify as verify_core

    with registry.using(effective_registry()):
        assert verify_core({"rule": flipped}, TEXT)["status"] == "live"
    result = verify(flipped)
    assert result["status"] == "quarantined"
    assert all(item["passed"] for item in result["checks"])  # the five checks are unchanged
    (reason,) = result["review_reasons"]
    assert reason.startswith("value_mismatch: rule") and "requires Aadhaar e-KYC completed = no" in reason


def test_message_is_plain():
    (item,) = check(leaf("ekyc_completed", "eq", value=False))["detail"]
    assert item["message"] == ('the rule requires Aadhaar e-KYC completed = no; the sentence says "mandatory", '
                               'which means yes')
    assert (item["status"], item["kind"], item["path"]) == ("failed", "yes_no", "rule")


# --- wording -------------------------------------------------------------------------------------

@pytest.mark.parametrize(("sentence", "reading"), [
    ("e-KYC is mandatory.", "positive"),
    ("The farmer must complete e-KYC.", "positive"),
    ("e-KYC is required for every account.", "positive"),
    ("Farmers who have completed e-KYC may apply.", "positive"),
    ("Farmers whose e-KYC has not been completed may apply.", "negative"),
    ("The account shall not have e-KYC.", "negative"),
    ("Farmers without e-KYC can apply at the branch.", "negative"),
    ("Farmers with e-KYC shall not be eligible.", "negative"),
    ("Farmers with e-KYC shall be excluded from the scheme.", "negative"),
    ("Farmers who have not completed e-KYC shall not be eligible.", "positive"),  # two negatives
    ("No benefit shall be disbursed without e-KYC.", "positive"),
    ("e-KYC shall not be waived for any farmer.", "positive"),
    ("e-KYC is not mandatory for existing accounts.", "optional"),
    ("Small farmers are exempted from e-KYC.", "optional"),
    ("Farmers with e-KYC having no pucca house shall apply.", None),  # the "no" is about the house
    ("e-KYC shall be restricted to one attempt.", None),
    ("e-KYC is done at the branch.", None),
    ("The rate of interest is mandatory.", None),  # never names e-KYC
    ("e-KYC is mandatory. Farmers with e-KYC shall not be eligible.", None),  # both ways
])
def test_yes_no_wording(sentence, reading):
    assert read_yes_no(sentence, ["kyc"])[0] == reading


def test_shall_not_is_read_as_no():
    sentence = "Loans to a related party of the bank shall not be eligible for interest subvention."
    assert statuses({"not": leaf("related_party", source=sentence)}) == []
    assert statuses(leaf("related_party", "eq", value=False, source=sentence)) == []
    assert statuses(leaf("related_party", source=sentence)) == ["failed"]


def test_not_mandatory_fails_a_required_yes_and_leaves_a_required_no_open():
    sentence = "A savings account is not mandatory."
    assert statuses(leaf("has_savings_bank_account", source=sentence)) == ["failed"]
    assert statuses({"not": leaf("has_savings_bank_account", source=sentence)}) == ["undetermined"]


def test_unclear_sentence_is_undetermined_and_not_promoted():
    sentence = "RBI/2025-26/193"
    assert sentence in " ".join(TEXT.split())
    result = verify(leaf("ekyc_completed", "eq", value=False, source=sentence))
    assert [item["status"] for item in layer(result)["detail"]] == ["undetermined"]
    assert layer(result)["passed"] is True
    assert (result["status"], result["review_reasons"]) == ("live", [])


def test_trigger_of_an_if_then_is_not_judged_as_a_requirement():
    """"A taxpayer must hold an income certificate" is any[not taxpayer, holds certificate]."""
    sentence = "An income tax payer must submit an income certificate."
    rule = {"any": [{"not": leaf("income_tax_payer_ever", source=sentence)},
                    leaf("holds.income_certificate", source=sentence)]}
    assert statuses(rule) == ["undetermined"]
    assert statuses({"not": leaf("income_tax_payer_ever", source=sentence)}) == ["failed"]


# --- categories ----------------------------------------------------------------------------------

@pytest.mark.parametrize(("field", "op", "value", "sentence"), [
    ("gender", "eq", "female", "Women above 18 may apply."),
    ("social_category", "in", ["SC", "ST"], "Women belonging to scheduled castes and scheduled tribes;"),
    ("social_category", "eq", "SC", "SC/ST applicants"),
    ("area_type", "eq", "rural", "The applicant must live in a rural area."),
    ("occupation", "eq", "agriculture", "Tenant farmers, oral lessees, and sharecroppers;"),
    ("occupation", "eq", "self_employed", "on self-employment basis"),
    ("education_level", "gte", "pg", "A post graduate in agriculture"),
    ("product", "eq", "KCC_ALLIED", "short term loans for allied activities"),
    ("state_of_residence", "eq", "WB", "a permanent resident of West Bengal"),
    ("borrower_type", "in", ["shg", "jlg"], "Self-Help Groups or Joint Liability Groups of farmers"),
    ("land_tenure", "in", ["tenant", "sharecropper"], "Tenant farmers, oral lessees, and sharecroppers;"),
    ("livelihood_activity", "eq", "fisheries", "Animal husbandry farmers, fishers, fish farmers"),
])
def test_category_in_the_sentence_passes(field, op, value, sentence):
    assert statuses(leaf(field, op, value=value, source=sentence)) == []


@pytest.mark.parametrize(("field", "op", "value", "sentence", "says"), [
    ("gender", "eq", "male", "Women above 18 may apply.", "the sentence says female"),
    ("area_type", "eq", "urban", "The applicant must live in a rural area.", "the sentence says rural"),
    ("social_category", "eq", "ST", "From 1 st April, SC applicants may apply.", "the sentence says SC"),
    ("education_level", "eq", "ug", "A post graduate in agriculture", "the sentence says pg"),
    ("occupation", "eq", "agriculture", "Non-agricultural workers may apply.", "the sentence says labour"),
    ("occupation", "in", ["student", "salaried"], "Street vendors may apply.", "does not mention it"),
])
def test_wrong_category_fails(field, op, value, sentence, says):
    (item,) = check(leaf(field, op, value=value, source=sentence))["detail"]
    assert (item["status"], item["kind"]) == ("failed", "category")
    assert item["message"].startswith("the rule requires ") and item["message"].endswith(says)


def test_wrong_category_is_held():
    good = leaf("product", "eq", value="KCC_ALLIED", source=demo.ALLIED_CAP)
    assert verify(good)["status"] == "live"
    # ALLIED_CAP names crop loans too, so the wrong value here is one the sentence never gives.
    result = verify(leaf("gender", "eq", value="female", source=demo.ALLIED_CAP))
    assert result["status"] == "quarantined"
    assert result["review_reasons"] == [
        "value_mismatch: rule: the rule requires Gender = female; the sentence does not mention it"]


def test_numbers_dates_and_unregistered_fields_are_left_to_the_other_checks():
    rule = {"all": [leaf("age", "gte", value=18), leaf("sanction_date", "eq", value="2025-04-01"),
                    leaf("not_a_field", "eq", value=False), leaf("ekyc_completed", value=2),
                    {"needs_human_review": "unclear", "source": EKYC_SENTENCE}]}
    assert check(rule)["detail"] == []


def test_genuine_stored_rules_raise_no_mismatch():
    """rules/*.json: every yes/no and category leaf agrees with its sentence or is undetermined."""
    for path in sorted((ROOT / "rules").glob("*.json")):
        result = check_value_match(json.loads(path.read_text(encoding="utf-8")))
        assert result["passed"], (path.name, result["detail"])


# --- officer revisions, and a layer that crashes ---------------------------------------------------

@pytest.fixture
def client(tmp_path):
    """RBI-11 with a model draft that asks for e-KYC = no stored as revision 1."""
    path = (tmp_path / "value.sqlite3").as_posix()
    database = db.Database(f"sqlite:///{quote(path, safe='/:')}", facts_salt="fictional-value-salt")
    database.init_db()
    proposed = database.propose_extension({**demo.EKYC_PROPOSAL, "proposed_by": MAKER})
    database.decide_extension(proposed["seq"], reviewer=CHECKER, decision="approved")

    def compiler(text, scheme_id):
        source = lookup_source(scheme_id)
        return {"rule": copy.deepcopy(FLIPPED), "scheme_id": scheme_id, "version": 1,
                "source_hash": f"sha256:{source.normalized_sha256}", "fact_schema_version": "3",
                "compiled_with": {"model": "stub", "prompt_version": "test"},
                "reference_date": None, "valid_from": None, "valid_to": None, "conversions": []}

    app = api.create_app(database=database, compilation=CompilationAdapters(
        compiler=compiler, verifier=advisories.verify, lookup_source=lookup_source))
    with TestClient(app) as test_client:
        yield test_client


FLIPPED = leaf("ekyc_completed", "eq", value=False)


def compile_draft(client):
    response = client.post("/compile", json={"name": "MISS", "source_text": TEXT, "scheme_id": SCHEME},
                           headers=ADMIN_HEADERS)
    assert response.status_code == 200, response.json()
    return response.json()["verification"]


def test_model_draft_is_held_and_the_same_officer_rule_is_advisory_only(client):
    draft = compile_draft(client)
    assert draft["status"] == "quarantined"
    assert [reason.split(":")[0] for reason in draft["review_reasons"]] == ["value_mismatch"]

    envelope = {"rule": FLIPPED, "reference_date": None, "valid_from": None, "valid_to": None, "conversions": []}
    response = client.post(REVISIONS, json={"envelope": envelope}, headers=officer_headers(MAKER))
    assert response.status_code == 200, response.json()
    revision = response.json()["verification"]
    assert (revision["status"], revision["review_reasons"]) == ("live", [])
    assert [item["status"] for item in layer(revision)["detail"]] == ["failed"]  # still shown
    queue = {row["version"]: row for row in client.get("/review/queue").json()}
    assert layer(queue[2])["passed"] is False  # the approving officer sees it too


def test_a_crash_in_the_layer_is_an_error_not_a_500(client, monkeypatch):
    def broken(envelope, source_text):
        raise ValueError("boom")

    layers = tuple((name, broken if name == "value_mismatch" else run) for name, run in advisories._LAYERS)
    monkeypatch.setattr(advisories, "_LAYERS", layers)
    result = compile_draft(client)  # asserts HTTP 200
    assert layer(result) == {"check": "value_mismatch", "passed": False, "detail": [
        {"status": "error", "message": "value_mismatch advisory could not run (ValueError)"}]}
    assert (result["status"], result["review_reasons"]) == ("live", [])  # shown, never promoted


# --- the words file --------------------------------------------------------------------------------

def test_words_file_covers_every_yes_no_and_category_field():
    data, words = registry.load(), registry.load_value_words()
    for name, metadata in data["fields"].items():
        if metadata["type"] == "boolean":
            assert words["names"].get(name), name
        if metadata["type"] == "enum":
            assert words["synonyms"].get(name), name


@pytest.mark.parametrize("bad", [
    [], {"names": {}}, {"names": {"age": ["age"]}, "synonyms": {}}, {"names": {"bpl": []}, "synonyms": {}},
    {"names": {}, "synonyms": {"gender": {"woman": ["women"]}}}, {"names": {}, "synonyms": {"bpl": {"yes": ["x"]}}},
    {"names": {}, "synonyms": {"not_a_field": {"x": ["y"]}}},
])
def test_invalid_words_file_is_rejected(tmp_path, monkeypatch, bad):
    path = tmp_path / "value_words.json"
    monkeypatch.setattr(registry, "_VALUE_WORDS_PATH", path)
    assert registry.load_value_words() == {"names": {}, "synonyms": {}}  # a missing file means no words
    path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(registry.RegistryLoadError):
        registry.load_value_words()
