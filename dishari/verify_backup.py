"""Deterministic backup verifier for compiled rule envelopes.

verify(envelope, source_text) returns the verification object that
dishari.db stores with a scheme (see db._pass_checks and db._CHECKS):

    {"status": "live" | "quarantined",
     "checks": [{"check": name, "passed": bool, "detail": str}, ...],
     "review_reasons": [...]}

All text comparisons use whitespace-collapsed text, so line breaks and
indentation in an extracted PDF do not matter.

The five checks:

schema             every leaf field is in contracts/registry.json and every
                   node is a recognised shape.
number_grounding   every number in a leaf value appears in that leaf's own
                   source sentence. Indian formats are normalised first:
                   1,20,000 / 1.2 lakh / 2 crore / Rs. / ₹ / small number words.
                   A value recorded as "to" in envelope["conversions"] counts
                   when its "from" value appears in that same sentence.
direction          for each number in a bound leaf (lt, lte, gt, gte, between),
                   the boundary wording next to that number in the leaf's own
                   source decides the operator. A bound may be stated either
                   as worded or as its exact negation (gte<->lt, gt<->lte),
                   because negation is polarity, which coverage and
                   structural_sanity judge. No clear wording means no opinion.
coverage           judged on the eligibility sections the compiler read
                   (dishari/cut.py). Every sentence with exclusion wording is
                   cited by a negated leaf (under an odd number of not nodes,
                   or using not_in under an even number) or a negated
                   needs_human_review node, unless it only opens an exclusion
                   list. Every item of a list under an exclusion lead-in
                   ("Exclusion Criteria:", "the following ... excluded:") that
                   a node cites must be cited under negation, because the
                   "not" lives in the lead-in, not the item.
structural_sanity  no two bounds on one field contradict within an all list.

Fail closed: number_grounding, direction and structural_sanity fail, and the
boundary and unit flags add a review reason, for any leaf whose value they cannot
read (an expression such as {"mul": [...]}, a string where a number is due, an
unknown operator). The reason starts "unsupported_value:". A value is never
skipped, because a skipped leaf would pass every check unexamined.

Outside the five checks, review reasons quarantine the rule without failing a
check, for what the text alone cannot settle:
  quote_in_source       a quoted sentence does not appear in the document
                        (grounding and direction read the quote, so a made-up
                        quote would otherwise ground its own numbers);
  boundary_unconfirmed  a bound's sentence has no wording saying whether the
                        number itself qualifies ("aged 60 years", "18-40");
  unit_mismatch         the number carries a unit the field does not use
                        (2 hectare into acres, per month into annual) and no
                        conversion is declared;
  unread_exclusion      exclusion sentences sit outside the sections the
                        compiler read, so coverage did not judge them;
  respectively_mismatch / respectively_unconfirmed
                        in "... to a single and group obligor shall not be
                        higher than 10 per cent and 15 per cent ...,
                        respectively" the k-th number goes with the k-th item
                        of the coordinated list (a shared head word is written
                        out: "single obligor", "group obligor"). The leaf's
                        field keywords must name that item; naming another
                        item is a mismatch, naming none (or finding no list)
                        is unconfirmed. In such a list one boundary wording
                        governs every number, so 15 takes "not be higher than"
                        from 10.
"""

import re
from bisect import bisect_right
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from . import registry
from .arithmetic import MUL_OPS, MulError, is_mul, parse_mul, parse_mul_for, percent
from .cut import find_eligibility
from .evaluate import traced_nodes


CHECK_ORDER = ("schema", "number_grounding", "direction", "coverage", "structural_sanity")

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_NUMERIC_OPS = frozenset({"lt", "lte", "gt", "gte", "between", "eq"})
_BOUND_OPS = frozenset({"lt", "lte", "gt", "gte"})
_NEGATION = {"gte": "lt", "lt": "gte", "gt": "lte", "lte": "gt"}

# --- number normalisation ---------------------------------------------------

_CURRENCY = re.compile(r"₹|\bRs\b\.?|\bINR\b", re.IGNORECASE)
_MULTIPLIERS = {"lakh": 100_000, "lakhs": 100_000, "lac": 100_000, "lacs": 100_000,
                "crore": 10_000_000, "crores": 10_000_000, "thousand": 1_000}
_UNITS = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
          "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen",
          "eighteen", "nineteen"]
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
         "seventy": 70, "eighty": 80, "ninety": 90}
_WORD_VALUES = {**{word: n for n, word in enumerate(_UNITS)}, **_TENS}
_DIGITS = r"(?<![\d.])\d[\d,]*(?:\.\d+)?"
_WORDS = (r"\b(?:" + "|".join(_TENS) + r")(?:[\s-](?:" + "|".join(_UNITS[1:10]) + r"))?\b"
          r"|\b(?:" + "|".join(sorted(_UNITS, key=len, reverse=True)) + r")\b")
_NUMBER_TOKEN = re.compile(
    rf"(?P<num>{_DIGITS}|{_WORDS})(?:\s*(?P<mult>{'|'.join(_MULTIPLIERS)})\b)?", re.IGNORECASE)


def _collapse(text: object) -> str:
    return " ".join(text.split()) if isinstance(text, str) else ""


def _normalise(text: object) -> str:
    """Collapse whitespace, lower-case and replace currency markers with a space."""
    return _collapse(_CURRENCY.sub(" ", _collapse(text))).lower()


def _to_number(token: str) -> Decimal | None:
    token = token.lower().strip().rstrip(",")
    if token[:1].isdigit():
        try:
            return Decimal(token.replace(",", ""))
        except InvalidOperation:
            return None
    parts = re.split(r"[\s-]+", token)
    return Decimal(sum(_WORD_VALUES[part] for part in parts))


def _numbers_in(text: str) -> list[tuple[int, int, Decimal]]:
    """(start, end, value) for each number in normalised text, multipliers applied."""
    found = []
    for match in _NUMBER_TOKEN.finditer(text):
        value = _to_number(match.group("num"))
        if value is None:
            continue
        if match.group("mult"):
            value *= _MULTIPLIERS[match.group("mult").lower()]
        found.append((match.start(), match.end(), value))
    return found


def _is_number(value: object) -> bool:
    return type(value) in (int, float)


# --- value shapes: fail closed ------------------------------------------------
# Every check that reads leaf values asks this first. A value it cannot read (an expression, a string
# where a number is due, a nested list) fails the check with a named reason; it is never skipped,
# because a skipped leaf would pass every check unexamined. The one expression it reads is a bank
# threshold {"mul": [coef, bank_field]} on lt/lte/gt/gte, and only one that arithmetic.parse_mul_for
# accepts; a mul on any other op, with a bad coef or a non-bank field, is still unsupported_value.

UNSUPPORTED_VALUE = "unsupported_value"
_SCALAR_OPS = frozenset({"lt", "lte", "gt", "gte", "eq"})
_LIST_OPS = frozenset({"in", "not_in"})


def _finite(value: object) -> bool:
    return _is_number(value) and value == value and value not in (float("inf"), float("-inf"))


def _readable_item(value: object, numeric: bool, ordered: bool) -> bool:
    """One operand: a finite number on a numeric field, else a string, or (for eq/in) a boolean."""
    if numeric:
        return _finite(value)
    if ordered:
        return _finite(value) or isinstance(value, str)
    return _finite(value) or isinstance(value, (str, bool))


def unreadable_value(leaf: dict, metadata: dict | None = None, fields: dict | None = None) -> str | None:
    """None when the checks can read leaf's value, else the reason, starting "unsupported_value:".

    metadata: the field's registry entry when known; a numeric field then needs numbers. Without
    it a number or a string is accepted (an ordered enum such as education_level uses strings).
    A mul threshold is read only with metadata: an unknown field is never given one. fields (the
    registry's {name: entry}) is where its bank field is looked up; default the loaded registry.
    """
    op, has_value, value = leaf.get("op"), "value" in leaf, leaf.get("value")
    if is_mul(value):
        problem = _mul_problem(leaf, metadata, fields)
        if problem is None:
            return None
        return (f"{UNSUPPORTED_VALUE}: {leaf.get('field')} {op}: value {repr(value)[:80]} is not one the "
                f"verifier can read; {problem}")
    numeric = isinstance(metadata, dict) and metadata.get("type") in ("integer", "decimal")
    expected = None
    if op == "is_true":
        if has_value:
            expected = "no value at all"
    elif op in _SCALAR_OPS:
        if not has_value or not _readable_item(value, numeric, op != "eq"):
            expected = "a number" if numeric else "a number or a single word"
    elif op == "between":
        if not (isinstance(value, list) and len(value) == 2
                and all(_readable_item(item, numeric, True) for item in value)):
            expected = "a list of two numbers" if numeric else "a list of two numbers or words"
    elif op in _LIST_OPS:
        if not (isinstance(value, list) and all(_readable_item(item, numeric, False) for item in value)):
            expected = "a list of numbers" if numeric else "a list of plain values"
    elif op == "issued_within":
        if not (_finite(value) and value >= 0 and float(value).is_integer()):
            expected = "a whole number of months"
    else:
        return f"{UNSUPPORTED_VALUE}: {leaf.get('field')} {op!r}: the operator is not one the verifier can read"
    if expected is None:
        return None
    shown = repr(value) if has_value else "(none)"
    return (f"{UNSUPPORTED_VALUE}: {leaf.get('field')} {op}: value {shown[:80]} is not one the verifier "
            f"can read; expected {expected}")


def _mul_problem(leaf: dict, metadata: dict | None, fields: dict | None) -> str | None:
    """Why a {"mul": ...} value is not a threshold the checks can read, or None if it is."""
    if leaf.get("op") not in MUL_OPS:
        return "a mul threshold is allowed only on lt, lte, gt and gte"
    try:
        _, name = parse_mul(leaf["value"])
        field = leaf.get("field")
        if not isinstance(field, str) or not isinstance(metadata, dict):
            return "a mul threshold needs a registered numeric field"
        if fields is not None:
            bank = fields.get(name)
        else:
            resolved = registry._resolve(name)
            bank = resolved[0] if resolved else None
        # The leaf's own entry last, so a mul on the bank field itself is refused as such.
        parse_mul_for(leaf["value"], field, {name: bank, field: metadata} if field != name else {name: bank})
    except MulError as error:
        return str(error)
    return None


def _leaf_metadata(leaf: dict) -> dict | None:
    resolved = registry._resolve(leaf.get("field"))
    return resolved[0] if resolved else None


def _unreadable(leaf: dict) -> str | None:
    return unreadable_value(leaf, _leaf_metadata(leaf))


def _value_numbers(value: object) -> list:
    if _is_number(value):
        return [value]
    if isinstance(value, list):
        return [item for item in value if _is_number(item)]
    return []


# --- tree walk --------------------------------------------------------------

def _walk(node: object, depth: int, found: dict) -> None:
    """Collect leaves (with not-depth), needs_human_review nodes, malformed nodes and all lists."""
    if not isinstance(node, dict):
        found["malformed"].append(node)
        return
    if "needs_human_review" in node:
        found["reviews"].append(node)
        found.setdefault("review_depths", []).append((node, depth))
        return
    if node.keys() == {"not"}:
        _walk(node["not"], depth + 1, found)
        return
    if node.keys() in ({"all"}, {"any"}):
        children = node.get("all", node.get("any"))
        if not isinstance(children, list):
            found["malformed"].append(node)
            return
        if "all" in node:
            found["all_lists"].append(children)
        for child in children:
            _walk(child, depth, found)
        return
    if node.keys() in ({"preference", "source"}, {"discretion", "source"}):
        return
    if "field" in node and "op" in node:
        found["leaves"].append((node, depth))
        return
    found["malformed"].append(node)


def _check(name: str, failures: list[str], ok: str) -> dict:
    return {"check": name, "passed": not failures, "detail": "; ".join(failures) if failures else ok}


# --- schema -----------------------------------------------------------------

def _schema(leaves: list, malformed: list) -> dict:
    failures = [f"field {leaf['field']!r} is not in contracts/registry.json"
                for leaf in leaves if not registry.is_registered(leaf["field"])]
    failures += [f"unrecognised rule node {node!r}" for node in malformed]
    failures += _mul_schema(leaves)
    return _check("schema", failures, f"all {len(leaves)} leaf fields are registered")


def _mul_schema(leaves: list) -> list[str]:
    """A bank field only inside {"mul": [coef, bank_field]} on lt/lte/gt/gte of a field in its unit."""
    fields = registry.load()["fields"]
    failures = []
    for leaf in leaves:
        field, op, value = leaf.get("field"), leaf.get("op"), leaf.get("value")
        if registry.is_bank_field(fields.get(field)):
            failures.append(f"field {field!r} is a bank profile field; it may appear only inside a mul threshold")
        if not isinstance(value, dict):
            continue
        try:
            if op not in ("lt", "lte", "gt", "gte"):
                raise MulError("a mul threshold is allowed only on lt, lte, gt and gte")
            parse_mul_for(value, field, fields)
        except MulError as exc:
            failures.append(f"{field} {op}: invalid threshold {value!r}: {exc}")
    return failures


# --- number grounding -------------------------------------------------------

def _declared_conversions(envelope: object) -> list[tuple[Decimal, Decimal]]:
    """(from, to) pairs from envelope["conversions"]; malformed entries are ignored."""
    items = envelope.get("conversions") if isinstance(envelope, dict) else None
    if not isinstance(items, list):
        return []
    return [(Decimal(str(item["from"])), Decimal(str(item["to"]))) for item in items
            if isinstance(item, dict) and _is_number(item.get("from")) and _is_number(item.get("to"))]


def quote_spans(quote: object, source_text: str) -> list[list[int]]:
    """Every [start, end) in the raw source_text where quote_in_source's match occurs.

    The match is the verifier's own: the whitespace-collapsed quote as a substring of the
    whitespace-collapsed document. Each occurrence (overlapping ones included) is mapped back to raw
    offsets; source_text[start:end] collapses to the quote. No occurrence is preferred over another."""
    needle = _collapse(quote)
    if not needle or not isinstance(source_text, str):
        return []
    runs, starts, position = [], [], 0  # non-whitespace runs: raw (start, end), and collapsed start
    index, length = 0, len(source_text)
    while index < length:
        if source_text[index].isspace():
            index += 1
            continue
        end = index
        while end < length and not source_text[end].isspace():
            end += 1
        runs.append((index, end))
        starts.append(position)
        position += end - index + 1
        index = end
    collapsed = " ".join(source_text[start:end] for start, end in runs)

    def raw(offset: int) -> int:  # a collapsed offset of a non-space character -> its raw offset
        run = bisect_right(starts, offset) - 1
        return runs[run][0] + offset - starts[run]

    spans, found = [], collapsed.find(needle)
    while found != -1:
        spans.append([raw(found), raw(found + len(needle) - 1) + 1])
        found = collapsed.find(needle, found + 1)
    return spans


def leaf_quotes(envelope: object, source_text: str) -> dict[str, list[list[int]]]:
    """{path: quote_spans(node's source)} for every leaf and note of the rule (paths as traced_nodes).
    [] where the quote is not in the text (possible only for a quarantined revision)."""
    rule = envelope.get("rule") if isinstance(envelope, dict) else None
    return {path: quote_spans(node.get("source"), source_text) for path, node in traced_nodes(rule)}


def _quote_in_source(nodes: list, full_source: str) -> dict:
    """Every quoted sentence (leaf or needs_human_review) must appear in the document.

    Grounding and direction read the quote, so a quote the model made up would
    otherwise ground its own numbers."""
    failures = []
    for node in nodes:
        quote = _collapse(node.get("source"))
        if not quote or quote not in full_source:
            name = node.get("field") or "needs_human_review"
            failures.append(f"{name}: quoted sentence does not appear in the document: {quote[:80]!r}")
    return _check("quote_in_source", failures, f"all {len(nodes)} quotes appear in the document")


_PERCENT_AFTER = re.compile(r"^\s*(?:%|per\s?cent(?![a-z])|percent(?:age)?(?![a-z]))")


def _percents_in(sentence: str) -> set:
    """Numbers in a normalised sentence written as a percentage ("15 per cent", "15%")."""
    return {value for _, end, value in _numbers_in(sentence) if _PERCENT_AFTER.match(sentence[end:end + 12])}


def _has_phrase(text: str, phrase: str) -> bool:
    words = r"\s+".join(re.escape(part) for part in phrase.lower().split())
    return re.search(rf"(?<![a-z0-9]){words}(?![a-z0-9])", text) is not None


def _mul_grounding(leaf: dict, keywords: dict) -> list[str]:
    """coef x 100 is written as a percentage in the leaf's own sentence, and the sentence names the bank field."""
    try:
        coef, bank_field = parse_mul(leaf.get("value"))
    except MulError:
        return []  # schema reports it
    sentence = _normalise(leaf.get("source"))
    failures = []
    share = percent(coef)
    if share not in _percents_in(sentence):
        failures.append(f"{leaf['field']} {leaf['op']}: {share} per cent (mul coef {coef}) is not written as a "
                        f"percentage in the leaf's own source sentence")
    words = keywords.get(bank_field, [])
    if not any(_has_phrase(sentence, word) for word in words):
        shown = ", ".join(repr(word) for word in words[:4]) or "no keywords registered"
        failures.append(f"{leaf['field']} {leaf['op']}: the sentence never names {bank_field} ({shown})")
    return failures


def _number_grounding(leaves: list, conversions: list) -> dict:
    failures = []
    if any(is_mul(leaf.get("value")) for leaf in leaves):
        keywords = registry.load_keywords()
        for leaf in leaves:
            if is_mul(leaf.get("value")) and not _unreadable(leaf):
                failures += _mul_grounding(leaf, keywords)
    for leaf in leaves:
        reason = _unreadable(leaf)
        if reason:
            failures.append(reason)
            continue
        in_sentence = {value for _, _, value in _numbers_in(_normalise(leaf.get("source")))}
        # A declared conversion grounds its "to" value only when its "from" value is in this sentence.
        in_sentence |= {to for frm, to in conversions if frm in in_sentence}
        for number in _value_numbers(leaf.get("value")):
            if Decimal(str(number)) not in in_sentence:
                failures.append(f"{leaf['field']} {leaf['op']}: {number} does not appear in the "
                                f"leaf's own source sentence or a declared conversion of it")
    return _check("number_grounding", failures,
                  "every number in a leaf value appears in that leaf's own source sentence")


# --- direction --------------------------------------------------------------

# Wording before a number, longest phrases first so "not more than" beats "more than".
_BEFORE_CUES = [
    ("not less than", "gte"), ("not more than", "lte"), ("not exceeding", "lte"),
    ("shall not exceed", "lte"), ("does not exceed", "lte"), ("not exceed", "lte"),
    ("in excess of", "gt"),
    ("not below", "gte"), ("not above", "lte"),
    ("not be higher than", "lte"), ("not higher than", "lte"),
    ("not be more than", "lte"), ("not be less than", "gte"),  # "shall not be more than 15 per cent"
    ("at least", "gte"), ("minimum", "gte"), ("min.", "gte"),
    ("more than", "gt"), ("greater than", "gt"), ("exceeding", "gt"),
    ("maximum", "lte"), ("max.", "lte"), ("up to", "lte"), ("upto", "lte"),
    ("less than", "lt"), ("below", "lt"), ("under", "lt"),
    ("above", None), ("over", None),  # bare: inclusive or exclusive is unclear
]
# Wording right after a number (and its unit words).
_AFTER_CUES = [("and above", "gte"), ("or above", "gte"), ("or more", "gte"),
               ("or less", "lte"), ("and below", "lte"), ("or below", "lte")]
_BEFORE_WINDOW = 6  # cue word plus up to five words, e.g. "minimum age of joining APY is 18"
_AFTER_WINDOW = 3   # unit words allowed between number and cue, e.g. "60 years of age and above"
_BEFORE_RE = re.compile(r"(?<![a-z])(" + "|".join(re.escape(p) for p, _ in _BEFORE_CUES) + r")(?![a-z])")
_AFTER_RE = re.compile(r"^(?:[^\s\d]+\s+){0,%d}?(" % _AFTER_WINDOW
                       + "|".join(re.escape(p) for p, _ in _AFTER_CUES) + r")(?![a-z])(?!\s+than\b)")
_BEFORE_OPS, _AFTER_OPS = dict(_BEFORE_CUES), dict(_AFTER_CUES)
# Text joining X and Y in "between X and Y": unit words, then and / to / a dash.
_BETWEEN_JOIN = re.compile(r"\s*(?:[^\s\d]+\s+){0,2}?(?:and|to|-)\s*")
_AMBIGUOUS = object()


def _cue_before(text: str):
    """The cue closest to the end of text (within the window), _AMBIGUOUS, or None."""
    words = text.split()
    window = " ".join(words[-_BEFORE_WINDOW:])
    best = None
    for match in _BEFORE_RE.finditer(window):
        if best is None or match.end() > best.end() or (
                match.end() == best.end() and match.start() < best.start()):
            best = match
    if best is None:
        return None
    op = _BEFORE_OPS[best.group(1)]
    return _AMBIGUOUS if op is None else op


def _cue_after(text: str) -> tuple[object, int]:
    """(cue op or None, length of text the cue used up)."""
    stripped = text.lstrip()
    match = _AFTER_RE.match(stripped)
    if not match:
        return None, 0
    return _AFTER_OPS[match.group(1)], len(text) - len(stripped) + match.end()


def _cues(sentence: str) -> list[tuple[Decimal, object]]:
    """(value, cue) for every number occurrence; cue is an op, _AMBIGUOUS or None."""
    numbers = _numbers_in(sentence)
    result, opens_between = [], []
    prev_end = 0
    for i, (start, end, value) in enumerate(numbers):
        next_start = numbers[i + 1][0] if i + 1 < len(numbers) else len(sentence)
        before, after = sentence[prev_end:start], sentence[end:next_start]
        after_cue, used = _cue_after(after)
        prev_end = end + used  # wording after this number is not the next number's cue
        near = " ".join(before.split()[-_BEFORE_WINDOW:])
        opens_between.append(bool(re.search(r"\bbetween\b", near)))
        if opens_between[i]:
            cue = "gte"  # lower end of "between X and Y"
        elif i and opens_between[i - 1] and _BETWEEN_JOIN.fullmatch(before):
            cue = "lte"  # upper end of "between X and Y"
        else:
            first, second = _cue_before(before), after_cue
            if first and second and first != second:
                cue = _AMBIGUOUS
            else:
                cue = first or second
            if (cue is None and i and isinstance(result[i - 1][1], str) and _LIST_JOIN.fullmatch(before)
                    and _RESPECTIVELY.search(sentence)):
                # "not be higher than 10 per cent and 15 per cent ..., respectively": one wording
                # governs every number of the list. Which number goes with which item is checked
                # separately (_respectively_flags).
                cue = result[i - 1][1]
        result.append((value, cue))
    return result


# --- "respectively" lists -----------------------------------------------------
# "exposure to a single and group obligor shall not be higher than 10 per cent and 15 per cent of
# its capital funds, respectively": the k-th number goes with the k-th item of the coordinated list.

_RESPECTIVELY = re.compile(r"\brespectively\b")
# Unit words, then a list connector, between two numbers of one list ("10 per cent and 15").
_LIST_JOIN = re.compile(r"\s*(?:[^\s\d]+\s+){0,2}?(?:and|or|,)\s*")
_ITEM = r"[a-z][a-z\u2019'-]*"
_NOT_ITEMS = frozenset({"respectively", "the", "a", "an", "of", "to", "for", "shall", "will", "be", "is", "are"})


def _number_lists(sentence: str) -> list[list[tuple[int, int, Decimal]]]:
    """Runs of two or more numbers joined only by unit words and and / or / a comma."""
    numbers = _numbers_in(sentence)
    runs, current = [], numbers[:1]
    for previous, number in zip(numbers, numbers[1:]):
        if _LIST_JOIN.fullmatch(sentence[previous[1]:number[0]]):
            current.append(number)
        else:
            runs.append(current)
            current = [number]
    runs.append(current)
    return [run for run in runs if len(run) >= 2]


def _coordinations(text: str, count: int) -> list[tuple[int, list[str]]]:
    """(position, items) of every "A and B" / "A, B and C" list of exactly count items in text.

    A shared head word is written once at the end ("single and group obligor"); it is added back to
    the earlier one-word items, giving ["single obligor", "group obligor"]."""
    word = rf"{_ITEM}(?:\s+{_ITEM})?"  # an item is one or two words
    middle = rf"(?:,\s+{word})" * (count - 2)
    pattern = re.compile(rf"\b({word}{middle}),?\s+(?:and|or)\s+({word})\b")
    found = []
    for match in pattern.finditer(text):
        items = [part.split() for part in match.group(1).split(",")] + [match.group(2).split()]
        # "a single" is the item "single"; "obligor respectively" is "obligor".
        items = [[w for i, w in enumerate(words) if not (w in _NOT_ITEMS and (i == 0 or i == len(words) - 1))]
                 for words in items]
        if not all(items):
            continue
        last = items[-1]
        head = f" {last[-1]}" if len(last) == 2 else ""
        found.append((match.start(), [" ".join(words) + (head if len(words) == 1 else "") for words in items[:-1]]
                      + [" ".join(last)]))
    return found


def _respectively_items(sentence: str, run: list) -> list[str] | None:
    """The items a list of numbers pairs with: the list between the numbers and "respectively", if
    there is one, else the nearest list before the numbers; None when there is no such list."""
    count, start, end = len(run), run[0][0], run[-1][1]
    tail = _RESPECTIVELY.search(sentence, end)
    after = _coordinations(sentence[end:tail.start()], count) if tail else []
    if after:
        return after[-1][1]
    before = _coordinations(sentence[:start], count)
    return before[-1][1] if before else None


def coordination_text(sentence: str) -> str:
    """The sentence plus each elided list item written out ("single and group obligor" adds
    "single obligor"), so a field keyword can be found in it."""
    extra = [item for count in (2, 3) for _, items in _coordinations(sentence, count) for item in items]
    return " | ".join([sentence, *extra])


def _respectively_flags(leaves: list) -> list[str]:
    """Review reasons for numbers in a "respectively" list whose pairing with the leaf's field is
    wrong (respectively_mismatch) or cannot be read from the text (respectively_unconfirmed)."""
    flags, keywords = [], None
    for leaf in leaves:
        sentence = _normalise(leaf.get("source"))
        if not _RESPECTIVELY.search(sentence):
            continue
        value, op = _mul_percent(leaf.get("value")), leaf.get("op")
        numbers = _value_numbers(value)
        for number in numbers:
            wanted = Decimal(str(number))
            runs = [run for run in _number_lists(sentence) if any(n == wanted for _, _, n in run)]
            if not runs:
                continue
            run = runs[0]
            k = [n for _, _, n in run].index(wanted)
            keywords = registry.load_keywords() if keywords is None else keywords
            words = keywords.get(leaf.get("field"), [])
            items = _respectively_items(sentence, run)
            where = f"{leaf.get('field')} {op} {number}"
            if items is None or not words:
                flags.append(f"respectively_unconfirmed: {where}: cannot tell which item of the "
                             f"'respectively' list {number} belongs to")
                continue
            hits = [j for j, item in enumerate(items) if any(_has_phrase(item, word) for word in words)]
            if hits == [k]:
                continue
            if hits and k not in hits:
                flags.append(f"respectively_mismatch: {where}: in the 'respectively' list {number} goes with "
                             f"{items[k]!r}, but the field is named by {items[hits[0]]!r}")
            else:
                flags.append(f"respectively_unconfirmed: {where}: {number} goes with {items[k]!r}, which "
                             f"does not name {leaf.get('field')}")
    return flags


def _mul_percent(value: object) -> object:
    """For a mul threshold, the percentage its sentence states (its boundary wording sits next to it)."""
    if is_mul(value):
        try:
            share = percent(parse_mul(value)[0])
        except MulError:
            return None
        return int(share) if share == share.to_integral_value() else float(share)
    return value


def _cue_for(value: Decimal, cues: list) -> object:
    """The single clear cue for a value, or None if absent or ambiguous."""
    found = {cue for number, cue in cues if number == value and cue is not None}
    if len(found) != 1 or _AMBIGUOUS in found:
        return None
    return found.pop()


def _direction(leaves: list) -> dict:
    failures, cued = [], 0
    for leaf in leaves:
        reason = _unreadable(leaf)
        if reason:
            failures.append(reason)
            continue
        op, value = leaf.get("op"), leaf.get("value")
        value = _mul_percent(value)
        if op in _BOUND_OPS and _is_number(value):
            expected = [(value, op, {op, _NEGATION[op]})]
        elif op == "between" and isinstance(value, list) and len(value) == 2 and all(map(_is_number, value)):
            expected = [(value[0], "low end of between", {"gte"}), (value[1], "high end of between", {"lte"})]
        else:
            continue
        cues = _cues(_normalise(leaf.get("source")))
        for number, role, allowed in expected:
            cue = _cue_for(Decimal(str(number)), cues)
            if cue is None:
                continue
            cued += 1
            if cue not in allowed:
                failures.append(f"{leaf['field']} {op} {number}: source wording next to {number} "
                                f"means {cue}, which does not fit the {role}")
    ok = (f"boundary wording matches the operator for all {cued} cued numbers"
          if cued else "no clear boundary wording")
    return _check("direction", failures, ok)


# --- coverage ---------------------------------------------------------------

_EXCLUSION = re.compile(r"\bnot (?:be )?eligible\b|\bineligible\b|\bnot be entitled\b|\bexcluded\b"
                        r"|\bdisqualified\b", re.IGNORECASE)


def _negated(leaf: dict, depth: int) -> bool:
    return (depth % 2 == 1) != (leaf.get("op") == "not_in")


_LEAD_CUE = re.compile(r"\bexclu\w*|\bnot (?:be )?eligible\b|\bineligible\b|\bdisqualif\w*|\bshall not\b"
                       r"|\bwill not\b|\bnot (?:be )?entitled\b", re.IGNORECASE)
_ENUM = re.compile(r"^\s*(?:\(?(?:\d{1,2}|[ivxlc]{1,5}|[a-z])[.)]|[-\u2022*\u2013\u25cf\u25aa])\s+", re.IGNORECASE)
_SUBSECTION = re.compile(r"^\s*\d+\.\d+\s|^\s*\d+\s{2,}\S")
_MAX_ITEMS_LINES = 60


def _is_lead_in(line: str, previous: str) -> bool:
    """A line that opens an exclusion list: ends in ':' with exclusion wording on it or the line before,
    or a short heading naming exclusions."""
    text = line.strip()
    if not text:
        return False
    if text.endswith((":", ":-")) and _LEAD_CUE.search(previous + " " + text):
        return True
    return len(text.split()) <= 6 and re.search(r"\bexclusions?\b", text, re.IGNORECASE) is not None


def _exclusion_lists(source_text: str) -> tuple[list, list]:
    """(lead-in texts, item texts) for lists that sit under an exclusion lead-in. The negation of such
    an item lives in its lead-in, not in the item's own wording."""
    lines = source_text.replace("\x0c", "\n").split("\n")
    lead_ins, items = [], []
    i, previous = 0, ""
    while i < len(lines):
        line = lines[i]
        if not _is_lead_in(line, previous):
            if line.strip():
                previous = line
            i += 1
            continue
        lead_ins.append(_collapse(previous + " " + line))
        lead_ins.append(_collapse(line))
        j, current, found_items = i + 1, None, []
        while j < len(lines) and j - i <= _MAX_ITEMS_LINES:
            text = lines[j]
            if not text.strip():
                j += 1
                continue
            if _SUBSECTION.match(text) or (j > i + 1 and _is_lead_in(text, lines[j - 1])):
                break
            if _ENUM.match(text):
                if current:
                    found_items.append(current)
                current = _ENUM.sub("", text, count=1)
            elif current is not None:
                current += " " + text
            else:
                current = text
                found_items.append(current)
                current = None
            j += 1
        if current:
            found_items.append(current)
        items += [_collapse(t) for t in found_items if len(_collapse(t)) >= 12]
        previous, i = line, j
    return lead_ins, items


def _cites(quote: str, text: str) -> bool:
    if not quote or not text:
        return False
    return text in quote or (len(quote) >= 12 and quote in text)


def _coverage(leaves_with_depth: list, reviews_with_depth: list, source: str, source_text: str = "") -> dict:
    """Exclusion polarity.

    1. Every sentence with exclusion wording is cited by a negated leaf or a negated
       needs_human_review node (under an odd number of not nodes), unless it is only the
       lead-in of an exclusion list, whose items carry the content.
    2. Every item of a list under an exclusion lead-in that a node cites must be cited
       under negation: the "not" lives in the lead-in, not the item.
    """
    cited = [(_collapse(leaf.get("source")), _negated(leaf, depth)) for leaf, depth in leaves_with_depth]
    cited += [(_collapse(node.get("source")), depth % 2 == 1) for node, depth in reviews_with_depth]
    lead_ins, items = _exclusion_lists(source_text) if source_text else ([], [])
    sentences = [s for s in _SENTENCE_END.split(source) if _EXCLUSION.search(s)]
    failures = []
    for sentence in sentences:
        bare = _ENUM.sub("", sentence, count=1)  # quotes usually omit list numbering like "(v)"
        citing = [negated for quote, negated in cited if sentence in quote or (len(bare) >= 12 and bare in quote)]
        if not citing:
            if any(lead and (lead in sentence or sentence in lead) for lead in lead_ins):
                continue
            if items and any(item in sentence for item in items):
                continue
            failures.append(f"no leaf or review node covers: {sentence!r}")
        elif not any(citing):
            failures.append(f"exclusion cited only by non-negated leaves or review nodes: {sentence!r}")
    for item in items:
        citing = [negated for quote, negated in cited if _cites(quote, item)]
        if citing and not any(citing):
            failures.append(f"exclusion-list item cited without negation: {item!r}")
    return _check("coverage", failures,
                  f"{len(sentences)} exclusion sentences and {len(items)} exclusion-list items have correct polarity")


# --- structural sanity ------------------------------------------------------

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


def _structural_sanity(all_lists: list, leaves: list = ()) -> dict:
    """leaves: every leaf of the rule. One whose value cannot be read fails the check, wherever it
    sits, because its bounds could contradict others unseen."""
    failures = [reason for reason in map(_unreadable, leaves) if reason]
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


# --- review flags: what the text cannot settle goes to a person ---------------
# These add review reasons (the rule is quarantined) without changing the five
# checks, so the shared contract stays as it is.

def _boundary_flags(leaves: list, conversions: list) -> list:
    """A bound whose sentence has no wording saying whether the number itself
    qualifies ("60 years", "18-40") cannot be checked; ask a person to confirm it."""
    flags = []
    back = {to: frm for frm, to in conversions}
    for leaf in leaves:
        reason = _unreadable(leaf)
        if reason:
            flags.append(reason)
            continue
        op, value = leaf.get("op"), _mul_percent(leaf.get("value"))
        if op in _BOUND_OPS and _is_number(value):
            numbers = [value]
        elif op == "between" and isinstance(value, list) and len(value) == 2 and all(map(_is_number, value)):
            numbers = value
        else:
            continue
        cues = _cues(_normalise(leaf.get("source")))
        present = {value for value, _ in cues}
        for number in numbers:
            n = Decimal(str(number))
            source_n = n if n in present else back.get(n)
            if source_n is None or source_n not in present:
                continue  # not in the sentence: number grounding already reports it
            if _cue_for(source_n, cues) is None:
                flags.append(f"boundary_unconfirmed: {leaf.get('field')} {op} {number}: the sentence does not "
                             f"say whether {number} itself qualifies")
    return flags


_UNIT_CONFLICTS = {
    "acres": re.compile(r"^\W{0,3}(?:[a-z.]+\s+){0,1}(?:hectares?|ha)\b"),
    "rupees_per_year": re.compile(r"^\W{0,3}(?:[a-z/.-]+\s+){0,2}(?:per\s+month|monthly|a\s+month|p\.\s?m\.?|/-?\s*p\.?m)\b"),
    "years": re.compile(r"^\W{0,3}(?:[a-z.]+\s+){0,1}(?:months?|days?)\b"),
}


def _unit_flags(leaves: list, conversions: list) -> list:
    """The number in the sentence carries a unit the field does not use (2 hectare
    into an acres field, Rs 10,000 per month into an annual field) and no
    conversion is declared."""
    flags = []
    converted = {frm for frm, _ in conversions}
    for leaf in leaves:
        reason = _unreadable(leaf)
        if reason:
            flags.append(reason)
            continue
        resolved = registry._resolve(leaf.get("field"))
        unit = resolved[0].get("unit") if resolved else None
        pattern = _UNIT_CONFLICTS.get(unit)
        value = leaf.get("value")
        if pattern is None or value is None:
            continue
        values = value if isinstance(value, list) else [value]
        wanted = {Decimal(str(v)) for v in values if _is_number(v)}
        sentence = _normalise(leaf.get("source"))
        for start, end, number in _numbers_in(sentence):
            if number in wanted and number not in converted and pattern.match(sentence[end:end + 40]):
                flags.append(f"unit_mismatch: {leaf.get('field')} ({unit}) takes {number} from "
                             f"{sentence[max(0, start - 10):end + 25].strip()!r} with no declared conversion")
    return flags


def _unread_exclusion_flags(nodes: list, full_source: str, read_source: str) -> list:
    """Exclusion sentences outside the sections the compiler read: coverage does
    not judge them, so a person is told they exist."""
    if read_source == full_source:
        return []
    quotes = [_collapse(node.get("source")) for node in nodes]
    unread = [s for s in _SENTENCE_END.split(full_source)
              if _EXCLUSION.search(s) and s not in read_source and not any(s in q for q in quotes)]
    if not unread:
        return []
    shown = "; ".join(repr(s[:90]) for s in unread[:3])
    more = f" (+{len(unread) - 3} more)" if len(unread) > 3 else ""
    return [f"unread_exclusion: {len(unread)} exclusion sentence(s) outside the sections the compiler read: "
            f"{shown}{more}"]


# --- verify -----------------------------------------------------------------

def verify(envelope: dict, source_text: str) -> dict:
    """Run the five checks on envelope["rule"] against source_text.

    Quotes are matched against the whole document. Coverage reads only the
    eligibility sections the compiler read (the same deterministic cut in
    dishari/cut.py), so it judges the compiler on the text it was given.
    """
    full_source = _collapse(source_text)
    read_text = find_eligibility(source_text) or source_text
    source = _collapse(read_text)
    found = {"leaves": [], "reviews": [], "malformed": [], "all_lists": []}
    rule = envelope.get("rule") if isinstance(envelope, dict) else None
    _walk(rule, 0, found)
    leaves = [leaf for leaf, _ in found["leaves"]]

    checks = [
        _schema(leaves, found["malformed"]),
        _number_grounding(leaves, _declared_conversions(envelope)),
        _direction(leaves),
        _coverage(found["leaves"], found.get("review_depths", []), source, read_text),
        _structural_sanity(found["all_lists"], leaves),
    ]
    review_reasons = [check["check"] for check in checks if not check["passed"]]
    quotes = _quote_in_source(leaves + found["reviews"], full_source)
    if not quotes["passed"]:
        review_reasons.append(f"quote_in_source: {quotes['detail']}")
    conversions = _declared_conversions(envelope)
    review_reasons += _boundary_flags(leaves, conversions)
    review_reasons += _unit_flags(leaves, conversions)
    review_reasons += _respectively_flags(leaves)
    review_reasons += _unread_exclusion_flags(leaves + found["reviews"], full_source, source)
    review_reasons += [f"needs_human_review: {_collapse(node['needs_human_review'])}" for node in found["reviews"]]
    # The boundary and unit flags name the same unreadable value: keep each such reason once.
    # Other reasons are left exactly as before, repeats included.
    seen: set[str] = set()
    review_reasons = [reason for reason in review_reasons
                      if not reason.startswith(UNSUPPORTED_VALUE + ":") or not (reason in seen or seen.add(reason))]
    return {
        "status": "live" if not review_reasons else "quarantined",
        "checks": checks,
        "review_reasons": review_reasons,
    }
