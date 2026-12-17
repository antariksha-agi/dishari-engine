"""Public-internet hardening: an admin key on officer and compile actions, and request body limits."""

import logging
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from conftest import ADMIN_HEADERS, OFFICER_KEYS, TEST_ADMIN_KEY, officer_headers
from dishari import api, db
from test_api_integration import (  # Synthetic fake compiler, verifier and source index; no network.
    BASE_FACTS, DATE, NAME, SCHEME, SOURCE, TEST_SALT, compile_approved, synthetic_adapters,
)

WRONG_KEY = "wrong-admin-key-private-marker"
UNAUTHORIZED = {"error": "Admin key is missing or invalid."}
DISABLED = {"error": "Admin actions are disabled."}
REVIEW_DISABLED = {"error": "Officer review is disabled."}
OFFICER = "Officer A. Sen"
COMPILE = {"name": NAME, "source_text": SOURCE, "scheme_id": SCHEME}
ADMIN_CALLS = [
    ("/compile", COMPILE),
    (f"/schemes/{SCHEME}/1/approve", {"reviewer": "Officer A. Sen"}),
    (f"/schemes/{SCHEME}/1/reject", {"reviewer": "Officer A. Sen", "reason": "Wrong limit."}),
]
EVALUATE = {"scheme_id": SCHEME, "facts": {**BASE_FACTS, "annual_family_income": 200000}, "evaluation_date": DATE}


@pytest.fixture
def database(tmp_path):
    path = (tmp_path / "security.sqlite3").as_posix()
    return db.Database(f"sqlite:///{quote(path, safe='/:')}", facts_salt=TEST_SALT)


@pytest.fixture
def client(database):
    """No default headers: each request states whether it carries a key."""
    with TestClient(api.create_app(database=database, compilation=synthetic_adapters())) as test_client:
        yield test_client


def assert_no_key_in(response):
    exposed = response.text + "".join(f"{name}:{value}" for name, value in response.headers.items())
    assert TEST_ADMIN_KEY not in exposed
    assert WRONG_KEY not in exposed
    assert not any(key in exposed for key in OFFICER_KEYS.values())


# --- admin key ---------------------------------------------------------------------------------

@pytest.mark.parametrize(("path", "body"), ADMIN_CALLS)
@pytest.mark.parametrize("headers", [{}, {"X-Admin-Key": WRONG_KEY}, {"X-Admin-Key": ""},
                                     {"X-Admin-Key": TEST_ADMIN_KEY + "x"}, {"X-Admin-Key": TEST_ADMIN_KEY[:-1]}])
def test_missing_or_wrong_key_is_401_with_one_message(client, database, path, body, headers):
    response = client.post(path, json=body, headers=headers)
    assert (response.status_code, response.json()) == (401, UNAUTHORIZED)
    assert_no_key_in(response)
    assert database.list_schemes() == []


@pytest.mark.parametrize(("path", "body"), ADMIN_CALLS)
def test_key_is_checked_before_the_body(client, path, body):
    """An unauthenticated caller learns nothing from validation errors."""
    response = client.post(path, json={"unexpected": True}, headers={"X-Admin-Key": WRONG_KEY})
    assert (response.status_code, response.json()) == (401, UNAUTHORIZED)


def _unset(monkeypatch, name, configured):
    if configured is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, configured)


@pytest.mark.parametrize("configured", [None, "", "   "])
def test_no_configured_key_disables_admin_actions(client, database, monkeypatch, configured):
    """Neither the admin key nor any officer key configured: non-review admin routes are 503."""
    _unset(monkeypatch, "DISHARI_ADMIN_KEY", configured)
    _unset(monkeypatch, "DISHARI_OFFICER_KEYS", configured)
    for headers in ({}, ADMIN_HEADERS, officer_headers(OFFICER), {"X-Admin-Key": configured or ""}):
        response = client.post("/compile", json=COMPILE, headers=headers)
        assert (response.status_code, response.json()) == (503, DISABLED)
        assert_no_key_in(response)
    assert database.list_schemes() == []


@pytest.mark.parametrize("configured", [None, "", "   ", "not json", "[]", "{}", '{"Officer A. Sen": ""}',
                                        '{"Officer A. Sen": "k", "Officer R. Das": "k"}',
                                        '{"Officer A. Sen": 7}'])
@pytest.mark.parametrize(("path", "body"), ADMIN_CALLS[1:])
def test_unset_or_invalid_officer_keys_disable_review_routes(client, database, monkeypatch, configured, path, body):
    """Fail closed: review routes need a valid DISHARI_OFFICER_KEYS, whatever key is sent."""
    _unset(monkeypatch, "DISHARI_OFFICER_KEYS", configured)
    for headers in ({}, ADMIN_HEADERS, officer_headers(OFFICER), {"X-Admin-Key": "k"}):
        response = client.post(path, json=body, headers=headers)
        assert (response.status_code, response.json()) == (503, REVIEW_DISABLED)
        assert_no_key_in(response)
    assert client.post("/compile", json=COMPILE, headers=ADMIN_HEADERS).status_code == 200  # admin key still works


def test_an_officer_key_equal_to_the_admin_key_is_ambiguous_and_disables_review(client, monkeypatch):
    monkeypatch.setenv("DISHARI_OFFICER_KEYS", f'{{"Officer A. Sen": "{TEST_ADMIN_KEY}"}}')
    response = client.post(f"/schemes/{SCHEME}/1/approve", json={}, headers=ADMIN_HEADERS)
    assert (response.status_code, response.json()) == (503, REVIEW_DISABLED)


def test_production_factory_without_key_fails_closed(tmp_path, monkeypatch):
    monkeypatch.delenv("DISHARI_ADMIN_KEY")
    monkeypatch.delenv("DISHARI_OFFICER_KEYS")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{quote((tmp_path / 'p.sqlite3').as_posix(), safe='/:')}")
    with TestClient(api.create_production_app()) as client:
        response = client.post("/compile", json=COMPILE, headers=ADMIN_HEADERS)
        assert (response.status_code, response.json()) == (503, DISABLED)
        assert client.get("/health").json() == {"ok": True}


def test_right_key_compiles_approves_and_rejects(client):
    compiled = compile_approved(client)  # sends ADMIN_HEADERS for /compile and /approve
    assert compiled.json()["envelope"]["version"] == 1
    assert client.get(f"/schemes/{SCHEME}").json()["review_state"] == "approved"
    assert client.post("/evaluate", json=EVALUATE).json()["verdict"] == "eligible"

    assert client.post("/compile", json=COMPILE, headers=ADMIN_HEADERS).status_code == 200
    rejected = client.post(f"/schemes/{SCHEME}/2/reject", headers=officer_headers(OFFICER),
                           json={"reason": "Wrong limit."})
    assert rejected.json()["reviewer"] == OFFICER
    assert (rejected.status_code, rejected.json()["decision"]) == (200, "rejected")
    for response in (compiled, rejected):
        assert_no_key_in(response)


def test_read_only_and_analysis_routes_need_no_key(client):
    compile_approved(client)
    rows = [{"id": "a1", "facts": EVALUATE["facts"]}]
    ref = {"scheme_id": SCHEME, "version": 1}
    calls = [
        client.get("/health"),
        client.get("/registry"),
        client.get("/schemes"),
        client.get(f"/schemes/{SCHEME}"),
        client.get("/review/queue"),
        client.post("/evaluate", json=EVALUATE),
        client.post("/path-to-eligible", json=EVALUATE),
        client.post("/compare", json={"scheme_a": ref, "scheme_b": ref, "rows": rows, "evaluation_date": DATE}),
        client.post("/batch", params={"scheme_a": SCHEME, "version_a": 1, "evaluation_date": DATE},
                    content="account_id,state_of_residence\na1,WB\n", headers={"Content-Type": "text/csv"}),
        client.get("/proof/verify"),
        client.get("/proof/head"),
    ]
    assert [response.status_code for response in calls] == [200] * len(calls), [r.text for r in calls]


def test_read_only_routes_work_with_no_key_configured(client, monkeypatch):
    compile_approved(client)
    monkeypatch.delenv("DISHARI_ADMIN_KEY")
    monkeypatch.delenv("DISHARI_OFFICER_KEYS")
    assert client.get("/schemes").status_code == 200
    assert client.post("/evaluate", json=EVALUATE).json()["verdict"] == "eligible"


def test_key_is_never_logged_or_published(client, caplog):
    caplog.set_level(logging.DEBUG)
    client.post("/compile", json=COMPILE, headers={"X-Admin-Key": WRONG_KEY})
    client.post("/compile", json=COMPILE, headers=ADMIN_HEADERS)
    client.post(f"/schemes/{SCHEME}/1/approve", json={}, headers=officer_headers(OFFICER))
    client.post(f"/schemes/{SCHEME}/1/approve", json={}, headers=ADMIN_HEADERS)
    assert TEST_ADMIN_KEY not in caplog.text and WRONG_KEY not in caplog.text
    assert not any(key in caplog.text for key in OFFICER_KEYS.values())
    openapi = client.get("/openapi.json")
    assert_no_key_in(openapi)
    assert openapi.json()["components"]["securitySchemes"]["AdminKey"] == {
        "type": "apiKey", "in": "header", "name": "X-Admin-Key",
        "description": "The admin key or an officer's own key (DISHARI_OFFICER_KEYS). Authoring, approving and "
                       "rejecting scheme revisions need an officer key. Read-only and analysis routes need no key.",
    }


def test_cors_lets_a_browser_send_the_admin_key(database, monkeypatch):
    monkeypatch.setenv("ALLOWED_ORIGINS", "https://officer.example")
    with TestClient(api.create_app(database=database, compilation=synthetic_adapters())) as client:
        response = client.options("/compile", headers={
            "Origin": "https://officer.example", "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-admin-key"})
    assert response.status_code == 200
    assert "x-admin-key" in response.headers["access-control-allow-headers"].lower()


# --- body size -----------------------------------------------------------------------------------

OVER_LIMIT = b"x" * (1_100_000)  # 1.1 MB, past the 1 MiB default


def test_large_declared_body_is_413_on_evaluate(client):
    response = client.post("/evaluate", content=OVER_LIMIT, headers={"Content-Type": "application/json"})
    assert (response.status_code, response.json()) == (413, {"error": "Request body is larger than 1,048,576 bytes."})


def test_large_streamed_body_without_content_length_is_413(client):
    def chunks():
        for start in range(0, len(OVER_LIMIT), 64 * 1024):
            yield OVER_LIMIT[start:start + 64 * 1024]

    response = client.post("/evaluate", content=chunks(), headers={"Content-Type": "application/json"})
    assert "content-length" not in {name.lower() for name in response.request.headers}
    assert (response.status_code, response.json()) == (413, {"error": "Request body is larger than 1,048,576 bytes."})


def test_413_carries_cors_headers_for_an_allowed_origin(database, monkeypatch):
    monkeypatch.setenv("ALLOWED_ORIGINS", "https://officer.example")
    with TestClient(api.create_app(database=database)) as client:
        response = client.post("/evaluate", content=OVER_LIMIT, headers={
            "Content-Type": "application/json", "Origin": "https://officer.example"})
    assert response.status_code == 413
    assert response.headers["access-control-allow-origin"] == "https://officer.example"


def test_body_limit_applies_before_the_admin_key_and_to_every_route(client):
    for path in ("/compile", f"/schemes/{SCHEME}/1/approve", "/compare", "/path-to-eligible", "/no-such-route"):
        response = client.post(path, content=OVER_LIMIT, headers={"Content-Type": "application/json"})
        assert response.status_code == 413, path


def test_body_at_the_limit_is_read_normally(client):
    compile_approved(client)
    body = ('{"scheme_id": "%s", "facts": {"state_of_residence": "WB", "social_category": "SC", '
            '"annual_family_income": 200000}, "evaluation_date": "%s"}' % (SCHEME, DATE))
    padded = body + " " * (api.MAX_BODY_BYTES - len(body))  # JSON allows trailing whitespace
    response = client.post("/evaluate", content=padded, headers={"Content-Type": "application/json"})
    assert (response.status_code, response.json()["verdict"]) == (200, "eligible")


def test_batch_keeps_its_5_mb_cap(client):
    compile_approved(client)
    # 10,000 accounts (the row cap) with long account IDs: a valid book just under 5 MiB.
    pad = "x" * 500
    book = "account_id,state_of_residence\n" + "".join(f"a{i:05d}{pad},WB\n" for i in range(10_000))
    assert api.MAX_BODY_BYTES < len(book.encode()) <= api.MAX_BOOK_BYTES
    params = {"scheme_a": SCHEME, "version_a": 1, "evaluation_date": DATE}
    response = client.post("/batch", params=params, content=book, headers={"Content-Type": "text/csv"})
    assert response.status_code == 200, response.text
    assert response.json()["summary"]["total"] == 10_000

    too_large = client.post("/batch", params=params, content=book + "y" * api.MAX_BOOK_BYTES,
                            headers={"Content-Type": "text/csv"})
    assert (too_large.status_code, too_large.json()) == (413, {"error": "Book is larger than 5,242,880 bytes."})


# --- fresh disk ----------------------------------------------------------------------------------

def test_startup_creates_tables_on_a_fresh_disk(tmp_path, monkeypatch):
    """Render mounts an empty disk: the first boot must create the schema, the next must keep data."""
    path = tmp_path / "fresh" / "dishari.db"
    path.parent.mkdir()
    assert not path.exists()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{quote(path.as_posix(), safe='/:')}")
    monkeypatch.setenv("FACTS_SALT", TEST_SALT)
    with TestClient(api.create_app(compilation=synthetic_adapters())) as client:
        assert client.get("/schemes").json() == []
        compile_approved(client)
    assert path.exists()
    with TestClient(api.create_app(compilation=synthetic_adapters())) as restarted:
        assert restarted.get(f"/schemes/{SCHEME}").json()["review_state"] == "approved"
