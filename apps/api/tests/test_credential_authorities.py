# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every bearer door enforces the configured credential authority."""

import json
from types import SimpleNamespace

import pytest
from pathlib import Path
from pydantic import SecretStr

from sediment_api.config import Settings, settings, IngestCredential
from sediment_core.store import AttestationSource
from sediment_api.deps import get_store
from sediment_api.main import app

INGEST = {
    "/ingest/gateway": (
        "gateway",
        AttestationSource.GATEWAY,
        "store_inference_call_receipt",
    ),
    "/ingest/ci": ("ci", AttestationSource.CI, "store_ci_outcome_receipt"),
    "/ingest/compute": (
        "compute",
        AttestationSource.PLATFORM,
        "store_compute_allocation_receipt",
    ),
    "/v1/logs": ("client", AttestationSource.CLIENT, "store_session_facts"),
    "/v1/events": (
        "client",
        AttestationSource.CLIENT,
        "store_session_commit_observation",
    ),
}
TOKENS = {
    "client": "alice-capture-secret",
    "legacy": "legacy-capture-secret",
    "operator": "operator-private-secret",
    "retrieval": "retrieval-private-secret",
    "unknown": "unknown-token",
    "revoked": "retired-token",
    **{
        scope: f"test-{scope}-credential-3a7e-9d21"
        for scope in ("gateway", "ci", "compute")
    },
}


def auth(name):
    return {"Authorization": f"Bearer {TOKENS[name]}"}


BEARER_ROUTES = [
    (method, path)
    for path, item in app.openapi()["paths"].items()
    for method, operation in item.items()
    if any(p.get("name") == "authorization" for p in operation.get("parameters", []))
]


@pytest.fixture
def credentials(monkeypatch):
    for name, token in (
        ("alice", TOKENS["client"]),
        ("bob", "bob-capture-secret"),
        ("retired", TOKENS["revoked"]),
    ):
        monkeypatch.setitem(
            settings.ingest_tokens,
            name,
            IngestCredential(scope="ingest:client", token=SecretStr(token)),
        )
    monkeypatch.delitem(settings.ingest_tokens, "retired")
    monkeypatch.setattr(settings, "operator_token", SecretStr(TOKENS["operator"]))
    monkeypatch.setattr(settings, "api_bearer_token", TOKENS["legacy"])
    monkeypatch.setattr(settings, "retrieval_token", SecretStr(TOKENS["retrieval"]))
    monkeypatch.setattr(settings, "retrieval_session_id", "source-session")
    return settings


@pytest.mark.parametrize("route", BEARER_ROUTES, ids=lambda route: route[1])
def test_every_bearer_route_enforces_authority(client, credentials, route):
    method, path = route
    for name in TOKENS:
        response = client.request(method, path, headers=auth(name), json={})
        if name in {"unknown", "revoked"}:
            assert response.status_code == 401
        elif path == "/v1/me":
            assert response.status_code == 200
            expected = (
                name
                if name in {"operator", "retrieval"}
                else "ingest:" + ("client" if name == "legacy" else name)
            )
            assert response.json()["authority"] == expected
            assert TOKENS[name] not in response.text
        elif path in INGEST:
            if ("client" if name == "legacy" else name) == INGEST[path][0]:
                assert response.status_code not in {401, 403}
            else:
                assert response.status_code == 403
        elif name == "operator" or (
            name == "retrieval" and path.startswith("/query/context")
        ):
            assert response.status_code not in {401, 403}
        else:
            assert response.status_code == 403


def _claims():
    fixtures = Path(__file__).resolve().parents[3] / "packages/capture/tests/fixtures"
    repo = {
        "repository_provider": "github",
        "repository_host": "github.com",
        "repository_id": "42",
        "repo": "acme/project",
        "commit_sha": "a" * 40,
    }
    return {
        "/ingest/gateway": {
            "provider": "litellm",
            "session_id": "scope-session",
            "payload": json.loads(
                (fixtures / "litellm_standard_logging_object.json").read_text()
            ),
        },
        "/ingest/ci": dict(
            repo, provider="github_actions", run_id="42", branch="main", result="passed"
        ),
        "/ingest/compute": {
            "session_id": "scope-session",
            "allocation_source": "randomized",
            "cpu_millicores": 1000,
            "occurred_at": "2026-10-01T12:00:00Z",
        },
        "/v1/logs": json.loads(
            (fixtures / "otlp/codex/accept_apply_patch.json").read_text()
        ),
        "/v1/events": {
            "schema_version": 1,
            "events": [
                dict(
                    repo,
                    kind="session_commit_observation",
                    session_id="scope-session",
                )
            ],
        },
    }


@pytest.mark.parametrize("path", INGEST)
def test_valid_claims_only_reach_storage_with_verified_source(
    client, credentials, monkeypatch, path
):
    scope, source, method = INGEST[path]
    store = app.state.fact_store
    original = getattr(store, method)
    received = []

    def record(value, **kwargs):
        received.append(kwargs["source"])
        return original(value, **kwargs)

    monkeypatch.setattr(store, method, record)
    payload = _claims()[path]
    for name in TOKENS:
        if name == scope or (scope == "client" and name == "legacy"):
            continue
        response = client.post(path, headers=auth(name), json=payload)
        assert response.status_code == (401 if name in {"unknown", "revoked"} else 403)
    inventory = store.count_fact_inventory(credentials.org_id)
    assert inventory["sessions"] == 0
    assert not any(item["total"] for item in inventory["tables"].values())
    assert not received
    response = client.post(path, headers=auth(scope), json=payload)
    assert response.status_code == 200
    # One OTLP batch can write more than one Fact type.
    assert set(received) == {source}
    assert any(
        item["total"]
        for item in store.count_fact_inventory(credentials.org_id)["tables"].values()
    )


def test_payload_cannot_upgrade_origin_or_choose_tenant(client, credentials):
    claims = _claims()
    for field in ("attestation", "origin", "authority", "tenant", "org_id", "source"):
        for path in INGEST:
            body = {**claims[path], field: "forge_hmac"}
            assert (
                client.post(path, headers=auth(INGEST[path][0]), json=body).status_code
                == 422
            )
        event = {**claims["/v1/events"]["events"][0], field: "forge_hmac"}
        response = client.post(
            "/v1/events",
            headers=auth("client"),
            json={"schema_version": 1, "events": [event]},
        )
        assert response.json()["stored"] == 0
    inventory = app.state.fact_store.count_fact_inventory(credentials.org_id)
    assert not any(item["total"] for item in inventory["tables"].values())


def test_named_clients_revoke_independently_and_legacy_has_no_read_authority(
    client, credentials, monkeypatch
):
    assert (
        client.get(
            "/v1/me", headers={"Authorization": "Bearer alice-capture-secret"}
        ).json()["client_id"]
        == "alice"
    )
    monkeypatch.setattr(
        credentials, "ingest_tokens", {"bob": credentials.ingest_tokens["bob"]}
    )
    assert (
        client.get(
            "/v1/me", headers={"Authorization": "Bearer alice-capture-secret"}
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/v1/me", headers={"Authorization": "Bearer bob-capture-secret"}
        ).json()["authority"]
        == "ingest:client"
    )
    assert (
        client.get(
            "/v1/facts", headers={"Authorization": "Bearer legacy-capture-secret"}
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/v1/me", headers={"Authorization": "Bearer operator-private-secret"}
        ).json()["authority"]
        == "operator"
    )


@pytest.mark.parametrize("dev_mode", [True, False])
@pytest.mark.parametrize(
    "entry",
    [
        "unclassified-secret",
        {},
        {"scope": "ingest", "token": "private"},
        {"scope": "ingest:gateway", "token": ""},
        {"scope": "ingest:ci", "token": "private", "extra": "hidden"},
        {"scope": ["ingest:client", "ingest:ci"], "token": "private"},
        *[
            {"scope": "ingest:compute", "token": token}
            for token in (
                "operator-private",
                "client-private",
                "webhook-private",
                "gateway-private",
            )
        ],
    ],
)
def test_invalid_or_ambiguous_grants_never_echo_inputs(dev_mode, entry):
    with pytest.raises(ValueError) as failure:
        Settings(
            _env_file=None,
            dev_mode=dev_mode,
            operator_token="operator-private",
            api_bearer_token="client-private",
            github_webhook_secret="webhook-private",
            ingest_tokens={
                "new": entry,
                "sender": {"scope": "ingest:gateway", "token": "gateway-private"},
            },
        )
    assert "private" not in str(failure.value)
    assert "hidden" not in str(failure.value)


def test_production_requires_strong_named_credentials():
    for grants in ({}, {"client": {"scope": "ingest:client", "token": "changeme"}}):
        config = Settings(
            _env_file=None, dev_mode=False, ingest_tokens=grants, api_bearer_token=""
        )
        assert config.validate_production_security()


def test_ingest_map_validation_errors_never_echo_secret(monkeypatch):
    monkeypatch.setenv(
        "SEDIMENT_INGEST_TOKENS", json.dumps({"": "sentinel-secret-never-print"})
    )
    with pytest.raises(ValueError) as failure:
        Settings(
            _env_file=None, org_id="acme", database_url="postgresql://localhost/db"
        )
    assert "sentinel-secret-never-print" not in str(failure.value)


@pytest.mark.parametrize(
    "raw",
    [
        '{"a":"hidden-first","a":"hidden-second"}',
        '{"a":"hidden-first",',
        '["hidden-first"]',
        '{"a":{"token":"hidden-first","scope":"ingest:ci","scope":"ingest:client"}}',
    ],
)
def test_malformed_or_duplicate_client_map_has_sanitized_errors(monkeypatch, raw):
    monkeypatch.setenv("SEDIMENT_INGEST_TOKENS", raw)
    with pytest.raises(ValueError) as failure:
        Settings(
            _env_file=None, org_id="acme", database_url="postgresql://localhost/db"
        )
    assert "hidden-first" not in str(failure.value)
    assert "hidden-second" not in str(failure.value)


def test_production_lifespan_rejects_bootstrap_database_identity(
    postgres_database_url, monkeypatch
):
    from fastapi.testclient import TestClient
    from sediment_core.postgres_roles import DatabasePrivilegeError
    from sediment_api.config import settings

    monkeypatch.setattr(settings, "database_url", SecretStr(postgres_database_url))
    monkeypatch.setattr(settings, "dev_mode", False)
    with pytest.raises(DatabasePrivilegeError, match="sediment_runtime"):
        with TestClient(app):
            pytest.fail("privileged database identity reached serving state")


@pytest.mark.parametrize("token", ["bad\x7fsecret", "bad\ud800secret", "badésecret"])
@pytest.mark.parametrize(
    "field", ["operator_token", "ingest_tokens", "api_bearer_token"]
)
def test_production_bearer_credentials_must_fit_http_headers(field, token):
    values = {
        "org_id": "acme",
        "database_url": "postgresql://localhost/db",
        "operator_token": "operator-secret",
        "ingest_tokens": {
            "capture": {"scope": "ingest:client", "token": "capture-secret"}
        },
        "api_bearer_token": "",
        "github_webhook_secret": "webhook-secret",
    }
    if field == "ingest_tokens":
        values[field]["capture"]["token"] = token
        with pytest.raises(ValueError):
            Settings(_env_file=None, **values)
        return
    values[field] = token
    config = Settings(_env_file=None, **values)
    assert config.validate_production_security()


@pytest.mark.parametrize(
    "route,event",
    [
        ("push", "push"),
        ("ci", "workflow_run"),
        ("repository", "repository"),
        ("pull-request", "pull_request"),
    ],
)
def test_bearer_cannot_replace_a_signature(client, credentials, route, event):
    for name in TOKENS:
        response = client.post(
            f"/ingest/github/{route}",
            headers={**auth(name), "X-GitHub-Event": event},
            json={},
        )
        assert response.status_code == 401
    inventory = app.state.fact_store.count_fact_inventory(credentials.org_id)
    assert not any(item["total"] for item in inventory["tables"].values())


def test_routes_receive_a_store_that_requires_a_source(client):
    store = get_store(SimpleNamespace(app=app))
    with pytest.raises(ValueError, match="verified source"):
        store.store_push(object())
