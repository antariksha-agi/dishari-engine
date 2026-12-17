"""The production factory with real adapters, verifier and SQLite; only the Groq call is faked."""

import json
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from dishari import adapters, api
from dishari.compiler import load_text
from conftest import ADMIN_HEADERS

RULE_FILE = Path(__file__).resolve().parents[1] / "rules" / "FIN-04.json"


@pytest.fixture
def llm_calls(monkeypatch):
    """Replace only the network call; compile_text itself runs for real."""
    recorded = json.loads(RULE_FILE.read_text(encoding="utf-8"))
    calls = []

    def fake_ask_llm(chunk, title):
        calls.append(title)
        return {"reference_date": recorded["reference_date"], "conversions": recorded["conversions"],
                "rule": recorded["rule"]}, {}

    monkeypatch.setattr(adapters, "ask_llm", fake_ask_llm)
    return calls


@pytest.fixture
def client(tmp_path, monkeypatch, llm_calls):
    path = tmp_path / "production.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{quote(path.as_posix(), safe='/:')}")
    with TestClient(api.create_production_app(), headers=ADMIN_HEADERS) as test_client:
        yield test_client


def compile_request(source_text, scheme_id="fin-04"):
    return {"name": "Atal Pension Yojana", "source_text": source_text, "scheme_id": scheme_id}


def test_default_app_still_has_no_compiler():
    assert api.create_app().state.compilation is None


def test_compile_approved_text_then_list(client, llm_calls):
    response = client.post("/compile", json=compile_request(load_text("FIN-04")))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body.keys() == {"envelope", "verification"}
    assert body["envelope"]["scheme_id"] == "fin-04"
    assert body["envelope"]["version"] == 1
    assert body["verification"]["status"] in ("live", "quarantined")
    assert len(llm_calls) == 1

    schemes = client.get("/schemes")
    assert schemes.status_code == 200
    assert [(s["scheme_id"], s["version"]) for s in schemes.json()] == [("fin-04", 1)]


def test_one_changed_character_is_rejected(client, llm_calls):
    text = load_text("FIN-04")
    tampered = text.replace("40 years", "45 years", 1)
    assert len(tampered) == len(text) and tampered != text
    response = client.post("/compile", json=compile_request(tampered))
    assert response.status_code == 409
    assert response.json() == {"error": "Submitted source does not match the approved source."}
    assert llm_calls == []
    assert client.get("/schemes").json() == []


def test_unknown_scheme_is_rejected(client, llm_calls):
    response = client.post("/compile", json=compile_request(load_text("FIN-04"), "does-not-exist"))
    assert response.status_code == 409
    assert response.json() == {"error": "Source is not approved for compilation."}
    assert llm_calls == []


@pytest.fixture
def bare_client(tmp_path, monkeypatch, llm_calls):
    """The production app with no default headers: no admin or officer key on any request."""
    path = tmp_path / "bare.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{quote(path.as_posix(), safe='/:')}")
    with TestClient(api.create_production_app()) as test_client:
        yield test_client


def test_root_is_public_and_fixed(bare_client):
    response = bare_client.get("/")
    assert response.status_code == 200
    assert response.json() == {"service": "dishari", "status": "ok", "health": "/health"}


def test_unknown_route_is_still_404(bare_client):
    response = bare_client.get("/nonexistent")
    assert (response.status_code, response.json()) == (404, {"error": "Route not found."})
