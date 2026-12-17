"""Thresholds relative to a bank fact: {"mul": [coef, bank_field]} on lt / lte / gt / gte.

Covers the grammar, the registry's bank scope, the inline bank profile, the evaluator (Decimal-exact,
unknown without a profile), verifier grounding, field_unit, boundary probes, path-to-eligible,
canonical form, DMN refusal, batch plumbing, the proof log (hash prefix, bank_as_of, replay,
migration), the compiler prompt, and end to end: the real RBI-12 para 10 (sources/text/RBI-12.txt,
RBI/DOR/2025-26/189 updated as on 01-10-2026) over the synthetic loan book flags exactly P8's six
accounts at capital Rs 1 crore (limit Rs 15,00,000).
"""

import copy
import csv
import hashlib
import importlib.util
import io
import json
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from dishari import api, compiler, db, registry
from dishari.arithmetic import MulError, decimal_text, parse_mul, threshold
from dishari.bank_profile import InvalidBankProfile, check_bank_profile
from dishari.batch import BookError, parse_book, partial_book_warnings, report_rows, to_csv
from dishari.boundary import check_boundary
from dishari.canonical import canonical, same_reading
from dishari.compare import flag_rows
from dishari.dmn import refusal_reasons
from dishari.evaluate import InvalidApplicantInput, UnsupportedRuleError, build_evaluator, evaluate
from dishari.field_unit import check_field_unit
from dishari.mapping import _engine_derived
from dishari.path import path_to_eligible
from dishari.provenance import InvalidProvenance, apply_provenance
from dishari.verify_backup import verify

ROOT = Path(__file__).resolve().parents[1]
DATE = "2026-03-31"
BANK = "capital_funds_inr"
CAPITAL = 10_000_000  # Rs 1 crore
PROFILE = {"as_of": "2026-03-31", "source": "Synthetic balance sheet (fictional bank)", "facts": {BANK: CAPITAL}}
from dishari.verify_backup import unreadable_value  # noqa: E402

RBI_12 = (ROOT / "sources" / "text" / "RBI-12.txt").read_text(encoding="utf-8")
# Chapter IV §A.1 (heading through para 11): its own index row, RBI-12-A1, copied verbatim from RBI-12.txt.
SECTION = (ROOT / "sources" / "text" / "RBI-12-A1.txt").read_text(encoding="utf-8")
# Para 10, word for word (the PDF's apostrophe is U+2019).
GROUP = ("A bank\u2019s credit and investment exposure to a single and group obligor shall not be higher than "
         "10 per cent and 15 per cent of its capital funds, respectively.")
SINGLE = GROUP
FIXTURE = SECTION  # the text every verifier test below reads
CHECKS = ("schema", "number_grounding", "direction", "coverage", "structural_sanity")
SALT = "fictional-arithmetic-salt"


def mul(coef, field=BANK):
    return {"mul": [coef, field]}


def leaf(field, op, value, source="Limit sentence."):
    return {"field": field, "op": op, "value": value, "source": source}


GROUP_LIMIT = leaf("group_total_sanctioned_inr", "lte", mul(0.15), GROUP)
# Single obligor 10 per cent, group obligor 15 per cent: the k-th share goes with the k-th obligor.
PARA_10 = {"all": [
    leaf("farmer_total_sanctioned_inr", "lte", mul(0.1), SINGLE),
    leaf("group_total_sanctioned_inr", "lte", mul(0.15), GROUP),
]}


def envelope(rule, scheme_id="rbi-12", text=FIXTURE, version=1):
    return {
        "rule": rule, "scheme_id": scheme_id, "version": version,
        "source_hash": "sha256:" + hashlib.sha256(" ".join(text.split()).encode()).hexdigest(),
        "fact_schema_version": "3", "compiled_with": {"model": "fixture", "prompt_version": compiler.PROMPT_VERSION},
        "reference_date": None, "valid_from": None, "valid_to": None, "conversions": [],
    }


# ---- grammar ----------------------------------------------------------------------------------

@pytest.mark.parametrize("coef", [0.15, 1, 0.0001, 0.1234, 1.0])
def test_mul_accepts_coefficients_up_to_four_places(coef):
    assert parse_mul(mul(coef)) == (Decimal(str(coef)), BANK)


@pytest.mark.parametrize("value", [
    mul(0), mul(-0.1), mul(1.0001), mul(0.12345), mul(True), mul("0.15"), mul(float("inf")),
    {"mul": [0.15]}, {"mul": [0.15, BANK, 1]}, {"mul": (0.15, BANK)}, {"mul": [0.15, BANK], "x": 1},
    {"mul": [mul(0.5), BANK]}, {"mul": [0.15, ""]}, {"mul": [0.15, 7]}, 0.15,
])
def test_mul_grammar_is_exact(value):
    with pytest.raises(MulError):
        parse_mul(value)


def test_threshold_is_exact_decimal_text_never_rounded():
    assert decimal_text(threshold(Decimal("0.15"), CAPITAL)) == "1500000"
    assert decimal_text(threshold(Decimal("0.3333"), 1_000_001)) == "333300.3333"
    assert decimal_text(threshold(Decimal("0.0001"), 3)) == "0.0003"


# ---- registry ---------------------------------------------------------------------------------

def test_capital_funds_is_a_bank_field_in_registry_3_and_no_extension_may_take_its_name():
    data = registry.load_base()
    assert data["version"] == "3"
    field = data["fields"][BANK]
    assert (field["scope"], field["max_age_days"], field["type"], field["unit"]) == ("bank", 456, "integer", "rupees")
    assert registry.bank_fields(data["fields"]) == {BANK: field}
    proposal = {"name": BANK, "type": "integer", "unit": "rupees", "classification": "not_suggestible",
                "label": "x", "definition": "x", "source_sentence": "x", "doc_id": "x", "proposed_by": "x"}
    with pytest.raises(registry.ExtensionRejected, match="base registry field"):
        registry.check_extension(proposal, data)


@pytest.mark.parametrize("change", [
    {"scope": "branch"}, {"type": "boolean"}, {"min_source": "bank_record"}, {"computed_by": "book_prepass"},
    {"allowed_values": ["a"]},
])
def test_registry_refuses_a_malformed_bank_field(change):
    data = registry.load_base()
    field = {key: value for key, value in data["fields"][BANK].items() if key != "unit" or "type" not in change}
    data["fields"][BANK] = {**field, **change}
    with pytest.raises(ValueError):
        registry._validate_structure(data)


def test_registry_refuses_scope_on_documents_and_bank_fields_in_a_prepass():
    data = registry.load_base()
    data["document_fields"]["holds"]["scope"] = "bank"
    with pytest.raises(ValueError):
        registry._validate_structure(data)
    data = registry.load_base()
    data["fields"]["group_total_sanctioned_inr"]["of"] = BANK
    with pytest.raises(ValueError, match="non-bank"):
        registry._validate_structure(data)


# ---- bank profile -----------------------------------------------------------------------------

def reg():
    return registry.load_base()


def test_profile_within_456_days_is_trusted_and_older_is_dropped_with_a_note():
    fresh = {**PROFILE, "as_of": "2025-01-10"}  # 445 days before
    assert check_bank_profile(fresh, reg(), DATE) == ({BANK: CAPITAL}, [])
    edge = {**PROFILE, "as_of": "2024-12-30"}  # exactly 456 days
    assert check_bank_profile(edge, reg(), DATE)[0] == {BANK: CAPITAL}
    stale = {**PROFILE, "as_of": "2024-12-29"}
    assert check_bank_profile(stale, reg(), DATE) == ({}, [
        "capital_funds_inr: bank profile is 457 days old; needs as_of within 456 days of the evaluation date."])
    assert check_bank_profile(None, reg(), DATE) == (None, [])


@pytest.mark.parametrize("profile, message", [
    ([], "exactly as_of, source and facts"),
    ({**PROFILE, "extra": 1}, "exactly as_of, source and facts"),
    ({**PROFILE, "as_of": "2026-02-30"}, "as_of must be a valid date"),
    ({**PROFILE, "as_of": "2026-04-01"}, "after the evaluation date"),
    ({**PROFILE, "source": " "}, "source must be nonempty"),
    ({**PROFILE, "source": "x" * 201}, "at most 200"),
    ({**PROFILE, "facts": {}}, "nonempty JSON object"),
    ({**PROFILE, "facts": {"annual_family_income": 1}}, "only bank fields: annual_family_income"),
    ({**PROFILE, "facts": {BANK: -1}}, "Invalid bank profile fact"),
    ({**PROFILE, "facts": {BANK: 1.5}}, "Invalid bank profile fact"),
    ({**PROFILE, "facts": {BANK: "10000000"}}, "Invalid bank profile fact"),
])
def test_malformed_profiles_are_refused(profile, message):
    with pytest.raises(InvalidBankProfile, match=message):
        check_bank_profile(profile, reg(), DATE)


def test_a_bank_fact_is_never_an_applicant_fact_or_provenance():
    with pytest.raises(InvalidApplicantInput, match="bank_profile.facts"):
        apply_provenance({BANK: CAPITAL}, None, reg(), DATE)
    with pytest.raises(InvalidProvenance, match="bank_profile.as_of"):
        apply_provenance({}, {BANK: {"as_of": DATE}}, reg(), DATE)
    with pytest.raises(InvalidApplicantInput, match="bank_profile.facts"):
        evaluate({BANK: CAPITAL}, {"rule": GROUP_LIMIT}, DATE)


# ---- evaluate ---------------------------------------------------------------------------------

def verdict(facts, rule=GROUP_LIMIT, bank=None):
    return evaluate(facts, {"rule": rule}, DATE, bank)


@pytest.mark.parametrize("total, expected", [(1_499_999, "eligible"), (1_500_000, "eligible"),
                                             (1_500_001, "not_eligible")])
def test_group_limit_is_exact_at_the_boundary(total, expected):
    result = verdict({"group_total_sanctioned_inr": total}, bank={BANK: CAPITAL})
    assert result["verdict"] == expected
    assert result["decided_by"] == [{**GROUP_LIMIT, "fact": total, "threshold": "1500000"}]
    assert "bank_profile_missing" not in result


def test_without_a_bank_fact_the_threshold_is_unknown_never_zero():
    result = verdict({"group_total_sanctioned_inr": 1})
    assert result == {"verdict": "insufficient_data", "decided_by": [], "missing": [], "info": [],
                      "bank_profile_missing": [BANK]}
    assert verdict({"group_total_sanctioned_inr": 1}, bank={})["bank_profile_missing"] == [BANK]
    both = verdict({}, rule={"not": GROUP_LIMIT})
    assert (both["missing"], both["bank_profile_missing"]) == (["group_total_sanctioned_inr"], [BANK])


def test_unknown_threshold_combines_like_any_unknown():
    passing = leaf("sanctioned_limit_inr", "gte", 0)
    failing = leaf("sanctioned_limit_inr", "gte", 10)
    facts = {"group_total_sanctioned_inr": 1, "sanctioned_limit_inr": 5}
    assert verdict(facts, {"any": [GROUP_LIMIT, passing]})["verdict"] == "eligible"
    decided = verdict(facts, {"all": [GROUP_LIMIT, failing]})
    assert decided["verdict"] == "not_eligible" and "bank_profile_missing" not in decided
    assert verdict(facts, {"all": [GROUP_LIMIT, passing]})["bank_profile_missing"] == [BANK]


def test_threshold_comparison_is_decimal_exact_not_float():
    data = registry.load_base()
    data["fields"]["amount_inr"] = {"type": "decimal", "classification": "not_suggestible", "label": "Amount",
                                    "unit": "rupees"}
    data["fields"]["fund_inr"] = {**data["fields"][BANK], "type": "decimal"}
    exact = build_evaluator(data)
    rule = {"rule": leaf("amount_inr", "lte", mul(0.1, "fund_inr"))}
    assert 0.1 * 3 > 0.3  # what float arithmetic would get wrong
    result = exact({"amount_inr": 0.3}, rule, DATE, {"fund_inr": 3})
    assert (result["verdict"], result["decided_by"][0]["threshold"]) == ("eligible", "0.3")


@pytest.mark.parametrize("rule, message", [
    (leaf(BANK, "gte", 1), "bank profile field outside a mul"),
    (leaf("group_total_sanctioned_inr", "eq", mul(0.15)), "only on lt, lte, gt and gte"),
    (leaf("group_total_sanctioned_inr", "between", mul(0.15)), "only on lt, lte, gt and gte"),
    (leaf("group_total_sanctioned_inr", "lte", mul(0.15, "sanctioned_limit_inr")), "not a bank profile field"),
    (leaf("land_holding_acres", "lte", mul(0.15)), "same unit|bank field's unit"),
    (leaf("age", "lte", mul(0.15)), "bank field's unit"),
    (leaf("group_total_sanctioned_inr", "lte", mul(1.5)), "at most 1"),
])
def test_rules_outside_the_grammar_are_unsupported(rule, message):
    with pytest.raises(UnsupportedRuleError, match=message):
        verdict({}, rule, bank={BANK: CAPITAL})


# ---- verifier, field_unit, boundary -----------------------------------------------------------

def failed(result):
    return {check["check"]: check["detail"] for check in result["checks"] if not check["passed"]}


def test_the_section_source_is_a_verbatim_part_of_the_whole_document():
    import csv

    assert SECTION.startswith("A.1 Exposure limits for single and group obligors")
    assert SECTION.rstrip().endswith("be borrower wise.")
    assert SECTION in RBI_12
    first = RBI_12[:RBI_12.index(SECTION)].count("\n") + 1
    last = first + SECTION.rstrip("\n").count("\n")
    with open(ROOT / "sources" / "index.csv", encoding="utf-8", newline="") as handle:
        rows = {row["source_id"]: row for row in csv.DictReader(handle)}
    section, whole = rows["RBI-12-A1"], rows["RBI-12"]
    assert f"lines {first}-{last} of RBI-12.txt" in section["verification_note"]
    assert (section["url"], section["issuer"], section["sha256"], section["url_kind"]) == (
        whole["url"], whole["issuer"], whole["sha256"], "official_pdf")


def test_para_10_verifies_live_against_its_section_of_the_real_text():
    assert GROUP in " ".join(RBI_12.split())
    for rule in (PARA_10, {"all": [GROUP_LIMIT]}, {"all": [{"not": leaf(*GROUP_LIMIT_PARTS("gt"))}]}):
        result = verify(envelope(rule), FIXTURE)
        assert (result["status"], failed(result), result["review_reasons"]) == ("live", {}, []), rule


def GROUP_LIMIT_PARTS(op):  # noqa: N802
    return "group_total_sanctioned_inr", op, mul(0.15), GROUP


def test_the_whole_document_is_quarantined_only_for_reasons_outside_para_10():
    """Para 10 itself is grounded, directed and paired; what stops the full RBI-12 is the document:
    the eligibility cut reads the "Capital Funds" definition (it says "eligible"), not Chapter IV, so
    coverage asks for that sentence, and exclusion sentences elsewhere are flagged unread."""
    from dishari.cut import find_eligibility

    read = find_eligibility(RBI_12)
    assert "Capital Funds for exposure norms" in read and "single and group obligor" not in read
    result = verify(envelope(PARA_10, text=RBI_12), RBI_12)
    assert result["status"] == "quarantined"
    assert set(failed(result)) == {"coverage"}
    assert [reason.split(":")[0] for reason in result["review_reasons"]] == ["coverage", "unread_exclusion"]


def test_grounding_needs_the_percentage_written_as_a_percentage_beside_the_bank_field():
    wrong_coef = {"all": [leaf("group_total_sanctioned_inr", "lte", mul(0.12), GROUP)]}
    assert "12 per cent" in failed(verify(envelope(wrong_coef), FIXTURE))["number_grounding"]
    bare = "The group limit is 15 of the total."
    text = FIXTURE + "\n" + bare
    unnamed = {"all": [leaf("group_total_sanctioned_inr", "lte", mul(0.15), bare)]}
    detail = failed(verify(envelope(unnamed, text=text), text))["number_grounding"]
    assert "not written as a percentage" in detail and "never names capital_funds_inr" in detail


def test_schema_refuses_a_bank_field_as_a_leaf_and_mul_on_set_operators():
    as_leaf = {"all": [leaf(BANK, "gte", 1, GROUP)]}
    assert "only inside a mul threshold" in failed(verify(envelope(as_leaf), FIXTURE))["schema"]
    on_eq = {"all": [leaf("group_total_sanctioned_inr", "eq", mul(0.15), GROUP)]}
    assert "only on lt, lte, gt and gte" in failed(verify(envelope(on_eq), FIXTURE))["schema"]


def test_direction_reads_the_wording_beside_the_percentage():
    wrong = {"all": [leaf("group_total_sanctioned_inr", "gte", mul(0.15), GROUP)]}
    assert "does not fit the gte" in failed(verify(envelope(wrong), FIXTURE))["direction"]


def test_field_unit_checks_the_limited_field_and_its_unit():
    # "single and group obligor" names both fields once the shared head word is written out.
    assert check_field_unit(envelope(PARA_10), FIXTURE) == {"check": "field_unit", "passed": True, "detail": []}
    unnamed = {"all": [leaf("parcel_borrower_count", "lte", mul(0.15), GROUP)]}
    kinds = {(entry["status"], entry["kind"]) for entry in check_field_unit(envelope(unnamed), FIXTURE)["detail"]}
    assert ("failed", "unsupported_value") in kinds  # a count is not in rupees: the guard refuses it
    # Acres against a rupee bank fact: arithmetic.parse_mul_for refuses the unit family, so the
    # fail-closed guard reports it before any field/unit reading.
    acres = {"all": [leaf("land_holding_acres", "lte", mul(0.15), GROUP)]}
    (entry,) = check_field_unit(envelope(acres), FIXTURE)["detail"]
    assert (entry["status"], entry["kind"]) == ("failed", "unsupported_value")
    assert "must be in the same unit" in entry["message"]


def test_a_valid_mul_still_gets_the_field_unit_check():
    """The guard lets a valid threshold through to the normal check; it is not a bypass. A rupee
    field with the real 15 per cent (drawing power), quoting a sentence that never names that field, is wrong_field."""
    valid = leaf("drawing_power_inr", "lte", mul(0.15), GROUP)
    assert unreadable_value(valid, registry.load()["fields"]["drawing_power_inr"]) is None
    (entry,) = check_field_unit(envelope({"all": [valid]}), FIXTURE)["detail"]
    assert (entry["status"], entry["kind"]) == ("failed", "wrong_field")
    assert "drawing_power_inr" in entry["message"]


def test_boundary_probes_the_threshold_around_a_synthetic_bank_value():
    # "shall not be higher than": the "not" is the bound's, not an exclusion, so lte is the right form.
    result = check_boundary(envelope(PARA_10), FIXTURE)
    assert (result["passed"], result["undetermined"], result["probes"]) == (True, [], 6)
    assert check_boundary(envelope({"all": [{"not": leaf(*GROUP_LIMIT_PARTS("gt"))}]}), FIXTURE)["passed"]
    flipped = {"all": [{"not": leaf("group_total_sanctioned_inr", "lte", mul(0.15), GROUP)}]}
    probes = check_boundary(envelope(flipped), FIXTURE)["detail"]
    assert probes and {probe["kind"] for probe in probes} == {"bound"}
    assert {probe["bank"][BANK] for probe in probes} == {100_000_000}


def test_boundary_without_direction_wording_is_undetermined():
    flat = "The group exposure is 15 per cent of capital funds."
    rule = {"all": [leaf("group_total_sanctioned_inr", "lte", mul(0.15), flat)]}
    result = check_boundary(envelope(rule, text=flat), flat)
    assert result["probes"] == 0 and "no direction word" in result["undetermined"][0]["reason"]


# ---- canonical, DMN ---------------------------------------------------------------------------

def test_canonical_treats_threshold_bounds_like_numeric_bounds():
    lte = {"rule": leaf("group_total_sanctioned_inr", "lte", mul(0.15), GROUP)}
    assert same_reading(lte, {"rule": {"not": leaf("group_total_sanctioned_inr", "gt", mul(0.150), "x")}})
    assert same_reading({"rule": leaf("group_total_sanctioned_inr", "lt", mul(0.15))},
                        {"rule": {"not": leaf("group_total_sanctioned_inr", "gte", mul(0.15))}})
    assert not same_reading(lte, {"rule": leaf("group_total_sanctioned_inr", "lte", mul(0.1))})
    assert canonical(lte)["rule"] == {"field": "group_total_sanctioned_inr", "op": "lte", "value": mul(0.15)}


def test_dmn_refuses_a_threshold():
    reasons = refusal_reasons(envelope(PARA_10), registry.load())
    assert sum("share of a bank profile fact" in reason for reason in reasons) == 2


# ---- path to eligible -------------------------------------------------------------------------

LOAN_RULE = leaf("loan_amount_requested", "lte", mul(0.1), "Loans up to 10 per cent of capital funds.")


def test_path_blocks_on_the_limited_field_never_on_the_bank_field():
    answer = path_to_eligible({"loan_amount_requested": 1_200_000}, {"rule": LOAN_RULE}, DATE, reg(),
                              bank_profile=PROFILE)
    (blocker,) = answer["blockers"]
    assert blocker["field"] == "loan_amount_requested" and blocker["threshold"] == "1000000"
    assert blocker["requirement"] == ("Loan amount requested must be at most 1000000 (10% of Bank's capital "
                                      "funds); you have 1200000.")
    assert answer["provide"] == [] and "bank_profile_missing" not in answer
    assert answer["bank_profile"] == PROFILE
    assert path_to_eligible({"loan_amount_requested": 10}, {"rule": LOAN_RULE}, DATE, reg(),
                            bank_profile=PROFILE) == {"eligible": True, "bank_profile": PROFILE}


def test_path_lists_a_missing_or_stale_bank_fact_separately():
    answer = path_to_eligible({"loan_amount_requested": 10}, {"rule": LOAN_RULE}, DATE, reg())
    assert answer["provide"] == [] and answer["blockers"] == []
    assert answer["bank_profile_missing"] == [{
        "field": BANK, "label": "Bank's capital funds",
        "message": "Send Bank's capital funds in bank_profile.facts, with bank_profile.as_of within 456 days "
                   "of the evaluation date."}]
    stale = path_to_eligible({}, {"rule": LOAN_RULE}, DATE, reg(), bank_profile={**PROFILE, "as_of": "2020-01-01"})
    assert [item["field"] for item in stale["provide"]] == ["loan_amount_requested"]
    assert stale["bank_profile_missing"][0]["bank_profile_note"].startswith("capital_funds_inr: bank profile is")


# ---- batch plumbing ---------------------------------------------------------------------------

def test_a_bank_field_is_never_a_book_column_or_a_mapping_target():
    with pytest.raises(BookError, match="bank profile fact"):
        parse_book(f"account_id,{BANK}\nA1,10\n", reg())
    assert _engine_derived(reg()["fields"][BANK])


def test_partial_book_warning_only_for_book_totals_against_a_bank_share():
    (warning,) = partial_book_warnings([envelope({"all": [GROUP_LIMIT]})], reg(), 12)
    assert warning == (
        "Partial book: the total sanctioned to this borrower group is summed over the 12 accounts in this "
        "upload only (grouped by borrower group), but its limit is a share of the bank's capital funds, which "
        "counts the whole book. If this upload is not the whole book, these totals are understated and an "
        "over-limit group can pass.")
    assert "_" not in warning  # registry labels, never field names
    assert partial_book_warnings([{"rule": LOAN_RULE}], reg(), 12) == []
    assert len(partial_book_warnings([envelope(PARA_10), envelope(PARA_10)], reg(), 3)) == 2


def test_flagged_rows_name_the_missing_bank_fact_in_json_and_csv():
    rows = [{"id": "A1", "facts": {"loan_amount_requested": 5}}]
    result = flag_rows({"rule": LOAN_RULE}, rows, DATE)
    (row,) = report_rows(result, two_rules=False)
    assert (row["verdict_a"], row["bank_profile_missing"]) == ("insufficient_data", [BANK])
    (line,) = list(csv.DictReader(io.StringIO(to_csv([row], []))))
    assert line["missing"] == "bank_profile.capital_funds_inr"
    with_bank = flag_rows({"rule": LOAN_RULE}, rows, DATE,
                          evaluator=lambda f, e, d: evaluate(f, e, d, {BANK: CAPITAL}))
    assert with_bank["flagged"] == []


# ---- compiler prompt --------------------------------------------------------------------------

def test_prompt_lists_bank_facts_apart_with_the_one_arithmetic_form():
    prompt = compiler.system_prompt(registry.load())
    bank_at = prompt.index(compiler.BANK_HEADING)
    assert compiler.ARITHMETIC_BLOCK in prompt and prompt.index(compiler.ARITHMETIC_BLOCK) > bank_at
    assert prompt.index(f"- {BANK}:") > bank_at
    assert prompt.count(f"- {BANK}:") == 1
    assert '{"mul": [coef, "<bank profile field>"]}' in prompt
    without = registry.load_base()
    del without["fields"][BANK]
    assert "ARITHMETIC" not in compiler.system_prompt(without)


# ---- proof log --------------------------------------------------------------------------------

def passing_verification():
    return {"status": "live", "checks": [{"check": name, "passed": True, "detail": "ok"} for name in CHECKS],
            "review_reasons": []}


def make_database(tmp_path, name="arith.sqlite3"):
    path = (tmp_path / name).as_posix()
    database = db.Database(f"sqlite:///{quote(path, safe='/:')}", facts_salt=SALT)
    database.init_db()
    return database


def store(database, rule, scheme_id="bank-loan", text="Loans up to 10 per cent of capital funds.",
          verification=None, approve=True):
    env = envelope(rule, scheme_id=scheme_id, text=text)
    database.save_scheme(scheme_id=scheme_id, name=scheme_id, version=1, source_text=text,
                         source_hash=env["source_hash"], envelope=env,
                         verification=verification or passing_verification(), status="live", channel="fixture",
                         compiled_at=datetime.now(UTC).isoformat(), source_use="compile_now")
    if approve:
        database.decide(scheme_id, 1, reviewer="Officer K. Iyer (synthetic)", decision="approved")
    return env


def test_hash_prefix_separates_profiles_and_old_forms():
    facts = {"loan_amount_requested": 5}
    plain = db.hash_evaluation_input(facts, None, SALT)
    with_bank = db.hash_evaluation_input(facts, None, SALT, PROFILE)
    other = db.hash_evaluation_input(facts, None, SALT, {**PROFILE, "facts": {BANK: CAPITAL + 1}})
    assert len({plain, with_bank, other}) == 3
    assert plain == db.hash_facts(facts, SALT)


def test_api_evaluate_echoes_the_profile_stores_bank_as_of_and_replays(tmp_path):
    database = make_database(tmp_path)
    store(database, LOAN_RULE)
    with TestClient(api.create_app(database=database)) as client:
        body = {"scheme_id": "bank-loan", "facts": {"loan_amount_requested": 1_000_001},
                "evaluation_date": DATE, "bank_profile": PROFILE}
        response = client.post("/evaluate", json=body)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["verdict"] == "not_eligible" and result["bank_profile"] == PROFILE
        assert result["decided_by"][0]["threshold"] == "1000000"

        missing = client.post("/evaluate", json={**body, "bank_profile": None}).json()
        assert (missing["verdict"], missing["bank_profile_missing"]) == ("insufficient_data", [BANK])
        assert "bank_profile" not in missing
        stale = client.post("/evaluate", json={**body, "bank_profile": {**PROFILE, "as_of": "2020-01-01"}}).json()
        assert stale["verdict"] == "insufficient_data" and stale["info"][0].startswith(f"{BANK}: bank profile is")
        bad = client.post("/evaluate", json={**body, "bank_profile": {"facts": {}}})
        assert bad.status_code == 422 and "bank_profile" in bad.json()["error"]

        first, second, third = database.list_evaluations()
        assert (first["bank_as_of"], second["bank_as_of"], third["bank_as_of"]) == (DATE, None, "2020-01-01")
        assert client.get("/proof/verify").json()["intact"] is True

        replay = client.post(f"/evaluations/{first['id']}/replay",
                             json={"facts": body["facts"], "bank_profile": PROFILE}).json()
        assert replay["identical"] is True and replay["replayed"]["verdict"] == "not_eligible"
        for wrong in (None, {**PROFILE, "facts": {BANK: CAPITAL * 2}}):
            refused = client.post(f"/evaluations/{first['id']}/replay",
                                  json={"facts": body["facts"], "bank_profile": wrong})
            assert refused.status_code == 409
        assert client.post(f"/evaluations/{second['id']}/replay",
                           json={"facts": body["facts"]}).json()["identical"] is True

        advice = client.post("/path-to-eligible", json=body).json()
        assert advice["blockers"][0]["threshold"] == "1000000" and advice["bank_profile"] == PROFILE


def test_proof_entry_covers_bank_as_of_and_tampering_breaks_the_chain(tmp_path):
    database = make_database(tmp_path)
    env = store(database, LOAN_RULE)
    result = evaluate({"loan_amount_requested": 5}, env, DATE, {BANK: CAPITAL})
    number = database.save_evaluation("bank-loan", 1, DATE, {"loan_amount_requested": 5}, result,
                                      bank_profile=PROFILE)
    assert database.verify_chain()["intact"]
    with sqlite3.connect(database._path) as connection:
        connection.execute("UPDATE evaluations SET bank_as_of = '2026-01-01' WHERE id = ?", (number,))
    assert database.verify_chain()["first_break"] == {"seq": 1, "reason": "hash_mismatch"}


def test_init_db_adds_bank_as_of_to_an_older_database_and_old_entries_still_verify(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.row_factory = sqlite3.Row
        for statement in db._SCHEMA:
            connection.execute(db._LEGACY_EVALUATIONS_SQL if statement == db._EVALUATIONS_SQL else statement)
        env = envelope(LOAN_RULE, scheme_id="bank-loan")
        connection.execute(
            "INSERT INTO schemes VALUES (?, ?, 1, ?, ?, ?, ?, 'live', 'fixture', ?)",
            ("bank-loan", "bank-loan", "text", env["source_hash"], json.dumps(env),
             json.dumps(passing_verification()), "2026-01-01T00:00:00+00:00"))
        cursor = connection.execute(
            """INSERT INTO evaluations (scheme_id, version, evaluation_date, facts_hash, verdict, decided_by,
                                        missing, created_at) VALUES ('bank-loan', 1, ?, ?, 'insufficient_data',
                                        '[]', '[]', '2026-01-01T00:00:00+00:00')""", (DATE, "a" * 64))
        db._append_proof_entry(connection, cursor.lastrowid, "2026-01-01T00:00:00+00:00")
    database = db.Database(f"sqlite:///{quote(path.as_posix(), safe='/:')}", facts_salt=SALT)
    with pytest.raises(db.DatabaseError):
        database.list_evaluations()  # the old schema is refused until init_db migrates it
    database.init_db()
    assert [row["bank_as_of"] for row in database.list_evaluations()] == [None]
    assert database.verify_chain()["intact"] is True
    database.init_db()  # idempotent


# ---- "respectively" lists and the "not be higher than" cue: general, not RBI-12 -----------------

@pytest.mark.parametrize(("wording", "cue"), [
    ("shall not be higher than", "lte"), ("not higher than", "lte"),
    ("shall not be more than", "lte"), ("not more than", "lte"),
    ("shall not be less than", "gte"), ("not less than", "gte"),
])
def test_negated_bound_wording_reads_as_the_bound(wording, cue):
    from dishari.verify_backup import _cues, _normalise

    sentence = f"The exposure {wording} 15 per cent of its capital funds."
    assert _cues(_normalise(sentence)) == [(Decimal(15), cue)]
    # The boundary probes take the "not" as the bound's, so the plain op is the expected form.
    rule = {"all": [leaf("group_total_sanctioned_inr", cue, mul(0.15), sentence)]}
    assert check_boundary(envelope(rule, text=sentence), sentence)["passed"]


def test_one_wording_governs_every_number_of_a_respectively_list_and_only_then():
    from dishari.verify_backup import _cues, _normalise

    listed = "Loans shall not be higher than 3 lakh and 15 lakh for a single or group obligor respectively."
    assert _cues(_normalise(listed)) == [(Decimal(300000), "lte"), (Decimal(1500000), "lte")]
    unlisted = listed.replace(" respectively", "")
    assert _cues(_normalise(unlisted)) == [(Decimal(300000), "lte"), (Decimal(1500000), None)]
    assert _cues(_normalise("Income not higher than 2 lakh."))[0][1] == "lte"


@pytest.mark.parametrize("sentence", [
    "Exposure to a single or group obligor shall not be higher than 3 lakh and 15 lakh respectively.",
    "Exposure shall not be higher than 3 lakh and 15 lakh for single obligor and group obligor respectively.",
])
def test_respectively_pairs_the_kth_number_with_the_kth_item(sentence):
    right = {"all": [leaf("farmer_total_sanctioned_inr", "lte", 300000, sentence),
                     leaf("group_total_sanctioned_inr", "lte", 1500000, sentence)]}
    result = verify(envelope(right, text=sentence), sentence)
    assert (result["status"], result["review_reasons"]) == ("live", [])
    swapped = {"all": [leaf("farmer_total_sanctioned_inr", "lte", 1500000, sentence),
                       leaf("group_total_sanctioned_inr", "lte", 300000, sentence)]}
    reasons = verify(envelope(swapped, text=sentence), sentence)["review_reasons"]
    assert [reason.split(":")[0] for reason in reasons] == ["respectively_mismatch"] * 2


def test_para_10_swapped_shares_are_caught_by_the_pairing():
    swapped = {"all": [leaf("farmer_total_sanctioned_inr", "lte", mul(0.15), SINGLE),
                       leaf("group_total_sanctioned_inr", "lte", mul(0.1), GROUP)]}
    reasons = verify(envelope(swapped), FIXTURE)["review_reasons"]
    assert reasons == [
        "respectively_mismatch: farmer_total_sanctioned_inr lte 15: in the 'respectively' list 15 goes with "
        "'group obligor', but the field is named by 'single obligor'",
        "respectively_mismatch: group_total_sanctioned_inr lte 10: in the 'respectively' list 10 goes with "
        "'single obligor', but the field is named by 'group obligor'"]


def test_a_respectively_list_whose_items_do_not_name_the_field_goes_to_an_officer():
    sentence = "Loans to new and existing enterprises shall not be higher than 10 lakh and 25 lakh respectively."
    rule = {"all": [leaf("loan_amount_requested", "lte", 1000000, sentence)]}
    reasons = verify(envelope(rule, text=sentence), sentence)["review_reasons"]
    assert [reason.split(":")[0] for reason in reasons] == ["respectively_unconfirmed"]


# ---- end to end: real RBI-12 para 10 over the loan book ---------------------------------------

_spec = importlib.util.spec_from_file_location("make_loan_book", ROOT / "scripts" / "make_loan_book.py")
make_loan_book = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(make_loan_book)


@pytest.fixture(scope="module")
def book_client(tmp_path_factory):
    database = make_database(tmp_path_factory.mktemp("rbi12"))
    proposed = database.propose_extension({**make_loan_book.EKYC_PROPOSAL, "proposed_by": "Officer P. Rao (synthetic)"})
    database.decide_extension(proposed["seq"], reviewer="Officer K. Iyer (synthetic)", decision="approved")
    verification = verify(envelope(PARA_10), SECTION)
    assert verification["status"] == "live"
    store(database, PARA_10, scheme_id="rbi-12-a1", text=SECTION, verification=verification)
    with TestClient(api.create_app(database=database)) as client:
        yield client


BOOK = (ROOT / "data" / "loan_book" / "kcc_book.csv").read_text(encoding="utf-8")
BANK_FILE = json.loads((ROOT / "data" / "loan_book" / "bank_profile.json").read_text(encoding="utf-8"))
QUERY = {"scheme_a": "rbi-12-a1", "version_a": 1, "evaluation_date": BANK_FILE["evaluation_date"]}


def p8_accounts():
    flags = csv.DictReader(io.StringIO((ROOT / "data" / "loan_book" / "expected_flags.csv").read_text("utf-8")))
    return sorted(flag["account_id"] for flag in flags if flag["case_id"] == "P8")


def test_p8_is_exactly_the_six_accounts_over_the_group_limit(book_client):
    assert BANK_FILE["bank_profile"]["facts"] == {BANK: 10_000_000}  # Rs 1 crore -> limit Rs 15,00,000
    response = book_client.post("/batch", params=QUERY, json={"book": BOOK, "bank_profile": BANK_FILE["bank_profile"]})
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(p8_accounts()) == 6
    assert [row["account_id"] for row in body["rows"]] == p8_accounts()
    for row in body["rows"]:
        (decision,) = row["decided_by_a"]
        assert row["verdict_a"] == "not_eligible" and row["missing"] == []
        assert (decision["field"], decision["fact"], decision["threshold"]) == (
            "group_total_sanctioned_inr", 1_680_000, "1500000")
        assert "negated" not in decision
        assert decision["source"] == GROUP
    total = body["summary"]["total"]
    assert body["summary"]["verdicts"] == {"eligible": total - 6, "not_eligible": 6, "insufficient_data": 0}
    assert body["bank_profile"] == BANK_FILE["bank_profile"] and body["bank_profile_notes"] == []
    assert [warning.split(" is summed")[0] for warning in body["warnings"]] == [
        "Partial book: the total sanctioned to this farmer across accounts",
        "Partial book: the total sanctioned to this borrower group"]


def test_book_without_a_profile_flags_every_account_as_needing_the_bank_fact(book_client):
    body = book_client.post("/batch", params=QUERY, json={"book": BOOK}).json()
    assert body["summary"]["verdicts"]["insufficient_data"] == body["summary"]["total"]
    assert {tuple(row["bank_profile_missing"]) for row in body["rows"]} == {(BANK,)}
    assert "bank_profile" not in body


def test_book_with_a_stale_profile_decides_nothing_and_says_why(book_client):
    stale = {**BANK_FILE["bank_profile"], "as_of": "2024-12-29"}
    body = book_client.post("/batch", params=QUERY, json={"book": BOOK, "bank_profile": stale}).json()
    assert body["summary"]["verdicts"]["insufficient_data"] == body["summary"]["total"]
    assert body["bank_profile_notes"] == [
        "capital_funds_inr: bank profile is 457 days old; needs as_of within 456 days of the evaluation date."]


def test_book_csv_carries_the_profile_and_warnings_in_headers(book_client):
    response = book_client.post("/batch", params={**QUERY, "format": "csv"},
                                json={"book": BOOK, "bank_profile": BANK_FILE["bank_profile"]})
    assert response.status_code == 200
    lines = list(csv.DictReader(io.StringIO(response.text)))
    assert [line["account_id"] for line in lines] == p8_accounts()
    assert json.loads(response.headers["X-Dishari-Bank-Profile"])["bank_profile"] == BANK_FILE["bank_profile"]
    assert len(json.loads(response.headers["X-Dishari-Warnings"])) == 2


def test_a_bad_profile_in_a_batch_is_422(book_client):
    response = book_client.post("/batch", params=QUERY, json={"book": BOOK, "bank_profile": {"as_of": DATE}})
    assert response.status_code == 422 and "bank_profile" in response.json()["error"]


def test_dmn_export_of_the_para_10_rule_is_refused(book_client):
    response = book_client.get("/schemes/rbi-12-a1/1/dmn")
    assert response.status_code == 422
    assert any("bank profile fact" in reason for reason in response.json()["reasons"])


def test_book_copy_is_not_mutated():
    profile = copy.deepcopy(BANK_FILE["bank_profile"])
    check_bank_profile(profile, reg(), DATE)
    assert profile == BANK_FILE["bank_profile"]
