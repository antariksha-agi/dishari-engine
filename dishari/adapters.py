"""Trusted adapters that plug the offline pipeline into CompilationAdapters."""

import hashlib

from .compilation import ApprovedSource
from .compiler import collapse_ws, load_index_row, load_text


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
        text = load_text(source_id)
    except (FileNotFoundError, UnicodeDecodeError):
        return None
    return ApprovedSource(
        scheme_id=scheme_id,
        use=row["use"],
        channel=row["url_kind"],
        text_sha256=_sha256_hex(text),
        normalized_sha256=_sha256_hex(collapse_ws(text)),
    )
