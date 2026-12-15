"""field_swap on the 8 held-out rules: five core checks vs the field_unit advisory.

    python scripts/heldout_field_swap.py

Uses mutation_test.field_swap_run unchanged, on the HELDOUT rules of
scripts/heldout_eval.py instead of the design set. Writes
results/heldout_field_swap.csv and prints core / units-only / units+keywords.

Recorded result (results/heldout_field_swap.csv): run ONCE, before field_unit
normalised split Indian numbers ("Rs. 1, 20,000/-"). 56 swaps on the 5 held-out
rules with a numeric leaf: core 0 (0%), units only 31 (55%), units+keywords 46 (82%).
The held-out set has now been seen and has shaped a fix, so it is no longer an
honest measure: do not re-run it to score later versions; measure on fresh
documents instead.
"""

import csv
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import mutation_test as mt  # noqa: E402
from heldout_eval import HELDOUT  # noqa: E402

OUT = ROOT / "results" / "heldout_field_swap.csv"


def main() -> None:
    rules = [rule for rule in mt.load_rules() if rule[0] in HELDOUT]
    rows = mt.field_swap_run(mt.SEED, rules=rules)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)

    def line(label, chosen):
        n = len(chosen)

        def pct(key):
            count = sum(bool(key(r)) for r in chosen)
            return f"{count:>4} ({100 * count / n:3.0f}%)"
        print(f"{label:<24} n={n:<4} core {pct(lambda r: r['core'])}"
              f"  core+review {pct(lambda r: r['core'] or r['review'])}"
              f"  units {pct(lambda r: r['units'])}  units+kw {pct(lambda r: r['full'])}")

    print("held-out rules with a numeric leaf:", sorted({r["rule_id"] for r in rows}))
    line("all swaps", rows)
    line("seeded, 1 per rule", [r for r in rows if r["seeded"] == "yes"])
    print("core fired:", dict(Counter(c for r in rows for c in r["core"].split(";") if c)))
    print("review fired:", dict(Counter(c for r in rows for c in r["review"].split(";") if c)))
    print("\nmissed by units+kw:")
    for r in rows:
        if not r["full"]:
            print(" ", r["rule_id"], r["change"])
    print("\nper rule (n, units, units+kw):")
    for rule_id in sorted({r["rule_id"] for r in rows}):
        mine = [r for r in rows if r["rule_id"] == rule_id]
        print(f"  {rule_id:<7} {len(mine):>3} {sum(bool(r['units']) for r in mine):>3} "
              f"{sum(bool(r['full']) for r in mine):>3}")
    print(f"\nWrote {len(rows)} rows to {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
