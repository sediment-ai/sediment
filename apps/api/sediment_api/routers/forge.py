# SPDX-License-Identifier: AGPL-3.0-or-later
"""
GitHub webhook ingest routes, mounted under /ingest/github in main.py.

One module for all four routes: they share the HMAC intake and differ only
in which parser/store pair the payload walks through. The signature is
verified BEFORE the event type is examined: a wrong-secret delivery must
401 even for event types a route skips, or GitHub's setup ping would
green-light a misconfigured webhook. The push route stores the Push fact,
then schedules a bounded mirror refresh when SEDIMENT_MIRROR_PATH is
set. Admission can fail with 503 after storage. A redelivery retries the
refresh without duplicating the Fact.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import psycopg
from fastapi import APIRouter, BackgroundTasks, Depends, Header, Request
from sediment_capture import (
    parse_pull_request_merge_result,
    parse_pull_request_revision,
    parse_push_result,
    parse_repository_rename,
    parse_workflow_run_result,
)
from sediment_core import (
    FactStore,
    FactTable,
    Push,
)
from sediment_derive import MirrorManager, MirrorPolicy
from sediment_derive.mirror import MirrorError, MirrorPolicyError
from sediment_derive.repository_context import read_scoped_repository_context
from sediment_derive.repository_identity import REPOSITORY_IDENTITY_SKIP_REASONS
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from ..config import settings
from ..deps import VerifiedWebhook, get_store, read_verified_webhook
from ..ingest_envelopes import IngestReceipt, IngestSkipped
from . import BODY_TOO_LARGE, INGEST_UNAVAILABLE, REPOSITORY_CONFLICT

logger = logging.getLogger("sediment.api.forge")

router = APIRouter(tags=["forge"])

_WEBHOOK_ERRORS = {
    400: {
        "description": (
            "Signature valid, but the body is not a JSON object — a malformed request "
            "from an authenticated sender, so 400, not 401 "
            "(`deps.py::read_verified_webhook`)."
        )
    }
}


def _reraise_statement_timeout(exc: BaseException) -> None:
    if isinstance(getattr(exc, "orig", None), psycopg.errors.QueryCanceled):
        raise exc


def _refresh_mirror(
    push: Push,
    store: FactStore,
    *,
    fetch_repo: str | None = None,
    fetch_clone_url: str | None = None,
) -> None:
    """Resolve the retained Push's identity before a best-effort mirror fetch."""
    # Context reads finish before Git locks. Every claim on this Repository's
    # names prevents a selected Push from hiding another lifetime at its location.
    try:
        boundary = datetime.now(UTC)
        with store.read_snapshot() as snapshot:
            context = read_scoped_repository_context(
                snapshot,
                push.org_id,
                as_of=boundary,
                source_keys={(FactTable.PUSHES, push.push_id, "repo")},
                names={fetch_repo} if fetch_repo else frozenset(),
            )
    except SQLAlchemyError as exc:
        _reraise_statement_timeout(exc)
        logger.error(
            "repository_context_database_unavailable repo=%s count=1", push.repo
        )
        return
    except Exception:
        logger.warning("repository_context_declined reason=invalid_population count=1")
        return
    policy = MirrorPolicy(
        enforce=not settings.dev_mode,
        allowed_hosts=frozenset(settings.allowed_clone_hosts),
    )
    mirrors = MirrorManager(settings.mirror_path, policy=policy)
    location = dict(
        repository_context=context,
        fetch_repo=fetch_repo,
        fetch_clone_url=fetch_clone_url,
    )
    try:
        mirrors.ensure(push, **location)
    except MirrorPolicyError as exc:
        # A source/target identity or clone policy decline leaves refs intact.
        reason = str(exc)
        if reason in REPOSITORY_IDENTITY_SKIP_REASONS:
            logger.warning(
                "repository_identity_declined repo=%s reason=%s count=1",
                push.repo,
                reason,
            )
        else:
            logger.warning("mirror_refresh_skipped repo=%s count=1", push.repo)
    except MirrorError:
        # Transient git/network failure: the next push retries the fetch.
        # Omit raw Git stderr from API logs; it can carry remote URLs or credentials.
        logger.warning(
            "mirror_refresh_failed repo=%s ref=%s after_sha=%s",
            push.repo,
            push.ref,
            push.after_sha,
        )
    except Exception as exc:
        _reraise_statement_timeout(exc)
        logger.error(
            "mirror_refresh_error repo=%s ref=%s after_sha=%s",
            push.repo,
            push.ref,
            push.after_sha,
        )


async def _ingest_github_webhook(
    request: Request, signature: str | None, event: str, expected: str
) -> VerifiedWebhook | IngestSkipped:
    """Authenticate even skipped events, including GitHub setup pings."""
    payload = await read_verified_webhook(request, signature)
    if event != expected:
        return IngestSkipped(skipped=True, reason=f"not a {expected} event")
    return payload


@router.post(
    "/push",
    summary="Push facts from a GitHub `push` webhook.",
    description=(
        '`{"fact_id": "<uuid>", "stored": <bool>}`. A non-`push` `X-GitHub-Event`, '
        'or a push carrying nothing storable, returns 200 `{"skipped": true, '
        '"reason": "<why>"}` so GitHub stops retrying. A stored Push may schedule a '
        "background mirror refresh. Queries compute Attribution on demand (ADR "
        "0001)."
    ),
    responses=BODY_TOO_LARGE
    | REPOSITORY_CONFLICT
    | _WEBHOOK_ERRORS
    | {
        503: {
            "description": (
                "Database unavailable, or stored Push awaits retry after mirror admission "
                "failure."
            )
        }
    },
)
async def ingest_push(
    request: Request,
    background: BackgroundTasks,
    # None (not required): a missing signature must 401 as an auth failure
    # inside read_verified_webhook, not 422 as a schema error. The event
    # header stays required — absent only on non-GitHub malformed requests.
    x_hub_signature_256: str | None = Header(None),
    x_github_event: str = Header(...),
    store: FactStore = Depends(get_store),
) -> IngestReceipt | IngestSkipped:
    verified = await _ingest_github_webhook(
        request, x_hub_signature_256, x_github_event, "push"
    )
    if isinstance(verified, IngestSkipped):
        return verified
    payload = verified.payload
    push, skip_reason = parse_push_result(
        payload, org_id=settings.org_id, github_host=verified.host
    )
    if push is None:
        return IngestSkipped(
            skipped=True,
            reason=skip_reason.value
            if skip_reason is not None
            else "not a storable push",
        )
    receipt = await run_in_threadpool(
        store.store_push_receipt, push, source=verified.source
    )
    fetch_repo, fetch_clone_url = push.repo, push.clone_url
    push = receipt.fact
    stored = receipt.stored
    logger.info(
        "push_stored fact_id=%s stored=%s repo=%s ref=%s",
        push.push_id,
        stored,
        push.repo,
        push.ref,
    )
    # Schedule the refresh on redeliveries too (stored=False): the fetch is
    # idempotent and a redelivery may be the retry after a failed mirror.
    # Skip repo-less pushes: parse_push stores them (facts first) but the
    # mirror has no repo to fetch.
    if settings.mirror_path and push.repo and fetch_repo:
        task = request.app.state.workers.submit_push(
            push, fetch_repo=fetch_repo, fetch_clone_url=fetch_clone_url
        )
        background.add_task(request.app.state.workers.wait_background, task)
    return IngestReceipt(fact_id=push.push_id, stored=stored)


@router.post(
    "/repository",
    summary="Immutable Repository rename receipts.",
    description=(
        "Store an immutable rename receipt independently of mirror availability."
        "\n\n"
        '`{"fact_id": "<uuid>", "stored": <bool>}` after storage, including when '
        'mirrors are disabled. A declined event returns 200 `{"skipped": true, '
        '"reason": "<why>"}`. Renames never move an identified mirror.'
    ),
    responses=BODY_TOO_LARGE
    | REPOSITORY_CONFLICT
    | _WEBHOOK_ERRORS
    | {
        503: {
            "description": "Mirror work capacity, storage, or execution budget exceeded."
        }
    },
)
async def ingest_repository(
    request: Request,
    x_hub_signature_256: str | None = Header(None),
    x_github_event: str = Header(...),
    x_github_delivery: str | None = Header(None),
    store: FactStore = Depends(get_store),
) -> IngestReceipt | IngestSkipped:
    verified = await _ingest_github_webhook(
        request, x_hub_signature_256, x_github_event, "repository"
    )
    if isinstance(verified, IngestSkipped):
        return verified
    payload = verified.payload
    rename, reason = parse_repository_rename(
        payload,
        org_id=settings.org_id,
        github_host=verified.host,
        source_event_id=x_github_delivery,
    )
    if rename is None:
        assert reason is not None
        return IngestSkipped(skipped=True, reason=reason.value)
    receipt = await run_in_threadpool(
        store.store_repository_rename_receipt, rename, source=verified.source
    )
    logger.info(
        "repository_rename_stored fact_id=%s stored=%s", receipt.fact_id, receipt.stored
    )
    return IngestReceipt(fact_id=receipt.fact_id, stored=receipt.stored)


@router.post(
    "/ci",
    summary="CI outcome facts from a GitHub `workflow_run` webhook.",
    description=(
        '`{"fact_id": "<uuid>", "stored": <bool>}` for a completed `workflow_run`. '
        'Any other event, or a run still in flight, returns 200 `{"skipped": true, '
        '"reason": "<why>"}`.'
    ),
    responses=BODY_TOO_LARGE
    | INGEST_UNAVAILABLE
    | REPOSITORY_CONFLICT
    | _WEBHOOK_ERRORS,
)
async def ingest_ci(
    request: Request,
    x_hub_signature_256: str | None = Header(None),
    x_github_event: str = Header(...),
    x_github_delivery: str | None = Header(None),
    store: FactStore = Depends(get_store),
) -> IngestReceipt | IngestSkipped:
    verified = await _ingest_github_webhook(
        request, x_hub_signature_256, x_github_event, "workflow_run"
    )
    if isinstance(verified, IngestSkipped):
        return verified
    payload = verified.payload
    outcome, skip_reason = parse_workflow_run_result(
        payload,
        org_id=settings.org_id,
        source_event_id=x_github_delivery,
        github_host=verified.host,
    )
    if outcome is None:
        return IngestSkipped(
            skipped=True,
            reason=skip_reason.value
            if skip_reason is not None
            else "not a completed workflow_run",
        )
    receipt = await run_in_threadpool(
        store.store_ci_outcome_receipt, outcome, source=verified.source
    )
    outcome = receipt.fact
    stored = receipt.stored
    logger.info(
        "ci_outcome_stored fact_id=%s stored=%s repo=%s result=%s",
        outcome.outcome_id,
        stored,
        outcome.repo,
        outcome.result,
    )
    return IngestReceipt(fact_id=outcome.outcome_id, stored=stored)


@router.post(
    "/pull-request",
    summary="Revision and merge-boundary facts from a GitHub `pull_request` webhook.",
    description=(
        '`{"fact_id": "<uuid>", "stored": <bool>}` for an opened, synchronized, or '
        "merged pull request. Another event type, an unmerged closure, or a "
        'malformed boundary returns 200 `{"skipped": true, "reason": "<why>"}`.'
    ),
    responses=BODY_TOO_LARGE
    | INGEST_UNAVAILABLE
    | REPOSITORY_CONFLICT
    | _WEBHOOK_ERRORS,
)
async def ingest_pull_request(
    request: Request,
    x_hub_signature_256: str | None = Header(None),
    x_github_event: str = Header(...),
    x_github_delivery: str | None = Header(None),
    store: FactStore = Depends(get_store),
) -> IngestReceipt | IngestSkipped:
    verified = await _ingest_github_webhook(
        request, x_hub_signature_256, x_github_event, "pull_request"
    )
    if isinstance(verified, IngestSkipped):
        return verified
    payload = verified.payload
    if payload.get("action") == "closed":
        merge, skip_reason = parse_pull_request_merge_result(
            payload,
            org_id=settings.org_id,
            source_event_id=x_github_delivery,
            github_host=verified.host,
        )
        if merge is None:
            return IngestSkipped(
                skipped=True,
                reason=skip_reason.value
                if skip_reason is not None
                else "not a merged pull_request",
            )
        receipt = await run_in_threadpool(
            store.store_pull_request_merge_receipt, merge, source=verified.source
        )
        merge = receipt.fact
        stored = receipt.stored
        logger.info(
            "pull_request_merge_stored fact_id=%s stored=%s repo=%s pr_number=%s",
            merge.merge_id,
            stored,
            merge.repo,
            merge.pr_number,
        )
        return IngestReceipt(fact_id=merge.merge_id, stored=stored)

    revision, skip_reason = parse_pull_request_revision(
        payload,
        org_id=settings.org_id,
        source_event_id=x_github_delivery,
        github_host=verified.host,
    )
    if revision is None:
        assert skip_reason is not None
        return IngestSkipped(skipped=True, reason=skip_reason.value)
    receipt = await run_in_threadpool(
        store.store_pull_request_revision_receipt, revision, source=verified.source
    )
    revision = receipt.fact
    stored = receipt.stored
    logger.info(
        "pull_request_revision_stored fact_id=%s stored=%s repo=%s pr_number=%s",
        revision.revision_id,
        stored,
        revision.repo,
        revision.pr_number,
    )
    return IngestReceipt(fact_id=revision.revision_id, stored=stored)
