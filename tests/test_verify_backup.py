import json
from copy import deepcopy
from pathlib import Path

import pytest

from dishari import db
from dishari.verify_backup import CHECK_ORDER, verify


ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "sources" / "text" / "FIN-04.txt").read_text(encoding="utf-8")
FIN04 = json.loads((ROOT / "rules" / "FIN-04.json").read_text(encoding="utf-8"))
PLANTED = {
    "C1_threshold": "number_grounding",
    "C2_direction": "direction",
    "C3_coverage": "coverage",
    "C4_schema": "schema",
    "C5_sanity": "structural_sanity",
}


def failed(verification):
    return [check["check"] for check in verification["checks"] if not check["passed"]]


def envelope(*leaves):
    return {"rule": {"all": list(leaves)}}


def test_fin04_is_live_and_accepted_by_db():
    result = verify(FIN04, SOURCE)
    assert result["status"] == "live"
    assert result["review_reasons"] == []
    assert [c["check"] for c in result["checks"]] == list(CHECK_ORDER)
    assert set(CHECK_ORDER) == db._CHECKS
    assert all(isinstance(c["detail"], str) and c["detail"] for c in result["checks"])
    assert db._pass_checks(result)


@pytest.mark.parametrize("name, check", PLANTED.items())
def test_each_planted_error_fails_exactly_its_check(name, check):
    rule = json.loads((ROOT / "tests" / "planted" / f"{name}.json").read_text(encoding="utf-8"))
    result = verify(rule, SOURCE)
    assert failed(result) == [check]
    assert result["status"] == "quarantined"
    assert result["review_reasons"] == [check]
    assert not db._pass_checks(result)


def test_whitespace_in_source_is_collapsed():
    squashed = "  ".join(SOURCE.split())
    assert verify(FIN04, squashed.replace(" ", "\n  "))["status"] == "live"


def test_needs_human_review_quarantines_even_when_checks_pass():
    rule = deepcopy(FIN04)
    rule["rule"]["all"].append({"needs_human_review": "No field for bank type.", "source": "x"})
    result = verify(rule, SOURCE)
    assert failed(result) == []
    assert result["status"] == "quarantined"
    assert result["review_reasons"] == ["needs_human_review: No field for bank type."]


def test_document_fields_are_registered():
    leaf = {"field": "issued_on.income_certificate", "op": "issued_within", "value": 6, "source": "s"}
    result = verify(envelope(leaf), "Issued within 6 months.")
    assert failed(result) == []


def test_number_grounding_ignores_digits_inside_other_numbers():
    leaf = {"field": "age", "op": "lte", "value": 45, "source": "Age up to 450."}
    assert failed(verify(envelope(leaf), "Age up to 450.")) == ["number_grounding"]


def test_number_grounding_accepts_indian_comma_grouping():
    leaf = {"field": "annual_family_income", "op": "lte", "value": 250000, "source": "s"}
    assert failed(verify(envelope(leaf), "Income up to Rs. 2,50,000 per year.")) == []


@pytest.mark.parametrize("op, ok", [("lte", True), ("lt", False), ("gte", False)])
def test_direction_requires_inclusive_maximum(op, ok):
    text = "The maximum age is 60 years."
    leaf = {"field": "age", "op": op, "value": 60, "source": text}
    assert failed(verify(envelope(leaf), text)) == ([] if ok else ["direction"])


def test_coverage_accepts_any_leaf_inside_not():
    text = "BPL families are not eligible."
    rule = {"rule": {"not": {"field": "bpl", "op": "is_true", "source": text}}}
    assert failed(verify(rule, text)) == []


@pytest.mark.parametrize("second, ok", [
    ({"op": "lte", "value": 17}, False),
    ({"op": "lt", "value": 18}, False),
    ({"op": "gt", "value": 40}, False),
    ({"op": "lte", "value": 18}, True),
    ({"op": "gte", "value": 30}, True),
])
def test_structural_sanity(second, ok):
    text = "Age 17 18 30 40."
    first = {"field": "age", "op": "between", "value": [18, 40], "source": text}
    result = verify(envelope(first, {"field": "age", "source": text, **second}), text)
    assert failed(result) == ([] if ok else ["structural_sanity"])


def test_structural_sanity_only_compares_within_one_all_list():
    text = "Age 17 18 40."
    rule = {"rule": {"any": [
        {"field": "age", "op": "between", "value": [18, 40], "source": text},
        {"field": "age", "op": "lte", "value": 17, "source": text},
    ]}}
    assert failed(verify(rule, text)) == []


def test_run_planted_script_output(capsys):
    import runpy

    runpy.run_path(str(ROOT / "scripts" / "run_planted.py"), run_name="__main__")
    assert capsys.readouterr().out.splitlines() == [
        "FIN-04: PASS",
        "C1_threshold: number_grounding",
        "C2_direction: direction",
        "C3_coverage: coverage",
        "C4_schema: schema",
        "C5_sanity: structural_sanity",
    ]
