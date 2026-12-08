# SPDX-License-Identifier: AGPL-3.0-or-later
"""One fixed API operation in a disposable process; stdout is bounded IPC."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import logging
import sys
from typing import Annotated, Literal, assert_never

from fastapi import HTTPException
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from sediment_core import (
    EVIDENCE_RESPONSE_BYTES_LIMIT,
    EvidenceInventory,
    EvidenceManifest,
    EvidenceRead,
    EvidenceReadError,
    FactStore,
    NonEmptyId,
    OperationalReportLimitExceeded,
    Push,
)
from sediment_core.models import AwareDatetime, CommitSha, RepoSlug, RequiredRepoSlug
from sediment_core.postgres_engine import create_postgres_engine
from sediment_derive import MirrorManager
from sediment_derive.context_retrieval import (
    ContextDiscoveryResult,
    ContextRetrievalResult,
    discover_context_stream,
    retrieve_context_stream,
)
from sediment_derive.repository_identity import (
    REPOSITORY_IDENTITY_SKIP_REASONS,
    RepositoryIdentity,
)
from sqlalchemy.exc import (
    DisconnectionError,
    SQLAlchemyError,
    OperationalError,
    InterfaceError,
    TimeoutError as PoolTimeout,
)

from .config import settings
from .deps import require_context_session
from .workers import MAX_REQUEST_BYTES
from .routers import query


class _Diagnostics(logging.Handler):
    """Send closed counters, never raw errors or exception tracebacks, to stderr."""

    def emit(self, record: logging.LogRecord) -> None:
        if (
            record.msg
            == "attributions_derived repo=%s attributed=%d notes=%d jaccard=%d"
        ):
            repo, attributed, notes, jaccard = record.args
            value = {
                "event": "attributions_derived",
                "repo": repo,
                "attributed": attributed,
                "notes": notes,
                "jaccard": jaccard,
            }
        elif (
            record.msg
            == "session_commit_observations_captured repo=%s stored=%d duplicates=%d"
        ):
            repo, stored, duplicates = record.args
            value = {
                "event": "session_commit_observations_captured",
                "repo": repo,
                "stored": stored,
                "duplicates": duplicates,
            }
        elif (
            record.msg == "mirror_refresh_skipped repo=%s reason=%s count=1"
            and str(record.args[1]) in REPOSITORY_IDENTITY_SKIP_REASONS
        ):
            value = {
                "event": "repository_identity_declined",
                "repo": record.args[0],
                "reason": str(record.args[1]),
                "count": 1,
            }
        elif record.levelno >= logging.WARNING:
            value = {"event": "worker_operation_warning"}
        else:
            return
        sys.stderr.write(json.dumps(value, ensure_ascii=True) + "\n")
        sys.stderr.flush()


_NON_EMPTY_ID_ADAPTER: TypeAdapter[NonEmptyId] = TypeAdapter(NonEmptyId)
_COMMIT_SHA_ADAPTER: TypeAdapter[CommitSha] = TypeAdapter(CommitSha)
_REPO_SLUG_ADAPTER: TypeAdapter[RepoSlug] = TypeAdapter(RepoSlug)
_REQUIRED_REPO_SLUG_ADAPTER: TypeAdapter[RequiredRepoSlug] = TypeAdapter(
    RequiredRepoSlug
)
_REPO_IDENTITY_ADAPTER: TypeAdapter[RepositoryIdentity] = TypeAdapter(
    RepositoryIdentity
)
_AWARE_DATETIME_ADAPTER: TypeAdapter[AwareDatetime] = TypeAdapter(AwareDatetime)
_OPT_REPO_SLUG_ADAPTER: TypeAdapter[RepoSlug | None] = TypeAdapter(RepoSlug | None)
_OPT_STR_ADAPTER: TypeAdapter[str | None] = TypeAdapter(str | None)


class _StrictJob(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ContextDiscoverJob(_StrictJob):
    kind: Literal["context-discover"] = "context-discover"
    selection: query.ContextDiscoveryRequest


class ContextRetrieveJob(_StrictJob):
    kind: Literal["context-retrieve"] = "context-retrieve"
    selection: query.ContextRetrievalRequest


class ContextSelectedJob(_StrictJob):
    kind: Literal["context-selected"] = "context-selected"
    selection: query.ContextSelectedRequest


class EvidenceInventoryJob(_StrictJob):
    kind: Literal["evidence-inventory", "context-evidence-inventory"]
    session_id: NonEmptyId


class EvidenceManifestJob(_StrictJob):
    kind: Literal["evidence-manifest", "context-evidence-manifest"]
    session_id: NonEmptyId
    payload: dict[str, object]


class EvidenceReadJob(_StrictJob):
    kind: Literal["evidence-read", "context-evidence-read"]
    session_id: NonEmptyId
    payload: dict[str, object]


class CommitQueryJob(_StrictJob):
    kind: Literal["commit"] = "commit"
    sha: CommitSha
    repo: RequiredRepoSlug | None = None
    repository_identity: RepositoryIdentity | None = None
    as_of: AwareDatetime | None = None


class SessionQueryJob(_StrictJob):
    kind: Literal["session"] = "session"
    session_id: NonEmptyId


class ReportJob(_StrictJob):
    kind: Literal["model-report", "lifecycle-report"]
    payload: dict[str, object]


class PushMirrorJob(_StrictJob):
    kind: Literal["push"] = "push"
    push: Push
    fetch_repo: RepoSlug | None = None
    fetch_clone_url: str | None = None


class RenameMirrorJob(_StrictJob):
    kind: Literal["rename"] = "rename"
    old_repo: RepoSlug
    new_repo: RepoSlug


WorkerJob = Annotated[
    ContextDiscoverJob
    | ContextRetrieveJob
    | ContextSelectedJob
    | EvidenceInventoryJob
    | EvidenceManifestJob
    | EvidenceReadJob
    | CommitQueryJob
    | SessionQueryJob
    | ReportJob
    | PushMirrorJob
    | RenameMirrorJob,
    Field(discriminator="kind"),
]


@dataclass(frozen=True)
class WorkerRequest:
    """Private subprocess envelope; captured Facts retain their canonical models."""

    kind: Literal[
        "commit",
        "session",
        "model-report",
        "lifecycle-report",
        "push",
        "rename",
        "evidence-inventory",
        "evidence-manifest",
        "evidence-read",
        "context-retrieve",
        "context-discover",
        "context-selected",
        "context-evidence-inventory",
        "context-evidence-manifest",
        "context-evidence-read",
    ]
    payload: dict[str, object]


_WORKER_REQUEST_ADAPTER: TypeAdapter[WorkerRequest] = TypeAdapter(WorkerRequest)


def _parse_job(request: WorkerRequest) -> WorkerJob:
    payload = request.payload
    match request.kind:
        case "context-discover":
            return ContextDiscoverJob(
                selection=query.ContextDiscoveryRequest.model_validate(payload)
            )
        case "context-retrieve":
            return ContextRetrieveJob(
                selection=query.ContextRetrievalRequest.model_validate(payload)
            )
        case "context-selected":
            return ContextSelectedJob(
                selection=query.ContextSelectedRequest.model_validate(payload)
            )
        case "evidence-inventory" | "context-evidence-inventory":
            return EvidenceInventoryJob(
                kind=request.kind,
                session_id=_NON_EMPTY_ID_ADAPTER.validate_python(payload["session_id"]),
            )
        case "evidence-manifest" | "context-evidence-manifest":
            return EvidenceManifestJob(
                kind=request.kind,
                session_id=_NON_EMPTY_ID_ADAPTER.validate_python(payload["session_id"]),
                payload=payload,
            )
        case "evidence-read" | "context-evidence-read":
            return EvidenceReadJob(
                kind=request.kind,
                session_id=_NON_EMPTY_ID_ADAPTER.validate_python(payload["session_id"]),
                payload=payload,
            )
        case "commit":
            return CommitQueryJob(
                sha=_COMMIT_SHA_ADAPTER.validate_python(payload["sha"]),
                repo=(
                    _REQUIRED_REPO_SLUG_ADAPTER.validate_python(payload["repo"])
                    if payload.get("repo") is not None
                    else None
                ),
                repository_identity=(
                    _REPO_IDENTITY_ADAPTER.validate_python(
                        payload["repository_identity"]
                    )
                    if payload.get("repository_identity") is not None
                    else None
                ),
                as_of=(
                    _AWARE_DATETIME_ADAPTER.validate_python(payload["as_of"])
                    if payload.get("as_of") is not None
                    else None
                ),
            )
        case "session":
            return SessionQueryJob(
                session_id=_NON_EMPTY_ID_ADAPTER.validate_python(payload["session_id"])
            )
        case "model-report" | "lifecycle-report":
            return ReportJob(kind=request.kind, payload=payload)
        case "push":
            return PushMirrorJob(
                push=Push.model_validate(payload["push"]),
                fetch_repo=_OPT_REPO_SLUG_ADAPTER.validate_python(
                    payload.get("fetch_repo")
                ),
                fetch_clone_url=_OPT_STR_ADAPTER.validate_python(
                    payload.get("fetch_clone_url")
                ),
            )
        case "rename":
            return RenameMirrorJob(
                old_repo=_REPO_SLUG_ADAPTER.validate_python(payload["old_repo"]),
                new_repo=_REPO_SLUG_ADAPTER.validate_python(payload["new_repo"]),
            )
        case _:
            assert_never(request.kind)


def _require_context_grant(session_id: NonEmptyId | None = None) -> None:
    if not settings.context_session_ids:
        raise HTTPException(status_code=404, detail="Context retrieval is disabled")
    if session_id is not None:
        require_context_session(session_id)


def _dispatch(request: WorkerRequest, store: FactStore) -> Response:
    job = _parse_job(request)
    match job:
        case ContextDiscoverJob(selection=selection):
            _require_context_grant()
            try:
                with store.read_snapshot() as snapshot:
                    with snapshot.stream_context_discovery_source(
                        settings.org_id,
                        settings.context_session_ids,
                        commit=selection.commit,
                    ) as (metadata, items):
                        value = discover_context_stream(
                            metadata,
                            items,
                            selection.query,
                            max_bytes=selection.max_bytes,
                        )
                        return query._query_response(
                            value, ContextDiscoveryResult, max_bytes=selection.max_bytes
                        )
            except EvidenceReadError as exc:
                raise HTTPException(status_code=409, detail=exc.detail) from None
        case (
            ContextRetrieveJob(selection=selection)
            | ContextSelectedJob(selection=selection)
        ):
            if isinstance(job, ContextSelectedJob):
                _require_context_grant(job.selection.session_id)
                session_id = job.selection.session_id
            else:
                if settings.retrieval_session_id is None:
                    raise HTTPException(
                        status_code=404, detail="Context retrieval is disabled"
                    )
                session_id = _NON_EMPTY_ID_ADAPTER.validate_python(
                    settings.retrieval_session_id
                )
            try:
                with store.read_snapshot() as snapshot:
                    with snapshot.stream_context_source(
                        settings.org_id, session_id
                    ) as (
                        metadata,
                        items,
                    ):
                        value = retrieve_context_stream(
                            metadata,
                            items,
                            selection.query,
                            max_bytes=selection.max_bytes,
                        )
                        return query._query_response(
                            value, ContextRetrievalResult, max_bytes=selection.max_bytes
                        )
            except EvidenceReadError as exc:
                raise HTTPException(status_code=409, detail=exc.detail) from None
        case EvidenceInventoryJob() | EvidenceManifestJob() | EvidenceReadJob():
            session_id = job.session_id
            if job.kind.startswith("context-"):
                _require_context_grant(session_id)
            try:
                if isinstance(job, EvidenceInventoryJob):
                    value = store.read_evidence_inventory(settings.org_id, session_id)
                    contract: (
                        type[EvidenceInventory]
                        | type[EvidenceManifest]
                        | type[EvidenceRead]
                    ) = EvidenceInventory
                elif isinstance(job, EvidenceManifestJob):
                    inference_call_id = _NON_EMPTY_ID_ADAPTER.validate_python(
                        job.payload["inference_call_id"]
                    )
                    value = store.read_evidence_manifest(
                        settings.org_id, session_id, inference_call_id
                    )
                    contract = EvidenceManifest
                else:
                    selection = query.EvidenceReadRequest.model_validate(job.payload)
                    value = store.read_evidence_parts(
                        settings.org_id, session_id, selection.references
                    )
                    contract = EvidenceRead
            except EvidenceReadError as exc:
                raise HTTPException(status_code=409, detail=exc.detail) from None
            return query._query_response(
                value, contract, max_bytes=EVIDENCE_RESPONSE_BYTES_LIMIT
            )
        case CommitQueryJob():
            options = {
                k: v
                for k, v in (
                    ("repo", job.repo),
                    ("repository_identity", job.repository_identity),
                    ("as_of", job.as_of),
                )
                if v is not None
            }
            try:
                value = query._run_query(job.sha, store, **options)
            except OperationalReportLimitExceeded:
                raise HTTPException(
                    status_code=409, detail={"reason": "repository_evidence_limit"}
                ) from None
            return query._query_response(value, dict[str, object])
        case SessionQueryJob(session_id=session_id):
            try:
                value = query._run_session_query(session_id, store)
            except OperationalReportLimitExceeded:
                raise HTTPException(
                    status_code=409, detail={"reason": "repository_evidence_limit"}
                ) from None
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            return query._query_response(
                value,
                query.SessionDossierFound | query.SessionDossierNotFound,
                exclude_none=True,
            )
        case ReportJob(kind=kind, payload=payload):
            from .routers import reports
            from .services.operational_reports import (
                LifecycleReportRequest,
                generate_lifecycle_report,
                model_report_payload,
            )

            bounds = reports.ReportScopeResponse.model_validate(payload)
            scope = reports._build_scope(
                bounds.cohort_start, bounds.cohort_end, bounds.as_of
            )
            mirrors = MirrorManager(settings.mirror_path or "./mirrors")
            try:
                if kind == "model-report":
                    result = model_report_payload(
                        store, mirrors, settings.org_id, scope
                    )
                else:
                    result = asdict(
                        generate_lifecycle_report(
                            store,
                            mirrors,
                            LifecycleReportRequest(settings.org_id, scope),
                        ).report
                    )
            except OperationalReportLimitExceeded:
                raise HTTPException(
                    status_code=409, detail="report evidence exceeds the fixed limit"
                ) from None
            return reports._report_response(
                reports.ReportEnvelope(scope=bounds, report=result)
            )
        case PushMirrorJob():
            from .routers import forge

            if job.push.org_id != settings.org_id:
                raise ValueError("worker organization mismatch")
            forge._refresh_mirror(
                job.push,
                store,
                fetch_repo=job.fetch_repo,
                fetch_clone_url=job.fetch_clone_url,
            )
            return JSONResponse({"completed": True})
        case RenameMirrorJob():
            if not job.old_repo or not job.new_repo or not settings.mirror_path:
                raise ValueError("mirror rename requires configured repository paths")
            moved = MirrorManager(settings.mirror_path).rename(
                settings.org_id, job.old_repo, job.new_repo
            )
            return JSONResponse({"renamed": moved})
        case _:
            assert_never(job)


def execute(request: WorkerRequest) -> Response:
    engine = None
    try:
        engine = create_postgres_engine(
            settings.database_url.get_secret_value(),
            api_work=True,
            single_connection=True,
        )
        return _dispatch(request, FactStore(engine))
    except HTTPException as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    except (DisconnectionError, OperationalError, InterfaceError, PoolTimeout):
        return JSONResponse(
            status_code=503,
            content={
                "detail": {
                    "code": "database_unavailable",
                    "message": "PostgreSQL fact store unavailable",
                }
            },
        )
    except SQLAlchemyError:
        return JSONResponse(
            status_code=500,
            content={
                "detail": {
                    "code": "database_operation_failed",
                    "message": "PostgreSQL fact store operation failed",
                }
            },
        )
    except Exception:
        return JSONResponse(status_code=500, content={"detail": "work failed"})
    finally:
        if engine is not None:
            engine.dispose()


def main() -> int:
    logging.basicConfig(level=logging.INFO, handlers=[_Diagnostics()], force=True)
    try:
        data = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
        if len(data) > MAX_REQUEST_BYTES:
            return 1
        envelope = json.loads(data)
        if not isinstance(envelope, dict) or set(envelope) != {"kind", "payload"}:
            return 1
        request = _WORKER_REQUEST_ADAPTER.validate_python(envelope)
        response = execute(request)
        sys.stdout.buffer.write(str(response.status_code).encode() + b"\n")
        sys.stdout.buffer.write(response.body)
        sys.stdout.buffer.flush()
        return 0
    except Exception:
        # No traceback or request/driver diagnostics cross the process boundary.
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
