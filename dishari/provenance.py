"""Where a fact came from and how old it is, checked against the registry before evaluation.

A registry field may carry "min_source" (self_declared < bank_record < verified_document) and
"max_age_days". A fact for such a field that lacks provenance, or whose provenance is too weak or
too old, is removed, so evaluate() reports it missing and the verdict is insufficient_data. It is
never treated as false. Fields without these keys are untouched, with or without provenance.

Pure: no database, network or clock. The evaluation date is the only "today".
"""

import re
from datetime import date

from .evaluate import InvalidApplicantInput, _calendar_date, _Field, _FIELD_NAME, _valid_value
from .registry import PROVENANCE_KEYS, SOURCES, RegistryLoadError, _validate_provenance_rules, is_bank_field

ENTRY_KEYS = frozenset({"source", "as_of"})


class InvalidProvenance(InvalidApplicantInput):
    """Provenance itself is invalid: unknown field, bad source or date, or an as_of in the future."""


def fact_fields(registry: dict) -> dict[str, dict]:
    """Every name a fact may have: registry fields plus document fields expanded per document."""
    fields = dict(registry["fields"])
    for namespace, metadata in registry["document_fields"].items():
        for document in registry["documents"]:
            fields[f"{namespace}.{document}"] = metadata
    return fields


def _name(name: object) -> str:
    # Echo a name only if it looks like a field name, as evaluate() does.
    return f": {name}" if isinstance(name, str) and _FIELD_NAME.fullmatch(name) else ""


def validate_provenance(provenance: object, fields: dict[str, dict], evaluation: date) -> dict:
    """Return {field: {"source"?: str, "as_of"?: date}}. Raise InvalidProvenance if invalid."""
    if not isinstance(provenance, dict):
        raise InvalidProvenance("provenance must be a JSON object.")
    checked = {}
    for name, entry in provenance.items():
        if name not in fields:
            raise InvalidProvenance(f"Provenance for an unregistered field{_name(name)}.")
        if is_bank_field(fields[name]):
            raise InvalidProvenance(f"{name} is a bank field: its date goes in bank_profile.as_of.")
        if not isinstance(entry, dict) or not entry or not entry.keys() <= ENTRY_KEYS:
            raise InvalidProvenance(f"Provenance for {name} must be an object with source and/or as_of.")
        item = {}
        if "source" in entry:
            if entry["source"] not in SOURCES:
                raise InvalidProvenance(
                    f"Provenance source for {name} must be one of {', '.join(SOURCES)}.")
            item["source"] = entry["source"]
        if "as_of" in entry:
            try:
                item["as_of"] = _calendar_date(entry["as_of"])
            except ValueError:
                raise InvalidProvenance(
                    f"Provenance as_of for {name} must be a valid date in YYYY-MM-DD format.") from None
            if item["as_of"] > evaluation:
                raise InvalidProvenance(f"Provenance as_of for {name} cannot be after the evaluation date.")
        checked[name] = item
    return checked


def _rules(metadata: dict) -> tuple[str | None, int | None]:
    try:
        _validate_provenance_rules(metadata)
    except ValueError:
        raise RegistryLoadError("Fact registry file is invalid.") from None
    return metadata.get("min_source"), metadata.get("max_age_days")


def _note(name: str, source: str | None, age: int | None, needs: list[str]) -> str:
    described = f"{source} fact" if source else "fact with no source"
    if age is not None:
        described += f" is {age} {'day' if age == 1 else 'days'} old"
    return f"{name}: {described}; needs {' and '.join(needs)}."


def apply_provenance(
    facts: dict, provenance: dict | None, registry: dict, evaluation_date: str,
) -> tuple[dict, list[str]]:
    """Return (trusted_facts, notes): facts that fail their field's min_source or max_age_days removed.

    Missing provenance fails a rule. Each removed fact gets one note saying what it would need.
    Raise InvalidProvenance for provenance naming an unknown field, a bad source or date, or an
    as_of after evaluation_date; raise InvalidApplicantInput for a removed fact whose value is
    itself invalid (removal must not hide a bad value that evaluate() would reject). facts that are not an object are returned
    unchanged, for evaluate() to reject. Never mutates its arguments.
    """
    evaluation = date.fromisoformat(evaluation_date) if isinstance(evaluation_date, str) else evaluation_date
    try:
        fields = fact_fields(registry)
    except (KeyError, TypeError, AttributeError):
        raise RegistryLoadError("Fact registry file is invalid.") from None
    checked = validate_provenance({} if provenance is None else provenance, fields, evaluation)
    if not isinstance(facts, dict):
        return facts, []

    trusted, notes = {}, []
    for name, value in facts.items():
        metadata = fields.get(name)
        if is_bank_field(metadata):
            raise InvalidApplicantInput(
                f"Bank field cannot be supplied as an applicant fact: {name}. Send it in bank_profile.facts.")
        if not isinstance(metadata, dict) or not any(key in metadata for key in PROVENANCE_KEYS):
            trusted[name] = value
            continue
        min_source, max_age = _rules(metadata)
        entry = checked.get(name, {})
        source, as_of = entry.get("source"), entry.get("as_of")
        age = (evaluation - as_of).days if as_of is not None else None
        needs = []
        if min_source is not None and (source is None or SOURCES.index(source) < SOURCES.index(min_source)):
            needs.append(f"source {min_source} or stronger")
        if max_age is not None and (age is None or age > max_age):
            needs.append(f"as_of within {max_age} days of the evaluation date")
        if not needs:
            trusted[name] = value
            continue
        try:
            valid = _valid_value(_Field.from_metadata(metadata), value)
        except (RegistryLoadError, KeyError, TypeError, ValueError, re.error):
            raise RegistryLoadError("Fact registry file is invalid.") from None
        if not valid:
            raise InvalidApplicantInput(f"Invalid applicant fact: {name}.")
        notes.append(_note(name, source, age, needs))
    return trusted, notes
