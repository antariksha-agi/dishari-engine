"""Run two rules over the same people and report who gets a different verdict, and why.

Pure: no database, network, LLM or clock. Used for amendment impact (old vs new circular),
shadow runs (live vs candidate rule) and batch reports.
"""

import copy
import json
from collections import Counter
from collections.abc import Callable

from .evaluate import InvalidApplicantInput, evaluate, parse_evaluation_date

Row = dict  # {"id": str, "facts": dict}
Evaluator = Callable[[dict, dict, str], dict]
Prepare = Callable[[list[Row]], list[Row]]
MAX_ROWS = 10_000  # Applies to the batch as given and to whatever prepare returns.
DATE_KEYS = ("reference_date", "valid_from", "valid_to")


class InvalidRowsError(ValueError):
    """The batch itself is malformed (not one row's facts), so nothing is compared."""


def compare(
    rule_a: dict, rule_b: dict, rows: list[Row], evaluation_date: str, *,
    prepare: Prepare | None = None, evaluator: Evaluator = evaluate,
) -> dict:
    """Evaluate every row under rule_a and rule_b at one evaluation_date and diff the verdicts.

    rule_a and rule_b are rule envelopes, as evaluate() takes them. A row with invalid facts is
    reported in "errors" and the batch continues. A malformed batch raises InvalidRowsError, an
    invalid date raises InvalidApplicantInput, and a broken rule raises UnsupportedRuleError,
    because any of those would make every row's answer meaningless.

    prepare: optional pre-pass over the whole batch (e.g. aggregate facts across rows). It gets
    a deep copy of the rows and must return rows with the same ids.
    """
    rows = _checked_and_prepared([rule_a, rule_b], rows, evaluation_date, prepare, evaluator)

    changes, errors, unchanged = [], [], 0
    transitions: Counter[str] = Counter()
    for row in sorted(rows, key=lambda item: item["id"]):
        try:
            result_a = evaluator(row["facts"], rule_a, evaluation_date)
            result_b = evaluator(row["facts"], rule_b, evaluation_date)
        except InvalidApplicantInput as exc:
            errors.append({"id": row["id"], "message": str(exc)})
            continue
        if result_a["verdict"] == result_b["verdict"]:
            unchanged += 1
            continue
        transitions[f"{result_a['verdict']}->{result_b['verdict']}"] += 1
        change = {
            "id": row["id"],
            "verdict_a": result_a["verdict"], "verdict_b": result_b["verdict"],
            "decided_by_a": result_a["decided_by"], "decided_by_b": result_b["decided_by"],
            "missing_a": result_a["missing"], "missing_b": result_b["missing"],
            **_unknown_trace(result_a, "_a"), **_unknown_trace(result_b, "_b"),
        }
        bank_missing = list(dict.fromkeys(
            result_a.get("bank_profile_missing", []) + result_b.get("bank_profile_missing", [])))
        if bank_missing:
            change["bank_profile_missing"] = bank_missing
        changes.append(change)

    return {
        "summary": {
            "total": len(rows), "unchanged": unchanged, "changed": len(changes), "errors": len(errors),
            "transitions": dict(sorted(transitions.items())),
        },
        "changes": changes,
        "errors": errors,
        "rule_diff": rule_diff(rule_a, rule_b),
    }


FLAGGED_VERDICTS = ("not_eligible", "insufficient_data")


def flag_rows(
    rule: dict, rows: list[Row], evaluation_date: str, *,
    prepare: Prepare | None = None, evaluator: Evaluator = evaluate,
) -> dict:
    """Evaluate every row under one rule and keep those that are not_eligible or insufficient_data.

    The single-rule counterpart of compare(), with the same checks: a malformed batch raises
    InvalidRowsError, a bad date InvalidApplicantInput, a broken rule UnsupportedRuleError, and a
    row with invalid facts is reported in "errors" while the batch continues. prepare runs once,
    over a deep copy of the whole batch, before any row is evaluated. Flagged rows are sorted by id.
    """
    rows = _checked_and_prepared([rule], rows, evaluation_date, prepare, evaluator)

    flagged, errors = [], []
    verdicts: Counter[str] = Counter()
    for row in sorted(rows, key=lambda item: item["id"]):
        try:
            result = evaluator(row["facts"], rule, evaluation_date)
        except InvalidApplicantInput as exc:
            errors.append({"id": row["id"], "message": str(exc)})
            continue
        verdicts[result["verdict"]] += 1
        if result["verdict"] in FLAGGED_VERDICTS:
            item = {"id": row["id"], "verdict": result["verdict"],
                    "decided_by": result["decided_by"], "missing": result["missing"], **_unknown_trace(result)}
            if result.get("bank_profile_missing"):
                item["bank_profile_missing"] = result["bank_profile_missing"]
            flagged.append(item)

    return {
        "summary": {
            "total": len(rows), "flagged": len(flagged), "errors": len(errors),
            "verdicts": {verdict: verdicts[verdict]
                         for verdict in ("eligible", "not_eligible", "insufficient_data")},
        },
        "flagged": flagged,
        "errors": errors,
    }


def _unknown_trace(result: dict, suffix: str = "") -> dict:
    """unknown_paths and info of a traced insufficient_data result (see evaluate(paths=...)), else nothing."""
    if result["verdict"] != "insufficient_data" or "unknown_paths" not in result:
        return {}
    return {f"unknown_paths{suffix}": result["unknown_paths"], f"info{suffix}": result["info"]}


def _checked_and_prepared(
    rules: list[dict], rows: list[Row], evaluation_date: str, prepare: Prepare | None, evaluator: Evaluator,
) -> list[Row]:
    parse_evaluation_date(evaluation_date)
    ids = _check_rows(rows)
    # Probe each rule with no facts: a broken rule fails here even when the batch is empty.
    for rule in rules:
        evaluator({}, rule, evaluation_date)
    if prepare is not None:
        rows = prepare(copy.deepcopy(rows))
        if _check_rows(rows) != ids:
            raise InvalidRowsError("prepare must return the same row ids it was given.")
    return rows


def _check_rows(rows: object) -> list[str]:
    if not isinstance(rows, list):
        raise InvalidRowsError("rows must be a list.")
    if len(rows) > MAX_ROWS:
        raise InvalidRowsError(f"rows may contain at most {MAX_ROWS} entries; got {len(rows)}.")
    ids = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or row.keys() != {"id", "facts"}:
            raise InvalidRowsError(f"Row {index} must be an object with exactly id and facts.")
        if not isinstance(row["id"], str) or not row["id"]:
            raise InvalidRowsError(f"Row {index} id must be a nonempty string.")
        ids.append(row["id"])
    duplicates = sorted(item for item, count in Counter(ids).items() if count > 1)
    if duplicates:
        raise InvalidRowsError(f"Duplicate row ids: {', '.join(duplicates)}.")
    return sorted(ids)


# ---- rule diff ----------------------------------------------------------------------------

def _leaves(node: object, negated: bool = False) -> list[dict]:
    """Every comparison leaf in rule order, with whether it sits under an odd number of nots."""
    if not isinstance(node, dict):
        return []
    if "field" in node and "op" in node:
        return [{"field": node["field"], "op": node["op"], "value": node.get("value"),
                 "negated": negated, "source": node.get("source")}]
    if "not" in node:
        return _leaves(node["not"], not negated)
    children = node.get("all", node.get("any", []))
    return [leaf for child in children for leaf in _leaves(child, negated)] if isinstance(children, list) else []


def fields_used(envelope: dict) -> set[str]:
    """Every fact field the envelope's rule compares, at any depth."""
    return {str(leaf["field"]) for leaf in _leaves(envelope.get("rule"))}


def _key(leaf: dict) -> str:
    return json.dumps(leaf, sort_keys=True)


def rule_diff(rule_a: dict, rule_b: dict) -> dict:
    """Leaves added, removed or changed between two envelopes, matched by (field, op),
    plus any change to the envelope's reference_date, valid_from or valid_to.

    Identical leaves cancel first; leftovers sharing (field, op) pair up in rule order as
    "changed"; anything left over is "added" or "removed".
    """
    groups: dict[tuple[str, str], tuple[list[dict], list[dict]]] = {}
    for side, envelope in enumerate((rule_a, rule_b)):
        for leaf in _leaves(envelope.get("rule")):
            groups.setdefault((str(leaf["field"]), str(leaf["op"])), ([], []))[side].append(leaf)

    added, removed, changed = [], [], []
    for _, (old, new) in sorted(groups.items()):
        unmatched_new = list(new)
        leftover_old = []
        for leaf in old:
            if leaf in unmatched_new:
                unmatched_new.remove(leaf)
            else:
                leftover_old.append(leaf)
        for before, after in zip(leftover_old, unmatched_new):
            changed.append({"field": before["field"], "op": before["op"], "before": before, "after": after})
        removed.extend(leftover_old[len(unmatched_new):])
        added.extend(unmatched_new[len(leftover_old):])

    return {
        "added": sorted(added, key=_key),
        "removed": sorted(removed, key=_key),
        "changed": changed,  # Already in (field, op) order, then rule order.
        "dates": [
            {"key": key, "before": rule_a.get(key), "after": rule_b.get(key)}
            for key in DATE_KEYS if rule_a.get(key) != rule_b.get(key)
        ],
    }
