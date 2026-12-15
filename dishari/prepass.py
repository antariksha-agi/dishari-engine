"""Book-level pre-pass: facts that depend on a group of rows, not on one applicant.

A registry field carrying {"computed_by": "book_prepass", "group_by": G, "reduce": R, "of": F}
is filled here for every row: rows sharing the same G value form a group, and R folds the
group's F values. Rules then use an ordinary leaf on the field (e.g. total <= 300000).

Unknown is never zero: if any row in a group lacks a usable F value, no row in that group gets
the field, so evaluate() reports it missing and the verdict is insufficient_data. A row with no
usable G value cannot be placed in a group and gets no value either.

Pure and deterministic: the caller's rows are never mutated, output order and ids match input,
and results do not depend on row order. Fits compare(..., prepare=...) via a lambda or partial.
"""

from collections.abc import Hashable
from math import fsum, isfinite

from .registry import RegistryLoadError, computed_fields


def _number(value: object) -> bool:
    return type(value) is int or (type(value) is float and isfinite(value))


def _key(value: object) -> bool:
    # JSON scalars only: a list or object cannot name a person or a parcel.
    return type(value) in (str, int) or (type(value) is float and isfinite(value))


def _reduce(kind: str, values: list) -> dict[int, object]:
    """values: [(position, of_value)]. Return {position: computed value}."""
    numbers = [value for _, value in values]
    if kind == "sum":
        total = sum(numbers) if all(type(n) is int for n in numbers) else fsum(numbers)
        return {position: total for position, _ in values}
    if kind == "count":
        return {position: len(values) for position, _ in values}
    if kind == "count_distinct":
        # (type, value) so 1 and "1" (or 1 and 1.0) stay distinct identifiers.
        distinct = len({(type(n), n) for n in numbers})
        return {position: distinct for position, _ in values}
    # is_max: one benefit per group. A tie at the top has no rule-based winner, so the whole
    # group stays unset (insufficient_data) and an officer decides.
    highest = max(numbers)
    if numbers.count(highest) > 1:
        return {}
    return {position: value == highest for position, value in values}


def book_prepass(rows: list[dict], registry: dict) -> list[dict]:
    """Return new rows with every book_prepass field computed from the whole batch.

    Any computed value already present in a row is discarded first, so a supplied total can never
    survive. Raise RegistryLoadError if the registry's computed metadata is invalid.
    """
    try:
        specs = computed_fields(registry["fields"])
    except (KeyError, TypeError, ValueError):
        raise RegistryLoadError("Fact registry file is invalid.") from None

    facts_by_row = [
        {name: value for name, value in row["facts"].items() if name not in specs}
        if isinstance(row.get("facts"), dict) else None
        for row in rows
    ]
    computed: list[dict] = [{} for _ in rows]
    for name, spec in specs.items():
        group_by, of, kind = spec["group_by"], spec["of"], spec["reduce"]
        groups: dict[Hashable, list] = {}
        unknown: set = set()
        for position, facts in enumerate(facts_by_row):
            if facts is None or not _key(facts.get(group_by)):
                continue
            group = (type(facts[group_by]), facts[group_by])
            value = facts.get(of)
            usable = _key(value) if kind in ("count", "count_distinct") else _number(value)
            if not usable:
                unknown.add(group)
            groups.setdefault(group, []).append((position, value))
        for group, members in groups.items():
            if group not in unknown:
                for position, value in _reduce(kind, members).items():
                    computed[position][name] = value

    result = []
    for row, facts, extra in zip(rows, facts_by_row, computed):
        if facts is None:
            result.append({**row})
        else:
            result.append({**row, "facts": {**facts, **extra}})
    return result
