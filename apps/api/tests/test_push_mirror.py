# SPDX-License-Identifier: AGPL-3.0-or-later
"""POST /ingest/github/push → mirror refresh + attribution-derivation wiring
and derived artifacts.

Real bare remotes, real fetches (per AGENTS.md, no mocks). The contract
under test: the Push fact is stored exactly as before, the mirror refresh
runs only when SEDIMENT_MIRROR_PATH is set, the derivation trigger fires
after the refresh (a log line, not a cache — ADR 0001), and no mirror
failure — bad remote, policy rejection — ever surfaces as a 4xx/5xx
(ADR 0001: facts are the contract, the mirror is best-effort substrate).

Fixture repos set a local git identity before committing: CI runners have
none configured globally.
"""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sediment_capture import parse_push, sign_payload
from sediment_core import (
    ForgeProvider,
    GatewayProvider,
    InferenceCall,
    InferenceMessage,
    Push,
    TextPart,
)
from sediment_derive import MirrorManager
from sqlalchemy.exc import OperationalError

from sediment_api.config import settings
from sediment_api.main import app
from sediment_api.routers import forge

REPO = "acme-corp/backend-service"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


def _make_remote(tmp_path: Path) -> tuple[Path, str]:
    """A work repo with one commit, pushed to a bare remote; returns the
    remote path and the head sha."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "dev@example.com")
    _git(work, "config", "user.name", "Dev")
    (work / "a.py").write_text("x = 1\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "init")
    head = _git(work, "rev-parse", "HEAD").strip()
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    _git(work, "push", "-q", str(remote), "refs/heads/*:refs/heads/*")
    return remote, head


def _push_payload(
    clone_url: str,
    after: str,
    repo: str = REPO,
    *,
    repository_id: int | None = 186853002,
) -> dict[str, Any]:
    payload = {
        "ref": "refs/heads/main",
        "before": "0" * 40,
        "after": after,
        "deleted": False,
        "forced": False,
        "repository": {"full_name": repo, "clone_url": clone_url},
    }
    if repository_id is not None:
        payload["repository"]["id"] = repository_id
    return payload


def _post_push(client: TestClient, payload: dict[str, Any]) -> httpx.Response:
    body = json.dumps(payload).encode()
    return client.post(
        "/ingest/github/push",
        content=body,
        headers={
            "X-Hub-Signature-256": sign_payload(body, settings.github_webhook_secret),
            "X-GitHub-Event": "push",
            "Content-Type": "application/json",
        },
    )


def _mirror(mirrors: Path, *, repository_id: str = "186853002"):
    """The refreshed mirror via the package's public read-only accessor —
    not a re-derivation of MirrorManager's on-disk layout."""
    from sediment_derive import RepositoryIdentity, RepositoryKey

    return MirrorManager(str(mirrors)).open_repository(
        RepositoryKey(
            settings.org_id,
            RepositoryIdentity("github", "github.com", repository_id),
        )
    )


def _identified_mirror(mirrors: Path, push: Push):
    from sediment_core import REPOSITORY_IDENTITY_LIMIT
    from sediment_derive import build_repository_context

    boundary = datetime.now(UTC)
    with app.state.fact_store.read_snapshot() as snapshot:
        context = build_repository_context(
            snapshot.read_repository_identities(
                settings.org_id,
                captured_through=boundary,
                limit=REPOSITORY_IDENTITY_LIMIT,
            ),
            snapshot.read_repository_renames(
                settings.org_id,
                captured_through=boundary,
                limit=REPOSITORY_IDENTITY_LIMIT,
            ),
            settings.org_id,
            as_of=boundary,
        )
    return MirrorManager(str(mirrors)).open_repository(context.resolve_fact(push).key)


def test_identified_refresh_copies_retained_source_and_keeps_first_time(
    client, tmp_path, monkeypatch
):
    remote, head = _make_remote(tmp_path)
    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(settings, "mirror_path", str(mirrors))
    monkeypatch.setattr(settings, "dev_mode", True)
    payload = _push_payload(str(remote), head, repository_id=186853002)
    first = _post_push(client, payload)
    assert first.status_code == 200
    [source] = app.state.fact_store.read_pushes(settings.org_id)
    assert source.repository_id == "186853002"
    mirror = _identified_mirror(mirrors, source)
    assert mirror is not None
    assert _git(mirror.path, "rev-parse", "refs/heads/main").strip() == head
    second = _post_push(client, payload)
    assert second.json() == {"fact_id": source.push_id, "stored": False}
    assert app.state.fact_store.read_pushes(settings.org_id) == [source]


def test_identified_duplicate_uses_separate_checked_fetch_location(
    client, tmp_path, monkeypatch
):
    remote, head = _make_remote(tmp_path)
    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(settings, "mirror_path", str(mirrors))
    monkeypatch.setattr(settings, "dev_mode", True)
    payload = _push_payload(
        str(tmp_path / "unavailable.git"), head, repository_id=186853002
    )
    first = _post_push(client, payload)
    [source] = app.state.fact_store.read_pushes(settings.org_id)
    mirror_before = _identified_mirror(mirrors, source)
    assert mirror_before is None or not mirror_before.commit_exists(head)
    payload["repository"]["clone_url"] = str(remote)
    second = _post_push(client, payload)
    assert second.json() == {"fact_id": first.json()["fact_id"], "stored": False}
    assert app.state.fact_store.read_pushes(settings.org_id) == [source]
    mirror_after = _identified_mirror(mirrors, source)
    assert mirror_after is not None and mirror_after.commit_exists(head)


def test_duplicate_name_needs_retained_evidence_before_refresh(
    client, tmp_path, monkeypatch, caplog
):
    remote, head = _make_remote(tmp_path)
    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(settings, "mirror_path", str(mirrors))
    monkeypatch.setattr(settings, "dev_mode", True)
    payload = _push_payload(
        str(tmp_path / "unavailable.git"), head, OLD_REPO, repository_id=186853002
    )
    first = _post_push(client, payload)
    [source] = app.state.fact_store.read_pushes(settings.org_id)
    payload["repository"].update(full_name=NEW_REPO, clone_url=str(remote))
    declined = _post_push(client, payload)
    assert declined.json() == {"fact_id": first.json()["fact_id"], "stored": False}
    mirror_before = _identified_mirror(mirrors, source)
    assert mirror_before is None or not mirror_before.commit_exists(head)
    assert "repository_mirror_identity_unresolved" in caplog.text
    rename = _post_repository(client, _repo_rename_payload("old-service", NEW_REPO))
    assert rename.json()["stored"] is True
    accepted = _post_push(client, payload)
    assert accepted.json() == declined.json()
    assert app.state.fact_store.read_pushes(settings.org_id) == [source]
    mirror = _identified_mirror(mirrors, source)
    assert mirror is not None
    assert _git(mirror.path, "rev-parse", "refs/heads/main").strip() == head


def test_known_competing_lifetime_keeps_existing_refs(
    client, tmp_path, monkeypatch, caplog
):
    remote, head = _make_remote(tmp_path)
    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(settings, "mirror_path", str(mirrors))
    monkeypatch.setattr(settings, "dev_mode", True)
    _post_push(client, _push_payload(str(remote), head, repository_id=186853002))
    [source] = app.state.fact_store.read_pushes(settings.org_id)
    mirror = _identified_mirror(mirrors, source)
    assert mirror is not None
    work = tmp_path / "work"
    (work / "a.py").write_text("x = 2\n")
    _git(work, "add", "a.py")
    _git(work, "commit", "-q", "-m", "replacement")
    replacement = _git(work, "rev-parse", "HEAD").strip()
    _git(work, "push", "-q", str(remote), "refs/heads/*:refs/heads/*")
    competing = _post_push(
        client, _push_payload(str(remote), replacement, repository_id=186853003)
    )
    assert competing.json()["stored"] is True
    refresh = _post_push(
        client, _push_payload(str(remote), replacement, repository_id=186853002)
    )
    assert refresh.json()["stored"] is True
    assert _git(mirror.path, "rev-parse", "refs/heads/main").strip() == head
    assert "repository_mirror_identity_unresolved" in caplog.text


def test_missing_identity_skips_push_without_touching_mirror(
    client, tmp_path, monkeypatch, caplog
):
    remote, head = _make_remote(tmp_path)
    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(settings, "mirror_path", str(mirrors))
    monkeypatch.setattr(settings, "dev_mode", True)
    _post_push(client, _push_payload(str(remote), head, repository_id=186853002))
    response = _post_push(client, _push_payload(str(remote), head, repository_id=None))
    assert response.json() == {"skipped": True, "reason": "repository_identity_absent"}
    assert len(app.state.fact_store.read_pushes(settings.org_id)) == 1
    assert any(
        r.message == "repository_identity_declined"
        and getattr(r, "reason", None) == "repository_identity_absent"
        for r in caplog.records
    )


def test_forks_with_equal_git_objects_use_separate_identified_mirrors(
    client, tmp_path, monkeypatch
):
    remote, head = _make_remote(tmp_path)
    fork = tmp_path / "fork.git"
    _git(tmp_path, "clone", "--mirror", str(remote), str(fork))
    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(settings, "mirror_path", str(mirrors))
    monkeypatch.setattr(settings, "dev_mode", True)
    for name, location, identity in [
        (REPO, remote, 186853002),
        ("fork/service", fork, 186853003),
    ]:
        assert (
            _post_push(
                client, _push_payload(str(location), head, name, repository_id=identity)
            ).json()["stored"]
            is True
        )
    sources = app.state.fact_store.read_pushes(settings.org_id)
    assert len(sources) == 2
    assert len({_identified_mirror(mirrors, source).path for source in sources}) == 2


@pytest.mark.parametrize("failure", ["database", "limit", "invalid"])
def test_context_read_failure_preserves_push_receipt_without_git(
    client, tmp_path, monkeypatch, caplog, failure
):
    from sediment_core.store import OperationalReportLimitExceeded, _FactSnapshot

    remote, head = _make_remote(tmp_path)
    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(settings, "mirror_path", str(mirrors))
    monkeypatch.setattr(settings, "dev_mode", True)

    def fail(*args, **kwargs):
        if failure == "limit":
            raise OperationalReportLimitExceeded("private identity diagnostic")
        if failure == "invalid":
            raise ValueError("private identity diagnostic")
        raise OperationalError(
            "private statement", {}, Exception("private identity diagnostic")
        )

    monkeypatch.setattr(_FactSnapshot, "read_repository_identities", fail)
    push = parse_push(
        _push_payload(str(remote), head, repository_id=186853002),
        org_id=settings.org_id,
        github_host=settings.github_host,
    )
    receipt = app.state.fact_store.store_push_receipt(push)
    forge._refresh_mirror(receipt.fact, app.state.fact_store)
    assert receipt.stored is True
    assert len(app.state.fact_store.read_pushes(settings.org_id)) == 1
    assert app.state.fact_store.read_session_commit_observations(settings.org_id) == []
    assert not mirrors.exists()
    expected = {
        "database": "repository_context_database_unavailable",
        "limit": "repository_context_declined reason=population_limit count=1",
        "invalid": "repository_context_declined reason=invalid_population count=1",
    }[failure]
    assert expected in caplog.text
    assert "private identity diagnostic" not in caplog.text


def test_identity_snapshot_closes_before_mirror_ensure(client, tmp_path, monkeypatch):
    from sediment_core.store import _FactSnapshot

    remote, head = _make_remote(tmp_path)
    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "mirrors"))
    monkeypatch.setattr(settings, "dev_mode", True)
    connections = []
    original_read = _FactSnapshot.read_repository_identities
    original_ensure = MirrorManager.ensure

    def read(snapshot, *args, **kwargs):
        connections.append(snapshot._connection)
        return original_read(snapshot, *args, **kwargs)

    def ensure(self, *args, **kwargs):
        assert connections and all(connection.closed for connection in connections)
        return original_ensure(self, *args, **kwargs)

    monkeypatch.setattr(_FactSnapshot, "read_repository_identities", read)
    monkeypatch.setattr(MirrorManager, "ensure", ensure)
    push = parse_push(
        _push_payload(str(remote), head, repository_id=186853002),
        org_id=settings.org_id,
        github_host=settings.github_host,
    )
    receipt = app.state.fact_store.store_push_receipt(push)
    forge._refresh_mirror(receipt.fact, app.state.fact_store)
    assert receipt.stored is True
    assert connections


def test_push_refreshes_mirror_without_fetching_or_reading_git_notes(
    client: TestClient, tmp_path: Path, monkeypatch
) -> None:
    remote, head = _make_remote(tmp_path)
    work = tmp_path / "work"
    _git(work, "notes", "--ref=sediment", "add", "-m", '{"v":1,"sessions":[]}', head)
    _git(work, "push", "-q", str(remote), "refs/notes/*:refs/notes/*")
    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(settings, "mirror_path", str(mirrors))
    monkeypatch.setattr(settings, "dev_mode", True)

    resp = _post_push(client, _push_payload(str(remote), head))
    assert resp.status_code == 200
    assert resp.json()["stored"] is True

    mirror = _mirror(mirrors)
    assert mirror is not None
    assert _git(mirror.path, "rev-parse", "refs/heads/main").strip() == head
    assert _git(mirror.path, "for-each-ref", "refs/notes").strip() == ""
    assert app.state.fact_store.read_session_commit_observations(settings.org_id) == []


@pytest.mark.parametrize("observed", [False, True])
def test_push_pokes_attribution_derivation_and_logs_counts(
    client: TestClient, tmp_path: Path, monkeypatch, caplog, observed
) -> None:
    remote, head = _make_remote(tmp_path)
    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(settings, "mirror_path", str(mirrors))
    monkeypatch.setattr(settings, "dev_mode", True)
    store = app.state.fact_store
    store.store_inference_call(
        InferenceCall(
            org_id=settings.org_id,
            session_id="sess-1",
            user_id="dev",
            gateway_provider=GatewayProvider.LITELLM,
            model="claude-sonnet-5",
            input_messages=[],
            output_messages=[
                InferenceMessage(role="assistant", parts=[TextPart(content="x = 1\n")])
            ],
            input_tokens=1,
            output_tokens=1,
            duration_ms=1,
        )
    )
    if observed:
        auth = {"Authorization": f"Bearer {settings.api_bearer_token}"}
        obs_resp = client.post(
            "/v1/events",
            json={
                "schema_version": 1,
                "events": [
                    {
                        "kind": "session_commit_observation",
                        "repo": REPO,
                        "repository_provider": "github",
                        "repository_host": "github.com",
                        "repository_id": "186853002",
                        "commit_sha": head,
                        "session_id": "sess-1",
                        "source_push_id": f"local-post-commit:{head}",
                    }
                ],
            },
            headers=auth,
        )
        assert obs_resp.status_code == 200

    with caplog.at_level(logging.INFO, logger="sediment.api.forge"):
        resp = _post_push(client, _push_payload(str(remote), head))
    assert resp.status_code == 200

    derived = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("attributions_derived")
    ]
    assert derived == [
        f"attributions_derived repo={REPO} attributed=1 notes={int(observed)} jaccard={int(not observed)}"
    ]
    assert len(store.read_pushes(settings.org_id)) == 1
    assert len(store.read_inference_calls(settings.org_id)) == 1


def test_background_database_failure_does_not_log_driver_diagnostics(
    tmp_path: Path, monkeypatch, postgres_store, caplog
) -> None:
    sentinel = "sentinel-driver-diagnostic"

    def fail(*args, **kwargs):
        raise OperationalError("SELECT secret", {}, Exception(sentinel))

    monkeypatch.setattr(forge, "derive_attribution_result", fail)
    push = Push(
        org_id=settings.org_id,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        ref="refs/heads/main",
        before_sha="0" * 40,
        after_sha="a" * 40,
        clone_url="https://example.com/repo.git",
        repository_provider="github",
        repository_host="github.com",
        repository_id="186853002",
    )

    with caplog.at_level(logging.ERROR, logger="sediment.api.forge"):
        forge._derive_push_attributions(
            push,
            MirrorManager(str(tmp_path / "mirrors")),
            postgres_store,
        )

    assert "attribution_derivation_database_unavailable" in caplog.text
    assert sentinel not in caplog.text
    assert "SELECT secret" not in caplog.text


def test_push_mirror_failure_is_never_an_error_response(
    client: TestClient, tmp_path: Path, monkeypatch
) -> None:
    # A remote git cannot fetch: the fact must still store and the route
    # must still 200 — refresh failure is logged, never surfaced.
    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(settings, "mirror_path", str(mirrors))
    monkeypatch.setattr(settings, "dev_mode", True)

    payload = _push_payload(str(tmp_path / "no-such-remote.git"), "a" * 40)
    resp = _post_push(client, payload)
    assert resp.status_code == 200
    assert resp.json()["stored"] is True
    assert len(app.state.fact_store.read_pushes(settings.org_id)) == 1
    assert app.state.fact_store.read_session_commit_observations(settings.org_id) == []


def test_push_production_policy_rejects_local_clone_url_quietly(
    client: TestClient, tmp_path: Path, monkeypatch
) -> None:
    # Production posture: a local-path clone_url is refused by MirrorPolicy
    # before any git runs — nothing on disk, and still a clean 200 with the
    # fact stored. Pin dev_mode off rather than assume the ambient env (a
    # developer running with SEDIMENT_DEV_MODE=true must not flip this test).
    monkeypatch.setattr(settings, "dev_mode", False)
    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(settings, "mirror_path", str(mirrors))

    resp = _post_push(client, _push_payload("/local/repo.git", "a" * 40))
    assert resp.status_code == 200
    assert resp.json()["stored"] is True
    assert not mirrors.exists()  # rejected before init — no trace


def test_push_without_mirror_path_stores_fact_only(
    client: TestClient, tmp_path: Path, monkeypatch
) -> None:
    # Default deployment: SEDIMENT_MIRROR_PATH unset → no mirror side effects
    # at all, identical fact behavior. Pin mirror_path None (don't assume the
    # ambient env leaves it unset).
    monkeypatch.setattr(settings, "mirror_path", None)

    resp = _post_push(client, _push_payload("/local/repo.git", "a" * 40))
    assert resp.status_code == 200
    assert resp.json()["stored"] is True
    assert not (tmp_path / "mirrors").exists()
    assert len(app.state.fact_store.read_pushes(settings.org_id)) == 1


def test_repo_less_push_stores_fact_but_skips_mirror(
    client: TestClient, tmp_path: Path, monkeypatch
) -> None:
    # parse_push stores a push whose payload omits repository.full_name (facts
    # first), with repo="". The route must NOT refresh: repo="" collapses
    # distinct repos into one shared mirror dir. Fact stored, no mirror dir.
    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(settings, "mirror_path", str(mirrors))
    monkeypatch.setattr(settings, "dev_mode", True)

    payload = {
        "ref": "refs/heads/main",
        "before": "0" * 40,
        "after": "a" * 40,
        "deleted": False,
        "forced": False,
        "repository": {"id": 186853002},
    }
    resp = _post_push(client, payload)
    assert resp.status_code == 200
    assert resp.json()["stored"] is True
    assert not mirrors.exists()
    pushes = app.state.fact_store.read_pushes(settings.org_id)
    assert len(pushes) == 1
    assert pushes[0].repo == ""


OLD_REPO = "acme-corp/old-service"
NEW_REPO = "acme-corp/new-service"


def _repo_rename_payload(old_name: str, new_full_name: str) -> dict[str, Any]:
    return {
        "action": "renamed",
        "changes": {"repository": {"name": {"from": old_name}}},
        "repository": {"full_name": new_full_name, "id": 186853002},
    }


def _post_repository(
    client: TestClient, payload: dict[str, Any], event: str = "repository"
) -> httpx.Response:
    body = json.dumps(payload).encode()
    return client.post(
        "/ingest/github/repository",
        content=body,
        headers={
            "X-Hub-Signature-256": sign_payload(body, settings.github_webhook_secret),
            "X-GitHub-Event": event,
            "Content-Type": "application/json",
        },
    )


def test_repository_rename_preserves_canonical_mirror_path(
    client: TestClient, tmp_path: Path, monkeypatch
) -> None:
    """A captured rename records the name change while keeping the mirror under repository_id."""
    remote, head = _make_remote(tmp_path)
    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(settings, "mirror_path", str(mirrors))
    monkeypatch.setattr(settings, "dev_mode", True)
    response = _post_push(client, _push_payload(str(remote), head, OLD_REPO))
    assert response.json()["stored"] is True
    original = _mirror(mirrors)
    assert original is not None
    response = _post_repository(
        client, _repo_rename_payload("Old-Service", "Acme-Corp/New-Service")
    )
    assert response.json()["stored"] is True
    [rename] = app.state.fact_store.read_repository_renames(settings.org_id)
    assert (rename.old_repo, rename.new_repo) == (OLD_REPO, NEW_REPO)
    assert original.path.exists()
    assert _git(original.path, "rev-parse", "refs/heads/main").strip() == head
    later = _post_push(client, _push_payload(str(remote), head, NEW_REPO))
    assert later.json()["stored"] is False
    assert _mirror(mirrors).path == original.path


def test_repository_rename_stores_without_existing_mirror(
    client: TestClient, tmp_path: Path, monkeypatch
) -> None:
    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(settings, "mirror_path", str(mirrors))
    response = _post_repository(client, _repo_rename_payload("old-service", NEW_REPO))
    assert response.json()["stored"] is True
    [rename] = app.state.fact_store.read_repository_renames(settings.org_id)
    assert rename.rename_id == response.json()["fact_id"]
    assert not mirrors.exists()


def test_repository_non_renamed_action_is_skipped(client: TestClient) -> None:
    response = _post_repository(
        client, {"action": "created", "repository": {"full_name": NEW_REPO}}
    )
    assert response.status_code == 200
    assert response.json() == {"skipped": True, "reason": "unsupported_discriminator"}


def test_repository_wrong_event_type_is_skipped(client: TestClient) -> None:
    response = _post_repository(client, {"action": "renamed"}, event="push")
    assert response.status_code == 200
    assert response.json()["skipped"] is True


def test_repository_rename_stores_without_mirror_configuration(
    client: TestClient, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "mirror_path", None)
    response = _post_repository(client, _repo_rename_payload("old-service", NEW_REPO))
    assert response.status_code == 200
    assert response.json()["stored"] is True
    [rename] = app.state.fact_store.read_repository_renames(settings.org_id)
    assert rename.rename_id == response.json()["fact_id"]


def test_captured_pipeline_conformance_preserves_sources_and_training(
    client: TestClient, tmp_path: Path, monkeypatch, postgres_database_factory
) -> None:
    """Synthetic capture survives storage and both artifacts.

    Git creates the patch and note; authenticated routes create every Fact.
    One unsupported training string remains lossless in the canonical bundle.
    Reversing stored Fact arrival preserves the exact artifact and row bytes.
    """
    from datetime import timedelta
    from sqlalchemy import create_engine
    from sediment_core import FactStore, FactTable
    from sediment_derive import split_of
    from sediment_export import (
        SFTPolicy,
        OperationalReportScope,
        generate_accepted_work_lifecycle_report,
        VerifierCommands,
        build_derived_bundle,
        project_sediment_rollouts,
        project_sediment_tasks,
        project_sft,
        read_derived_bundle,
        write_derived_bundle,
    )
    from sediment_export.jsonl import write_jsonl
    from sediment_export.sft import to_export_rows

    prompt = '[{"type":"text","text":"literal, not an encoded message"}]\nλ\x00'
    completion = 'counter = 1\n++counter\nlabel = "λ"\n'
    session_id = "foundation-corpus"
    remote, base = _make_remote(tmp_path)
    work = tmp_path / "work"
    (work / "a.py").write_text(completion, encoding="utf-8")
    _git(work, "add", "a.py")
    _git(work, "commit", "-q", "-m", "synthetic foundation change")
    head = _git(work, "rev-parse", "HEAD").strip()
    _git(work, "push", "-q", str(remote), "refs/heads/*:refs/heads/*")
    mirrors = MirrorManager(tmp_path / "mirrors")
    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "mirrors"))
    monkeypatch.setattr(settings, "dev_mode", True)
    auth = {"Authorization": f"Bearer {settings.api_bearer_token}"}
    call_ids = []
    for index, output in enumerate((completion, completion, completion + "\ud800")):
        body = {
            "provider": "litellm",
            "session_id": session_id,
            "user_id": "corpus-developer",
            "payload": {
                "litellm_call_id": f"corpus-call-{index}",
                "model": "corpus-model",
                "messages": [{"role": "user", "content": prompt}],
                "response": {
                    "choices": [{"message": {"role": "assistant", "content": output}}]
                },
            },
        }
        response = client.post(
            "/ingest/gateway",
            content=json.dumps(body),
            headers={**auth, "Content-Type": "application/json"},
        )
        assert response.status_code == 200
        assert response.json()["stored"] is True
        call_ids.append(response.json()["fact_id"])
    first_call = app.state.fact_store.read_inference_calls(settings.org_id)[0]
    decision_payload = {
        "schema_version": 1,
        "events": [
            {
                "kind": "developer_decision",
                "agent_harness": "pi",
                "session_id": session_id,
                "call_id": "corpus-call-0",
                "tool_name": "write",
                "accepted": True,
                "explicit": True,
                "file_path": "a.py",
                "occurred_at": first_call.observed_at.isoformat(),
            }
        ],
    }
    assert (
        client.post("/v1/events", json=decision_payload, headers=auth).status_code
        == 200
    )
    [decision] = app.state.fact_store.read_decisions(settings.org_id)
    assert decision.call_id == "corpus-call-0"
    push = _post_push(client, _push_payload(str(remote), head))
    assert push.status_code == 200
    obs_resp = client.post(
        "/v1/events",
        json={
            "schema_version": 1,
            "events": [
                {
                    "kind": "session_commit_observation",
                    "repo": REPO,
                    "repository_provider": "github",
                    "repository_host": "github.com",
                    "repository_id": "186853002",
                    "commit_sha": head,
                    "session_id": session_id,
                    "source_push_id": push.json()["fact_id"],
                }
            ],
        },
        headers=auth,
    )
    assert obs_resp.status_code == 200
    merge_body = json.dumps(
        {
            "action": "closed",
            "repository": {"full_name": REPO, "id": 186853002},
            "pull_request": {
                "number": 1,
                "merged": True,
                "merged_at": first_call.observed_at.isoformat(),
                "merge_commit_sha": head,
                "head": {
                    "ref": "feature",
                    "sha": head,
                    "repo": {"full_name": REPO, "id": 186853002},
                },
                "base": {"ref": "main", "sha": base},
            },
        }
    ).encode()
    merge = client.post(
        "/ingest/github/pull-request",
        content=merge_body,
        headers={
            "X-Hub-Signature-256": sign_payload(
                merge_body, settings.github_webhook_secret
            ),
            "X-GitHub-Event": "pull_request",
            "Content-Type": "application/json",
        },
    )
    assert merge.status_code == 200
    assert merge.json()["stored"] is True
    ci = client.post(
        "/ingest/ci",
        json={
            "provider": "jenkins",
            "run_id": "corpus-run",
            "repo": REPO,
            "repository_provider": "github",
            "repository_host": "github.com",
            "repository_id": "186853002",
            "commit_sha": head,
            "branch": "main",
            "result": "passed",
            "workflow_id": "corpus-workflow",
            "workflow_name": "Corpus tests",
        },
        headers=auth,
    )
    assert ci.status_code == 200
    store = app.state.fact_store
    [observation] = store.read_session_commit_observations(settings.org_id)
    assert (
        observation.org_id,
        observation.repo,
        observation.commit_sha,
        observation.session_id,
        observation.source_push_id,
    ) == (settings.org_id, REPO, head, session_id, push.json()["fact_id"])
    captured = build_derived_bundle(store, mirrors, settings.org_id)
    assert [call.inference_call_id for call in captured.inference_calls] == call_ids
    assert [
        row.inference_call_id for row in captured.attributed_completions
    ] == call_ids[:1]
    assert len(captured.rollouts) == 1
    assert captured.fragmented == {"prior_output_not_replayed": 2}
    assert captured.skipped == {"attributed_completion.abandonment.reached_a_commit": 1}
    assert captured.excluded == {}
    assert [len(segment) for segment in captured.rollouts[0].segments] == [1, 1, 1]
    for artifact in (*captured.attributed_completions, *captured.rollouts):
        assert artifact.session_commit_observations == (observation,)
        assert artifact.split == split_of(session_id, captured.policy.eval_fraction)
        assert artifact.provenance.policy_digest == captured.policy.digest
        assert artifact.provenance.quarantine_revision == 0
    assert {
        row.provenance.policy_version for row in captured.attributed_completions
    } == {"5"}
    assert captured.rollouts[0].provenance.policy_version == "4"

    populations = [captured]
    engine = create_engine(postgres_database_factory())
    try:
        reversed_store = FactStore(engine)
        reversed_store.store_decision(decision)
        for fact in reversed(store.read_ci_outcomes(settings.org_id)):
            reversed_store.store_ci_outcome(fact)
        for fact in reversed(store.read_pushes(settings.org_id)):
            reversed_store.store_push(fact)
        reversed_store.store_session_commit_observation(observation)
        # Bundle identity evidence includes PR roles outside the artifact cohort.
        for fact in reversed(store.read_pull_request_merges(settings.org_id)):
            reversed_store.store_pull_request_merge(fact)
        for fact in reversed(store.read_inference_calls(settings.org_id)):
            reversed_store.store_inference_call(fact)
        populations.append(
            build_derived_bundle(reversed_store, mirrors, settings.org_id)
        )
    finally:
        engine.dispose()
    bundle_bytes, training_bytes = [], []
    for index, bundle in enumerate(populations):
        assert bundle == captured
        destination = tmp_path / f"bundle-{index}"
        write_derived_bundle(bundle, destination)
        restored = read_derived_bundle(destination)
        assert restored == captured
        assert restored.inference_calls[-1].output_messages[0].parts[0].content == (
            completion + "\ud800"
        )
        bundle_bytes.append({p.name: p.read_bytes() for p in destination.iterdir()})
        calls = {call.inference_call_id: call for call in restored.inference_calls}
        sft = project_sft(
            restored.attributed_completions, calls, SFTPolicy(recipe_id="sft_verified")
        )
        assert sft.skipped == {}
        assert {row.metadata.completion_id for row in sft.rows} == set(call_ids[:1])
        for row in sft.rows:
            assert row.prompt[0]["content"] == prompt
            assert row.completion[0]["content"] == completion
            assert row.metadata.recipe_version == 1
            assert row.metadata.eligibility_source == "resolved_ci_pass"
            assert row.metadata.session_commit_observation_ids == (
                observation.observation_id,
            )
        rollouts = project_sediment_rollouts(restored.rollouts)
        assert len(rollouts.rows) == 2
        assert rollouts.skipped == {"unrepresentable_unicode": 1}
        tasks = project_sediment_tasks(
            restored.rollouts, mirrors, VerifierCommands.empty()
        )
        assert len(tasks.rows) == 1
        assert tasks.skipped == {}
        assert tasks.rows[0].body["problem_statement"] == prompt
        assert tasks.rows[0].body["recipe_version"] == 1
        assert tasks.rows[0].body["session_commit_observation_ids"] == (
            observation.observation_id,
        )
        assert tasks.rows[0].body["ci_resolution"]["source_outcome_ids"] == (
            ci.json()["fact_id"],
        )
        rows = to_export_rows(sft.rows)
        output = tmp_path / f"sft-{index}.jsonl"
        result = write_jsonl(rows, output, split_enabled=False)
        assert result.written == {str(output): 1}
        training_bytes.append(output.read_bytes())
    assert bundle_bytes[0] == bundle_bytes[1]
    assert training_bytes[0] == training_bytes[1]

    # The same captured corpus checks every qualified edge field before the
    # factual consumers interpret CI or merge membership. All-history readers
    # have no historical cutoff; a late observation belongs only to the scoped
    # negative control. A different commit can still prove that the Session reached
    # some commit. A repository contradicting its source Push proves no binding.
    from sediment_api.services.operational_reports import (
        generate_operational_model_report,
    )

    scope = OperationalReportScope.trailing_days(1, as_of=captured.as_of)
    changes = {
        "matching": {"captured_at": scope.as_of},
        "absent": None,
        "late": {"captured_at": scope.as_of + timedelta(microseconds=1)},
        "wrong_org": {
            "org_id": "other",
            "source_push_id": f"local-post-commit:{head}",
        },
        "wrong_repo": {
            "repo": "other/repo",
            "repository_id": "202",
            "source_push_id": f"local-post-commit:{head}",
        },
        "wrong_commit": {"commit_sha": "b" * 40},
        "wrong_session": {"session_id": "other"},
        "quarantined": {},
    }
    source_facts = [
        ("store_inference_call", fact)
        for fact in store.read_inference_calls(settings.org_id)
    ] + [
        ("store_decision", decision),
        ("store_push", store.read_pushes(settings.org_id)[0]),
        ("store_ci_outcome", store.read_ci_outcomes(settings.org_id)[0]),
        (
            "store_pull_request_merge",
            store.read_pull_request_merges(settings.org_id)[0],
        ),
    ]
    for case, change in changes.items():
        engine = create_engine(postgres_database_factory())
        try:
            population = FactStore(engine)
            for method, fact in reversed(source_facts):
                getattr(population, method)(fact)
            if change is not None:
                population.store_session_commit_observation(
                    observation.model_copy(update=change)
                )
            if case == "quarantined":
                population.quarantine_fact(
                    settings.org_id,
                    FactTable.SESSION_COMMIT_OBSERVATIONS,
                    observation.observation_id,
                    reason="synthetic corpus",
                )
            observed = case == "matching"
            session_observed = case in {"matching", "wrong_commit", "wrong_repo"}
            for report_scope in (scope,) if case == "late" else (None, scope):
                lifecycle = generate_accepted_work_lifecycle_report(
                    population, mirrors, settings.org_id, scope=report_scope
                )
                assert lifecycle.accepted_work.accepted_calls == 1, case
                assert lifecycle.accepted_work.attributed.count == int(observed), case
                assert lifecycle.accepted_work.pull_request_membership.count == int(
                    observed
                ), case
                assert lifecycle.merge_durability.scored_rows == int(observed), case
                assert lifecycle.accepted_work.ci_linked.count == int(observed), case
                assert lifecycle.accepted_work.ci_passed == int(observed), case
                assert lifecycle.accepted_work.skips.get(
                    "session_commit_unobserved", 0
                ) == int(not observed), case
                assert lifecycle.session_attrition.committed == int(session_observed), (
                    case
                )
                assert lifecycle.session_attrition.attribution_unavailable == int(
                    not session_observed
                ), case
                assert (
                    lifecycle.session_attrition.abandoned
                    == lifecycle.session_attrition.in_flight
                    == 0
                ), case
                assert lifecycle.provenance.lifecycle.policy_version == "3"
            report = generate_operational_model_report(
                population, mirrors, settings.org_id, scope
            )
            [model] = report.result.rows
            assert model.ci_linked == model.ci_passed == int(observed), case
            assert model.session_commit_unobserved == int(not observed), case
            assert model.explicit_accepts == 1
            assert model.provenance.policy_version == "4"
            # Version 1 training still accepts inferred recipe evidence. A
            # bundle built over all history legitimately includes late Facts.
            evidence = build_derived_bundle(population, mirrors, settings.org_id)
            training_observed = case in {"matching", "late"}
            assert evidence.attributed_completions[0].attribution_source is not None
            assert (
                bool(evidence.attributed_completions[0].session_commit_observations)
                == training_observed
            )
            for recipe in ("sft_curated", "sft_verified"):
                projected = project_sft(
                    evidence.attributed_completions, calls, SFTPolicy(recipe_id=recipe)
                )
                assert len(projected.rows) == 1, case
                assert projected.skipped == {}
                assert projected.rows[0].metadata.recipe_version == 1
                assert (
                    bool(projected.rows[0].metadata.session_commit_observation_ids)
                    == training_observed
                )
        finally:
            engine.dispose()
