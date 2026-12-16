"""scripts/readings_eval.py with a fake ask_llm: the CSV it writes, with no network and no .env."""

import csv
import importlib.util
from pathlib import Path

import pytest

from dishari import compiler

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "readings_eval.py"
SOURCE = "The subscriber should be between 18 and 40 years of age."


def load_script():
    spec = importlib.util.spec_from_file_location("readings_eval_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def reply(rule):
    return {"reference_date": None, "conversions": [], "rule": rule}


AGE = {"field": "age", "op": "between", "value": [18, 40], "source": SOURCE}
SAME_AGE = {"all": [{"field": "age", "op": "gte", "value": 18, "source": SOURCE},
                    {"field": "age", "op": "lt", "value": 41, "source": SOURCE}]}
OTHER_AGE = {"field": "age", "op": "between", "value": [18, 45], "source": SOURCE}


@pytest.fixture
def run(monkeypatch, tmp_path):
    script = load_script()
    calls = []

    def go(replies, only=("FIN-04",)):
        def fake_ask_llm(chunk, title, model=compiler.MODEL):
            calls.append(model)
            answer = replies[model]
            if isinstance(answer, Exception):
                raise answer
            return reply(answer), {"calls": 1, "prompt": 100, "cached": 0, "completion": 50}

        monkeypatch.setattr(compiler, "ask_llm", fake_ask_llm)
        out = tmp_path / "readings_eval.csv"
        counts = script.main(["--only", *only, "--out", str(out)])
        with open(out, encoding="utf-8", newline="") as handle:
            return list(csv.DictReader(handle)), counts, out

    go.calls = calls
    return go


def test_agreeing_readings(run):
    rows, counts, out = run({compiler.MODEL: AGE, "llama-3.3-70b-versatile": SAME_AGE})
    (row,) = rows
    assert run.calls == [compiler.MODEL, "llama-3.3-70b-versatile"]
    assert row["source_id"] == "FIN-04" and row["model_b"] == "llama-3.3-70b-versatile"
    assert row["compiled_a"] == row["compiled_b"] == "yes"
    assert row["status_a"] in ("live", "quarantined") and row["status_b"] in ("live", "quarantined")
    assert row["agreed"] == "yes" and row["structure_differs"] == "no"
    assert row["tokens_a_prompt"] == "100" and row["tokens_b_completion"] == "50"
    assert counts["rows"] == 1 and counts["agreed"] == 1
    envelope_dir = out.with_suffix("")
    assert (envelope_dir / "FIN-04.a.json").exists() and (envelope_dir / "FIN-04.b.json").exists()
    assert '"llama-3.3-70b-versatile"' in (envelope_dir / "FIN-04.b.json").read_text(encoding="utf-8")


def test_disagreeing_readings_name_the_field(run):
    rows, counts, _ = run({compiler.MODEL: AGE, "llama-3.3-70b-versatile": OTHER_AGE})
    assert rows[0]["agreed"] == "no" and rows[0]["changed"] == "1" and rows[0]["diff_fields"] == "age"
    assert counts["agreed"] == 0


def test_structure_difference(run):
    a = {"all": [AGE, {"field": "bpl", "op": "is_true", "source": SOURCE}]}
    b = {"any": [AGE, {"field": "bpl", "op": "is_true", "source": SOURCE}]}
    rows, _, _ = run({compiler.MODEL: a, "llama-3.3-70b-versatile": b})
    assert rows[0]["agreed"] == "no" and rows[0]["structure_differs"] == "yes" and rows[0]["diff_fields"] == ""


def test_failed_second_reading_is_recorded_and_not_compared(run):
    failure = compiler.CompileError("invalid JSON after 2 retries", {"calls": 3, "prompt": 9, "cached": 0, "completion": 9})
    rows, counts, _ = run({compiler.MODEL: AGE, "llama-3.3-70b-versatile": failure})
    row = rows[0]
    assert row["compiled_a"] == "yes" and row["compiled_b"] == "no"
    assert row["error_b"].startswith("compile: invalid JSON") and row["agreed"] == "" and row["both_live"] == "no"
    assert counts["both_compiled"] == 0


def test_second_model_argument(run, monkeypatch, tmp_path):
    script = load_script()
    seen = []
    monkeypatch.setattr(compiler, "ask_llm", lambda chunk, title, model=compiler.MODEL: (
        seen.append(model) or (reply(AGE), {"calls": 1, "prompt": 1, "cached": 0, "completion": 1})))
    script.main(["--only", "FIN-04", "--second-model", "qwen/qwen3-32b", "--out", str(tmp_path / "x.csv")])
    assert seen == [compiler.MODEL, "qwen/qwen3-32b"]


def test_default_rows_are_compile_now():
    script = load_script()
    rows = script.select_rows(None)
    assert rows and all(row["use"] == "compile_now" for row in rows)
    with pytest.raises(SystemExit):
        script.select_rows(["NOPE-99"])
