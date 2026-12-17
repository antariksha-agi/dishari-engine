"""Export an approved rule envelope as a DMN 1.3 decision table.

to_dmn(envelope, registry) returns DMN 1.3 XML text: one decision, one decision table with hit
policy FIRST, one input column per field the rule uses (typed from the registry), an output
"verdict" (eligible / not_eligible / insufficient_data) and an annotation column holding each
row's source clauses.

The rule is first put in disjunctive normal form: an OR of terms, each an AND of leaf tests
(`all` is one term whose cells must all match, `any` is one term per branch, `not` is pushed down
to the leaves by De Morgan). Rows, in order:
  1. exclusion rows: a negated leaf directly under the top-level `all` is true, so not_eligible,
     as Dishari decides even when other facts are missing;
  2. eligible rows: one per term; every cell must match a present value;
  3. insufficient_data rows: one per term (more if a cell is a not(...) test), where each cell
     matches its test or null. Reached only when no term is fully true, so this fires exactly
     when some term has no false test, only missing ones;
  4. a catch-all row: not_eligible (every term has a false test).

This is Dishari's three-valued logic (Kleene: a false child decides `all`, a true child decides
`any`, otherwise a missing fact gives insufficient_data), which DNF preserves. A missing input is
passed as null. Eligible and exclusion cells never match null: positive FEEL tests reject it, and
negated tests list null explicitly.

Anything DMN cannot express faithfully is refused with DmnExportRefused, which lists every
unsupported part. Nothing is silently dropped. Pure and deterministic: no clock, no network.
"""

import re
import xml.etree.ElementTree as ET
from decimal import Decimal
from itertools import product

from .arithmetic import is_mul
from .evaluate import UnsupportedRuleError, build_evaluator
from .registry import COMPUTED_KEYS, PROVENANCE_KEYS, RegistryLoadError

DMN_NS = "https://www.omg.org/spec/DMN/20191111/MODEL/"
ELIGIBLE, NOT_ELIGIBLE, INSUFFICIENT = "eligible", "not_eligible", "insufficient_data"
MAX_ROWS = 256
_VALIDATION_DATE = "2000-01-01"
_FEEL_TYPES = {"integer": "number", "decimal": "number", "string": "string", "enum": "string",
               "boolean": "boolean", "date": "date"}
_SUPPORTED_OPS = frozenset({"is_true", "eq", "in", "not_in", "lt", "lte", "gt", "gte", "between"})
_ORDER_OPS = frozenset({"lt", "lte", "gt", "gte"})
_COMPLEMENT = {"lt": "gte", "lte": "gt", "gt": "lte", "gte": "lt"}
_FEEL_OP = {"lt": "<", "lte": "<=", "gt": ">", "gte": ">="}
# Characters XML 1.0 cannot carry at all, even escaped (ElementTree escapes &, <, >, quotes).
_XML_INVALID = re.compile("[^\x09\x0a\x0d\x20-퟿-�\U00010000-\U0010ffff]")
_ID_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")
AGE_NOTE = ("age is not supplied: the caller computes it from dob, in whole years at {when}, "
            "exactly as Dishari does.")

ET.register_namespace("", DMN_NS)


class DmnExportRefused(ValueError):
    """The rule cannot be expressed faithfully as a DMN decision table."""

    def __init__(self, reasons: list[str]) -> None:
        self.reasons = list(reasons)
        super().__init__("Rule cannot be exported to DMN: " + "; ".join(self.reasons))


def dmn_variable(field: str) -> str:
    """The FEEL variable name for a Dishari field. A dot would be FEEL path access, so it becomes '__'."""
    return field.replace(".", "__")


# --- field metadata -------------------------------------------------------------

def _metadata(registry: dict, name: object) -> dict | None:
    if not isinstance(name, str):
        return None
    if name in registry["fields"]:
        return registry["fields"][name]
    namespace, dot, document = name.partition(".")
    if dot and namespace in registry["document_fields"] and document in registry["documents"]:
        return registry["document_fields"][namespace]
    return None


# --- refusal walk ---------------------------------------------------------------

def _collect_refusals(node: object, path: str, registry: dict, reasons: list[str]) -> None:
    if not isinstance(node, dict):
        reasons.append(f"{path}: malformed node")
        return
    if "needs_human_review" in node:
        reasons.append(f"{path}: needs_human_review node (a person must decide this part)")
        return
    if node.keys() == {"discretion", "source"}:
        reasons.append(f"{path}: discretion note (decided by the issuing authority, not by the facts): "
                       f"{node['source']!r}")
        return
    if node.keys() == {"preference", "source"}:
        reasons.append(f"{path}: preference note (advice, not a condition): {node['source']!r}")
        return
    if node.keys() == {"not"}:
        _collect_refusals(node["not"], f"{path}.not", registry, reasons)
        return
    if node.keys() in ({"all"}, {"any"}):
        key = "all" if "all" in node else "any"
        children = node[key]
        if not isinstance(children, list) or not children:
            reasons.append(f"{path}.{key}: group needs at least one child")
            return
        for index, child in enumerate(children):
            _collect_refusals(child, f"{path}.{key}[{index}]", registry, reasons)
        return
    if "field" not in node or "op" not in node:
        reasons.append(f"{path}: unsupported node with keys {sorted(map(str, node))}")
        return
    name, op = node["field"], node["op"]
    metadata = _metadata(registry, name)
    if metadata is None:
        reasons.append(f"{path}: field {name!r} is not registered")
        return
    if is_mul(node.get("value")):
        reasons.append(f"{path}: threshold {node['value']!r} on {name} is a share of a bank profile fact, "
                       "which a decision table has no input for")
    if any(key in metadata for key in COMPUTED_KEYS):
        reasons.append(f"{path}: field {name} is computed by the book pre-pass across a batch of rows")
    if any(key in metadata for key in PROVENANCE_KEYS):
        reasons.append(f"{path}: field {name} has provenance rules (min_source/max_age_days); "
                       "Dishari drops facts that fail them")
    if "derived_from" in metadata and name != "age":
        reasons.append(f"{path}: derived field {name} has no DMN input")
    if metadata.get("type") not in _FEEL_TYPES:
        reasons.append(f"{path}: field {name} has unsupported type {metadata.get('type')!r}")
    if op not in _SUPPORTED_OPS:
        detail = " (depends on the evaluation date)" if op == "issued_within" else ""
        reasons.append(f"{path}: operator {op!r} on {name} is not supported{detail}")
    elif op in _ORDER_OPS | {"between"} and metadata.get("type") == "enum" and not metadata.get("ordered"):
        reasons.append(f"{path}: ordered comparison on unordered enum {name}")


def refusal_reasons(envelope: dict, registry: dict) -> list[str]:
    """Every part of the envelope DMN cannot express faithfully; empty when it can be exported."""
    if not isinstance(envelope, dict) or "rule" not in envelope:
        return ["envelope has no rule"]
    reasons: list[str] = []
    for key in ("valid_from", "valid_to"):
        if envelope.get(key) is not None:
            reasons.append(f"{key} {envelope[key]}: the validity window depends on the evaluation date")
    _collect_refusals(envelope["rule"], "rule", registry, reasons)
    if not reasons:
        # The structure is supported; let Dishari's own evaluator check operands and types.
        try:
            build_evaluator(registry)({}, envelope, _VALIDATION_DATE)
        except (UnsupportedRuleError, RegistryLoadError) as exc:
            reasons.append(f"rule: {exc}")
    return reasons


# --- normal form ----------------------------------------------------------------

def _dnf(node: dict, negated: bool) -> list[list[tuple[dict, bool]]]:
    """The node as OR-of-ANDs of (leaf, negated) literals."""
    if node.keys() == {"not"}:
        return _dnf(node["not"], not negated)
    if "field" in node:
        return [[(node, negated)]]
    key = "all" if "all" in node else "any"
    parts = [_dnf(child, negated) for child in node[key]]
    if (key == "all") != negated:  # conjunction: cross product of the children's terms
        terms = [[]]
        for part in parts:
            terms = [left + right for left, right in product(terms, part)]
            if len(terms) > MAX_ROWS:
                raise DmnExportRefused([f"rule expands to more than {MAX_ROWS} decision-table rows"])
        return terms
    terms = [term for part in parts for term in part]
    if len(terms) > MAX_ROWS:
        raise DmnExportRefused([f"rule expands to more than {MAX_ROWS} decision-table rows"])
    return terms


def _top_level_conjuncts(node: dict) -> list[dict]:
    if node.keys() == {"all"}:
        return [item for child in node["all"] for item in _top_level_conjuncts(child)]
    return [node]


# --- FEEL -----------------------------------------------------------------------

def _string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _number(value: int | float) -> str:
    if type(value) is int:
        return str(value)
    number = Decimal(repr(value))
    return format(number.normalize() if number == number.to_integral_value() else number, "f")


def _literal(metadata: dict, value) -> str:
    kind = metadata["type"]
    if kind == "boolean":
        return "true" if value else "false"
    if kind in ("integer", "decimal"):
        return _number(value)
    if kind == "date":
        return f"date({_string(value)})"
    return _string(value)


def _enum_values(metadata: dict, op: str, value) -> list[str]:
    """The allowed values for which an enum leaf holds; ordered comparisons follow registry order."""
    allowed = metadata["allowed_values"]
    if op == "eq":
        return [value]
    if op in ("in", "not_in"):
        chosen = [item for item in allowed if item in value]
        return chosen if op == "in" else [item for item in allowed if item not in value]
    index = {item: position for position, item in enumerate(allowed)}
    if op == "between":
        low, high = index[value[0]], index[value[1]]
        return [item for item in allowed if low <= index[item] <= high]
    test = {"lt": int.__lt__, "lte": int.__le__, "gt": int.__gt__, "gte": int.__ge__}[op]
    return [item for item in allowed if test(index[item], index[value])]


def _unknown_or_true(cell: str | None) -> list[str]:
    """Alternative cells that match when the literal is true or its input is null.

    A not(...) test cannot share a list with null in FEEL, so it becomes two alternatives."""
    if cell is None:
        return ["null"]
    if cell == "not(null)":
        return ["-"]
    if cell.startswith("not("):
        return ["null", cell]
    return [f"{cell}, null"]


def _cell(metadata: dict, leaf: dict, negated: bool) -> str | None:
    """FEEL unary test for the literal; None if it can never match. Never matches null."""
    op, value, kind = leaf["op"], leaf.get("value"), metadata["type"]
    if op == "is_true" or (kind == "boolean" and op == "eq"):
        holds = True if op == "is_true" else value
        return _literal(metadata, holds != negated)
    if kind == "enum":
        chosen = _enum_values(metadata, op, value)
        if negated:
            chosen = [item for item in metadata["allowed_values"] if item not in chosen]
        return ", ".join(map(_string, chosen)) or None
    if op in _ORDER_OPS:
        op = _COMPLEMENT[op] if negated else op
        return f"{_FEEL_OP[op]} {_literal(metadata, value)}"
    if op == "between":
        low, high = (_literal(metadata, item) for item in value)
        return f"< {low}, > {high}" if negated else f"[{low}..{high}]"
    items = [value] if op == "eq" else value
    if not items:  # in [] never holds; not_in [] always holds for a present fact
        holds_for_all = (op == "not_in") != negated
        return "not(null)" if holds_for_all else None
    tests = ", ".join(_literal(metadata, item) for item in items)
    if (op == "not_in") != negated:
        return f"not({tests}, null)"
    return tests


# --- XML ------------------------------------------------------------------------

def _text(value: str) -> str:
    return _XML_INVALID.sub(" ", value)


def _element(parent: ET.Element, tag: str, attributes: dict | None = None, text: str | None = None) -> ET.Element:
    element = ET.SubElement(parent, f"{{{DMN_NS}}}{tag}", attributes or {})
    if text is not None:
        element.text = _text(text)
    return element


def _annotation(literals: list[tuple[dict, bool]]) -> str:
    lines = []
    for leaf, negated in literals:
        line = ("NOT: " if negated else "") + " ".join(leaf["source"].split())
        if line not in lines:
            lines.append(line)
    return "\n".join(lines)


def to_dmn(envelope: dict, registry: dict, *, name: str | None = None) -> str:
    """DMN 1.3 XML text for the envelope. Raise DmnExportRefused listing every unsupported part."""
    reasons = refusal_reasons(envelope, registry)
    if reasons:
        raise DmnExportRefused(reasons)
    rule = envelope["rule"]
    scheme = str(envelope.get("scheme_id") or "scheme")
    version = envelope.get("version")
    key = _ID_UNSAFE.sub("_", scheme)
    if not key[:1].isalpha():
        key = f"s_{key}"

    terms = _dnf(rule, False)
    exclusions = []
    for conjunct in _top_level_conjuncts(rule):
        literal = _dnf(conjunct, False)
        if len(literal) == 1 and len(literal[0]) == 1:
            leaf, negated = literal[0][0]
            if negated or leaf["op"] == "not_in":
                exclusions.append((leaf, not negated))  # the row fires when the exclusion holds

    # Columns: each field in order of first use, repeated when one row tests it more than once.
    order: list[str] = []
    needed: dict[str, int] = {}
    for term in [[item] for item in exclusions] + terms:
        counts: dict[str, int] = {}
        for leaf, _ in term:
            field = leaf["field"]
            counts[field] = counts.get(field, 0) + 1
            if field not in needed:
                order.append(field)
            needed[field] = max(needed.get(field, 0), counts[field])
    columns = [(field, copy) for field in order for copy in range(needed[field])]

    when = (f"the scheme reference date {envelope['reference_date']}"
            if envelope.get("reference_date") else "the evaluation date")
    title = name or scheme
    description = (
        f"Dishari rule {scheme}" + (f" version {version}" if version is not None else "")
        + (f", source {envelope['source_hash']}" if envelope.get("source_hash") else "")
        + ". Three-valued like Dishari: pass a missing fact as null; the table answers "
        "insufficient_data exactly when Dishari would."
        + (" " + AGE_NOTE.format(when=when) if "age" in order else "")
    )

    root = ET.Element(f"{{{DMN_NS}}}definitions", {
        "id": f"definitions_{key}", "name": title,
        "namespace": f"https://dishari.local/dmn/{key}",
    })
    decision = _element(root, "decision", {"id": f"decision_{key}", "name": title})
    _element(decision, "description", text=description)
    table = _element(decision, "decisionTable", {"id": f"table_{key}", "hitPolicy": "FIRST"})
    for number, (field, copy) in enumerate(columns, 1):
        metadata = _metadata(registry, field)
        label = field if copy == 0 else f"{field} ({copy + 1})"
        clause = _element(table, "input", {"id": f"input_{number}", "label": label})
        if field == "age":
            _element(clause, "description", text=AGE_NOTE.format(when=when))
        expression = _element(clause, "inputExpression",
                              {"id": f"inputExpression_{number}", "typeRef": _FEEL_TYPES[metadata["type"]]})
        _element(expression, "text", text=dmn_variable(field))
    output = _element(table, "output", {"id": "output_1", "name": "verdict", "typeRef": "string"})
    values = _element(output, "outputValues", {"id": "outputValues_1"})
    _element(values, "text", text=f'"{ELIGIBLE}","{NOT_ELIGIBLE}","{INSUFFICIENT}"')
    _element(table, "annotation", {"name": "source"})

    def cells_of(literals):
        """{(field, copy): cell} in column order; a cell is None if no value can pass it."""
        cells, seen = {}, {}
        for leaf, negated in literals:
            field = leaf["field"]
            copy = seen.get(field, 0)
            seen[field] = copy + 1
            cells[(field, copy)] = _cell(_metadata(registry, field), leaf, negated)
        return cells

    rows: list[tuple[list[str], str, str]] = []
    for literals, verdict, label in ([([item], NOT_ELIGIBLE, "Exclusion: ") for item in exclusions]
                                     + [(term, ELIGIBLE, "") for term in terms]):
        cells = cells_of(literals)
        if None in cells.values():
            continue  # contains a test no value can pass, so the row can never fire
        rows.append(([cells.get(column, "-") for column in columns], verdict, label + _annotation(literals)))
    for term in terms:
        options = {column: _unknown_or_true(cell) for column, cell in cells_of(term).items()}
        keys = list(options)
        for choice in product(*(options[key] for key in keys)):
            chosen = dict(zip(keys, choice))
            rows.append(([chosen.get(column, "-") for column in columns], INSUFFICIENT,
                         "Missing input: " + _annotation(term)))
    if len(rows) > MAX_ROWS:
        raise DmnExportRefused([f"rule expands to more than {MAX_ROWS} decision-table rows"])
    rows.append((["-"] * len(columns), NOT_ELIGIBLE, "No eligible row matched."))
    for number, (cells, verdict, annotation) in enumerate(rows, 1):
        _row(table, number, cells, verdict, annotation)

    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def _row(table: ET.Element, number: int, cells: list[str], verdict: str, annotation: str) -> None:
    row = _element(table, "rule", {"id": f"rule_{number}"})
    for index, cell in enumerate(cells, 1):
        entry = _element(row, "inputEntry", {"id": f"inputEntry_{number}_{index}"})
        _element(entry, "text", text=cell)
    entry = _element(row, "outputEntry", {"id": f"outputEntry_{number}"})
    _element(entry, "text", text=f'"{verdict}"')
    note = _element(row, "annotationEntry")
    _element(note, "text", text=annotation)
