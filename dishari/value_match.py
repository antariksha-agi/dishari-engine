"""Value layer: yes/no and category values of a compiled rule must match their own sentence.

check_value_match(envelope, source_text) returns

    {"check": "value_mismatch", "passed": bool,
     "detail": [{"status": "failed" | "undetermined", "kind": "yes_no" | "category", "leaf": ...,
                 "path": ..., "message": ..., "source": ...}, ...]}

The five core checks and field_unit read numbers only, so "e-KYC completed = no" quoted from "e-KYC is
mandatory" passed all of them. On a model's draft a failed item is promoted to a review reason and
quarantines the rule (dishari.advisories); on an officer's revision it is only shown.

yes_no     The value compared is the one the rule really asks for: is_true, eq and in, flipped once per
           `not` above the leaf, because "must not be a taxpayer" compiles to not(is_true). The sentence
           is read only where it names the field (contracts/value_words.json "names", else the words of
           the field's label), and gives one of
               positive   mandatory, must, shall, is required, completed, eligible ...
               negative   the field itself is negated ("no savings account"), or those it describes are
                          refused ("an income-tax payer is not eligible")
               optional   "is not mandatory", "exempted from"
           Two negatives make a positive: "no benefit without e-KYC" requires e-KYC. A sentence that
           never names the field, has no such wording, or has a "not" that belongs to something else is
           "undetermined", never failed. So is a negated leaf in one branch of an `any`: "if X then Y"
           compiles to any[not X, Y], where X is a trigger and not a requirement.
category   The value, or one value of a list, must be in the sentence as a whole word, or one of its
           synonyms must (contracts/value_words.json "synonyms"). Words inside a longer phrase for a
           different value do not count: "post graduate" is pg, not ug.

What it cannot see: a list with one right value and one wrong one passes, and so does a category word
that is in the sentence for another reason. Pure: no network, no LLM, no clock.
"""

import re

from . import registry
from .boundary import _describe, _leaves
from .verify_backup import _collapse, unreadable_value

CHECK = "value_mismatch"
YES_NO, CATEGORY = "yes_no", "category"
_CATEGORY_TYPES = frozenset({"enum", "string"})

# --- reading a yes/no sentence -------------------------------------------------------------------

_GRANT = (r"(?:eligible|entitled|granted|given|paid|sanctioned|disbursed|allowed|permitted|considered|covered|"
          r"admitted|available|receive|avail|get|apply|join|claim|benefit|extend|lend|grant|provide|sanction|"
          r"disburse|qualify)\b")
_OPTIONAL = re.compile(
    r"\bnot (?:be )?(?:mandatory|compulsory|required|necessary|essential)\b|\boptional\b|\bexempt(?:ed|ion)?\b")
_FIRM = re.compile(r"\bnot be (?:waived|relaxed|dispensed with)\b")  # "e-KYC shall not be waived"
_REFUSED = re.compile(
    rf"\bineligible\b|\b(?:shall |will |must |should |may |can )?not (?:be )?{_GRANT}|\bcannot (?:be )?{_GRANT}"
    r"|\b(?:(?:shall|will|must|should) be )?(?:excluded|disqualified|debarred)\b|\bdisqualif\w*|\bexclusions?\b")
_NEGATIVE = re.compile(r"\b(?:not|no|without|never|neither|nor|cannot|unless|until|except|other than|excluding)\b")
_CONDITION = frozenset({"without", "unless", "until"})
_STRONG = re.compile(
    r"\bmandatory\b|\bmandatorily\b|\bcompulsor(?:y|ily)\b|\bmust\b(?! not)|\brequired\b|\bnecessary\b|\bessential\b")
_WEAK = re.compile(
    r"\bshall\b(?! not)|\bshould\b(?! not)|\bcompleted\b|\beligible\b|\bentitled\b|\bavailable (?:to|for)\b|\bopen to\b")
# "shall be restricted to one member of the family" sets a limit; "shall" there affirms nothing.
_LIMITING = re.compile(r"\b(?:restricted|limited|confined)\b")
# What may stand between the field and a "not" that negates it: "e-KYC has not been", not "having no house".
_LINK = re.compile(r"(?:\s|\b(?:is|are|was|were|be|been|has|have|had|do|does|did|status)\b)*")
_SENTENCE_BREAK = re.compile(r"(?<!\brs)(?<!\bno)(?<!\bviz)\.\s+|;")
_MAX_GAP = 3  # words between a "not" and the field it negates: "not be an income taxpayer"
# Label words that do not identify a field.
_GENERIC = frozenset("a an the of or and to in on for by with has have is are been this that ever already "
                     "completed complete holds previously received among accounts account bank".split())


def _plain(text: object) -> str:
    """Lower-case, whitespace collapsed, hyphens and dashes as spaces ("e-KYC" -> "e kyc")."""
    return _collapse(re.sub(r"[-\u2010-\u2015]", " ", _collapse(text))).lower()


def _spans(text: str, phrase: str) -> list[tuple[int, int]]:
    """Whole-word occurrences of phrase in plain text, a plural s/es allowed; not after "non"."""
    words = r"\s+".join(re.escape(part) for part in _plain(phrase).split())
    if not words:
        return []
    return [match.span() for match in re.finditer(rf"(?<![a-z0-9])(?<!\bnon ){words}(?:e?s)?(?![a-z0-9])", text)]


def _names(field: str, label: str, names: dict) -> list[str]:
    """Phrases that name a yes/no field; a field without its own (an extension) uses its label's words."""
    if names.get(field):
        return names[field]
    return [word for word in re.findall(r"[a-z0-9]+", _plain(label)) if len(word) > 2 and word not in _GENERIC]


def _outside(pattern: re.Pattern, text: str, taken: list) -> list[re.Match]:
    return [match for match in pattern.finditer(text)
            if not any(start < match.end() and match.start() < end for start, end in taken)]


def _negates(text: str, start: int, end: int, mentions: list) -> bool:
    """The negative word at [start, end) belongs to a mention of the field."""
    for first, last in mentions:
        if end <= first:
            gap = text[end:first]
            if "," not in gap and len(gap.split()) <= _MAX_GAP:
                return True
        elif last <= start and _LINK.fullmatch(text[last:start]):
            return True
    return False


def _read_part(text: str, mentions: list) -> tuple[str, str] | None:
    """(positive | negative | optional, the words that say so) for one sentence naming the field, or None."""
    optional = _OPTIONAL.search(text)
    if optional:
        return "optional", optional.group(0)
    firm = _FIRM.search(text)
    taken = [firm.span()] if firm else []
    refused = _outside(_REFUSED, text, taken)
    taken += [match.span() for match in refused]
    own, other = [], []
    for match in _outside(_NEGATIVE, text, taken):
        (own if _negates(text, *match.span(), mentions) else other).append(match)
    strong = [firm] if firm else _outside(_STRONG, text, taken)
    if other:
        # "No loan shall be disbursed without e-KYC": the two negatives cancel. Any other stray "not"
        # belongs to something else in the sentence, so the sentence is not clear about this field.
        if len(other) == len(own) == 1 and not refused and own[0].group(0) in _CONDITION:
            return "positive", f"{other[0].group(0)} ... {own[0].group(0)}"
        return None
    if len(own) > 1:
        return None
    if own and refused:
        return "positive", f"{own[0].group(0)} ... {refused[0].group(0)}"
    if own:
        return "negative", own[0].group(0)
    if refused:
        return None if strong else ("negative", refused[0].group(0))
    if strong:
        return "positive", strong[0].group(0)
    weak = [] if _LIMITING.search(text) else _outside(_WEAK, text, taken)
    return ("positive", weak[0].group(0)) if weak else None


def read_yes_no(sentence: str, names: list[str]) -> tuple[str | None, str]:
    """What the sentence says about a yes/no field: (reading, wording), or (None, why it is unclear)."""
    named, readings = False, []
    for part in _SENTENCE_BREAK.split(_plain(sentence)):
        mentions = [span for name in names for span in _spans(part, name)]
        if mentions:
            named = True
            readings.append(_read_part(part, mentions))
    if not named:
        return None, "the sentence does not name it"
    clear = [reading for reading in readings if reading]
    if not clear:
        return None, "the sentence has no clear wording either way"
    if len({kind for kind, _ in clear}) > 1:
        return None, "the sentence has wording both ways"
    return clear[0]


def _required(leaf: dict, depth: int) -> bool | None:
    """The one yes/no value the rule accepts from this leaf, `not` nodes applied; None if not exactly one."""
    op, value = leaf.get("op"), leaf.get("value")
    if op == "is_true":
        accepted = {True}
    elif op == "eq" and isinstance(value, bool):
        accepted = {value}
    elif op in ("in", "not_in") and isinstance(value, list) and all(isinstance(item, bool) for item in value):
        accepted = set(value) if op == "in" else {True, False} - set(value)
    else:
        return None
    if depth % 2:
        accepted = {True, False} - accepted
    return accepted.pop() if len(accepted) == 1 else None


def _is_trigger(path: str) -> bool:
    """A `not` somewhere below an `any`: the leaf is the "if" of an if-then, not a requirement."""
    _, found, after = path.partition(".any[")
    return bool(found) and ".not" in after


def _yes_no(path: str, leaf: dict, depth: int, label: str, sentence: str, names: dict) -> tuple[str, str] | None:
    required = _required(leaf, depth)
    if required is None:
        return "undetermined", f"{label}: the condition does not ask for one yes/no value"
    if _is_trigger(path):
        return "undetermined", f"{label}: not checked, it is one side of an either/or condition"
    kind, wording = read_yes_no(sentence, _names(leaf["field"], label, names))
    asked = "yes" if required else "no"
    if kind is None:
        return "undetermined", f"{label} = {asked} could not be confirmed: {wording}"
    if not required and kind == "optional":
        return "undetermined", f"{label} = no could not be confirmed: the sentence says \"{wording}\""
    if required == (kind == "positive"):
        return None
    meaning = {"positive": "yes", "negative": "no", "optional": "not required"}[kind]
    return "failed", (f"the rule requires {label} = {asked}; the sentence says \"{wording}\", "
                      f"which means {meaning}")


# --- categories ------------------------------------------------------------------------------------

def _is_code(value: str) -> bool:
    """SC, ST, WB: matched as written, so "ST" is not found in "1 st April"."""
    return len(value) <= 3 and value.isupper()


def _mentions(sentence: str, value: str, synonyms: list[str]) -> list[tuple[int, int]]:
    """Spans in the plain sentence of the value itself (underscores as spaces) or of a synonym."""
    text = _plain(sentence)
    if _is_code(value):
        cased = _collapse(re.sub(r"[-\u2010-\u2015]", " ", sentence))
        own = [match.span() for match in re.finditer(rf"(?<![A-Za-z0-9]){re.escape(value)}s?(?![A-Za-z0-9])", cased)]
    else:
        own = _spans(text, value.replace("_", " "))
    return own + [span for word in synonyms for span in _spans(text, word)]


def _category(leaf: dict, depth: int, metadata: dict, label: str, sentence: str,
              synonyms: dict) -> tuple[str, str] | None:
    value = leaf.get("value")
    values = [item for item in (value if isinstance(value, list) else [value]) if isinstance(item, str)]
    if not values:
        return "undetermined", f"{label}: the condition has no category to look for"
    candidates = dict.fromkeys([*metadata.get("allowed_values", []), *synonyms, *values])
    found = {item: _mentions(sentence, item, synonyms.get(item, [])) for item in candidates}

    def stands(item: str) -> bool:
        """At least one mention is not part of a longer phrase for another value."""
        return any(not any(other != item and start <= first and last <= end and end - start > last - first
                           for other, spans in found.items() for start, end in spans)
                   for first, last in found[item])

    if any(stands(item) for item in values):
        return None
    shown = " or ".join(item.replace("_", " ") for item in values)
    others = [item.replace("_", " ") for item in candidates if item not in values and stands(item)]
    verb = "excludes" if (depth % 2 == 1) != (leaf["op"] == "not_in") else "requires"
    says = f"the sentence says {', '.join(others)}" if others else "the sentence does not mention it"
    return "failed", f"the rule {verb} {label} = {shown}; {says}"


# --- entry point -----------------------------------------------------------------------------------

def _resolve(data: dict, name: object) -> tuple[dict, str] | None:
    """(metadata, label) of a base, extension or document field in data."""
    if not isinstance(name, str):
        return None
    if name in data["fields"]:
        return data["fields"][name], data["fields"][name]["label"]
    namespace, _, document = name.partition(".")
    if namespace in data["document_fields"] and document in data["documents"]:
        metadata = data["document_fields"][namespace]
        return metadata, metadata["label"].replace("{document}", document.replace("_", " "))
    return None


def check_value_match(envelope: dict, source_text: str = "", *, data: dict | None = None,
                      words: dict | None = None) -> dict:
    """Run the value layer. data is the parsed registry; words {"names": ..., "synonyms": ...}."""
    data = registry.load() if data is None else data
    words = registry.load_value_words(data) if words is None else words
    found: list = []
    _leaves(envelope.get("rule") if isinstance(envelope, dict) else None, "rule", 0, found)
    detail = []
    for path, leaf, depth in found:
        resolved = _resolve(data, leaf.get("field"))
        if resolved is None:
            continue  # the schema check reports an unregistered field
        metadata, label = resolved
        kind = YES_NO if metadata["type"] == "boolean" else CATEGORY if metadata["type"] in _CATEGORY_TYPES else None
        if kind is None or unreadable_value(leaf, metadata, data["fields"]):
            continue  # numbers and dates are other checks' job; field_unit fails a value no check can read
        sentence = _collapse(leaf.get("source"))
        if kind == YES_NO:
            result = _yes_no(path, leaf, depth, label, sentence, words["names"])
        else:
            result = _category(leaf, depth, metadata, label, sentence, words["synonyms"].get(leaf["field"], {}))
        if result is not None:
            status, message = result
            detail.append({"status": status, "kind": kind, "leaf": _describe(path, leaf), "path": path,
                           "message": message, "source": sentence})
    return {"check": CHECK, "passed": not any(item["status"] == "failed" for item in detail), "detail": detail}
