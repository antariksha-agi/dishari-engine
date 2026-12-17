"""The one piece of arithmetic a rule may contain: a threshold relative to a bank fact.

Grammar, exactly: the value of an lt / lte / gt / gte leaf may be

    {"mul": [coef, bank_field]}

coef        a JSON number, 0 < coef <= 1, at most 4 decimal places (15 per cent is 0.15)
bank_field  a registered field with "scope": "bank" (capital_funds_inr), whose unit family is the
            leaf field's unit family

The threshold is coef x the bank fact, computed with Decimal exactly and never rounded. Nothing
else: no nesting, no other operator, no bank field as a leaf's own "field". Pure.
"""

from decimal import Decimal, InvalidOperation
from math import isfinite

from .registry import is_bank_field, unit_family

MUL = "mul"
MUL_OPS = frozenset({"lt", "lte", "gt", "gte"})
MAX_COEF_PLACES = 4


class MulError(ValueError):
    """A value shaped like {"mul": ...} that breaks the grammar."""


def is_mul(value: object) -> bool:
    """Shape only: a JSON object whose single key is "mul"."""
    return isinstance(value, dict) and value.keys() == {MUL}


def exact(value: int | float | Decimal) -> Decimal:
    """A JSON number as the Decimal it is written as (0.15 -> Decimal("0.15"), never binary noise)."""
    return value if isinstance(value, Decimal) else Decimal(str(value))


def parse_mul(value: object) -> tuple[Decimal, str]:
    """(coef, bank field name) of a well-formed mul value. Raise MulError otherwise.

    Checks the grammar only; parse_mul_for checks the field against a registry.
    """
    if not is_mul(value):
        raise MulError("A threshold must be {\"mul\": [coef, bank_field]}.")
    items = value[MUL]
    if not isinstance(items, list) or len(items) != 2:
        raise MulError("mul takes exactly [coef, bank_field].")
    coef, name = items
    if type(coef) not in (int, float) or (type(coef) is float and not isfinite(coef)):
        raise MulError("mul coef must be a number.")
    try:
        number = exact(coef)
    except InvalidOperation:
        raise MulError("mul coef must be a number.") from None
    if not (0 < number <= 1):
        raise MulError("mul coef must be above 0 and at most 1.")
    if number != number.quantize(Decimal(1).scaleb(-MAX_COEF_PLACES)):
        raise MulError(f"mul coef may have at most {MAX_COEF_PLACES} decimal places.")
    if not isinstance(name, str) or not name:
        raise MulError("mul bank_field must be a field name.")
    return number, name


def parse_mul_for(value: object, field_name: str, fields: dict) -> tuple[Decimal, str]:
    """parse_mul plus registry checks: bank_field is a bank field, numeric, in the leaf field's unit family."""
    coef, name = parse_mul(value)
    bank = fields.get(name)
    if not is_bank_field(bank):
        raise MulError(f"mul bank_field {name} is not a bank profile field.")
    leaf = fields.get(field_name)
    if leaf is None or is_bank_field(leaf) or leaf.get("type") not in ("integer", "decimal"):
        raise MulError("A mul threshold applies only to a numeric applicant or account field.")
    family = unit_family(leaf.get("unit"))
    if family is None or family != unit_family(bank.get("unit")):
        raise MulError(f"{field_name} and {name} must be in the same unit.")
    return coef, name


def threshold(coef: Decimal, bank_value: int | float | Decimal) -> Decimal:
    """coef x bank_value, exact."""
    return coef * exact(bank_value)


def decimal_text(number: Decimal) -> str:
    """Plain digits, no exponent, no trailing zeros: Decimal("1500000.00") -> "1500000". Never rounded."""
    text = format(number.normalize(), "f")
    return "0" if text in ("-0", "") else text


def percent(coef: Decimal) -> Decimal:
    """The coefficient as the percentage a circular writes (0.15 -> 15, 0.1 -> 10, never 1E+1)."""
    share = (coef * 100).normalize()
    return share.quantize(Decimal(1)) if share == share.to_integral_value() else share


def mul_leaves(node: object) -> list[dict]:
    """Every leaf whose value is a mul, at any depth, in rule order."""
    found, stack = [], [node]
    while stack:
        current = stack.pop()
        if not isinstance(current, dict):
            continue
        if "field" in current and "op" in current:
            if is_mul(current.get("value")):
                found.append(current)
        elif current.keys() == {"not"}:
            stack.append(current["not"])
        else:
            for key in ("all", "any"):
                if isinstance(current.get(key), list):
                    stack.extend(reversed(current[key]))
    return found


def bank_fields_used(node: object) -> list[str]:
    """Bank fields named by mul thresholds, each once, in rule order."""
    names = []
    for leaf in mul_leaves(node):
        items = leaf["value"][MUL]
        if isinstance(items, list) and len(items) == 2 and isinstance(items[1], str) and items[1] not in names:
            names.append(items[1])
    return names
