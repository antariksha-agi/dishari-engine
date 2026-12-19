"""omitted_limit: a rupee limit the source states that no part of the rule uses.

The other checks read what the rule says. None of them notices a condition the model left out: a draft
of RBI-11 holding only the Aadhaar e-KYC condition passed every check, though the circular caps the
benefit at Rs 3 lakh per farmer. This check reads the other way, from the source to the rule.

It is deliberately narrow. It looks only at the text the compiler read (dishari/cut.py), and only for
an amount of money that limit wording introduces in the same sentence: "limit of Rs 3 lakh", "up to
Rs 25 lakh", "not exceeding Rs 2,00,000". An amount is used when it is a number in a condition, the
"from" of a declared conversion, or written in a note that leaves the point to an officer.

What it does not do: find an omitted limit that is not money (an age, a percentage, a yes/no
condition), tell whether an amount is used on the right field (field_unit does that), or prove that a
rule is complete. A pass means only that no such amount was left out.
"""

import re
from decimal import Decimal

from .cut import find_eligibility
from .verify_backup import _CURRENCY, _collapse, _declared_conversions, _numbers_in, _value_numbers, _walk

CHECK = "omitted_limit"
_SENTENCE = re.compile(r"(?<=[.!?;])(?<!Rs\.)(?<!No\.)\s+(?=[A-Z(])")
# The wording must lead straight to the amount: at most a few words ("limit of", "limit for loans is").
_LIMIT_LEAD = re.compile(
    r"(?:\b(?:sub-?\s?)?(?:limit|ceiling|cap|maximum)\s+(?:amount\s+)?(?:of|is|being|up\s?to)"
    r"|\bup\s?to(?:\s+(?:an?\s+)?(?:overall\s+|maximum\s+)*(?:limit\s+of)?)?"
    r"|\bnot\s+(?:be\s+)?(?:exceed(?:ing|s)?|(?:more|higher|greater)\s+than)"
    r"|\bdoes\s+not\s+exceed"
    r")\s*$", re.IGNORECASE)
# "25 (Twenty Five) lakh": the words repeat the figure and would hide the multiplier from it.
_SPELLED = re.compile(r"(\d)\s*\([A-Za-z][A-Za-z\s-]*\)\s*(?=(?:lakh|lac|crore))", re.IGNORECASE)
_MONEY_WORD = re.compile(r"^(?:lakhs?|lacs?|crores?)$", re.IGNORECASE)


def _text(value: object) -> str:
    return _SPELLED.sub(r"\1 ", _collapse(value))


def _money_limits(sentence: str) -> list[Decimal]:
    """Amounts of money in the sentence that limit wording introduces, in order."""
    found = []
    for start, end, value in _numbers_in(sentence.lower()):
        before = sentence[:start].rstrip()
        marker = re.search(r"(?:₹|\bRs\.?|\bINR)$", before, re.IGNORECASE)
        if not marker and not _MONEY_WORD.match(sentence[start:end].split()[-1]):
            continue
        lead = before[:marker.start()] if marker else before
        if value > 0 and _LIMIT_LEAD.search(lead.rstrip()):
            found.append(value)
    return found


def _used(envelope: dict) -> set[Decimal]:
    """Every number the rule uses, plus every number in a note that leaves a point to an officer."""
    found = {"leaves": [], "reviews": [], "malformed": [], "all_lists": []}
    _walk(envelope.get("rule"), 0, found)
    used = {Decimal(str(number)) for leaf, _ in found["leaves"] for number in _value_numbers(leaf.get("value"))}
    used |= {start for start, _ in _declared_conversions(envelope)}
    for note in _notes(envelope.get("rule")):
        used |= {value for _, _, value in _numbers_in(_CURRENCY.sub(" ", _text(note)).lower())}
    return used


def _notes(node: object) -> list[str]:
    if isinstance(node, list):
        return [text for item in node for text in _notes(item)]
    if not isinstance(node, dict):
        return []
    if "needs_human_review" in node or "discretion" in node:
        return [str(node.get(key) or "") for key in ("needs_human_review", "discretion", "source")]
    return [text for value in node.values() for text in _notes(value)]


def _rupees(value: Decimal) -> str:
    """Indian grouping: 300000 -> "Rs 3,00,000"."""
    whole, _, fraction = f"{value:f}".partition(".")
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    fraction = fraction.rstrip("0")
    return "Rs " + ",".join([*groups, tail]) + (f".{fraction}" if fraction else "")


def check_omitted_limits(envelope: dict, source_text: str) -> dict:
    """{"check", "passed", "detail"}: one failed item per amount, with the first sentence stating it."""
    used = _used(envelope)
    missing: dict[Decimal, str] = {}
    for line in (find_eligibility(source_text) or "").split("\n\n"):
        for sentence in _SENTENCE.split(_text(line)):
            for value in _money_limits(sentence):
                if value not in used:
                    missing.setdefault(value, sentence)
    detail = [{"status": "failed", "amount": int(value) if value == value.to_integral() else float(value),
               "sentence": sentence,
               "message": f"the source states a limit of {_rupees(value)} that no condition uses: "
                          f"'{_excerpt(sentence, value)}'"} for value, sentence in missing.items()]
    return {"check": CHECK, "passed": not detail, "detail": detail}


def _excerpt(sentence: str, value: Decimal, width: int = 110) -> str:
    """The words around the amount, so a long sentence still shows the limit itself."""
    spot = next((start for start, _, number in _numbers_in(sentence.lower()) if number == value), 0)
    start = max(0, spot - width // 2)
    if start:
        start = sentence.find(" ", start) + 1
    return ("..." if start else "") + sentence[start:start + width].rstrip() + (
        "..." if start + width < len(sentence) else "")
