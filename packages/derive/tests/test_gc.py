# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Mirror GC tests — real bare mirrors and a real ``FactStore``, never
mocked (per AGENTS.md). ``gc_mirrors`` is not an ADR-0001 derivation (it
deletes directories, a filesystem side effect), but ``now`` is still
caller-supplied so every scenario here is deterministic.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from gitfixtures import FIB, commit_all, make_remote, make_work_repo
from sediment_core import FactTable, ForgeProvider, Push
from sediment_core.store import FactStore
from sediment_derive import MirrorManager, RepositoryIdentity, RepositoryKey
from sediment_derive.gc import GCAction, MirrorGCPolicy, gc_mirrors

ORG = "acme-corp"
NOW = datetime(2026, 8, 1, tzinfo=UTC)


@pytest.fixture
def store(postgres_store) -> Iterator[FactStore]:
    yield postgres_store


def _repo_id(name: str) -> str:
    return str(sum((index + 1) * ord(ch) for index, ch in enumerate(name)))


def _repo_key(org_id: str, name: str) -> RepositoryKey:
    return RepositoryKey(
        org_id, RepositoryIdentity(ForgeProvider.GITHUB, "github.com", _repo_id(name))
    )


def _mirrored_repo(
    tmp_path: Path, manager: MirrorManager, name: str, *, org_id: str = ORG
) -> tuple[str, RepositoryKey]:
    root = tmp_path / name
    root.mkdir()
    work = make_work_repo(root)
    (work / "a.py").write_text(FIB)
    head = commit_all(work, "init")
    remote = make_remote(root, work)
    repo = f"{org_id}/{name}"
    key = _repo_key(org_id, name)
    manager.ensure(
        Push(
            org_id=org_id,
            provider=ForgeProvider.GITHUB,
            repo=repo,
            repository_provider=key.identity.provider,
            repository_host=key.identity.host,
            repository_id=key.identity.repository_id,
            clone_url=str(remote),
            ref="refs/heads/main",
            before_sha="0" * 40,
            after_sha=head,
        )
    )
    return repo, key


def _store_push(
    store: FactStore,
    *,
    org_id: str,
    repo: str,
    key: RepositoryKey,
    captured_at: datetime,
) -> str:
    push = Push(
        org_id=org_id,
        provider=ForgeProvider.GITHUB,
        repo=repo,
        repository_provider=key.identity.provider,
        repository_host=key.identity.host,
        repository_id=key.identity.repository_id,
        clone_url="file:///dev/null",
        ref="refs/heads/main",
        before_sha="0" * 40,
        after_sha="a" * 40,
        captured_at=captured_at,
    )
    store.store_push(push)
    return push.push_id


def test_gc_keeps_repo_with_recent_push(tmp_path: Path, store: FactStore) -> None:
    manager = MirrorManager(str(tmp_path / "mirrors"))
    repo, key = _mirrored_repo(tmp_path, manager, "fresh")
    _store_push(
        store, org_id=ORG, repo=repo, key=key, captured_at=NOW - timedelta(days=1)
    )

    results = gc_mirrors(store, manager, ORG, now=NOW)
    assert len(results) == 1
    assert results[0].action == GCAction.KEPT
    assert results[0].skip_reason == "within_retention"
    assert manager.open_repository(key) is not None


def test_gc_removes_repo_past_retention_only_when_not_dry_run(
    tmp_path: Path, store: FactStore
) -> None:
    manager = MirrorManager(str(tmp_path / "mirrors"))
    repo, key = _mirrored_repo(tmp_path, manager, "stale")
    _store_push(
        store, org_id=ORG, repo=repo, key=key, captured_at=NOW - timedelta(days=200)
    )

    dry_run_results = gc_mirrors(store, manager, ORG, now=NOW)
    assert dry_run_results[0].action == GCAction.REMOVED
    assert manager.open_repository(key) is not None

    applied_results = gc_mirrors(store, manager, ORG, now=NOW, dry_run=False)
    assert applied_results[0].action == GCAction.REMOVED
    assert applied_results[0].skip_reason is None
    assert manager.open_repository(key) is None


def test_gc_default_retention_is_ninety_days(tmp_path: Path, store: FactStore) -> None:
    manager = MirrorManager(str(tmp_path / "mirrors"))
    repo, key = _mirrored_repo(tmp_path, manager, "boundary")
    _store_push(
        store, org_id=ORG, repo=repo, key=key, captured_at=NOW - timedelta(days=91)
    )
    results = gc_mirrors(store, manager, ORG, now=NOW, dry_run=False)
    assert results[0].action == GCAction.REMOVED


def test_gc_custom_retention_policy(tmp_path: Path, store: FactStore) -> None:
    manager = MirrorManager(str(tmp_path / "mirrors"))
    repo, key = _mirrored_repo(tmp_path, manager, "recent-ish")
    _store_push(
        store, org_id=ORG, repo=repo, key=key, captured_at=NOW - timedelta(days=10)
    )
    results = gc_mirrors(store, manager, ORG, MirrorGCPolicy(retention_days=5), now=NOW)
    assert results[0].action == GCAction.REMOVED


def test_gc_repo_with_no_push_facts_is_quarantine_ambiguous_and_kept(
    tmp_path: Path, store: FactStore
) -> None:
    manager = MirrorManager(str(tmp_path / "mirrors"))
    _, key = _mirrored_repo(tmp_path, manager, "orphan")

    results = gc_mirrors(store, manager, ORG, now=NOW, dry_run=False)
    assert results[0].action == GCAction.KEPT
    assert results[0].skip_reason == "quarantine_ambiguous"
    assert results[0].last_push_captured_at is None
    assert manager.open_repository(key) is not None


def test_gc_fully_quarantined_push_history_is_quarantine_ambiguous_not_removed(
    tmp_path: Path, store: FactStore
) -> None:
    manager = MirrorManager(str(tmp_path / "mirrors"))
    repo, key = _mirrored_repo(tmp_path, manager, "quarantined")
    push_id = _store_push(
        store, org_id=ORG, repo=repo, key=key, captured_at=NOW - timedelta(days=200)
    )
    store.quarantine_fact(
        ORG, FactTable.PUSHES, push_id, reason="incident response test"
    )

    results = gc_mirrors(store, manager, ORG, now=NOW, dry_run=False)
    assert results[0].action == GCAction.KEPT
    assert results[0].skip_reason == "quarantine_ambiguous"
    assert manager.open_repository(key) is not None


def test_gc_only_touches_named_org(tmp_path: Path, store: FactStore) -> None:
    manager = MirrorManager(str(tmp_path / "mirrors"))
    _, acme_key = _mirrored_repo(tmp_path, manager, "svc-a", org_id="acme-corp")
    other_repo, other_key = _mirrored_repo(
        tmp_path, manager, "svc-b", org_id="other-org"
    )
    _store_push(
        store,
        org_id="other-org",
        repo=other_repo,
        key=other_key,
        captured_at=NOW - timedelta(days=200),
    )

    results = gc_mirrors(store, manager, "acme-corp", now=NOW, dry_run=False)
    assert [r.repository_identity for r in results] == [acme_key.identity]
    assert manager.open_repository(other_key) is not None


def test_gc_results_ordered_by_repository_identity(
    tmp_path: Path, store: FactStore
) -> None:
    manager = MirrorManager(str(tmp_path / "mirrors"))
    repo_z, key_z = _mirrored_repo(tmp_path, manager, "z-service")
    repo_a, key_a = _mirrored_repo(tmp_path, manager, "a-service")
    for repo, key in ((repo_z, key_z), (repo_a, key_a)):
        _store_push(
            store, org_id=ORG, repo=repo, key=key, captured_at=NOW - timedelta(days=1)
        )

    results = gc_mirrors(store, manager, ORG, now=NOW)
    assert [r.repository_identity.repository_id for r in results] == sorted(
        [key_z.identity.repository_id, key_a.identity.repository_id]
    )


def test_gc_reports_remove_failed_when_remove_returns_false(
    tmp_path: Path, store: FactStore
) -> None:
    manager = MirrorManager(str(tmp_path / "mirrors"))
    repo, key = _mirrored_repo(tmp_path, manager, "raced")
    _store_push(
        store, org_id=ORG, repo=repo, key=key, captured_at=NOW - timedelta(days=200)
    )
    original_remove = manager.remove_repository
    calls: list[RepositoryKey] = []

    def _fake_remove(target_key: RepositoryKey) -> bool:
        calls.append(target_key)
        original_remove(target_key)
        return False

    manager.remove_repository = _fake_remove  # type: ignore[method-assign]

    results = gc_mirrors(store, manager, ORG, now=NOW, dry_run=False)

    assert calls == [key]
    assert results[0].action == GCAction.KEPT
    assert results[0].skip_reason == "remove_failed"


def test_gc_remove_oserror_is_caught_and_run_continues(
    tmp_path: Path, store: FactStore
) -> None:
    manager = MirrorManager(str(tmp_path / "mirrors"))
    repo_broken, key_broken = _mirrored_repo(tmp_path, manager, "broken")
    repo_ok, key_ok = _mirrored_repo(tmp_path, manager, "ok")
    for repo, key in ((repo_broken, key_broken), (repo_ok, key_ok)):
        _store_push(
            store, org_id=ORG, repo=repo, key=key, captured_at=NOW - timedelta(days=200)
        )
    original_remove = manager.remove_repository

    def _flaky_remove(target_key: RepositoryKey) -> bool:
        if target_key == key_broken:
            raise OSError("permission denied")
        return original_remove(target_key)

    manager.remove_repository = _flaky_remove  # type: ignore[method-assign]

    results = gc_mirrors(store, manager, ORG, now=NOW, dry_run=False)

    by_id = {r.repository_identity: r for r in results}
    assert by_id[key_broken.identity].action == GCAction.KEPT
    assert by_id[key_broken.identity].skip_reason == "remove_failed"
    assert manager.open_repository(key_broken) is not None
    assert by_id[key_ok.identity].action == GCAction.REMOVED
    assert by_id[key_ok.identity].skip_reason is None
    assert manager.open_repository(key_ok) is None


def test_policy_rejects_zero_and_negative_retention() -> None:
    # The destructive version of the config typo list_push_commits clamps:
    # retention <= 0 flips the cutoff into the future and would mark every
    # mirror with push history for removal.
    for bad in (0, -90):
        with pytest.raises(ValueError, match="retention_days must be >= 1"):
            MirrorGCPolicy(retention_days=bad)
    assert MirrorGCPolicy(retention_days=1).retention_days == 1
