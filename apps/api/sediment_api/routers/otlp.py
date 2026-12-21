# SPDX-License-Identifier: AGPL-3.0-or-later
"""
POST /v1/logs — OTLP/HTTP JSON receiver for external coding-agent telemetry.

The path is fixed by the OTLP spec (``<endpoint>/v1/logs``), so no
``/ingest`` prefix. Translation lives in ``packages/capture`` (one external
vendor translator per agent, self-filtering by event name); first-party
Sediment clients post native JSON to ``POST /v1/events`` instead.
"""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from sediment_capture import (
    CodexShellPatchCorrelator,
    has_first_party_sediment_records,
    parse_otlp_logs,
)
from sediment_core import DeveloperDecision, FactStore
from starlette.concurrency import run_in_threadpool

from ..config import settings
from ..deps import (
    CredentialIdentity,
    get_codex_shell_patch_correlator,
    get_store,
    verify_ingest_token,
)
from ..ingest_envelopes import OTLPExportLogsResponse
from . import BODY_TOO_LARGE, DATABASE_UNAVAILABLE

logger = logging.getLogger("sediment.api.otlp")

router = APIRouter(tags=["otlp"])


@router.post(
    "/v1/logs",
    summary="External vendor OTLP log records (Claude Code, Codex, and Copilot Developer decisions).",
    description=(
        "Returns `{}` — the empty OTLP/HTTP JSON `ExportLogsServiceResponse`, which "
        "means full success. Per-record dedup is invisible to the exporter: a "
        "redelivered record is counted in the server log, never reported back. "
        "Codex shell-wrapped `apply_patch` (`exec_command`) decision and result "
        "records split across exports are paired in a bounded, short-lived "
        "in-memory buffer scoped per credential and Session within the receiving "
        "API process."
    ),
    responses=BODY_TOO_LARGE
    | DATABASE_UNAVAILABLE
    | {
        400: {
            "description": (
                "The body is not JSON, or not a JSON object — 400 so the exporter drops it "
                "instead of retrying."
            )
        },
        409: {
            "description": (
                "The batch contains a first-party `sediment.tool_decision`, "
                "`sediment.edit_observation`, `sediment.rejected_edit`, or "
                "`sediment.retry_linkage` record. Nothing is stored."
            )
        },
    },
)
async def ingest_otlp_logs(
    request: Request,
    identity: CredentialIdentity = Depends(verify_ingest_token),
    store: FactStore = Depends(get_store),
    correlator: CodexShellPatchCorrelator = Depends(get_codex_shell_patch_correlator),
) -> OTLPExportLogsResponse:
    try:
        payload = await request.json()
    except HTTPException:
        # The body-size middleware's 413 surfaces inside the read — it must
        # stay a 413, not collapse into the 400 below.
        raise
    except Exception as exc:
        # Malformed body: 400 so the exporter drops it rather than retrying.
        raise HTTPException(status_code=400, detail="invalid OTLP/JSON body") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="OTLP body must be a JSON object")
    # Empty ExportLogsServiceResponse means full success. A retired first-party
    # record must not get that body: delivery would acknowledge it and delete
    # the queued evidence.
    if has_first_party_sediment_records(payload):
        raise HTTPException(
            status_code=409,
            detail="first-party OTLP records are not accepted on /v1/logs",
        )

    with correlator.batch(
        org_id=settings.org_id,
        credential=(identity.authority, identity.client_id),
    ) as shell_patch_batch:
        capture = parse_otlp_logs(
            payload,
            org_id=settings.org_id,
            codex_shell_patch_batch=shell_patch_batch,
        )
        stored = await run_in_threadpool(
            _store_translated_decisions, store, capture.decisions
        )
    record_counts = {
        "received": capture.records_received,
        "translated": capture.records_translated,
        "untranslated": capture.records_untranslated,
        "malformed": capture.records_malformed,
    }
    fact_counts = {
        "developer_decisions": {
            "candidates": len(capture.decisions),
            "stored": stored,
            "duplicates": len(capture.decisions) - stored,
        }
    }
    logger.info(
        "otlp_logs_received org_id=%s record_counts=%s malformed_containers=%d"
        " fact_counts=%s",
        settings.org_id,
        json.dumps(record_counts, sort_keys=True),
        capture.malformed_containers,
        json.dumps(fact_counts, sort_keys=True),
        extra={
            "org_id": settings.org_id,
            "record_counts": record_counts,
            "malformed_containers": capture.malformed_containers,
            "fact_counts": fact_counts,
        },
    )
    # Empty ExportLogsServiceResponse = full success (OTLP/HTTP JSON).
    return OTLPExportLogsResponse()


def _store_translated_decisions(
    store: FactStore,
    decisions: list[DeveloperDecision],
) -> int:
    """Store one translated external OTLP decision batch outside the event loop."""
    return sum(store.store_decisions(decisions))
