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
from itertools import islice

from fastapi import APIRouter, Depends, HTTPException, Request
from sediment_capture import OTLPCaptureResult, parse_otlp_logs
from sediment_core import AttestationSource, FactStore, SessionFactReceipt
from starlette.concurrency import run_in_threadpool


from ..config import settings
from ..deps import get_store, require_ingest, verify_token, CredentialIdentity
from ..ingest_envelopes import OTLPExportLogsResponse
from . import BODY_TOO_LARGE, DATABASE_UNAVAILABLE

logger = logging.getLogger("sediment.api.otlp")

router = APIRouter(tags=["otlp"])


@router.post(
    "/v1/logs",
    summary="External vendor OTLP log records (Claude Code, Codex and Copilot).",
    description=(
        "Stores Copilot decisions and retention scores, and each half of a Claude Code "
        "or Codex tool call. The halves can arrive in any order, in separate exports and "
        "at different API processes, with the same credential. The response follows the "
        "PostgreSQL commit. "
        "Returns `{}` — the empty OTLP/HTTP JSON `ExportLogsServiceResponse`, which "
        "means full success. Per-record dedup is invisible to the exporter: a "
        "redelivered record is counted in the server log, never reported back."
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
        422: {
            "description": (
                "A top-level field tries to set verified request metadata, such as "
                "`org_id` or `source`."
            )
        },
    },
)
async def ingest_otlp_logs(
    request: Request,
    source: AttestationSource = Depends(require_ingest("ingest:client")),
    store: FactStore = Depends(get_store),
    identity: CredentialIdentity = Depends(verify_token),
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

    if {
        "attestation",
        "authority",
        "tenant",
        "org_id",
        "origin",
        "source",
    } & payload.keys():
        raise HTTPException(
            status_code=422, detail="OTLP cannot set verified request metadata"
        )

    def store_export():
        capture = parse_otlp_logs(
            payload, org_id=settings.org_id, client_id=identity.client_id
        )
        return capture, _store_translated(store, capture, source)

    # Acknowledge only after PostgreSQL commits every Fact in the export.
    capture, receipts = await run_in_threadpool(store_export)
    record_counts = {
        "received": capture.records_received,
        "translated": capture.records_translated,
        "untranslated": capture.records_untranslated,
        "malformed": capture.records_malformed,
    }
    fact_counts = {
        name: {
            "candidates": len(rows),
            "stored": sum(row.stored for row in rows),
            "duplicates": sum(not row.stored and not row.conflict for row in rows),
            "conflicts": sum(row.conflict for row in rows),
        }
        for name, rows in receipts.items()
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


def _store_translated(
    store: FactStore, capture: OTLPCaptureResult, source: AttestationSource
) -> dict[str, list[SessionFactReceipt]]:
    """Store one translated external OTLP batch outside the event loop."""
    batches = {
        "developer_decisions": capture.decisions,
        "vendor_retention_observations": capture.vendor_retention_observations,
        "tool_call_observations": capture.tool_call_observations,
    }
    receipts = iter(
        store.store_session_facts(
            [fact for facts in batches.values() for fact in facts], source=source
        )
    )
    return {name: list(islice(receipts, len(facts))) for name, facts in batches.items()}
