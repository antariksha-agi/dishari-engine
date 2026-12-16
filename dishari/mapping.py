"""A bank's own export layout -> registry fields: suggest, confirm, save as a template, apply.

Pure and deterministic: no network, clock, model or logging. Suggestions read column names and the
*patterns* of up to SAMPLE_ROWS local values (is it a date? a whole number with Indian commas? a short
code?). No suggestion, reason or error ever contains a cell value: errors name rows and columns only.

suggest_mapping() ranks up to three fields per column with reasons and a status:
  confident  the best field leads the next by at least AMBIGUOUS_GAP,
  ambiguous  a human must choose (close scores, or a loan amount whose name does not say which),
  unmapped   nothing scores at least MIN_SCORE.
validate_template() checks a human-confirmed template against the registry; apply_template() turns
an export into the canonical CSV that batch.parse_book() reads. "files" is a list so joins can follow;
for now a template has exactly one file, role "primary".
"""

import csv
import io
import json
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from math import isfinite
from pathlib import Path
from typing import NamedTuple

from .batch import FALSE_TEXT, ID_COLUMN, TRUE_TEXT, column_types

KEYWORDS_PATH = Path(__file__).resolve().parents[1] / "contracts" / "field_keywords.json"

# Frozen on the build layouts (cbs_style, coop_excel) before the held-out pair was scored.
SAMPLE_ROWS = 20
MIN_SCORE = 0.40
AMBIGUOUS_GAP = 0.15
NAME_WEIGHT, VALUE_WEIGHT = 0.7, 0.3
KEYWORD_BONUS = 0.1
GENERIC_WEIGHT = 0.4      # tokens such as "date", "id", "amount" say little on their own
SYNONYM_CREDIT = 0.6      # "customer" -> person is a weaker match than the word itself
PREFIX_CREDIT = 0.8       # "inc" -> income
CANDIDATE_FLOOR = 0.2
TOP_K = 3
MAX_ERRORS = 50
MAX_ENUM_CODES = 12

DATE_FORMATS = {
    "DD-MM-YYYY": (re.compile(r"([0-9]{2})-([0-9]{2})-([0-9]{4})"), (3, 2, 1)),
    "YYYY-MM-DD": (re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})"), (1, 2, 3)),
    "DD/MM/YYYY": (re.compile(r"([0-9]{2})/([0-9]{2})/([0-9]{4})"), (3, 2, 1)),
}
NUMBER_FORMATS = ("plain", "indian_commas")
_PLAIN = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)")
_INDIAN = re.compile(r"[+-]?(?:[0-9]{1,2}(?:,[0-9]{2})*,[0-9]{3}|[0-9]{1,3})(?:\.[0-9]+)?")
_TEMPLATE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")

# Bank abbreviations, expanded before matching.
ABBREVIATIONS = {
    "dob": ("date", "birth"), "amt": ("amount",), "sanc": ("sanctioned",), "lmt": ("limit",),
    "dp": ("drawing", "power"), "os": ("outstanding",), "cust": ("customer",), "flg": ("flag",),
    "dt": ("date",), "no": ("number",), "id": ("id",), "cat": ("category",), "acct": ("account",),
}
# Words a bank uses for a registry word; weaker evidence than the word itself.
SYNONYMS = {"customer": "person", "member": "person", "farmer": "person", "borrower": "person",
            "survey": "parcel"}
STOPWORDS = frozenset({"of", "the", "a", "an", "in", "inr", "rs", "rupees", "per", "is", "has", "or",
                       "and", "to", "was", "on", "at", "for"})
GENERIC = frozenset({"date", "id", "number", "amount", "flag", "code", "name", "type", "value", "key"})
IDENTIFIER_TOKENS = frozenset({"id", "key", "number"})
BOOLEAN_CODES = frozenset(TRUE_TEXT | FALSE_TEXT | {"t", "f"})

# Loan amounts a bank exports side by side and a reader easily confuses. A column whose best field is
# one of these is "ambiguous" unless its name names exactly that one.
LOAN_FAMILY = re.compile(r"sanction|drawing_power|outstanding|loan_amount")
EXPLICIT_LOAN = {"sanction": "sanction", "draw": "drawing_power", "outstand": "outstanding",
                 "request": "requested"}
GENERIC_LOAN = frozenset({"amount", "limit", "balance", "loan", "exposure", "principal"})

ACCOUNT_FIELD = {"type": "string", "classification": "immutable", "label": "Account number"}


class TemplateError(ValueError):
    """The template cannot be saved or used. The message names keys, columns and fields only."""


class MappingError(ValueError):
    """The export does not fit the template. Each message names a row and column, never a value."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__(errors[0] if errors else "Export does not fit the template.")


class Applied(NamedTuple):
    csv: str
    unmapped_columns: list[str]


def load_keywords(path: Path = KEYWORDS_PATH) -> dict[str, list[str]]:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


# ---- names -------------------------------------------------------------------------------

def _stem(word: str) -> str:
    for suffix in ("ing", "ed", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    return word


def name_tokens(name: str) -> list[tuple[str, float]]:
    """(token, credit) pairs: camelCase and punctuation split, abbreviations expanded, light stemming."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", spaced)
    tokens = []
    for word in re.findall(r"[a-z]+|[0-9]+", spaced.lower()):
        for part in ABBREVIATIONS.get(word, (word,)):
            if part in STOPWORDS or part.isdigit():
                continue
            if part in SYNONYMS:
                tokens.append((SYNONYMS[part], SYNONYM_CREDIT))
            else:
                tokens.append((_stem(part), 1.0))
    seen, unique = set(), []
    for token, credit in tokens:
        if token not in seen:
            seen.add(token)
            unique.append((token, credit))
    return unique


def _weight(token: str) -> float:
    return GENERIC_WEIGHT if token in GENERIC else 1.0


def _token_score(column: list[tuple[str, float]], field: set[str]) -> tuple[float, list[str]]:
    """Weighted Dice overlap; prefix matches ("inc"/"income") and synonyms earn partial credit."""
    if not column or not field:
        return 0.0, []
    matched, hits = 0.0, []
    for token, credit in column:
        best = 0.0
        for other in field:
            if token == other:
                best = 1.0
                break
            if min(len(token), len(other)) >= 3 and (other.startswith(token) or token.startswith(other)):
                best = max(best, PREFIX_CREDIT)
        if best:
            hits.append(token)
            matched += best * credit * _weight(token)
    total = sum(_weight(token) for token, _ in column) + sum(_weight(token) for token in field)
    score = 2 * matched / total
    if hits and all(token in GENERIC for token in hits):
        score *= 0.5  # "Sanction Date" vs "Date of birth": sharing only "date" is weak.
    return min(score, 1.0), hits


def _trigrams(text: str) -> set[str]:
    padded = f"  {text} "
    return {padded[i:i + 3] for i in range(len(padded) - 2)}


def _trigram_similarity(left: str, right: str) -> float:
    a, b = _trigrams(left), _trigrams(right)
    return len(a & b) / len(a | b) if a and b else 0.0


def _compact(name: str) -> str:
    return "".join(re.findall(r"[a-z0-9]+", name.lower()))


class _Field(NamedTuple):
    name: str
    metadata: dict
    name_tokens: set[str]
    label_tokens: set[str]
    compact: tuple[str, ...]
    keywords: tuple[tuple[str, ...], ...]


def _fields(registry: dict, keywords: dict) -> list[_Field]:
    types = {ID_COLUMN: ACCOUNT_FIELD, **column_types(registry)}
    fields = []
    for name, metadata in types.items():
        if "computed_by" in metadata or "derived_from" in metadata or metadata.get("applicant_supplied") is False:
            continue
        base, _, document = name.partition(".")
        label = metadata["label"].replace("{document}", document.replace("_", " "))
        readable = name.replace(".", " ").replace("_", " ")
        phrases = tuple(tuple(token for token, _ in name_tokens(phrase))
                        for phrase in keywords.get(base, ()) if name_tokens(phrase))
        fields.append(_Field(
            name, metadata, {token for token, _ in name_tokens(readable)},
            {token for token, _ in name_tokens(label)}, (_compact(name), _compact(label)), phrases,
        ))
    return fields


def _name_score(column: str, tokens: list[tuple[str, float]], field: _Field) -> tuple[float, list[str]]:
    reasons = []
    by_name, hits_name = _token_score(tokens, field.name_tokens)
    by_label, hits_label = _token_score(tokens, field.label_tokens)
    by_tokens, hits = (by_name, hits_name) if by_name >= by_label else (by_label, hits_label)
    if hits:
        reasons.append(f"name tokens match: {', '.join(hits)}")
    trigram = max(_trigram_similarity(_compact(column), other) for other in field.compact)
    score = by_tokens
    if 0.85 * trigram > score:
        score = 0.85 * trigram
        if trigram >= 0.2:
            reasons.append(f"name spelled like {field.name} (trigram {trigram:.2f})")
    present = {token for token, _ in tokens}
    keyword = next((" ".join(phrase) for phrase in field.keywords if set(phrase) <= present), None)
    if keyword:
        score += KEYWORD_BONUS
        reasons.append(f"field keyword: {keyword}")
    return min(score, 1.0), reasons


# ---- values ------------------------------------------------------------------------------

class _Profile(NamedTuple):
    count: int
    blanks: int
    numeric: bool
    whole: bool
    commas: bool
    numbers: tuple[Decimal, ...]
    date_formats: tuple[str, ...]
    distinct: frozenset[str]
    unique: bool
    texty: bool
    identifier_like: bool
    max_words: int


def _number(cell: str, number_format: str) -> Decimal | None:
    if _PLAIN.fullmatch(cell) or (number_format == "indian_commas" and _INDIAN.fullmatch(cell)):
        return Decimal(cell.replace(",", ""))
    return None


def _date(cell: str, date_format: str) -> str | None:
    pattern, order = DATE_FORMATS[date_format]
    match = pattern.fullmatch(cell)
    if match is None:
        return None
    try:
        return date(*(int(match.group(index)) for index in order)).isoformat()
    except ValueError:
        return None


def _profile(values: list[str]) -> _Profile:
    filled = [value for value in values if value]
    numbers = [_number(value, "indian_commas") for value in filled]
    numeric = bool(filled) and all(number is not None for number in numbers)
    return _Profile(
        count=len(filled), blanks=len(values) - len(filled), numeric=numeric,
        whole=numeric and all(number == number.to_integral_value() for number in numbers),
        commas=numeric and any("," in value for value in filled),
        numbers=tuple(numbers) if numeric else (),
        date_formats=tuple(name for name in DATE_FORMATS
                           if filled and all(_date(value, name) for value in filled)),
        distinct=frozenset(value.lower() for value in filled),
        unique=bool(filled) and len(set(filled)) == len(filled),
        texty=any(re.search(r"[A-Za-z]\s+[A-Za-z]", value) for value in filled),
        identifier_like=bool(filled) and all(
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9/_-]*", value) and re.search(r"[0-9]", value) for value in filled),
        max_words=max((len(value.split()) for value in filled), default=0),
    )


def _code_match(code: str, allowed: set[str]) -> bool:
    return code in allowed or any(value.startswith(code) or code.startswith(value) for value in allowed)


def _value_fit(field: _Field, profile: _Profile) -> tuple[float, str] | None:
    """How well the sampled values fit the field's type, with a reason; None vetoes the field."""
    metadata, kind = field.metadata, field.metadata["type"]
    if field.name == ID_COLUMN:
        if profile.blanks or not profile.unique or profile.texty or profile.commas:
            return None
        if profile.identifier_like:
            return 1.0, "values are unique identifiers"
        return 0.5, "values are unique"
    if profile.count == 0:
        return 0.5, "no sample values to check"
    if kind == "date":
        if profile.date_formats:
            return 1.0, f"values parse as dates ({' or '.join(profile.date_formats)})"
        return None
    if kind in ("integer", "decimal"):
        if not profile.numeric:
            return None
        low, high = metadata.get("minimum"), metadata.get("maximum")
        if (low is not None and min(profile.numbers) < Decimal(str(low))) or (
                high is not None and max(profile.numbers) > Decimal(str(high))):
            return None
        style = " with Indian commas" if profile.commas else ""
        if kind == "decimal" or profile.whole:
            return 1.0, f"values are {'whole ' if profile.whole else ''}numbers{style}"
        return 0.6, f"values are numbers with decimals{style}"
    if kind == "boolean":
        if profile.distinct <= BOOLEAN_CODES:
            return 1.0, "values are yes/no codes"
        if len(profile.distinct) <= 2 and not profile.numeric and not profile.date_formats:
            return 0.4, "two codes: set true_values and false_values"
        return None
    if kind == "enum":
        allowed = {value.lower() for value in metadata.get("allowed_values", ())}
        if profile.distinct <= allowed:
            return 1.0, "values are the registry's codes"
        if (profile.date_formats or profile.numeric or len(profile.distinct) > MAX_ENUM_CODES
                or profile.max_words > 2):
            return None
        share = sum(_code_match(code, allowed) for code in profile.distinct) / len(profile.distinct)
        if share == 1:
            return 0.8, "codes abbreviate the registry's values: confirm a value map"
        return 0.3 + 0.4 * share, "short codes: needs a value map"
    if kind == "string":
        pattern, longest = metadata.get("pattern"), metadata.get("maxLength")
        originals = profile.distinct  # lower-cased; check pattern case-insensitively
        if longest is not None and any(len(value) > longest for value in originals):
            return None
        if pattern is not None:
            if all(re.search(pattern, value.upper()) for value in originals):
                return 1.0, "values fit the registry's pattern"
            return None
        if field.name_tokens & IDENTIFIER_TOKENS or field.label_tokens & IDENTIFIER_TOKENS:
            if profile.texty:
                return None  # A person's name is not a key.
            if profile.identifier_like:
                return 0.8, "values look like identifiers"
        if profile.date_formats or profile.commas:
            return 0.1, "values are dates or amounts, not text"
        return (0.3, "values are free text") if profile.texty else (0.5, "values are text")
    return None


# ---- suggestion --------------------------------------------------------------------------

def _rank(column: str, values: list[str], fields: list[_Field]) -> tuple[list[dict], _Profile, list]:
    tokens = name_tokens(column)
    profile = _profile(values)
    ranked = []
    for field in fields:
        fit = _value_fit(field, profile)
        if fit is None:
            continue
        name_score, reasons = _name_score(column, tokens, field)
        score = NAME_WEIGHT * name_score + VALUE_WEIGHT * fit[0]
        ranked.append({"field": field.name, "score": round(score, 3), "reasons": [*reasons, fit[1]]})
    ranked.sort(key=lambda item: -item["score"])  # stable: registry order breaks ties
    return ranked, profile, tokens


def _status(ranked: list[dict]) -> str:
    if not ranked or ranked[0]["score"] < MIN_SCORE:
        return "unmapped"
    if len(ranked) > 1 and ranked[0]["score"] - ranked[1]["score"] < AMBIGUOUS_GAP:
        return "ambiguous"
    return "confident"


def _loan_rule(entry: dict, ranked: list[dict], profile: _Profile, tokens: list) -> None:
    """A loan amount stays ambiguous unless its name says which one it is: a column whose best field is
    a loan amount, or an otherwise unmapped amount column named like one ("Amount", "Limit")."""
    family = [item for item in ranked if LOAN_FAMILY.search(item["field"])]
    present = {token for token, _ in tokens}
    if entry["status"] == "unmapped":
        if not (family and profile.numeric and present & GENERIC_LOAN):
            return
    elif not LOAN_FAMILY.search(ranked[0]["field"]):
        return
    named = {item["field"] for item in family
             for token, fragment in EXPLICIT_LOAN.items() if token in present and fragment in item["field"]}
    if named == {ranked[0]["field"]}:
        return
    entry["status"] = "ambiguous"
    entry["candidates"] = [dict(item) for item in family[:TOP_K]]
    entry["reasons"].append("loan amount: the name does not say whether it is the sanctioned limit, "
                            "drawing power or outstanding; a human must choose")


def suggest_mapping(header: list[str], sample_rows: list[list[str]], registry: dict, keywords: dict) -> dict:
    """Per column: up to three ranked fields with reasons, and a status. Also a draft template whose
    ambiguous columns hold their candidate list, so the draft cannot be saved until a human chooses."""
    fields = _fields(registry, keywords)
    by_name = {field.name: field for field in fields}
    rows = [list(row) + [""] * (len(header) - len(row)) for row in sample_rows[:SAMPLE_ROWS]]
    ranked_columns = []
    for index, column in enumerate(header):
        ranked, profile, tokens = _rank(column, [row[index].strip() for row in rows], fields)
        ranked_columns.append((column, ranked, profile, tokens))

    # One field, one column (so exactly one account_id). Strongest columns choose first; a field held
    # by a column that matches it clearly better (by AMBIGUOUS_GAP) leaves the others' candidates.
    # When two columns match one field about equally, both are ambiguous: a human chooses.
    holders: dict[str, tuple[dict, float]] = {}
    entries = {}
    for column, ranked, profile, tokens in sorted(
            ranked_columns, key=lambda item: -(item[1][0]["score"] if item[1] else 0)):
        kept, dropped = [], []
        for item in ranked:
            holder = holders.get(item["field"])
            if holder is not None and holder[1] - item["score"] >= AMBIGUOUS_GAP:
                dropped.append(item["field"])
            else:
                kept.append(item)
        entry = {"column": column, "status": _status(kept), "reasons": [],
                 "candidates": [dict(item) for item in kept[:TOP_K] if item["score"] >= CANDIDATE_FLOOR]}
        if profile.date_formats:
            entry["date_formats_consistent"] = list(profile.date_formats)
        for field in dropped[:TOP_K]:
            entry["reasons"].append(f"{field} goes to column {holders[field][0]['column']}, which matches it better")
        _loan_rule(entry, kept, profile, tokens)
        if entry["status"] != "unmapped":
            top = kept[0]
            if top["field"] in holders:
                other = holders[top["field"]][0]
                entry["status"] = "ambiguous"
                entry["reasons"].append(f"column {other['column']} matches {top['field']} about as well")
                if other["status"] == "confident":
                    other["status"] = "ambiguous"
                    other["reasons"].append(f"column {column} matches {top['field']} about as well")
            else:
                holders[top["field"]] = (entry, top["score"])
        entries[column] = entry
    entries = [entries[column] for column in header]

    warnings = []
    if not any(entry["status"] != "unmapped" and entry["candidates"][0]["field"] == ID_COLUMN for entry in entries):
        warnings.append("No column was recognised as account_id: choose one.")
    columns, transforms = {}, {}
    for entry in entries:
        if entry["status"] == "confident":
            field = entry["candidates"][0]["field"]
            columns[entry["column"]] = field
            kind = by_name[field].metadata["type"]
            if kind == "date":
                transforms[field] = {"date_format": None}  # explicit, never guessed
            elif kind in ("integer", "decimal"):
                commas = "with Indian commas" in " ".join(entry["candidates"][0]["reasons"])
                transforms[field] = {"number_format": "indian_commas" if commas else "plain", "multiplier": 1}
        elif entry["status"] == "ambiguous":
            columns[entry["column"]] = [item["field"] for item in entry["candidates"]]
        else:
            columns[entry["column"]] = None
    draft = {"name": None, "source_system": None, "version": 1,
             "files": [{"role": "primary", "columns": columns, "transforms": transforms, "value_maps": {}}],
             "required_fields": [ID_COLUMN]}
    return {"columns": entries, "warnings": warnings, "draft_template": draft,
            "thresholds": {"min_score": MIN_SCORE, "ambiguous_gap": AMBIGUOUS_GAP}}


def read_sample(text: str, limit: int = SAMPLE_ROWS) -> tuple[list[str], list[list[str]]]:
    """Header and the first `limit` non-blank rows of CSV text. Raises TemplateError."""
    reader = csv.reader(io.StringIO(text.lstrip("﻿"), newline=""), strict=True)
    header, rows = None, []
    try:
        for record in reader:
            if not any(cell.strip() for cell in record):
                continue
            if header is None:
                header = [cell.strip() for cell in record]
            else:
                rows.append(record)
                if len(rows) >= limit:
                    break
    except csv.Error:
        raise TemplateError("Export is not valid CSV.") from None
    if header is None:
        raise TemplateError("Export is empty: the first row must be a header.")
    _check_header(header)
    return header, rows


def _check_header(header: list[str]) -> None:
    seen = set()
    for position, name in enumerate(header, start=1):
        if not name:
            raise TemplateError(f"Header column {position} has no name.")
        if name in seen:
            raise TemplateError(f"Column appears more than once: {name}.")
        seen.add(name)


# ---- templates ---------------------------------------------------------------------------

TEMPLATE_KEYS = ("name", "source_system", "version", "files", "required_fields")
FILE_KEYS = ("role", "columns", "transforms", "value_maps")
TRANSFORM_KEYS = {"date": {"date_format"}, "integer": {"number_format", "multiplier"},
                  "decimal": {"number_format", "multiplier"}, "boolean": {"true_values", "false_values"}}


def _types(registry: dict) -> dict[str, dict]:
    return {ID_COLUMN: ACCOUNT_FIELD, **column_types(registry)}


def validate_template(template: object, registry: dict) -> None:
    """Raise TemplateError unless the template is complete, unambiguous and fits the registry."""
    if not isinstance(template, dict):
        raise TemplateError("Template must be a JSON object.")
    for key in TEMPLATE_KEYS:
        if key not in template:
            raise TemplateError(f"Template is missing {key}.")
    for key in template:
        if key not in TEMPLATE_KEYS:
            raise TemplateError(f"Unknown template key: {key}.")
    if not isinstance(template["name"], str) or not _TEMPLATE_NAME.fullmatch(template["name"]):
        raise TemplateError("name must be 1-64 letters, digits, '.', '_' or '-', starting with a letter or digit.")
    if not isinstance(template["source_system"], str) or not template["source_system"].strip() \
            or len(template["source_system"]) > 100:
        raise TemplateError("source_system must be nonempty text of at most 100 characters.")
    version = template["version"]
    if type(version) is not int or version < 1:
        raise TemplateError("version must be a positive integer.")
    files = template["files"]
    if not isinstance(files, list) or not files:
        raise TemplateError("files must be a nonempty list.")
    if len(files) != 1:
        raise TemplateError("A template has exactly one file for now (role primary); joins come later.")
    spec = files[0]
    if not isinstance(spec, dict):
        raise TemplateError("Each file must be a JSON object.")
    for key in spec:
        if key not in FILE_KEYS:
            raise TemplateError(f"Unknown file key: {key}.")
    if spec.get("role") != "primary":
        raise TemplateError("The file's role must be primary.")
    columns = spec.get("columns")
    if not isinstance(columns, dict) or not columns:
        raise TemplateError("columns must map at least one bank column.")

    types, mapped = _types(registry), {}
    for column, field in columns.items():
        if not column.strip() or column != column.strip():
            raise TemplateError("Bank column names must be nonempty and trimmed.")
        if isinstance(field, (list, dict)):
            raise TemplateError(f"Column {column} is ambiguous: choose one field or null.")
        if field is None:
            continue
        if not isinstance(field, str) or field not in types:
            raise TemplateError(f"Column {column} maps to an unknown field.")
        metadata = types[field]
        if "computed_by" in metadata or "derived_from" in metadata or metadata.get("applicant_supplied") is False:
            raise TemplateError(f"Field {field} is derived by the engine and cannot be mapped.")
        if field in mapped:
            raise TemplateError(f"Field {field} is mapped from more than one column.")
        mapped[field] = column
    if ID_COLUMN not in mapped:
        raise TemplateError("Exactly one column must map to account_id.")

    transforms = spec.get("transforms", {})
    if not isinstance(transforms, dict):
        raise TemplateError("transforms must be a JSON object.")
    for field, transform in transforms.items():
        if field not in mapped or field == ID_COLUMN:
            raise TemplateError(f"Transform for {field}, which no column maps to.")
        kind = types[field]["type"]
        if not isinstance(transform, dict) or not set(transform) <= TRANSFORM_KEYS.get(kind, set()):
            raise TemplateError(f"Transform for {field} has keys its type ({kind}) does not take.")
        _check_transform(field, transform)
    for field in mapped:
        if types[field]["type"] == "date" and transforms.get(field, {}).get("date_format") is None:
            raise TemplateError(f"Field {field} needs an explicit date_format "
                                f"({', '.join(DATE_FORMATS)}); it is never guessed.")

    value_maps = spec.get("value_maps", {})
    if not isinstance(value_maps, dict):
        raise TemplateError("value_maps must be a JSON object.")
    for field, codes in value_maps.items():
        if field not in mapped or types[field]["type"] != "enum":
            raise TemplateError(f"Value map for {field}, which is not a mapped enum field.")
        if not isinstance(codes, dict) or not codes:
            raise TemplateError(f"Value map for {field} must map codes to registry values.")
        allowed = types[field]["allowed_values"]
        for code, value in codes.items():
            if not code.strip() or value not in allowed:
                raise TemplateError(f"Value map for {field} has a code that is blank or a target not in the registry.")

    required = template["required_fields"]
    if not isinstance(required, list) or not all(isinstance(field, str) for field in required) \
            or len(set(required)) != len(required):
        raise TemplateError("required_fields must be a list of distinct field names.")
    for field in required:
        if field not in mapped:
            raise TemplateError(f"Required field {field} is not mapped from any column.")


def _check_transform(field: str, transform: dict) -> None:
    if "date_format" in transform and transform["date_format"] not in DATE_FORMATS:
        raise TemplateError(f"date_format for {field} must be one of {', '.join(DATE_FORMATS)}.")
    if "number_format" in transform and transform["number_format"] not in NUMBER_FORMATS:
        raise TemplateError(f"number_format for {field} must be plain or indian_commas.")
    if "multiplier" in transform:
        value = transform["multiplier"]
        if type(value) not in (int, float) or not isfinite(value) or value <= 0:
            raise TemplateError(f"multiplier for {field} must be a positive number.")
    if ("true_values" in transform) != ("false_values" in transform):
        raise TemplateError(f"true_values and false_values for {field} must be given together.")
    if "true_values" in transform:
        lists = [transform["true_values"], transform["false_values"]]
        if not all(isinstance(items, list) and items and all(isinstance(item, str) and item.strip()
                                                             for item in items) for items in lists):
            raise TemplateError(f"true_values and false_values for {field} must be nonempty lists of text.")
        if {item.strip().lower() for item in lists[0]} & {item.strip().lower() for item in lists[1]}:
            raise TemplateError(f"true_values and false_values for {field} overlap.")


def require_confirmed(template: dict, confirmed_columns: list[str]) -> None:
    """Every column decision (a field or null) must have been confirmed by a human."""
    confirmed = set(confirmed_columns)
    for column in template["files"][0]["columns"]:
        if column not in confirmed:
            raise TemplateError(f"Column {column} is not confirmed: a human must confirm every mapping.")


# ---- applying ----------------------------------------------------------------------------

def _convert(cell: str, field: str, kind: str, transform: dict, codes: dict, allowed: list,
             row: int, column: str) -> str:
    where = f"Row {row}, column {column}"
    if kind == "date":
        date_format = transform["date_format"]
        value = _date(cell, date_format)
        if value is None:
            raise ValueError(f"{where}: expected a date in {date_format} format.")
        return value
    if kind in ("integer", "decimal"):
        number_format = transform.get("number_format", "plain")
        number = _number(cell, number_format)
        if number is None:
            style = "with Indian commas" if number_format == "indian_commas" else "without commas"
            raise ValueError(f"{where}: expected a number {style}.")
        try:
            number *= Decimal(str(transform.get("multiplier", 1)))
        except InvalidOperation:
            raise ValueError(f"{where}: number is out of range.") from None
        if kind == "integer":
            if number != number.to_integral_value():
                raise ValueError(f"{where}: expected a whole number (after the multiplier) for {field}.")
            return str(int(number))
        return format(number.normalize(), "f")
    if kind == "boolean":
        lowered = cell.lower()
        if "true_values" in transform:
            truthy = {item.strip().lower() for item in transform["true_values"]}
            falsy = {item.strip().lower() for item in transform["false_values"]}
        else:
            truthy, falsy = TRUE_TEXT, FALSE_TEXT
        if lowered in truthy:
            return "true"
        if lowered in falsy:
            return "false"
        raise ValueError(f"{where}: expected one of the template's true/false values.")
    if kind == "enum":
        if cell in codes:
            return codes[cell]
        folded = {code.lower(): value for code, value in codes.items()}
        if cell.lower() in folded:
            return folded[cell.lower()]
        canonical = {value.lower(): value for value in allowed}
        if cell.lower() in canonical:
            return canonical[cell.lower()]
        raise ValueError(f"{where}: code is not in the value map for {field}.")
    return cell


def apply_template(files_by_role: dict[str, str], template: dict, registry: dict) -> Applied:
    """Turn a bank export into canonical CSV (account_id first, registry field names, ISO dates,
    plain numbers, true/false, registry enum values). Keys stay text, so leading zeros survive.

    Raises TemplateError if the template does not fit the registry, MappingError listing every bad
    cell (row and column, never the value) otherwise. Blank cells stay blank: missing, never zero.
    """
    validate_template(template, registry)
    spec = template["files"][0]
    text = files_by_role.get(spec["role"])
    if text is None:
        raise MappingError([f"No file was given for role {spec['role']}."])
    try:
        records = list(csv.reader(io.StringIO(text.lstrip("﻿"), newline=""), strict=True))
    except csv.Error:
        raise MappingError(["Export is not valid CSV."]) from None
    records = [(number, record) for number, record in enumerate(records, start=1)
               if any(cell.strip() for cell in record)]
    if not records:
        raise MappingError(["Export is empty: the first row must be a header."])
    _, header = records[0]
    header = [cell.strip() for cell in header]
    try:
        _check_header(header)
    except TemplateError as exc:
        raise MappingError([str(exc)]) from None
    position = {name: index for index, name in enumerate(header)}

    columns, types = spec["columns"], _types(registry)
    required = {ID_COLUMN, *template["required_fields"]}
    errors = [f"Required field {field} has no column: column {column} is not in the export."
              for column, field in columns.items() if field in required and column not in position]
    if errors:
        raise MappingError(errors)
    mapped = [(column, field) for column, field in columns.items() if field is not None and column in position]
    mapped.sort(key=lambda pair: pair[1] != ID_COLUMN)  # account_id first, then template order
    unmapped = [name for name in header if columns.get(name) is None]

    transforms, value_maps = spec.get("transforms", {}), spec.get("value_maps", {})
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow([field for _, field in mapped])
    for number, record in records[1:]:
        if len(record) != len(header):
            errors.append(f"Row {number} has {len(record)} cells; the header has {len(header)}.")
            continue
        line = []
        for column, field in mapped:
            cell = record[position[column]].strip()
            if not cell or field == ID_COLUMN:
                line.append(cell)
                continue
            metadata = types[field]
            try:
                line.append(_convert(cell, field, metadata["type"], transforms.get(field, {}),
                                     value_maps.get(field, {}), metadata.get("allowed_values", []),
                                     number, column))
            except ValueError as exc:
                errors.append(str(exc))
                line.append("")
        writer.writerow(line)
    if errors:
        if len(errors) > MAX_ERRORS:
            errors = errors[:MAX_ERRORS] + [f"... and {len(errors) - MAX_ERRORS} more errors."]
        raise MappingError(errors)
    return Applied(out.getvalue(), unmapped)
