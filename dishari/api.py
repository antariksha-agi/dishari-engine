"""FastAPI entry point for Dishari."""

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager, suppress
from datetime import date
from pathlib import Path
from time import monotonic
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, FastAPI, Path as PathParameter, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictStr, field_validator
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import Response

from .compilation import CompilationAdapters, CompilationError, prepare_compilation
from .db import (
    Database, DatabaseConfigurationError, DatabaseDeadlineError, DatabaseError,
    DuplicateSchemeVersionError, InvalidSchemeRecordError, SchemeNotFoundError,
)
from .evaluate import (
    InvalidApplicantInput, UnsupportedRuleError, build_evaluator, parse_evaluation_date,
)
from .registry import RegistryLoadError, load as load_registry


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


class ErrorResponse(BaseModel):
    error: str


class CompilationResponse(BaseModel):
    envelope: dict[str, Any]
    verification: dict[str, Any]


class SchemeSummary(BaseModel):
    scheme_id: str
    name: str
    version: int
    status: Literal["live", "quarantined"]


class SchemeDetails(CompilationResponse):
    source_text: str


class DecisionLeaf(BaseModel):
    field: str
    op: Literal["eq", "in", "not_in", "lt", "lte", "gt", "gte", "between", "is_true", "issued_within"]
    value: str | int | float | bool | list[str | int | float | bool] | None = None
    fact: str | int | float | bool
    source: str
    negated: Literal[True] | None = None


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
}
HTTP_ERRORS = {404: "Route not found.", 405: "HTTP method not allowed."}
router = APIRouter()
production_router = APIRouter()
development_router = APIRouter()


@router.get("/health", summary="Check API health")
def health() -> dict[str, bool]:
    """Report process liveness without checking dependency readiness."""
    return {"ok": True}


@router.get("/registry", response_model=dict[str, Any], summary="Get the fact registry")
def registry() -> JSONResponse:
    """Return the complete shared registry JSON for building applicant forms and rules."""
    try:
        return JSONResponse(load_registry())
    except RegistryLoadError as exc:
        LOGGER.error("%s", exc)
        return error_response(500, str(exc))
    except (ValueError, RecursionError):
        LOGGER.error("The fact registry file is invalid.")
        return error_response(500, "Fact registry file is invalid.")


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
    "/compile", response_model=CompilationResponse,
    responses={
        **VALIDATION_RESPONSES, **SERVICE_RESPONSES,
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

    deadline = monotonic() + COMPILE_TIMEOUT
    task = asyncio.create_task(prepare_compilation(database, adapters, **body.model_dump()))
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
    except InvalidSchemeRecordError:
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


@production_router.get("/schemes", response_model=list[SchemeSummary], responses=SERVICE_RESPONSES)
def list_schemes(request: Request) -> list[dict] | JSONResponse:
    """List all stored scheme revisions in deterministic order."""
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        return database.list_schemes()
    except DatabaseError as exc:
        return _database_error(exc)


@production_router.get(
    "/schemes/{scheme_id}", response_model=SchemeDetails,
    responses={**NOT_FOUND_RESPONSE, **VALIDATION_RESPONSES, **SERVICE_RESPONSES},
)
def get_scheme(
    request: Request, scheme_id: str = PathParameter(description="Identifier of the government scheme."),
) -> dict | JSONResponse:
    """Return the latest stored revision, including quarantined records."""
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        stored = database.get_scheme(scheme_id)
    except InvalidSchemeRecordError:
        return error_response(422, "Scheme identifier is invalid.")
    except DatabaseError as exc:
        return _database_error(exc)
    if stored is None:
        return error_response(404, "Scheme not found.")
    return stored


@production_router.post(
    "/evaluate", response_model=EvaluationResponse, response_model_exclude_unset=True,
    responses={
        **NOT_FOUND_RESPONSE, **VALIDATION_RESPONSES, **SERVICE_RESPONSES,
        409: {"model": ErrorResponse, "description": "The latest stored scheme revision is not live."},
    },
)
def evaluate_scheme(
    body: Annotated[EvaluateRequest, Body(openapi_examples=DEVELOPMENT_EXAMPLES)], request: Request,
) -> dict | JSONResponse:
    """Evaluate the latest live revision and store privacy-safe evidence before responding.

    Eligible, not_eligible, and insufficient_data are all successful evaluations.
    A quarantined latest revision returns 409 even if a prior revision was live.
    """
    database = request.app.state.database
    if database is None:
        return error_response(503, "Database is unavailable.")
    try:
        stored = database.get_scheme(body.scheme_id)
        if stored is None:
            return error_response(404, "Scheme not found.")
        if stored["status"] != "live":
            return error_response(409, "Scheme is not live.")
        evaluation_date = body.evaluation_date.isoformat()
        evaluate = build_evaluator(load_registry())
        result = evaluate(body.facts, stored["envelope"], evaluation_date)
        database.save_evaluation(body.scheme_id, stored["version"], evaluation_date, body.facts, result)
    except InvalidSchemeRecordError:
        return error_response(422, "Scheme identifier is invalid.")
    except InvalidApplicantInput as exc:
        return error_response(422, str(exc))
    except SchemeNotFoundError:
        return error_response(404, "Scheme not found.")
    except RegistryLoadError:
        return error_response(503, "Fact registry is unavailable.")
    except UnsupportedRuleError:
        LOGGER.error("The stored scheme rule could not be evaluated.")
        return error_response(500, "Stored scheme rule is unsupported.")
    except DatabaseError as exc:
        return _database_error(exc)
    return result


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
        evaluate = build_evaluator(load_registry())
        return evaluate(request.facts, envelope, request.evaluation_date.isoformat())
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
            if len(location) == 2 and location[0] == "body" and location[1] in FIELD_ERRORS:
                field = location[1]
                message = f"{field} is required." if issue["type"] == "missing" else FIELD_ERRORS[field]
                return error_response(422, message)
        return error_response(422, "Request body must be a valid JSON object.")

    @application.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException) -> JSONResponse:
        if exc.status_code == 400 and exc.detail == "There was an error parsing the body":
            return error_response(422, "Request body must be a valid JSON object.")
        return error_response(
            exc.status_code, HTTP_ERRORS.get(exc.status_code, "Request failed."), exc.headers
        )

    @application.middleware("http")
    async def handle_unexpected_errors(request: Request, call_next) -> Response:
        try:
            response = await call_next(request)
        except Exception:
            # Keep exception messages and request data out of logs and API responses.
            LOGGER.error("Unexpected error while handling an API request.")
            response = error_response(500, "An unexpected server error occurred.")
        if request.url.path == "/evaluate":
            response.headers["Cache-Control"] = "no-store"
        return response

    origins = [value.strip() for value in os.getenv("ALLOWED_ORIGINS", "").split(",")]
    application.add_middleware(
        APIErrorCORSMiddleware,
        allow_origins=[origin for origin in origins if origin and "*" not in origin],
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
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
    from .verify_backup import verify

    return create_app(compilation=CompilationAdapters(
        compiler=compile_text, verifier=verify, lookup_source=lookup_source,
    ))


app = create_app()
