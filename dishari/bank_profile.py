"""The inline bank profile: facts about the bank itself, sent once per request or batch.

    {"as_of": "2026-03-31", "source": "Audited balance sheet 2025-26", "facts": {"capital_funds_inr": 10000000}}

as_of    the date the figures are as at (YYYY-MM-DD), not after the evaluation date
source   where the figures come from, free text (at most 200 characters), echoed for audit
facts    {bank field: value}: only registry fields with "scope": "bank", each valid for its type

check_bank_profile() returns the facts the evaluator may use. A fact whose field has max_age_days
and whose as_of is older than that is dropped with a note, so every mul threshold on it is unknown
(insufficient_data), never computed from a stale figure. Stored or approved profiles are not
supported: the caller sends the profile with each request. Pure: no database, network or clock.
"""

from datetime import date

from .evaluate import InvalidApplicantInput, _calendar_date, _Field, _FIELD_NAME, _valid_value
from .registry import RegistryLoadError, is_bank_field

PROFILE_KEYS = frozenset({"as_of", "source", "facts"})
SOURCE_LIMIT = 200


class InvalidBankProfile(InvalidApplicantInput):
    """The bank profile itself is malformed (HTTP 422)."""


def validate_bank_profile(profile: object, registry: dict, evaluation: date | str) -> dict:
    """Return the profile unchanged if it is well formed; raise InvalidBankProfile otherwise."""
    evaluation = date.fromisoformat(evaluation) if isinstance(evaluation, str) else evaluation
    if not isinstance(profile, dict) or profile.keys() != PROFILE_KEYS:
        raise InvalidBankProfile("bank_profile must be an object with exactly as_of, source and facts.")
    try:
        as_of = _calendar_date(profile["as_of"])
    except ValueError:
        raise InvalidBankProfile("bank_profile.as_of must be a valid date in YYYY-MM-DD format.") from None
    if as_of > evaluation:
        raise InvalidBankProfile("bank_profile.as_of cannot be after the evaluation date.")
    source = profile["source"]
    if not isinstance(source, str) or not source.strip() or "\x00" in source or len(source) > SOURCE_LIMIT:
        raise InvalidBankProfile(f"bank_profile.source must be nonempty text of at most {SOURCE_LIMIT} characters.")
    facts = profile["facts"]
    if not isinstance(facts, dict) or not facts:
        raise InvalidBankProfile("bank_profile.facts must be a nonempty JSON object.")
    fields = registry["fields"]
    for name, value in facts.items():
        metadata = fields.get(name) if isinstance(name, str) else None
        if not is_bank_field(metadata):
            shown = f": {name}" if isinstance(name, str) and _FIELD_NAME.fullmatch(name) else ""
            raise InvalidBankProfile(f"bank_profile.facts may hold only bank fields{shown}.")
        try:
            valid = _valid_value(_Field.from_metadata(metadata), value)
        except (KeyError, TypeError, ValueError):
            raise RegistryLoadError("Fact registry file is invalid.") from None
        if not valid:
            raise InvalidBankProfile(f"Invalid bank profile fact: {name}.")
    return profile


def check_bank_profile(profile: object, registry: dict, evaluation_date: date | str) -> tuple[dict | None, list[str]]:
    """(trusted bank facts or None, notes). None profile -> (None, []). Never mutates its arguments."""
    if profile is None:
        return None, []
    evaluation = date.fromisoformat(evaluation_date) if isinstance(evaluation_date, str) else evaluation_date
    validate_bank_profile(profile, registry, evaluation)
    age = (evaluation - _calendar_date(profile["as_of"])).days
    trusted, notes = {}, []
    for name, value in profile["facts"].items():
        max_age = registry["fields"][name].get("max_age_days")
        if max_age is not None and age > max_age:
            notes.append(f"{name}: bank profile is {age} {'day' if age == 1 else 'days'} old; "
                         f"needs as_of within {max_age} days of the evaluation date.")
            continue
        trusted[name] = value
    return trusted, notes


def echo(profile: dict | None) -> dict | None:
    """The profile exactly as sent, for the result: {as_of, source, facts}."""
    if profile is None:
        return None
    return {"as_of": profile["as_of"], "source": profile["source"], "facts": dict(profile["facts"])}
