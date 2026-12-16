"""Re-count: dishari/boundary.py on the held-out mutants of scripts/heldout_eval.py.

    python scripts/heldout_boundary.py

The original held-out boundary count was lost with the temp folder it ran in. This script
re-creates it in the repo. It is a re-count, not a re-tune: it changes no verifier code and
only calls check_boundary. Rules (HELDOUT), seeds (SEEDS) and mutants are generated exactly as
heldout_eval.py generates them, so both scripts score the same mutants.

caught      check_boundary passes on the genuine rule and fails on the mutant (the repo's
            check-level metric: "a check fails that passed on the genuine rule").
new detail  the mutant has a failed probe the genuine rule did not have, compared by
            (kind, probe, expected, actual, source sentence). This also counts mutants of rules
            whose genuine version already fails boundary.
Nothing is written; the table goes to stdout.

Re-count result (2026-12-15, boundary.py as merged in f85447c). The mutants are identical to
the 29 per seed recorded in results/heldout_v2_v3.csv (checked change by change):

    caught 4/87 (5%), new detail 7/87 (8%) over seeds 2026, 42, 7.
    direction 1/5 caught per seed; sanity 1/5 caught on seed 42 only; number 0/8, schema 0/8,
    invert 0/3, coverage none drawn. Genuine rules: 7 of 8 pass; WEL-09 already fails (2 probes).
    5 of the 8 rules have no numeric bound or exclusion leaf boundary can probe (0 probes).

So on held-out documents boundary is a narrow advisory, not a general mutant catcher: most
held-out leaves give it nothing to probe. Like heldout_field_swap.py, this set has now been
seen; do not tune boundary.py against it.
"""

import random
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import mutation_test as mt  # noqa: E402
from dishari.boundary import check_boundary  # noqa: E402
from heldout_eval import SEEDS, load_rules  # noqa: E402


def signatures(result):
    """Failed probes without the leaf text, which a mutation rewrites even when the failure is old."""
    return {(item.get("kind"), item.get("probe"), str(item.get("expected")), str(item.get("actual")),
             item.get("source")) for item in result["detail"]}


def main() -> None:
    rules = load_rules()
    genuine = {rule_id: check_boundary(envelope, source) for rule_id, envelope, source in rules}

    print("=== Genuine held-out rules: check_boundary ===")
    for rule_id, result in genuine.items():
        print(f"{rule_id:<7} {'passed' if result['passed'] else 'FAILED':<7} probes {result['probes']:>3}"
              f"  failed {len(result['detail']):>2}  undetermined {len(result['undetermined']):>2}")

    print("\n=== Held-out mutants: caught | new detail / n ===")
    header = f"{'seed':<6}" + "".join(f"{mtype:>15}" for mtype in mt.MUTATION_TYPES) + f"{'all':>17}"
    print(header)
    grand = Counter()
    for seed in SEEDS:
        rng = random.Random(seed)  # Same draw order as heldout_eval.main().
        totals = {mtype: Counter() for mtype in mt.MUTATION_TYPES}
        for rule_id, envelope, source in rules:
            base = genuine[rule_id]
            for mtype in mt.MUTATION_TYPES:
                result = mt.MUTATORS[mtype](envelope["rule"], rng)
                if result is None:
                    continue
                mutant = check_boundary(dict(envelope, rule=result[0]), source)
                t = totals[mtype]
                t["n"] += 1
                t["caught"] += base["passed"] and not mutant["passed"]
                t["new"] += bool(signatures(mutant) - signatures(base))
        row = f"{seed:<6}"
        for mtype in mt.MUTATION_TYPES:
            t = totals[mtype]
            row += f"{t['caught']:>6} |{t['new']:>3} /{t['n']:>3}"
            grand.update(t)
        seed_total = sum((totals[m] for m in mt.MUTATION_TYPES), Counter())
        row += f"{seed_total['caught']:>7} |{seed_total['new']:>3} /{seed_total['n']:>3}"
        print(row)
    print(f"\nAll seeds: caught {grand['caught']}/{grand['n']} ({100 * grand['caught'] / grand['n']:.0f}%), "
          f"new detail {grand['new']}/{grand['n']} ({100 * grand['new'] / grand['n']:.0f}%)")


if __name__ == "__main__":
    main()
