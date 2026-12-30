# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Read-only v1 endpoints for the remote CLI (ADR 0001).

GET /v1/me     — auth probe: which tenant does this bearer token serve, and
                 what API version (the same string /health reports).  The
                 CLI uses it to validate ``sediment login`` and to warn on
                 version skew between client and server.

GET /v1/facts  — the counts ``sediment facts`` prints (``cmd_facts``), as
                 JSON.  Presentation-only: COUNT(*) through ``FactStore``'s
                 quarantine-excluding defaults; no derivation output is
                 computed or persisted.

GET /v1/facts/session/{session_id} — counts for one session, used to verify
                 a client's own writes without trusting unrelated org totals.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sediment_core import FactStore, NonEmptyId
from sediment_derive import read_developer_decisions

from .. import __version__
from ..config import settings
from ..deps import CredentialIdentity, get_store, verify_operator_token, verify_token
from . import DATABASE_UNAVAILABLE

router = APIRouter(tags=["v1"])


@router.get(
    "/me",
    summary="Auth probe: tenant, version, authority, and configured client.",
    description=(
        "Auth probe for `sediment login`: the deployment's tenant and the API "
        "version, reported verbatim so the client can detect skew."
        "\n\n"
        '`{"org_id": "<tenant>", "version": "<api version>", "authority": "<ingest:client, ingest:gateway, ingest:ci, ingest:compute, '
        'operator, or retrieval>", "client_id": "<configured client>"}`. Retrieval '
        "authority also receives source_session_id under singleton configuration or "
        "sorted source_session_ids under plural configuration. These identifiers "
        "never select tenancy."
    ),
)
def me(identity: CredentialIdentity = Depends(verify_token)) -> dict[str, object]:
    result = {
        "org_id": settings.org_id,
        "version": __version__,
        "authority": identity.authority,
        "client_id": identity.client_id,
    }
    if identity.authority == "retrieval":
        if settings.retrieval_session_ids is not None:
            result["source_session_ids"] = list(settings.context_session_ids)
        else:
            result["source_session_id"] = settings.retrieval_session_id
    return result


@router.get(
    "/facts",
    summary="Fact counts per table, total, and visible.",
    description=(
        'One entry per `FactTable`: total rows and the derivation-facing ("visible" '
        "= not quarantined) count. The Session count includes only Sessions with "
        "at least one visible Fact, the same count that "
        "`sediment facts` prints."
        "\n\n"
        '`{"sessions": <int>, "tables": {"<table>": {"total": <int>, "visible": '
        '<int>}}, "quarantine_revision": <int>}`. `quarantine_revision` is the org\'s '
        "provenance token: the numeric quarantine-log high-water mark. It is `0` "
        "before the first Quarantine record and increases on quarantine and release."
    ),
    responses=DATABASE_UNAVAILABLE,
)
def facts(
    _: None = Depends(verify_operator_token),
    store: FactStore = Depends(get_store),
) -> dict[str, object]:
    # quarantine_revision is the org's provenance high-water mark (MAX
    # quarantine-log rowid, 0 when none) — already an int from the store.
    return store.count_fact_inventory(settings.org_id)


@router.get(
    "/facts/session/{session_id}",
    summary="Session-scoped fact counts for write verification.",
    description=(
        '`{"session_id": "<session id>", "tables": {"<session table>": {"total": '
        '<int>, "visible": <int>}}}`. The tables are inference calls, developer '
        "decisions, edit observations, rejected edits, retry linkages, vendor "
        "retention observations, Compute allocations and Session-to-commit "
        "observations. The "
        "demo command uses these counts so unrelated organization-wide facts "
        "cannot mask a dropped demo record."
    ),
    responses=DATABASE_UNAVAILABLE,
)
def session_facts(
    session_id: NonEmptyId,
    _: None = Depends(verify_operator_token),
    store: FactStore = Depends(get_store),
) -> dict[str, object]:
    return {
        "session_id": session_id,
        "tables": store.count_session_fact_inventory(settings.org_id, session_id),
    }


@router.get(
    "/facts/session/{session_id}/inference-calls",
    summary="Session-scoped Inference call fields for usage reconciliation.",
    description=(
        '`{"session_id": "<session id>", "inference_calls": [{"inference_call_id": '
        '"<id>", "model_call_id": "<id or null>", "gateway_provider": '
        '"<provider>", "model_provider": "<provider or null>", "model": "<model>", '
        '"input_tokens": <int or null>, "output_tokens": <int or null>, '
        '"duration_ms": <int or null>}]}`. Prompts, responses, raw provider '
        "payloads, and user identity are absent."
    ),
    responses=DATABASE_UNAVAILABLE
    | {409: {"description": "The Session exceeds the bounded reconciliation read."}},
)
def session_inference_calls(
    session_id: NonEmptyId,
    _: None = Depends(verify_operator_token),
    store: FactStore = Depends(get_store),
) -> dict[str, object]:
    try:
        calls = store.read_inference_call_reconciliation(settings.org_id, session_id)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {
        "session_id": session_id,
        "inference_calls": [
            {
                "inference_call_id": call.inference_call_id,
                "model_call_id": call.model_call_id,
                "gateway_provider": call.gateway_provider,
                "model_provider": call.model_provider,
                "model": call.model,
                "input_tokens": call.input_tokens,
                "output_tokens": call.output_tokens,
                "duration_ms": call.duration_ms,
            }
            for call in calls
        ],
    }


@router.get(
    "/facts/session/{session_id}/compatibility-evidence",
    summary="Session-scoped decision, Edit observation, and inference join fields.",
    description=(
        '`{"session_id": "<session id>", "inference_calls": [{"tool_call_ids": '
        '["<response tool-call id>"]}], "developer_decisions": [{"agent_harness": '
        '"<harness>", "verdict_kind": "<verdict>", "interaction_mode": "<mode>", '
        '"call_ref_kind": "<kind or null>", "call_ref_id": "<id or null>"}], '
        '"edit_observations": [{"agent_harness": "<harness>", "call_ref_kind": '
        '"<kind>", "call_ref_id": "<id>"}]}`. Captured content, '
        "raw payloads, paths, user identity, and Fact identifiers are absent."
    ),
    responses=DATABASE_UNAVAILABLE
    | {409: {"description": "The Session exceeds a bounded evidence read."}},
)
def session_compatibility_evidence(
    session_id: NonEmptyId,
    _: None = Depends(verify_operator_token),
    store: FactStore = Depends(get_store),
) -> dict[str, object]:
    try:
        with store.read_snapshot() as snapshot:
            calls = snapshot.read_compatibility_inference_evidence(
                settings.org_id, session_id
            )
            decisions = read_developer_decisions(
                snapshot,
                settings.org_id,
                include_raw=False,
                session_ids={session_id},
                limit=1000,
            ).decisions
            observations = snapshot.read_compatibility_edits(
                settings.org_id, session_id
            )
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {
        "session_id": session_id,
        "inference_calls": [
            {
                "tool_call_ids": call.tool_call_ids,
            }
            for call in calls
        ],
        "developer_decisions": [
            {
                "agent_harness": decision.agent_harness,
                "verdict_kind": decision.verdict_kind,
                "interaction_mode": decision.interaction_mode,
                "call_ref_kind": decision.call_ref_kind,
                "call_ref_id": decision.call_ref_id,
            }
            for decision in decisions
        ],
        "edit_observations": [
            {
                "agent_harness": observation.agent_harness,
                "call_ref_kind": observation.call_ref_kind,
                "call_ref_id": observation.call_ref_id,
            }
            for observation in observations
        ],
    }
