import hashlib

import pytest

from dishari import adapters
from dishari.adapters import compile_text, lookup_source
from dishari.compilation import _ENVELOPE_KEYS, _compile_envelope
from dishari.compiler import WHOLE_DOC_LIMIT, CompileError, collapse_ws, load_index_row, load_text
from dishari.registry import load as load_registry

AGE_SENTENCE = "The minimum age of joining APY is 18 years and maximum age is 40 years."
FAKE_REPLY = {
    "reference_date": None,
    "conversions": [],
    "rule": {"field": "age", "op": "between", "value": [18, 40], "source": AGE_SENTENCE},
}


def _hex(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_fin_04_is_compile_now():
    source = lookup_source("fin-04")
    assert source is not None
    assert source.scheme_id == "fin-04"
    assert source.use == "compile_now"
    assert source.channel == "official_page"


def test_text_sha256_is_hash_of_raw_text():
    assert lookup_source("fin-04").text_sha256 == _hex(load_text("FIN-04"))


def test_normalized_sha256_is_hash_of_collapsed_text():
    assert lookup_source("fin-04").normalized_sha256 == _hex(collapse_ws(load_text("FIN-04")))


def test_hashes_are_bare_hex_not_the_pdf_hash():
    source = lookup_source("fin-04")
    for digest in (source.text_sha256, source.normalized_sha256):
        assert len(digest) == 64 and digest == digest.lower() and not digest.startswith("sha256:")
    assert source.text_sha256 != load_index_row("FIN-04")["sha256"]


def test_unknown_id_is_none():
    assert lookup_source("does-not-exist") is None


def test_uppercase_id_is_none():
    assert lookup_source("FIN-04") is None


def test_shared_text_file_rows_resolve():
    source = lookup_source("wel-07")
    assert source is not None
    assert source.scheme_id == "wel-07"
    assert source.text_sha256 == _hex(load_text("WEL-06"))


@pytest.fixture
def fake_llm(monkeypatch):
    """Replace the name adapters looks up, so Groq is never called."""
    calls = []

    def fake_ask_llm(chunk, title):
        calls.append((chunk, title))
        return dict(FAKE_REPLY), {"calls": 0}

    monkeypatch.setattr(adapters, "ask_llm", fake_ask_llm)
    return calls


def test_compile_text_envelope_shape(fake_llm):
    text = load_text("FIN-04")
    envelope = compile_text(text, "fin-04")
    assert envelope.keys() == _ENVELOPE_KEYS
    assert envelope["scheme_id"] == "fin-04"
    assert envelope["fact_schema_version"] == load_registry()["version"]
    assert envelope["source_hash"] == "sha256:" + _hex(collapse_ws(text))
    assert envelope["rule"] == FAKE_REPLY["rule"]
    assert AGE_SENTENCE in text
    assert fake_llm == [(text, load_index_row("FIN-04")["title"])]  # short doc goes whole


def test_compile_text_passes_compile_envelope(fake_llm):
    text = load_text("FIN-04")
    source_hash = "sha256:" + lookup_source("fin-04").normalized_sha256
    registry_version = load_registry()["version"]
    envelope = compile_text(text, "fin-04")
    accepted = _compile_envelope(envelope, "fin-04", 1, source_hash, registry_version)
    assert accepted["scheme_id"] == "fin-04"
    assert accepted["version"] == 1


def test_compile_text_without_eligibility_raises(fake_llm):
    text = "The weather was mild and the river ran quietly past the town.\n\n" * 400
    assert len(text) >= WHOLE_DOC_LIMIT  # short docs are sent whole and never return None
    with pytest.raises(CompileError):
        compile_text(text, "fin-04")
    assert fake_llm == []
