"""Canonical form of a rule envelope: do two independent readings of one circular say the same thing?

Two readings agree when canonical(a) == canonical(b): strict equality of the canonical forms, never
"no applicant flips on a sample". canonical() keeps reference_date, conversions and the rule, and
rewrites the rule so that equivalent ways of writing it come out identical:

  structure  nested all-in-all / any-in-any are merged; an all/any with one child is that child;
             not(not X) is X; children are sorted.
  values     numbers compare as decimals (18 == 18.0); in / not_in lists are sorted and de-duplicated.
  quotes     "source" is dropped: the same condition quoted from another sentence is the same reading.
  rewrites   lt x           = not gte x
             gt x           = not lte x    (the mirror of the line above; without it the integer
                                            rewrite would make gt n and not(lte n) differ)
             lte n          = lt n+1       for integer registry fields and a whole-number n
             between [l, h] = all[gte l, lte h]
             lt / gt on a threshold {"mul": [coef, bank_field]} the same way (coef compared as a decimal;
                            the integer lte rewrite never applies, as a threshold need not be whole)
             eq a           = in [a], and an any of in/eq leaves on one field is one in over their union,
                              so any[eq a, eq b] = in [a, b]

So for an integer field every bound ends up as gte (possibly under one not); for a decimal field as
gte or lte. needs_human_review, preference and discretion nodes are kept (their source dropped,
their text compared with whitespace and case folded), because they change what the rule decides.

Deliberately not rewritten (each is a known false disagreement, not a wrong agreement):
duplicate children (all[A, A] vs A), not_in vs not(in), De Morgan forms, ordered-enum ranges.

Fail closed: a leaf whose value is not one the checks can read (an expression such as
{"mul": [...]}, a string where a number is due) has no canonical form. canonical() raises
UnreadableReading naming it, and two readings with such a leaf never agree, even when identical.

Pure: no database, network, LLM or clock. Integer fields are looked up in the registry in effect
(dishari.registry.using inside /compile, else registry.json); an unknown field is not an integer.
"""

import json
import math
from decimal import Decimal, InvalidOperation

from . import registry
from .arithmetic import is_mul
from .compare import rule_diff
from .verify_backup import unreadable_value


class UnreadableReading(ValueError):
    """A leaf value canonical() cannot read; the message starts "unsupported_value:"."""


def canonical(envelope: dict) -> dict:
    """The parts of an envelope that decide who is eligible, in canonical form."""
    conversions = envelope.get("conversions") or []
    if isinstance(conversions, list):
        conversions = sorted((_plain(item) for item in conversions), key=_key)
    else:
        conversions = _plain(conversions)
    return {
        "reference_date": envelope.get("reference_date"),
        "conversions": conversions,
        "rule": _node(envelope.get("rule")),
    }


def same_reading(envelope_a: dict, envelope_b: dict) -> bool:
    """Strict: the two readings are the same reading only if their canonical forms are equal.

    Compared as JSON text, not Python values: in Python True == 1, in a rule they differ.
    A reading with a value canonical() cannot read is never the same reading as anything.
    """
    try:
        return _key(canonical(envelope_a)) == _key(canonical(envelope_b))
    except UnreadableReading:
        return False


def unreadable(envelope: dict) -> list[str]:
    """Why canonical() cannot read the envelope: [] when it can, else one "unsupported_value:" reason."""
    try:
        canonical(envelope)
    except UnreadableReading as exc:
        return [str(exc)]
    return []


def compare_readings(envelope_a: dict, envelope_b: dict) -> dict:
    """agreed, plus compare.rule_diff for the officer and structure_differs.

    structure_differs: the readings disagree but rule_diff lists nothing, i.e. the same leaves are
    combined differently (all vs any, other grouping, De Morgan), which rule_diff cannot see.
    unreadable: why either reading has no canonical form ([] normally); then agreed is False.
    """
    reasons = [f"reading {side}: {reason}"
               for side, envelope in (("a", envelope_a), ("b", envelope_b)) for reason in unreadable(envelope)]
    agreed = not reasons and same_reading(envelope_a, envelope_b)
    diff = rule_diff(envelope_a, envelope_b)
    listed = any(diff[key] for key in ("added", "removed", "changed", "dates"))
    return {"agreed": agreed, "rule_diff": diff, "structure_differs": not agreed and not listed and not reasons,
            "unreadable": reasons}


# ---- nodes ----------------------------------------------------------------------------------

def _node(node: object) -> object:
    if not isinstance(node, dict):
        return {"invalid": _plain(node)}
    if "needs_human_review" in node:
        return {"needs_human_review": _text(node["needs_human_review"])}
    for kind in ("preference", "discretion"):
        if kind in node and node.keys() <= {kind, "source"}:
            return {kind: _text(node[kind])}
    if node.keys() == {"not"}:
        return _negate(_node(node["not"]))
    if node.keys() in ({"all"}, {"any"}):
        kind = next(iter(node))
        children = node[kind]
        if not isinstance(children, list):
            return {kind: _plain(children)}
        return _group(kind, [_node(child) for child in children])
    if "field" in node and "op" in node:
        # Checked here, on the rule as written: _leaf's own rewrites pass Decimal values back in.
        resolved = registry._resolve(node["field"])
        reason = unreadable_value(node, resolved[0] if resolved else None)
        if reason:
            raise UnreadableReading(reason)
        return _leaf(node)
    return {"unknown": _plain({key: value for key, value in node.items() if key != "source"})}


def _negate(child: object) -> object:
    if isinstance(child, dict) and child.keys() == {"not"}:
        return child["not"]
    return {"not": child}


def _group(kind: str, children: list) -> object:
    """children are already canonical: merge same-kind groups, merge in-leaves under any, sort."""
    flat = []
    for child in children:
        if isinstance(child, dict) and child.keys() == {kind} and isinstance(child[kind], list):
            flat.extend(child[kind])
        else:
            flat.append(child)
    if kind == "any":
        flat = _merge_in_leaves(flat)
    flat.sort(key=_key)
    if len(flat) == 1:
        return flat[0]
    return {kind: flat}


def _merge_in_leaves(children: list) -> list:
    """any[in A on f, in B on f, X] -> any[in (A | B) on f, X]."""
    merged, others = {}, []
    for child in children:
        if (isinstance(child, dict) and child.keys() == {"field", "op", "value"} and child["op"] == "in"
                and isinstance(child["value"], list) and isinstance(child["field"], str)):
            merged.setdefault(child["field"], []).extend(child["value"])
        else:
            others.append(child)
    return others + [{"field": field, "op": "in", "value": _value_set(values)} for field, values in merged.items()]


# ---- leaves ---------------------------------------------------------------------------------

def _leaf(node: dict) -> object:
    field, op = node["field"], node["op"]
    has_value = "value" in node
    value = node.get("value")

    if op == "between" and isinstance(value, list) and len(value) == 2 and all(_is_number(v) for v in value):
        low, high = value
        return _group("all", [_leaf({"field": field, "op": "gte", "value": low}),
                              _leaf({"field": field, "op": "lte", "value": high})])
    if op == "lt" and (_is_number(value) or is_mul(value)):
        return _negate(_leaf({"field": field, "op": "gte", "value": value}))
    if op == "gt" and (_is_number(value) or is_mul(value)):
        return _negate(_leaf({"field": field, "op": "lte", "value": value}))
    if op == "lte" and _is_number(value) and _is_integer_field(field):
        number = _decimal(value)
        if number == number.to_integral_value():
            return _leaf({"field": field, "op": "lt", "value": number + 1})
    if op == "eq" and has_value and not isinstance(value, (list, dict)):
        return {"field": field, "op": "in", "value": [_plain(value)]}
    if op in ("in", "not_in") and isinstance(value, list):
        return {"field": field, "op": op, "value": _value_set(value)}

    leaf = {"field": _plain(field), "op": _plain(op)}
    if has_value:
        leaf["value"] = _plain(value)
    return leaf


def _is_integer_field(field: object) -> bool:
    try:
        return registry.field_type(field) == "integer"
    except (KeyError, registry.RegistryLoadError):
        return False


# ---- values ---------------------------------------------------------------------------------

def _is_number(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, Decimal):
        return value.is_finite()
    return isinstance(value, int) or (isinstance(value, float) and math.isfinite(value))


def _decimal(value: object) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _number(value: object) -> int | float:
    """18, 18.0 and Decimal("18.00") all become 18; 2.50 becomes 2.5."""
    number = _decimal(value)
    if number == number.to_integral_value():
        return int(number)
    try:
        return float(number.normalize())
    except (InvalidOperation, ValueError):
        return float(number)


def _plain(value: object) -> object:
    """JSON-like value with numbers normalised and every "source" key dropped."""
    if _is_number(value):
        return _number(value)
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items() if key != "source"}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _value_set(values: list) -> list:
    unique = {}
    for item in values:
        plain = _plain(item)
        unique.setdefault(_key(plain), plain)
    return [unique[key] for key in sorted(unique)]


def _text(value: object) -> object:
    return " ".join(value.split()).casefold() if isinstance(value, str) else _plain(value)


def _key(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
