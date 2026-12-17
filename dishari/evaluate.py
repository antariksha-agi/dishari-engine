"""Pure evaluation of v1 eligibility rules."""

import operator
import re
from calendar import monthrange
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from enum import Enum
from math import isfinite
from types import MappingProxyType

from .arithmetic import MUL, MulError, decimal_text, exact, is_mul, parse_mul, threshold
from .registry import (RegistryLoadError, RegistryVersionUnavailable, computed_fields, is_bank_field, load,
                       unit_family)


class InvalidApplicantInput(ValueError):
    """An applicant input is present but invalid."""


class UnsupportedRuleError(ValueError):
    """The envelope contains invalid or unsupported semantics."""


class FactSchemaVersionUnavailable(UnsupportedRuleError):
    """The rule was compiled against a registry snapshot the current registry cannot rebuild."""

    def __init__(self, rule_version: str, registry_version: str):
        super().__init__("Envelope uses an unsupported fact schema version.")
        self.rule_version, self.registry_version = rule_version, registry_version


def recompile_message(scheme_id: str, rule_version: object, registry_version: str) -> str:
    """For a rule compiled against a registry the current one cannot rebuild (e.g. "2" under "3")."""
    return (f"Scheme {scheme_id} was compiled against fact registry version {rule_version}, "
            f"which the current registry (version {registry_version}) does not support. Recompile the scheme.")


class _Truth(Enum):
    TRUE = "eligible"
    FALSE = "not_eligible"
    UNKNOWN = "insufficient_data"


@dataclass(frozen=True)
class _Evidence:
    leaf: dict
    negated: bool = False


@dataclass(frozen=True)
class _Result:
    truth: _Truth
    evidence: tuple[_Evidence, ...] = ()
    missing: tuple[str, ...] = ()
    winning_any: bool = False
    # Bank profile facts a mul threshold needed but did not get: never applicant facts.
    bank_missing: tuple[str, ...] = ()
    # Paths of the leaves and discretion nodes that were unknown; only when paths were given.
    unknown: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Dates:
    evaluation: date
    reference: date
    valid_from: date | None
    valid_to: date | None
    # The trusted bank profile facts for this evaluation, or None when no profile was given.
    bank: Mapping | None = None


@dataclass(frozen=True)
class _Field:
    kind: str
    values: tuple[str, ...]
    ordered: bool
    derived: bool
    derived_from: str | None
    minimum: int | float | None
    maximum: int | float | None
    pattern: re.Pattern[str] | None
    max_length: int | None
    unit: str | None = None
    bank: bool = False

    @classmethod
    def from_metadata(cls, metadata: dict) -> "_Field":
        minimum, maximum = metadata.get("minimum"), metadata.get("maximum")
        max_length = metadata.get("maxLength")
        derived_from = metadata.get("derived_from")
        if (
            (minimum is not None and not _finite_number(minimum))
            or (maximum is not None and not _finite_number(maximum))
            or (minimum is not None and maximum is not None and minimum > maximum)
            or (max_length is not None and (type(max_length) is not int or max_length < 0))
            or ("derived_from" in metadata and not isinstance(derived_from, str))
        ):
            raise RegistryLoadError("Fact registry file is invalid.")
        return cls(
            kind=metadata["type"],
            values=tuple(metadata.get("allowed_values", ())),
            ordered=metadata.get("ordered") is True,
            # A book_prepass field is filled by the pre-pass, so it arrives as an ordinary fact.
            derived="computed_by" not in metadata and (
                "derived_from" in metadata or metadata.get("applicant_supplied") is False
            ),
            derived_from=derived_from,
            minimum=minimum,
            maximum=maximum,
            pattern=re.compile(metadata["pattern"]) if "pattern" in metadata else None,
            max_length=max_length,
            unit=unit_family(metadata.get("unit")),
            bank=is_bank_field(metadata),
        )


_FIELD_TYPES = frozenset({"integer", "decimal", "enum", "boolean", "string", "date"})
_NUMERIC_TYPES = frozenset({"integer", "decimal"})
_SET_OPS = frozenset({"eq", "in", "not_in"})
_ORDER_OPS = MappingProxyType({"lt": operator.lt, "lte": operator.le, "gt": operator.gt, "gte": operator.ge})
_FIELD_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63})?")
_DATE_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_DATE_KEYS = frozenset({"reference_date", "valid_from", "valid_to"})


def _calendar_date(value: object) -> date:
    if not isinstance(value, str) or not _DATE_PATTERN.fullmatch(value):
        raise ValueError
    return date.fromisoformat(value)


def parse_evaluation_date(value: object) -> date:
    try:
        return _calendar_date(value)
    except ValueError:
        raise InvalidApplicantInput("evaluation_date must be a valid date in YYYY-MM-DD format.") from None


def _finite_number(value: object) -> bool:
    return type(value) is int or (type(value) is float and isfinite(value))


def _within_bounds(field: _Field, value: int | float) -> bool:
    return (field.minimum is None or value >= field.minimum) and (
        field.maximum is None or value <= field.maximum
    )


def _valid_value(field: _Field, value: object, *, rule_operand: bool = False) -> bool:
    if field.kind in _NUMERIC_TYPES:
        if not _finite_number(value):
            return False
        if field.kind == "integer" and type(value) is float:
            if not rule_operand or not value.is_integer():
                return False
        return _within_bounds(field, value)
    if field.kind == "boolean":
        return type(value) is bool
    if not isinstance(value, str):
        return False
    if field.kind == "enum":
        return value in field.values
    if field.kind == "string":
        return (field.max_length is None or len(value) <= field.max_length) and (
            field.pattern is None or field.pattern.search(value) is not None
        )
    if field.kind == "date":
        try:
            _calendar_date(value)
        except ValueError:
            return False
        return True
    return False


def _validate_facts(facts: dict, fields: Mapping[str, _Field]) -> None:
    if not isinstance(facts, dict):
        raise InvalidApplicantInput("facts must be a JSON object.")
    for name, value in facts.items():
        field = fields.get(name)
        if field is None:
            if isinstance(name, str) and _FIELD_NAME.fullmatch(name):
                raise InvalidApplicantInput(f"Unregistered applicant field: {name}.")
            raise InvalidApplicantInput("Unregistered applicant field.")
        if field.derived:
            raise InvalidApplicantInput(f"Derived applicant field cannot be supplied: {name}.")
        if field.bank:
            raise InvalidApplicantInput(
                f"Bank field cannot be supplied as an applicant fact: {name}. Send it in bank_profile.facts.")
        if not _valid_value(field, value):
            raise InvalidApplicantInput(f"Invalid applicant fact: {name}.")


def _validate_bank(bank: object, fields: Mapping[str, _Field]) -> None:
    """bank: None (no profile) or {bank field: value}, already checked for age by dishari.bank_profile."""
    if bank is None:
        return
    if not isinstance(bank, Mapping):
        raise InvalidApplicantInput("bank_profile.facts must be a JSON object.")
    for name, value in bank.items():
        field = fields.get(name)
        if field is None or not field.bank:
            shown = f": {name}" if isinstance(name, str) and _FIELD_NAME.fullmatch(name) else ""
            raise InvalidApplicantInput(f"Not a bank profile field{shown}.")
        if not _valid_value(field, value):
            raise InvalidApplicantInput(f"Invalid bank profile fact: {name}.")


def _prepare_mul(name: str, field: _Field, op: object, value: object,
                 fields: Mapping[str, _Field]) -> tuple:
    """(coef, bank field) for a mul threshold; UnsupportedRuleError when it breaks the grammar."""
    try:
        coef, bank_name = parse_mul(value)
    except MulError as exc:
        raise UnsupportedRuleError(f"Rule threshold is invalid: {exc}") from None
    bank_field = fields.get(bank_name)
    if op not in _ORDER_OPS:
        raise UnsupportedRuleError("A mul threshold is allowed only on lt, lte, gt and gte.")
    if bank_field is None or not bank_field.bank:
        raise UnsupportedRuleError(f"Rule threshold names a field that is not a bank profile field: {bank_name}.")
    if field.kind not in _NUMERIC_TYPES or field.derived or field.unit is None or field.unit != bank_field.unit:
        raise UnsupportedRuleError(f"A mul threshold on {name} must compare a numeric field in the bank field's unit.")
    return coef, bank_name


def _ordered_value(field: _Field, value):
    return field.values.index(value) if field.kind == "enum" else value


def _set_value(field: _Field, value):
    return _calendar_date(value) if field.kind == "date" else value


def _months_before(day: date, months: int) -> date:
    month_index = (day.year - 1) * 12 + day.month - 1 - months
    if month_index < 0:
        return date.min
    year, month = divmod(month_index, 12)
    year, month = year + 1, month + 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def _prepare_operand(field: _Field, op: str, value):
    invalid = UnsupportedRuleError("Rule leaf has an invalid operand.")
    if op == "issued_within":
        if not _finite_number(value) or value < 0 or (type(value) is float and not value.is_integer()):
            raise invalid
        return int(value)
    if op == "eq":
        if not _valid_value(field, value, rule_operand=True):
            raise invalid
        return _set_value(field, value)
    if op in {"in", "not_in"}:
        if not isinstance(value, list) or not all(
            _valid_value(field, item, rule_operand=True) for item in value
        ):
            raise invalid
        return tuple(_set_value(field, item) for item in value)
    operands = value if op == "between" else [value]
    if op == "between" and (not isinstance(operands, list) or len(operands) != 2):
        raise invalid
    for item in operands:
        if field.kind == "enum":
            if not _valid_value(field, item):
                raise invalid
        elif not _finite_number(item) or (op == "between" and not _within_bounds(field, item)):
            raise invalid
    prepared = [_ordered_value(field, item) for item in operands]
    if op != "between":
        return prepared[0]
    if prepared[0] > prepared[1]:
        raise UnsupportedRuleError("Rule range has reversed bounds.")
    return prepared


def _compare(field: _Field, op: str, fact, operand, evaluation_date: date) -> bool:
    if op == "is_true":
        return fact is True
    if op == "issued_within":
        issued_on = _calendar_date(fact)
        return _months_before(evaluation_date, operand) <= issued_on <= evaluation_date
    if op == "eq":
        return _set_value(field, fact) == operand
    if op == "in":
        return _set_value(field, fact) in operand
    if op == "not_in":
        return _set_value(field, fact) not in operand
    ordered_fact = _ordered_value(field, fact)
    if op == "between":
        return operand[0] <= ordered_fact <= operand[1]
    return _ORDER_OPS[op](ordered_fact, operand)


def traced_nodes(rule: object) -> list[tuple[str, dict]]:
    """(path, node) for every field/op leaf and every preference or discretion note, in rule order.

    Paths are as dishari/attestation.py:leaf_paths writes them: "rule.all[1].any[0]", ".not" for a negation.
    """
    found: list[tuple[str, dict]] = []

    def walk(node: object, path: str) -> None:
        if not isinstance(node, dict) or "needs_human_review" in node:
            return
        if node.keys() == {"not"}:
            walk(node["not"], path + ".not")
        elif node.keys() in ({"all"}, {"any"}):
            key = "all" if "all" in node else "any"
            if isinstance(node[key], list):
                for index, child in enumerate(node[key]):
                    walk(child, f"{path}.{key}[{index}]")
        elif ("field" in node and "op" in node) or node.keys() in ({"preference", "source"}, {"discretion", "source"}):
            found.append((path, node))

    walk(rule, "rule")
    return found


def node_paths(rule: object) -> dict[int, str]:
    """{id(node): path} of traced_nodes(rule), for evaluate(paths=...). Keyed by id(): valid only while
    that rule object is alive and unchanged, so compute it once per rule and evaluate that same object."""
    return {id(node): path for path, node in traced_nodes(rule)}


def _unknown(node: dict, paths: Mapping[int, str] | None, **result) -> _Result:
    path = paths.get(id(node)) if paths else None
    return _Result(_Truth.UNKNOWN, unknown=() if path is None else (path,), **result)


def _traced(evidence: dict, node: dict, paths: Mapping[int, str] | None) -> dict:
    path = paths.get(id(node)) if paths else None
    return evidence if path is None else {**evidence, "leaf_path": path}


def _evaluate_leaf(
    node: dict, facts: dict, fields: Mapping[str, _Field], dates: _Dates, notes: list[str],
    paths: Mapping[int, str] | None = None,
) -> _Result:
    name, op, source = node["field"], node["op"], node["source"]
    field = fields.get(name) if isinstance(name, str) else None
    if field is None:
        raise UnsupportedRuleError("Rule uses an unregistered field.")
    if field.kind not in _FIELD_TYPES or (field.derived and name != "age"):
        raise UnsupportedRuleError("Rule uses an unsupported field.")
    if field.bank:
        raise UnsupportedRuleError("Rule uses a bank profile field outside a mul threshold.")
    fact_name = field.derived_from if field.derived else name
    if fact_name is None or (field.derived and (
        field.kind != "integer" or fact_name not in fields or fields[fact_name].kind != "date"
    )):
        raise UnsupportedRuleError("Rule uses an invalid age definition.")
    if not isinstance(source, str) or not source.strip():
        raise UnsupportedRuleError("Rule leaf requires a source sentence.")
    mul = None
    if op == "is_true":
        if "value" in node:
            raise UnsupportedRuleError("Rule leaf has an invalid operand.")
        compatible = field.kind == "boolean"
        operand = None
    elif "value" in node and is_mul(node["value"]):
        mul = _prepare_mul(name, field, op, node["value"], fields)
        compatible, operand = True, None
    else:
        if "value" not in node:
            raise UnsupportedRuleError("Rule leaf has an invalid operand.")
        compatible = isinstance(op, str) and (
            op in _SET_OPS
            or (op == "issued_within" and field.kind == "date" and name.startswith("issued_on."))
            or ((op in _ORDER_OPS or op == "between") and (
                field.kind in _NUMERIC_TYPES or (field.kind == "enum" and field.ordered)
            ))
        )
        operand = _prepare_operand(field, op, node["value"]) if compatible else None
    if not compatible:
        raise UnsupportedRuleError("Rule uses an unsupported operator or field combination.")
    if mul is not None:
        return _evaluate_mul(node, mul, facts, fact_name, dates.bank, paths)
    if fact_name not in facts:
        return _unknown(node, paths, missing=(fact_name,))

    fact = facts[fact_name]
    if field.derived:
        born = _calendar_date(fact)
        reference = dates.reference
        if born > reference:
            note = "Age cannot be evaluated because the date of birth is after the reference date."
            if note not in notes:
                notes.append(note)
            return _unknown(node, paths)
        birthday_pending = (reference.month, reference.day) < (born.month, born.day)
        fact = reference.year - born.year - birthday_pending
    truth = _Truth.TRUE if _compare(field, op, fact, operand, dates.evaluation) else _Truth.FALSE
    evidence = {**node, "fact": fact}
    if isinstance(node.get("value"), list):
        evidence["value"] = node["value"].copy()
    return _Result(truth, evidence=(_Evidence(_traced(evidence, node, paths)),))


def _evaluate_mul(node: dict, mul: tuple, facts: dict, fact_name: str, bank: Mapping | None,
                  paths: Mapping[int, str] | None = None) -> _Result:
    """fact <op> coef x bank fact, in exact decimals. A missing fact or bank fact is unknown, never zero."""
    coef, bank_name = mul
    missing = () if fact_name in facts else (fact_name,)
    bank_missing = () if bank is not None and bank_name in bank else (bank_name,)
    if missing or bank_missing:
        return _unknown(node, paths, missing=missing, bank_missing=bank_missing)
    limit = threshold(coef, bank[bank_name])
    fact = facts[fact_name]
    truth = _Truth.TRUE if _ORDER_OPS[node["op"]](exact(fact), limit) else _Truth.FALSE
    evidence = {**node, "value": {MUL: list(node["value"][MUL])}, "fact": fact, "threshold": decimal_text(limit)}
    return _Result(truth, evidence=(_Evidence(_traced(evidence, node, paths)),))


def _evaluate_node(
    node: object, facts: dict, fields: Mapping[str, _Field], dates: _Dates, notes: list[str],
    paths: Mapping[int, str] | None = None,
) -> _Result | None:
    if not isinstance(node, dict):
        raise UnsupportedRuleError("Rule node must be an object.")
    if "needs_human_review" in node:
        raise UnsupportedRuleError("Rule requires human review.")
    if node.keys() in ({"field", "op", "value", "source"}, {"field", "op", "source"}):
        return _evaluate_leaf(node, facts, fields, dates, notes, paths)
    if node.keys() in ({"preference", "source"}, {"discretion", "source"}):
        if not all(isinstance(text, str) and text.strip() for text in node.values()):
            raise UnsupportedRuleError("Rule note requires text and a source sentence.")
        if "preference" in node:
            notes.append(node["preference"])
            if node["source"] != node["preference"]:
                notes.append(f"Source: {node['source']}")
            return None
        notes.append("decided by the issuing authority")
        return _unknown(node, paths)
    if node.keys() == {"not"}:
        child = _evaluate_node(node["not"], facts, fields, dates, notes, paths)
        if child is None or child.truth is _Truth.UNKNOWN:
            return child
        truth = _Truth.FALSE if child.truth is _Truth.TRUE else _Truth.TRUE
        evidence = tuple(_Evidence(item.leaf, not item.negated) for item in child.evidence)
        return _Result(truth, evidence=evidence)
    if node.keys() != {"all"} and node.keys() != {"any"}:
        raise UnsupportedRuleError("Rule contains an unsupported or malformed node.")

    group = "all" if "all" in node else "any"
    children = node[group]
    if not isinstance(children, list) or not children:
        raise UnsupportedRuleError("Rule groups require at least one child.")

    # Visit every branch before using a decisive child. A later branch can be unsupported.
    results = []
    for child in children:
        result = _evaluate_node(child, facts, fields, dates, notes, paths)
        if result is not None:
            results.append(result)
    if not results:
        return None
    decisive_truth = _Truth.FALSE if group == "all" else _Truth.TRUE
    for result in results:
        if result.truth is decisive_truth:
            return _Result(result.truth, evidence=result.evidence, winning_any=group == "any")

    unknowns = [result for result in results if result.truth is _Truth.UNKNOWN]
    if unknowns:
        missing = tuple(dict.fromkeys(field for child in unknowns for field in child.missing))
        bank_missing = tuple(dict.fromkeys(field for child in unknowns for field in child.bank_missing))
        unknown = tuple(dict.fromkeys(path for child in unknowns for path in child.unknown))
        return _Result(_Truth.UNKNOWN, missing=missing, bank_missing=bank_missing, unknown=unknown)

    truth = _Truth.TRUE if group == "all" else _Truth.FALSE
    # The brief's successful ALL explains the winning alternative inside it.
    winning_alternatives = [result for result in results if result.winning_any]
    evidence = tuple(item for child in (winning_alternatives or results) for item in child.evidence)
    return _Result(truth, evidence=evidence, winning_any=bool(winning_alternatives))


def valid_compiled_with(value: object) -> bool:
    """Who produced the rule: a model ({"model", "prompt_version"}) or a named officer
    ({"author", "method": "officer"}, optionally "based_on_version": the revision it started from, and
    "attestations": the review reasons the author attested, see dishari/attestation.py)."""
    if not isinstance(value, dict):
        return False
    if value.keys() == {"model", "prompt_version"}:
        return all(isinstance(item, str) and item.strip() for item in value.values())
    if not {"author", "method"} <= value.keys() <= {"author", "method", "based_on_version", "attestations"}:
        return False
    based_on = value.get("based_on_version")
    valid = (
        value["method"] == "officer" and isinstance(value["author"], str) and bool(value["author"].strip())
        and (based_on is None and "based_on_version" not in value or type(based_on) is int and based_on > 0)
    )
    if valid and "attestations" in value:
        from .attestation import valid_stamped  # imported here: attestation imports the verifier, which imports this

        valid = valid_stamped(value["attestations"], value["author"])
    return valid


def _validate_envelope(envelope: dict, version: str) -> None:
    if not isinstance(envelope, dict) or "rule" not in envelope:
        raise UnsupportedRuleError("Envelope must contain a rule.")
    if envelope.get("fact_schema_version", version) != version:
        raise UnsupportedRuleError("Envelope uses an unsupported fact schema version.")
    if envelope.keys() <= {"rule", "fact_schema_version"} | _DATE_KEYS:
        return  # Keep the compact in-memory form, including optional date constraints.

    required = {"rule", "scheme_id", "version", "source_hash", "fact_schema_version",
                "compiled_with", "reference_date", "valid_from", "valid_to", "conversions"}
    if envelope.keys() != required:
        raise UnsupportedRuleError("Invalid rule envelope metadata.")
    if type(envelope["version"]) is not int:
        raise UnsupportedRuleError("Envelope scheme version must be an integer.")
    scheme_id, source_hash = envelope["scheme_id"], envelope["source_hash"]
    compiler = envelope["compiled_with"]
    if (
        not isinstance(scheme_id, str) or not scheme_id
        or not isinstance(source_hash, str) or not re.match(r"sha256:.+", source_hash)
        or not valid_compiled_with(compiler)
    ):
        raise UnsupportedRuleError("Invalid rule envelope metadata.")
    conversions = envelope["conversions"]
    if not isinstance(conversions, list) or not all(
        isinstance(item, dict) and item.keys() == {"from", "to", "kind"}
        and _finite_number(item["from"]) and _finite_number(item["to"])
        and isinstance(item["kind"], str) and item["kind"]
        for item in conversions
    ):
        raise UnsupportedRuleError("Invalid rule envelope conversions.")


def _scheme_dates(envelope: dict, evaluation: date, bank: Mapping | None = None) -> _Dates:
    parsed = {}
    for key in ("reference_date", "valid_from", "valid_to"):
        raw = envelope.get(key)
        try:
            parsed[key] = _calendar_date(raw) if raw is not None else None
        except ValueError:
            raise UnsupportedRuleError(f"Envelope {key} must be a valid date in YYYY-MM-DD format.") from None
    start, end = parsed["valid_from"], parsed["valid_to"]
    if start is not None and end is not None and start > end:
        raise UnsupportedRuleError("Envelope validity range has reversed dates.")
    return _Dates(evaluation, parsed["reference_date"] or evaluation, start, end,
                  None if bank is None else MappingProxyType(dict(bank)))


def _evaluate(facts: dict, envelope: dict, evaluation_date: str, version: str,
              fields: Mapping[str, _Field], bank: Mapping | None = None,
              paths: Mapping[int, str] | None = None) -> dict:
    evaluation = parse_evaluation_date(evaluation_date)
    _validate_facts(facts, fields)
    _validate_bank(bank, fields)
    _validate_envelope(envelope, version)
    dates = _scheme_dates(envelope, evaluation, bank)
    if "dob" in facts and _calendar_date(facts["dob"]) > evaluation:
        raise InvalidApplicantInput("Date of birth cannot be after the evaluation date.")
    notes: list[str] = []
    try:
        result = _evaluate_node(envelope["rule"], facts, fields, dates, notes, paths)
    except RecursionError:
        raise UnsupportedRuleError("Rule nesting exceeds the supported depth.") from None

    if (dates.valid_from is not None and evaluation < dates.valid_from) or (
        dates.valid_to is not None and evaluation > dates.valid_to
    ):
        return {
            "verdict": "not_eligible",
            "decided_by": [{
                "reason": "Scheme is not open on the evaluation date.",
                "evaluation_date": evaluation_date,
                "valid_from": envelope.get("valid_from"),
                "valid_to": envelope.get("valid_to"),
            }],
            "missing": [],
            "info": notes,
        }

    if result is None:
        result = _Result(_Truth.UNKNOWN)
    decided_by = [{**item.leaf, "negated": True} if item.negated else item.leaf for item in result.evidence]

    answer = {
        "verdict": result.truth.value,
        "decided_by": decided_by,
        "missing": list(result.missing),
        "info": notes + [
            f"Evidence item {index} comes from a negated rule branch."
            for index, item in enumerate(result.evidence, 1) if item.negated
        ],
    }
    if result.bank_missing:
        # Separate from "missing": the applicant cannot provide these; the bank's profile must.
        answer["bank_profile_missing"] = list(result.bank_missing)
    if paths is not None:
        # Trace mode (node_paths(envelope["rule"])): decided_by leaves carry leaf_path above.
        answer["unknown_paths"] = list(result.unknown)
    return answer


def build_evaluator(registry: dict) -> Callable[[dict, dict, str], dict]:
    """Bind a loaded v1, v2 or v3 registry to a pure three-argument evaluator."""
    try:
        # An effective registry ("2.3") is its base version plus approved extension fields.
        if registry.get("base_version", registry["version"]) not in ("1", "2", "3"):
            raise RegistryLoadError("Evaluator does not support this registry version.")
        computed_fields(registry["fields"])
        if any("computed_by" in metadata for metadata in registry["document_fields"].values()):
            raise RegistryLoadError("Fact registry file is invalid.")
        fields = {name: _Field.from_metadata(metadata) for name, metadata in registry["fields"].items()}
        for namespace, metadata in registry["document_fields"].items():
            template = _Field.from_metadata(metadata)
            for document in registry["documents"]:
                fields[f"{namespace}.{document}"] = template
    except (KeyError, TypeError, ValueError, re.error) as exc:
        if isinstance(exc, RegistryLoadError):
            raise
        raise RegistryLoadError("Fact registry file is invalid.") from None
    snapshot = MappingProxyType(fields)
    version = registry["version"]

    def evaluate_with_registry(facts: dict, envelope: dict, evaluation_date: str, bank: Mapping | None = None,
                               paths: Mapping[int, str] | None = None) -> dict:
        return _evaluate(facts, envelope, evaluation_date, version, snapshot, bank, paths)

    return evaluate_with_registry


def build_pinned_evaluator(latest: dict, snapshot_for: Callable[[str], dict]) -> Callable[[dict, dict, str], dict]:
    """Evaluate each envelope against the registry snapshot it was compiled with.

    latest: the effective registry now. snapshot_for(version) rebuilds an older snapshot or raises
    (RegistryLoadError / a database error) when it cannot. Snapshots only ever gain fields, so a
    fact for a field newer than the rule's snapshot is validated against latest and then left out:
    the rule cannot refer to it. Every other fact is evaluated exactly as at compile time.
    """
    evaluators = {latest["version"]: (build_evaluator(latest), None)}
    latest_check = build_fact_validator(latest)

    def pinned(version: str):
        if version not in evaluators:
            snapshot = snapshot_for(version)
            names = set(snapshot["fields"]) | {
                f"{namespace}.{document}" for namespace in snapshot["document_fields"] for document in snapshot["documents"]
            }
            evaluators[version] = (build_evaluator(snapshot), frozenset(names))
        return evaluators[version]

    def evaluate_pinned(facts: dict, envelope: dict, evaluation_date: str, bank: Mapping | None = None,
                        paths: Mapping[int, str] | None = None) -> dict:
        version = envelope.get("fact_schema_version", latest["version"]) if isinstance(envelope, dict) else None
        if not isinstance(version, str):
            raise UnsupportedRuleError("Envelope uses an unsupported fact schema version.")
        try:
            evaluator, names = pinned(version)
        except RegistryVersionUnavailable:
            # e.g. a rule stamped "2" under base "3": not supported; the scheme must be recompiled.
            raise FactSchemaVersionUnavailable(version, latest["version"]) from None
        except RegistryLoadError:
            raise UnsupportedRuleError("Envelope uses an unsupported fact schema version.") from None
        if names is not None and isinstance(facts, dict):
            newer = {name: value for name, value in facts.items() if name not in names}
            if newer:
                latest_check(newer)
                facts = {name: value for name, value in facts.items() if name in names}
        return evaluator(facts, envelope, evaluation_date, bank, paths)

    return evaluate_pinned


def build_fact_validator(registry: dict) -> Callable[[dict], None]:
    """Raise InvalidApplicantInput for an unregistered, derived or ill-typed fact."""
    fields = {name: _Field.from_metadata(metadata) for name, metadata in registry["fields"].items()}
    for namespace, metadata in registry["document_fields"].items():
        for document in registry["documents"]:
            fields[f"{namespace}.{document}"] = _Field.from_metadata(metadata)
    snapshot = MappingProxyType(fields)
    return lambda facts: _validate_facts(facts, snapshot)


try:
    _DEFAULT_EVALUATOR = build_evaluator(load())
except RegistryLoadError as exc:
    _DEFAULT_EVALUATOR = None
    _REGISTRY_ERROR = str(exc)


def evaluate(facts: dict, envelope: dict, evaluation_date: str, bank: Mapping | None = None,
             paths: Mapping[int, str] | None = None) -> dict:
    """Evaluate a v1 rule against the registry snapshot built at import.

    bank: trusted bank profile facts ({capital_funds_inr: ...}) for mul thresholds, or None, which
    leaves every mul threshold unknown (reported in "bank_profile_missing").
    paths: node_paths(envelope["rule"]) to trace: each decided_by leaf gains leaf_path, and the answer
    gains unknown_paths (the leaves and discretion nodes that were unknown). Omitted, the answer is unchanged.
    """
    if _DEFAULT_EVALUATOR is None:
        raise RegistryLoadError(_REGISTRY_ERROR)
    return _DEFAULT_EVALUATOR(facts, envelope, evaluation_date, bank, paths)
