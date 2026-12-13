import hashlib

from dishari.adapters import lookup_source
from dishari.compiler import collapse_ws, load_index_row, load_text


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
