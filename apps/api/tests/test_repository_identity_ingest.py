# SPDX-License-Identifier: AGPL-3.0-or-later
"""Public authenticated capture preserves repository identity and receipts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from sediment_capture import sign_payload
from sediment_core import FactStore
from sqlalchemy.exc import OperationalError

FIXTURES = Path(__file__).resolve().parents[3] / "packages/capture/tests/fixtures"
IDENTITY = {
    "repository_provider": "github",
    "repository_host": "github.com",
    "repository_id": "186853002",
}


def _payload(kind):
    if kind == "repository":
        return {
            "action": "renamed",
            "repository": {"id": 186853002, "full_name": "acme/new"},
            "changes": {"repository": {"name": {"from": "old"}}},
        }
    name = "pull_request" if kind.startswith("pull_request") else kind
    payload = json.loads((FIXTURES / f"github_{name}.json").read_text())
    payload["repository"]["id"] = 186853002
    if kind.startswith("pull_request"):
        payload["pull_request"]["head"]["repo"]["id"] = 186853003
        if kind == "pull_request_revision":
            payload["action"] = "opened"
    return payload


def _post(client, kind, payload, *, delivery="delivery-1", valid=True, secret=None):
    from sediment_api.config import settings

    event = "pull_request" if kind.startswith("pull_request") else kind
    route = {"workflow_run": "ci", "pull_request": "pull-request"}.get(event, event)
    body = json.dumps(payload).encode()
    headers = {
        "X-GitHub-Event": event,
        "Host": "spoofed.example.test",
        "X-Forwarded-Host": "spoofed.example.test",
        "X-Hub-Signature-256": sign_payload(
            body, (secret or settings.github_webhook_secret) if valid else "incorrect"
        ),
    }
    if delivery is not None:
        headers["X-GitHub-Delivery"] = delivery
    return client.post(f"/ingest/github/{route}", content=body, headers=headers)


def _facts(kind):
    from sediment_api.config import settings
    from sediment_api.main import app

    method = {
        "push": "read_pushes",
        "workflow_run": "read_ci_outcomes",
        "pull_request_merge": "read_pull_request_merges",
        "pull_request_revision": "read_pull_request_revisions",
        "repository": "read_repository_renames",
    }[kind]
    return getattr(app.state.fact_store, method)(settings.org_id)


@pytest.mark.parametrize(
    "kind",
    [
        "push",
        "workflow_run",
        "pull_request_merge",
        "pull_request_revision",
        "repository",
    ],
)
def test_signed_capture_uses_configured_host_and_retained_receipt(
    client, monkeypatch, kind
):
    from sediment_api.config import settings

    monkeypatch.setattr(settings, "mirror_path", None)
    monkeypatch.setattr(settings, "github_host", "github.example.test")
    payload = json.loads(
        json.dumps(_payload(kind))
        .replace("api.github.com", "github.com")
        .replace("github.com", settings.github_host)
    )
    from sediment_core.store import AttestationSource
    from sediment_api.main import app

    store = app.state.fact_store
    method = (
        "store_"
        + {"workflow_run": "ci_outcome", "repository": "repository_rename"}.get(
            kind, kind
        )
        + "_receipt"
    )
    original = getattr(store, method)

    def signed(fact, *, source):
        assert source is AttestationSource.FORGE
        return original(fact, source=source)

    monkeypatch.setattr(store, method, signed)
    first = _post(client, kind, payload)
    assert first.status_code == 200, first.text
    assert first.json()["stored"] is True
    [retained] = _facts(kind)
    second = _post(client, kind, payload)
    assert second.status_code == 200, second.text
    assert second.json() == {"fact_id": first.json()["fact_id"], "stored": False}
    assert _facts(kind) == [retained]
    assert retained.repository_host == "github.example.test"
    assert retained.repository_id == "186853002"
    if kind.startswith("pull_request"):
        assert retained.head_repository_id == "186853003"
    if kind == "repository":
        assert retained.occurred_at is None


def test_rename_storage_failure_is_retryable_without_mirror_work(
    client, monkeypatch, caplog
):
    from sediment_api.config import settings
    from sediment_api.routers import forge

    monkeypatch.setattr(settings, "mirror_path", "/private/mirror")

    def unavailable(*args, **kwargs):
        raise OperationalError(
            "private statement", {}, Exception("private database password")
        )

    def forbidden(*args, **kwargs):
        pytest.fail("mirror accessed before rename storage")

    monkeypatch.setattr(FactStore, "store_repository_rename_receipt", unavailable)
    monkeypatch.setattr(forge, "MirrorManager", forbidden)
    response = _post(client, "repository", _payload("repository"))
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "database_unavailable"
    assert "private database password" not in response.text + caplog.text
    assert _facts("repository") == []


@pytest.mark.parametrize(
    "kind",
    ["workflow_run", "pull_request_merge", "pull_request_revision", "repository"],
)
def test_conflicting_delivery_returns_closed_409(client, monkeypatch, kind):
    from sediment_api.config import settings

    monkeypatch.setattr(settings, "mirror_path", None)
    payload = _payload(kind)
    first = _post(client, kind, payload)
    assert first.status_code == 200
    if kind == "repository":
        payload["repository"]["full_name"] = "acme/conflicting"
    elif kind.startswith("pull_request"):
        payload["pull_request"]["head"]["repo"]["id"] = 186853099
    else:
        payload["repository"]["id"] = 186853099
    conflict = _post(client, kind, payload)
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "repository_identity_conflict"
    assert first.json()["fact_id"] not in conflict.text
    assert len(_facts(kind)) == 1


def test_repository_auth_precedes_skips_and_absent_delivery_stays_absent(client):
    for action in ("ping", {"private": "value"}):
        payload = _payload("repository")
        payload["action"] = action
        response = _post(client, "repository", payload, valid=False)
        assert response.status_code == 401
    first = _post(client, "repository", _payload("repository"), delivery=None)
    second = _post(client, "repository", _payload("repository"), delivery=None)
    assert first.json()["stored"] is second.json()["stored"] is True
    assert first.json()["fact_id"] != second.json()["fact_id"]
    assert all(f.source_event_id is None for f in _facts("repository"))


def _vendor_payload():
    return {
        "provider": "jenkins",
        "run_id": "run-42",
        "repo": "acme/new",
        "branch": "main",
        "commit_sha": "a" * 40,
        "result": "passed",
    }


def _vendor_post(client, payload):

    return client.post(
        "/ingest/ci",
        json=payload,
        headers={"Authorization": "Bearer test-ci-credential-3a7e-9d21"},
    )


def test_neutral_ci_identity_is_independent_authenticated_assertion(client):
    payload = {**_vendor_payload(), **IDENTITY}
    first = _vendor_post(client, payload)
    assert first.status_code == 200, first.text
    second = _vendor_post(client, payload)
    assert second.json() == {"fact_id": first.json()["fact_id"], "stored": False}
    [fact] = _facts("workflow_run")
    assert fact.provider.value == "jenkins"
    assert fact.repository_provider.value == "github"
    assert fact.repository_id == "186853002"


@pytest.mark.parametrize("missing", list(IDENTITY))
def test_neutral_ci_partial_identity_rejected_at_request_boundary(client, missing):
    payload = {**_vendor_payload(), **IDENTITY}
    payload.pop(missing)
    response = _vendor_post(client, payload)
    assert response.status_code == 422
    assert _facts("workflow_run") == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("repository_provider", "other"),
        ("repository_host", "https://github.com"),
        ("repository_id", True),
        ("repository_id", "01"),
        ("repository_id", "9" * 21),
    ],
)
def test_neutral_ci_invalid_complete_identity_is_rejected(client, field, value):
    payload = {**_vendor_payload(), **IDENTITY, field: value}
    response = _vendor_post(client, payload)
    assert response.status_code == 422
    assert _facts("workflow_run") == []


def test_neutral_ci_url_does_not_supply_absent_identity(client):
    response = _vendor_post(
        client,
        {**_vendor_payload(), "run_url": "https://github.com/acme/new/actions/runs/42"},
    )
    assert response.status_code == 422
    assert _facts("workflow_run") == []


@pytest.mark.parametrize(
    "kind", ["push", "workflow_run", "pull_request_merge", "pull_request_revision"]
)
@pytest.mark.parametrize(
    "bad_id, expected_reason",
    [
        (None, "repository_identity_absent"),
        ({"private": "malformed-id-content"}, "repository_identity_invalid"),
    ],
)
def test_signed_missing_or_invalid_repository_id_skips_with_closed_reason(
    client, monkeypatch, kind, bad_id, expected_reason, caplog
):
    from sediment_api.config import settings

    monkeypatch.setattr(settings, "mirror_path", None)
    payload = _payload(kind)
    if bad_id is None:
        payload["repository"].pop("id", None)
    else:
        payload["repository"]["id"] = bad_id
    response = _post(client, kind, payload)
    assert response.status_code == 200
    assert response.json() == {"skipped": True, "reason": expected_reason}
    assert _facts(kind) == []
    losses = [r for r in caplog.records if r.message == "repository_identity_declined"]
    assert len(losses) == 1
    assert losses[0].reason == expected_reason
    assert losses[0].count == 1
    assert "malformed-id-content" not in caplog.text


@pytest.mark.parametrize(
    "host",
    [
        "https://github.com",
        "github.com:443",
        "github.com.",
        "github..com",
        "",
        "github.com/path",
    ],
)
def test_github_host_is_validated_configuration(host):
    from sediment_api.config import Settings, settings

    with pytest.raises(ValidationError):
        Settings(**{**settings.model_dump(), "github_host": host})


@pytest.mark.parametrize(
    "kind",
    [
        "push",
        "workflow_run",
        "pull_request_merge",
        "pull_request_revision",
        "repository",
    ],
)
def test_forge_rejects_bad_signatures_and_conflicting_signed_hosts(client, kind):
    payload = _payload(kind)
    assert _post(client, kind, payload, valid=False).status_code == 401
    for key, value in (
        ("clone_url", "https://other.example/acme/x.git"),
        ("ssh_url", "git@other.example:acme/x.git"),
        ("host", "other.example"),
        ("url", "https://github.com.other.example/repos/acme/x"),
        ("html_url", "https://github.com@other.example/x"),
    ):
        body = {**payload, "repository": {**payload["repository"], key: value}}
        response = _post(client, kind, body)
        assert response.status_code == 403
        assert "other.example" not in response.text
    if kind.startswith("pull_request"):
        payload["pull_request"]["head"]["repo"]["html_url"] = "https://other.example/x"
        assert _post(client, kind, payload).status_code == 403
    if kind == "workflow_run":
        payload["workflow_run"]["html_url"] = "https://other.example/run"
        assert _post(client, kind, payload).status_code == 403
    assert _facts(kind) == []


FORGE_KINDS = ["push", "workflow_run", "pull_request_merge", "pull_request_revision"]


@pytest.mark.parametrize("kind", FORGE_KINDS)
def test_mirrored_repository_webhooks_are_stored(client, kind):
    payload = _payload(kind)
    payload["repository"]["mirror_url"] = "git://git.example.org/acme/x.git"
    response = _post(client, kind, payload)
    assert response.status_code == 200, response.text
    assert response.json()["stored"] is True


@pytest.mark.parametrize("kind", FORGE_KINDS)
def test_ghe_com_webhooks_use_the_tenant_api_and_ssh_forms(client, monkeypatch, kind):
    from sediment_api.config import settings

    host = "octocorp.ghe.com"
    monkeypatch.setattr(settings, "github_host", host)
    payload = json.loads(json.dumps(_payload(kind)).replace("github.com", host))
    payload["repository"].update(
        url=f"https://api.{host}/repos/acme/x", ssh_url=f"octocorp@{host}:acme/x.git"
    )
    for key, value in (
        ("url", "https://api.other.ghe.com/repos/acme/x"),
        ("html_url", f"https://api.{host}/acme/x"),
        ("ssh_url", f"other@{host}:acme/x.git"),
        ("ssh_url", "octocorp@other.ghe.com:acme/x.git"),
    ):
        body = {**payload, "repository": {**payload["repository"], key: value}}
        assert _post(client, kind, body).status_code == 403
    assert _facts(kind) == []
    response = _post(client, kind, payload)
    assert response.status_code == 200, response.text
    assert response.json()["stored"] is True


def test_misrouted_event_with_external_links_is_skipped(client):
    from sediment_api.config import settings

    body = json.dumps(
        {**_payload("push"), "target_url": "https://ci.example.org/1"}
    ).encode()
    response = client.post(
        "/ingest/github/push",
        content=body,
        headers={
            "X-GitHub-Event": "status",
            "X-Hub-Signature-256": sign_payload(body, settings.github_webhook_secret),
        },
    )
    assert response.status_code == 200
    assert response.json()["skipped"] is True


@pytest.mark.parametrize("kind", ["pull_request_merge", "pull_request_revision"])
def test_signed_deleted_fork_keeps_boundary(client, kind):
    payload = _payload(kind)
    payload["pull_request"]["head"]["repo"] = None
    assert _post(client, kind, payload).status_code == 200
    [fact] = _facts(kind)
    assert fact.head_repository_id is None and fact.head_repository_host is None


def test_signed_hosts_are_independent_and_urls_only_constrain(client, monkeypatch):
    from pydantic import SecretStr
    from sediment_api.config import settings

    host = "forge.example.test"
    secret = "second-host-webhook-secret"
    monkeypatch.setattr(settings, "github_webhook_secrets", {host: SecretStr(secret)})
    monkeypatch.setattr(settings, "mirror_path", None)
    public = _payload("push") | {"before": "0" * 40}
    private = json.loads(json.dumps(public).replace("github.com", host))
    assert _post(client, "push", private).status_code == 403
    assert _post(client, "push", public, secret=secret).status_code == 403
    assert not _facts("push")
    assert _post(client, "push", public).status_code == 200
    assert _post(client, "push", private, secret=secret).status_code == 200
    pushes = _facts("push")
    assert {p.repository_host for p in pushes} == {"github.com", host}
    assert all(p.before_sha is None and p.commit_shas == [p.after_sha] for p in pushes)


def test_signed_run_keeps_every_pr_and_ignores_updated_at(client):
    payload = _payload("workflow_run")
    payload["workflow_run"].update(
        pull_requests=[{"number": 20}, {"number": 4}, {"number": True}, {"number": 20}],
        updated_at="2026-01-02T00:00:00Z",
    )
    assert _post(client, "workflow_run", payload).status_code == 200
    [run] = _facts("workflow_run")
    assert run.pr_numbers == [4, 20] and run.occurred_at is None
