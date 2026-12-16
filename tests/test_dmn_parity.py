"""Parity of the exported DMN table with Dishari.

The live check against Camunda 7 in Docker runs only when RUN_DMN_PARITY=1 (see README). The
offline test runs the same applicants through the small cell interpreter in test_dmn.
"""

import importlib.util
import json
import os
from pathlib import Path

import pytest

from dishari.dmn import to_dmn
from test_dmn import load, run_table  # the fixed no-provenance fixture registry, not the live one

ROOT = Path(__file__).resolve().parents[1]


def load_script():
    spec = importlib.util.spec_from_file_location("dmn_parity", ROOT / "scripts" / "dmn_parity.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_parity_applicants_offline():
    parity = load_script()
    assert parity.load_registry() == load()  # the script uses the same fixed registry as these tests
    evaluate = parity.evaluate
    envelope = json.loads(parity.RULE_PATH.read_text(encoding="utf-8"))
    xml = to_dmn(envelope, parity.load_registry())
    _, inputs = parity.table_inputs(xml)
    found = parity.applicants(envelope)
    assert [kind for _, kind, _ in found].count("bound") == 6
    assert [kind for _, kind, _ in found].count("exclusion") == 2
    for name, _, facts in found:
        dishari = evaluate(facts, envelope, parity.EVALUATION_DATE)["verdict"]
        assert run_table(xml, parity.dmn_variables(facts, envelope, inputs)) == dishari, name
    assert evaluate(dict(parity.APPLICANTS["C"]), envelope, parity.EVALUATION_DATE)["verdict"] == "insufficient_data"


@pytest.mark.skipif(os.getenv("RUN_DMN_PARITY") != "1",
                    reason="live DMN parity: start Camunda 7 on localhost:8080 and set RUN_DMN_PARITY=1")
def test_parity_against_camunda():
    summary = load_script().main()
    assert summary["mismatches"] == 0
    assert summary["exact"] == summary["total"]
