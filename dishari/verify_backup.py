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

Outside the five checks, a quoted sentence (leaf or needs_human_review) that
does not appear in the document adds a quote_in_source review reason, which
quarantines the rule: grounding and direction read the quote, so a made-up
quote would otherwise ground its own numbers.
"""

import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from . import registry
from .cut import find_eligibility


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
    return _check("schema", failures, f"all {len(leaves)} leaf fields are registered")


# --- number grounding -------------------------------------------------------

def _declared_conversions(envelope: object) -> list[tuple[Decimal, Decimal]]:
    """(from, to) pairs from envelope["conversions"]; malformed entries are ignored."""
    items = envelope.get("conversions") if isinstance(envelope, dict) else None
    if not isinstance(items, list):
        return []
    return [(Decimal(str(item["from"])), Decimal(str(item["to"]))) for item in items
            if isinstance(item, dict) and _is_number(item.get("from")) and _is_number(item.get("to"))]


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


def _number_grounding(leaves: list, conversions: list) -> dict:
    failures = []
    for leaf in leaves:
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
    ("not below", "gte"), ("not above", "lte"),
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
        result.append((value, cue))
    return result


def _cue_for(value: Decimal, cues: list) -> object:
    """The single clear cue for a value, or None if absent or ambiguous."""
    found = {cue for number, cue in cues if number == value and cue is not None}
    if len(found) != 1 or _AMBIGUOUS in found:
        return None
    return found.pop()


def _direction(leaves: list) -> dict:
    failures, cued = [], 0
    for leaf in leaves:
        op, value = leaf.get("op"), leaf.get("value")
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
        _structural_sanity(found["all_lists"]),
    ]
    review_reasons = [check["check"] for check in checks if not check["passed"]]
    quotes = _quote_in_source(leaves + found["reviews"], full_source)
    if not quotes["passed"]:
        review_reasons.append(f"quote_in_source: {quotes['detail']}")
    review_reasons += [f"needs_human_review: {_collapse(node['needs_human_review'])}" for node in found["reviews"]]
    return {
        "status": "live" if not review_reasons else "quarantined",
        "checks": checks,
        "review_reasons": review_reasons,
    }
