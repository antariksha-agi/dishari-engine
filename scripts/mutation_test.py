"""Mutation test for the backup verifier (dishari.verify_backup).

Run from the repository root:

    python scripts/mutation_test.py

Part A (false alarms): every rules/<ID>.json that has sources/text/<ID>.txt is
verified as-is; status and failed checks are recorded.

Part B (mutants): with random seed 42, up to six single-change mutants are made
per rule, one per mutation type:

    number     one numeric leaf value scaled by +/-10..50%, rounded to an int
    direction  one operator flipped (lte<->lt, gte<->gt)
    schema     one leaf field renamed to an unregistered name
    coverage   one leaf whose source contains "not eligible" deleted
    sanity     a contradictory bound added beside a numeric leaf in an all list
    invert     one not wrapper removed (expected to be missed)

A type is skipped for a rule when no candidate exists. A mutant is CAUGHT only
if it fails at least one check that its genuine rule passed.

Writes results/mutation_results.csv (one row per generated mutant) and prints a
summary.

field_swap (a numeric leaf's value moved onto another registered numeric field)
is not in the default run, so the six types above keep their seeded mutants:

    python scripts/mutation_test.py --field-swap

runs every field_swap mutant of the DESIGN set only (held-out rules of
scripts/heldout_eval.py excluded), scores the five core checks against the
field_unit advisory, and writes results/field_swap_results.csv.
"""

import copy
import csv
import json
import random
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dishari import registry  # noqa: E402
from dishari.verify_backup import CHECK_ORDER, verify  # noqa: E402

RULES_DIR = ROOT / "rules"
TEXT_DIR = ROOT / "sources" / "text"
OUTPUT = ROOT / "results" / "mutation_results.csv"
FIELD_SWAP_OUTPUT = ROOT / "results" / "field_swap_results.csv"

SEED = 42
MUTATION_TYPES = ("number", "direction", "schema", "coverage", "sanity", "invert")
FLIP = {"lte": "lt", "lt": "lte", "gte": "gt", "gt": "gte"}
# Bound that contradicts an existing one on the same field and value.
CONTRADICT = {"lte": "gt", "lt": "gte", "gte": "lt", "gt": "lte", "eq": "gt"}


# --- tree navigation ------------------------------------------------------

def _get(node, path):
    for key in path:
        node = node[key]
    return node


def _is_number(value) -> bool:
    return type(value) in (int, float)


def _collect(node, path, out, parent_is_all=False):
    """Mirror verify_backup._walk, recording paths.

    out["leaves"]: (path, leaf, parent_is_all) for every field/op leaf
    out["nots"]:   path of every {"not": ...} wrapper
    """
    if not isinstance(node, dict) or "needs_human_review" in node:
        return
    if node.keys() == {"not"}:
        out["nots"].append(path)
        _collect(node["not"], path + ["not"], out)
        return
    if node.keys() in ({"all"}, {"any"}):
        key = "all" if "all" in node else "any"
        children = node[key]
        if isinstance(children, list):
            for i, child in enumerate(children):
                _collect(child, path + [key, i], out, parent_is_all=(key == "all"))
        return
    if "field" in node and "op" in node:
        out["leaves"].append((path, node, parent_is_all))


def _scan(rule):
    out = {"leaves": [], "nots": []}
    _collect(rule, [], out)
    return out


def _fmt(leaf) -> str:
    value = f" {json.dumps(leaf['value'], ensure_ascii=False)}" if "value" in leaf else ""
    return f"{leaf['field']} {leaf['op']}{value}"


def _path_str(path) -> str:
    return "rule" + "".join(f"[{k}]" if isinstance(k, int) else f".{k}" for k in path)


# --- mutation operators ---------------------------------------------------
# Each takes (rule, rng) and returns (mutated_rule, description) or None.

def mutate_number(rule, rng):
    candidates = []
    for path, leaf, _ in _scan(rule)["leaves"]:
        value = leaf.get("value")
        if _is_number(value) and value != 0:
            candidates.append((path, None, value))
        elif isinstance(value, list):
            candidates += [(path, i, v) for i, v in enumerate(value) if _is_number(v) and v != 0]
    if not candidates:
        return None
    path, index, old = rng.choice(candidates)
    new = old
    for _ in range(100):
        pct = rng.uniform(0.10, 0.50)
        new = int(round(old * (1 + pct if rng.random() < 0.5 else 1 - pct)))
        if new != old:
            break
    if new == old:  # only possible for tiny values; force a distinct integer
        new = int(old) + 1 if int(old) + 1 != old else int(old) - 1
    mutant = copy.deepcopy(rule)
    leaf = _get(mutant, path)
    before = _fmt(leaf)
    if index is None:
        leaf["value"] = new
    else:
        leaf["value"][index] = new
    return mutant, f"{_path_str(path)}: {before} -> {_fmt(leaf)}"


def mutate_direction(rule, rng):
    candidates = [path for path, leaf, _ in _scan(rule)["leaves"] if leaf["op"] in FLIP]
    if not candidates:
        return None
    path = rng.choice(candidates)
    mutant = copy.deepcopy(rule)
    leaf = _get(mutant, path)
    before = _fmt(leaf)
    leaf["op"] = FLIP[leaf["op"]]
    return mutant, f"{_path_str(path)}: {before} -> {_fmt(leaf)}"


def mutate_schema(rule, rng):
    candidates = [path for path, _, _ in _scan(rule)["leaves"]]
    if not candidates:
        return None
    path = rng.choice(candidates)
    mutant = copy.deepcopy(rule)
    leaf = _get(mutant, path)
    old = leaf["field"]
    new = f"{old}_unregistered"
    while registry.is_registered(new):
        new += "_x"
    leaf["field"] = new
    return mutant, f"{_path_str(path)}: field {old} -> {new}"


def mutate_coverage(rule, rng):
    candidates = []
    for path, leaf, _ in _scan(rule)["leaves"]:
        source = leaf.get("source")
        if not (isinstance(source, str) and "not eligible" in source.lower()):
            continue
        # Delete the leaf, or its not wrapper(s) if it is wrapped, from its list.
        target = list(path)
        while target and target[-1] == "not":
            target = target[:-1]
        if target and isinstance(target[-1], int):
            candidates.append((path, target))
    if not candidates:
        return None
    path, target = rng.choice(candidates)
    mutant = copy.deepcopy(rule)
    leaf_desc = _fmt(_get(mutant, path))
    wrapped = " (with its not wrapper)" if target != path else ""
    del _get(mutant, target[:-1])[target[-1]]
    return mutant, f"{_path_str(target)}: deleted {leaf_desc}{wrapped}"


def mutate_sanity(rule, rng):
    candidates = []
    for path, leaf, parent_is_all in _scan(rule)["leaves"]:
        if not parent_is_all:
            continue
        op, value = leaf["op"], leaf.get("value")
        if op in CONTRADICT and _is_number(value):
            candidates.append((path, CONTRADICT[op], value))
        elif op == "between" and isinstance(value, list) and len(value) == 2 and all(map(_is_number, value)):
            candidates.append((path, "gt", value[1]))
    if not candidates:
        return None
    path, new_op, bound = rng.choice(candidates)
    mutant = copy.deepcopy(rule)
    leaf = _get(mutant, path)
    added = {"field": leaf["field"], "op": new_op, "value": bound, "source": leaf.get("source", "")}
    siblings = _get(mutant, path[:-1])
    siblings.insert(path[-1] + 1, added)
    return mutant, f"{_path_str(path[:-1])}: added {_fmt(added)} beside {_fmt(leaf)}"


def mutate_invert(rule, rng):
    candidates = _scan(rule)["nots"]
    if not candidates:
        return None
    path = rng.choice(candidates)
    mutant = copy.deepcopy(rule)
    inner = _get(mutant, path)["not"]
    if path:
        _get(mutant, path[:-1])[path[-1]] = inner
    else:
        mutant = inner
    desc = _fmt(inner) if isinstance(inner, dict) and "field" in inner else "subtree"
    return mutant, f"{_path_str(path)}: removed not around {desc}"


_SWAP_OPS = frozenset({"lt", "lte", "gt", "gte", "eq", "between"})


def _numeric_fields() -> list[str]:
    return [name for name, meta in registry.load()["fields"].items()
            if meta["type"] in ("integer", "decimal") and "computed_by" not in meta]


def field_swap_candidates(rule) -> list[tuple[list, str]]:
    """(leaf path, new field) for every numeric leaf and every other registered numeric field."""
    fields = _numeric_fields()
    out = []
    for path, leaf, _ in _scan(rule)["leaves"]:
        value = leaf.get("value")
        numeric = _is_number(value) or (isinstance(value, list) and value and all(map(_is_number, value)))
        if leaf["op"] in _SWAP_OPS and numeric:
            out += [(path, name) for name in fields if name != leaf["field"]]
    return out


def apply_field_swap(rule, path, new_field):
    mutant = copy.deepcopy(rule)
    leaf = _get(mutant, path)
    before = _fmt(leaf)
    leaf["field"] = new_field
    return mutant, f"{_path_str(path)}: {before} -> {_fmt(leaf)}"


def mutate_field_swap(rule, rng):
    """Move one numeric leaf's value onto another registered numeric field (same op, value, sentence)."""
    candidates = field_swap_candidates(rule)
    if not candidates:
        return None
    return apply_field_swap(rule, *rng.choice(candidates))


MUTATORS = {
    "number": mutate_number,
    "direction": mutate_direction,
    "schema": mutate_schema,
    "coverage": mutate_coverage,
    "sanity": mutate_sanity,
    "invert": mutate_invert,
    "field_swap": mutate_field_swap,
}


# --- driver ---------------------------------------------------------------

def _failed(verification) -> list[str]:
    return [c["check"] for c in verification["checks"] if not c["passed"]]


def load_rules():
    pairs = []
    for path in sorted(RULES_DIR.glob("*.json")):
        text_path = TEXT_DIR / f"{path.stem}.txt"
        if text_path.exists():
            envelope = json.loads(path.read_text(encoding="utf-8"))
            pairs.append((path.stem, envelope, text_path.read_text(encoding="utf-8")))
    return pairs


def run(seed: int = SEED, verify_fn=None):
    """Run Parts A and B; returns (genuine, rows, skipped).

    genuine maps rule ID -> (status, failed checks, review reasons). Mutants
    depend only on the seed, so different verifiers see identical mutants.
    """
    verify_fn = verify_fn or verify
    rng = random.Random(seed)
    rules = load_rules()

    # Part A
    genuine = {}
    for rule_id, envelope, source in rules:
        verification = verify_fn(envelope, source)
        genuine[rule_id] = (verification["status"], _failed(verification), verification["review_reasons"])

    # Part B
    rows, skipped = [], Counter()
    for rule_id, envelope, source in rules:
        _, genuine_failed, _ = genuine[rule_id]
        for mtype in MUTATION_TYPES:
            result = MUTATORS[mtype](envelope["rule"], rng)
            if result is None:
                skipped[mtype] += 1
                continue
            mutant_rule, change = result
            mutant = dict(envelope, rule=mutant_rule)
            verification = verify_fn(mutant, source)
            failed = _failed(verification)
            caught_by = [c for c in failed if c not in genuine_failed]
            rows.append({
                "rule_id": rule_id,
                "mutation_type": mtype,
                "change": change,
                "genuine_failed_checks": ";".join(genuine_failed),
                "mutant_status": verification["status"],
                "mutant_failed_checks": ";".join(failed),
                "caught": "yes" if caught_by else "no",
                "caught_by": ";".join(caught_by),
            })
    return genuine, rows, skipped


def design_rules():
    """Rules with source text, minus the held-out rules of scripts/heldout_eval.py."""
    from heldout_eval import HELDOUT

    return [rule for rule in load_rules() if rule[0] not in HELDOUT]


def _flagged(result, kinds) -> set:
    return {(item["path"], item["kind"]) for item in result["detail"]
            if item["status"] == "failed" and item["kind"] in kinds}


def field_swap_run(seed: int = SEED, rules=None):
    """Every field_swap mutant of every DESIGN-set rule (or of `rules`), judged four ways.

    rules defaults to design_rules(); scripts/heldout_field_swap.py passes the held-out rules.

    core     a core check fails that passed on the genuine rule (the repo's metric)
    review   the mutant gains a review reason the genuine rule lacked (existing unit flags etc.)
    units    field_unit with no keywords flags the mutated leaf, where the genuine did not
    full     field_unit with contracts/field_keywords.json flags the mutated leaf
    Also marks one mutant per rule drawn with the seed, as the other mutation types are drawn.
    """
    from dishari.field_unit import check_field_unit

    data = registry.load()
    keywords = registry.load_keywords(data)
    kinds = {"wrong_field", "unit_mismatch"}
    rng = random.Random(seed)
    rows = []
    for rule_id, envelope, source in (design_rules() if rules is None else rules):
        base = verify(envelope, source)
        base_failed, base_reasons = set(_failed(base)), set(base["review_reasons"])
        base_units = _flagged(check_field_unit(envelope, data=data, keywords={}), kinds)
        base_full = _flagged(check_field_unit(envelope, data=data, keywords=keywords), kinds)
        candidates = field_swap_candidates(envelope["rule"])
        drawn = rng.choice(candidates) if candidates else None
        for path, new_field in candidates:
            mutant_rule, change = apply_field_swap(envelope["rule"], path, new_field)
            mutant = dict(envelope, rule=mutant_rule)
            result = verify(mutant, source)
            # Review reasons name the field; a reason the genuine rule already had is not new
            # just because the field name in it changed.
            old_field = _get(envelope["rule"], path)["field"]
            reasons = [r for r in result["review_reasons"]
                       if r not in base_reasons and r.replace(new_field, old_field) not in base_reasons]
            where = _path_str(path)
            units = {flag for flag in _flagged(check_field_unit(mutant, data=data, keywords={}), kinds)
                     if flag[0] == where} - base_units
            full = {flag for flag in _flagged(check_field_unit(mutant, data=data, keywords=keywords), kinds)
                    if flag[0] == where} - base_full
            rows.append({
                "rule_id": rule_id, "change": change, "seeded": "yes" if (path, new_field) == drawn else "no",
                "core": ";".join(c for c in _failed(result) if c not in base_failed),
                "review": ";".join(r.split(":", 1)[0] for r in reasons),
                "units": ";".join(sorted(kind for _, kind in units)),
                "full": ";".join(sorted(kind for _, kind in full)),
            })
    return rows


def _field_swap_main(seed, output) -> None:
    rows = field_swap_run(seed)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    def line(label, chosen):
        n = len(chosen)

        def pct(count):
            return f"{count:>4} ({100 * count / n:3.0f}%)" if n else "   0 (n/a)"
        core = sum(bool(r["core"]) for r in chosen)
        core_or_review = sum(bool(r["core"] or r["review"]) for r in chosen)
        units = sum(bool(r["units"]) for r in chosen)
        full = sum(bool(r["full"]) for r in chosen)
        either = sum(bool(r["core"] or r["review"] or r["full"]) for r in chosen)
        print(f"{label:<26} {n:>6}  {pct(core)}  {pct(core_or_review)}  {pct(units)}  {pct(full)}  {pct(either)}")

    rules = sorted({r["rule_id"] for r in rows})
    print(f"=== field_swap on the DESIGN set ({len(rules)} rules with a numeric leaf; held-out excluded) ===")
    print(f"{'mutants':<26} {'n':>6}  {'5 core checks':>10}  {'core+review':>10}  {'field_unit units':>10}"
          f"  {'field_unit +kw':>10}  {'core|review|fu':>10}")
    line("all swaps", rows)
    line(f"seeded, 1 per rule ({seed})", [r for r in rows if r["seeded"] == "yes"])
    core_by = Counter(c for r in rows for c in r["core"].split(";") if c)
    review_by = Counter(c for r in rows for c in r["review"].split(";") if c)
    full_by = Counter(c for r in rows for c in r["full"].split(";") if c)
    print(f"core checks that fired:   {dict(core_by.most_common())}")
    print(f"review reasons that fired: {dict(review_by.most_common())}")
    print(f"field_unit kinds (+kw):    {dict(full_by.most_common())}")
    print(f"\nWrote {len(rows)} rows to {output.relative_to(ROOT) if output.is_relative_to(ROOT) else output}")


def main(argv=None) -> None:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--out", type=Path, default=None,
                        help="CSV path (default results/mutation_results.csv, or results/field_swap_results.csv)")
    parser.add_argument("--field-swap", action="store_true",
                        help="Run only field_swap, on the design set, scoring core checks vs field_unit")
    args = parser.parse_args(argv)
    default = FIELD_SWAP_OUTPUT if args.field_swap else OUTPUT
    output = default if args.out is None else (args.out if args.out.is_absolute() else ROOT / args.out)
    if args.field_swap:
        _field_swap_main(args.seed, output)
        return
    genuine, rows, skipped = run(args.seed)

    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()) if rows else ["rule_id"])
        writer.writeheader()
        writer.writerows(rows)

    # Summary
    statuses = Counter(status for status, _, _ in genuine.values())
    check_fails = Counter(c for _, failed, _ in genuine.values() for c in failed)
    review_only = [rid for rid, (status, failed, _) in genuine.items() if status == "quarantined" and not failed]
    print(f"=== Part A: genuine rules ({len(genuine)}) ===")
    print(f"live: {statuses['live']}   quarantined: {statuses['quarantined']}")
    print("failed checks (rules failing each):")
    for check in CHECK_ORDER:
        print(f"  {check:<18} {check_fails[check]}")
    print(f"quarantined only by needs_human_review (no check failed): {len(review_only)}")
    for rule_id, (status, failed, _) in genuine.items():
        if failed:
            print(f"  {rule_id}: {', '.join(failed)}")

    print(f"\n=== Part B: mutants (seed {args.seed}) ===")
    print(f"{'type':<10} {'generated':>9} {'skipped':>8} {'caught':>7} {'missed':>7} {'catch rate':>11}  caught by")
    for mtype in MUTATION_TYPES:
        mine = [r for r in rows if r["mutation_type"] == mtype]
        caught = [r for r in mine if r["caught"] == "yes"]
        by = Counter(c for r in caught for c in r["caught_by"].split(";"))
        rate = f"{100 * len(caught) / len(mine):.0f}%" if mine else "n/a"
        by_str = ", ".join(f"{c} {n}" for c, n in by.most_common())
        print(f"{mtype:<10} {len(mine):>9} {skipped[mtype]:>8} {len(caught):>7} "
              f"{len(mine) - len(caught):>7} {rate:>11}  {by_str}")
    total_caught = sum(r["caught"] == "yes" for r in rows)
    print(f"{'total':<10} {len(rows):>9} {sum(skipped.values()):>8} {total_caught:>7} "
          f"{len(rows) - total_caught:>7} {100 * total_caught / len(rows):>10.0f}%")

    missed = [r for r in rows if r["caught"] == "no"]
    print(f"\n=== Missed mutants ({len(missed)}) ===")
    for r in missed:
        print(f"  {r['rule_id']:<8} {r['mutation_type']:<10} {r['change']}")

    print(f"\nWrote {len(rows)} rows to {output.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
