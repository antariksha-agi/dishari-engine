import json
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dishari import api, registry
from conftest import ADMIN_HEADERS


SCHEME = "wb-post-matric-sc"
REGISTRY = Path(__file__).resolve().parents[1] / "contracts" / "registry.json"
FRONTEND = "http://localhost:5173"
OTHER_ORIGIN = "http://localhost:5174"
COMPILE_BODY = {"name": "Example scheme", "source_text": "Example source text."}
EVALUATE_BODY = {"scheme_id": SCHEME, "facts": {"bpl": False}, "evaluation_date": "2026-11-29"}
SENSITIVE = "private-test-marker"


@pytest.fixture
def client(monkeypatch):
    for variable in ("ALLOWED_ORIGINS", "DATABASE_URL", "FACTS_SALT", "GROQ_API_KEY"):
        monkeypatch.delenv(variable, raising=False)
    with TestClient(api.create_app(), headers=ADMIN_HEADERS) as test_client:
        yield test_client


def test_health_without_service_configuration(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_registry_serves_complete_contract_independently_of_cwd(client, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    response = client.get("/registry")
    assert response.status_code == 200
    registry = response.json()
    assert registry == json.loads(REGISTRY.read_text(encoding="utf-8"))
    assert registry["version"] == "3"
    assert len(registry["fields"]) == 48
    assert len(registry["documents"]) == 5
    assert set(registry["document_fields"]) == {"holds", "issued_on"}
    assert registry["fields"]["age"]["derived_from"] == "dob"
    assert registry["fields"]["age"]["applicant_supplied"] is False


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        (None, "Fact registry file is missing."),
        (b'{"broken":', "Fact registry file is invalid."),
        (b"[]", "Fact registry file is invalid."),
        (b"{}", "Fact registry file is invalid."),
        (b"\xff", "Fact registry file is invalid."),
        (
            b'{"version":"1","fields":{},"documents":[],"document_fields":{},"number":NaN}',
            "Fact registry file is invalid.",
        ),
    ],
)
def test_registry_failures_are_controlled(client, monkeypatch, tmp_path, contents, message):
    registry_path = tmp_path / "private-registry.json"
    monkeypatch.setattr(registry, "_REGISTRY_PATH", registry_path)
    if contents is not None:
        registry_path.write_bytes(contents)
    response = client.get("/registry")
    assert response.status_code == 500
    assert response.json() == {"error": message}
    assert client.get("/health").json() == {"ok": True}


@pytest.mark.parametrize(
    ("method", "path", "body", "error"),
    [
        ("POST", "/compile", COMPILE_BODY, "Compilation dependencies are unavailable."),
        (
            "POST", "/compile", {**COMPILE_BODY, "scheme_id": SCHEME},
            "Compilation dependencies are unavailable.",
        ),
        (
            "POST", "/compile", {**COMPILE_BODY, "scheme_id": None},
            "Compilation dependencies are unavailable.",
        ),
        ("GET", "/schemes", None, "Database is unavailable."),
        ("GET", f"/schemes/{SCHEME}", None, "Database is unavailable."),
        (
            "POST", "/evaluate", EVALUATE_BODY,
            "Database is unavailable.",
        ),
        (
            "POST", "/evaluate", {**EVALUATE_BODY, "facts": {}},
            "Database is unavailable.",
        ),
    ],
)
def test_unconfigured_routes_fail_closed_with_shared_error(client, method, path, body, error):
    options = {} if body is None else {"json": body}
    response = client.request(method, path, **options)
    assert response.status_code == 503
    assert response.json() == {"error": error}


@pytest.mark.parametrize(
    ("path", "body", "field"),
    [
        ("/compile", COMPILE_BODY, "name"),
        ("/compile", COMPILE_BODY, "source_text"),
        ("/evaluate", EVALUATE_BODY, "scheme_id"),
        ("/evaluate", EVALUATE_BODY, "facts"),
        ("/evaluate", EVALUATE_BODY, "evaluation_date"),
    ],
)
def test_required_fields(client, path, body, field):
    response = client.post(path, json={key: value for key, value in body.items() if key != field})
    assert response.status_code == 422
    assert response.json() == {"error": f"{field} is required."}


@pytest.mark.parametrize(
    ("path", "body", "field", "value"),
    [
        ("/compile", COMPILE_BODY, "name", {SENSITIVE: True}),
        ("/compile", COMPILE_BODY, "source_text", 12),
        ("/compile", COMPILE_BODY, "scheme_id", True),
        ("/evaluate", EVALUATE_BODY, "scheme_id", 12),
        ("/evaluate", EVALUATE_BODY, "facts", [SENSITIVE]),
        ("/evaluate", EVALUATE_BODY, "facts", [["bpl", False]]),
        ("/evaluate", EVALUATE_BODY, "facts", SENSITIVE),
        ("/evaluate", EVALUATE_BODY, "facts", None),
        ("/evaluate", EVALUATE_BODY, "evaluation_date", SENSITIVE),
        ("/evaluate", EVALUATE_BODY, "evaluation_date", "2026-02-29"),
        ("/evaluate", EVALUATE_BODY, "evaluation_date", "2026-2-09"),
        ("/evaluate", EVALUATE_BODY, "evaluation_date", "2026-01-01T00:00:00Z"),
        ("/evaluate", EVALUATE_BODY, "evaluation_date", "20260101"),
        ("/evaluate", EVALUATE_BODY, "evaluation_date", 1780000000),
    ],
)
def test_invalid_field_values_are_not_echoed(client, path, body, field, value, caplog):
    response = client.post(path, json={**body, field: value})
    assert response.status_code == 422
    assert set(response.json()) == {"error"}
    assert field in response.json()["error"]
    assert SENSITIVE not in response.text
    assert SENSITIVE not in caplog.text


def test_applicant_fact_values_are_preserved():
    facts = {"bpl": False, "annual_family_income": 0, "case_note": "000", "age": None}
    request = api.EvaluateRequest.model_validate({
        **EVALUATE_BODY, "facts": facts, "evaluation_date": "2028-02-29",
    })
    assert request.facts == facts
    assert type(request.facts["bpl"]) is bool
    assert type(request.facts["annual_family_income"]) is int
    assert request.evaluation_date == date(2028, 2, 29)


@pytest.mark.parametrize(
    "body",
    [None, b"[]", b'"private-test-marker"', b'{"facts":"private-test-marker"', b'{"facts":"\xff"}'],
)
def test_malformed_request_bodies(client, body):
    response = client.post("/evaluate", content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    assert response.json() == {"error": "Request body must be a valid JSON object."}


def test_route_and_method_errors(client):
    missing = client.get("/unknown")
    assert (missing.status_code, missing.json()) == (404, {"error": "Route not found."})
    unsupported = client.post("/health")
    assert (unsupported.status_code, unsupported.json()) == (
        405, {"error": "HTTP method not allowed."},
    )
    assert "GET" in unsupported.headers["allow"]


def test_unexpected_error_is_sanitized_in_response_and_log(monkeypatch, caplog):
    monkeypatch.setenv("ALLOWED_ORIGINS", FRONTEND)
    app = api.create_app()

    @app.get("/test-error")
    def fail():
        raise RuntimeError(SENSITIVE)

    with TestClient(app) as client:
        response = client.get("/test-error", headers={"Origin": FRONTEND})
    assert response.status_code == 500
    assert response.json() == {"error": "An unexpected server error occurred."}
    assert response.headers["access-control-allow-origin"] == FRONTEND
    assert SENSITIVE not in caplog.text


def test_no_origin_is_allowed_by_default(client):
    response = client.get("/health", headers={"Origin": FRONTEND})
    assert "access-control-allow-origin" not in response.headers


def test_cors_allows_only_configured_origins(monkeypatch):
    second = "http://127.0.0.1:5173"
    monkeypatch.setenv("ALLOWED_ORIGINS", f" {FRONTEND}, {second}, *, https://*.example.test ")
    with TestClient(api.create_app()) as client:
        for origin in (FRONTEND, second):
            response = client.get("/registry", headers={"Origin": origin})
            assert response.headers["access-control-allow-origin"] == origin
        for origin in (OTHER_ORIGIN, "https://foo.example.test", "*"):
            response = client.get("/registry", headers={"Origin": origin})
            assert "access-control-allow-origin" not in response.headers


def test_cors_preflights(monkeypatch):
    monkeypatch.setenv("ALLOWED_ORIGINS", FRONTEND)
    headers = {
        "Origin": FRONTEND,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type",
    }
    with TestClient(api.create_app()) as client:
        allowed = client.options("/evaluate", headers=headers)
        assert allowed.status_code == 200
        assert allowed.headers["access-control-allow-origin"] == FRONTEND
        assert "POST" in allowed.headers["access-control-allow-methods"]
        assert "access-control-allow-credentials" not in allowed.headers
        denied = client.options("/evaluate", headers={**headers, "Origin": OTHER_ORIGIN})
    assert denied.status_code == 400
    assert denied.json() == {"error": "CORS preflight request is not allowed."}
    assert "access-control-allow-origin" not in denied.headers


def test_swagger_and_openapi_match_the_endpoint_contract(client):
    swagger = client.get("/docs")
    assert swagger.status_code == 200
    assert "Swagger UI" in swagger.text
    assert "/openapi.json" in swagger.text

    response = client.get("/openapi.json")
    assert response.status_code == 200
    definition = response.json()
    assert definition["info"]["title"] == "Dishari API"
    paths = definition["paths"]
    methods = {
        "/": "get",
        "/health": "get",
        "/registry": "get",
        "/compile": "post",
        "/schemes": "get",
        "/schemes/{scheme_id}": "get",
        "/schemes/{scheme_id}/{version}": "get",
        "/schemes/{scheme_id}/revisions": "post",
        "/evaluate": "post",
        "/path-to-eligible": "post",
        "/review/queue": "get",
        "/schemes/{scheme_id}/{version}/approve": "post",
        "/schemes/{scheme_id}/{version}/reject": "post",
        "/compare": "post",
        "/compare/cross-issuer": "post",
        "/batch": "post",
        "/proof/verify": "get",
        "/proof/head": "get",
        "/evaluations/{evaluation_id}/replay": "post",
    }
    mapping_methods = {"/mappings": ["get", "post"], "/mappings/suggest": ["post"], "/mappings/{name}": ["get"],
                       "/mappings/{name}/readiness": ["get"], "/readiness": ["post"],
                       "/registry/proposals": ["get", "post"], "/registry/proposals/{seq}/approve": ["post"],
                       "/registry/proposals/{seq}/reject": ["post"]}
    dmn_path = "/schemes/{scheme_id}/{version}/dmn"
    assert {path: list(operations) for path, operations in paths.items()} == {
        **{path: [method] for path, method in methods.items()}, **mapping_methods, dmn_path: ["get"],
    }
    dmn = paths[dmn_path]["get"]["responses"]
    assert "application/xml" in dmn["200"]["content"]
    assert {"404", "409", "422", "503"} <= set(dmn)
    assert dmn["422"]["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/DmnRefusal"}
    model_ref = {"$ref": "#/components/schemas/ErrorResponse"}

    for path, method in methods.items():
        operation = paths[path][method]
        statuses = operation["responses"]
        assert statuses["500"]["content"]["application/json"]["schema"] == model_ref
        assert "200" in statuses
        if path not in {"/", "/health", "/registry"}:
            assert statuses["503"]["content"]["application/json"]["schema"] == model_ref
        if method == "post" or path == "/schemes/{scheme_id}":
            assert statuses["422"]["content"]["application/json"]["schema"] == model_ref

    schemas = definition["components"]["schemas"]
    for path, request_model in (
        ("/compile", "CompileRequest"), ("/evaluate", "EvaluateRequest"), ("/compare", "CompareRequest"),
        ("/compare/cross-issuer", "CrossIssuerRequest"),
    ):
        body = paths[path]["post"]["requestBody"]["content"]["application/json"]
        assert body["schema"] == {"$ref": f"#/components/schemas/{request_model}"}
        assert schemas[request_model]["examples"]
    batch = paths["/batch"]["post"]
    assert batch["requestBody"]["content"]["text/csv"]["schema"] == {"type": "string"}
    assert {(p["name"], p["required"]) for p in batch["parameters"]} == {
        ("scheme_a", True), ("version_a", True), ("evaluation_date", True),
        ("scheme_b", False), ("version_b", False), ("format", False), ("mapping", False)}
    save_mapping = paths["/mappings"]["post"]
    assert {"201", "401", "409", "422", "503"} <= set(save_mapping["responses"])
    suggest = paths["/mappings/suggest"]["post"]
    assert suggest["requestBody"]["content"]["text/csv"]["schema"] == {"type": "string"}
    assert {"200", "413", "415", "422", "503"} <= set(suggest["responses"])
    assert {"200", "404", "503"} <= set(paths["/mappings/{name}"]["get"]["responses"])
    assert set(schemas["CompileRequest"]["required"]) == {"name", "source_text"}
    assert set(schemas["EvaluateRequest"]["required"]) == {"scheme_id", "facts", "evaluation_date"}
    assert schemas["EvaluateRequest"]["properties"]["facts"]["type"] == "object"
    assert schemas["EvaluateRequest"]["properties"]["evaluation_date"]["format"] == "date"
    (parameter,) = paths["/schemes/{scheme_id}"]["get"]["parameters"]
    assert (parameter["name"], parameter["in"], parameter["required"]) == ("scheme_id", "path", True)


@pytest.fixture
def development_client():
    with TestClient(api.create_development_app()) as test_client:
        yield test_client


@pytest.mark.parametrize(
    ("facts", "verdict"),
    [
        (
            {
                "state_of_residence": "WB", "social_category": "SC",
                "annual_family_income": 300000, "parent_occupation": "agriculture",
            },
            "eligible",
        ),
        ({"state_of_residence": "WB", "social_category": "OBC"}, "not_eligible"),
        ({"state_of_residence": "WB", "social_category": "SC"}, "insufficient_data"),
    ],
)
def test_development_evaluation_returns_the_shared_example(
    development_client, monkeypatch, tmp_path, caplog, facts, verdict
):
    monkeypatch.chdir(tmp_path)
    unused_dob = "1994-07-21"
    response = development_client.post("/evaluate", json={
        **EVALUATE_BODY, "facts": {**facts, "dob": unused_dob},
    })
    expected = REGISTRY.parent / "examples" / f"{SCHEME}.{verdict}.json"
    assert response.status_code == 200
    assert response.json() == json.loads(expected.read_text(encoding="utf-8"))
    assert unused_dob not in response.text
    assert unused_dob not in caplog.text
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("state_of_residence", SENSITIVE),
        ("social_category", "UNKNOWN"),
        ("annual_family_income", True),
        ("annual_family_income", "200000"),
        ("annual_family_income", 200000.0),
        ("parent_occupation", None),
    ],
)
def test_development_rejects_invalid_present_facts(development_client, caplog, field, value):
    response = development_client.post("/evaluate", json={
        **EVALUATE_BODY, "facts": {field: value},
    })
    assert (response.status_code, response.json()) == (
        422, {"error": f"Invalid applicant fact: {field}."},
    )
    assert SENSITIVE not in caplog.text


def test_development_rejects_unknown_scheme_and_keeps_scheme_routes_stubbed(development_client):
    response = development_client.post("/evaluate", json={**EVALUATE_BODY, "scheme_id": SENSITIVE})
    assert (response.status_code, response.json()) == (404, {"error": "Development scheme not found."})
    assert development_client.get("/schemes").status_code == 501
    assert development_client.get(f"/schemes/{SCHEME}").status_code == 501


def test_default_app_never_reads_the_unverified_fixture(monkeypatch):
    class ForbiddenFixture:
        def read_text(self, **kwargs):
            pytest.fail("Default app attempted to load the development rule.")

    monkeypatch.setattr(api, "DEVELOPMENT_ENVELOPE_PATH", ForbiddenFixture())
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with TestClient(api.app) as default_client:
        response = default_client.post("/evaluate", json=EVALUATE_BODY)
    assert (response.status_code, response.json()) == (
        503, {"error": "Database is unavailable."},
    )


@pytest.mark.parametrize(
    ("content", "error"),
    [
        (None, "Development rule fixture is unavailable or invalid."),
        ("{malformed", "Development rule fixture is unavailable or invalid."),
        (
            json.dumps({"scheme_id": SCHEME, "rule": {
                "needs_human_review": SENSITIVE, "source": "Source",
            }}),
            "Development rule is unsupported.",
        ),
    ],
)
def test_development_fixture_failures_are_controlled(
    development_client, monkeypatch, tmp_path, caplog, content, error
):
    fixture_path = tmp_path / "private-rule.json"
    if content is not None:
        fixture_path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(api, "DEVELOPMENT_ENVELOPE_PATH", fixture_path)
    response = development_client.post("/evaluate", json=EVALUATE_BODY)
    assert (response.status_code, response.json()) == (500, {"error": error})
    assert SENSITIVE not in caplog.text
    assert fixture_path.name not in caplog.text


def test_development_openapi_describes_actual_responses_and_examples(development_client):
    schema = development_client.get("/openapi.json").json()
    operation = schema["paths"]["/evaluate"]["post"]
    assert "Development only" in operation["description"]
    assert "unverified" in operation["description"]
    assert set(operation["responses"]) == {"200", "404", "422", "500"}
    for code in ("404", "422", "500"):
        assert operation["responses"][code]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/ErrorResponse",
        }
    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/EvaluationResponse",
    }
    examples = operation["requestBody"]["content"]["application/json"]["examples"]
    assert set(examples) == {"eligible", "not_eligible", "insufficient_data"}
    verdict = schema["components"]["schemas"]["EvaluationResponse"]["properties"]["verdict"]
    assert set(verdict["enum"]) == set(examples)
    for name, example in examples.items():
        response = development_client.post("/evaluate", json=example["value"])
        assert response.status_code == 200
        assert response.json()["verdict"] == name


def test_development_rejects_unregistered_and_derived_applicant_fields(development_client, caplog):
    for facts, message in (
        ({"favorite_color": SENSITIVE}, "Unregistered applicant field: favorite_color."),
        ({"age": 22}, "Derived applicant field cannot be supplied: age."),
    ):
        response = development_client.post("/evaluate", json={**EVALUATE_BODY, "facts": facts})
        assert (response.status_code, response.json()) == (422, {"error": message})
        assert SENSITIVE not in response.text
    assert SENSITIVE not in caplog.text


def test_development_returns_negated_boolean_evidence_without_value(
    development_client, monkeypatch, tmp_path,
):
    envelope = json.loads(api.DEVELOPMENT_ENVELOPE_PATH.read_text(encoding="utf-8"))
    condition = {
        "field": "holds.income_certificate", "op": "is_true", "source": "Synthetic test condition.",
    }
    envelope["rule"] = {"not": condition}
    path = tmp_path / "synthetic-envelope.json"
    path.write_text(json.dumps(envelope), encoding="utf-8")
    monkeypatch.setattr(api, "DEVELOPMENT_ENVELOPE_PATH", path)
    response = development_client.post("/evaluate", json={
        **EVALUATE_BODY, "facts": {"holds.income_certificate": False},
    })
    assert response.status_code == 200
    result = response.json()
    assert result == {
        "verdict": "eligible", "decided_by": [{**condition, "fact": False, "negated": True}], "missing": [],
        "info": ["Evidence item 1 comes from a negated rule branch."],
    }
    assert result["decided_by"][0]["fact"] is False


def test_development_registry_load_error_is_controlled(development_client, monkeypatch, tmp_path):
    monkeypatch.setattr(registry, "_REGISTRY_PATH", tmp_path / "missing.json")
    response = development_client.post("/evaluate", json=EVALUATE_BODY)
    assert (response.status_code, response.json()) == (
        500, {"error": "Fact registry file is missing."},
    )


@pytest.mark.parametrize(
    ("rule", "facts", "metadata", "status", "expected"),
    [
        (
            {"field": "age", "op": "gte", "value": 18, "source": "Synthetic age clause."},
            {"dob": "2008-11-29"}, {}, 200,
            {"verdict": "eligible", "decided_by": [{
                "field": "age", "op": "gte", "value": 18, "fact": 18, "source": "Synthetic age clause.",
            }], "missing": [], "info": []},
        ),
        (
            {"field": "issued_on.income_certificate", "op": "issued_within", "value": 6,
             "source": "Synthetic certificate clause."},
            {"issued_on.income_certificate": "2026-05-29"}, {}, 200,
            {"verdict": "eligible", "decided_by": [{
                "field": "issued_on.income_certificate", "op": "issued_within", "value": 6,
                "fact": "2026-05-29", "source": "Synthetic certificate clause.",
            }], "missing": [], "info": []},
        ),
        (
            {"field": "age", "op": "gte", "value": 18, "source": "Synthetic age clause."},
            {}, {"valid_to": "2026-11-28"}, 200,
            {"verdict": "not_eligible", "decided_by": [{
                "reason": "Scheme is not open on the evaluation date.", "evaluation_date": "2026-11-29",
                "valid_from": None, "valid_to": "2026-11-28",
            }], "missing": [], "info": []},
        ),
        (
            {"all": [
                {"preference": "Rural applicants are preferred.", "source": "Synthetic rural clause."},
                {"discretion": "Approval depends on the authority.", "source": "Synthetic authority clause."},
            ]},
            {}, {}, 200,
            {"verdict": "insufficient_data", "decided_by": [], "missing": [], "info": [
                "Rural applicants are preferred.", "Source: Synthetic rural clause.",
                "decided by the issuing authority",
            ]},
        ),
        (
            {"field": "age", "op": "gte", "value": 18, "source": "Synthetic age clause."},
            {"dob": "2026-11-30"}, {}, 422,
            {"error": "Date of birth cannot be after the evaluation date."},
        ),
        (
            {"not": {"needs_human_review": "Synthetic review.", "source": "Synthetic review clause."}},
            {}, {"valid_to": "2026-11-28"}, 500, {"error": "Development rule is unsupported."},
        ),
    ],
)
def test_development_serializes_complete_evaluator_responses(
    development_client, monkeypatch, tmp_path, caplog, rule, facts, metadata, status, expected,
):
    envelope = json.loads(api.DEVELOPMENT_ENVELOPE_PATH.read_text(encoding="utf-8"))
    envelope.update(metadata, rule=rule)
    path = tmp_path / "synthetic-envelope.json"
    path.write_text(json.dumps(envelope), encoding="utf-8")
    monkeypatch.setattr(api, "DEVELOPMENT_ENVELOPE_PATH", path)
    response = development_client.post("/evaluate", json={**EVALUATE_BODY, "facts": facts})
    assert (response.status_code, response.json()) == (status, expected)
    for fact in facts.values():
        assert fact not in caplog.text
    if "dob" in facts:
        assert facts["dob"] not in response.text
