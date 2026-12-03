"""Held-out check: the 8 rules compiled after verifier v3 was built.

Compares the verifier before v3 (main at fdc6a8a) with the current one on
FIN-07, WEL-07..11, GJ-04, GJ-05, which were compiled after v3 was designed
and never inspected while designing it. WEL-07..09 read the same NSAP text as
WEL-06 (a design-set document), so 5 of the 8 come from new documents.

    python scripts/heldout_eval.py

Writes results/heldout_v2_v3.csv (one row per genuine rule and per mutant).
caught   = a check fails that passed on the genuine rule (the repo's metric).
reported = a new failure message appears that the genuine rule did not have.
silent   = not caught, and no boundary_unconfirmed / unit_mismatch review reason
           names the mutated field: the error would reach a reviewer unmarked.
"""

import csv
import importlib.util
import json
import random
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import dishari  # noqa: E402,F401
import mutation_test as mt  # noqa: E402
from dishari.verify_backup import verify as verify_v3  # noqa: E402

BASELINE_REV = "fdc6a8a"  # main just before verifier v3
HELDOUT = ["FIN-07", "GJ-04", "GJ-05", "WEL-07", "WEL-08", "WEL-09", "WEL-10", "WEL-11"]
SEEDS = [2026, 42, 7]
OUT = ROOT / "results" / "heldout_v2_v3.csv"


def load_baseline():
    code = subprocess.run(["git", "show", f"{BASELINE_REV}:dishari/verify_backup.py"], cwd=ROOT,
                          check=True, capture_output=True).stdout
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "verify_backup_v2.py"
        path.write_bytes(code)
        spec = importlib.util.spec_from_file_location("dishari._verify_backup_v2", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return module.verify


def text_ids():
    with open(ROOT / "sources" / "index.csv", encoding="utf-8", newline="") as handle:
        return {row["source_id"]: (Path(row["file_name"]).stem if row.get("file_name") else row["source_id"])
                for row in csv.DictReader(handle)}


def load_rules():
    tid = text_ids()
    rules = []
    for rule_id in HELDOUT:
        envelope = json.loads((ROOT / "rules" / f"{rule_id}.json").read_text(encoding="utf-8"))
        source = (ROOT / "sources" / "text" / f"{tid.get(rule_id, rule_id)}.txt").read_text(encoding="utf-8")
        rules.append((rule_id, envelope, source))
    return rules


def failed(verification):
    return {c["check"] for c in verification["checks"] if not c["passed"]}


def details(verification):
    return {(c["check"], part) for c in verification["checks"] if not c["passed"]
            for part in c["detail"].split("; ")}


def main():
    verifiers = {"v2": load_baseline(), "current": verify_v3}
    rules = load_rules()
    rows = []

    print("=== Genuine held-out rules ===")
    genuine = {}
    for name, verify in verifiers.items():
        for rule_id, envelope, source in rules:
            v = verify(envelope, source)
            genuine[name, rule_id] = v
            extra = [r.split(":")[0] for r in v["review_reasons"] if r.startswith("quote_in_source")]
            rows.append({"kind": "genuine", "verifier": name, "seed": "", "rule_id": rule_id, "mutation_type": "",
                         "change": "", "status": v["status"], "failed_checks": ";".join(sorted(failed(v))),
                         "quote_flag": "yes" if extra else "", "caught": "", "reported": "", "silent": ""})
            print(f"{name}  {rule_id:<7} {v['status']:<12} failed: {','.join(sorted(failed(v))) or '-'}"
                  f"{'  + quote_in_source' if extra else ''}")

    print("\n=== Mutants (caught | reported) ===")
    for seed in SEEDS:
        rng = random.Random(seed)
        mutants = []
        for rule_id, envelope, source in rules:
            for mtype in mt.MUTATION_TYPES:
                result = mt.MUTATORS[mtype](envelope["rule"], rng)
                if result is not None:
                    mutants.append((rule_id, envelope, source, mtype, result[0], result[1]))
        for name, verify in verifiers.items():
            totals = {}
            for rule_id, envelope, source, mtype, mutant_rule, change in mutants:
                g = genuine[name, rule_id]
                v = verify(dict(envelope, rule=mutant_rule), source)
                caught = bool(failed(v) - failed(g))
                reported = bool(details(v) - details(g))
                field = change.split(":", 1)[1].split()[0] if ":" in change else ""
                flagged = any(r.startswith(("boundary_unconfirmed", "unit_mismatch"))
                              and f" {field} " in f" {r.split(':', 1)[1]} " for r in v["review_reasons"])
                silent = not caught and not flagged
                t = totals.setdefault(mtype, [0, 0, 0, 0])
                t[0] += 1; t[1] += caught; t[2] += reported; t[3] += silent
                rows.append({"kind": "mutant", "verifier": name, "seed": seed, "rule_id": rule_id,
                             "mutation_type": mtype, "change": change, "status": v["status"],
                             "failed_checks": ";".join(sorted(failed(v))), "quote_flag": "",
                             "caught": "yes" if caught else "no", "reported": "yes" if reported else "no",
                             "silent": "yes" if silent else "no"})
            n = sum(t[0] for t in totals.values())
            c = sum(t[1] for t in totals.values())
            r = sum(t[2] for t in totals.values())
            q = sum(t[3] for t in totals.values())
            by = "  ".join(f"{k} {v[1]}|{v[2]}/{v[0]}" for k, v in totals.items())
            print(f"seed {seed:<5} {name:<7} caught {c}/{n}  reported {r}/{n}  silent {q}/{n}   {by}")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print(f"\nWrote {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
