"""FastAPI entry point for Dishari."""

import asyncio
import hmac
import json
import logging
import os
import re
from contextlib import asynccontextmanager, suppress
from datetime import date
from pathlib import Path
from time import monotonic
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, FastAPI, Path as PathParameter, Query, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import Response

from .advisories import stored_advisories
from .bank_profile import check_bank_profile, echo as echo_bank_profile
from .batch import BookError, parse_book, partial_book_warnings, report_rows, to_csv
from .clauses import CATALOGS, clause_diff, product_of
from .compare import InvalidRowsError, compare, fields_used, flag_rows
from .compilation import CompilationAdapters, CompilationError, prepare_compilation, prepare_officer_revision
from .db import (
    Database, DatabaseConfigurationError, DatabaseDeadlineError, DatabaseError,
    DuplicateMappingTemplateError, DuplicateReviewError, DuplicateSchemeVersionError, EvaluationNotFoundError,
    FactsMismatchError, InvalidMappingTemplateError, InvalidRegistryExtensionError, InvalidReviewError,
    InvalidSchemeRecordError, RegistryChangedError, RegistryExtensionConflictError, RegistryExtensionNotFoundError,
    SchemeNotApprovedError, SchemeNotFoundError, SchemeNotReviewableError, SelfApprovalError, authorship, same_person,
)
from .dmn import DmnExportRefused, to_dmn
from .evaluate import (
    FactSchemaVersionUnavailable, InvalidApplicantInput, UnsupportedRuleError, build_evaluator, build_pinned_evaluator, parse_evaluation_date, recompile_message,
    node_paths,
)
from .verify_backup import leaf_quotes
from .mapping import (
    PRIMARY, MappingError, TemplateError, apply_template, load_keywords, read_sample, require_confirmed,
    suggest_mapping, valid_role, validate_template,
)
from .prepass import book_prepass
from .path import path_to_eligible
from .provenance import InvalidProvenance, apply_provenance
from .readiness import HeaderError, fields_from_header, fields_from_template, readiness
from .registry import RegistryLoadError, RegistryVersionUnavailable, load as load_registry


def _reject_computed_facts(registry: dict, facts_list: list) -> None:
    """Only the book pre-pass may set a computed field; a client could fake its own total."""
    computed = {name for name, metadata in registry["fields"].items() if "computed_by" in metadata}
    for facts in facts_list:
        if isinstance(facts, dict):
            for name in facts:
                if name in computed:
                    raise InvalidApplicantInput(f"Computed field cannot be supplied: {name}.")


def _registries(database: Database) -> tuple[dict, Any]:
    """(effective registry now, an evaluator that runs each rule against its own registry snapshot).

    Facts, provenance, pre-pass and mapping use the effective registry; a rule compiled before an
    extension was approved still evaluates exactly as it did. Raise RegistryLoadError.
    """
    base = load_registry()
    latest = database.effective_registry(base)
    return latest, build_pinned_evaluator(latest, lambda version: database.registry_snapshot(version, base))


def _evaluate_trusted(evaluate, registry: dict, facts: dict, provenance: dict | None,
                      envelope: dict, evaluation_date: str, bank_profile: dict | None = None) -> dict:
    """Evaluate only the facts whose provenance meets their field's rules; say why others were dropped.

    bank_profile: the inline {as_of, source, facts}; facts older than their field's max_age_days are
    dropped with a note, so a mul threshold on them is unknown. The profile itself is not echoed here."""
    trusted, notes = apply_provenance(facts, provenance, registry, evaluation_date)
    bank, bank_notes = check_bank_profile(bank_profile, registry, evaluation_date)
    result = evaluate(trusted, envelope, evaluation_date, bank)
    return {**result, "info": notes + bank_notes + result["info"]}


def _with_bank(evaluate, bank: dict | None):
    """A three-argument evaluator (as compare() and flag_rows() call it) that uses the batch's bank facts."""
    return lambda facts, envelope, evaluation_date: evaluate(facts, envelope, evaluation_date, bank)


def _traced_with_bank(evaluate, bank: dict | None, envelopes: list[dict]):
    """_with_bank, tracing: leaf paths are computed once per rule, then every row of that rule reuses them."""
    paths = {id(envelope): node_paths(envelope.get("rule")) for envelope in envelopes}
    return lambda facts, envelope, evaluation_date: evaluate(
        facts, envelope, evaluation_date, bank, paths=paths.get(id(envelope)))


def _bank_report(profile: dict | None, notes: list[str], envelopes: list[dict], registry: dict,
                 accounts: int) -> dict:
    """bank_profile (echoed) and bank_profile_notes when a profile was sent; warnings when a rule compares a
    book-level total with a share of a bank fact (the totals cover this upload only)."""
    report = {}
    if profile is not None:
        report["bank_profile"] = echo_bank_profile(profile)
        report["bank_profile_notes"] = notes
    warnings = partial_book_warnings(envelopes, registry, accounts)
    if warnings:
        report["warnings"] = warnings
    return report


BANK_PROFILE_DESCRIPTION = (
    "Optional facts about the bank itself, for rules whose limit is a share of a bank figure: "
    '{"as_of": "YYYY-MM-DD", "source": "<where the figures come from>", "facts": {"capital_funds_inr": <rupees>}}. '
    "Echoed in the result. Without it such a limit is insufficient_data, listed in bank_profile_missing.")


def _trusted_rows(rows: list, registry: dict, evaluation_date: str) -> tuple[list, list[dict]]:
    """Apply each row's optional "provenance" before compare(), so the book pre-pass sees only
    trusted facts. Return ({id, facts} rows, [{id, info}] for rows that lost a fact)."""
    trusted_rows, notes = [], []
    for index, row in enumerate(rows):
        if isinstance(row, dict) and isinstance(row.get("facts"), dict):
            row = dict(row)
            provenance = row.pop("provenance", None)
            try:
                row["facts"], row_notes = apply_provenance(row["facts"], provenance, registry, evaluation_date)
            except InvalidProvenance as exc:
                label = row["id"] if isinstance(row.get("id"), str) and row["id"] else index
                raise InvalidProvenance(f"Row {label}: {exc}") from None
            except InvalidApplicantInput:
                # A bad fact value stays in place: compare() reports it as this row's error.
                row_notes = []
            if row_notes:
                notes.append({"id": row.get("id"), "info": row_notes})
        trusted_rows.append(row)
    return trusted_rows, sorted(notes, key=lambda item: str(item["id"]))


DEVELOPMENT_ENVELOPE_PATH = (
    Path(__file__).resolve().parents[1] / "contracts" / "examples" / "wb-post-matric-sc.envelope.json"
)
LOGGER = logging.getLogger(__name__)
COMPILE_TIMEOUT = 60.0


class CompileRequest(BaseModel):
    name: StrictStr
    source_text: StrictStr
    scheme_id: StrictStr | None = None

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "name": "West Bengal Post Matric Scholarship",
        "source_text": "Illustrative government scheme eligibility conditions.",
        "scheme_id": "wb-post-matric-sc",
    }]})

    @field_validator("name", "source_text", "scheme_id")
    @classmethod
    def validate_text(cls, value: str | None) -> str | None:
        if value is not None:
            if not value.strip() or "\x00" in value:
                raise ValueError("Provide nonempty text.")
            value.encode("utf-8")
        return value


class EvaluateRequest(BaseModel):
    scheme_id: StrictStr
    facts: dict[str, Any]
    evaluation_date: date
    provenance: dict[str, Any] | None = None
    bank_profile: dict[str, Any] | None = Field(default=None, description=BANK_PROFILE_DESCRIPTION)

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "scheme_id": "wb-post-matric-sc",
        "facts": {
            "state_of_residence": "WB",
            "social_category": "SC",
            "annual_family_income": 200000,
        },
        "evaluation_date": "2026-11-29",
    }]})

    @field_validator("evaluation_date", mode="before")
    @classmethod
    def validate_evaluation_date(cls, value: Any) -> date:
        return parse_evaluation_date(value)


class SchemeVersionRef(BaseModel):
    scheme_id: StrictStr
    version: StrictInt = Field(gt=0)

    model_config = ConfigDict(extra="forbid")


class CompareRequest(BaseModel):
    scheme_a: SchemeVersionRef
    scheme_b: SchemeVersionRef
    rows: list[Any]
    evaluation_date: date
    bank_profile: dict[str, Any] | None = Field(default=None, description=BANK_PROFILE_DESCRIPTION)

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "scheme_a": {"scheme_id": "fin-04", "version": 1},
        "scheme_b": {"scheme_id": "fin-04", "version": 2},
        "rows": [{"id": "applicant-1", "facts": {"dob": "1984-05-01", "indian_citizen": True}}],
        "evaluation_date": "2026-11-29",
    }]})

    @field_validator("evaluation_date", mode="before")
    @classmethod
    def validate_evaluation_date(cls, value: Any) -> date:
        return parse_evaluation_date(value)


class CrossIssuerRequest(CompareRequest):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "scheme_a": {"scheme_id": "ins-03", "version": 1},
        "scheme_b": {"scheme_id": "ins-08", "version": 1},
        "rows": [{"id": "proposer-1", "facts": {"dob": "1984-05-01"}}],
        "evaluation_date": "2026-11-29",
    }]})


def _nonempty_text(value: str) -> str:
    if not value.strip() or "\x00" in value:
        raise ValueError("Provide nonempty text.")
    value.encode("utf-8")
    return value


class OfficerRevisionRequest(BaseModel):
    """A rule written or edited by a named officer. The envelope may be one fetched from
    GET /schemes/{id} and edited: version, source_hash, fact_schema_version and compiled_with
    are stamped by the server."""
    envelope: dict[str, Any]
    author: StrictStr | None = None  # optional: the author is the officer whose key was sent
    based_on_version: StrictInt | None = Field(default=None, gt=0)
    # Optional: [{"leaf_path", "reason_code", "evidence", "justification"}, ...]. Checked by
    # dishari/attestation.py (422 for a bad reason_code, leaf_path or evidence not in the source).
    attestations: list[Any] | None = None

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "based_on_version": 1,
        "envelope": {"rule": {"field": "age", "op": "between", "value": [18, 40],
                              "source": "The minimum age of joining APY is 18 years and maximum age is 40 years."},
                     "reference_date": None, "valid_from": None, "valid_to": None, "conversions": []},
    }]})

    _author = field_validator("author")(lambda value: value if value is None else _nonempty_text(value))


class OfficerApproveRequest(BaseModel):
    """The reviewer is the officer whose key was sent. reviewer, if given, must name the same officer."""
    reviewer: StrictStr | None = None

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{}]})

    _reviewer = field_validator("reviewer")(lambda value: value if value is None else _nonempty_text(value))


class OfficerRejectRequest(OfficerApproveRequest):
    reason: StrictStr

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "reason": "Income limit does not match the gazette notification.",
    }]})

    _reason = field_validator("reason")(_nonempty_text)


class ExtensionProposalRequest(BaseModel):
    """A new registry field. Unknown keys (computed_by, derived_from, allowed_values ...) are refused."""
    name: StrictStr
    type: StrictStr
    unit: StrictStr | None = None
    classification: StrictStr
    label: StrictStr
    definition: StrictStr
    source_sentence: StrictStr
    doc_id: StrictStr
    proposed_by: StrictStr | None = None  # optional: the proposer is whoever's key was sent

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "name": "fishing_boat_owner", "type": "boolean", "classification": "not_suggestible",
        "label": "Owns a registered fishing boat",
        "definition": "The applicant is the registered owner of a fishing boat.",
        "source_sentence": "The applicant must own a registered fishing boat.",
        "doc_id": "fis-01",
    }]})

    _proposed_by = field_validator("proposed_by")(lambda value: value if value is None else _nonempty_text(value))


class ReplayRequest(BaseModel):
    facts: dict[str, Any]
    provenance: dict[str, Any] | None = None
    bank_profile: dict[str, Any] | None = None  # exactly as sent with the original decision

    model_config = ConfigDict(extra="forbid")


class SaveMappingRequest(BaseModel):
    template: dict[str, Any]
    created_by: StrictStr | None = None  # optional: the creator is whoever's key was sent
    # {role: [column, ...]}: confirmed per file. A flat list is accepted for a single-file template only.
    confirmed_columns: dict[StrictStr, list[StrictStr]] | list[StrictStr]

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "template": {"name": "cbs-v1", "source_system": "CBS export", "version": 1, "files": [{
            "role": "primary", "columns": {"ACCT_NO": "account_id", "DOB": "dob", "CUST_NAME": None},
            "transforms": {"dob": {"date_format": "DD-MM-YYYY"}}, "value_maps": {}}],
            "required_fields": ["account_id"]},
        "confirmed_columns": {"primary": ["ACCT_NO", "DOB", "CUST_NAME"]},
    }]})

    _created_by = field_validator("created_by")(lambda value: value if value is None else _nonempty_text(value))


class ProofBreak(BaseModel):
    seq: int
    reason: Literal["hash_mismatch", "broken_link", "missing_entry", "gap"]


class ProofVerification(BaseModel):
    intact: bool
    entries: int
    head: str
    first_break: ProofBreak | None


class ProofHead(BaseModel):
    seq: int
    head: str


class StoredDecision(BaseModel):
    verdict: Literal["eligible", "not_eligible", "insufficient_data"]
    decided_by: list[dict[str, Any]]
    missing: list[str]


class ReplayResponse(BaseModel):
    identical: bool
    stored: StoredDecision
    replayed: StoredDecision


class ErrorResponse(BaseModel):
    error: str


class CompilationResponse(BaseModel):
    envelope: dict[str, Any]
    verification: dict[str, Any]


ReviewState = Literal["quarantined", "awaiting_approval", "approved", "rejected"]


class SchemeSummary(BaseModel):
    scheme_id: str
    name: str
    version: int
    status: Literal["live", "quarantined"]
    review_state: ReviewState


class Authorship(BaseModel):
    """Who produced the revision: a model, or a named officer (optionally starting from an earlier revision).

    Only on a revision with attestations (absent otherwise):
    attestations: the review reasons the author attested (compiled_with.attestations, part of the rule).
    attested_reasons: every verifier review reason, its leaves, and whether and by whom it was attested.
    verifier_status: the verifier's own status; status is live only if every reason was attested."""
    method: Literal["model", "officer"] = "model"
    author: str | None = None
    based_on_version: int | None = None
    attestations: list[dict[str, Any]] | None = None
    attested_reasons: list[dict[str, Any]] | None = None
    verifier_status: Literal["live", "quarantined"] | None = None


class SchemeDetails(CompilationResponse, Authorship):
    source_text: str
    version: int
    review_state: ReviewState
    advisories: list[dict[str, Any]] = []


class SchemeRevisionDetails(SchemeDetails):
    """One exact revision. leaf_quotes: {leaf_path: [[start, end], ...]}, every place in source_text where
    that leaf's (or note's) quote occurs, by the verifier's whitespace-collapsing match; [] if none."""
    leaf_quotes: dict[str, list[list[int]]]


class ReviewQueueItem(SchemeSummary, Authorship):
    """A revision awaiting approval, with the verifier's advisories for the officer to read first."""
    advisories: list[dict[str, Any]]


class ReviewDecision(BaseModel):
    scheme_id: str
    version: int
    reviewer: str
    author: str | None = None  # the officer who wrote the revision; None for a model revision
    decision: Literal["approved", "rejected"]
    reason: str | None
    decided_at: str


class DecisionLeaf(BaseModel):
    field: str
    op: Literal["eq", "in", "not_in", "lt", "lte", "gt", "gte", "between", "is_true", "issued_within"]
    value: str | int | float | bool | list[str | int | float | bool] | dict[str, Any] | None = None
    fact: str | int | float | bool
    source: str
    negated: Literal[True] | None = None
    # coef x the bank fact for a {"mul": [coef, bank_field]} value: exact decimal text, never rounded.
    threshold: str | None = None


class SchemeValidityEvidence(BaseModel):
    reason: str
    evaluation_date: date
    valid_from: date | None
    valid_to: date | None


class EvaluationResponse(BaseModel):
    verdict: Literal["eligible", "not_eligible", "insufficient_data"]
    decided_by: list[DecisionLeaf | SchemeValidityEvidence]
    missing: list[str]
    info: list[str]
    # Bank fields a threshold needed that no (fresh enough) bank_profile supplied. Never applicant facts.
    bank_profile_missing: list[str] | None = None
    bank_profile: dict[str, Any] | None = None  # the request's bank_profile, echoed


def _authorship(stored: dict) -> dict:
    """authorship() of a stored revision; for an attested one, also its attestations, the verifier's
    reasons as attested and the verifier's own status. A revision without attestations is shown as before."""
    compiled_with = stored["envelope"].get("compiled_with") if isinstance(stored.get("envelope"), dict) else None
    verification = stored.get("verification") if isinstance(stored.get("verification"), dict) else {}
    attestations = compiled_with.get("attestations") if isinstance(compiled_with, dict) else None
    shown = authorship(stored["envelope"])
    if isinstance(attestations, list) and attestations:
        shown.update(attestations=attestations, attested_reasons=verification.get("attested_reasons", []),
                     verifier_status=verification.get("verifier_status"))
    return shown


def error_response(
    status_code: int, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code, headers=headers)


def reject_non_json_constant(_: str) -> None:
    raise ValueError("Nonstandard JSON number.")


class APIErrorCORSMiddleware(CORSMiddleware):
    def preflight_response(self, request_headers: Headers) -> Response:
        response = super().preflight_response(request_headers)
        if response.status_code == 400:
            headers = {
                key: value for key, value in response.headers.items()
                if key not in {"content-type", "content-length"}
            }
            return error_response(400, "CORS preflight request is not allowed.", headers)
        return response


VALIDATION_RESPONSES = {
    422: {"model": ErrorResponse, "description": "Invalid or incomplete request."}
}
SERVICE_RESPONSES = {
    503: {"model": ErrorResponse, "description": "Required service or configuration unavailable."}
}
NOT_FOUND_RESPONSE = {404: {"model": ErrorResponse, "description": "Scheme not found."}}
FIELD_ERRORS = {
    "name": "name must be a string.",
    "source_text": "source_text must be a string.",
    "scheme_id": "scheme_id must be a string.",
    "facts": "facts must be a JSON object.",
    "evaluation_date": "evaluation_date must be a valid date in YYYY-MM-DD format.",
    "reviewer": "reviewer must be nonempty text.",
    "reason": "reason must be nonempty text.",
    "scheme_a": "scheme_a must be an object with scheme_id and a positive integer version.",
    "scheme_b": "scheme_b must be an object with scheme_id and a positive integer version.",
    "rows": "rows must be a list of {id, facts} objects.",
    "provenance": "provenance must be a JSON object.",
    "bank_profile": "bank_profile must be a JSON object with as_of, source and facts.",
    "template": "template must be a JSON object.",
    **{key: f"{key} must be text." for key in (
        "type", "classification", "label", "definition", "source_sentence", "doc_id", "proposed_by")},
    "unit": "unit must be text or null.",
    "created_by": "created_by must be nonempty text.",
    "confirmed_columns": "confirmed_columns must be an object {role: [column, ...]} (or, for a single-file "
                         "template, a list of column names).",
}
PATH_ERRORS = {
    "version": "version must be a positive integer.",
    "evaluation_id": "evaluation_id must be a positive integer.",
    "seq": "seq must be a positive integer.",
}
QUERY_ERRORS = {
    "scheme_a": "scheme_a must be a scheme identifier.",
    "version_a": "version_a must be a positive integer.",
    "scheme_b": "scheme_b must be a scheme identifier.",
    "version_b": "version_b must be a positive integer.",
    "evaluation_date": "evaluation_date must be a valid date in YYYY-MM-DD format.",
    "format": "format must be json or csv.",
    "mapping": "mapping must be a template name.",
    "role": "role must be 1-32 lowercase letters, digits or '_', starting with a letter.",
}
MAX_BOOK_BYTES = 5 * 1024 * 1024
MAX_BODY_BYTES = 1024 * 1024
HTTP_ERRORS = {404: "Route not found.", 405: "HTTP method not allowed."}


def _body_limit(path: str) -> tuple[int, str]:
    """Largest accepted request body for a path, and the 413 message. /batch keeps its own cap."""
    if path == "/batch":
        return MAX_BOOK_BYTES, f"Book is larger than {MAX_BOOK_BYTES:,} bytes."
    return MAX_BODY_BYTES, f"Request body is larger than {MAX_BODY_BYTES:,} bytes."


class BodySizeLimitMiddleware:
    """Refuse an oversized body with 413 before it is read whole.

    A declared Content-Length over the limit is refused before the app runs. Otherwise each
    received chunk is counted, and the first chunk past the limit raises HTTPException(413);
    FastAPI re-raises it from body parsing, and the app's handler turns it into the error body.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit, message = _body_limit(scope["path"])
        declared = Headers(scope=scope).get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            await error_response(413, message)(scope, receive, send)
            return
        received = 0

        async def limited_receive():
            nonlocal received
            event = await receive()
            if event["type"] == "http.request":
                received += len(event.get("body", b""))
                if received > limit:
                    raise HTTPException(413, message)
            return event

        await self.app(scope, limited_receive, send)


ADMIN_KEY_ENV = "DISHARI_ADMIN_KEY"
OFFICER_KEYS_ENV = "DISHARI_OFFICER_KEYS"  # JSON object {"<officer name>": "<key>", ...}
ADMIN_NAME = "admin"  # recorded as proposed_by / created_by when the admin key is used
ADMIN_KEY_HEADER = APIKeyHeader(
    name="X-Admin-Key", auto_error=False, scheme_name="AdminKey",
    description="The admin key or an officer's own key (DISHARI_OFFICER_KEYS). Authoring, approving and "
                "rejecting scheme revisions need an officer key. Read-only and analysis routes need no key.",
)


class AdminKeyError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        self.status_code, self.message = status_code, message


@dataclass(frozen=True)
class Caller:
    """Who sent an admin request, from the key that matched: the admin key or one officer's key."""
    name: str
    role: Literal["admin", "officer"]


def _key_bytes(value: str) -> bytes:
    # Compare bytes: compare_digest rejects non-ASCII str, and a header may carry any byte.
    return value.encode("utf-8", "surrogatepass")


def _officer_keys() -> list[tuple[str, str]] | None:
    """[(officer name, key), ...] from DISHARI_OFFICER_KEYS, or None if it is unset, blank or invalid.

    Invalid (fail closed): not a JSON object, empty, a blank name or key, one key under two names,
    or a key equal to DISHARI_ADMIN_KEY (the identity would be ambiguous). Two names that differ only
    in case or spacing are one officer holding two keys. An officer named "admin" (any case) is
    invalid: that name records the admin key. Nothing here is ever logged.
    """
    raw = os.environ.get(OFFICER_KEYS_ENV, "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or not data:
        return None
    pairs = []
    for name, key in data.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(key, str) or not key.strip():
            return None
        pairs.append((" ".join(name.split()), key.strip()))
    keys = [key for _, key in pairs]
    admin = os.environ.get(ADMIN_KEY_ENV, "").strip()
    if len(set(keys)) != len(keys) or (admin and admin in keys):
        return None
    if any(same_person(name, ADMIN_NAME) for name, _ in pairs):
        return None  # "admin" is the admin key's recorded name; an officer may not share it
    return pairs


def _match_key(supplied: str | None, admin: str, officers: list[tuple[str, str]]) -> Caller | None:
    """Constant-time compare against every configured key; no early exit, so timing does not tell which."""
    if supplied is None:
        return None
    given = _key_bytes(supplied)
    found = None
    if admin and hmac.compare_digest(given, _key_bytes(admin)):
        found = Caller(ADMIN_NAME, "admin")
    for name, key in officers:
        if hmac.compare_digest(given, _key_bytes(key)) and found is None:
            found = Caller(name, "officer")
    return found


def require_admin_key(supplied: Annotated[str | None, Security(ADMIN_KEY_HEADER)]) -> Caller:
    """Non-review admin routes: the admin key or any officer key. Fail closed: no key configured is 503."""
    admin = os.environ.get(ADMIN_KEY_ENV, "").strip()
    officers = _officer_keys() or []
    if not admin and not officers:
        raise AdminKeyError(503, "Admin actions are disabled.")
    caller = _match_key(supplied, admin, officers)
    if caller is None:
        raise AdminKeyError(401, "Admin key is missing or invalid.")
    return caller


def require_officer(supplied: Annotated[str | None, Security(ADMIN_KEY_HEADER)]) -> Caller:
    """Review routes (author, approve, reject a revision; approve, reject a registry field): an officer's own
    key; the name comes from the key.

    503 when DISHARI_OFFICER_KEYS is unset or invalid; 403 for the admin key, which may not review.
    """
    officers = _officer_keys()
    if officers is None:
        raise AdminKeyError(503, "Officer review is disabled.")
    caller = _match_key(supplied, os.environ.get(ADMIN_KEY_ENV, "").strip(), officers)
    if caller is None:
        raise AdminKeyError(401, "Admin key is missing or invalid.")
    if caller.role != "officer":
        raise AdminKeyError(403, "The admin key cannot author, approve or reject. Use an officer key.")
    return caller


def _officer_name(caller: Caller, claimed: str | None) -> str:
    """The key's name (an officer's, or "admin"). A name also sent in the body must be the same person, else 422."""
    if claimed is not None and not same_person(claimed, caller.name):
        raise AdminKeyError(422, "The name in the request does not match the officer key.")
    return caller.name


ADMIN_ONLY = [Security(require_admin_key)]
OfficerCaller = Annotated[Caller, Security(require_officer)]
KeyCaller = Annotated[Caller, Security(require_admin_key)]  # the admin key or any officer key
ADMIN_RESPONSES = {
    401: {"model": ErrorResponse, "description": "X-Admin-Key is missing or invalid."},
    503: {"model": ErrorResponse, "description":
          "Required service or configuration unavailable, or admin actions are disabled (no admin key set)."},
}
OFFICER_RESPONSES = {
    403: {"model": ErrorResponse, "description":
          "The admin key cannot author, approve or reject revisions or registry fields."},
    503: {"model": ErrorResponse, "description":
          "Required service unavailable, or officer review is disabled (DISHARI_OFFICER_KEYS unset or invalid)."},
}
router = APIRouter()
production_router = APIRouter()
development_router = APIRouter()


@router.get("/health", summary="Check API health")
def health() -> dict[str, bool]:
    """Report process liveness without checking dependency readiness."""
    return {"ok": True}


@production_router.get("/", summary="Service identity")
def root() -> dict[str, str]:
    """Public, unauthenticated: a fixed body naming the service and its health route, nothing else."""
    return {"service": "dishari", "status": "ok", "health": "/health"}


@router.get("/registry", response_model=dict[str, Any], summary="Get the fact registry")
def registry(request: Request) -> JSONResponse:
    """Return the effective registry: registry.json plus officer-approved extension fields.

    "version" is the base version with no approved extensions, else "<base>.<n>" (and
    "base_version" is added). Without a database, registry.json alone.
    """
    database = request.app.state.database
    try:
        if database is not None:
            return JSONResponse(database.effective_registry(load_registry()))
        return JSONResponse(load_registry())
    except RegistryLoadError as exc:
        LOGGER.error("%s", exc)
        return error_response(500, str(exc))
    except (ValueError, RecursionError):
        LOGGER.error("The fact registry file is invalid.")
        return error_response(500, "Fact registry file is invalid.")
    except DatabaseError as exc:
        return _database_error(exc)


@development_router.post(
    "/compile",
    status_code=501,
    response_model=ErrorResponse,
    responses=VALIDATION_RESPONSES,
    summary="Compile a scheme (stub)",
)
def compile_development_scheme(request: CompileRequest) -> JSONResponse:
    """Temporary stub. The future endpoint compiles, verifies, and stores the result
    before returning an envelope and verification object. Its request timeout will be 60 seconds.
    """
    return error_response(501, "Scheme compilation is not implemented yet.")


@development_router.get(
    "/schemes",
    status_code=501,
    response_model=ErrorResponse,
    summary="List schemes (stub)",
)
def list_development_schemes() -> JSONResponse:
    """Temporary stub. Future list entries include scheme_id, name, version, and status."""
    return error_response(501, "Scheme listing is not implemented yet.")


@development_router.get(
    "/schemes/{scheme_id}",
    status_code=501,
    response_model=ErrorResponse,
    responses=VALIDATION_RESPONSES,
    summary="Get a scheme (stub)",
)
def get_development_scheme(
    scheme_id: str = PathParameter(description="Identifier of the government scheme."),
) -> JSONResponse:
    """Temporary stub. The future response includes envelope, verification, and source_text."""
    return error_response(501, "Scheme retrieval is not implemented yet.")


DEVELOPMENT_EXAMPLES = {
    verdict: {
        "summary": summary,
        "value": {
            "scheme_id": "wb-post-matric-sc",
            "facts": {"state_of_residence": "WB", **facts},
            "evaluation_date": "2026-11-29",
        },
    }
    for verdict, summary, facts in (
        ("eligible", "Eligible through income", {"social_category": "SC", "annual_family_income": 200000}),
        ("not_eligible", "Category condition fails", {"social_category": "OBC"}),
        ("insufficient_data", "Income and parent occupation missing", {"social_category": "SC"}),
    )
}


def _database_error(exc: DatabaseError) -> JSONResponse:
    if isinstance(exc, DatabaseConfigurationError):
        return error_response(503, "Database configuration is unavailable.")
    LOGGER.error("A database operation failed.")
    return error_response(500, "Database operation failed.")


def _discard_compilation(task: asyncio.Task) -> None:
    with suppress(asyncio.CancelledError):
        task.exception()


@production_router.post(
    "/compile", response_model=CompilationResponse, dependencies=ADMIN_ONLY,
    responses={
        **VALIDATION_RESPONSES, **SERVICE_RESPONSES, **ADMIN_RESPONSES,
        409: {"model": ErrorResponse, "description": "Source approval or revision conflict."},
        502: {"model": ErrorResponse, "description": "Compiler, verifier, or source adapter failure."},
        504: {"model": ErrorResponse, "description": "Compilation deadline exceeded."},
    },
)
async def compile_scheme(body: CompileRequest, request: Request) -> dict | JSONResponse:
    """Compile approved source text, verify the exact revision, and store the result."""
    database = request.app.state.database
    adapters = request.app.state.compilation
    if adapters is None:
        return error_response(503, "Compilation dependencies are unavailable.")
    if database is None:
        return error_response(503, "Database is unavailable.")

    return await _prepare_and_store(database, prepare_compilation(database, adapters, **body.model_dump()))


async def _prepare_and_store(database: Database, preparation) -> dict | JSONResponse:
    """Run a preparation coroutine under COMPILE_TIMEOUT, then store the verified revision atomically."""
    deadline = monotonic() + COMPILE_TIMEOUT
    task = asyncio.create_task(preparation)
    try:
        # Shield the task so a provider that ignores cancellation cannot delay the response.
        prepared = await asyncio.wait_for(asyncio.shield(task), timeout=max(0, deadline - monotonic()))
        if monotonic() >= deadline:
            raise TimeoutError
        # Preparation alone can be abandoned. Wait for the atomic write's definite outcome.
        stored = await asyncio.to_thread(database.save_scheme, **prepared, deadline=deadline)
    except (TimeoutError, DatabaseDeadlineError):
        return error_response(504, "Scheme compilation timed out.")
    except CompilationError as exc:
        return error_response(exc.status_code, str(exc))
    except DuplicateSchemeVersionError:
        return error_response(409, "Scheme revision already exists. Retry compilation.")
    except InvalidSchemeRecordError as exc:
        # The reason only: never the rule or the source text.
        LOGGER.warning("Compiled scheme failed persistence validation: %s", getattr(exc, "reason", str(exc)))
        return error_response(502, "Compiled scheme failed persistence validation.")
    except RegistryLoadError:
        return error_response(503, "Fact registry is unavailable.")
    except DatabaseError as exc:
        return _database_error(exc)
    finally:
        if not task.done():
            task.cancel()
            task.add_done_callback(_discard_compilation)
    return {"envelope": stored["envelope"], "verification": stored["verification"]}


@production_router.post(
    "/schemes/{scheme_id}/revisions", response_model=CompilationResponse,
    summary="Store an officer-authored revision",
    responses={
        **NOT_FOUND_RESPONSE, **VALIDATION_RESPONSES, **SERVICE_RESPONSES, **ADMIN_RESPONSES, **OFFICER_RESPONSES,
        409: {"model": ErrorResponse, "description": "Source approval or revision conflict."},
        502: {"model": ErrorResponse, "description": "Verifier or source adapter failure."},
        504: {"model": ErrorResponse, "description": "Verification deadline exceeded."},
    },
)
async def add_officer_revision(
    caller: OfficerCaller, body: OfficerRevisionRequest, request: Request,
    scheme_id: str = PathParameter(description="Identifier of an already stored scheme."),
) -> dict | JSONResponse:
    """Store an officer-written rule as the scheme's next revision, verified exactly as a compiled one.

    compiled_with is {"author", "method": "officer"} (plus based_on_version if given). A failing check,
    quote or field_unit finding quarantines it. Another officer must approve it: its author cannot.
    The author is the officer whose key was sent; a different body author is refused (422).
    """
    author = _officer_name(caller, body.author)
    database = request.app.state.database
    adapters = request.app.state.compilation
    if adapters is None:
        return error_response(503, "Compilation dependencies are unavailable.")
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        latest = await asyncio.to_thread(database.get_latest_version, scheme_id)
    except InvalidSchemeRecordError:
        return error_response(422, "Scheme identifier is invalid.")
    except DatabaseError as exc:
        return _database_error(exc)
    if latest is None:
        return error_response(404, "Scheme not found.")
    return await _prepare_and_store(database, prepare_officer_revision(
        database, adapters, scheme_id=scheme_id, envelope=body.envelope, author=author,
        based_on_version=body.based_on_version, attestations=body.attestations))


@production_router.get("/schemes", response_model=list[SchemeSummary], responses=SERVICE_RESPONSES)
def list_schemes(request: Request) -> list[dict] | JSONResponse:
    """List all stored scheme revisions in deterministic order."""
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        return database.list_schemes(with_review=True)
    except DatabaseError as exc:
        return _database_error(exc)


@production_router.get(
    "/schemes/{scheme_id}", response_model=SchemeDetails, response_model_exclude_unset=True,
    responses={**NOT_FOUND_RESPONSE, **VALIDATION_RESPONSES, **SERVICE_RESPONSES},
)
def get_scheme(
    request: Request, scheme_id: str = PathParameter(description="Identifier of the government scheme."),
) -> dict | JSONResponse:
    """Return the latest stored revision, including quarantined records, with its review_state."""
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        stored = database.get_scheme(scheme_id, with_review=True)
    except InvalidSchemeRecordError:
        return error_response(422, "Scheme identifier is invalid.")
    except DatabaseError as exc:
        return _database_error(exc)
    if stored is None:
        return error_response(404, "Scheme not found.")
    return {**stored, **_authorship(stored), "advisories": stored_advisories(stored["verification"])}


@production_router.get(
    "/schemes/{scheme_id}/{version}", response_model=SchemeRevisionDetails, response_model_exclude_unset=True,
    responses={**NOT_FOUND_RESPONSE, **VALIDATION_RESPONSES, **SERVICE_RESPONSES},
)
def get_scheme_revision(
    request: Request, scheme_id: str = PathParameter(description="Identifier of the government scheme."),
    version: int = PathParameter(gt=0, description="Exact scheme revision number."),
) -> dict | JSONResponse:
    """Return this exact revision, any review state, as GET /schemes/{scheme_id} does the latest, plus
    leaf_quotes: where each leaf's quote sits in its source_text. Nothing falls back to another revision."""
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        stored = database.get_scheme(scheme_id, version, with_review=True)
    except InvalidSchemeRecordError:
        return error_response(422, "Scheme identifier is invalid.")
    except DatabaseError as exc:
        return _database_error(exc)
    if stored is None:
        return error_response(404, "Scheme not found.")
    return {**stored, **_authorship(stored), "advisories": stored_advisories(stored["verification"]),
            "leaf_quotes": leaf_quotes(stored["envelope"], stored["source_text"])}


@production_router.post(
    "/evaluate", response_model=EvaluationResponse, response_model_exclude_unset=True,
    responses={
        **NOT_FOUND_RESPONSE, **VALIDATION_RESPONSES, **SERVICE_RESPONSES,
        409: {"model": ErrorResponse, "description":
              "The latest revision is quarantined, awaiting officer approval, or rejected, or was compiled "
              "against a fact registry version the current registry does not support."},
    },
)
def evaluate_scheme(
    body: Annotated[EvaluateRequest, Body(openapi_examples=DEVELOPMENT_EXAMPLES)], request: Request,
) -> dict | JSONResponse:
    """Evaluate the latest revision, if verifier-passed and officer-approved, and store evidence.

    Eligible, not_eligible, and insufficient_data are all successful evaluations.
    A latest revision that is quarantined, awaiting approval, or rejected returns 409,
    even if a prior revision was approved: there is no fallback to older rules.
    """
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        registry, evaluate = _registries(database)
        _reject_computed_facts(registry, [body.facts])
        stored = database.get_scheme(body.scheme_id, with_review=True)
        if stored is None:
            return error_response(404, "Scheme not found.")
        if stored["review_state"] != "approved":
            return _not_approved(stored["review_state"], stored["reviewer"])
        evaluation_date = body.evaluation_date.isoformat()
        result = _evaluate_trusted(evaluate, registry, body.facts, body.provenance, stored["envelope"],
                                   evaluation_date, body.bank_profile)
        database.save_evaluation(body.scheme_id, stored["version"], evaluation_date, body.facts, result,
                                 provenance=body.provenance, bank_profile=body.bank_profile)
        if body.bank_profile is not None:
            result = {**result, "bank_profile": echo_bank_profile(body.bank_profile)}
    except InvalidSchemeRecordError:
        return error_response(422, "Scheme identifier is invalid.")
    except InvalidApplicantInput as exc:
        return error_response(422, str(exc))
    except SchemeNotFoundError:
        return error_response(404, "Scheme not found.")
    except SchemeNotApprovedError as exc:
        # A decision can land between the read above and the write; the database re-checks.
        return _not_approved(exc.review_state, exc.reviewer)
    except RegistryLoadError:
        return error_response(503, "Fact registry is unavailable.")
    except FactSchemaVersionUnavailable as exc:
        # No fallback: a rule compiled against an older base registry is refused until recompiled.
        return _recompile(body.scheme_id, exc.rule_version, exc.registry_version)
    except UnsupportedRuleError:
        LOGGER.error("The stored scheme rule could not be evaluated.")
        return error_response(500, "Stored scheme rule is unsupported.")
    except DatabaseError as exc:
        return _database_error(exc)
    return result


@production_router.post(
    "/path-to-eligible", response_model=dict[str, Any],
    responses={
        **NOT_FOUND_RESPONSE, **VALIDATION_RESPONSES, **SERVICE_RESPONSES,
        409: {"model": ErrorResponse, "description":
              "The latest revision is quarantined, awaiting officer approval, or rejected, or was compiled "
              "against a fact registry version the current registry does not support."},
    },
    summary="Explain what would change the verdict, and which other approved schemes fit",
)
def path_to_eligible_scheme(body: EvaluateRequest, request: Request) -> dict | JSONResponse:
    """Advice, not a decision: nothing is stored and the proof log is untouched.

    Uses the same revision /evaluate would (the latest, which must be officer-approved; no
    fallback). Other schemes are listed only when their latest revision is approved.
    """
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        registry, evaluate = _registries(database)
        _reject_computed_facts(registry, [body.facts])
        stored = database.get_scheme(body.scheme_id, with_review=True)
        if stored is None:
            return error_response(404, "Scheme not found.")
        if stored["review_state"] != "approved":
            return _not_approved(stored["review_state"], stored["reviewer"])
        if (refused := _unsupported_registry(database, stored, registry)) is not None:
            return refused
        latest = {}
        for scheme in database.list_schemes(with_review=True):  # version descending per scheme
            latest.setdefault(scheme["scheme_id"], scheme)
        other_rules = [
            (scheme["scheme_id"], scheme["version"], scheme["envelope"]) for scheme in latest.values()
            if scheme["scheme_id"] != body.scheme_id and scheme["review_state"] == "approved"
        ]
        return path_to_eligible(body.facts, stored["envelope"], body.evaluation_date.isoformat(), registry,
                                provenance=body.provenance, other_rules=other_rules, evaluator=evaluate,
                                bank_profile=body.bank_profile)
    except InvalidSchemeRecordError:
        return error_response(422, "Scheme identifier is invalid.")
    except InvalidApplicantInput as exc:
        return error_response(422, str(exc))
    except RegistryLoadError:
        return error_response(503, "Fact registry is unavailable.")
    except UnsupportedRuleError:
        LOGGER.error("The stored scheme rule could not be explained.")
        return error_response(500, "Stored scheme rule is unsupported.")
    except DatabaseError as exc:
        return _database_error(exc)


@production_router.post(
    "/compare", response_model=dict[str, Any],
    responses={
        **NOT_FOUND_RESPONSE, **VALIDATION_RESPONSES, **SERVICE_RESPONSES,
        409: {"model": ErrorResponse, "description":
              "A requested revision is quarantined, or was compiled against a fact registry version the "
              "current registry does not support."},
    },
    summary="Compare two stored revisions over the same applicants",
)
def compare_schemes(body: CompareRequest, request: Request) -> dict | JSONResponse:
    """Evaluate each row under two exact revisions and report verdict changes and the rule diff.

    Analysis, not a decision: nothing is stored. Revisions awaiting approval or rejected may be
    compared (shadow runs need candidates); quarantined revisions are refused.
    """
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        registry, evaluate = _registries(database)
        _reject_computed_facts(registry, [row.get("facts") for row in body.rows if isinstance(row, dict)])
        stored = []
        for ref in (body.scheme_a, body.scheme_b):
            scheme = database.get_scheme(ref.scheme_id, ref.version, with_review=True)
            if scheme is None:
                return error_response(404, f"Scheme not found: {ref.scheme_id} version {ref.version}.")
            if scheme["review_state"] == "quarantined":
                return error_response(
                    409, f"Scheme {ref.scheme_id} version {ref.version} is quarantined by the verifier.")
            if (refused := _unsupported_registry(database, scheme, registry)) is not None:
                return refused
            stored.append(scheme)
        rows, provenance_notes = _trusted_rows(body.rows, registry, body.evaluation_date.isoformat())
        bank, bank_notes = check_bank_profile(body.bank_profile, registry, body.evaluation_date.isoformat())
        result = compare(stored[0]["envelope"], stored[1]["envelope"], rows,
                         body.evaluation_date.isoformat(), evaluator=_with_bank(evaluate, bank),
                         prepare=lambda rows: book_prepass(rows, registry))
    except InvalidSchemeRecordError:
        return error_response(422, "Scheme identifier is invalid.")
    except (InvalidRowsError, InvalidApplicantInput) as exc:
        return error_response(422, str(exc))
    except RegistryLoadError:
        return error_response(503, "Fact registry is unavailable.")
    except UnsupportedRuleError:
        LOGGER.error("A stored scheme rule could not be compared.")
        return error_response(500, "Stored scheme rule is unsupported.")
    except DatabaseError as exc:
        return _database_error(exc)
    return {
        **result,
        "scheme_a": {"scheme_id": stored[0]["scheme_id"], "version": stored[0]["version"],
                     "review_state": stored[0]["review_state"]},
        "scheme_b": {"scheme_id": stored[1]["scheme_id"], "version": stored[1]["version"],
                     "review_state": stored[1]["review_state"]},
        "provenance_notes": provenance_notes,
        **_bank_report(body.bank_profile, bank_notes, [scheme["envelope"] for scheme in stored], registry, len(rows)),
    }


@production_router.post(
    "/compare/cross-issuer", response_model=dict[str, Any],
    responses={
        **NOT_FOUND_RESPONSE, **VALIDATION_RESPONSES, **SERVICE_RESPONSES,
        409: {"model": ErrorResponse, "description":
              "A requested revision is not approved, or was compiled against a fact registry version the "
              "current registry does not support."},
    },
    summary="Compare two issuers' approved versions of one standard product",
)
def compare_issuers(body: CrossIssuerRequest, request: Request) -> dict | JSONResponse:
    """Evaluate each row under two different approved schemes for the same product, and diff their clauses.

    Analysis, not a decision: nothing is stored. Both revisions must be approved and on a supported
    fact registry. Both schemes must belong to the same product in the source index; the fields each
    rule reads are reported, not required to match. "clauses" compares the rules clause by clause
    against each side's stored source text, and is null when the product has no clause catalog.
    A superseded revision is allowed; latest_version shows it.
    """
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    refs = (body.scheme_a, body.scheme_b)
    if refs[0].scheme_id == refs[1].scheme_id:
        return error_response(422, "Both revisions belong to one scheme; use /compare for revisions of one scheme.")
    try:
        products = [product_of(ref.scheme_id) for ref in refs]
    except OSError:
        LOGGER.error("The source index could not be read.")
        return error_response(503, "Source index is unavailable.")
    for ref, product in zip(refs, products):
        if product is None:
            return error_response(422, f"Scheme {ref.scheme_id} has no product in the source index.")
    if products[0] != products[1]:
        return error_response(
            422, f"Schemes {refs[0].scheme_id} ({products[0]}) and {refs[1].scheme_id} ({products[1]}) "
                 "are not versions of the same product.")
    try:
        registry, evaluate = _registries(database)
        _reject_computed_facts(registry, [row.get("facts") for row in body.rows if isinstance(row, dict)])
        stored = []
        for ref in refs:
            scheme = database.get_scheme(ref.scheme_id, ref.version, with_review=True)
            if scheme is None:
                return error_response(404, f"Scheme not found: {ref.scheme_id} version {ref.version}.")
            if scheme["review_state"] != "approved":
                reason = _not_approved_message(scheme["review_state"], scheme["reviewer"]).removeprefix("Scheme")
                return error_response(409, f"Scheme {ref.scheme_id} version {ref.version}{reason}")
            if (refused := _unsupported_registry(database, scheme, registry)) is not None:
                return refused
            stored.append({**scheme, "latest_version": database.get_latest_version(ref.scheme_id)})
        rows, provenance_notes = _trusted_rows(body.rows, registry, body.evaluation_date.isoformat())
        bank, bank_notes = check_bank_profile(body.bank_profile, registry, body.evaluation_date.isoformat())
        envelopes = [scheme["envelope"] for scheme in stored]
        result = compare(envelopes[0], envelopes[1], rows, body.evaluation_date.isoformat(),
                         evaluator=_with_bank(evaluate, bank), prepare=lambda rows: book_prepass(rows, registry))
    except InvalidSchemeRecordError:
        return error_response(422, "Scheme identifier is invalid.")
    except (InvalidRowsError, InvalidApplicantInput) as exc:
        return error_response(422, str(exc))
    except RegistryLoadError:
        return error_response(503, "Fact registry is unavailable.")
    except UnsupportedRuleError:
        LOGGER.error("A stored scheme rule could not be compared.")
        return error_response(500, "Stored scheme rule is unsupported.")
    except DatabaseError as exc:
        return _database_error(exc)

    product = products[0]
    catalog = CATALOGS.get(product)
    clauses = None if catalog is None else {
        "catalog": product,
        **clause_diff(envelopes[0], stored[0]["source_text"], envelopes[1], stored[1]["source_text"], catalog),
    }
    fields_a, fields_b = (fields_used(envelope) for envelope in envelopes)
    return {
        **result,
        **{key: {"scheme_id": scheme["scheme_id"], "version": scheme["version"],
                 "review_state": scheme["review_state"], "latest_version": scheme["latest_version"],
                 "product": product}
           for key, scheme in zip(("scheme_a", "scheme_b"), stored)},
        "fields": {"shared": sorted(fields_a & fields_b), "only_a": sorted(fields_a - fields_b),
                   "only_b": sorted(fields_b - fields_a)},
        "clauses": clauses,
        "clauses_note": None if catalog is not None else f"No clause catalog for product {product}.",
        "provenance_notes": provenance_notes,
        **_bank_report(body.bank_profile, bank_notes, envelopes, registry, len(rows)),
    }


@production_router.post(
    "/batch", response_model=dict[str, Any],
    responses={
        **NOT_FOUND_RESPONSE, **VALIDATION_RESPONSES, **SERVICE_RESPONSES,
        200: {"content": {"application/json": {}, "text/csv": {}},
              "description": "Flagged accounts as JSON, or as CSV when format=csv."},
        409: {"model": ErrorResponse, "description":
              "A requested revision is quarantined, or was compiled against a fact registry version the "
              "current registry does not support."},
        413: {"model": ErrorResponse, "description": f"Book is larger than {MAX_BOOK_BYTES} bytes."},
        415: {"model": ErrorResponse, "description": "Body is not text/csv (or application/json with mapping)."},
    },
    summary="Screen an exported loan book (CSV) against one or two stored revisions",
    openapi_extra={"requestBody": {"required": True, "content": {
        "text/csv": {
            "schema": {"type": "string"},
            "example": "account_id,state_of_residence,annual_family_income\nACC-1,WB,200000\nACC-2,WB,\n",
        },
        "application/json": {
            "schema": {"type": "object", "required": ["files"], "additionalProperties": False,
                       "properties": {"files": {"type": "object", "additionalProperties": {"type": "string"}}}},
            "example": {"files": {"primary": "ACCT_NO,CUST_ID\n0001,C7\n", "customers": "CUST_ID,DOB\nC7,01-02-1980\n"}},
        },
    }}},
)
async def batch_book(
    request: Request,
    scheme_a: Annotated[str, Query(description="Scheme to screen against.")],
    version_a: Annotated[int, Query(gt=0, description="Exact revision of scheme_a.")],
    evaluation_date: Annotated[str, Query(description="YYYY-MM-DD.")],
    scheme_b: Annotated[str | None, Query(description="Optional second scheme: report flipped rows.")] = None,
    version_b: Annotated[int | None, Query(gt=0, description="Exact revision of scheme_b.")] = None,
    output_format: Annotated[Literal["json", "csv"], Query(alias="format")] = "json",
    mapping: Annotated[str | None, Query(description="Saved mapping template to apply to the export first.")] = None,
) -> Response:
    """Body: the book as UTF-8 CSV text, account_id first, every other column a registered field.

    With mapping=<name>, the body is the bank's own export and the saved template turns it into that
    canonical book first; a cell that does not fit is a 422 naming its row and column, never its value.
    A template that joins several files takes application/json {"files": {"<role>": "<csv text>"}}
    instead, one CSV per file role; the whole body is under the same size cap as a CSV book.

    One revision: every not_eligible or insufficient_data account, with its clause. Two revisions:
    every account whose verdict flips. Book-level facts (e.g. a farmer's total across accounts) are
    computed by the pre-pass over the whole book. Analysis, not a decision: nothing is stored.
    """
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    if (scheme_b is None) != (version_b is None):
        return error_response(422, "scheme_b and version_b must be given together.")
    bank_profile = None
    if _content_type(request) == "application/json":
        read = await _read_files_body(request, mapping)
        files, bank_profile = (read, None) if isinstance(read, Response) else read
    else:
        files = await _read_csv_body(
            request, "Content-Type must be text/csv." if mapping is None
            else "Content-Type must be text/csv, or application/json with files.")
        if not isinstance(files, Response):
            files = {PRIMARY: files}
    if isinstance(files, Response):
        return files
    refs = [(scheme_a, version_a)] + ([(scheme_b, version_b)] if scheme_b is not None else [])
    # 10,000 rows of evaluation is CPU work: keep it off the event loop.
    return await asyncio.to_thread(_run_batch, database, files, refs, evaluation_date, output_format, mapping,
                                   bank_profile)


def _content_type(request: Request) -> str:
    return request.headers.get("content-type", "").split(";")[0].strip().lower()


async def _read_files_body(request: Request, mapping: str | None = None) -> tuple[dict[str, str], Any] | JSONResponse:
    """({role: csv text}, bank_profile or None) from a JSON body, or the error response that rejects it.

    With a mapping: {"files": {role: csv text}, "bank_profile"?: {...}}. Without one: {"book": "<canonical
    csv>", "bank_profile"?: {...}}, the way to send a bank profile with a canonical book.
    Size is checked by BodySizeLimitMiddleware, as for a CSV book."""
    if mapping is None:
        message = 'Body must be a JSON object {"book": "<csv text>", "bank_profile": {...}}.'
        key = "book"
    else:
        message = 'Body must be a JSON object {"files": {"<role>": "<csv text>"}}.'
        key = "files"
    try:
        body = json.loads(await request.body(), parse_constant=reject_non_json_constant)
    except (UnicodeDecodeError, ValueError):
        return error_response(422, message)
    if not isinstance(body, dict) or key not in body or not set(body) <= {key, "bank_profile"}:
        return error_response(422, message)
    if mapping is None:
        if not isinstance(body["book"], str):
            return error_response(422, message)
        return {PRIMARY: body["book"].lstrip("\ufeff")}, body.get("bank_profile")
    files = body["files"]
    if not isinstance(files, dict) or not files:
        return error_response(422, message)
    if not all(valid_role(role) and isinstance(text, str) for role, text in files.items()):
        return error_response(422, message + " Each role is 1-32 lowercase letters, digits or '_'.")
    return {role: text.lstrip("\ufeff") for role, text in files.items()}, body.get("bank_profile")


async def _read_csv_body(request: Request, unsupported: str = "Content-Type must be text/csv.") -> str | JSONResponse:
    """The UTF-8 CSV body (BOM stripped), or the error response that rejects it.

    Size is not checked here: BodySizeLimitMiddleware refuses an oversized body with 413 before or
    while it is read (MAX_BOOK_BYTES for /batch, MAX_BODY_BYTES for every other route).
    """
    if _content_type(request) != "text/csv":
        return error_response(415, unsupported)
    try:
        return (await request.body()).decode("utf-8-sig")
    except UnicodeDecodeError:
        return error_response(422, "Book must be UTF-8 text.")


def _run_batch(
    database: Database, files: dict[str, str], refs: list[tuple[str, int]], evaluation_date: str,
    output_format: str, mapping: str | None = None, bank_profile: Any = None,
) -> Response:
    """files: {role: csv text}; without a mapping, only {"primary": the canonical book}."""
    two_rules = len(refs) == 2
    applied, text = None, files.get(PRIMARY, "")
    try:
        parse_evaluation_date(evaluation_date)
        registry, evaluate = _registries(database)  # Once, for mapping, pre-pass and evaluator alike.
        if mapping is not None:
            stored_template = database.get_mapping_template(mapping)
            if stored_template is None:
                return error_response(404, "Mapping template not found.")
            try:
                applied = apply_template(files, stored_template["json"], registry)
            except TemplateError:
                return error_response(409, "Mapping template no longer fits the fact registry.")
            except MappingError as exc:
                return JSONResponse({"error": str(exc), "errors": exc.errors}, status_code=422)
            text = applied.csv
        rows = parse_book(text, registry, check_columns=lambda columns: _reject_computed_facts(
            registry, [dict.fromkeys(columns)]))
        stored = []
        for scheme_id, version in refs:
            scheme = database.get_scheme(scheme_id, version, with_review=True)
            if scheme is None:
                return error_response(404, f"Scheme not found: {scheme_id} version {version}.")
            if scheme["review_state"] == "quarantined":
                return error_response(409, f"Scheme {scheme_id} version {version} is quarantined by the verifier.")
            if (refused := _unsupported_registry(database, scheme, registry)) is not None:
                return refused
            stored.append(scheme)
        rows, provenance_notes = _trusted_rows(rows, registry, evaluation_date)
        bank, bank_notes = check_bank_profile(bank_profile, registry, evaluation_date)
        options = {"evaluator": _traced_with_bank(evaluate, bank, [scheme["envelope"] for scheme in stored]),
                   "prepare": lambda batch: book_prepass(batch, registry)}
        if two_rules:
            result = compare(stored[0]["envelope"], stored[1]["envelope"], rows, evaluation_date, **options)
        else:
            result = flag_rows(stored[0]["envelope"], rows, evaluation_date, **options)
    except InvalidSchemeRecordError:
        return error_response(422, "Scheme identifier is invalid.")
    except InvalidMappingTemplateError:
        return error_response(422, QUERY_ERRORS["mapping"])
    except (BookError, InvalidRowsError, InvalidApplicantInput) as exc:
        return error_response(422, str(exc))
    except RegistryLoadError:
        return error_response(503, "Fact registry is unavailable.")
    except UnsupportedRuleError:
        LOGGER.error("A stored scheme rule could not be used for a batch.")
        return error_response(500, "Stored scheme rule is unsupported.")
    except DatabaseError as exc:
        return _database_error(exc)

    reported = report_rows(result, two_rules=two_rules)
    errors = [{"account_id": error["id"], "message": error["message"]} for error in result["errors"]]
    bank_report = _bank_report(bank_profile, bank_notes, [scheme["envelope"] for scheme in stored], registry,
                               len(rows))
    if output_format == "csv":
        notes = {item["id"]: item["info"] for item in provenance_notes}
        headers = {"Content-Disposition": 'attachment; filename="dishari-batch.csv"'}
        # A CSV has no room for the report's extras: they travel as JSON-escaped (ASCII) headers.
        if "bank_profile" in bank_report:
            headers["X-Dishari-Bank-Profile"] = json.dumps(
                {"bank_profile": bank_report["bank_profile"], "notes": bank_report["bank_profile_notes"]},
                separators=(",", ":"))
        if "warnings" in bank_report:
            headers["X-Dishari-Warnings"] = json.dumps(bank_report["warnings"], separators=(",", ":"))
        return Response(to_csv(reported, errors, notes), media_type="text/csv", headers=headers)
    body = {
        "summary": result["summary"], "rows": reported, "errors": errors,
        "provenance_notes": provenance_notes, **bank_report,
        **{f"scheme_{side}": {"scheme_id": scheme["scheme_id"], "version": scheme["version"],
                              "review_state": scheme["review_state"]}
           for side, scheme in zip("ab", stored)},
    }
    if two_rules:
        body["rule_diff"] = result["rule_diff"]
    if applied is not None:
        body["mapping"] = {"name": mapping, "version": stored_template["version"],
                           "unmapped_columns": applied.unmapped_columns}
        if applied.joined:
            body["mapping"]["joined_files"] = applied.joined
    return JSONResponse(body)


# ---- mapping templates: a bank's own export layout -> registry fields ----------------------

MAPPING_RESPONSES = {**VALIDATION_RESPONSES, **SERVICE_RESPONSES}


@production_router.post(
    "/mappings/suggest", response_model=dict[str, Any],
    responses={**MAPPING_RESPONSES, 413: {"model": ErrorResponse, "description": f"Export is larger than {MAX_BODY_BYTES} bytes."},
               415: {"model": ErrorResponse, "description": "Body is not text/csv."}},
    summary="Suggest how a bank export's columns map to registry fields",
    openapi_extra={"requestBody": {"required": True, "content": {"text/csv": {
        "schema": {"type": "string"}, "example": "ACCT_NO,DOB,SANC_LMT\n0001,01-02-1980,\"1,20,000\"\n"}}}},
)
async def suggest_mapping_route(
    request: Request,
    role: Annotated[str, Query(description="Which file of a multi-file export this is: primary (accounts) "
                                           "or the role of a file to join, e.g. customers.")] = PRIMARY,
) -> Response:
    """Reads the header and the first 20 rows only, locally: no model, no network, nothing stored.

    Each column gets up to three ranked fields with reasons and a status (confident, ambiguous or
    unmapped), plus a draft template a human completes and confirms. Never echoes a cell value.
    One file per call: for role=primary a draft template, for any other role a draft file to add.
    """
    if not valid_role(role):
        return error_response(422, QUERY_ERRORS["role"])
    text = await _read_csv_body(request)
    if isinstance(text, Response):
        return text
    try:
        header, rows = read_sample(text)
        database = request.app.state.database
        registry = load_registry() if database is None else await asyncio.to_thread(
            database.effective_registry, load_registry())
        result = suggest_mapping(header, rows, registry, load_keywords(), role=role)
    except TemplateError as exc:
        return error_response(422, str(exc))
    except (RegistryLoadError, OSError, ValueError):
        return error_response(503, "Fact registry or field keywords are unavailable.")
    except DatabaseError as exc:
        return _database_error(exc)
    return JSONResponse(result)


@production_router.post(
    "/mappings", status_code=201, response_model=dict[str, Any],
    responses={**MAPPING_RESPONSES, **ADMIN_RESPONSES,
               409: {"model": ErrorResponse, "description": "A template with this name exists."}},
    summary="Save a human-confirmed mapping template (X-Admin-Key)",
)
def save_mapping(caller: KeyCaller, body: SaveMappingRequest, request: Request) -> dict | JSONResponse:
    """Every column must be confirmed by a human and none may be ambiguous; dates need an explicit format.
    confirmed_columns is {role: [column, ...]}; a flat list only for a single-file template.

    created_by is the officer whose key was sent, or "admin" for the admin key; a different body
    created_by is refused (422)."""
    created_by = _officer_name(caller, body.created_by)
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        validate_template(body.template, database.effective_registry(load_registry()))
        require_confirmed(body.template, body.confirmed_columns)
        stored = database.save_mapping_template(body.template, created_by=created_by)
    except TemplateError as exc:
        return error_response(422, str(exc))
    except RegistryLoadError:
        return error_response(503, "Fact registry is unavailable.")
    except InvalidMappingTemplateError:
        return error_response(422, "Mapping template record is invalid.")
    except DuplicateMappingTemplateError:
        return error_response(409, "A mapping template with this name already exists.")
    except DatabaseError as exc:
        return _database_error(exc)
    return {key: stored[key] for key in ("name", "source_system", "version", "created_by", "created_at")}


@production_router.get("/mappings", response_model=list[dict[str, Any]], responses=SERVICE_RESPONSES,
                       summary="List saved mapping templates")
def list_mappings(request: Request) -> list[dict] | JSONResponse:
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        return database.list_mapping_templates()
    except DatabaseError as exc:
        return _database_error(exc)


@production_router.get("/mappings/{name}", response_model=dict[str, Any],
                       responses={**MAPPING_RESPONSES, 404: {"model": ErrorResponse, "description": "Not found."}},
                       summary="Get a saved mapping template")
def get_mapping(request: Request, name: Annotated[str, PathParameter(description="Template name.")]) -> dict | JSONResponse:
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        stored = database.get_mapping_template(name)
    except InvalidMappingTemplateError:
        return error_response(422, "Mapping template name is invalid.")
    except DatabaseError as exc:
        return _database_error(exc)
    if stored is None:
        return error_response(404, "Mapping template not found.")
    return {"name": stored["name"], "source_system": stored["source_system"], "version": stored["version"],
            "created_by": stored["created_by"], "created_at": stored["created_at"], "template": stored["json"]}



# ---- readiness: which approved rules a bank's data can run, and what is missing ------------

READINESS_RESPONSES = {**MAPPING_RESPONSES, 404: {"model": ErrorResponse, "description": "Not found."}}


def _readiness(database: Database | None, available: set[str]) -> dict | JSONResponse:
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        # The effective registry: an approved extension field can block or unblock a scheme.
        return readiness(available, database.list_schemes(with_review=True),
                         database.effective_registry(load_registry()))
    except RegistryLoadError:
        return error_response(503, "Fact registry is unavailable.")
    except DatabaseError as exc:
        return _database_error(exc)


@production_router.get(
    "/mappings/{name}/readiness", response_model=dict[str, Any], responses=READINESS_RESPONSES,
    summary="Which approved schemes a saved template's fields can run, and what the rest need",
)
def mapping_readiness(
    request: Request, name: Annotated[str, PathParameter(description="Template name.")],
) -> dict | JSONResponse:
    """Read-only. Uses field names only: the fields mapped in every file of the template,
    including booleans a membership list sets. Only schemes whose latest revision is approved."""
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        stored = database.get_mapping_template(name)
    except InvalidMappingTemplateError:
        return error_response(422, "Mapping template name is invalid.")
    except DatabaseError as exc:
        return _database_error(exc)
    if stored is None:
        return error_response(404, "Mapping template not found.")
    return _readiness(database, fields_from_template(stored["json"]))


@production_router.post(
    "/readiness", response_model=dict[str, Any],
    responses={**READINESS_RESPONSES, 413: {"model": ErrorResponse, "description": f"Body is larger than {MAX_BODY_BYTES} bytes."},
               415: {"model": ErrorResponse, "description": "Body is not text/csv."}},
    summary="Which approved schemes a canonical CSV header can run, and what the rest need",
    openapi_extra={"requestBody": {"required": True, "content": {"text/csv": {
        "schema": {"type": "string"}, "example": "account_id,person_key,sanctioned_limit_inr,dob\n"}}}},
)
async def header_readiness(request: Request) -> Response:
    """Read-only. The body is the header line only; a body with data rows is refused (422)."""
    text = await _read_csv_body(request)
    if isinstance(text, Response):
        return text
    try:
        available = fields_from_header(text)
    except HeaderError as exc:
        return error_response(422, str(exc))
    result = await asyncio.to_thread(_readiness, request.app.state.database, available)
    return result if isinstance(result, Response) else JSONResponse(result)



def _not_approved_message(review_state: str, reviewer: str | None) -> str:
    if review_state == "quarantined":
        return "Scheme is not live: quarantined by the verifier."
    if review_state == "rejected":
        return f"Scheme is not live: rejected by {reviewer}."
    return "Scheme is not live: awaiting officer approval."


def _not_approved(review_state: str, reviewer: str | None) -> JSONResponse:
    return error_response(409, _not_approved_message(review_state, reviewer))


_recompile_message = recompile_message


def _recompile(scheme_id: str, rule_version: object, registry_version: str) -> JSONResponse:
    return error_response(409, _recompile_message(scheme_id, rule_version, registry_version))


def _unsupported_registry(database: Database, scheme: dict, registry: dict) -> JSONResponse | None:
    """The 409 recompile response when the stored rule's registry snapshot cannot be rebuilt, else None."""
    stamp = scheme["envelope"].get("fact_schema_version", registry["version"])
    try:
        database.registry_snapshot(stamp)
    except RegistryVersionUnavailable:
        return _recompile(scheme["scheme_id"], stamp, registry["version"])
    return None


@production_router.get(
    "/review/queue", response_model=list[ReviewQueueItem], response_model_exclude_unset=True,
    responses=SERVICE_RESPONSES,
    summary="List revisions awaiting officer approval",
)
def review_queue(request: Request) -> list[dict] | JSONResponse:
    """Verifier-passed revisions that no officer has approved or rejected yet, with their advisories."""
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        return [{**row, **_authorship(row), "advisories": stored_advisories(row["verification"])}
                for row in database.review_queue()]
    except DatabaseError as exc:
        return _database_error(exc)


REVIEW_RESPONSES = {
    **NOT_FOUND_RESPONSE, **VALIDATION_RESPONSES, **SERVICE_RESPONSES, **ADMIN_RESPONSES, **OFFICER_RESPONSES,
    409: {"model": ErrorResponse, "description":
          "Revision is quarantined, already has a decision, or the reviewer is the revision's author."},
}


def _record_decision(
    request: Request, scheme_id: str, version: int, decision: str, reviewer: str, reason: str | None,
) -> dict | JSONResponse:
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        return database.decide(scheme_id, version, reviewer=reviewer, decision=decision, reason=reason)
    except InvalidReviewError:
        return error_response(422, "Officer decision is invalid.")
    except SchemeNotFoundError:
        return error_response(404, "Scheme not found.")
    except SchemeNotReviewableError:
        return error_response(409, "Quarantined revisions cannot be approved or rejected.")
    except DuplicateReviewError:
        return error_response(409, "Scheme revision already has an officer decision.")
    except SelfApprovalError:
        return error_response(409, "The author of a revision cannot approve it.")
    except DatabaseError as exc:
        return _database_error(exc)


SchemeIdPath = Annotated[str, PathParameter(description="Identifier of the government scheme.")]
VersionPath = Annotated[int, PathParameter(gt=0, description="Exact scheme revision number.")]


@production_router.post(
    "/schemes/{scheme_id}/{version}/approve", response_model=ReviewDecision, responses=REVIEW_RESPONSES,
    summary="Approve a verifier-passed revision",
)
def approve_scheme(
    caller: OfficerCaller, request: Request, scheme_id: SchemeIdPath, version: VersionPath,
    body: OfficerApproveRequest | None = None,
) -> dict | JSONResponse:
    """The officer whose key was sent approves this exact revision. Only then can /evaluate use it. Final.

    The revision's author cannot approve it (409)."""
    reviewer = _officer_name(caller, body.reviewer if body else None)
    return _record_decision(request, scheme_id, version, "approved", reviewer, None)


@production_router.post(
    "/schemes/{scheme_id}/{version}/reject", response_model=ReviewDecision, responses=REVIEW_RESPONSES,
    summary="Reject a verifier-passed revision",
)
def reject_scheme(
    caller: OfficerCaller, body: OfficerRejectRequest, request: Request, scheme_id: SchemeIdPath,
    version: VersionPath,
) -> dict | JSONResponse:
    """The officer whose key was sent rejects this exact revision with a reason. Final; recompile to retry."""
    reviewer = _officer_name(caller, body.reviewer)
    return _record_decision(request, scheme_id, version, "rejected", reviewer, body.reason)


class DmnRefusal(ErrorResponse):
    reasons: list[str]


class DmnNotApproved(ErrorResponse):
    review_state: ReviewState


@production_router.get(
    "/schemes/{scheme_id}/{version}/dmn",
    response_class=Response,
    responses={
        200: {"content": {"application/xml": {}}, "description": "DMN 1.3 decision table."},
        **NOT_FOUND_RESPONSE, **SERVICE_RESPONSES,
        409: {"model": DmnNotApproved, "description":
              "Revision is not officer-approved, or was compiled against a fact registry version the "
              "current registry does not support."},
        422: {"model": DmnRefusal, "description": "The rule cannot be expressed faithfully in DMN."},
    },
    summary="Export an approved revision as a DMN 1.3 decision table",
)
def export_dmn(request: Request, scheme_id: SchemeIdPath, version: VersionPath) -> Response:
    """Only approved revisions export. A rule DMN cannot express faithfully is refused with every reason."""
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        stored = database.get_scheme(scheme_id, version, with_review=True)
        if stored is None:
            return error_response(404, "Scheme not found.")
        if stored["review_state"] != "approved":
            state = stored["review_state"]
            return JSONResponse({"error": _not_approved_message(state, stored["reviewer"]),
                                 "review_state": state}, status_code=409)
        # The registry snapshot the rule was compiled with, as /evaluate uses: extension fields included.
        base = load_registry()
        stamp = stored["envelope"].get("fact_schema_version", base["version"])
        try:
            snapshot = database.registry_snapshot(stamp, base)
        except RegistryVersionUnavailable:
            message = _recompile_message(scheme_id, stamp, database.effective_registry(base)["version"])
            return JSONResponse({"error": message, "review_state": stored["review_state"]}, status_code=409)
        xml = to_dmn(stored["envelope"], snapshot, name=stored["name"])
    except InvalidSchemeRecordError:
        return error_response(422, "Scheme identifier is invalid.")
    except DmnExportRefused as exc:
        return JSONResponse({"error": "Rule cannot be exported to DMN.", "reasons": exc.reasons}, status_code=422)
    except RegistryLoadError:
        return error_response(503, "Fact registry is unavailable.")
    except DatabaseError as exc:
        return _database_error(exc)
    filename = re.sub(r"[^A-Za-z0-9_-]", "_", scheme_id) + f"-v{version}.dmn"
    return Response(xml, media_type="application/xml",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


# ---- registry extensions: officer-approved fields beyond contracts/registry.json -------------

EXTENSION_RESPONSES = {
    **VALIDATION_RESPONSES, **SERVICE_RESPONSES, **ADMIN_RESPONSES,
    409: {"model": ErrorResponse, "description":
          "The field name is already approved or awaiting a decision, the proposal is decided, or the "
          "reviewer proposed it."},
}


EXTENSION_NOT_FOUND = {404: {"model": ErrorResponse, "description": "Proposal not found."}}


def _extension_call(request: Request, action) -> dict | list | JSONResponse:
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        return action(database)
    except InvalidRegistryExtensionError as exc:
        return error_response(422, str(exc))
    except RegistryExtensionNotFoundError:
        return error_response(404, "Registry extension proposal not found.")
    except RegistryExtensionConflictError as exc:
        return error_response(409, str(exc))
    except SelfApprovalError:
        return error_response(409, "The proposer of a registry field cannot approve it.")
    except RegistryLoadError:
        return error_response(503, "Fact registry is unavailable.")
    except DatabaseError as exc:
        return _database_error(exc)


@production_router.post(
    "/registry/proposals", status_code=201, response_model=dict[str, Any],
    responses=EXTENSION_RESPONSES, summary="Propose a new registry field (X-Admin-Key)",
)
def propose_extension(caller: KeyCaller, body: ExtensionProposalRequest, request: Request) -> dict | JSONResponse:
    """Nothing changes until an officer approves. A base or approved name, a computed or derived
    field, the classification "actionable", or a name ending in __source or __as_of is refused.

    proposed_by is the officer whose key was sent, or "admin" for the admin key; a different body
    proposed_by is refused (422). The proposer cannot approve the field (409)."""
    proposal = {**body.model_dump(), "proposed_by": _officer_name(caller, body.proposed_by)}
    return _extension_call(request, lambda database: database.propose_extension(proposal))


@production_router.get(
    "/registry/proposals", response_model=list[dict[str, Any]], responses=SERVICE_RESPONSES,
    summary="List registry field proposals and their decisions",
)
def list_extensions(request: Request) -> list[dict] | JSONResponse:
    return _extension_call(request, lambda database: database.list_extensions())


ExtensionSeqPath = Annotated[int, PathParameter(gt=0, description="Proposal sequence number.")]


@production_router.post(
    "/registry/proposals/{seq}/approve", response_model=dict[str, Any],
    responses={**EXTENSION_RESPONSES, **OFFICER_RESPONSES, **EXTENSION_NOT_FOUND},
    summary="Approve a registry field (officer key)",
)
def approve_extension(
    caller: OfficerCaller, request: Request, seq: ExtensionSeqPath, body: OfficerApproveRequest | None = None,
) -> dict | JSONResponse:
    """Final. The field joins the effective registry and its version becomes "<base>.<n>". Rules
    compiled earlier keep the snapshot they were compiled with. The reviewer is the officer whose key
    was sent; a different body reviewer is refused (422) and the admin key cannot decide (403)."""
    reviewer = _officer_name(caller, body.reviewer if body else None)
    return _extension_call(request, lambda database: database.decide_extension(
        seq, reviewer=reviewer, decision="approved"))


@production_router.post(
    "/registry/proposals/{seq}/reject", response_model=dict[str, Any],
    responses={**EXTENSION_RESPONSES, **OFFICER_RESPONSES, **EXTENSION_NOT_FOUND},
    summary="Reject a registry field (officer key)",
)
def reject_extension(
    caller: OfficerCaller, body: OfficerRejectRequest, request: Request, seq: ExtensionSeqPath,
) -> dict | JSONResponse:
    """Final, with a reason. The name may be proposed again. The reviewer is the officer whose key was sent."""
    reviewer = _officer_name(caller, body.reviewer)
    return _extension_call(request, lambda database: database.decide_extension(
        seq, reviewer=reviewer, decision="rejected", reason=body.reason))


@production_router.get(
    "/proof/verify", response_model=ProofVerification, responses=SERVICE_RESPONSES,
    summary="Verify the tamper-evident proof log",
)
def verify_proof_log(request: Request) -> dict | JSONResponse:
    """Recompute every chained entry. Reports only counts, hashes and a short break code."""
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        return database.verify_chain()
    except DatabaseError as exc:
        return _database_error(exc)


@production_router.get(
    "/proof/head", response_model=ProofHead, responses=SERVICE_RESPONSES,
    summary="Get the latest proof log entry hash",
)
def proof_log_head(request: Request) -> dict | JSONResponse:
    """Record this daily. A later head whose chain does not extend it proves history was rewritten."""
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        return database.proof_head()
    except DatabaseError as exc:
        return _database_error(exc)


EvaluationIdPath = Annotated[int, PathParameter(gt=0, description="Stored evaluation ID.")]


@production_router.post(
    "/evaluations/{evaluation_id}/replay", response_model=ReplayResponse,
    responses={
        **VALIDATION_RESPONSES, **SERVICE_RESPONSES,
        404: {"model": ErrorResponse, "description": "Evaluation not found."},
        409: {"model": ErrorResponse, "description":
              "Facts do not match, or the decision's registry snapshot can no longer be rebuilt."},
    },
    summary="Replay a stored decision with its original facts",
)
def replay_evaluation(body: ReplayRequest, request: Request, evaluation_id: EvaluationIdPath) -> dict | JSONResponse:
    """Re-evaluate the stored scheme revision at the stored date. Nothing is stored."""
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        return database.replay_evaluation(evaluation_id, body.facts, body.provenance, body.bank_profile)
    except EvaluationNotFoundError:
        return error_response(404, "Evaluation not found.")
    except FactsMismatchError:
        return error_response(409, "facts do not match the stored decision")
    except RegistryChangedError:
        return error_response(409, "The fact registry version changed since this decision; replay is not possible.")
    except InvalidApplicantInput as exc:
        return error_response(422, str(exc))
    except RegistryLoadError:
        return error_response(503, "Fact registry is unavailable.")
    except UnsupportedRuleError:
        LOGGER.error("A stored scheme rule could not be replayed.")
        return error_response(500, "Stored scheme rule is unsupported.")
    except DatabaseError as exc:
        return _database_error(exc)


def evaluate_development_scheme(
    request: Annotated[EvaluateRequest, Body(openapi_examples=DEVELOPMENT_EXAMPLES)],
) -> dict | JSONResponse:
    """Development only. Evaluates the unverified West Bengal scholarship fixture.

    Supports all ten comparisons, derived age, scheme dates, and informational rule nodes.
    The future production route will evaluate verified live schemes and return HTTP 409 for a non-live scheme.
    """
    try:
        envelope = json.loads(
            DEVELOPMENT_ENVELOPE_PATH.read_text(encoding="utf-8"),
            parse_constant=reject_non_json_constant,
        )
        if not isinstance(envelope, dict) or not isinstance(envelope.get("scheme_id"), str):
            raise ValueError("Missing scheme ID.")
    except (OSError, ValueError, RecursionError):
        LOGGER.error("The development rule fixture could not be loaded.")
        return error_response(500, "Development rule fixture is unavailable or invalid.")

    if request.scheme_id != envelope["scheme_id"]:
        return error_response(404, "Development scheme not found.")
    try:
        registry = load_registry()
        _reject_computed_facts(registry, [request.facts])
        evaluate = build_evaluator(registry)
        result = _evaluate_trusted(evaluate, registry, request.facts, request.provenance, envelope,
                                   request.evaluation_date.isoformat(), request.bank_profile)
        if request.bank_profile is not None:
            result["bank_profile"] = echo_bank_profile(request.bank_profile)
        return result
    except RegistryLoadError as exc:
        LOGGER.error("%s", exc)
        return error_response(500, str(exc))
    except InvalidApplicantInput as exc:
        return error_response(422, str(exc))
    except UnsupportedRuleError:
        LOGGER.error("The development rule fixture contains an unsupported rule.")
        return error_response(500, "Development rule is unsupported.")


def create_app(
    *, development_evaluation: bool = False, database: Database | None = None,
    compilation: CompilationAdapters | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def initialize(application: FastAPI):
        if not development_evaluation:
            try:
                configured = database if database is not None else Database()
                await asyncio.to_thread(configured.init_db)
                application.state.database = configured
            except DatabaseError:
                application.state.database = None
                LOGGER.warning("Database is unavailable. Data routes will return a service error.")
        yield
        application.state.database = None

    application = FastAPI(
        title="Dishari API",
        description="Government scheme eligibility backend. Compilation requires trusted team adapters. "
        "The separate development app evaluates an isolated fixture.",
        version="0.1.0",
        redoc_url=None,
        lifespan=initialize,
        responses={500: {"model": ErrorResponse, "description": "Internal server error."}},
    )
    application.state.database = None
    application.state.compilation = compilation

    @application.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Use only known field names. Validation details can contain submitted values.
        for issue in exc.errors():
            location = issue.get("loc", ())
            if len(location) > 2 and location[:2] == ("body", "confirmed_columns"):
                location = location[:2]  # a union (per-file object or flat list): errors point inside it
            if len(location) == 2 and location[0] == "body" and location[1] in FIELD_ERRORS:
                field = location[1]
                message = f"{field} is required." if issue["type"] == "missing" else FIELD_ERRORS[field]
                return error_response(422, message)
            if len(location) == 2 and location[0] == "path" and location[1] in PATH_ERRORS:
                return error_response(422, PATH_ERRORS[location[1]])
            if len(location) == 2 and location[0] == "query" and location[1] in QUERY_ERRORS:
                field = location[1]
                message = f"{field} is required." if issue["type"] == "missing" else QUERY_ERRORS[field]
                return error_response(422, message)
        return error_response(422, "Request body must be a valid JSON object.")

    @application.exception_handler(AdminKeyError)
    async def admin_key_error(_: Request, exc: AdminKeyError) -> JSONResponse:
        # Never echo or log the supplied or configured key.
        return error_response(exc.status_code, exc.message)

    @application.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException) -> JSONResponse:
        if exc.status_code == 400 and exc.detail == "There was an error parsing the body":
            return error_response(422, "Request body must be a valid JSON object.")
        if exc.status_code == 413:  # Raised only by BodySizeLimitMiddleware, with its own message.
            return error_response(413, exc.detail)
        return error_response(
            exc.status_code, HTTP_ERRORS.get(exc.status_code, "Request failed."), exc.headers
        )

    # Innermost (added first), so FastAPI calls limited_receive directly: BaseHTTPMiddleware below
    # wraps receive in a task group, which would turn the 413 into an exception group. Still inside
    # CORS, so a 413 carries the headers a browser needs to read it.
    application.add_middleware(BodySizeLimitMiddleware)

    @application.middleware("http")
    async def handle_unexpected_errors(request: Request, call_next) -> Response:
        try:
            response = await call_next(request)
        except Exception:
            # Keep exception messages and request data out of logs and API responses.
            LOGGER.error("Unexpected error while handling an API request.")
            response = error_response(500, "An unexpected server error occurred.")
        if request.url.path in ("/evaluate", "/compare", "/compare/cross-issuer", "/batch", "/path-to-eligible",
                                "/readiness") or request.url.path.startswith(
                ("/evaluations/", "/mappings")):
            response.headers["Cache-Control"] = "no-store"
        return response

    origins = [value.strip() for value in os.getenv("ALLOWED_ORIGINS", "").split(",")]
    application.add_middleware(
        APIErrorCORSMiddleware,
        allow_origins=[origin for origin in origins if origin and "*" not in origin],
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-Admin-Key"],
    )
    application.include_router(router)
    if development_evaluation:
        application.include_router(development_router)
        application.add_api_route(
            "/evaluate",
            evaluate_development_scheme,
            methods=["POST"],
            response_model=EvaluationResponse,
            response_model_exclude_unset=True,
            responses={
                **VALIDATION_RESPONSES,
                404: {"model": ErrorResponse, "description": "Development scheme not found."},
                500: {"model": ErrorResponse, "description": "Unavailable, invalid, or unsupported rule."},
            },
            summary="Evaluate the scholarship fixture (development only)",
        )
    else:
        application.include_router(production_router)
    return application


def create_development_app() -> FastAPI:
    """Opt in to the unverified evaluation fixture for local development."""
    return create_app(development_evaluation=True)


def create_production_app() -> FastAPI:
    """Production app with the real compiler (Groq), verifier and source-index adapters.

    Imported here, not at module top, so the default app never loads the compiler's dependencies.
    """
    from .adapters import compile_text, lookup_source
    from .advisories import verify  # the five core checks, plus boundary, field_unit and value_mismatch

    return create_app(compilation=CompilationAdapters(
        compiler=compile_text, verifier=verify, lookup_source=lookup_source,
    ))


app = create_app()
