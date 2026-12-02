"""Compare a baseline backup verifier with the working-tree one on genuine rules and mutants.

Run from the repository root:

    python scripts/compare_verifiers.py                      # seeds 42 7 2026
    python scripts/compare_verifiers.py --seeds 42 --baseline-rev <commit>

The baseline is dishari/verify_backup.py as committed at --baseline-rev (by
default the commit before the verifier was reworked), read with `git show`.
The current verifier is the working-tree dishari/verify_backup.py. Both see
exactly the same mutants for a given seed (see scripts/mutation_test.py).

Prints genuine-rule live/quarantined and failing-check counts for both
verifiers, then a before/after catch-rate table per seed. Writes
results/mutation_results_<label>_seed<N>.csv for both verifiers and every seed.
"""

import argparse
import csv
import importlib.util
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import dishari  # noqa: E402,F401  (parent package for the baseline's relative imports)
import mutation_test as mt  # noqa: E402
from dishari.verify_backup import verify as verify_current  # noqa: E402

BASELINE_REV = "fbe7d599f2e957150b0d752957bfaf0597c11e75"
RESULTS = ROOT / "results"


def load_baseline(rev: str):
    """Import dishari/verify_backup.py as it was at rev, as dishari._verify_backup_baseline."""
    code = subprocess.run(["git", "show", f"{rev}:dishari/verify_backup.py"], cwd=ROOT,
                          check=True, capture_output=True).stdout
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "verify_backup_baseline.py"
        path.write_bytes(code)
        spec = importlib.util.spec_from_file_location("dishari._verify_backup_baseline", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return module.verify


def write_csv(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]) if rows else ["rule_id"])
        writer.writeheader()
        writer.writerows(rows)


def catch_counts(rows: list[dict], skipped: Counter) -> dict:
    counts = {}
    for mtype in mt.MUTATION_TYPES:
        mine = [r for r in rows if r["mutation_type"] == mtype]
        counts[mtype] = (len(mine), skipped[mtype], sum(r["caught"] == "yes" for r in mine))
    counts["total"] = (len(rows), sum(skipped.values()), sum(r["caught"] == "yes" for r in rows))
    return counts


def rate(generated: int, caught: int) -> str:
    return f"{caught}/{generated} {100 * caught / generated:3.0f}%" if generated else "n/a"


def print_genuine(labels: tuple[str, str], genuine: tuple[dict, dict]) -> None:
    print("=== Genuine rules ===")
    print(f"{'':<34} {labels[0]:>10} {labels[1]:>10}")
    stats = []
    for g in genuine:
        status = Counter(s for s, _, _ in g.values())
        fails = Counter(c for _, failed, _ in g.values() for c in failed)
        stats.append({
            "live": status["live"],
            "quarantined": status["quarantined"],
            "  failing any check": sum(1 for _, failed, _ in g.values() if failed),
            "  needs_human_review only": sum(1 for s, failed, _ in g.values() if s == "quarantined" and not failed),
            **{f"rules failing {c}": fails[c] for c in mt.CHECK_ORDER},
        })
    for key in stats[0]:
        print(f"{key:<34} {stats[0][key]:>10} {stats[1][key]:>10}")

    print(f"\n{'rule':<8} {labels[0] + ' failed checks':<34} {labels[1] + ' failed checks'}")
    for rule_id in genuine[0]:
        before, after = genuine[0][rule_id][1], genuine[1][rule_id][1]
        if before or after:
            print(f"{rule_id:<8} {','.join(before) or '-':<34} {','.join(after) or '-'}")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seeds", type=int, nargs="+", default=[42, 7, 2026])
    parser.add_argument("--baseline-rev", default=BASELINE_REV)
    parser.add_argument("--labels", nargs=2, default=["v1", "final"], metavar=("BASELINE", "CURRENT"))
    args = parser.parse_args(argv)

    verifiers = (load_baseline(args.baseline_rev), verify_current)
    runs = {(seed, i): mt.run(seed, fn) for seed in args.seeds for i, fn in enumerate(verifiers)}

    first = args.seeds[0]
    print_genuine(tuple(args.labels), (runs[(first, 0)][0], runs[(first, 1)][0]))

    for seed in args.seeds:
        (_, rows0, skipped0), (_, rows1, skipped1) = runs[(seed, 0)], runs[(seed, 1)]
        for label, rows in zip(args.labels, (rows0, rows1)):
            write_csv(rows, RESULTS / f"mutation_results_{label}_seed{seed}.csv")
        before, after = catch_counts(rows0, skipped0), catch_counts(rows1, skipped1)
        print(f"\n=== Mutants, seed {seed} ===")
        print(f"{'type':<10} {'generated':>9} {'skipped':>8}   {args.labels[0]:>13}   {args.labels[1]:>13}")
        for mtype in (*mt.MUTATION_TYPES, "total"):
            generated, skipped, caught0 = before[mtype]
            print(f"{mtype:<10} {generated:>9} {skipped:>8}   {rate(generated, caught0):>13}   "
                  f"{rate(generated, after[mtype][2]):>13}")
        regressions = [r for r0, r in zip(rows0, rows1) if r0["caught"] == "yes" and r["caught"] == "no"]
        missed = [r for r in rows1 if r["caught"] == "no"]
        print(f"caught by {args.labels[0]} but missed by {args.labels[1]}: {len(regressions)}")
        print(f"missed by {args.labels[1]} ({len(missed)}):")
        for r in missed:
            note = f"  [genuine fails: {r['genuine_failed_checks']}]" if r["genuine_failed_checks"] else ""
            print(f"  {r['rule_id']:<8} {r['mutation_type']:<10} {r['change']}{note}")

    print(f"\nWrote CSVs to {RESULTS.relative_to(ROOT)}/mutation_results_<label>_seed<N>.csv")


if __name__ == "__main__":
    main()
