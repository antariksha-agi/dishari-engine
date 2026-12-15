"""Read the shared fact registry and resolve its field metadata."""

import json
from math import isfinite
from pathlib import Path
from typing import Any


_REGISTRY_PATH = Path(__file__).resolve().parents[1] / "contracts" / "registry.json"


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
            if not isinstance(source, str) or source not in fields or source in found:
                raise ValueError(f"Computed field {name}: {key} must be a registered, non-computed field.")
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
    """Return a fresh parsed registry. Raise RegistryLoadError on read or format failure."""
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
