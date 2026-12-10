# SPDX-License-Identifier: AGPL-3.0-or-later
"""
POST /v1/events — native typed batch ingest for first-party Sediment clients.

Accepts a strict versioned batch envelope (``schema_version: 1``) containing a
bounded list of discriminated-union Fact events. Envelope structure errors
return 422; individual malformed or ineligible items inside a valid envelope
fail soft and count under the closed ``EventSkipReason`` vocabulary so one bad
event never drops valid siblings in the same batch.

Tenancy always binds to ``settings.org_id``; every event model forbids unknown
fields so a client-supplied ``org_id`` is never accepted.
"""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sediment_capture import (
    EventSkipReason,
    MAX_EVENTS_PER_BATCH,
    NativeEventBatch,
    NativeEventsResult,
    validate_native_events,
)
from sediment_core import FactStore, RepositoryIdentityConflict
from starlette.concurrency import run_in_threadpool

from ..config import settings
from ..deps import get_store, verify_ingest_token
from ..ingest_envelopes import EventsIngestResponse

logger = logging.getLogger("sediment.api.events")
router = APIRouter(tags=["events"])


class _RawEventBatchEnvelope(BaseModel):
    """Envelope validator that isolates per-item failures inside a valid batch."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(strict=True, ge=1, le=1)
    events: list[object] = Field(max_length=MAX_EVENTS_PER_BATCH)


def attach_events_openapi_schema(spec: dict[str, object]) -> None:
    """Publish NativeEventBatch in OpenAPI while keeping per-item fail-soft runtime parsing."""
    raw_schema = NativeEventBatch.model_json_schema(
        ref_template="#/components/schemas/{model}"
    )
    defs = raw_schema.pop("$defs", {})
    components = spec.setdefault("components", {})
    if isinstance(components, dict):
        schemas = components.setdefault("schemas", {})
        if isinstance(schemas, dict):
            if isinstance(defs, dict):
                for name, definition in defs.items():
                    schemas.setdefault(name, definition)
            schemas["NativeEventBatch"] = raw_schema
    paths = spec.get("paths")
    route = paths.get("/v1/events") if isinstance(paths, dict) else None
    post_op = route.get("post") if isinstance(route, dict) else None
    if not isinstance(post_op, dict):
        return
    post_op["requestBody"] = {
        "required": True,
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/NativeEventBatch"}
            }
        },
    }
    responses = post_op.get("responses")
    if isinstance(responses, dict):
        responses.setdefault(
            "413",
            {
                "description": (
                    "Body over 25 MiB. The cap is enforced pre-auth, on every "
                    "door that reads a body."
                )
            },
        )
        responses.setdefault(
            "422",
            {
                "description": "Validation Error",
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/HTTPValidationError"}
                    }
                },
            },
        )


def _store_native_facts(
    store: FactStore, validated: NativeEventsResult
) -> tuple[list[tuple[str, int, int]], int]:
    commit_stored = 0
    commit_conflicts = 0
    for observation in validated.session_commit_observations:
        try:
            if store.store_session_commit_observation(observation):
                commit_stored += 1
        except RepositoryIdentityConflict:
            commit_conflicts += 1
    counts = [
        (
            "developer_decisions",
            len(validated.decisions),
            sum(store.store_decisions(validated.decisions)),
        ),
        (
            "edit_observations",
            len(validated.edit_observations),
            sum(store.store_edit_observations(validated.edit_observations)),
        ),
        (
            "rejected_edits",
            len(validated.rejected_edits),
            sum(store.store_rejected_edits(validated.rejected_edits)),
        ),
        (
            "retry_linkages",
            len(validated.retry_linkages),
            sum(store.store_retry_linkages(validated.retry_linkages)),
        ),
        (
            "session_commit_observations",
            len(validated.session_commit_observations) - commit_conflicts,
            commit_stored,
        ),
    ]
    return counts, commit_conflicts


@router.post(
    "/v1/events",
    responses={
        413: {
            "description": (
                "Body over 25 MiB. The cap is enforced pre-auth, on every door "
                "that reads a body."
            )
        }
    },
)
async def ingest_events(
    request: Request,
    _: None = Depends(verify_ingest_token),
    store: FactStore = Depends(get_store),
) -> EventsIngestResponse:
    """Ingest a strict versioned batch of first-party Sediment Fact events."""
    raw_body = await request.body()
    try:
        payload = json.loads(raw_body)
    except (ValueError, RecursionError):
        raise RequestValidationError(
            [{"type": "json_invalid", "loc": ("body",), "msg": "JSON decode error"}]
        ) from None
    try:
        envelope = _RawEventBatchEnvelope.model_validate(payload)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from None

    validated = validate_native_events(envelope.events, org_id=settings.org_id)
    counts, commit_conflicts = await run_in_threadpool(
        _store_native_facts, store, validated
    )

    skips = validated.skips
    if commit_conflicts:
        skips[EventSkipReason.REPOSITORY_IDENTITY_CONFLICT] += commit_conflicts
        logger.warning(
            "native_event_skipped",
            extra={
                "org_id": settings.org_id,
                "kind": "session_commit_observation",
                "reason": EventSkipReason.REPOSITORY_IDENTITY_CONFLICT.value,
                "count": commit_conflicts,
            },
        )

    valid_total = sum(candidates for _, candidates, _ in counts)
    stored_total = sum(stored for _, _, stored in counts)
    duplicates_total = valid_total - stored_total
    skipped_map = {reason: skips[reason] for reason in sorted(skips, key=str)}
    fact_counts = {
        name: {
            "candidates": candidates,
            "stored": stored,
            "duplicates": candidates - stored,
        }
        for name, candidates, stored in counts
    }
    skipped_log = {reason.value: count for reason, count in skipped_map.items()}
    logger.info(
        "events_received org_id=%s events_received=%d stored=%d duplicates=%d"
        " skipped=%s fact_counts=%s",
        settings.org_id,
        len(envelope.events),
        stored_total,
        duplicates_total,
        json.dumps(skipped_log, sort_keys=True),
        json.dumps(fact_counts, sort_keys=True),
        extra={
            "org_id": settings.org_id,
            "events_received": len(envelope.events),
            "stored": stored_total,
            "duplicates": duplicates_total,
            "skipped": skipped_log,
            "fact_counts": fact_counts,
        },
    )
    return EventsIngestResponse(
        stored=stored_total,
        duplicates=duplicates_total,
        skipped=skipped_map,
    )
