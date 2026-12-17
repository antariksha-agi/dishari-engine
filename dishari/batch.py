"""Loan-book CSV in, flagged-accounts report out. Pure: no database, network or clock.

parse_book() turns an exported book into compare()/flag_rows() rows; report_rows() gives both
modes one row shape; to_csv() writes that shape for a spreadsheet, escaped against formula
injection. Analysis only: nothing here decides or stores anything.
"""

import csv
import io
import re
from collections.abc import Callable
from datetime import date

from .compare import MAX_ROWS
from .registry import SOURCES, is_bank_field

ID_COLUMN = "account_id"
CSV_COLUMNS = ("account_id", "verdict_a", "verdict_b", "changed", "clause_a", "clause_b", "missing", "notes")
CLAUSE_SEPARATOR = " | "
TRUE_TEXT = frozenset({"true", "yes", "y", "1"})
FALSE_TEXT = frozenset({"false", "no", "n", "0"})
# Excel, LibreOffice and Sheets treat these leading characters as the start of a formula.
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_INTEGER = re.compile(r"[+-]?[0-9]+")
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# <field>__source and <field>__as_of columns carry provenance for <field>, not facts.
PROVENANCE_SUFFIXES = {"__source": "source", "__as_of": "as_of"}


class BookError(ValueError):
    """The uploaded book cannot be read as a whole, so no row is evaluated."""


def column_types(registry: dict) -> dict[str, dict]:
    """Every name a fact may have: registry fields plus document fields expanded per document."""
    columns = dict(registry["fields"])
    for namespace, metadata in registry["document_fields"].items():
        for document in registry["documents"]:
            columns[f"{namespace}.{document}"] = metadata
    return columns


def parse_book(
    text: str, registry: dict, *, check_columns: Callable[[list[str]], None] | None = None,
) -> list[dict]:
    """Parse CSV text into [{"id": account_id, "facts": {...}}] in file order.

    Header: account_id first, then registered fact columns, each once. An empty cell leaves that
    fact out (missing), never zero or false. A column <field>__source or <field>__as_of, whose
    <field> is a registered column, is provenance: then every row also gets
    "provenance": {field: {"source"?, "as_of"?}}, empty cells giving no provenance. Row numbers in errors count the header as row 1,
    as a spreadsheet does; errors name rows and columns, never cell values. check_columns, if
    given, sees the fact columns before any cell is converted and may raise.
    """
    try:
        records = list(csv.reader(io.StringIO(text, newline=""), strict=True))
    except csv.Error:
        raise BookError("Book is not valid CSV.") from None
    records = [(number, record) for number, record in enumerate(records, start=1) if record]
    if not records:
        raise BookError("Book is empty: the first row must be a header starting with account_id.")

    _, header = records[0]
    header = [name.strip() for name in header]
    if header[0] != ID_COLUMN:
        raise BookError("The first column must be account_id.")
    types = column_types(registry)
    seen = set()
    for name in header:
        if name in seen:
            raise BookError(f"Column appears more than once: {name}.")
        seen.add(name)
    columns, provenance_columns = [], {}
    for name in header[1:]:
        suffix = next((suffix for suffix in PROVENANCE_SUFFIXES if name.endswith(suffix)), None)
        if name not in types and suffix is not None:
            base = name[: -len(suffix)]
            if base not in types:
                raise BookError(f"Unknown column: {name}. Its field {base} is not a registered field.")
            provenance_columns[name] = (base, PROVENANCE_SUFFIXES[suffix])
        else:
            columns.append(name)
    for name in columns:
        if name not in types:
            raise BookError(f"Unknown column: {name}. Every column after account_id must be a registered field.")
        metadata = types[name]
        if is_bank_field(metadata):
            raise BookError(f"Column {name} is a bank profile fact, not an account fact: send it once in bank_profile.")
        if "computed_by" not in metadata and (
            "derived_from" in metadata or metadata.get("applicant_supplied") is False
        ):
            raise BookError(f"Column {name} is derived by the engine and cannot be supplied.")
    if check_columns is not None:
        check_columns(columns)

    data = records[1:]
    if len(data) > MAX_ROWS:
        raise BookError(f"Book may contain at most {MAX_ROWS} accounts; got {len(data)}.")
    rows, first_seen = [], {}
    for number, record in data:
        if len(record) != len(header):
            raise BookError(f"Row {number} has {len(record)} cells; the header has {len(header)}.")
        account_id = record[0].strip()
        if not account_id:
            raise BookError(f"Row {number}: account_id is empty.")
        if account_id in first_seen:
            raise BookError(f"Row {number}: duplicate account_id (first used in row {first_seen[account_id]}).")
        first_seen[account_id] = number
        facts, provenance = {}, {}
        for name, cell in zip(header[1:], record[1:]):
            cell = cell.strip()
            if not cell:
                continue
            if name in provenance_columns:
                base, key = provenance_columns[name]
                provenance.setdefault(base, {})[key] = _provenance_cell(cell, key, number, name)
            else:
                facts[name] = _convert(cell, types[name], number, name)
        row = {"id": account_id, "facts": facts}
        if provenance_columns:
            row["provenance"] = provenance
        rows.append(row)
    return rows


def _provenance_cell(cell: str, key: str, number: int, name: str) -> str:
    if key == "source":
        if cell in SOURCES:
            return cell
        raise BookError(f"Row {number}, column {name}: expected one of {', '.join(SOURCES)}.")
    if _DATE.fullmatch(cell):
        try:
            date.fromisoformat(cell)
            return cell
        except ValueError:
            pass
    raise BookError(f"Row {number}, column {name}: expected a date in YYYY-MM-DD format.")


def _convert(cell: str, metadata: dict, number: int, name: str):
    kind = metadata["type"]
    if kind == "integer" and _INTEGER.fullmatch(cell):
        return int(cell)
    if kind == "decimal" and _DECIMAL.fullmatch(cell):
        return float(cell)
    if kind == "boolean" and cell.lower() in TRUE_TEXT | FALSE_TEXT:
        return cell.lower() in TRUE_TEXT
    if kind == "date" and _DATE.fullmatch(cell):
        try:
            date.fromisoformat(cell)
            return cell
        except ValueError:
            pass
    if kind == "enum" and cell in metadata.get("allowed_values", ()):
        return cell
    if kind == "string":
        return cell
    expected = {
        "integer": "a whole number without commas",
        "decimal": "a number without commas",
        "boolean": "true/false, yes/no, y/n or 1/0",
        "date": "a date in YYYY-MM-DD format",
        "enum": "one of the registry's allowed values",
    }.get(kind, kind)
    raise BookError(f"Row {number}, column {name}: expected {expected}.")


def _phrase(registry: dict, name: str, *, article: bool = False) -> str:
    """A field's registry label for use mid-sentence ("Bank's capital funds" -> "the bank's capital
    funds"); the field name only if the registry has no label for it."""
    metadata = registry["fields"].get(name) if isinstance(name, str) else None
    label = metadata.get("label") if isinstance(metadata, dict) else None
    if not isinstance(label, str) or not label.strip():
        return str(name)
    label = label.strip()
    if len(label) > 1 and label[1].islower():
        label = label[0].lower() + label[1:]
    return f"the {label}" if article else label


def partial_book_warnings(envelopes: list[dict], registry: dict, accounts: int) -> list[str]:
    """One warning per book-level total a rule compares against a share of a bank fact.

    The pre-pass sums only the accounts in this upload. A threshold such as 15% of capital funds is a
    limit on the bank's whole exposure, so on a partial book (one branch, one product) a group's total
    is understated and an over-limit group can pass. Nothing is blocked: the reader is told."""
    from .arithmetic import MUL, mul_leaves

    warnings = []
    for envelope in envelopes:
        for leaf in mul_leaves(envelope.get("rule") if isinstance(envelope, dict) else None):
            field = leaf["field"]
            metadata = registry["fields"].get(field) if isinstance(field, str) else None
            if not isinstance(metadata, dict) or "computed_by" not in metadata:
                continue
            items = leaf["value"][MUL]
            bank_field = items[1] if len(items) == 2 else None
            text = (f"Partial book: {_phrase(registry, field, article=True)} is summed over the {accounts} accounts "
                    f"in this upload only (grouped by {_phrase(registry, metadata['group_by'])}), but its limit is "
                    f"a share of {_phrase(registry, bank_field, article=True) if bank_field else 'a bank fact'}, "
                    "which counts the whole book. If this upload is not the whole book, these totals are "
                    "understated and an over-limit group can pass.")
            if text not in warnings:
                warnings.append(text)
    return warnings


def clause(decided_by: list[dict]) -> str:
    """The rule's source sentences that decided a verdict, in order, each once."""
    sentences = []
    for item in decided_by:
        sentence = item.get("source") or item.get("reason")
        if sentence and sentence not in sentences:
            sentences.append(sentence)
    return CLAUSE_SEPARATOR.join(sentences)


def report_rows(result: dict, *, two_rules: bool) -> list[dict]:
    """One row shape for both modes, from flag_rows() or compare() output, sorted by account_id.

    From a traced evaluator, an insufficient_data side also has unknown_paths_a / info_a (or _b)."""
    if two_rules:
        rows = [{
            "account_id": change["id"], "verdict_a": change["verdict_a"], "verdict_b": change["verdict_b"],
            "changed": True, "decided_by_a": change["decided_by_a"], "decided_by_b": change["decided_by_b"],
            "missing": sorted(set(change["missing_a"]) | set(change["missing_b"])),
            **_bank_missing(change), **_trace(change, "_a", "_a"), **_trace(change, "_b", "_b"),
        } for change in result["changes"]]
    else:
        rows = [{
            "account_id": row["id"], "verdict_a": row["verdict"], "verdict_b": None, "changed": None,
            "decided_by_a": row["decided_by"], "decided_by_b": None, "missing": row["missing"],
            **_bank_missing(row), **_trace(row, "", "_a"),
        } for row in result["flagged"]]
    return sorted(rows, key=lambda row: row["account_id"])


def _trace(row: dict, suffix: str, side: str) -> dict:
    return {f"{key}{side}": row[f"{key}{suffix}"] for key in ("unknown_paths", "info") if f"{key}{suffix}" in row}


def _bank_missing(row: dict) -> dict:
    """bank_profile_missing, only on a row whose threshold had no bank fact (the bank must send it)."""
    return {"bank_profile_missing": row["bank_profile_missing"]} if row.get("bank_profile_missing") else {}


def escape_cell(value: str) -> str:
    """Prefix ' so a spreadsheet shows a cell from bank data as text instead of running it."""
    return "'" + value if value.startswith(FORMULA_PREFIXES) else value


def to_csv(rows: list[dict], errors: list[dict], notes: dict[str, list[str]] | None = None) -> str:
    """CSV_COLUMNS for every reported row, then each row error as verdict_a "error" with its message
    in clause_a, so nothing silently drops out of the spreadsheet. Sorted by account_id.

    notes: {account_id: [provenance note, ...]}, written to that account's notes cell.
    """
    notes = notes or {}
    lines = [{
        "account_id": row["account_id"], "verdict_a": row["verdict_a"], "verdict_b": row["verdict_b"] or "",
        "changed": "" if row["changed"] is None else str(row["changed"]).lower(),
        "clause_a": clause(row["decided_by_a"]), "clause_b": clause(row["decided_by_b"] or []),
        # A bank fact the threshold needed is not the account's to supply: named as bank_profile.<field>.
        "missing": CLAUSE_SEPARATOR.join(
            row["missing"] + [f"bank_profile.{name}" for name in row.get("bank_profile_missing", [])]),
    } for row in rows]
    for line in lines:
        line["notes"] = CLAUSE_SEPARATOR.join(notes.get(line["account_id"], []))
    lines += [{"account_id": error["account_id"], "verdict_a": "error", "verdict_b": "", "changed": "",
               "clause_a": error["message"], "clause_b": "", "missing": "",
               "notes": CLAUSE_SEPARATOR.join(notes.get(error["account_id"], []))} for error in errors]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(CSV_COLUMNS)
    for line in sorted(lines, key=lambda item: item["account_id"]):
        writer.writerow([escape_cell(line[column]) for column in CSV_COLUMNS])
    return buffer.getvalue()
