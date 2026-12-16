"""Score suggest_mapping() on synthetic bank layouts against hand-written truth.

    python scripts/mapping_eval.py            # held-out pair -> results/mapping_eval.csv
    python scripts/mapping_eval.py --build    # build pair, printed only (used for tuning)

Layouts live in tests/fixtures/layouts/<name>.csv with <name>.truth.json ({bank column: field|null}).
The registry is the live one plus tests/fixtures/layouts/loan_fields.json (sanctioned limit, drawing
power, outstanding, person key, land parcel), which the live registry does not have yet.

top1_ok   truth is a field: the column is not unmapped and its first candidate is the truth;
          truth is null: the column is unmapped.
top3_ok   truth is a field: it is among the listed candidates (whatever the status);
          truth is null: the column is unmapped.
confident_wrong  status confident and the first candidate is not the truth.
"""

import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dishari import registry as registry_module  # noqa: E402
from dishari.mapping import load_keywords, read_sample, suggest_mapping  # noqa: E402

LAYOUTS = ROOT / "tests" / "fixtures" / "layouts"
BUILD = ["cbs_style", "coop_excel"]
HELDOUT = ["heldout_rrb_legacy", "heldout_nbfc_portal"]
OUT = ROOT / "results" / "mapping_eval.csv"
FIELDS = ["kind", "layout", "column", "truth", "top1", "top3", "status", "top1_ok", "top3_ok",
          "confident_wrong", "columns", "top1_accuracy", "top3_accuracy", "ambiguous_rate", "confident_wrong_count"]


def eval_registry() -> dict:
    registry = registry_module.load()
    registry["fields"].update(json.loads((LAYOUTS / "loan_fields.json").read_text(encoding="utf-8")))
    return registry


def score_layout(name: str, registry: dict, keywords: dict) -> list[dict]:
    header, rows = read_sample((LAYOUTS / f"{name}.csv").read_text(encoding="utf-8"))
    truth = json.loads((LAYOUTS / f"{name}.truth.json").read_text(encoding="utf-8"))
    result = suggest_mapping(header, rows, registry, keywords)
    out = []
    for entry in result["columns"]:
        expected = truth[entry["column"]]
        fields = [item["field"] for item in entry["candidates"]]
        top1 = fields[0] if fields and entry["status"] != "unmapped" else None
        if expected is None:
            top1_ok = top3_ok = entry["status"] == "unmapped"
        else:
            top1_ok, top3_ok = top1 == expected, expected in fields
        out.append({
            "kind": "column", "layout": name, "column": entry["column"], "truth": expected or "",
            "top1": top1 or "", "top3": "|".join(fields), "status": entry["status"],
            "top1_ok": int(top1_ok), "top3_ok": int(top3_ok),
            "confident_wrong": int(entry["status"] == "confident" and top1 != expected),
        })
    return out


def summary(layout: str, rows: list[dict]) -> dict:
    n = len(rows)
    return {
        "kind": "summary", "layout": layout, "columns": n,
        "top1_accuracy": f"{sum(r['top1_ok'] for r in rows) / n:.3f}",
        "top3_accuracy": f"{sum(r['top3_ok'] for r in rows) / n:.3f}",
        "ambiguous_rate": f"{sum(r['status'] == 'ambiguous' for r in rows) / n:.3f}",
        "confident_wrong_count": sum(r["confident_wrong"] for r in rows),
    }


def main() -> None:
    build = "--build" in sys.argv
    names = BUILD if build else HELDOUT
    registry, keywords = eval_registry(), load_keywords()
    rows, summaries = [], []
    for name in names:
        layout_rows = score_layout(name, registry, keywords)
        rows += layout_rows
        summaries.append(summary(name, layout_rows))
    summaries.append(summary("all", rows))
    if build:
        for row in rows:
            flag = "" if row["top1_ok"] else ("  <-- CONFIDENT WRONG" if row["confident_wrong"] else "  <-- miss")
            print(f"{row['layout']:12} {row['column']:28} {row['status']:10} {row['top1']:26} "
                  f"truth={row['truth']:24} top3={row['top3']}{flag}")
    else:
        with open(OUT, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(rows + summaries)
    for item in summaries:
        print(f"{item['layout']:22} columns={item['columns']} top1={item['top1_accuracy']} "
              f"top3={item['top3_accuracy']} ambiguous={item['ambiguous_rate']} "
              f"confident_wrong={item['confident_wrong_count']}")


if __name__ == "__main__":
    main()
