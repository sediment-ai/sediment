# SPDX-License-Identifier: AGPL-3.0-or-later
"""
POST /v1/logs — OTLP/HTTP JSON receiver for coding-agent telemetry.

The path is fixed by the OTLP spec (``<endpoint>/v1/logs``), so no
``/ingest`` prefix. Translation lives in ``packages/capture`` (one
translator per agent, self-filtering by event name); this route walks each
translated fact into the store.
"""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from sediment_capture import parse_otlp_logs
from sediment_core import DeveloperDecision, FactStore
from starlette.concurrency import run_in_threadpool

from ..config import settings
from ..deps import get_store, verify_ingest_token
from ..ingest_envelopes import OTLPExportLogsResponse

logger = logging.getLogger("sediment.api.otlp")
router = APIRouter(tags=["otlp"])


@router.post("/v1/logs")
async def ingest_otlp_logs(
    request: Request,
    _: None = Depends(verify_ingest_token),
    store: FactStore = Depends(get_store),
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

    capture = parse_otlp_logs(payload, org_id=settings.org_id)
    stored = await run_in_threadpool(_store_decisions, store, capture.decisions)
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
    # A later storage failure leaves no completed receipt. Database dedup
    # accounts for a committed prefix on replay.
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


def _store_decisions(store: FactStore, decisions: list[DeveloperDecision]) -> int:
    """Store one translated OTLP request outside the event loop."""
    return sum(store.store_decisions(decisions))
