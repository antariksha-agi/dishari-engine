"""Trusted integration interfaces and pre-persistence compilation workflow."""

import asyncio
import hashlib
import inspect
import json
import re
import unicodedata
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime

from .attestation import AttestationError, apply_attestations, check_attestations
from .db import Database, RuleNotExecutableError, check_executable
from .evaluate import parse_evaluation_date
from .registry import using as using_registry


class CompilationError(Exception):
    """A public, sanitized failure from compilation orchestration."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class ApprovedSource:
    scheme_id: str
    use: str
    channel: str
    text_sha256: str
    normalized_sha256: str


@dataclass(frozen=True)
class CompilationAdapters:
    compiler: Callable[[str, str], dict | Awaitable[dict]]
    verifier: Callable[[dict, str], dict | Awaitable[dict]]
    lookup_source: Callable[[str], ApprovedSource | None | Awaitable[ApprovedSource | None]]


_DIGEST = re.compile(r"[0-9a-f]{64}")
_CHECKS = frozenset({"schema", "number_grounding", "direction", "coverage", "structural_sanity"})
_ENVELOPE_KEYS = frozenset({
    "scheme_id", "version", "source_hash", "fact_schema_version", "compiled_with",
    "reference_date", "valid_from", "valid_to", "conversions", "rule",
})


def _scheme_id(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")[:80].rstrip("-")
    return slug or f"scheme-{hashlib.sha256(name.strip().encode('utf-8')).hexdigest()[:16]}"


async def _call(adapter: Callable, *args, failure: str):
    """Keep blocking providers off the event loop. Adapters receive no database or facts."""
    try:
        if inspect.iscoroutinefunction(adapter):
            return await adapter(*args)
        result = await asyncio.to_thread(adapter, *args)
        return await result if inspect.isawaitable(result) else result
    except TimeoutError:
        raise
    except Exception:
        raise CompilationError(502, failure) from None


def _json_fingerprint(value: object, message: str) -> str:
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise CompilationError(502, message) from None


def _compile_envelope(
    output: object, identifier: str, revision: int, source_hash: str, registry_version: str,
    base_version: str | None = None,
) -> dict:
    invalid = "Scheme compiler returned an invalid envelope."
    if (
        type(output) is not dict or output.keys() != _ENVELOPE_KEYS
        or not isinstance(output["rule"], dict)
        or not isinstance(output["compiled_with"], dict)
        or output["compiled_with"].keys() != {"model", "prompt_version"}
        or not all(isinstance(value, str) and value.strip() for value in output["compiled_with"].values())
        or not isinstance(output["conversions"], list)
    ):
        raise CompilationError(502, invalid)
    if (
        output["scheme_id"] != identifier or type(output["version"]) is not int
        or output["version"] not in (1, revision)
        or output["source_hash"] != source_hash
        or output["fact_schema_version"] not in (registry_version, base_version or registry_version)
    ):
        raise CompilationError(502, "Compiled scheme metadata does not match the approved source or revision.")
    for field in ("reference_date", "valid_from", "valid_to"):
        if output[field] is not None:
            try:
                parse_evaluation_date(output[field])
            except ValueError:
                raise CompilationError(502, invalid) from None
    _json_fingerprint(output, invalid)
    envelope = deepcopy(output)
    # The two-argument compiler can return revision 1 as a placeholder. Stamp before verification.
    envelope["version"] = revision
    # A compiler that knows only registry.json names base fields, which every later snapshot keeps:
    # stamp the effective version the rule is compiled, verified and stored against.
    envelope["fact_schema_version"] = registry_version
    return envelope


def _verification_result(output: object) -> dict:
    invalid = "Scheme verifier returned an invalid or inconsistent result."
    if (
        type(output) is not dict or output.get("status") not in ("live", "quarantined")
        or not isinstance(output.get("checks"), list) or len(output["checks"]) != len(_CHECKS)
        or not isinstance(output.get("review_reasons"), list)
        or not all(isinstance(reason, str) for reason in output["review_reasons"])
    ):
        raise CompilationError(502, invalid)
    checks = output["checks"]
    if any(
        not isinstance(check, dict) or not isinstance(check.get("check"), str)
        or type(check.get("passed")) is not bool or not isinstance(check.get("detail"), str)
        for check in checks
    ) or {check["check"] for check in checks} != _CHECKS:
        raise CompilationError(502, invalid)
    if output["status"] == "live" and (output["review_reasons"] or not all(check["passed"] for check in checks)):
        raise CompilationError(502, invalid)
    # Optional, and never part of the live/quarantined decision above.
    if "advisories" in output and (
        not isinstance(output["advisories"], list)
        or any(
            not isinstance(item, dict) or not isinstance(item.get("check"), str)
            or type(item.get("passed")) is not bool or not isinstance(item.get("detail"), list)
            for item in output["advisories"]
        )
    ):
        raise CompilationError(502, invalid)
    _json_fingerprint(output, invalid)
    return deepcopy(output)


async def _approved_source(adapters: CompilationAdapters, identifier: str) -> ApprovedSource:
    """The trusted source-index entry for identifier; 409 unless it is approved for compilation."""
    source = await _call(adapters.lookup_source, identifier, failure="Source approval could not be checked.")
    if source is None:
        raise CompilationError(409, "Source is not approved for compilation.")
    if (
        not isinstance(source, ApprovedSource) or source.scheme_id != identifier
        or not isinstance(source.channel, str) or not source.channel.strip() or "\x00" in source.channel
        or not isinstance(source.text_sha256, str) or not _DIGEST.fullmatch(source.text_sha256)
        or not isinstance(source.normalized_sha256, str) or not _DIGEST.fullmatch(source.normalized_sha256)
    ):
        raise CompilationError(502, "Approved source metadata is invalid.")
    if source.use != "compile_now":
        raise CompilationError(409, "Source is not approved for compilation.")
    return source


async def prepare_compilation(
    database: Database, adapters: CompilationAdapters, *, name: str, source_text: str, scheme_id: str | None,
) -> dict:
    """Check trusted provenance, compile and verify. Do not write any database records."""
    identifier = _scheme_id(name) if scheme_id is None else scheme_id
    source = await _approved_source(adapters, identifier)
    if hashlib.sha256(source_text.encode("utf-8")).hexdigest() != source.text_sha256:
        raise CompilationError(409, "Submitted source does not match the approved source.")

    version = (await asyncio.to_thread(database.get_latest_version, identifier) or 0) + 1
    effective = await asyncio.to_thread(database.effective_registry)
    registry_version = effective["version"]
    source_hash = f"sha256:{source.normalized_sha256}"
    # The adapters take no registry argument: inside this block their registry lookups see the
    # effective registry, so approved extension fields are usable and checked like base ones.
    with using_registry(effective):
        compiled = await _call(adapters.compiler, source_text, identifier, failure="Scheme compiler failed.")
        envelope = _compile_envelope(compiled, identifier, version, source_hash, registry_version,
                                     effective.get("base_version"))
        verifier_input = deepcopy(envelope)
        output = await _call(adapters.verifier, verifier_input, source_text, failure="Scheme verifier failed.")
    if _json_fingerprint(verifier_input, "Scheme verifier changed the rule envelope.") != _json_fingerprint(
        envelope, "Scheme compiler returned an invalid envelope.",
    ):
        raise CompilationError(502, "Scheme verifier changed the rule envelope.")
    verification = _verification_result(output)
    compiled_at = datetime.now(UTC).isoformat()
    if verification["status"] == "live":
        # Fail closed: a model draft the verifier passes but the evaluator cannot run is stored
        # quarantined for an officer to revise, never live (and not a 502 at persistence).
        try:
            check_executable(envelope, effective, datetime.fromisoformat(compiled_at).date().isoformat())
        except RuleNotExecutableError as exc:
            verification = _not_executable(verification, exc.reason)
    return {
        "scheme_id": identifier, "name": name, "version": version, "source_text": source_text,
        "source_hash": source_hash, "envelope": envelope, "verification": verification,
        "status": verification["status"], "channel": source.channel,
        "compiled_at": compiled_at, "source_use": source.use,
    }


def _not_executable(verification: dict, reason: str) -> dict:
    """The stored verification of a verified but non-executable draft: the verifier's checks and
    advisories unchanged, verifier_status (its own status, live) beside them, status quarantined.
    A live verifier result has no review reasons, so the one review reason is the server's."""
    result = deepcopy(verification)
    result["verifier_status"] = verification["status"]
    result["status"] = "quarantined"
    result["review_reasons"] = [f"not_executable: {reason}"]
    return result


# ---- officer-authored revisions (maker-checker) ----------------------------------------------
# Keys an officer may send. Identity and provenance keys (version, source_hash,
# fact_schema_version, compiled_with) are stamped by the server, so an envelope fetched from
# GET /schemes/{id} can be edited and posted back as it is; scheme_id, if sent, must match.
_OFFICER_CONTENT_KEYS = frozenset({"rule", "reference_date", "valid_from", "valid_to", "conversions"})


def _officer_envelope(envelope: object, identifier: str) -> dict:
    invalid = "Officer revision envelope is invalid."
    if type(envelope) is not dict or not envelope.keys() <= _ENVELOPE_KEYS or not isinstance(envelope.get("rule"), dict):
        raise CompilationError(422, invalid)
    if "scheme_id" in envelope and envelope["scheme_id"] != identifier:
        raise CompilationError(422, "Officer revision envelope names a different scheme.")
    content = {key: envelope.get(key) for key in _OFFICER_CONTENT_KEYS}
    if content["conversions"] is None:
        content["conversions"] = []
    if not isinstance(content["conversions"], list):
        raise CompilationError(422, invalid)
    for field in ("reference_date", "valid_from", "valid_to"):
        if content[field] is not None:
            try:
                parse_evaluation_date(content[field])
            except (TypeError, ValueError):
                raise CompilationError(422, invalid) from None
    _json_fingerprint(content, invalid)
    return deepcopy(content)


async def prepare_officer_revision(
    database: Database, adapters: CompilationAdapters, *, scheme_id: str, envelope: object, author: str,
    based_on_version: int | None = None, attestations: list | None = None,
) -> dict:
    """Stamp an officer-written rule as the next revision of a stored scheme and verify it.

    The source is the scheme's latest stored text, which must still be approved (compile_now) with
    the same digest. The verifier is the compile verifier (adapters.verifier), inside the same
    effective registry, so its result is exactly as for a compiled rule. With attestations (see
    dishari/attestation.py) the result is stored unchanged beside the attested reasons, and the
    revision is live only if every review reason is attested. Writes nothing.
    """
    latest = await asyncio.to_thread(database.get_scheme, scheme_id)
    if latest is None:
        raise CompilationError(404, "Scheme not found.")
    if based_on_version is not None and (
        await asyncio.to_thread(database.get_scheme, scheme_id, based_on_version)) is None:
        raise CompilationError(404, "Base revision not found.")
    content = _officer_envelope(envelope, scheme_id)

    source_text = latest["source_text"]
    source = await _approved_source(adapters, scheme_id)
    source_hash = f"sha256:{source.normalized_sha256}"
    if (hashlib.sha256(source_text.encode("utf-8")).hexdigest() != source.text_sha256
            or latest["source_hash"] != source_hash):
        raise CompilationError(409, "Stored source no longer matches the approved source.")

    effective = await asyncio.to_thread(database.effective_registry)
    compiled_with = {"author": author, "method": "officer"}
    if based_on_version is not None:
        compiled_with["based_on_version"] = based_on_version
    if attestations:
        try:
            compiled_with["attestations"] = check_attestations(attestations, content["rule"], source_text, author)
        except AttestationError as exc:
            raise CompilationError(422, str(exc)) from None
    stamped = {
        "scheme_id": scheme_id, "version": latest["version"] + 1, "source_hash": source_hash,
        "fact_schema_version": effective["version"], "compiled_with": compiled_with, **content,
    }
    with using_registry(effective):
        verifier_input = deepcopy(stamped)
        output = await _call(adapters.verifier, verifier_input, source_text, failure="Scheme verifier failed.")
        if _json_fingerprint(verifier_input, "Scheme verifier changed the rule envelope.") != _json_fingerprint(
            stamped, "Officer revision envelope is invalid.",
        ):
            raise CompilationError(502, "Scheme verifier changed the rule envelope.")
        verification = _verification_result(output)
        if "attestations" in compiled_with:
            try:
                verification = apply_attestations(stamped, verification, compiled_with["attestations"])
            except AttestationError as exc:
                raise CompilationError(422, str(exc)) from None
    compiled_at = datetime.now(UTC).isoformat()
    if verification["status"] == "live":
        # Verified but not runnable is the officer's input to fix (422), not an upstream failure (502).
        try:
            check_executable(stamped, effective, datetime.fromisoformat(compiled_at).date().isoformat())
        except RuleNotExecutableError as exc:
            raise CompilationError(422, f"Officer revision passed verification but cannot be evaluated: "
                                        f"{exc.reason}") from None
    return {
        "scheme_id": scheme_id, "name": latest["name"], "version": stamped["version"], "source_text": source_text,
        "source_hash": source_hash, "envelope": stamped, "verification": verification,
        "status": verification["status"], "channel": source.channel,
        "compiled_at": compiled_at, "source_use": source.use,
    }
