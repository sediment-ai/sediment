# SPDX-License-Identifier: AGPL-3.0-or-later
"""POST /v1/events — native Fact batches from first-party hooks."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sediment_core import FactStore

from ..config import settings
from ..deps import get_store, verify_ingest_token
from ..ingest_envelopes import NativeEventsReceipt
from ..native_events import NativeEventsEnvelope, accept_native_events

router = APIRouter(tags=["events"])


@router.post("/v1/events")
def ingest_native_events(
    envelope: NativeEventsEnvelope,
    _: None = Depends(verify_ingest_token),
    store: FactStore = Depends(get_store),
) -> NativeEventsReceipt:
    return accept_native_events(envelope, store, org_id=settings.org_id)
