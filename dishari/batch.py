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

ID_COLUMN = "account_id"
CSV_COLUMNS = ("account_id", "verdict_a", "verdict_b", "changed", "clause_a", "clause_b", "missing")
CLAUSE_SEPARATOR = " | "
TRUE_TEXT = frozenset({"true", "yes", "y", "1"})
FALSE_TEXT = frozenset({"false", "no", "n", "0"})
# Excel, LibreOffice and Sheets treat these leading characters as the start of a formula.
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_INTEGER = re.compile(r"[+-]?[0-9]+")
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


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
    fact out (missing), never zero or false. Row numbers in errors count the header as row 1,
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
    columns = header[1:]
    for name in columns:
        if name not in types:
            raise BookError(f"Unknown column: {name}. Every column after account_id must be a registered field.")
        metadata = types[name]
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
        facts = {}
        for name, cell in zip(columns, record[1:]):
            cell = cell.strip()
            if cell:
                facts[name] = _convert(cell, types[name], number, name)
        rows.append({"id": account_id, "facts": facts})
    return rows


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


def clause(decided_by: list[dict]) -> str:
    """The rule's source sentences that decided a verdict, in order, each once."""
    sentences = []
    for item in decided_by:
        sentence = item.get("source") or item.get("reason")
        if sentence and sentence not in sentences:
            sentences.append(sentence)
    return CLAUSE_SEPARATOR.join(sentences)


def report_rows(result: dict, *, two_rules: bool) -> list[dict]:
    """One row shape for both modes, from flag_rows() or compare() output, sorted by account_id."""
    if two_rules:
        rows = [{
            "account_id": change["id"], "verdict_a": change["verdict_a"], "verdict_b": change["verdict_b"],
            "changed": True, "decided_by_a": change["decided_by_a"], "decided_by_b": change["decided_by_b"],
            "missing": sorted(set(change["missing_a"]) | set(change["missing_b"])),
        } for change in result["changes"]]
    else:
        rows = [{
            "account_id": row["id"], "verdict_a": row["verdict"], "verdict_b": None, "changed": None,
            "decided_by_a": row["decided_by"], "decided_by_b": None, "missing": row["missing"],
        } for row in result["flagged"]]
    return sorted(rows, key=lambda row: row["account_id"])


def escape_cell(value: str) -> str:
    """Prefix ' so a spreadsheet shows a cell from bank data as text instead of running it."""
    return "'" + value if value.startswith(FORMULA_PREFIXES) else value


def to_csv(rows: list[dict], errors: list[dict]) -> str:
    """CSV_COLUMNS for every reported row, then each row error as verdict_a "error" with its message
    in clause_a, so nothing silently drops out of the spreadsheet. Sorted by account_id."""
    lines = [{
        "account_id": row["account_id"], "verdict_a": row["verdict_a"], "verdict_b": row["verdict_b"] or "",
        "changed": "" if row["changed"] is None else str(row["changed"]).lower(),
        "clause_a": clause(row["decided_by_a"]), "clause_b": clause(row["decided_by_b"] or []),
        "missing": CLAUSE_SEPARATOR.join(row["missing"]),
    } for row in rows]
    lines += [{"account_id": error["account_id"], "verdict_a": "error", "verdict_b": "", "changed": "",
               "clause_a": error["message"], "clause_b": "", "missing": ""} for error in errors]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(CSV_COLUMNS)
    for line in sorted(lines, key=lambda item: item["account_id"]):
        writer.writerow([escape_cell(line[column]) for column in CSV_COLUMNS])
    return buffer.getvalue()
