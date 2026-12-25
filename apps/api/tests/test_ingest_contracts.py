# SPDX-License-Identifier: AGPL-3.0-or-later
"""HTTP contract pins that used to live as AGENTS.md API Conventions prose.

OpenAPI + ``test_ingest_envelopes.py`` own envelope shapes. This module pins
auth and malformed-body status codes for ingest doors so agents do not need
the duplicated bullet list.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sediment_capture import sign_payload

from sediment_api.config import settings

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURES = REPO_ROOT / "packages/capture/tests/fixtures"

BEARER_INGEST = (
    "/ingest/gateway",
    "/ingest/ci",
    "/ingest/compute",
    "/v1/logs",
    "/v1/events",
)
WEBHOOK_INGEST = (
    "/ingest/github/push",
    "/ingest/github/ci",
    "/ingest/github/pull-request",
    "/ingest/github/repository",
)


def _bearer(token: str | None = None) -> dict[str, str]:
    value = settings.api_bearer_token if token is None else token
    return {"Authorization": f"Bearer {value}"}


@pytest.mark.parametrize("path", BEARER_INGEST)
def test_bearer_ingest_rejects_missing_and_wrong_token(
    client: TestClient, path: str
) -> None:
    assert client.post(path, json={}).status_code == 401
    assert (
        client.post(path, json={}, headers=_bearer("not-the-token")).status_code == 401
    )


@pytest.mark.parametrize("path", WEBHOOK_INGEST)
def test_webhook_ingest_rejects_bad_signature(client: TestClient, path: str) -> None:
    body = b"{}"
    response = client.post(
        path,
        content=body,
        headers={
            "X-Hub-Signature-256": "sha256=" + ("ab" * 32),
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": "contract-bad-sig",
            "Content-Type": "application/json",
        },
    )
    assert response.status_code == 401


def test_gateway_malformed_body_is_422_not_500(client: TestClient) -> None:
    response = client.post(
        "/ingest/gateway",
        json={"provider": "litellm", "session_id": "sess", "payload": "not-an-object"},
        headers={"Authorization": "Bearer test-gateway-credential-3a7e-9d21"},
    )
    assert response.status_code == 422
    assert response.status_code != 500


def test_otlp_malformed_body_is_400_not_500(client: TestClient) -> None:
    # Non-object JSON is 400 so OTLP exporters drop it instead of retrying
    # (routers/otlp.py; docs/reference/api.md POST /v1/logs).
    response = client.post("/v1/logs", json=["not", "otlp"], headers=_bearer())
    assert response.status_code == 400


def test_events_malformed_envelope_is_422_not_500(client: TestClient) -> None:
    response = client.post(
        "/v1/events",
        json={"schema_version": 1, "events": "not-a-list"},
        headers=_bearer(),
    )
    assert response.status_code == 422


def test_github_push_wrong_event_skips_with_200(client: TestClient) -> None:
    body = b'{"zen":"ok"}'
    response = client.post(
        "/ingest/github/push",
        content=body,
        headers={
            "X-Hub-Signature-256": sign_payload(body, settings.github_webhook_secret),
            "X-GitHub-Event": "ping",
            "X-GitHub-Delivery": "contract-skip",
            "Content-Type": "application/json",
        },
    )
    assert response.status_code == 200
    assert response.json() == {"skipped": True, "reason": "not a push event"}


def test_gateway_duplicate_redelivery_reports_stored_false(client: TestClient) -> None:
    payload = json.loads(
        (FIXTURES / "litellm_standard_logging_object.json").read_text()
    )
    body = {
        "provider": "litellm",
        "session_id": "sess-contract-dup",
        "payload": payload,
    }
    first = client.post(
        "/ingest/gateway",
        json=body,
        headers={"Authorization": "Bearer test-gateway-credential-3a7e-9d21"},
    )
    again = client.post(
        "/ingest/gateway",
        json=body,
        headers={"Authorization": "Bearer test-gateway-credential-3a7e-9d21"},
    )
    assert first.status_code == 200
    assert again.status_code == 200
    assert first.json()["stored"] is True
    assert again.json() == {"fact_id": first.json()["fact_id"], "stored": False}
