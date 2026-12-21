# SPDX-License-Identifier: AGPL-3.0-or-later
"""Sediment ingest API — FastAPI entry point."""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sediment_capture import CodexShellPatchCorrelator
from sediment_core import FactStore, RepositoryIdentityConflict
from sediment_core.postgres_engine import (
    DatabaseOperationError,
    DatabaseURLValidationError,
    create_postgres_engine,
    database_operation_error,
    sanitized_database_target,
    verify_minimum_server_version,
    wait_for_database,
)
from sediment_core.postgres_migrations import (
    HEAD_REVISION,
    RevisionState,
    inspect_engine_revision,
)
from sediment_core.postgres_roles import RoleNames, validate_runtime_privileges
from sqlalchemy.exc import SQLAlchemyError

from . import __version__
from .config import settings
from .deps import BodySizeLimitMiddleware
from .routers import (
    ci_vendor,
    compute,
    events,
    forge,
    gateway,
    otlp,
    query,
    reports,
    v1,
)
from .workers import WorkerSupervisor, _sqlalchemy_error_response

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
logger = logging.getLogger("sediment.api")

# Fail closed: refuse to construct the app with default/empty secrets.
# SEDIMENT_DEV_MODE=true opts out (local dev only). The message names each
# offending setting but never its value. A missing or invalid
# SEDIMENT_ORG_ID already failed the boot at Settings() construction.
_security_problems = settings.validate_production_security()
if _security_problems:
    _enumerated = "\n".join(f"  - {p}" for p in _security_problems)
    raise RuntimeError(
        "Refusing to start: insecure configuration detected.\n"
        f"{_enumerated}\n"
        "Set the named SEDIMENT_* environment variables to real values, or set "
        "SEDIMENT_DEV_MODE=true for local development only."
    )

# Advisory posture warnings (non-fatal): open mirror allowlist, etc. Logged,
# never raised — the operator may have chosen the posture deliberately.
for _warning in settings.config_warnings():
    logger.warning("config_warning: %s", _warning)


@asynccontextmanager
async def lifespan(application: FastAPI):
    """Own one PostgreSQL engine and verify the exact schema before traffic."""
    database_url = settings.database_url.get_secret_value()
    # Invalid role names fail here, with their own message, before any I/O.
    roles = RoleNames.configured(
        settings.migrator_role, settings.runtime_role, settings.operator_role
    )
    engine = None
    workers = None
    try:
        engine = create_postgres_engine(
            database_url,
            api_work=True,
            pool_size=settings.api_pool_size,
            max_overflow=settings.api_max_overflow,
        )
        wait_for_database(engine)
        with engine.connect() as connection:
            verify_minimum_server_version(connection)
        inspection = inspect_engine_revision(engine)
        if inspection.state is not RevisionState.AT_HEAD:
            raise DatabaseOperationError(
                "verify database schema failed for "
                f"{sanitized_database_target(database_url)}: expected "
                f"{HEAD_REVISION}, found {inspection.state.value}"
            )
        if not settings.dev_mode:
            validate_runtime_privileges(engine, roles)
        application.state.database_engine = engine
        application.state.fact_store = FactStore(engine)
        application.state.codex_shell_patch_correlator = CodexShellPatchCorrelator()
        application.state.database_target = sanitized_database_target(database_url)
        workers = WorkerSupervisor()
        application.state.workers = workers
        ceiling = 2 * (settings.api_pool_size + settings.api_max_overflow)
        logger.info(
            "api_connection_ceiling per_process=%d engines=2 pool_size=%d "
            "max_overflow=%d; budget replicas×workers×%d against PostgreSQL "
            "max_connections, and keep headroom for migrate, monitor and rollout",
            ceiling,
            settings.api_pool_size,
            settings.api_max_overflow,
            ceiling,
        )
        yield
    except (DatabaseOperationError, DatabaseURLValidationError):
        raise
    except Exception:
        raise database_operation_error(
            "verify database startup", database_url
        ) from None
    finally:
        if workers is not None:
            await workers.close()
        if engine is not None:
            engine.dispose()


# enable_docs=False must close the whole schema surface: docs_url alone
# leaves /redoc and /openapi.json publicly served.
app = FastAPI(
    title="Sediment API",
    version=__version__,
    description="Self-hosted ingest: facts in through three doors (ADR 0001)",
    docs_url="/docs" if settings.enable_docs else None,
    redoc_url="/redoc" if settings.enable_docs else None,
    openapi_url="/openapi.json" if settings.enable_docs else None,
    lifespan=lifespan,
)

# Every door's body read is bounded — see the class docstring.
app.add_middleware(BodySizeLimitMiddleware)


@app.exception_handler(SQLAlchemyError)
async def database_error_response(
    request: Request, exc: SQLAlchemyError
) -> JSONResponse:
    """Return a stable response without exposing driver diagnostics."""
    target = getattr(request.app.state, "database_target", "configured database")
    response = _sqlalchemy_error_response(exc)
    if response.status_code == 503:
        logger.error("database_unavailable target=%s", target)
    else:
        logger.error("database_operation_failed target=%s", target)
    return response


@app.exception_handler(RepositoryIdentityConflict)
async def repository_identity_conflict_response(
    request: Request, exc: RepositoryIdentityConflict
) -> JSONResponse:
    """Conflicting receipts cannot disclose retained evidence or acknowledge it."""
    logger.warning("repository_identity_conflict")
    return JSONResponse(
        status_code=409,
        content={
            "detail": {
                "code": "repository_identity_conflict",
                "message": "Repository identity conflicts with retained evidence",
            }
        },
    )


@app.exception_handler(RequestValidationError)
async def validation_error_without_input(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """422 that names the failing field but never echoes the input.

    FastAPI's default handler serializes each error's ``input`` through
    ``jsonable_encoder``, which recurses until the stack gives out on a
    deeply nested body — a 6 KB request became a 500, and AGENTS.md §API
    Conventions says malformed bodies from authenticated callers are
    400/422, never 500. type/loc/msg are what a caller needs to fix the
    request; the offending input is theirs already.
    """
    endpoint = getattr(request.scope.get("route"), "endpoint", None)
    if endpoint in {
        query.query_context_discover,
        query.query_context_selected,
        query.query_context_evidence_read,
    } and any(error.get("type") == "json_invalid" for error in exc.errors()):
        return JSONResponse(status_code=400, content={"detail": "Malformed JSON body"})
    if endpoint in {
        query.query_context_evidence_inventory,
        query.query_context_evidence_manifest,
        query.query_context_evidence_read,
    }:
        # Exact references reuse the operator envelope. Its error locations can
        # contain arbitrary extra keys; keep the scoped boundary content-free.
        return JSONResponse(
            status_code=422,
            content={
                "detail": [
                    {
                        "type": "value_error",
                        "loc": [],
                        "msg": "Invalid evidence request",
                    }
                ]
            },
        )
    detail = [
        {"type": e.get("type", ""), "loc": e.get("loc", ()), "msg": e.get("msg", "")}
        for e in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": detail})


app.include_router(gateway.router, prefix="/ingest")
# The GitHub webhook door is grouped by source: auth (HMAC vs bearer) and
# payload shape are per-source, and the plain names belong to the
# vendor-neutral doors — /ingest/ci is ci_vendor's, and /ingest/push stays
# free for a vendor-neutral push door later.
app.include_router(forge.router, prefix="/ingest/github")
app.include_router(ci_vendor.router, prefix="/ingest")
app.include_router(compute.router, prefix="/ingest")
# OTLP receiver: path fixed by the exporter (<endpoint>/v1/logs), no prefix.
app.include_router(otlp.router)
# Native first-party event ingest (/v1/events).
app.include_router(events.router)
app.include_router(query.router, prefix="/query")
# Read-only v1 surfaces: remote CLI probes and bounded operational reports.
app.include_router(v1.router, prefix="/v1")
app.include_router(reports.router, prefix="/v1/reports")

_default_openapi = app.openapi


def _custom_openapi() -> dict[str, object]:
    if app.openapi_schema is not None:
        return app.openapi_schema
    spec = _default_openapi()
    events.attach_events_openapi_schema(spec)
    app.openapi_schema = spec
    return spec


app.openapi = _custom_openapi


@app.get(
    "/health",
    summary="Liveness and version.",
    description=(
        '`{"status": "ok", "version": "<api version>"}`. Liveness only: with '
        "multiple Uvicorn workers any one healthy child can answer, so this "
        "does not prove every worker process is ready."
    ),
)
async def health() -> dict:
    return {"status": "ok", "version": app.version}
