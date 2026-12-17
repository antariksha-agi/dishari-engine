"""SQLite persistence for compiled schemes and privacy-safe evaluation records."""

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime
from math import isfinite
from pathlib import Path
from time import monotonic
from urllib.parse import unquote

from . import registry


class DatabaseError(Exception):
    """Base class for controlled persistence errors."""


class DatabaseConfigurationError(DatabaseError):
    """Database or hash configuration is unavailable or unsupported."""


class DatabaseInitializationError(DatabaseError):
    """The database cannot be initialized or needs a migration."""


class DatabaseOperationError(DatabaseError):
    """SQLite could not complete the operation."""


class DatabaseDeadlineError(DatabaseError):
    """The write deadline elapsed before the transaction could commit."""


class InvalidSchemeRecordError(DatabaseError):
    """Scheme metadata or publication evidence is invalid."""


class RuleNotExecutableError(InvalidSchemeRecordError):
    """A rule that would be stored live cannot be evaluated. str() stays generic; .reason says why."""

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class DuplicateSchemeVersionError(DatabaseError):
    """The scheme revision already exists."""


class SchemeNotFoundError(DatabaseError):
    """The exact scheme revision is absent."""


class InvalidEvaluationRecordError(DatabaseError):
    """The returned evaluation or its inputs cannot be safely stored."""


class InvalidReviewError(DatabaseError):
    """An officer decision is missing its reviewer, decision, or rejection reason."""


class SchemeNotReviewableError(DatabaseError):
    """Only verifier-passed (live) revisions can receive an officer decision."""


class SelfApprovalError(DatabaseError):
    """Maker-checker: the officer who authored a revision cannot approve it."""


class DuplicateReviewError(DatabaseError):
    """The revision already has an officer decision. Decisions are final."""


class EvaluationNotFoundError(DatabaseError):
    """The evaluation ID is absent."""


class FactsMismatchError(DatabaseError):
    """Replay facts do not hash to the stored facts_hash."""


class RegistryChangedError(DatabaseError):
    """The fact registry version changed since the decision, so a replay would not be faithful."""


class InvalidMappingTemplateError(DatabaseError):
    """A mapping template record is malformed."""


class DuplicateMappingTemplateError(DatabaseError):
    """A mapping template with this name already exists; names are unique and templates immutable."""


class InvalidRegistryExtensionError(DatabaseError):
    """A registry extension proposal or decision is invalid; the message names keys, never values."""


class RegistryExtensionConflictError(DatabaseError):
    """The field name is already approved or awaiting a decision, or the proposal was decided already."""


class RegistryExtensionNotFoundError(DatabaseError):
    """No registry extension proposal has this seq."""


class SchemeNotApprovedError(DatabaseError):
    """The revision cannot decide applicants: it is quarantined, awaiting approval, or rejected."""

    def __init__(self, review_state: str, reviewer: str | None = None) -> None:
        self.review_state = review_state
        self.reviewer = reviewer
        super().__init__(f"Scheme revision is {review_state}.")


_SCHEMES_SQL = """
CREATE TABLE IF NOT EXISTS schemes (
    scheme_id TEXT NOT NULL CHECK (length(trim(scheme_id)) > 0),
    name TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (typeof(version) = 'integer' AND version > 0),
    source_text TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    envelope TEXT NOT NULL CHECK (json_valid(envelope) AND json_type(envelope) = 'object'),
    verification TEXT NOT NULL CHECK (json_valid(verification) AND json_type(verification) = 'object'),
    status TEXT NOT NULL CHECK (status IN ('live', 'quarantined') AND json_extract(verification, '$.status') IS status),
    channel TEXT NOT NULL,
    compiled_at TEXT NOT NULL,
    PRIMARY KEY (scheme_id, version)
)
"""
_EVALUATIONS_SQL = """
CREATE TABLE IF NOT EXISTS evaluations (
    id INTEGER PRIMARY KEY,
    scheme_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    evaluation_date TEXT NOT NULL,
    facts_hash TEXT NOT NULL CHECK (length(facts_hash) = 64 AND facts_hash NOT GLOB '*[^0-9a-f]*'),
    verdict TEXT NOT NULL CHECK (verdict IN ('eligible', 'not_eligible', 'insufficient_data')),
    decided_by TEXT NOT NULL CHECK (json_valid(decided_by) AND json_type(decided_by) = 'array'),
    missing TEXT NOT NULL CHECK (json_valid(missing) AND json_type(missing) = 'array'),
    created_at TEXT NOT NULL,
    {bank_as_of},
    FOREIGN KEY (scheme_id, version) REFERENCES schemes (scheme_id, version)
)
"""
# bank_profile.as_of of the evaluation's inline bank profile; NULL when none was sent. Written exactly
# as SQLite writes it into an older table on ALTER TABLE ADD COLUMN (after the last column), so a
# migrated database and a new one have the same schema text.
_BANK_AS_OF_COLUMN = ("bank_as_of TEXT CHECK (bank_as_of IS NULL OR (length(bank_as_of) = 10 "
                      "AND bank_as_of GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'))")
_LEGACY_EVALUATIONS_SQL = _EVALUATIONS_SQL.replace("    {bank_as_of},\n", "")
_EVALUATIONS_SQL = _EVALUATIONS_SQL.replace("{bank_as_of}", _BANK_AS_OF_COLUMN)
_EVALUATION_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS evaluations_scheme_version_idx ON evaluations (scheme_id, version)
"""
# One final officer decision per revision. Whether the revision is live is enforced in decide(),
# inside the same write transaction, because a CHECK constraint cannot read another table.
_APPROVALS_SQL = """
CREATE TABLE IF NOT EXISTS approvals (
    scheme_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    reviewer TEXT NOT NULL CHECK (length(trim(reviewer)) > 0),
    decision TEXT NOT NULL CHECK (decision IN ('approved', 'rejected')),
    reason TEXT CHECK (decision = 'approved' OR (reason IS NOT NULL AND length(trim(reason)) > 0)),
    decided_at TEXT NOT NULL,
    PRIMARY KEY (scheme_id, version),
    FOREIGN KEY (scheme_id, version) REFERENCES schemes (scheme_id, version)
)
"""
# One chained entry per stored evaluation. entry_hash covers prev_hash, so rewriting any past entry
# breaks every later link unless the whole tail is recomputed; GET /proof/head anchors against that.
_HEX64 = "length({0}) = 64 AND {0} NOT GLOB '*[^0-9a-f]*'"
_PROOF_LOG_SQL = f"""
CREATE TABLE IF NOT EXISTS proof_log (
    seq INTEGER PRIMARY KEY,
    evaluation_id INTEGER UNIQUE NOT NULL REFERENCES evaluations (id),
    prev_hash TEXT NOT NULL CHECK ({_HEX64.format("prev_hash")}),
    entry_hash TEXT NOT NULL CHECK ({_HEX64.format("entry_hash")}),
    created_at TEXT NOT NULL
)
"""
# A human-confirmed bank export layout (dishari.mapping). Column names, formats and codes only:
# never a customer value. Content is validated against the registry by the API before it is saved.
_MAPPING_TEMPLATES_SQL = """
CREATE TABLE IF NOT EXISTS mapping_templates (
    name TEXT PRIMARY KEY NOT NULL CHECK (length(trim(name)) > 0),
    source_system TEXT NOT NULL CHECK (length(trim(source_system)) > 0),
    version INTEGER NOT NULL CHECK (typeof(version) = 'integer' AND version > 0),
    json TEXT NOT NULL CHECK (json_valid(json) AND json_type(json) = 'object'),
    created_by TEXT NOT NULL CHECK (length(trim(created_by)) > 0),
    created_at TEXT NOT NULL
)
"""
# Officer-approved registry fields (dishari.registry, "officer-approved extensions"). A decided row
# never changes and an approved one is never deleted: the triggers refuse it even to direct SQL, and
# row_hash, set at approval, is re-checked every time the effective registry is built.
_REGISTRY_EXTENSIONS_SQL = f"""
CREATE TABLE IF NOT EXISTS registry_extensions (
    seq INTEGER PRIMARY KEY,
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    type TEXT NOT NULL CHECK (type IN ('integer', 'decimal', 'boolean', 'date', 'string')),
    unit TEXT,
    classification TEXT NOT NULL CHECK (classification IN ('not_suggestible', 'immutable')),
    label TEXT NOT NULL CHECK (length(trim(label)) > 0),
    definition TEXT NOT NULL CHECK (length(trim(definition)) > 0),
    source_sentence TEXT NOT NULL CHECK (length(trim(source_sentence)) > 0),
    doc_id TEXT NOT NULL CHECK (length(trim(doc_id)) > 0),
    status TEXT NOT NULL CHECK (status IN ('proposed', 'approved', 'rejected')),
    proposed_by TEXT NOT NULL CHECK (length(trim(proposed_by)) > 0),
    decided_by TEXT CHECK (decided_by IS NULL OR length(trim(decided_by)) > 0),
    reason TEXT,
    decided_at TEXT,
    approved_index INTEGER UNIQUE CHECK (approved_index IS NULL OR approved_index > 0),
    row_hash TEXT CHECK (row_hash IS NULL OR ({_HEX64.format("row_hash")})),
    CHECK ((status = 'proposed') = (decided_by IS NULL AND decided_at IS NULL)),
    CHECK ((status = 'approved') = (approved_index IS NOT NULL AND row_hash IS NOT NULL)),
    CHECK (status != 'rejected' OR (reason IS NOT NULL AND length(trim(reason)) > 0))
)
"""
_REGISTRY_EXTENSIONS_NAME_SQL = """
CREATE UNIQUE INDEX IF NOT EXISTS registry_extensions_approved_name ON registry_extensions (name)
WHERE status = 'approved'
"""
_REGISTRY_EXTENSIONS_FINAL_SQL = """
CREATE TRIGGER IF NOT EXISTS registry_extensions_final BEFORE UPDATE ON registry_extensions
WHEN OLD.status != 'proposed' OR NEW.seq IS NOT OLD.seq OR NEW.name IS NOT OLD.name
  OR NEW.type IS NOT OLD.type OR NEW.unit IS NOT OLD.unit OR NEW.classification IS NOT OLD.classification
  OR NEW.label IS NOT OLD.label OR NEW.definition IS NOT OLD.definition
  OR NEW.source_sentence IS NOT OLD.source_sentence OR NEW.doc_id IS NOT OLD.doc_id
  OR NEW.proposed_by IS NOT OLD.proposed_by
BEGIN SELECT RAISE(ABORT, 'Registry extension is immutable.'); END
"""
_REGISTRY_EXTENSIONS_KEEP_SQL = """
CREATE TRIGGER IF NOT EXISTS registry_extensions_keep BEFORE DELETE ON registry_extensions
WHEN OLD.status != 'proposed'
BEGIN SELECT RAISE(ABORT, 'Decided registry extensions cannot be deleted.'); END
"""
_SCHEMA = (_SCHEMES_SQL, _EVALUATIONS_SQL, _EVALUATION_INDEX_SQL, _APPROVALS_SQL, _PROOF_LOG_SQL,
           _MAPPING_TEMPLATES_SQL, _REGISTRY_EXTENSIONS_SQL, _REGISTRY_EXTENSIONS_NAME_SQL,
           _REGISTRY_EXTENSIONS_FINAL_SQL, _REGISTRY_EXTENSIONS_KEEP_SQL)
_EXTENSION_KEYS = ("name", "type", "unit", "classification", "label", "definition", "source_sentence", "doc_id",
                   "proposed_by")
GENESIS_HASH = "0" * 64
_PROOF_SOURCE_SELECT = """
SELECT e.*, s.source_hash AS source_hash, s.envelope AS envelope
FROM evaluations AS e LEFT JOIN schemes AS s ON s.scheme_id = e.scheme_id AND s.version = e.version
"""
REVIEW_STATES = ("quarantined", "awaiting_approval", "approved", "rejected")
# review_state is derived, never stored, so it cannot disagree with the two tables it reads.
_REVIEW_SELECT = """
SELECT s.*, a.reviewer AS reviewer, a.reason AS review_reason,
       CASE WHEN s.status = 'quarantined' THEN 'quarantined'
            WHEN a.decision IS NULL THEN 'awaiting_approval'
            ELSE a.decision END AS review_state
FROM schemes AS s LEFT JOIN approvals AS a ON a.scheme_id = s.scheme_id AND a.version = s.version
"""
_CHECKS = frozenset({"schema", "number_grounding", "direction", "coverage", "structural_sanity"})
_VERDICTS = frozenset({"eligible", "not_eligible", "insufficient_data"})
_OPERATORS = frozenset({"eq", "in", "not_in", "lt", "lte", "gt", "gte", "between", "is_true", "issued_within"})
_CLOSED_REASON = "Scheme is not open on the evaluation date."
_BAD_SCHEME = "Scheme metadata is invalid."
_BAD_EVALUATION = "Evaluation record is invalid."
_BAD_EVIDENCE = "Evaluation evidence does not match the stored scheme."


def _sqlite_path(database_url: str | None) -> Path:
    message = "DATABASE_URL must point to an absolute SQLite file."
    url = os.environ.get("DATABASE_URL") if database_url is None else database_url
    if not isinstance(url, str) or not url.startswith("sqlite:///"):
        raise DatabaseConfigurationError(message)
    encoded_path = url.removeprefix("sqlite:///")
    if "?" in encoded_path or "#" in encoded_path or re.search(r"%(?![0-9a-fA-F]{2})", encoded_path):
        raise DatabaseConfigurationError(message)
    try:
        configured = unquote(encoded_path, errors="strict")
    except UnicodeError:
        raise DatabaseConfigurationError(message) from None
    path = Path(configured)
    if (
        not configured or configured != configured.strip()
        or configured.startswith("//") or configured.endswith("/")
        or any(character in configured for character in ("\\", "\x00"))
        or ":" in configured[len(path.drive):] or not path.is_absolute()
        or ".." in path.parts or not path.name
    ):
        raise DatabaseConfigurationError(message)
    try:
        path.as_uri().encode("utf-8")
    except UnicodeError:
        raise DatabaseConfigurationError(message) from None
    return path


def _is_text(value: object) -> bool:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def _positive_int(value: object) -> bool:
    return type(value) is int and 0 < value <= 2**63 - 1


def _require_identity(scheme_id: str, version: int | None, error: type[DatabaseError], message: str) -> None:
    if not _is_text(scheme_id) or (version is not None and not _positive_int(version)):
        raise error(message)


def _is_date(value: object) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_timestamp(value: object) -> bool:
    if not _is_text(value) or "T" not in value:
        return False
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except ValueError:
        return False


def _check_json_types(value: object) -> None:
    if type(value) is dict:
        for key, child in value.items():
            if type(key) is not str:
                raise ValueError
            _check_json_types(child)
    elif type(value) is list:
        for child in value:
            _check_json_types(child)
    elif type(value) not in {str, bool, int, float, type(None)}:
        raise ValueError


def _json_text(value: object, error: type[DatabaseError], message: str, *, canonical: bool = False) -> str:
    try:
        _check_json_types(value)
        encoded = json.dumps(
            value, sort_keys=canonical, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        )
        encoded.encode("utf-8")
        return encoded
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise error(message) from None


def hash_facts(facts: dict, salt: str | None = None) -> str:
    """Hash compact, sorted UTF-8 JSON followed by the UTF-8 salt, as lowercase hex."""
    configured = os.environ.get("FACTS_SALT") if salt is None else salt
    if not _is_text(configured):
        raise DatabaseConfigurationError("FACTS_SALT must contain a nonempty secret.")
    if type(facts) is not dict:
        raise InvalidEvaluationRecordError("Applicant facts must be a JSON object.")
    canonical = _json_text(facts, InvalidEvaluationRecordError, "Applicant facts must be valid JSON.", canonical=True)
    digest = hashlib.sha256(canonical.encode("utf-8"))
    digest.update(configured.encode("utf-8"))
    return digest.hexdigest()


PROVENANCE_HASH_PREFIX = "dishari-facts-with-provenance-v1\n"
BANK_PROFILE_HASH_PREFIX = "dishari-facts-with-bank-profile-v1\n"


def hash_evaluation_input(facts: dict, provenance: dict | None, salt: str | None = None,
                          bank_profile: dict | None = None) -> str:
    """hash_facts(facts) when no provenance was given, so earlier rows still replay. Otherwise the
    hash covers facts and provenance; the prefix keeps the two forms from ever colliding.

    With a bank profile the hash covers facts, provenance (or null) and the whole profile, under its
    own prefix, so a decision made with one profile can be replayed only with that same profile."""
    if bank_profile is not None:
        if type(facts) is not dict or type(bank_profile) is not dict or (
                provenance is not None and type(provenance) is not dict):
            raise InvalidEvaluationRecordError("Applicant facts, provenance and bank profile must be JSON objects.")
        canonical = _json_text({"facts": facts, "provenance": provenance or None, "bank_profile": bank_profile},
                               InvalidEvaluationRecordError, "Applicant facts must be valid JSON.", canonical=True)
        return _salted_hash(BANK_PROFILE_HASH_PREFIX + canonical, salt)
    if not provenance:
        return hash_facts(facts, salt)
    if type(facts) is not dict or type(provenance) is not dict:
        raise InvalidEvaluationRecordError("Applicant facts and provenance must be JSON objects.")
    canonical = _json_text({"facts": facts, "provenance": provenance}, InvalidEvaluationRecordError,
                           "Applicant facts must be valid JSON.", canonical=True)
    return _salted_hash(PROVENANCE_HASH_PREFIX + canonical, salt)


def _salted_hash(text: str, salt: str | None) -> str:
    configured = os.environ.get("FACTS_SALT") if salt is None else salt
    if not _is_text(configured):
        raise DatabaseConfigurationError("FACTS_SALT must contain a nonempty secret.")
    digest = hashlib.sha256(text.encode("utf-8"))
    digest.update(configured.encode("utf-8"))
    return digest.hexdigest()


def _trusted_facts(facts: dict, provenance: dict | None, contract: dict, evaluation_date: str) -> dict:
    """The facts evaluate() actually saw: those whose provenance meets the registry's rules."""
    from .provenance import apply_provenance

    return apply_provenance(facts, provenance, contract, evaluation_date)[0]


def _registry_data() -> dict:
    """registry.json: the base every effective registry is built on."""
    try:
        data = registry.load()
        return registry.load_base() if "base_version" in data else data
    except registry.RegistryLoadError:
        raise DatabaseConfigurationError("The fact registry is unavailable or invalid.") from None


def _extension_row_hash(row: sqlite3.Row | dict) -> str:
    """sha256 of the canonical approved row: everything that defines the field and its approval."""
    record = dict(row)
    payload = {key: record[key] for key in ("seq", *_EXTENSION_KEYS, "status", "decided_by", "decided_at",
                                            "approved_index")}
    canonical = _json_text(payload, DatabaseOperationError, "Registry extension is invalid.", canonical=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _approved_extensions(connection: sqlite3.Connection, limit: int | None = None) -> list[dict]:
    """Approved rows in approval order, each re-hashed. Raise RegistryLoadError if any was altered."""
    rows = [dict(row) for row in connection.execute(
        "SELECT * FROM registry_extensions WHERE status = 'approved' ORDER BY approved_index")]
    if [row["approved_index"] for row in rows] != list(range(1, len(rows) + 1)) or any(
        _extension_row_hash(row) != row["row_hash"] for row in rows
    ):
        raise registry.RegistryLoadError("Registry extensions are invalid.")
    return rows if limit is None else rows[:limit]


def _effective(connection: sqlite3.Connection, version: str | None = None, base: dict | None = None) -> dict:
    """The effective registry now, or the exact snapshot named by version.

    Raise RegistryLoadError if registry.json or the extensions cannot be read, or if version is not
    base + n approved extensions with n no larger than what has been approved.
    """
    base = _registry_data() if base is None else base
    approved = _approved_extensions(connection)
    if version is not None:
        count = registry.extension_count(version, base["version"])
        if count is None or count > len(approved):
            raise registry.RegistryVersionUnavailable("Fact registry version cannot be rebuilt.")
        approved = approved[:count]
    return registry.merge_extensions(base, approved)


def _sql_signature(sql: str) -> str:
    return " ".join(sql.replace("IF NOT EXISTS ", "").split())


def _check_schema(connection: sqlite3.Connection, *, allow_missing: bool = False) -> None:
    definitions = connection.execute(
        """SELECT sql FROM sqlite_master
           WHERE name IN ('schemes', 'evaluations', 'evaluations_scheme_version_idx', 'approvals', 'proof_log',
                          'mapping_templates', 'registry_extensions', 'registry_extensions_approved_name',
                          'registry_extensions_final', 'registry_extensions_keep')"""
    )
    observed = {_sql_signature(row[0]) for row in definitions if row[0] is not None}
    expected = {_sql_signature(sql) for sql in _SCHEMA}
    if not observed <= expected or (not allow_missing and observed != expected):
        raise DatabaseInitializationError("Database schema is missing or incompatible. Initialize or migrate it explicitly.")


def _rule_hash(envelope_text: str) -> str:
    """SHA-256 of the stored envelope as canonical JSON, so any edit to the stored rule changes it."""
    canonical = _json_text(json.loads(envelope_text), DatabaseOperationError, "Stored envelope is invalid.",
                           canonical=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _entry_hash(seq: int, prev_hash: str, evaluation: sqlite3.Row | dict) -> str:
    """sha256 over canonical JSON of the entry position and every stored part of the decision."""
    canonical = _json_text(_entry_payload(seq, prev_hash, evaluation), DatabaseOperationError,
                           "Proof entry is invalid.", canonical=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _entry_payload(seq: int, prev_hash: str, evaluation: sqlite3.Row | dict) -> dict:
    """What a proof entry hashes."""
    record = dict(evaluation)
    payload = {
        "seq": seq, "prev_hash": prev_hash, "evaluation_id": record["id"],
        "scheme_id": record["scheme_id"], "version": record["version"], "source_hash": record["source_hash"],
        "rule_hash": _rule_hash(record["envelope"]),
        "evaluation_date": record["evaluation_date"], "facts_hash": record["facts_hash"],
        "verdict": record["verdict"], "decided_by": json.loads(record["decided_by"]),
        "missing": json.loads(record["missing"]), "created_at": record["created_at"],
    }
    # The registry snapshot the decision used. A plain base version ("2") is left out so entries
    # written before extensions existed hash exactly as they always did; it is also in rule_hash.
    registry_version = json.loads(record["envelope"]).get("fact_schema_version")
    if isinstance(registry_version, str) and "." in registry_version:
        payload["registry_version"] = registry_version
    # Likewise only when a bank profile was sent, so every earlier entry hashes as it always did.
    if record.get("bank_as_of") is not None:
        payload["bank_as_of"] = record["bank_as_of"]
    return payload


def _append_proof_entry(connection: sqlite3.Connection, evaluation_id: int, created_at: str) -> None:
    """Chain one evaluation onto the log. Must run inside the caller's write transaction."""
    last = connection.execute("SELECT seq, entry_hash FROM proof_log ORDER BY seq DESC LIMIT 1").fetchone()
    seq, prev_hash = (1, GENESIS_HASH) if last is None else (last["seq"] + 1, last["entry_hash"])
    evaluation = connection.execute(f"{_PROOF_SOURCE_SELECT} WHERE e.id = ?", (evaluation_id,)).fetchone()
    connection.execute(
        "INSERT INTO proof_log (seq, evaluation_id, prev_hash, entry_hash, created_at) VALUES (?, ?, ?, ?, ?)",
        (seq, evaluation_id, prev_hash, _entry_hash(seq, prev_hash, evaluation), created_at),
    )


def _decode_row(row: sqlite3.Row, *json_columns: str) -> dict:
    record = dict(row)
    try:
        for name in json_columns:
            record[name] = json.loads(record[name])
    except (ValueError, TypeError, RecursionError):
        raise DatabaseOperationError("Stored database JSON is invalid.") from None
    return record


def same_person(a: str, b: str) -> bool:
    """Names compared case-insensitively with whitespace collapsed, so "A. Sen" and " a.  sen" match."""
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def authorship(envelope: object) -> dict:
    """{"method": "model" | "officer", "author": str | None, "based_on_version": int | None} of a revision."""
    compiled_with = envelope.get("compiled_with") if isinstance(envelope, dict) else None
    if isinstance(compiled_with, dict) and compiled_with.get("method") == "officer":
        author = compiled_with.get("author")
        based_on = compiled_with.get("based_on_version")
        return {"method": "officer", "author": author if isinstance(author, str) else None,
                "based_on_version": based_on if type(based_on) is int else None}
    return {"method": "model", "author": None, "based_on_version": None}


def _pass_checks(verification: dict) -> bool:
    checks = verification.get("checks")
    if not isinstance(checks, list) or len(checks) != len(_CHECKS):
        return False
    names = set()
    for check in checks:
        if (
            not isinstance(check, dict) or not isinstance(check.get("check"), str)
            or check.get("passed") is not True or not isinstance(check.get("detail"), str)
        ):
            return False
        names.add(check["check"])
    return names == _CHECKS and verification.get("review_reasons") == []


def _attested(envelope: dict, verification: dict) -> bool:
    """A live officer revision whose verifier reasons were all attested (see dishari/attestation.py)."""
    from .attestation import attested_live  # imported here: attestation imports the verifier

    return attested_live(envelope, verification)


def _scalar(value: object) -> bool:
    return type(value) in {str, bool, int} or (type(value) is float and isfinite(value))


def _threshold(op: str, value: object) -> bool:
    """A {"mul": [coef, bank_field]} operand on lt/lte/gt/gte (the evaluator checks the rest)."""
    from .arithmetic import MUL_OPS, MulError, parse_mul

    if op not in MUL_OPS:
        return False
    try:
        parse_mul(value)
    except MulError:
        return False
    return True


def _trusted_leaves(rule: dict) -> list[dict]:
    leaves = []
    nodes = [rule]
    while nodes:
        node = nodes.pop()
        if not isinstance(node, dict) or "needs_human_review" in node:
            raise InvalidSchemeRecordError("A live scheme must have a valid rule without human-review nodes.")
        if node.keys() == {"not"}:
            nodes.append(node["not"])
        elif node.keys() in ({"all"}, {"any"}):
            children = node.get("all", node.get("any"))
            if not isinstance(children, list) or not children:
                raise InvalidSchemeRecordError("A live scheme has an invalid rule tree.")
            nodes.extend(reversed(children))
        elif node.keys() in ({"preference", "source"}, {"discretion", "source"}):
            if not all(_is_text(value) for value in node.values()):
                raise InvalidSchemeRecordError("A live scheme has an invalid rule note.")
        else:
            op = node.get("op")
            expected = {"field", "op", "source"} if op == "is_true" else {"field", "op", "source", "value"}
            if (
                node.keys() != expected or not _is_text(node.get("field")) or not _is_text(node.get("source"))
                or not isinstance(op, str) or op not in _OPERATORS
            ):
                raise InvalidSchemeRecordError("A live scheme has an invalid rule leaf.")
            if op != "is_true":
                value = node["value"]
                if op in {"in", "not_in", "between"}:
                    valid = type(value) is list and all(_scalar(item) for item in value)
                    if op == "between" and valid:
                        valid = len(value) == 2
                else:
                    valid = _scalar(value) or _threshold(op, value)
                if not valid:
                    raise InvalidSchemeRecordError("A live scheme has an invalid rule operand.")
            leaves.append(node)
    return leaves


def check_executable(envelope: dict, contract: dict, on_date: str) -> None:
    """Raise RuleNotExecutableError unless the evaluator can run this rule (what a live revision needs)."""
    try:
        _trusted_leaves(envelope["rule"])
    except InvalidSchemeRecordError as exc:
        raise RuleNotExecutableError(str(exc), str(exc)) from None
    # The verifier attests to provenance. This only makes sure its rule is executable.
    from .evaluate import UnsupportedRuleError, build_evaluator

    try:
        evaluate = build_evaluator(contract)
        evaluate({}, envelope, on_date)
    except UnsupportedRuleError as exc:
        raise RuleNotExecutableError("Live scheme contains an invalid evaluation rule.", str(exc)) from None
    except registry.RegistryLoadError:
        raise RuleNotExecutableError("Live scheme contains an invalid evaluation rule.",
                                     "Fact registry could not be loaded.") from None


def _closed_evidence(envelope: dict, evaluation_date: str) -> dict | None:
    start, end = envelope.get("valid_from"), envelope.get("valid_to")
    if (start is not None and evaluation_date < start) or (end is not None and evaluation_date > end):
        return {"reason": _CLOSED_REASON, "evaluation_date": evaluation_date, "valid_from": start, "valid_to": end}
    return None


def _sanitize_evidence(envelope: dict, evaluation_date: str, verdict: str, decisions: list) -> list[dict]:
    closed = _closed_evidence(envelope, evaluation_date)
    if closed is not None:
        if verdict != "not_eligible" or decisions != [closed]:
            raise InvalidEvaluationRecordError(_BAD_EVIDENCE)
        return [closed]

    leaves = _trusted_leaves(envelope["rule"])
    indexed: dict[tuple, list[dict]] = {}
    for leaf in leaves:
        key = (leaf["field"], leaf["op"], _json_text(leaf.get("value"), InvalidEvaluationRecordError, _BAD_EVIDENCE))
        if leaf not in indexed.setdefault(key, []):
            indexed[key].append(leaf)

    safe = []
    for decision in decisions:
        if (
            not isinstance(decision, dict) or not _is_text(decision.get("field"))
            or not _is_text(decision.get("op")) or not _is_text(decision.get("source"))
            or not _scalar(decision.get("fact"))
        ):
            raise InvalidEvaluationRecordError(_BAD_EVIDENCE)
        keys = {"field", "op", "source", "fact"}
        if decision["op"] != "is_true":
            keys.add("value")
        if _threshold(decision["op"], decision.get("value")):
            # The computed threshold is reproducible from the rule and the hashed bank profile.
            if not isinstance(decision.get("threshold"), str):
                raise InvalidEvaluationRecordError(_BAD_EVIDENCE)
            keys.add("threshold")
        if "negated" in decision:
            if decision["negated"] is not True:
                raise InvalidEvaluationRecordError(_BAD_EVIDENCE)
            keys.add("negated")
        if decision.keys() != keys:
            raise InvalidEvaluationRecordError(_BAD_EVIDENCE)

        operand = _json_text(decision.get("value"), InvalidEvaluationRecordError, _BAD_EVIDENCE)
        candidates = indexed.get((decision["field"], decision["op"], operand), [])
        source = decision["source"]
        matches = [leaf for leaf in candidates if leaf["source"] == source]
        if not matches and source.endswith(" ...") and source[:-4].strip():
            # The brief's scholarship response uses an excerpt. Store the full scheme source.
            matches = [leaf for leaf in candidates if leaf["source"].startswith(source[:-4] + " ")]
        if len(matches) != 1:
            raise InvalidEvaluationRecordError(_BAD_EVIDENCE)
        safe.append(matches[0])
    return safe


_RESULT_KEYS = frozenset({"verdict", "decided_by", "missing", "info"})


def _validate_evaluation(result: dict, facts: dict, contract: dict) -> tuple[str, list, list[str]]:
    if isinstance(result, dict) and "bank_profile_missing" in result:
        names = result["bank_profile_missing"]
        if (not isinstance(names, list) or not names or len(names) != len(set(names))
                or not all(isinstance(name, str) and registry.is_bank_field(contract["fields"].get(name))
                           for name in names)
                or result.get("verdict") != "insufficient_data"):
            raise InvalidEvaluationRecordError("Evaluation contains invalid bank profile field names.")
        result = {key: value for key, value in result.items() if key != "bank_profile_missing"}
    if (
        not isinstance(result, dict) or result.keys() != _RESULT_KEYS
        or not isinstance(result["verdict"], str) or result["verdict"] not in _VERDICTS
        or not isinstance(result["decided_by"], list) or not isinstance(result["missing"], list)
        or not isinstance(result["info"], list) or not all(isinstance(note, str) for note in result["info"])
    ):
        raise InvalidEvaluationRecordError(_BAD_EVALUATION)
    verdict = result["verdict"]
    decisions, missing = result["decided_by"].copy(), result["missing"].copy()
    if verdict == "insufficient_data":
        if decisions:
            raise InvalidEvaluationRecordError(_BAD_EVALUATION)
    elif missing or not decisions:
        raise InvalidEvaluationRecordError(_BAD_EVALUATION)

    applicant_fields = {
        name for name, field in contract["fields"].items()
        # A book_prepass field is never supplied by one applicant but is reported missing without the book.
        if "computed_by" in field
        or ("derived_from" not in field and field.get("applicant_supplied") is not False)
    }
    applicant_fields.update(
        f"{namespace}.{document}"
        for namespace in contract["document_fields"] for document in contract["documents"]
    )
    if (
        not all(isinstance(name, str) and name in applicant_fields and name not in facts for name in missing)
        or len(missing) != len(set(missing))
    ):
        raise InvalidEvaluationRecordError("Evaluation contains invalid missing field names.")
    return verdict, decisions, missing


class Database:
    """A SQLite file with short-lived connections and explicit initialization."""

    def __init__(self, database_url: str | None = None, *, facts_salt: str | None = None) -> None:
        self._path = _sqlite_path(database_url)
        self._facts_salt = facts_salt

    @contextmanager
    def _connection(
        self, *, write: bool = False, initialize: bool = False, deadline: float | None = None,
    ) -> Iterator[sqlite3.Connection]:
        uri = f"{self._path.as_uri()}?mode={'rwc' if initialize else 'rw'}"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=_lock_timeout(deadline))) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA foreign_keys = ON")
                with connection:
                    if write:
                        connection.execute("BEGIN IMMEDIATE")
                    if not initialize:
                        _check_schema(connection)
                    yield connection
                    if deadline is not None:
                        milliseconds = int(_lock_timeout(deadline) * 1000)
                        # SQLite PRAGMA syntax requires a literal, sourced only from our numeric budget.
                        connection.execute(f"PRAGMA busy_timeout = {milliseconds}")
        except sqlite3.Error:
            _lock_timeout(deadline)
            if initialize:
                raise DatabaseInitializationError("SQLite initialization failed.") from None
            raise DatabaseOperationError("SQLite could not complete the database operation.") from None

    def init_db(self) -> None:
        """Create or verify the schema atomically. Existing rows are preserved.

        An evaluations table from before bank profiles gains the nullable bank_as_of column; every
        stored row keeps NULL there, so its proof entry hashes exactly as before."""
        with self._connection(write=True, initialize=True) as connection:
            existing = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'evaluations'").fetchone()
            if existing is not None and _sql_signature(existing[0]) == _sql_signature(_LEGACY_EVALUATIONS_SQL):
                connection.execute(f"ALTER TABLE evaluations ADD COLUMN {_BANK_AS_OF_COLUMN}")
            _check_schema(connection, allow_missing=True)
            had_proof_log = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'proof_log'"
            ).fetchone() is not None
            for statement in _SCHEMA:
                connection.execute(statement)
            _check_schema(connection)
            # Backfill only a newly created log. Backfilling an existing one would silently heal a
            # deleted entry instead of letting verify_chain report it.
            if not had_proof_log:
                now = datetime.now(UTC).isoformat()
                ids = [row["id"] for row in connection.execute("SELECT id FROM evaluations ORDER BY id")]
                for evaluation_id in ids:
                    _append_proof_entry(connection, evaluation_id, now)

    def save_scheme(
        self, *, scheme_id: str, name: str, version: int, source_text: str, source_hash: str,
        envelope: dict, verification: dict, status: str, channel: str, compiled_at: str,
        source_use: str | None = None, deadline: float | None = None,
    ) -> dict:
        """Insert an immutable revision. For live writes, supply trusted source-index use."""
        if (
            not all(_is_text(value) for value in (scheme_id, name, source_text, source_hash, channel))
            or not _positive_int(version) or not _is_timestamp(compiled_at)
            or status not in ("live", "quarantined")
            or type(envelope) is not dict or type(verification) is not dict
            or not re.fullmatch(r"sha256:.+", source_hash)
        ):
            raise InvalidSchemeRecordError(_BAD_SCHEME)
        envelope_text = _json_text(envelope, InvalidSchemeRecordError, _BAD_SCHEME)
        verification_text = _json_text(verification, InvalidSchemeRecordError, _BAD_SCHEME)
        # Validate the exact JSON snapshots that will be inserted.
        envelope, verification = json.loads(envelope_text), json.loads(verification_text)
        if "rule" not in envelope or verification.get("status") != status:
            raise InvalidSchemeRecordError(_BAD_SCHEME)
        _registry_data()
        try:
            # The exact registry snapshot the rule was compiled against (base + n approved extensions).
            contract = self.registry_snapshot(envelope.get("fact_schema_version"))
        except registry.RegistryVersionUnavailable:
            contract = None
        if (
            envelope.get("scheme_id") != scheme_id or type(envelope.get("version")) is not int
            or envelope["version"] != version or envelope.get("source_hash") != source_hash
            or contract is None
        ):
            raise InvalidSchemeRecordError("Scheme metadata does not match the envelope.")
        if status == "live":
            if (
                source_use != "compile_now" or not (_pass_checks(verification) or _attested(envelope, verification))
                or not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", source_hash)
            ):
                raise InvalidSchemeRecordError("Live schemes require an eligible source and five passing verifier checks.")
            check_executable(envelope, contract, datetime.fromisoformat(compiled_at).date().isoformat())

        with self._connection(write=True, deadline=deadline) as connection:
            try:
                connection.execute(
                    """INSERT INTO schemes (scheme_id, name, version, source_text, source_hash, envelope,
                                            verification, status, channel, compiled_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (scheme_id, name, version, source_text, source_hash, envelope_text, verification_text,
                     status, channel, compiled_at),
                )
            except sqlite3.IntegrityError as exc:
                if exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY:
                    raise DuplicateSchemeVersionError("Scheme version already exists.") from None
                raise
            row = connection.execute(
                "SELECT * FROM schemes WHERE scheme_id = ? AND version = ?", (scheme_id, version),
            ).fetchone()
            return _decode_row(row, "envelope", "verification")

    def get_scheme(
        self, scheme_id: str, version: int | None = None, *, with_review: bool = False,
    ) -> dict | None:
        """Return an exact or latest stored revision with decoded JSON, or None.

        with_review adds review_state, reviewer and review_reason from the approvals table.
        """
        _require_identity(scheme_id, version, InvalidSchemeRecordError, _BAD_SCHEME)
        select = _REVIEW_SELECT if with_review else "SELECT s.* FROM schemes AS s"
        with self._connection() as connection:
            if version is None:
                row = connection.execute(
                    f"{select} WHERE s.scheme_id = ? ORDER BY s.version DESC LIMIT 1", (scheme_id,),
                ).fetchone()
            else:
                row = connection.execute(
                    f"{select} WHERE s.scheme_id = ? AND s.version = ?", (scheme_id, version),
                ).fetchone()
            return None if row is None else _decode_row(row, "envelope", "verification")

    def get_latest_version(self, scheme_id: str) -> int | None:
        """Return the latest stored revision number, including quarantined revisions."""
        scheme = self.get_scheme(scheme_id)
        return None if scheme is None else scheme["version"]

    def list_schemes(self, *, with_review: bool = False) -> list[dict]:
        """List all revisions by scheme ID ascending and version descending."""
        select = _REVIEW_SELECT if with_review else "SELECT s.* FROM schemes AS s"
        with self._connection() as connection:
            rows = connection.execute(f"{select} ORDER BY s.scheme_id, s.version DESC")
            return [_decode_row(row, "envelope", "verification") for row in rows]

    def review_queue(self) -> list[dict]:
        """Verifier-passed revisions with no officer decision yet, oldest compilation first."""
        with self._connection() as connection:
            rows = connection.execute(
                f"""{_REVIEW_SELECT} WHERE s.status = 'live' AND a.decision IS NULL
                    ORDER BY s.compiled_at, s.scheme_id, s.version"""
            )
            return [_decode_row(row, "envelope", "verification") for row in rows]

    def decide(
        self, scheme_id: str, version: int, *, reviewer: str, decision: str,
        reason: str | None = None, decided_at: str | None = None,
    ) -> dict:
        """Record one final officer decision for an exact live revision and return it."""
        _require_identity(scheme_id, version, InvalidReviewError, "Scheme identity is invalid.")
        timestamp = datetime.now(UTC).isoformat() if decided_at is None else decided_at
        if (
            not _positive_int(version) or not _is_text(reviewer) or not reviewer.strip()
            or decision not in ("approved", "rejected") or not _is_timestamp(timestamp)
            or (reason is not None and not _is_text(reason))
            or (decision == "rejected" and (reason is None or not reason.strip()))
        ):
            raise InvalidReviewError("Officer decision is invalid.")
        with self._connection(write=True) as connection:
            row = connection.execute(
                "SELECT status, envelope FROM schemes WHERE scheme_id = ? AND version = ?", (scheme_id, version),
            ).fetchone()
            if row is None:
                raise SchemeNotFoundError("Scheme version was not found.")
            if row["status"] != "live":
                raise SchemeNotReviewableError("Only verifier-passed revisions can be reviewed.")
            author = authorship(_decode_row(row, "envelope")["envelope"])["author"]
            if decision == "approved" and author is not None and same_person(author, reviewer):
                raise SelfApprovalError("The author of a revision cannot approve it.")
            try:
                connection.execute(
                    """INSERT INTO approvals (scheme_id, version, reviewer, decision, reason, decided_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (scheme_id, version, reviewer, decision, reason, timestamp),
                )
            except sqlite3.IntegrityError as exc:
                if exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY:
                    raise DuplicateReviewError("Scheme revision already has an officer decision.") from None
                raise
            decided = dict(connection.execute(
                "SELECT * FROM approvals WHERE scheme_id = ? AND version = ?", (scheme_id, version),
            ).fetchone())
            return {**decided, "author": author}  # maker (None for a model revision) beside the checker

    def save_evaluation(
        self, scheme_id: str, version: int, evaluation_date: str, facts: dict, result: dict,
        *, provenance: dict | None = None, created_at: str | None = None, bank_profile: dict | None = None,
    ) -> int:
        """Persist a trusted evaluator result for an exact live revision and return its ID.

        facts are the applicant's facts as given; provenance, if any, is hashed with them, and
        facts it disqualifies count as absent when result["missing"] is checked.
        """
        _require_identity(scheme_id, version, InvalidEvaluationRecordError, _BAD_EVALUATION)
        if not _positive_int(version) or not _is_date(evaluation_date):
            raise InvalidEvaluationRecordError(_BAD_EVALUATION)
        timestamp = datetime.now(UTC).isoformat() if created_at is None else created_at
        if not _is_timestamp(timestamp):
            raise InvalidEvaluationRecordError("Evaluation creation timestamp is invalid.")
        facts_hash = hash_evaluation_input(facts, provenance, self._facts_salt, bank_profile)
        _registry_data()
        bank_as_of = None
        if bank_profile is not None:
            from .bank_profile import validate_bank_profile

            try:
                validate_bank_profile(bank_profile, registry.load(), evaluation_date)
            except ValueError:
                raise InvalidEvaluationRecordError(_BAD_EVALUATION) from None
            bank_as_of = bank_profile["as_of"]

        with self._connection(write=True) as connection:
            row = connection.execute(
                f"{_REVIEW_SELECT} WHERE s.scheme_id = ? AND s.version = ?", (scheme_id, version),
            ).fetchone()
            if row is None:
                raise SchemeNotFoundError("Scheme version was not found.")
            if row["status"] != "live":
                raise InvalidEvaluationRecordError("Evaluations can only be stored for live scheme versions.")
            # Same gate as the API, checked again inside the write transaction that stores the verdict.
            if row["review_state"] != "approved":
                raise SchemeNotApprovedError(row["review_state"], row["reviewer"])
            envelope = _decode_row(row, "envelope")["envelope"]
            try:
                # Facts are checked against the registry now; the result against the rule's own snapshot.
                latest = _effective(connection)
                pinned = _effective(connection, envelope.get("fact_schema_version"))
            except registry.RegistryVersionUnavailable:
                raise InvalidEvaluationRecordError("Scheme fact schema cannot be rebuilt from the registry.") from None
            try:
                trusted = _trusted_facts(facts, provenance, latest, evaluation_date)
            except ValueError:
                raise InvalidEvaluationRecordError(_BAD_EVALUATION) from None
            verdict, decisions, missing = _validate_evaluation(result, trusted, pinned)
            evidence = _sanitize_evidence(envelope, evaluation_date, verdict, decisions)
            cursor = connection.execute(
                """INSERT INTO evaluations (scheme_id, version, evaluation_date, facts_hash, verdict,
                                            decided_by, missing, created_at, bank_as_of)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (scheme_id, version, evaluation_date, facts_hash, verdict,
                 _json_text(evidence, InvalidEvaluationRecordError, _BAD_EVIDENCE),
                 _json_text(missing, InvalidEvaluationRecordError, _BAD_EVALUATION), timestamp, bank_as_of),
            )
            # Same transaction: if the proof entry cannot be written, the evaluation is not stored.
            _append_proof_entry(connection, cursor.lastrowid, timestamp)
            return cursor.lastrowid

    def save_mapping_template(self, template: dict, *, created_by: str, created_at: str | None = None) -> dict:
        """Store a confirmed template under its unique name. Immutable: a second save of the name fails."""
        timestamp = datetime.now(UTC).isoformat() if created_at is None else created_at
        if (
            type(template) is not dict or not _is_text(template.get("name"))
            or not _is_text(template.get("source_system")) or not _positive_int(template.get("version"))
            or not _is_text(created_by) or not _is_timestamp(timestamp)
        ):
            raise InvalidMappingTemplateError("Mapping template record is invalid.")
        text = _json_text(template, InvalidMappingTemplateError, "Mapping template record is invalid.")
        with self._connection(write=True) as connection:
            try:
                connection.execute(
                    """INSERT INTO mapping_templates (name, source_system, version, json, created_by, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (template["name"], template["source_system"], template["version"], text, created_by.strip(),
                     timestamp),
                )
            except sqlite3.IntegrityError as exc:
                if exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY:
                    raise DuplicateMappingTemplateError("Mapping template name already exists.") from None
                raise
            row = connection.execute("SELECT * FROM mapping_templates WHERE name = ?", (template["name"],)).fetchone()
            return _decode_row(row, "json")

    def get_mapping_template(self, name: str) -> dict | None:
        """The stored record with its template decoded under "json", or None."""
        if not _is_text(name):
            raise InvalidMappingTemplateError("Mapping template name is invalid.")
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM mapping_templates WHERE name = ?", (name,)).fetchone()
            return None if row is None else _decode_row(row, "json")

    def list_mapping_templates(self) -> list[dict]:
        """Summaries (no template body), by name."""
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT name, source_system, version, created_by, created_at FROM mapping_templates ORDER BY name")
            return [dict(row) for row in rows]

    def get_evaluation(self, evaluation_id: int) -> dict | None:
        """Return a privacy-safe evaluation by ID, or None."""
        if not _positive_int(evaluation_id):
            raise InvalidEvaluationRecordError("Evaluation ID is invalid.")
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM evaluations WHERE id = ?", (evaluation_id,)).fetchone()
            return None if row is None else _decode_row(row, "decided_by", "missing")

    def list_evaluations(self, scheme_id: str | None = None, version: int | None = None) -> list[dict]:
        """List evaluations in ascending ID order, optionally filtered by scheme and revision."""
        if scheme_id is None:
            if version is not None:
                raise InvalidEvaluationRecordError("A scheme ID is required to filter by version.")
        else:
            _require_identity(scheme_id, version, InvalidEvaluationRecordError, _BAD_EVALUATION)
        with self._connection() as connection:
            if scheme_id is None:
                rows = connection.execute("SELECT * FROM evaluations ORDER BY id")
            elif version is None:
                rows = connection.execute("SELECT * FROM evaluations WHERE scheme_id = ? ORDER BY id", (scheme_id,))
            else:
                rows = connection.execute(
                    "SELECT * FROM evaluations WHERE scheme_id = ? AND version = ? ORDER BY id", (scheme_id, version),
                )
            return [_decode_row(row, "decided_by", "missing") for row in rows]

    def verify_chain(self) -> dict:
        """Recompute every proof entry and report the first break as a short code only."""
        with self._connection() as connection:
            entries = connection.execute(
                f"""SELECT p.seq, p.evaluation_id, p.prev_hash, p.entry_hash, e.*, s.source_hash AS source_hash,
                       s.envelope AS envelope
                    FROM proof_log AS p
                    LEFT JOIN evaluations AS e ON e.id = p.evaluation_id
                    LEFT JOIN schemes AS s ON s.scheme_id = e.scheme_id AND s.version = e.version
                    ORDER BY p.seq"""
            ).fetchall()
            unlogged = [row["id"] for row in connection.execute(
                """SELECT e.id FROM evaluations AS e LEFT JOIN proof_log AS p ON p.evaluation_id = e.id
                   WHERE p.seq IS NULL ORDER BY e.id"""
            )]

        breaks = []
        expected_seq, expected_prev = 1, GENESIS_HASH
        for entry in entries:
            seq = entry["seq"]
            # Order matters: a gap or a rewritten link is reported as such, not as a generic mismatch.
            if seq != expected_seq:
                breaks.append({"seq": seq, "reason": "gap"})
                break
            if entry["prev_hash"] != expected_prev:
                breaks.append({"seq": seq, "reason": "broken_link"})
                break
            try:
                valid = entry["id"] is not None and _entry_hash(seq, entry["prev_hash"], {
                    **dict(entry), "id": entry["evaluation_id"],
                }) == entry["entry_hash"]
            except (DatabaseError, ValueError, TypeError, RecursionError):
                valid = False
            if not valid:
                breaks.append({"seq": seq, "reason": "hash_mismatch"})
                break
            expected_seq, expected_prev = seq + 1, entry["entry_hash"]
        if unlogged:
            # Position the missing entry where its evaluation would sit in the chain.
            position = 1 + sum(1 for entry in entries if entry["evaluation_id"] < unlogged[0])
            breaks.append({"seq": position, "reason": "missing_entry"})

        first_break = min(breaks, key=lambda item: item["seq"]) if breaks else None
        return {
            "intact": first_break is None, "entries": len(entries),
            "head": entries[-1]["entry_hash"] if entries else GENESIS_HASH, "first_break": first_break,
        }

    def proof_head(self) -> dict:
        """The latest seq and entry_hash, for an auditor to record. Empty log: seq 0, genesis hash."""
        with self._connection() as connection:
            row = connection.execute("SELECT seq, entry_hash FROM proof_log ORDER BY seq DESC LIMIT 1").fetchone()
        return {"seq": 0, "head": GENESIS_HASH} if row is None else {"seq": row["seq"], "head": row["entry_hash"]}

    # ---- registry extensions -------------------------------------------------------------------

    def effective_registry(self, base: dict | None = None) -> dict:
        """base (default registry.json) plus every approved extension, in approval order.

        Raise RegistryLoadError if an approved row was altered or no longer fits the base.
        """
        with self._connection() as connection:
            return _effective(connection, base=base)

    def registry_snapshot(self, version: object, base: dict | None = None) -> dict:
        """The exact effective registry that carried this version. Raise RegistryVersionUnavailable."""
        if not isinstance(version, str):
            raise registry.RegistryVersionUnavailable("Fact registry version cannot be rebuilt.")
        with self._connection() as connection:
            return _effective(connection, version, base)

    def propose_extension(self, proposal: dict) -> dict:
        """Store a new field proposal. 422-type errors for a field that can never be added; a conflict
        if the name is approved or awaiting a decision already."""
        if type(proposal) is not dict or not set(proposal) <= set(_EXTENSION_KEYS):
            raise InvalidRegistryExtensionError("Registry extension proposal is invalid.")
        record = {key: proposal.get(key) for key in _EXTENSION_KEYS}
        with self._connection(write=True) as connection:
            effective = _effective(connection)
            try:
                registry.check_extension(record, effective)
            except registry.ExtensionConflict as exc:
                raise RegistryExtensionConflictError(str(exc)) from None
            except registry.ExtensionRejected as exc:
                raise InvalidRegistryExtensionError(str(exc)) from None
            if connection.execute("SELECT 1 FROM registry_extensions WHERE name = ? AND status = 'proposed'",
                                  (record["name"],)).fetchone():
                raise RegistryExtensionConflictError(f"Field {record['name']} is already awaiting a decision.")
            cursor = connection.execute(
                f"""INSERT INTO registry_extensions ({", ".join(_EXTENSION_KEYS)}, status)
                    VALUES ({", ".join("?" for _ in _EXTENSION_KEYS)}, 'proposed')""",
                tuple(record[key] for key in _EXTENSION_KEYS),
            )
            return dict(connection.execute("SELECT * FROM registry_extensions WHERE seq = ?",
                                           (cursor.lastrowid,)).fetchone())

    def list_extensions(self) -> list[dict]:
        """Every proposal, decided or not, by seq."""
        with self._connection() as connection:
            return [dict(row) for row in connection.execute("SELECT * FROM registry_extensions ORDER BY seq")]

    def decide_extension(
        self, seq: int, *, reviewer: str, decision: str, reason: str | None = None, decided_at: str | None = None,
    ) -> dict:
        """One final officer decision. Approval appends the field to the effective registry."""
        timestamp = datetime.now(UTC).isoformat() if decided_at is None else decided_at
        if (
            not _positive_int(seq) or not _is_text(reviewer) or decision not in ("approved", "rejected")
            or not _is_timestamp(timestamp) or (reason is not None and not _is_text(reason))
            or (decision == "rejected" and reason is None)
        ):
            raise InvalidRegistryExtensionError("Registry extension decision is invalid.")
        with self._connection(write=True) as connection:
            row = connection.execute("SELECT * FROM registry_extensions WHERE seq = ?", (seq,)).fetchone()
            if row is None:
                raise RegistryExtensionNotFoundError("Registry extension proposal was not found.")
            if row["status"] != "proposed":
                raise RegistryExtensionConflictError("Registry extension proposal already has a decision.")
            if decision == "approved" and same_person(row["proposed_by"], reviewer):
                raise SelfApprovalError("The proposer of a registry field cannot approve it.")
            record = {**dict(row), "status": decision, "decided_by": reviewer.strip(), "decided_at": timestamp,
                      "reason": reason}
            if decision == "approved":
                effective = _effective(connection)
                try:
                    registry.check_extension(record, effective)
                except registry.ExtensionConflict as exc:
                    raise RegistryExtensionConflictError(str(exc)) from None
                except registry.ExtensionRejected as exc:
                    raise InvalidRegistryExtensionError(str(exc)) from None
                record["approved_index"] = registry.extension_count(
                    effective["version"], effective.get("base_version", effective["version"])) + 1
                record["row_hash"] = _extension_row_hash(record)
            connection.execute(
                """UPDATE registry_extensions SET status = ?, decided_by = ?, reason = ?, decided_at = ?,
                          approved_index = ?, row_hash = ? WHERE seq = ?""",
                (record["status"], record["decided_by"], record["reason"], record["decided_at"],
                 record["approved_index"], record["row_hash"], seq),
            )
            if decision == "approved":
                _effective(connection)  # The new effective registry must still build, or nothing commits.
            return dict(connection.execute("SELECT * FROM registry_extensions WHERE seq = ?", (seq,)).fetchone())

    def replay_evaluation(self, evaluation_id: int, facts: dict, provenance: dict | None = None,
                          bank_profile: dict | None = None) -> dict:
        """Re-run a stored decision with the applicant's original facts, provenance and bank profile.
        Never writes. A decision made with a bank profile replays only with that exact profile."""
        stored = self.get_evaluation(evaluation_id)
        if stored is None:
            raise EvaluationNotFoundError("Evaluation was not found.")
        if hash_evaluation_input(facts, provenance, self._facts_salt, bank_profile) != stored["facts_hash"] or (
                stored.get("bank_as_of") != (bank_profile or {}).get("as_of")):
            raise FactsMismatchError("facts do not match the stored decision")
        scheme = self.get_scheme(stored["scheme_id"], stored["version"])
        if scheme is None:
            raise SchemeNotFoundError("Scheme version was not found.")
        _registry_data()
        try:
            # Rebuild the exact snapshot the decision used; only an unrebuildable one stops a replay.
            pinned = self.registry_snapshot(scheme["envelope"].get("fact_schema_version"))
        except registry.RegistryVersionUnavailable:
            raise RegistryChangedError(
                "The fact registry version changed since this decision; replay would not be faithful."
            ) from None
        from .evaluate import build_pinned_evaluator

        latest = self.effective_registry()
        evaluation_date = stored["evaluation_date"]
        trusted = _trusted_facts(facts, provenance, latest, evaluation_date)
        from .bank_profile import check_bank_profile

        bank, _ = check_bank_profile(bank_profile, latest, evaluation_date)
        result = build_pinned_evaluator(latest, lambda _version: pinned)(
            trusted, scheme["envelope"], evaluation_date, bank)
        verdict, decisions, missing = _validate_evaluation(result, trusted, pinned)
        # Sanitized exactly as save_evaluation stores it, so the two sides compare like for like.
        evidence = json.loads(_json_text(
            _sanitize_evidence(scheme["envelope"], evaluation_date, verdict, decisions),
            InvalidEvaluationRecordError, _BAD_EVIDENCE,
        ))
        original = {key: stored[key] for key in ("verdict", "decided_by", "missing")}
        replayed = {"verdict": verdict, "decided_by": evidence, "missing": missing}
        return {"identical": original == replayed, "stored": original, "replayed": replayed}


def _lock_timeout(deadline: float | None) -> float:
    if deadline is None:
        return 5.0
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise DatabaseDeadlineError("Scheme write deadline expired.")
    return min(5.0, remaining)
