"""Deterministic backup verifier for compiled rule envelopes.

verify(envelope, source_text) returns the verification object that
dishari.db stores with a scheme (see db._pass_checks and db._CHECKS):

    {"status": "live" | "quarantined",
     "checks": [{"check": name, "passed": bool, "detail": str}, ...],
     "review_reasons": [...]}

All text comparisons use whitespace-collapsed text, so line breaks and
indentation in an extracted PDF do not matter.
"""

import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from . import registry


CHECK_ORDER = ("schema", "number_grounding", "direction", "coverage", "structural_sanity")

_NUMBER = re.compile(r"(?<![\d.])\d[\d,]*(?:\.\d+)?")
_MAXIMUM = re.compile(r"\bmaximum\b(?:\s+[^\s\d]+){0,4}?\s+(\d[\d,]*(?:\.\d+)?)", re.IGNORECASE)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_NUMERIC_OPS = frozenset({"lt", "lte", "gt", "gte", "between", "eq"})


def _collapse(text: object) -> str:
    return " ".join(text.split()) if isinstance(text, str) else ""


def _to_number(token: str) -> Decimal | None:
    try:
        return Decimal(token.replace(",", ""))
    except InvalidOperation:
        return None


def _is_number(value: object) -> bool:
    return type(value) in (int, float)


def _value_numbers(value: object) -> list:
    if _is_number(value):
        return [value]
    if isinstance(value, list):
        return [item for item in value if _is_number(item)]
    return []


def _walk(node: object, leaves: list, reviews: list, malformed: list, all_lists: list) -> None:
    """Collect leaves, needs_human_review nodes, malformed nodes and every `all` list."""
    if not isinstance(node, dict):
        malformed.append(node)
        return
    if "needs_human_review" in node:
        reviews.append(node)
        return
    if node.keys() == {"not"}:
        _walk(node["not"], leaves, reviews, malformed, all_lists)
        return
    if node.keys() in ({"all"}, {"any"}):
        children = node.get("all", node.get("any"))
        if not isinstance(children, list):
            malformed.append(node)
            return
        if "all" in node:
            all_lists.append(children)
        for child in children:
            _walk(child, leaves, reviews, malformed, all_lists)
        return
    if node.keys() in ({"preference", "source"}, {"discretion", "source"}):
        return
    if "field" in node and "op" in node:
        leaves.append(node)
        return
    malformed.append(node)


def _check(name: str, failures: list[str], ok: str) -> dict:
    return {"check": name, "passed": not failures, "detail": "; ".join(failures) if failures else ok}


def _schema(leaves: list, malformed: list) -> dict:
    failures = [f"field {leaf['field']!r} is not in contracts/registry.json"
                for leaf in leaves if not registry.is_registered(leaf["field"])]
    failures += [f"unrecognised rule node {node!r}" for node in malformed]
    return _check("schema", failures, f"all {len(leaves)} leaf fields are registered")


def _number_grounding(leaves: list, source: str) -> dict:
    in_source = {_to_number(token) for token in _NUMBER.findall(source)}
    failures = []
    for leaf in leaves:
        for number in _value_numbers(leaf.get("value")):
            if Decimal(str(number)) not in in_source:
                failures.append(f"{leaf['field']} {leaf['op']}: {number} does not appear in the source text")
    return _check("number_grounding", failures, "every number in a leaf value appears in the source text")


def _direction(leaves: list) -> dict:
    failures = []
    for leaf in leaves:
        numbers = {Decimal(str(number)) for number in _value_numbers(leaf.get("value"))}
        for match in _MAXIMUM.finditer(_collapse(leaf.get("source"))):
            limit = _to_number(match.group(1))
            if limit in numbers and leaf["op"] not in ("lte", "between"):
                failures.append(
                    f"{leaf['field']} {leaf['op']} {match.group(1)}: source says "
                    f"{match.group(0)!r}, so op must be lte or between"
                )
    return _check("direction", failures, "every stated maximum is inclusive")


def _coverage(leaves: list, source: str) -> dict:
    leaf_sources = [_collapse(leaf.get("source")) for leaf in leaves]
    sentences = [s for s in _SENTENCE_END.split(source) if "not eligible" in s.lower()]
    failures = [f"no leaf covers: {sentence!r}" for sentence in sentences
                if not any(sentence in leaf_source for leaf_source in leaf_sources)]
    return _check("coverage", failures, f"all {len(sentences)} 'not eligible' sentences are covered")


def _bounds(leaf: dict) -> list[tuple[str, float, bool]]:
    """Return (side, bound, strict) constraints for a numeric leaf."""
    op, value = leaf.get("op"), leaf.get("value")
    if op == "between" and isinstance(value, list) and len(value) == 2 and all(map(_is_number, value)):
        return [("low", value[0], False), ("high", value[1], False)]
    if op not in _NUMERIC_OPS or not _is_number(value):
        return []
    return {
        "gt": [("low", value, True)], "gte": [("low", value, False)],
        "lt": [("high", value, True)], "lte": [("high", value, False)],
        "eq": [("low", value, False), ("high", value, False)],
    }[op]


def _describe(leaf: dict) -> str:
    return f"{leaf['op']} {leaf.get('value')!r}"


def _structural_sanity(all_lists: list) -> dict:
    failures = []
    for children in all_lists:
        by_field = defaultdict(list)
        for child in children:
            if isinstance(child, dict) and "field" in child and _bounds(child):
                by_field[child["field"]].append(child)
        for field, leaves in by_field.items():
            for i, first in enumerate(leaves):
                for second in leaves[i + 1:]:
                    constraints = _bounds(first) + _bounds(second)
                    lows = [(b, s) for side, b, s in constraints if side == "low"]
                    highs = [(b, s) for side, b, s in constraints if side == "high"]
                    if not lows or not highs:
                        continue
                    low = max(lows, key=lambda item: (item[0], item[1]))
                    high = min(highs, key=lambda item: (item[0], not item[1]))
                    if low[0] > high[0] or (low[0] == high[0] and (low[1] or high[1])):
                        failures.append(f"{field}: {_describe(first)} contradicts {_describe(second)}")
    return _check("structural_sanity", failures, "no contradictory bounds within an all list")


def verify(envelope: dict, source_text: str) -> dict:
    """Run the five checks on envelope["rule"] against source_text."""
    source = _collapse(source_text)
    leaves, reviews, malformed, all_lists = [], [], [], []
    rule = envelope.get("rule") if isinstance(envelope, dict) else None
    _walk(rule, leaves, reviews, malformed, all_lists)

    checks = [
        _schema(leaves, malformed),
        _number_grounding(leaves, source),
        _direction(leaves),
        _coverage(leaves, source),
        _structural_sanity(all_lists),
    ]
    review_reasons = [check["check"] for check in checks if not check["passed"]]
    review_reasons += [f"needs_human_review: {_collapse(node['needs_human_review'])}" for node in reviews]
    return {
        "status": "live" if not review_reasons else "quarantined",
        "checks": checks,
        "review_reasons": review_reasons,
    }
