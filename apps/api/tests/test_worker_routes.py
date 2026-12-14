# SPDX-License-Identifier: AGPL-3.0-or-later
"""API routes use the bounded execution pools, including failure cases."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading

import pytest


@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("/query/commit/" + "a" * 40, {}),
        ("/query/session/absent", {}),
        (
            "/v1/reports/model-outcomes",
            {
                "cohort_start": "2026-09-01T00:00:00Z",
                "cohort_end": "2026-09-02T00:00:00Z",
                "as_of": "2026-09-02T00:00:00Z",
            },
        ),
        (
            "/v1/reports/accepted-work-lifecycle",
            {
                "cohort_start": "2026-09-01T00:00:00Z",
                "cohort_end": "2026-09-02T00:00:00Z",
                "as_of": "2026-09-02T00:00:00Z",
            },
        ),
    ],
)
def test_every_expensive_read_uses_execution_deadline(
    client, monkeypatch, path, params
):
    from fastapi.responses import JSONResponse
    from sediment_api import workers

    release = threading.Event()
    monkeypatch.setattr(
        workers.WorkerSupervisor,
        "_execute",
        lambda self, k, fn, budget: (release.wait(5), JSONResponse({}))[1],
    )
    monkeypatch.setattr(workers, "QUERY_BUDGET_SECONDS", 0.05)
    try:
        response = client.get(
            path,
            params=params,
            headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
        )
    finally:
        release.set()
    assert response.status_code == 503
    assert response.json() == {"detail": "work budget exceeded"}
    assert client.get("/health").status_code == 200


def test_worker_creates_an_independent_database_engine(client, monkeypatch):

    # The main engine cannot be borrowed by this worker. A worker reconstructs
    # its own engine using the validated database URL supplied by the parent.
    client.app.state.database_engine.dispose()
    response = client.get(
        "/query/session/absent",
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )
    assert response.status_code == 200
    assert response.json() == {"found": False}
    assert hasattr(client.app.state, "workers")
    assert not client.app.state.workers._query_tasks


def test_push_storage_survives_admission_failure_and_redelivery_retries(
    client, monkeypatch, tmp_path
):
    from sediment_api import workers
    from sediment_api.config import settings
    from test_push_mirror import _make_remote, _mirror, _post_push, _push_payload

    remote, head = _make_remote(tmp_path)
    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(settings, "dev_mode", True)
    monkeypatch.setattr(settings, "mirror_path", str(mirrors))
    monkeypatch.setattr(workers, "MIRROR_QUEUE_SIZE", -workers.MIRROR_SLOTS)
    payload = _push_payload(str(remote), head)

    rejected = _post_push(client, payload)
    assert rejected.status_code == 503
    pushes = client.app.state.fact_store.read_pushes(settings.org_id)
    assert len(pushes) == 1
    assert _mirror(mirrors) is None

    monkeypatch.setattr(workers, "MIRROR_QUEUE_SIZE", 16)
    delivered = _post_push(client, payload)
    assert delivered.status_code == 200
    assert delivered.json()["stored"] is False
    mirror = _mirror(mirrors)
    assert mirror is not None and mirror.commit_exists(head)
    assert len(client.app.state.fact_store.read_pushes(settings.org_id)) == 1


def test_mirror_free_space_reserve_declines_after_storing_push(
    client, monkeypatch, tmp_path
):
    from sediment_api import workers
    from sediment_api.config import settings
    from test_push_mirror import _post_push, _push_payload

    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "mirrors"))
    monkeypatch.setattr(workers, "MIRROR_FREE_BYTES", 2**63)
    response = _post_push(
        client, _push_payload("https://github.com/owner/repo.git", "a" * 40)
    )
    assert response.status_code == 503
    assert len(client.app.state.fact_store.read_pushes(settings.org_id)) == 1


def test_overloaded_read_workers_leave_health_and_authenticated_ingest_responsive(
    client, monkeypatch
):
    from fastapi.responses import JSONResponse
    from sediment_api import workers
    from sediment_api.config import settings
    from test_gateway_capture_receipt import _body, _post
    from test_push_mirror import _post_push, _push_payload

    started = [threading.Event(), threading.Event()]
    release = threading.Event()
    counter = 0
    lock = threading.Lock()

    def hold(self, kind, fn, budget):
        nonlocal counter
        with lock:
            index = counter
            counter += 1
        started[index].set()
        release.wait(timeout=5)
        return JSONResponse({})

    monkeypatch.setattr(workers.WorkerSupervisor, "_execute", hold)
    supervisor = client.app.state.workers
    auth = {"Authorization": "Bearer test-operator-token-3a7e-2f6c"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        reads = [
            pool.submit(
                client.get,
                "/query/evidence",
                params={"session_id": name},
                headers=auth,
            )
            for name in ("a", "b")
        ]
        try:
            assert started[0].wait(timeout=5)
            assert started[1].wait(timeout=5)
            assert all(not read.done() for read in reads)
            assert len(supervisor._query_tasks) == 2
            assert client.get("/health").status_code == 200
            body = _body(keyed=True)
            captured = _post(client, body)
            assert captured.status_code == 200
            assert captured.json()["stored"] is True
            [call] = client.app.state.fact_store.read_inference_calls(settings.org_id)
            assert call.inference_call_id == captured.json()["fact_id"]
            assert call.session_id == body["session_id"]
            assert call.model_call_id == body["payload"]["litellm_call_id"]
            assert _post(client, body).json() == {
                "fact_id": captured.json()["fact_id"],
                "stored": False,
            }
            response = _post_push(
                client,
                _push_payload("https://github.com/owner/repo.git", "b" * 40, repo=""),
            )
            assert response.status_code == 200
            assert response.json()["stored"] is True
            for _ in range(8):
                response = client.get("/query/session/absent", headers=auth)
                assert response.status_code == 503
                assert response.json() == {"detail": "work capacity exceeded"}
            assert all(not read.done() for read in reads)
            assert len(supervisor._query_tasks) == 2
        finally:
            release.set()
        for read in reads:
            response = read.result(timeout=5)
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
    assert not supervisor._query_tasks


def test_repository_rename_receipt_does_not_wait_for_mirror_lock(
    client, monkeypatch, tmp_path
):
    import fcntl
    from sediment_api.config import settings
    from sediment_derive import MirrorManager, RepositoryIdentity, RepositoryKey
    from test_push_mirror import _post_repository, _repo_rename_payload

    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "mirrors"))
    manager = MirrorManager(settings.mirror_path)
    lock = manager._lock_file(
        manager._repository_path(
            RepositoryKey(
                settings.org_id,
                RepositoryIdentity("github", "github.com", "186853002"),
            )
        ).name
    )
    responses = []
    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        pending = threading.Thread(
            target=lambda: responses.append(
                _post_repository(
                    client, _repo_rename_payload("old-service", "acme-corp/new-service")
                )
            )
        )
        pending.start()
        try:
            pending.join(timeout=5)
            assert not pending.is_alive()
            [response] = responses
            assert response.status_code == 200
            assert response.json()["stored"] is True
            [rename] = client.app.state.fact_store.read_repository_renames(
                settings.org_id
            )
            assert rename.rename_id == response.json()["fact_id"]
            assert rename.old_repo == "acme-corp/old-service"
            assert rename.new_repo == "acme-corp/new-service"
            assert not client.app.state.workers._mirror_tasks
            assert client.get("/health").status_code == 200
            assert (
                client.get(
                    "/v1/facts",
                    headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
                ).status_code
                == 200
            )
        finally:
            fcntl.flock(held, fcntl.LOCK_UN)
            pending.join(timeout=5)


def test_distinct_concurrent_pushes_both_refresh_mirror(client, monkeypatch, tmp_path):
    from sediment_api.config import settings
    from test_push_mirror import _git, _mirror, _post_push, _push_payload

    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "dev@example.com")
    _git(work, "config", "user.name", "Dev")
    shas: list[str] = []
    for number in range(3):
        (work / "a.py").write_text(f"x = {number}\n")
        _git(work, "add", "-A")
        _git(work, "commit", "-q", "-m", f"commit {number}")
        shas.append(_git(work, "rev-parse", "HEAD").strip())
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    _git(work, "push", "-q", str(remote), "refs/heads/*:refs/heads/*")

    mirrors = tmp_path / "mirrors"
    monkeypatch.setattr(settings, "mirror_path", str(mirrors))
    monkeypatch.setattr(settings, "dev_mode", True)
    first = _push_payload(str(remote), shas[0])
    second = _push_payload(str(remote), shas[2]) | {"before": shas[0]}
    responses = []
    threads = [
        threading.Thread(
            target=lambda payload=p: responses.append(_post_push(client, payload))
        )
        for p in (first, second)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    assert [response.status_code for response in responses] == [200, 200]
    store = client.app.state.fact_store
    pushes = {
        push.after_sha: push.push_id for push in store.read_pushes(settings.org_id)
    }
    assert set(pushes) == {shas[0], shas[2]}
    mirror = _mirror(mirrors)
    assert mirror is not None
    assert all(mirror.commit_exists(sha) for sha in shas)


def test_stalled_git_remote_expires_without_blocking_ingest(
    client, monkeypatch, tmp_path
):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from sediment_api import workers
    from sediment_api.config import settings
    from test_push_mirror import _post_push, _push_payload

    entered, release = threading.Event(), threading.Event()

    class StalledRemote(BaseHTTPRequestHandler):
        def do_GET(self):
            entered.set()
            release.wait(timeout=10)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), StalledRemote)
    serving = threading.Thread(target=server.serve_forever, daemon=True)
    serving.start()
    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "mirrors"))
    monkeypatch.setattr(settings, "dev_mode", True)
    monkeypatch.setattr(workers, "MIRROR_BUDGET_SECONDS", 2)
    responses = []
    pending = threading.Thread(
        target=lambda: responses.append(
            _post_push(
                client,
                _push_payload(
                    f"http://127.0.0.1:{server.server_port}/repo.git", "a" * 40
                ),
            )
        )
    )
    pending.start()
    try:
        assert entered.wait(timeout=5)
        assert client.get("/health").status_code == 200
        assert (
            _post_push(
                client,
                _push_payload("https://github.com/owner/repo.git", "b" * 40, repo=""),
            ).status_code
            == 200
        )
        pending.join(timeout=5)
        assert not pending.is_alive()
        assert responses[0].status_code == 200
        assert not client.app.state.workers._mirror_tasks
        assert len(client.app.state.fact_store.read_pushes(settings.org_id)) == 2
        assert (
            client.app.state.fact_store.read_session_commit_observations(
                settings.org_id
            )
            == []
        )
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        pending.join(timeout=5)
        serving.join(timeout=5)
