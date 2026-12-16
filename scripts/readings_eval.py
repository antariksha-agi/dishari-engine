"""Two readings of every compile_now circular: how often do two models agree?

For each compile_now row of sources/index.csv, compile the eligibility text twice, with the
current model (dishari.compiler.MODEL) and a second model, using the same prompt, then run the
production verifier (dishari.advisories.verify) on each reading and compare them with
dishari.canonical (strict canonical equality).

    python scripts/readings_eval.py                                   # second model llama-3.3-70b-versatile
    python scripts/readings_eval.py --second-model qwen/qwen3-32b
    python scripts/readings_eval.py --only FIN-04 WEL-07              # just these source_ids

Calls the live Groq API (GROQ_API_KEY from the environment or .env, read by dishari.compiler).
Writes results/readings_eval.csv, one row per source, written as it goes, and each reading's
envelope to results/readings_eval/<source_id>.<a|b>.json so disagreements can be read by hand.

Columns: agreed is blank unless both readings compiled. both_live means both passed the verifier.
added/removed/changed/dates count compare.rule_diff entries; diff_fields names their fields.
structure_differs: the readings disagree but rule_diff lists nothing (all vs any, grouping).
"""

import argparse
import csv
import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dishari import compiler  # noqa: E402
from dishari.advisories import verify  # noqa: E402
from dishari.canonical import compare_readings  # noqa: E402

SECOND_MODEL = "llama-3.3-70b-versatile"
OUT = ROOT / "results" / "readings_eval.csv"
COLUMNS = [
    "source_id", "scheme", "model_a", "model_b", "compiled_a", "compiled_b", "status_a", "status_b",
    "both_live", "agreed", "structure_differs", "added", "removed", "changed", "dates", "diff_fields",
    "review_reasons_a", "review_reasons_b", "error_a", "error_b",
    "tokens_a_prompt", "tokens_a_completion", "tokens_b_prompt", "tokens_b_completion",
]


def read(row, text, chunk, model):
    """One reading: (envelope or None, verification or None, usage, error or "")."""
    try:
        parsed, usage = compiler.ask_llm(chunk, row["title"], model=model)
    except compiler.CompileError as exc:
        return None, None, exc.usage, f"compile: {exc}"
    envelope = compiler.build_envelope(row, text, parsed, model=model)
    try:
        verification = verify(envelope, text)
    except Exception as exc:  # report and continue: one bad reading must not stop the run
        return envelope, None, usage, f"verify: {type(exc).__name__}: {exc}"
    return envelope, verification, usage, ""


def diff_fields(diff):
    fields = {str(item["field"]) for key in ("added", "removed", "changed") for item in diff[key]}
    fields |= {f"envelope.{item['key']}" for item in diff["dates"]}
    return " ".join(sorted(fields))


def evaluate_row(row, model_a, model_b, envelope_dir):
    result = {"source_id": row["source_id"], "scheme": row["scheme_key"], "model_a": model_a, "model_b": model_b}
    text = compiler.load_text(compiler.text_id(row))
    chunk = compiler.find_eligibility(text)
    if chunk is None:
        error = "no eligibility section found"
        return {**result, "compiled_a": "no", "compiled_b": "no", "error_a": error, "error_b": error}

    readings = {}
    for side, model in (("a", model_a), ("b", model_b)):
        envelope, verification, usage, error = read(row, text, chunk, model)
        readings[side] = envelope
        result[f"compiled_{side}"] = "yes" if envelope is not None else "no"
        result[f"status_{side}"] = verification["status"] if verification else ""
        result[f"review_reasons_{side}"] = "; ".join(verification["review_reasons"]) if verification else ""
        result[f"error_{side}"] = error
        result[f"tokens_{side}_prompt"] = usage.get("prompt", "")
        result[f"tokens_{side}_completion"] = usage.get("completion", "")
        if envelope is not None:
            envelope_dir.mkdir(parents=True, exist_ok=True)
            compiler.save_rule(envelope, envelope_dir / f"{row['source_id']}.{side}.json")

    result["both_live"] = "yes" if result["status_a"] == result["status_b"] == "live" else "no"
    if readings["a"] is not None and readings["b"] is not None:
        compared = compare_readings(readings["a"], readings["b"])
        diff = compared["rule_diff"]
        result.update({
            "agreed": "yes" if compared["agreed"] else "no",
            "structure_differs": "yes" if compared["structure_differs"] else "no",
            **{key: len(diff[key]) for key in ("added", "removed", "changed", "dates")},
            "diff_fields": diff_fields(diff),
        })
    return result


def select_rows(only):
    rows = compiler.load_index_rows()
    if not only:
        return [row for row in rows if row["use"] == "compile_now"]
    by_id = {row["source_id"]: row for row in rows}
    unknown = [source_id for source_id in only if source_id not in by_id]
    if unknown:
        raise SystemExit(f"Unknown source_id(s): {', '.join(unknown)}")
    return [by_id[source_id] for source_id in only]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--second-model", default=SECOND_MODEL, help=f"default {SECOND_MODEL}")
    parser.add_argument("--first-model", default=compiler.MODEL, help=f"default {compiler.MODEL}")
    parser.add_argument("--only", nargs="+", metavar="SOURCE_ID", help="only these source_ids")
    parser.add_argument("--out", type=Path, default=OUT, help=f"CSV path, default {OUT.relative_to(ROOT)}")
    args = parser.parse_args(argv)

    rows = select_rows(args.only)
    envelope_dir = args.out.with_suffix("")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    counts = {"rows": 0, "both_compiled": 0, "both_live": 0, "agreed": 0, "agreed_both_live": 0}
    with open(args.out, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        writer.writeheader()
        for number, row in enumerate(rows, 1):
            print(f"[{number}/{len(rows)}] {row['source_id']} ({row['title'][:60]})")
            try:
                result = evaluate_row(row, args.first_model, args.second_model, envelope_dir)
            except Exception as exc:  # e.g. a missing text file: record it, keep going
                traceback.print_exc()
                message = f"{type(exc).__name__}: {exc}"
                result = {"source_id": row["source_id"], "scheme": row["scheme_key"], "model_a": args.first_model,
                          "model_b": args.second_model, "error_a": message, "error_b": message}
            writer.writerow(result)
            handle.flush()
            counts["rows"] += 1
            counts["both_compiled"] += result.get("compiled_a") == result.get("compiled_b") == "yes"
            counts["both_live"] += result.get("both_live") == "yes"
            counts["agreed"] += result.get("agreed") == "yes"
            counts["agreed_both_live"] += result.get("agreed") == "yes" and result.get("both_live") == "yes"
            print(f"  a={result.get('status_a') or result.get('error_a')}  b={result.get('status_b') or result.get('error_b')}"
                  f"  agreed={result.get('agreed', '')}")

    print("\n" + json.dumps(counts))
    print(f"Wrote {args.out}")
    return counts


if __name__ == "__main__":
    main()
