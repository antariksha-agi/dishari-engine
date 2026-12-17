"""Boundary and polarity probes for compiled rule envelopes.

check_boundary(envelope, source_text) returns

    {"check": "boundary", "passed": bool, "detail": [failed probe, ...],
     "undetermined": [leaf the text cannot judge, ...]}

It is not one of verify_backup's five checks; wiring it into the verifier
comes later.

Every leaf is evaluated on its own, wrapped in the `not` nodes above it, with
the existing evaluate(). Isolation means sibling leaves and `any` branches
cannot hide or fake a verdict; the `not` wrappers stay because they decide the
leaf's polarity.

Three kinds of probe:

bound      each numeric bound (lt, lte, gt, gte, both ends of between) is
           probed at value-1, value, value+1 (age through a date of birth that
           lands exactly on that age at the reference date). The expected
           verdict comes from the boundary wording next to the number in the
           leaf's own sentence (verify_backup's cue table: maximum, up to, not
           more than, below, minimum, at least, not less than, ...). When the
           sentence is an exclusion, the wording names the excluded side, so
           the expectation flips.
exclusion  a non-numeric leaf that is negated or whose sentence is an
           exclusion gets one applicant who triggers it (must be
           not_eligible) and one who does not (must be eligible).
polarity   a leaf whose own sentence uses exclusion wording ("not eligible",
           "shall not", "excluded", "except", ...), or that is an item of an
           exclusion list in the source, must be negated: under an odd number
           of `not` nodes, or not_in under an even number.

A leaf with no wording to judge it by is "undetermined", never passed. A leaf
whose value the probes cannot read (an expression such as {"mul": [...]}, a
string where a number is due) is a failure of kind "unsupported_value".
Pure: no network, no LLM, no clock; output depends only on the inputs.
"""

import copy
import re
from datetime import date
from decimal import Decimal

from . import registry
from .arithmetic import MulError, is_mul, parse_mul, percent, threshold
from .cut import find_eligibility
from .evaluate import InvalidApplicantInput, UnsupportedRuleError, evaluate
<<<<<<< HEAD
from .verify_backup import (_BEFORE_CUES, _ENUM, _SUBSECTION, _collapse, _cue_for, _cues,
                            _declared_conversions, _is_number, _normalise)
=======
from .verify_backup import (UNSUPPORTED_VALUE, _ENUM, _SUBSECTION, _collapse, _cue_for, _cues,
                            _declared_conversions, _is_number, _normalise, unreadable_value)
>>>>>>> main

# Used only when the envelope has no reference_date; a constant, so runs are repeatable.
FALLBACK_DATE = "2025-01-01"
# Bank fact used to probe a {"mul": [coef, bank_field]} threshold. Any value works; 10 crore makes
# every threshold (coef has at most 4 decimal places) a whole number, so +-1 probes are exact.
PROBE_BANK_VALUE = 100_000_000

_BOUND_OPS = {"lt": lambda v, b: v < b, "lte": lambda v, b: v <= b,
              "gt": lambda v, b: v > b, "gte": lambda v, b: v >= b}
_EXCLUSION_WORDS = re.compile(
    r"\bnot (?:be )?eligible\b|\bineligible\b|\bshall not\b|\bexclu(?:ded|des|ding|sions?)\b"
    r"|\bexcept\b|\bdisqualif\w*|\bnot (?:be )?entitled\b", re.IGNORECASE)
# A list lead-in must itself say exclusion ("Exclusion Criteria:-"); a "Notes:" line after
# "will not be reduced" does not open an exclusion list.
_LEAD_WORDS = re.compile(r"\bexclu\w*|\bineligib\w*|\bnot (?:be )?eligible\b|\bdisqualif\w*", re.IGNORECASE)
_AFFIRMS = re.compile(r"\beligible\b", re.IGNORECASE)
# "shall not" that opens a negated bound the cue table reads ("shall not be higher than 15 per cent")
# is bound wording, not an exclusion: the cue already carries the "not".
_NEGATED_CUES = "|".join(re.escape(phrase) for phrase, _ in _BEFORE_CUES if phrase.startswith("not "))
_BOUND_NOT = re.compile(rf"\bshall (?=(?:{_NEGATED_CUES})(?![a-z]))", re.IGNORECASE)
_MAX_ITEM_LINES = 60


def _is_lead(line):
    text = line.strip()
    return bool(_LEAD_WORDS.search(text)) and (
        text.endswith((":", ":-")) or (len(text.split()) <= 6 and re.search(r"\bexclusions?\b", text, re.I)))


def _exclusion_items(text):
    """Item texts of lists under an exclusion lead-in. The items' negation lives in the lead-in."""
    lines = text.replace("\x0c", "\n").split("\n")
    items, i = [], 0
    while i < len(lines):
        if not _is_lead(lines[i]):
            i += 1
            continue
        j, current = i + 1, None
        while j < len(lines) and j - i <= _MAX_ITEM_LINES:
            line = lines[j]
            if not line.strip():
                j += 1
                continue
            if _SUBSECTION.match(line) or _is_lead(line):
                break
            if _ENUM.match(line):
                if current:
                    items.append(current)
                current = _ENUM.sub("", line, count=1)
            elif current is not None:
                current += " " + line
            else:
                items.append(line)
            j += 1
        if current:
            items.append(current)
        i = j
    return [_collapse(item) for item in items if len(_collapse(item)) >= 12]


def _is_listed(sentence, items):
    """The sentence is an exclusion-list item, and does not itself affirm eligibility."""
    if len(sentence) < 12 or (_AFFIRMS.search(sentence) and not _EXCLUSION_WORDS.search(sentence)):
        return False
    return any(item == sentence or item.startswith(sentence) or item in sentence for item in items)


# --- tree walk ----------------------------------------------------------------

def _leaves(node, path, depth, out):
    """(path, leaf, not-depth) for every field/op leaf, in document order."""
    if not isinstance(node, dict) or "needs_human_review" in node:
        return
    if node.keys() == {"not"}:
        _leaves(node["not"], path + ".not", depth + 1, out)
    elif node.keys() in ({"all"}, {"any"}):
        key = "all" if "all" in node else "any"
        if isinstance(node[key], list):
            for i, child in enumerate(node[key]):
                _leaves(child, f"{path}.{key}[{i}]", depth, out)
    elif "field" in node and "op" in node:
        out.append((path, node, depth))


def _describe(path, leaf):
    value = f" {leaf['value']!r}" if "value" in leaf else ""
    return f"{path}: {leaf['field']} {leaf['op']}{value}"


# --- evaluation ---------------------------------------------------------------

def _isolated(leaf, depth, facts, on, bank=None):
    """Verdict of the leaf alone under its `not` wrappers, or None if the facts are invalid."""
    rule = copy.deepcopy(leaf)
    for _ in range(depth):
        rule = {"not": rule}
    day = on.isoformat()
    try:
        return evaluate(facts, {"rule": rule, "reference_date": day}, day, bank)["verdict"]
    except InvalidApplicantInput:
        return None


def _dob_for_age(age, on):
    """A date of birth whose age is exactly `age` on `on` (birthday falls on `on`)."""
    year = on.year - age
    try:
        return date(year, on.month, on.day).isoformat()
    except ValueError:  # 29 Feb in a non-leap year: born 28 Feb, birthday already passed on 29 Feb
        return date(year, 2, 28).isoformat()


def _facts_for(leaf, value, on):
    metadata, _ = registry._resolve(leaf["field"])
    source_field = metadata.get("derived_from")
    if source_field:  # age: supplied as a date of birth
        if type(value) is not int or value < 0:
            return None
        return {source_field: _dob_for_age(value, on)}
    return {leaf["field"]: value}


def _verdict(eligible):
    return "eligible" if eligible else "not_eligible"


# --- probes -------------------------------------------------------------------

def _bound_probes(leaf, depth, path, excluded_side, conversions, on):
    """(failures, undetermined, number of probes run) for a numeric bound leaf."""
    op, value, sentence = leaf["op"], leaf["value"], leaf["source"]
    if op == "between":
        ends = [(value[0], "gte"), (value[1], "lte")]  # (bound, op the evaluator applies)
    else:
        ends = [(value, op)]
    metadata, _ = registry._resolve(leaf["field"])
    integer = metadata.get("type") == "integer"
    cues = _cues(_normalise(sentence))
    back = {to: frm for frm, to in conversions}
    failures, undetermined, run = [], [], 0
    for bound, end_op in ends:
        number = Decimal(str(bound))
        cue = _cue_for(number, cues)
        if cue is None and number in back:
            cue = _cue_for(back[number], cues)
        if cue is None:
            undetermined.append({"leaf": _describe(path, leaf), "bound": bound,
                                 "reason": "no direction word next to this number in the leaf's sentence",
                                 "source": sentence})
            continue
        for step in (-1, 0, 1):
            probe = bound + step
            if integer:
                probe = int(probe)
            if op == "between" and (probe > value[1] if end_op == "gte" else probe < value[0]):
                continue  # this probe would judge the other end of the range, not this one
            facts = _facts_for(leaf, probe, on)
            actual = _isolated(leaf, depth, facts, on) if facts is not None else None
            if actual is None:
                continue  # outside the field's valid range
            run += 1
            inside = _BOUND_OPS[cue](probe, bound)
            expected = _verdict(inside != excluded_side)
            if actual != expected:
                failures.append({"kind": "bound", "leaf": _describe(path, leaf), "probe": probe,
                                 "facts": facts, "expected": expected, "actual": actual,
                                 "wording": cue, "source": sentence})
    return failures, undetermined, run


def _mul_probes(leaf, depth, path, excluded_side, on):
    """(failures, undetermined, probes run) for a threshold {"mul": [coef, bank_field]}.

    The direction comes from the wording beside the percentage ("not more than 15 per cent of its
    capital funds"); the field is probed around coef x PROBE_BANK_VALUE."""
    try:
        coef, bank_name = parse_mul(leaf["value"])
    except MulError:
        return [], [{"leaf": _describe(path, leaf), "reason": "malformed mul threshold", "source": leaf["source"]}], 0
    share = percent(coef)
    cue = _cue_for(share, _cues(_normalise(leaf["source"])))
    if cue is None:
        return [], [{"leaf": _describe(path, leaf), "bound": f"{share} per cent of {bank_name}",
                     "reason": "no direction word next to this percentage in the leaf's sentence",
                     "source": leaf["source"]}], 0
    limit = threshold(coef, PROBE_BANK_VALUE)
    metadata, _ = registry._resolve(leaf["field"])
    integer = metadata.get("type") == "integer"
    bank = {bank_name: PROBE_BANK_VALUE}
    failures, run = [], 0
    for step in (-1, 0, 1):
        probe = limit + step
        probe = int(probe) if integer else float(probe)
        facts = {leaf["field"]: probe}
        actual = _isolated(leaf, depth, facts, on, bank)
        if actual is None:
            continue
        run += 1
        expected = _verdict(_BOUND_OPS[cue](probe, limit) != excluded_side)
        if actual != expected:
            failures.append({"kind": "bound", "leaf": _describe(path, leaf), "probe": probe, "facts": facts,
                             "bank": bank, "expected": expected, "actual": actual, "wording": cue,
                             "source": leaf["source"]})
    return failures, [], run


def _other_value(metadata, taken):
    """A valid value for the field that is not in `taken`, or None."""
    kind = metadata.get("type")
    if kind == "boolean":
        rest = [v for v in (False, True) if v not in taken]
    elif kind == "enum":
        rest = [v for v in metadata.get("allowed_values", []) if v not in taken]
    elif kind in ("integer", "decimal"):
        numbers = [t for t in taken if _is_number(t)]
        rest = [max(numbers) + 1] if numbers else []
    else:
        rest = []
    return rest[0] if rest else None


def _trigger_pair(leaf):
    """(value inside the excluded set, value outside it) for a set/boolean leaf, or None.

    The excluded set is where the leaf's positive form holds; not_in's positive form is in."""
    metadata, _ = registry._resolve(leaf["field"])
    op, value = leaf["op"], leaf.get("value")
    if op == "is_true":
        return (True, False) if metadata.get("type") == "boolean" else None
    if op == "eq":
        taken = [value]
    elif op in ("in", "not_in") and isinstance(value, list) and value:
        taken = value
    else:
        return None
    other = _other_value(metadata, taken)
    return None if other is None else (taken[0], other)


def _exclusion_probes(leaf, depth, path, on):
    pair = _trigger_pair(leaf)
    if pair is None:
        return None
    failures = []
    for value, triggers in zip(pair, (True, False)):
        facts = _facts_for(leaf, value, on)
        actual = _isolated(leaf, depth, facts, on) if facts is not None else None
        if actual is None:
            return None
        expected = _verdict(not triggers)
        if actual != expected:
            failures.append({"kind": "exclusion", "leaf": _describe(path, leaf),
                             "probe": "trigger" if triggers else "non-trigger", "facts": facts,
                             "expected": expected, "actual": actual, "source": leaf["source"]})
    return failures


# --- entry point --------------------------------------------------------------

def _numeric_bound(leaf):
    op, value = leaf.get("op"), leaf.get("value")
    if op in _BOUND_OPS:
        return _is_number(value)
    return op == "between" and isinstance(value, list) and len(value) == 2 and all(map(_is_number, value))


def check_boundary(envelope: dict, source_text: str) -> dict:
    rule = envelope.get("rule") if isinstance(envelope, dict) else None
    raw_date = envelope.get("reference_date") if isinstance(envelope, dict) else None
    on_text = raw_date if isinstance(raw_date, str) else FALLBACK_DATE
    on = date.fromisoformat(on_text)
    conversions = _declared_conversions(envelope)
    list_items = _exclusion_items(find_eligibility(source_text) or source_text)

    found = []
    _leaves(rule, "rule", 0, found)
    detail, undetermined, probes = [], [], 0
    for path, leaf, depth in found:
        sentence = _collapse(leaf.get("source"))
        leaf = dict(leaf, source=sentence)
        if registry._resolve(leaf["field"]) is None:
            undetermined.append({"leaf": _describe(path, leaf), "reason": "field is not registered",
                                 "source": sentence})
            continue
        reason = unreadable_value(leaf, registry._resolve(leaf["field"])[0])
        if reason:  # fail closed: no probe can be built for a value this check cannot read
            detail.append({"kind": UNSUPPORTED_VALUE, "leaf": _describe(path, leaf), "probe": "structure",
                           "reason": reason, "source": sentence})
            continue
        negated = (depth % 2 == 1) != (leaf["op"] == "not_in")
        worded = bool(_EXCLUSION_WORDS.search(_BOUND_NOT.sub("", sentence)))
        listed = not worded and _is_listed(sentence, list_items)
        exclusion = worded or listed

        try:
            if exclusion and not negated:
                why = "exclusion wording" if worded else "an item of an exclusion list"
                detail.append({"kind": "polarity", "leaf": _describe(path, leaf), "probe": "structure",
                               "expected": "negated (under a not)", "actual": "not negated",
                               "reason": f"the leaf's sentence is {why}", "source": sentence})
            if leaf["op"] in _BOUND_OPS and is_mul(leaf.get("value")):
                failed, unsure, run = _mul_probes(leaf, depth, path, exclusion, on)
                detail += failed
                undetermined += unsure
                probes += run
            elif _numeric_bound(leaf):
                failed, unsure, run = _bound_probes(leaf, depth, path, exclusion, conversions, on)
                detail += failed
                undetermined += unsure
                probes += run
            elif negated or exclusion:
                if not exclusion:
                    undetermined.append({"leaf": _describe(path, leaf), "source": sentence,
                                         "reason": "negated, but its sentence has no exclusion wording"})
                    continue
                failed = _exclusion_probes(leaf, depth, path, on)
                if failed is None:
                    undetermined.append({"leaf": _describe(path, leaf), "source": sentence,
                                         "reason": "no trigger / non-trigger applicant for this operator"})
                    continue
                detail += failed
                probes += 2
        except UnsupportedRuleError as exc:
            undetermined.append({"leaf": _describe(path, leaf), "reason": f"evaluator rejects leaf: {exc}",
                                 "source": sentence})

    return {"check": "boundary", "passed": not detail, "detail": detail,
            "undetermined": undetermined, "probes": probes, "reference_date": on_text}
