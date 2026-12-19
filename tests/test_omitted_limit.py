"""omitted_limit: a rupee limit the source states that no part of the rule uses."""

import copy
import importlib.util
from pathlib import Path

import pytest

from dishari.advisories import verify
from dishari.omitted_limit import check_omitted_limits

ROOT = Path(__file__).resolve().parents[1]
RBI11 = (ROOT / "sources" / "text" / "RBI-11.txt").read_text(encoding="utf-8")
RBI12 = (ROOT / "sources" / "text" / "RBI-12-A1.txt").read_text(encoding="utf-8")
PER_FARMER = ("A farmer shall be eligible to receive MISS benefit through multiple KCC subject to an overall limit "
              "of \u20b93 lakh per farmer across all such accounts.")
CATEGORY = "Eligibility: only residents of the state may apply."

_spec = importlib.util.spec_from_file_location("demo_flow_rules", ROOT / "scripts" / "demo_flow.py")
demo_flow = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(demo_flow)


def amounts(rule, text, **envelope):
    return [item["amount"] for item in check_omitted_limits({"rule": rule, **envelope}, text)["detail"]]


def leaf(value, source=PER_FARMER, op="lte", field="loan_amount_requested"):
    return {"field": field, "op": op, "value": value, "source": source}


OTHER = {"field": "state", "op": "eq", "value": "Gujarat", "source": CATEGORY}


def test_the_real_rbi_11_draft_that_passed_every_check_is_now_held_back():
    """gpt-oss-120b, 19 December 2026: the whole draft was the e-KYC condition (on a registered field here)."""
    draft = {"rule": {"field": "state", "op": "is_true", "source": demo_flow.EKYC},
             "compiled_with": {"model": "openai/gpt-oss-120b", "prompt_version": "p6"}}
    result = verify(draft, RBI11)
    reasons = [reason for reason in result["review_reasons"] if reason.startswith("omitted_limit: ")]
    assert result["status"] == "quarantined"
    assert len(reasons) == 2
    assert "Rs 3,00,000" in reasons[0] and "Rs 2,00,000" in reasons[1]


@pytest.mark.parametrize("wording, amount", [
    ("a limit of \u20b93 lakh", 300000), ("a sub-limit of Rs. 2,00,000", 200000), ("loans up to \u20b9 25 lakh", 2500000),
    ("loans upto Rs 1 lakh", 100000), ("income not exceeding Rs 6 lakh", 600000),
    ("income shall not exceed INR 50,000", 50000), ("a maximum of 2 crore", 20000000),
    ("a loan of up to \u20b925 (Twenty Five) lakh", 2500000), ("cost not more than Rs 12,500.50", 12500.5),
])
def test_limit_wording_before_an_amount_is_read(wording, amount):
    assert amounts(OTHER, f"Eligibility: the applicant may have {wording} in all.") == [amount]


@pytest.mark.parametrize("sentence", [
    "The applicant must be up to 40 years of age.",          # not money
    "A subsidy of Rs 12,000 is paid.",                       # money, but not a limit
    "Exposure shall not be higher than 15 per cent.",        # a percentage
    "Income must be at least Rs 10,000.",                    # a floor: out of scope, stated in the module
    "The limit is reviewed each year. A fee of Rs 500 applies.",  # wording in another sentence
])
def test_other_numbers_are_left_alone(sentence):
    assert amounts(OTHER, f"Eligibility: {sentence}") == []


def test_an_amount_used_anywhere_in_the_rule_is_not_reported():
    text = f"Eligibility: {PER_FARMER}"
    assert amounts(OTHER, text) == [300000]
    assert amounts(leaf(300000), text) == []
    assert amounts({"any": [OTHER, {"not": leaf(300000, op="gt")}]}, text) == []
    assert amounts(leaf([0, 300000], op="between"), text) == []
    assert amounts(leaf(25000), text, conversions=[{"from": 300000, "to": 25000}]) == []


def test_a_note_left_to_an_officer_counts_as_used():
    text = f"Eligibility: {PER_FARMER}"
    assert amounts({"all": [OTHER, {"needs_human_review": "the overall cap", "source": PER_FARMER}]}, text) == []
    assert amounts({"all": [OTHER, {"discretion": "the \u20b93 lakh cap", "source": CATEGORY}]}, text) == []


def test_each_amount_is_reported_once():
    assert amounts(OTHER, f"Eligibility: {PER_FARMER} {PER_FARMER}") == [300000]


def test_an_officer_revision_shows_the_finding_but_is_not_held_back():
    rule = demo_flow.RBI_12_A1_RULE
    officer = {"rule": rule, "compiled_with": {"author": "Officer A", "method": "officer"}}
    result = verify(officer, RBI12)
    note = next(item for item in result["advisories"] if item["check"] == "omitted_limit")
    assert not note["passed"] and [item["amount"] for item in note["detail"]] == [2500000]
    assert result["status"] == "live" and result["review_reasons"] == []
    model = {**copy.deepcopy(officer), "compiled_with": {"model": "m", "prompt_version": "p"}}
    assert verify(model, RBI12)["status"] == "quarantined"


def test_the_officer_rule_for_rbi_11_uses_every_limit():
    assert amounts(demo_flow.RBI_11_RULE, RBI11) == []
