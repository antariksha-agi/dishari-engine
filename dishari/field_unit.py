"""Field and unit advisory for numeric leaves of a compiled rule envelope.

check_field_unit(envelope, source_text) returns

    {"check": "field_unit", "passed": bool,
     "detail": [{"status": "failed" | "undetermined", "kind": ..., "leaf": ..., "path": ...,
                 "message": ..., "source": ...}, ...]}

It is an advisory: it never decides live or quarantined. For each numeric leaf
(lt, lte, gt, gte, eq, between on an integer or decimal field):

wrong_field    the field has keywords (contracts/field_keywords.json, plus any
               "keywords" in the registry) and the leaf's own sentence contains
               none of them: the number may sit on the wrong field.
unit_mismatch  the field has a "unit" and the leaf's number in its sentence
               carries a different one: hectares beside an acres field,
               Rs / lakh / crore beside a non-rupee field, years beside a
               non-years field. A value reached through a declared conversion
               is not judged, because the conversion is the stated unit change.

Before numbers are read, digit grouping split by text extraction is rejoined
("Rs. 1, 20,000/-", "2,00, 000"): only a well-formed grouped number with some
commas spaced and some not, so a list such as "18, 40" is left alone.

unsupported_value  the leaf's value is not one this check can read (an expression
               such as {"mul": [...]}, a string where a number is due): failed, never skipped.

A field without keywords, or without a unit, is "undetermined" for that half,
never a failure. A number with no unit word beside it gives no unit verdict.
Pure: no network, no LLM, no clock; registry files are read only when the
caller does not pass them.
"""

import re
from decimal import Decimal

from . import registry
from .arithmetic import MulError, is_mul, parse_mul
from .boundary import _describe, _leaves
<<<<<<< HEAD
from .verify_backup import _CURRENCY, _collapse, _declared_conversions, _is_number, _numbers_in, coordination_text
=======
from .verify_backup import (UNSUPPORTED_VALUE, _CURRENCY, _collapse, _declared_conversions, _is_number,
                            _numbers_in, unreadable_value)
>>>>>>> main

_NUMERIC_OPS = frozenset({"lt", "lte", "gt", "gte", "eq", "between"})
_NUMERIC_TYPES = frozenset({"integer", "decimal"})
_CURRENCY_MARK = "₹"

# Unit word right after a number. An optional "and 65" / "to 40" / "-64" lets the lower end of
# a range take the unit written after the upper end ("18 to 40 years").
_RANGE_GAP = r"(?:\s*(?:and|to|-)\s*\d[\d,.]*)?"
_UNIT_AFTER = [
    ("years", r"(?:years?|yrs?)(?![a-z])"),
    ("months", r"months?(?![a-z])"),
    ("days", r"days?(?![a-z])"),
    ("hectares", r"(?:hectares?|ha)(?![a-z])"),
    ("acres", r"acres?(?![a-z])"),
    ("percent", r"(?:%|per\s?cent(?![a-z])|percent(?:age)?(?![a-z]))"),
    ("inr", r"(?:/-|rupees?(?![a-z]))"),
]
_UNIT_AFTER_RE = [(unit, re.compile(r"^" + _RANGE_GAP + r"\s*" + pattern)) for unit, pattern in _UNIT_AFTER]
_MULTIPLIER = re.compile(r"\b(?:lakhs?|lacs?|crores?)\b")
_UNIT_WORDS = {"years": "years", "months": "months", "days": "days", "hectares": "hectares",
               "acres": "acres", "percent": "percent", "inr": "rupees", "count": "a count"}


# A digit-group run with commas, where text extraction may have put spaces around some commas:
# "1, 20,000", "2,00, 000", "1 ,50,000".
_GROUP_RUN = re.compile(r"(?<![\d.,])\d{1,3}(?:\s*,\s*\d{2,3})+(?![\d.]|\s*,\s*\d)")


def _join_group(match: re.Match) -> str:
    text = match.group(0)
    separators = re.findall(r"\s*,\s*", text)
    groups = re.split(r"\s*,\s*", text)
    spaced = [sep != "," for sep in separators]
    middle = groups[1:-1]
    grouped = len(groups[-1]) == 3 and (
        (all(len(g) == 2 for g in middle) and len(groups[0]) <= 2)  # Indian: 1,20,000 / 12,34,567
        or all(len(g) == 3 for g in middle))                        # Western: 120,000 / 1,234,567
    # Join only a run that is a well-formed grouped number and is split: some commas spaced, some
    # not. "18, 400" (every comma spaced) stays a list; "1,20,000" needs nothing.
    if grouped and any(spaced) and not all(spaced):
        return ",".join(groups)
    return text


def join_split_numbers(text: str) -> str:
    """Remove the stray spaces PDF extraction leaves inside Indian / Western digit grouping."""
    return _GROUP_RUN.sub(_join_group, text)


def _sentence_text(sentence: str) -> str:
    """Lower-cased, whitespace-collapsed, every currency marker replaced by one ₹ token,
    split digit groups joined ("Rs. 1, 20,000/-" -> "₹ 1,20,000/-")."""
    return join_split_numbers(_collapse(_CURRENCY.sub(f" {_CURRENCY_MARK} ", _collapse(sentence))).lower())


def _has_word(text: str, word: str) -> bool:
    phrase = r"\s+".join(re.escape(part) for part in word.lower().split())
    return re.search(rf"(?<![a-z0-9]){phrase}(?![a-z0-9])", text) is not None


def _units_beside(text: str, value: Decimal) -> list[str]:
    """Unit families written beside each occurrence of value in the sentence."""
    found = []
    for start, end, number in _numbers_in(text):
        if number != value:
            continue
        if _CURRENCY_MARK in text[max(0, start - 3):start] or _MULTIPLIER.search(text[start:end]):
            found.append("inr")
            continue
        after = text[end:end + 40]
        for unit, pattern in _UNIT_AFTER_RE:
            if pattern.match(after):
                found.append(unit)
                break
    return found


def _numeric_values(leaf: dict) -> list:
    if leaf.get("op") not in _NUMERIC_OPS:
        return []
    value = leaf.get("value")
    if _is_number(value):
        return [value]
    if isinstance(value, list) and value and all(map(_is_number, value)):
        return value
    return []


def _entry(status, kind, path, leaf, message, sentence):
    return {"status": status, "kind": kind, "leaf": _describe(path, leaf), "path": path,
            "message": message, "source": sentence}


def _mul_entries(path: str, leaf: dict, data: dict, keywords: dict) -> list[dict]:
    """A threshold {"mul": [coef, bank_field]}: the leaf's sentence must name its own field, and the
    field must be in the bank field's unit (rupees against capital funds). The percentage itself is
    number grounding's job (it must be written as a percentage beside the bank field's name)."""
    sentence = _collapse(leaf.get("source"))
    field = leaf.get("field")
    metadata = data["fields"].get(field) if isinstance(field, str) else None
    try:
        _, bank_name = parse_mul(leaf["value"])
    except MulError:
        return []  # the schema check reports a malformed threshold
    bank = data["fields"].get(bank_name)
    if metadata is None or bank is None:
        return [_entry("undetermined", "field", path, leaf, "field is not a registered base field", sentence)]
    entries = []
    text = coordination_text(_sentence_text(sentence))
    words = keywords.get(field, [])
    if not words:
        entries.append(_entry("undetermined", "wrong_field", path, leaf,
                              f"{field} has no keywords, so the field cannot be checked against the sentence",
                              sentence))
    elif not any(_has_word(text, word) for word in words):
        shown = ", ".join(repr(word) for word in words[:4])
        entries.append(_entry("failed", "wrong_field", path, leaf,
                              f"threshold may be on the wrong field: the sentence never names {field} "
                              f"(no {shown}{', ...' if len(words) > 4 else ''})", sentence))
    unit, bank_unit = registry.unit_family(metadata.get("unit")), registry.unit_family(bank.get("unit"))
    if unit is None or unit != bank_unit:
        entries.append(_entry("failed", "unit_mismatch", path, leaf,
                              f"unit mismatch: {field} is in {_UNIT_WORDS.get(unit, unit)}, but the threshold "
                              f"is a share of {bank_name}, in {_UNIT_WORDS.get(bank_unit, bank_unit)}", sentence))
    return entries


def check_field_unit(envelope: dict, source_text: str = "", *, data: dict | None = None,
                     keywords: dict | None = None) -> dict:
    """Run the field/unit advisory. data is the parsed registry, keywords {field: words}."""
    data = registry.load() if data is None else data
    keywords = registry.load_keywords(data) if keywords is None else keywords
    rule = envelope.get("rule") if isinstance(envelope, dict) else None
    converted = {to for _, to in _declared_conversions(envelope)}

    found = []
    _leaves(rule, "rule", 0, found)
    detail = []
    for path, leaf, _ in found:
<<<<<<< HEAD
        if is_mul(leaf.get("value")):
            detail += _mul_entries(path, leaf, data, keywords)
            continue
        values = _numeric_values(leaf)
        if not values:
            continue
=======
>>>>>>> main
        sentence = _collapse(leaf.get("source"))
        field = leaf.get("field")
        metadata = data["fields"].get(field) if isinstance(field, str) else None
        reason = unreadable_value(leaf, metadata)
        if reason:  # fail closed: a value this check cannot read is never skipped
            detail.append(_entry("failed", UNSUPPORTED_VALUE, path, leaf, reason, sentence))
            continue
        values = _numeric_values(leaf)
        if not values:
            continue
        if metadata is None:
            detail.append(_entry("undetermined", "field", path, leaf, "field is not a registered base field",
                                 sentence))
            continue
        if metadata.get("type") not in _NUMERIC_TYPES:
            continue
        text = _sentence_text(sentence)
        words = keywords.get(field, [])
        unit = registry.unit_family(metadata.get("unit"))
        named = coordination_text(text)

        if not words:
            detail.append(_entry("undetermined", "wrong_field", path, leaf,
                                 f"{field} has no keywords, so the field cannot be checked against the sentence",
                                 sentence))
        elif not any(_has_word(named, word) for word in words):
            shown = ", ".join(repr(word) for word in words[:4])
            detail.append(_entry("failed", "wrong_field", path, leaf,
                                 f"number may be on the wrong field: the sentence never names {field} "
                                 f"(no {shown}{', ...' if len(words) > 4 else ''})", sentence))

        if unit is None:
            detail.append(_entry("undetermined", "unit_mismatch", path, leaf,
                                 f"{field} has no unit, so the number's unit cannot be checked", sentence))
            continue
        for number in values:
            value = Decimal(str(number))
            if value in converted:
                continue
            clashes = [found_unit for found_unit in _units_beside(text, value) if found_unit != unit]
            if clashes:
                detail.append(_entry("failed", "unit_mismatch", path, leaf,
                                     f"unit mismatch: {field} is in {_UNIT_WORDS.get(unit, unit)}, but the "
                                     f"sentence gives {number} in {_UNIT_WORDS[clashes[0]]}", sentence))
    return {"check": "field_unit", "passed": not any(item["status"] == "failed" for item in detail),
            "detail": detail}
