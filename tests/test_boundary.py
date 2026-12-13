import json
import random
import sys
from copy import deepcopy
from pathlib import Path

import pytest

from dishari.boundary import check_boundary

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import mutation_test as mt  # noqa: E402

SOURCE = (ROOT / "sources" / "text" / "FIN-04.txt").read_text(encoding="utf-8")
FIN04 = json.loads((ROOT / "rules" / "FIN-04.json").read_text(encoding="utf-8"))
AGE_SENTENCE = "The minimum age of joining APY is 18 years and maximum age is 40 years."
TAX_SENTENCE = ("Provided that from 1st October,2022, any citizen who is or has been an income-tax payer, "
                "is not eligible to join APY.")


def planted(name):
    return json.loads((ROOT / "tests" / "planted" / f"{name}.json").read_text(encoding="utf-8"))


def envelope(*leaves, reference_date=None):
    return {"rule": {"all": list(leaves)}, "reference_date": reference_date}


def test_correct_apy_rule_passes():
    result = check_boundary(FIN04, SOURCE)
    assert result["check"] == "boundary"
    assert result["passed"] is True
    assert result["detail"] == []
    assert result["probes"] == 8  # 17,18,19 and 39,40,41 on age; trigger + non-trigger on income tax
    assert result["undetermined"] == []


def test_lte_40_mutated_to_lt_40_fails_at_probe_40_naming_the_sentence():
    result = check_boundary(planted("C2_direction"), SOURCE)
    assert result["passed"] is False
    assert result["detail"] == [{
        "kind": "bound", "leaf": "rule.all[3]: age lt 40", "probe": 40, "facts": {"dob": "1985-01-01"},
        "expected": "eligible", "actual": "not_eligible", "wording": "lte", "source": AGE_SENTENCE,
    }]


def test_between_upper_edge_mutated_by_the_mutant_generator_is_caught():
    # The direction mutator flips lte<->lt on bound leaves; apply the same flip to a split age range.
    rule = deepcopy(FIN04)
    rule["rule"]["all"][2] = {"field": "age", "op": "lte", "value": 40, "source": AGE_SENTENCE}
    assert check_boundary(rule, SOURCE)["passed"]
    mutant, change = mt.mutate_direction(rule["rule"], random.Random(0))
    assert "age lte 40 -> age lt 40" in change
    result = check_boundary(dict(rule, rule=mutant), SOURCE)
    assert [d["probe"] for d in result["detail"]] == [40]


def test_inverted_exclusion_fails_polarity_and_trigger():
    result = check_boundary(planted("C6_inverted"), SOURCE)
    assert result["passed"] is False
    kinds = {(d["kind"], d["probe"]): d for d in result["detail"]}
    assert set(kinds) == {("polarity", "structure"), ("exclusion", "trigger"), ("exclusion", "non-trigger")}
    trigger = kinds["exclusion", "trigger"]
    assert trigger["facts"] == {"income_tax_payer_ever": True}
    assert (trigger["expected"], trigger["actual"]) == ("not_eligible", "eligible")
    assert all(d["source"] == TAX_SENTENCE for d in result["detail"])


def test_invert_mutant_from_generator_is_caught():
    mutant, change = mt.mutate_invert(FIN04["rule"], random.Random(0))
    assert "removed not around income_tax_payer_ever is_true" in change
    assert not check_boundary(dict(FIN04, rule=mutant), SOURCE)["passed"]


@pytest.mark.parametrize("words", ["shall not be eligible", "are excluded", "except"])
def test_polarity_requires_not_for_exclusion_wording(words):
    leaf = {"field": "bpl", "op": "is_true", "source": f"Persons below poverty line {words} here."}
    bare = check_boundary(envelope(leaf), "")
    assert ("polarity", "structure") in {(d["kind"], d["probe"]) for d in bare["detail"]}
    assert check_boundary(envelope({"not": leaf}), "")["passed"]


def test_no_direction_word_is_undetermined_not_failed():
    # Held-out FIN-07: "attained the age of sixty years" says nothing about whether 60 itself qualifies.
    rule = json.loads((ROOT / "rules" / "FIN-07.json").read_text(encoding="utf-8"))
    text = (ROOT / "sources" / "text" / "FIN-07.txt").read_text(encoding="utf-8")
    result = check_boundary(rule, text)
    assert result["passed"] is True
    assert result["undetermined"] == [{
        "leaf": "rule.all[0].any[0]: age gte 60", "bound": 60,
        "reason": "no direction word next to this number in the leaf's sentence",
        "source": "who has attained the age of sixty years on the date of opening of the account;",
    }]


def test_negated_leaf_without_exclusion_wording_is_undetermined():
    leaf = {"field": "bpl", "op": "is_true", "source": "Applicant belongs to a BPL family."}
    result = check_boundary(envelope({"not": leaf}), "")
    assert result["passed"] is True
    assert [u["reason"] for u in result["undetermined"]] == [
        "negated, but its sentence has no exclusion wording"]


def test_exclusion_sentence_flips_bound_expectation():
    sentence = "Persons more than 60 years of age are not eligible."
    leaf = {"field": "age", "op": "gt", "value": 60, "source": sentence}
    assert check_boundary(envelope({"not": leaf}), "")["passed"]
    flipped = check_boundary(envelope({"not": dict(leaf, op="gte")}), "")
    assert [d["probe"] for d in flipped["detail"]] == [60]


def test_age_probes_use_reference_date():
    leaf = {"field": "age", "op": "lte", "value": 40, "source": AGE_SENTENCE}
    result = check_boundary(envelope(dict(leaf, op="lt"), reference_date="2024-02-29"), "")
    assert result["reference_date"] == "2024-02-29"
    assert result["detail"][0]["facts"] == {"dob": "1984-02-29"}


def test_output_identical_across_two_runs():
    for rule in (FIN04, planted("C2_direction"), planted("C6_inverted")):
        first = check_boundary(rule, SOURCE)
        assert json.dumps(first, sort_keys=True) == json.dumps(check_boundary(rule, SOURCE), sort_keys=True)


def test_genuine_rules_raise_no_false_alarms():
    failures = {rule_id: check_boundary(env, text)["detail"] for rule_id, env, text in mt.load_rules()}
    assert {rule_id: d for rule_id, d in failures.items() if d} == {}
