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
from sediment_core import AttestationSource, FactStore, RepositoryIdentityConflict
from starlette.concurrency import run_in_threadpool


from ..config import settings
from ..deps import get_store, require_ingest
from ..ingest_envelopes import EventsIngestResponse
from . import BODY_TOO_LARGE, DATABASE_UNAVAILABLE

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


def _store_native_facts(
    store: FactStore, validated: NativeEventsResult, source: AttestationSource
) -> tuple[list[tuple[str, int, int]], int, int]:
    """Return per-type counts without conflicts, then the two conflict totals."""
    commit_stored = 0
    commit_conflicts = 0
    for observation in validated.session_commit_observations:
        try:
            if store.store_session_commit_observation(observation, source=source):
                commit_stored += 1
        except RepositoryIdentityConflict:
            commit_conflicts += 1
    session_groups = (
        ("developer_decisions", validated.decisions),
        ("edit_observations", validated.edit_observations),
        ("rejected_edits", validated.rejected_edits),
        ("retry_linkages", validated.retry_linkages),
    )
    all_session_facts = [fact for _, group in session_groups for fact in group]
    all_receipts = store.store_session_facts(all_session_facts, source=source)
    counts = []
    event_conflicts = 0
    offset = 0
    for name, facts in session_groups:
        receipts = all_receipts[offset : offset + len(facts)]
        offset += len(facts)
        conflicts = sum(receipt.conflict for receipt in receipts)
        event_conflicts += conflicts
        counts.append(
            (
                name,
                len(receipts) - conflicts,
                sum(receipt.stored for receipt in receipts),
            )
        )
    counts.append(
        (
            "session_commit_observations",
            len(validated.session_commit_observations) - commit_conflicts,
            commit_stored,
        )
    )
    return counts, event_conflicts, commit_conflicts


@router.post(
    "/v1/events",
    response_model_exclude_none=True,
    summary="Native typed batch ingest for first-party Sediment clients.",
    description=(
        "Ingest a strict versioned batch of first-party Sediment Fact events."
        "\n\n"
        '`{"stored": <int>, "duplicates": <int>, "skipped": {"<reason>": <int>}}`. '
        "Send `Sediment-Events-Receipt: 2` to include the `retryable_skips` count. "
        "Accepts `schema_version: 1` and a bounded `events` list discriminated by "
        "`kind` (`developer_decision`, `edit_observation`, `rejected_edit`, "
        "`retry_linkage`, or `session_commit_observation`). Malformed envelopes "
        "return 422; individual invalid or conflicting items fail soft and count "
        "under the closed `EventSkipReason` vocabulary without dropping valid "
        "siblings. Only "
        "`unsupported_kind` can be retried, because a newer server can accept the kind. "
        "Tenancy binds to `SEDIMENT_ORG_ID`, never to the request."
    ),
    responses=BODY_TOO_LARGE | DATABASE_UNAVAILABLE,
)
async def ingest_events(
    request: Request,
    source: AttestationSource = Depends(require_ingest("ingest:client")),
    store: FactStore = Depends(get_store),
) -> EventsIngestResponse:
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
    counts, event_conflicts, commit_conflicts = await run_in_threadpool(
        _store_native_facts, store, validated, source
    )

    skips = validated.skips
    if event_conflicts:
        skips[EventSkipReason.SOURCE_EVENT_CONFLICT] += event_conflicts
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
        retryable_skips=(
            sum(n for reason, n in skips.items() if reason.retryable)
            if request.headers.get("Sediment-Events-Receipt") == "2"
            else None
        ),
    )
