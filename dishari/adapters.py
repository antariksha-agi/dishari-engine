"""Trusted adapters that plug the offline pipeline into CompilationAdapters."""

import hashlib

from .compilation import ApprovedSource
from .compiler import (
    CompileError, ask_llm, build_envelope, collapse_ws, find_eligibility, load_index_row, load_text, text_id,
)
from .registry import load as load_registry


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def lookup_source(scheme_id: str) -> ApprovedSource | None:
    """Return approval metadata for a lowercase source_id such as "fin-04", or None.

    The CSV "sha256" column hashes the downloaded PDF, not the text, so it is never used here.
    """
    if not isinstance(scheme_id, str) or not scheme_id or scheme_id != scheme_id.lower():
        return None
    source_id = scheme_id.upper()
    try:
        row = load_index_row(source_id)
    except KeyError:
        return None
    try:
        text = load_text(text_id(row))  # WEL-07..09 share WEL-06.txt
    except (FileNotFoundError, UnicodeDecodeError):
        return None
    return ApprovedSource(
        scheme_id=scheme_id,
        use=row["use"],
        channel=row["url_kind"],
        text_sha256=_sha256_hex(text),
        normalized_sha256=_sha256_hex(collapse_ws(text)),
    )


def compile_text(source_text: str, scheme_id: str) -> dict:
    """Compile already-approved text into an envelope that _compile_envelope accepts.

    Blocking (calls Groq); prepare_compilation runs it in a worker thread.
    """
    row = load_index_row(scheme_id.upper())
    chunk = find_eligibility(source_text)
    if chunk is None:
        raise CompileError("no eligibility section found")
    parsed, _usage = ask_llm(chunk, row["title"])
    envelope = build_envelope(row, source_text, parsed)
    envelope["scheme_id"] = scheme_id  # build_envelope uses scheme_key ("apy"); the API keys on source_id
    envelope["fact_schema_version"] = load_registry()["version"]  # build_envelope hardcodes "3"
    return envelope
