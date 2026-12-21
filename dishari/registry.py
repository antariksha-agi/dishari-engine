"""Read the shared fact registry and resolve its field metadata."""

import copy
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from math import isfinite
from pathlib import Path
from typing import Any


_REGISTRY_PATH = Path(__file__).resolve().parents[1] / "contracts" / "registry.json"
# While set, load() returns this effective registry (base + approved extensions) instead of the
# file alone. Only /compile sets it, around the compiler and verifier adapters, which take no registry.
_ACTIVE: ContextVar[dict | None] = ContextVar("dishari_active_registry", default=None)


class RegistryLoadError(ValueError):
    """The registry file is missing, unreadable, or invalid."""


def _object_from_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate registry key.")
    return result


def _finite_float(text: str) -> float:
    value = float(text)
    if not isfinite(value):
        raise ValueError("Non-finite registry number.")
    return value


def _is_nonblank_string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_identifier(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and "." not in value
        and not any(character.isspace() for character in value)
    )


def _validate_field_definitions(definitions: dict, *, document_templates: bool = False) -> None:
    for name, metadata in definitions.items():
        if not _is_identifier(name) or not isinstance(metadata, dict):
            raise ValueError("Invalid field definition.")
        if not all(_is_nonblank_string(metadata.get(key)) for key in ("type", "classification", "label")):
            raise ValueError("Incomplete field metadata.")
        if document_templates and "{document}" not in metadata["label"]:
            raise ValueError("Invalid document label template.")
        if metadata["type"] == "enum" or "allowed_values" in metadata:
            values = metadata.get("allowed_values")
            if (
                not isinstance(values, list)
                or not all(_is_nonblank_string(value) for value in values)
                or len(set(values)) != len(values)
                or (metadata["type"] == "enum" and not values)
            ):
                raise ValueError("Invalid allowed values.")
        if "min_source" in metadata or "max_age_days" in metadata:
            _validate_provenance_rules(metadata)
        if "unit" in metadata and metadata["unit"] not in UNITS:
            raise ValueError("Invalid unit.")
        if "keywords" in metadata:
            _validate_keywords(metadata["keywords"])
        if "scope" in metadata:
            if document_templates:
                raise ValueError("Document fields cannot have a scope.")
            _validate_bank_field(metadata)


# --- bank-scope fields ----------------------------------------------------------------------
# "scope": "bank" marks a fact about the bank itself (capital funds), not about an applicant or an
# account. It arrives once per request or batch in an inline bank_profile {as_of, source, facts},
# never as an applicant fact or a book column, and a rule uses it only inside a threshold
# {"mul": [coef, field]} on lt / lte / gt / gte. It may carry max_age_days (checked against
# bank_profile.as_of), never min_source: the profile's source is free text echoed for audit.

BANK_SCOPE = "bank"


def _validate_bank_field(metadata: dict) -> None:
    if metadata["scope"] != BANK_SCOPE:
        raise ValueError("Invalid scope.")
    if metadata["type"] not in ("integer", "decimal") or "unit" not in metadata:
        raise ValueError("A bank field must be an integer or decimal with a unit.")
    if any(key in metadata for key in ("computed_by", "derived_from", "applicant_supplied", "allowed_values",
                                       "min_source")):
        raise ValueError("A bank field cannot be computed, derived, enumerated or carry min_source.")


def is_bank_field(metadata: object) -> bool:
    """A fact about the bank, sent in bank_profile: never an applicant fact or a book column."""
    return isinstance(metadata, dict) and metadata.get("scope") == BANK_SCOPE


def bank_fields(fields: dict) -> dict[str, dict]:
    """{name: metadata} of every bank-scope field, in registry order."""
    return {name: metadata for name, metadata in fields.items() if is_bank_field(metadata)}


# Optional "unit" on a field. rupees and rupees_per_year predate this list (registry.json uses
# them); all three rupee names are one unit family, inr.
UNITS = frozenset({"years", "inr", "rupees", "rupees_per_year", "acres", "hectares", "percent", "days", "count"})
INR_UNITS = frozenset({"inr", "rupees", "rupees_per_year"})


def unit_family(unit: object) -> str | None:
    """The unit with the rupee names folded into "inr"; None for a field without a unit."""
    if unit is None:
        return None
    return "inr" if unit in INR_UNITS else unit


def _validate_keywords(words: object) -> None:
    """Optional "keywords": words that name the field in scheme text (age: ["age", "aged", ...])."""
    if (
        not isinstance(words, list) or not words
        or not all(_is_nonblank_string(word) for word in words)
        or len({word.strip().lower() for word in words}) != len(words)
    ):
        raise ValueError("Invalid keywords.")


# Weakest first: a fact from a stronger source satisfies a weaker min_source.
SOURCES = ("self_declared", "bank_record", "verified_document")
PROVENANCE_KEYS = ("min_source", "max_age_days")


def _validate_provenance_rules(metadata: dict) -> None:
    """min_source and max_age_days are optional; only facts an applicant supplies may carry them."""
    if "min_source" in metadata and metadata["min_source"] not in SOURCES:
        raise ValueError("Invalid min_source.")
    if "max_age_days" in metadata:
        days = metadata["max_age_days"]
        if type(days) is not int or days <= 0:
            raise ValueError("Invalid max_age_days.")
    if "computed_by" in metadata or "derived_from" in metadata or metadata.get("applicant_supplied") is False:
        raise ValueError("Provenance rules apply only to applicant-supplied fields.")


COMPUTED_KEYS = ("computed_by", "group_by", "reduce", "of")
REDUCE_KINDS = frozenset({"sum", "count", "count_distinct", "is_max"})
_NUMERIC = frozenset({"integer", "decimal"})


def computed_fields(fields: dict) -> dict[str, dict[str, str]]:
    """Return {name: {group_by, reduce, of}} for every book_prepass field, in registry order.

    Raise ValueError when the metadata is inconsistent. Computed fields are filled across a
    batch of rows by dishari.prepass.book_prepass; no applicant may supply them.
    """
    found = {}
    for name, metadata in fields.items():
        present = [key for key in COMPUTED_KEYS if key in metadata]
        if not present:
            continue
        if len(present) != len(COMPUTED_KEYS) or metadata["computed_by"] != "book_prepass":
            raise ValueError(f"Computed field {name} needs computed_by book_prepass, group_by, reduce and of.")
        found[name] = {key: metadata[key] for key in ("group_by", "reduce", "of")}
    for name, spec in found.items():
        for key in ("group_by", "of"):
            source = spec[key]
            if not isinstance(source, str) or source not in fields or source in found or is_bank_field(fields[source]):
                raise ValueError(f"Computed field {name}: {key} must be a registered, non-computed, "
                                 "non-bank field.")
        reduce, kind = spec["reduce"], fields[name]["type"]
        if reduce not in REDUCE_KINDS:
            raise ValueError(f"Computed field {name}: unknown reduce.")
        source_kind = fields[spec["of"]]["type"]
        if "derived_from" in fields[name] or (
            reduce == "sum" and (kind not in _NUMERIC or source_kind not in _NUMERIC
                                 or (kind == "integer" and source_kind != "integer"))
        ) or (
            reduce in ("count", "count_distinct") and kind != "integer"
        ) or (
            reduce == "is_max" and (kind != "boolean" or source_kind not in _NUMERIC)
        ):
            raise ValueError(f"Computed field {name}: type does not fit reduce {reduce}.")
    return found


def _validate_structure(data: object) -> None:
    if not isinstance(data, dict) or not _is_nonblank_string(data.get("version")):
        raise ValueError("Invalid registry version or root object.")
    fields = data.get("fields")
    templates = data.get("document_fields")
    document_names = data.get("documents")
    if not isinstance(fields, dict) or not isinstance(templates, dict):
        raise ValueError("Invalid field metadata maps.")
    if (
        not isinstance(document_names, list)
        or not all(_is_identifier(name) for name in document_names)
        or len(set(document_names)) != len(document_names)
    ):
        raise ValueError("Invalid document list.")
    _validate_field_definitions(fields)
    _validate_field_definitions(templates, document_templates=True)
    if any(key in metadata for metadata in templates.values() for key in COMPUTED_KEYS):
        raise ValueError("Document fields cannot be computed.")
    computed_fields(fields)


def load() -> dict[str, Any]:
    """Return a fresh parsed registry. Raise RegistryLoadError on read or format failure.

    Inside using(effective), return a copy of that effective registry instead.
    """
    active = _ACTIVE.get()
    if active is not None:
        return copy.deepcopy(active)
    return load_base()


@contextmanager
def using(effective: dict) -> Iterator[None]:
    """Make load() (and every lookup built on it) see an effective registry for this context."""
    token = _ACTIVE.set(copy.deepcopy(effective))
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def load_base() -> dict[str, Any]:
    """Return a fresh parse of contracts/registry.json alone, never an extension."""
    try:
        data = json.loads(
            _REGISTRY_PATH.read_text(encoding="utf-8"),
            object_pairs_hook=_object_from_pairs,
            parse_float=_finite_float,
            parse_constant=_finite_float,
        )
        _validate_structure(data)
        return data
    except FileNotFoundError:
        raise RegistryLoadError("Fact registry file is missing.") from None
    except OSError:
        raise RegistryLoadError("Fact registry file could not be read.") from None
    except (ValueError, RecursionError):
        raise RegistryLoadError("Fact registry file is invalid.") from None


def _resolve(name: object) -> tuple[dict[str, Any], str | None] | None:
    if not isinstance(name, str):
        return None
    data = load()
    if name in data["fields"]:
        return data["fields"][name], None
    namespace, separator, document = name.partition(".")
    if separator and namespace in data["document_fields"] and document in data["documents"]:
        return data["document_fields"][namespace], document
    return None


def _require_field(name: str) -> tuple[dict[str, Any], str | None]:
    resolved = _resolve(name)
    if resolved is None:
        raise KeyError(name)
    return resolved


def is_registered(name: object) -> bool:
    """Return whether name is an exact base or document field. Non-strings return False."""
    return _resolve(name) is not None


def field_type(name: str) -> str:
    """Return the registered type. Raise KeyError for an unknown or non-string name."""
    metadata, _ = _require_field(name)
    return metadata["type"]


def allowed_values(name: str) -> list[str] | None:
    """Return the stored list in registry order or None if absent. Unknown names raise KeyError."""
    metadata, _ = _require_field(name)
    return metadata.get("allowed_values")


def class_of(name: str) -> str:
    """Return the classification. Raise KeyError for an unknown or non-string name."""
    metadata, _ = _require_field(name)
    return metadata["classification"]


def label(name: str) -> str:
    """Return the stored label or render a document template. Unknown names raise KeyError."""
    metadata, document = _require_field(name)
    if document is None:
        return metadata["label"]
    return metadata["label"].replace("{document}", document.replace("_", " "))


def documents() -> list[str]:
    """Return the registered document identifiers in registry order."""
    return load()["documents"]


# --- field keywords -----------------------------------------------------------
# contracts/field_keywords.json maps a registered base field to the words that name it in
# scheme text. It sits beside registry.json so keywords can be kept without editing the
# shared contract; a field's own "keywords" in the registry, if any, are added to them.

_KEYWORDS_PATH = _REGISTRY_PATH.with_name("field_keywords.json")


def load_keywords(data: dict | None = None) -> dict[str, list[str]]:
    """Return {field: keywords} from the keywords file merged with registry keywords.

    A missing file means no file keywords. Raise RegistryLoadError if the file is unreadable or
    invalid, including a key that is not a registered base field.
    """
    data = load() if data is None else data
    try:
        try:
            text = _KEYWORDS_PATH.read_text(encoding="utf-8")
        except FileNotFoundError:
            stored = {}
        else:
            stored = json.loads(text, object_pairs_hook=_object_from_pairs,
                                parse_float=_finite_float, parse_constant=_finite_float)
        if not isinstance(stored, dict):
            raise ValueError("Invalid keywords file.")
        for name, words in stored.items():
            if not _is_identifier(name) or name not in data["fields"]:
                raise ValueError("Keywords for an unregistered field.")
            _validate_keywords(words)
    except OSError:
        raise RegistryLoadError("Field keywords file could not be read.") from None
    except (ValueError, RecursionError):
        raise RegistryLoadError("Field keywords file is invalid.") from None
    merged = {}
    for name, metadata in data["fields"].items():
        words = list(stored.get(name, []))
        words += [word for word in metadata.get("keywords", []) if word.lower() not in map(str.lower, words)]
        if words:
            merged[name] = words
    return merged


# --- value words --------------------------------------------------------------
# contracts/value_words.json: how scheme text writes yes/no and category facts, for dishari.value_match.
#   "names"     {boolean field: phrases that name it}
#   "synonyms"  {enum or string field: {value: phrases that mean it}}
# Kept apart from field_keywords.json, which dishari.mapping also reads to match bank file columns.

_VALUE_WORDS_PATH = _REGISTRY_PATH.with_name("value_words.json")


def load_value_words(data: dict | None = None) -> dict[str, dict]:
    """Return {"names": ..., "synonyms": ...}. A missing file means none of either.

    Raise RegistryLoadError if the file is unreadable or invalid, including a field that is not
    registered with the right type, or a value outside an enum's allowed values.
    """
    data = load() if data is None else data
    try:
        try:
            text = _VALUE_WORDS_PATH.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {"names": {}, "synonyms": {}}
        stored = json.loads(text, object_pairs_hook=_object_from_pairs,
                            parse_float=_finite_float, parse_constant=_finite_float)
        if (not isinstance(stored, dict) or stored.keys() != {"names", "synonyms"}
                or not all(isinstance(section, dict) for section in stored.values())):
            raise ValueError("Invalid value words file.")
        for name, words in stored["names"].items():
            if data["fields"].get(name, {}).get("type") != "boolean":
                raise ValueError("Names for a field that is not a registered yes/no field.")
            _validate_keywords(words)
        for name, values in stored["synonyms"].items():
            metadata = data["fields"].get(name, {})
            if metadata.get("type") not in ("enum", "string") or not isinstance(values, dict):
                raise ValueError("Synonyms for a field that is not a registered category field.")
            for value, words in values.items():
                if "allowed_values" in metadata and value not in metadata["allowed_values"]:
                    raise ValueError("Synonyms for a value that is not allowed.")
                _validate_keywords(words)
    except OSError:
        raise RegistryLoadError("Value words file could not be read.") from None
    except (ValueError, RecursionError):
        raise RegistryLoadError("Value words file is invalid.") from None
    return stored


# --- officer-approved extensions ------------------------------------------------------------
# New fields arrive as proposals (dishari.db, table registry_extensions); an officer approves or
# rejects each. The effective registry is registry.json plus the approved ones in approval order,
# versioned "<base>.<n>" for n approved extensions, and exactly the base when n is 0. Approved
# fields are append-only and immutable, so snapshot n is always a prefix of snapshot n + 1.

EXTENSION_TYPES = frozenset({"integer", "decimal", "boolean", "date", "string"})
EXTENSION_CLASSIFICATIONS = frozenset({"not_suggestible", "immutable"})
EXTENSION_TEXT_LIMITS = {"label": 200, "definition": 2000, "source_sentence": 2000, "doc_id": 200, "proposed_by": 200}
_EXTENSION_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_RESERVED_SUFFIXES = ("__source", "__as_of")
_NUMERIC_TYPES = frozenset({"integer", "decimal"})


class RegistryVersionUnavailable(RegistryLoadError):
    """The named registry version is not base + approved extensions, so it cannot be rebuilt."""


class ExtensionRejected(ValueError):
    """A proposal that can never be a registry field (HTTP 422)."""


class ExtensionConflict(ValueError):
    """A proposal whose name is already approved or already awaiting a decision (HTTP 409)."""


def check_extension(proposal: dict, effective: dict) -> None:
    """Raise ExtensionRejected unless proposal can become a field of effective; never mutates."""
    name, kind, unit = proposal.get("name"), proposal.get("type"), proposal.get("unit")
    if not isinstance(name, str) or not _EXTENSION_NAME.fullmatch(name):
        raise ExtensionRejected("name must be lowercase letters, digits and underscores, starting with a letter.")
    if name.endswith(_RESERVED_SUFFIXES):
        raise ExtensionRejected("name cannot end in __source or __as_of.")
    if name in effective["fields"] and "extension_seq" not in effective["fields"][name]:
        raise ExtensionRejected(f"name {name} is a base registry field.")
    if name in effective["document_fields"] or name in effective["documents"]:
        raise ExtensionRejected(f"name {name} is a registry document name.")
    if kind not in EXTENSION_TYPES:
        raise ExtensionRejected("type must be one of: " + ", ".join(sorted(EXTENSION_TYPES)) + ".")
    if proposal.get("classification") not in EXTENSION_CLASSIFICATIONS:
        raise ExtensionRejected("classification must be not_suggestible or immutable.")
    if unit is not None and (kind not in _NUMERIC_TYPES or unit not in UNITS):
        raise ExtensionRejected("unit must be a registry unit, and only on an integer or decimal field.")
    for key, limit in EXTENSION_TEXT_LIMITS.items():
        value = proposal.get(key)
        if not _is_nonblank_string(value) or "\x00" in value or len(value) > limit:
            raise ExtensionRejected(f"{key} must be nonempty text of at most {limit} characters.")
    if name in effective["fields"]:
        raise ExtensionConflict(f"Field {name} is already approved; a change needs a new field name.")


def extension_metadata(row: dict) -> dict:
    """The registry field an approved row adds. No computed_by, derived_from or provenance rules."""
    metadata = {"type": row["type"], "classification": row["classification"], "label": row["label"]}
    if row["type"] == "date":
        metadata["format"] = "date"
    if row.get("unit") is not None:
        metadata["unit"] = row["unit"]
    metadata.update(definition=row["definition"], source_sentence=row["source_sentence"],
                    doc_id=row["doc_id"], extension_seq=row["seq"])
    return metadata


def merge_extensions(base: dict, approved: list[dict]) -> dict:
    """base plus approved rows, in the order given. Deterministic; never mutates its arguments.

    With no rows the result equals base exactly. Raise RegistryLoadError if a row would shadow a
    field or break the registry.
    """
    effective = copy.deepcopy(base)
    if not approved:
        return effective
    for row in approved:
        if row["name"] in effective["fields"]:
            raise RegistryLoadError("Registry extensions are invalid.")
        try:
            check_extension(row, effective)
        except ValueError:
            raise RegistryLoadError("Registry extensions are invalid.") from None
        effective["fields"][row["name"]] = extension_metadata(row)
    effective["base_version"] = base["version"]
    effective["version"] = f"{base['version']}.{len(approved)}"
    try:
        _validate_structure(effective)
    except (ValueError, RecursionError):
        raise RegistryLoadError("Registry extensions are invalid.") from None
    return effective


def extension_count(version: object, base_version: str) -> int | None:
    """n for "<base>.<n>" (0 for exactly base); None when version is not of this base."""
    if version == base_version:
        return 0
    if not isinstance(version, str) or not version.startswith(base_version + "."):
        return None
    suffix = version[len(base_version) + 1:]
    return int(suffix) if re.fullmatch(r"[1-9][0-9]{0,8}", suffix) else None
