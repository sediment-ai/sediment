# SPDX-License-Identifier: AGPL-3.0-or-later
"""Repository lifetime identity survives the public FactStore boundary."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

import sediment_core as core

T0 = datetime(2026, 9, 12, tzinfo=UTC)
IDENTITY = {
    "repository_provider": "github",
    "repository_host": "github.com",
    "repository_id": "12345",
}


def push(**overrides):
    return core.Push(
        **{
            "org_id": "acme",
            "provider": "github",
            "repo": "acme/old",
            "clone_url": "https://github.com/acme/old.git",
            "ref": "refs/heads/main",
            "before_sha": "0" * 40,
            "after_sha": "a" * 40,
            "captured_at": T0,
            **IDENTITY,
            **overrides,
        }
    )


def test_repository_identity_is_captured_in_fact_contract():
    fact = push()
    assert fact.model_dump().items() >= IDENTITY.items()
    assert fact.schema_version == 2


@pytest.mark.parametrize(
    "overrides",
    [
        {"repository_id": None},
        {"repository_provider": None},
        {"repository_host": None},
        {"repository_host": "https://github.com"},
        {"repository_host": "github.com:443"},
        {"repository_host": "github.com."},
        {"repository_host": "github..com"},
        {"repository_id": "0"},
        {"repository_id": "001"},
        {"repository_id": True},
        {"repository_id": "1" * 21},
        {"repository_id": "1\x00"},
        {"schema_version": True},
        {"schema_version": 3},
        {"schema_version": 1},
    ],
)
def test_repository_identity_rejects_partial_or_unrepresentable_keys(overrides):
    with pytest.raises(ValidationError):
        push(**overrides)


def test_identity_roundtrip_retains_renamed_push_and_separates_reused_slug(
    postgres_store,
):
    original = push(push_id="first")
    assert postgres_store.store_push(original)
    assert not postgres_store.store_push(push(push_id="redelivery", repo="acme/new"))
    assert postgres_store.store_push(push(push_id="recreated", repository_id="67890"))
    assert postgres_store.store_push(
        push(push_id="another-host", repository_host="git.acme.test")
    )
    rows = postgres_store.read_pushes("acme")
    assert {item.push_id for item in rows} == {"first", "recreated", "another-host"}
    assert next(item for item in rows if item.push_id == "first") == original


def test_rename_receipt_is_immutable_bounded_and_quarantinable(postgres_store):
    assert hasattr(core, "RepositoryRename"), "canonical rename Fact is missing"
    fact = core.RepositoryRename(
        rename_id="rename",
        org_id="acme",
        old_repo="acme/old",
        new_repo="acme/new",
        source_event_id="github-delivery",
        captured_at=T0,
        **IDENTITY,
    )
    first = postgres_store.store_repository_rename_receipt(fact)
    duplicate = postgres_store.store_repository_rename_receipt(
        fact.model_copy(
            update={"rename_id": "duplicate", "captured_at": T0 + timedelta(days=1)}
        )
    )
    assert first.fact_id == duplicate.fact_id == "rename"
    assert first.stored and not duplicate.stored
    assert postgres_store.read_repository_renames("acme", captured_through=T0) == [fact]
    assert (
        postgres_store.read_repository_renames(
            "acme", captured_through=T0 - timedelta(microseconds=1)
        )
        == []
    )
    postgres_store.quarantine_fact(
        "acme", core.FactTable.REPOSITORY_RENAMES, "rename", reason="bad source"
    )
    assert postgres_store.read_repository_renames("acme") == []
    assert postgres_store.read_repository_renames("acme", include_quarantined=True) == [
        fact
    ]


def ci(**overrides):
    return core.CIOutcome(
        **{
            "org_id": "acme",
            "provider": "github_actions",
            "run_id": "run-1",
            "run_attempt": 1,
            "repo": "acme/old",
            "commit_sha": "a" * 40,
            "branch": "main",
            "result": "passed",
            "captured_at": T0,
            **IDENTITY,
            **overrides,
        }
    )


def revision(**overrides):
    return core.PullRequestRevision(
        **{
            "org_id": "acme",
            "provider": "github",
            "repo": "acme/old",
            "pr_number": 1,
            "head_repo": "fork/project",
            "head_ref": "topic",
            "head_sha": "a" * 40,
            "base_ref": "main",
            "base_sha": "b" * 40,
            "captured_at": T0,
            "head_repository_provider": "github",
            "head_repository_host": "github.com",
            "head_repository_id": "999",
            **IDENTITY,
            **overrides,
        }
    )


def test_ci_receipt_separates_hosts_and_refuses_conflicting_repository(postgres_store):
    first = ci(outcome_id="ci-first")
    assert postgres_store.store_ci_outcome(first)
    duplicate = postgres_store.store_ci_outcome_receipt(ci(repo="acme/new"))
    assert duplicate.fact == first and not duplicate.stored
    with pytest.raises(core.RepositoryIdentityConflict):
        postgres_store.store_ci_outcome(ci(repository_id="999"))
    assert postgres_store.store_ci_outcome(ci(repository_host="git.acme.test"))
    assert len(postgres_store.read_ci_outcomes("acme")) == 2


def test_pr_identity_keeps_independent_head_and_complete_population(postgres_store):
    first = revision(revision_id="pr-first")
    assert postgres_store.store_pull_request_revision(first)
    assert not postgres_store.store_pull_request_revision(revision(repo="acme/new"))
    with pytest.raises(core.RepositoryIdentityConflict):
        postgres_store.store_pull_request_revision(revision(head_repository_id="777"))
    assert postgres_store.store_pull_request_revision(revision(repository_id="777"))
    rows, _ = postgres_store.read_repository_evidence(
        "acme", captured_through=T0, repositories=None
    )
    assert {(row.role, row.repository_id) for row in rows} == {
        ("repo", "12345"),
        ("repo", "777"),
        ("head_repo", "999"),
    }
    assert len(rows) == 4


def test_observation_source_identity_is_exact_and_never_crosses_lifetimes(
    postgres_store,
):
    postgres_store.store_push(push(push_id="source"))
    values = dict(
        org_id="acme",
        repo="acme/old",
        commit_sha="a" * 40,
        session_id="session",
        source_push_id="source",
        captured_at=T0,
        **IDENTITY,
    )
    fact = core.SessionCommitObservation(**values)
    assert postgres_store.store_session_commit_observation(fact)
    assert not postgres_store.store_session_commit_observation(
        core.SessionCommitObservation(**{**values, "repo": "acme/new"})
    )
    for change in (
        {"source_push_id": "absent"},
        {"repository_id": "999"},
        {"org_id": "foreign"},
    ):
        with pytest.raises(core.RepositoryIdentityConflict):
            postgres_store.store_session_commit_observation(
                core.SessionCommitObservation(**{**values, **change})
            )
    assert len(postgres_store.read_sessions("acme")) == 1
    assert postgres_store.read_sessions("foreign") == []


def test_concurrent_receipts_return_database_retained_identity(postgres_store):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=4) as pool:
        receipts = list(
            pool.map(
                lambda i: postgres_store.store_push_receipt(
                    push(push_id=f"candidate-{i}", repo=f"acme/name-{i}")
                ),
                range(8),
            )
        )
    assert sum(receipt.stored for receipt in receipts) == 1
    assert len({receipt.fact_id for receipt in receipts}) == 1
    assert len({receipt.fact.repo for receipt in receipts}) == 1


def test_primary_identity_conflict_does_not_disclose_foreign_fact(postgres_store):
    postgres_store.store_push(push(push_id="foreign-id", org_id="foreign"))
    with pytest.raises(core.RepositoryIdentityConflict) as caught:
        postgres_store.store_push_receipt(push(push_id="foreign-id"))
    assert "foreign" not in str(caught.value)
    assert postgres_store.read_pushes("acme") == []


def test_repository_projections_do_not_drop_lifetime_identity(postgres_store):
    postgres_store.store_push(push())
    postgres_store.store_ci_outcome(ci())
    pushes, outcomes = postgres_store.read_delivery_summaries(
        "acme",
        repository_commits={
            ((core.ForgeProvider.GITHUB, "github.com", "12345"), "a" * 40)
        },
    )
    assert pushes[0].repository_id == outcomes[0].repository_id == "12345"
    gc_row = next(postgres_store.iter_push_gc_rows("acme"))
    assert gc_row.repository_id == "12345"
    for projected in (pushes[0], outcomes[0], gc_row):
        assert projected.repository_provider is core.ForgeProvider.GITHUB
        assert projected.repository_provider.value == "github"
    ci_projections = postgres_store.read_ci_outcomes("acme", include_raw=False)
    assert ci_projections[0].repository_provider is core.ForgeProvider.GITHUB


def test_observation_primary_key_cannot_acknowledge_another_session(postgres_store):
    postgres_store.store_push(push(push_id="source"))
    values = dict(
        observation_id="fixed-id",
        org_id="acme",
        repo="acme/old",
        commit_sha="a" * 40,
        session_id="first",
        source_push_id="source",
        captured_at=T0,
        **IDENTITY,
    )
    assert postgres_store.store_session_commit_observation(
        core.SessionCommitObservation(**values)
    )
    with pytest.raises(core.RepositoryIdentityConflict):
        postgres_store.store_session_commit_observation(
            core.SessionCommitObservation(**{**values, "session_id": "another"})
        )


def test_repository_rename_conflict_and_keyless_delivery_preserve_truth(postgres_store):
    values = dict(
        org_id="acme",
        old_repo="acme/old",
        new_repo="acme/new",
        captured_at=T0,
        source_event_id="delivery",
        **IDENTITY,
    )
    assert postgres_store.store_repository_rename(core.RepositoryRename(**values))
    with pytest.raises(core.RepositoryIdentityConflict):
        postgres_store.store_repository_rename(
            core.RepositoryRename(**{**values, "repository_id": "999"})
        )
    for _ in range(2):
        assert postgres_store.store_repository_rename(
            core.RepositoryRename(**{**values, "source_event_id": None})
        )
    assert len(postgres_store.read_repository_renames("acme")) == 3
    with pytest.raises(core.OperationalReportLimitExceeded):
        postgres_store.read_repository_renames("acme", limit=2)


def test_pr_merge_duplicate_uses_lifetime_and_retains_original_head(postgres_store):
    values = {
        **revision().model_dump(),
        "merge_id": "merged",
        "merged_at": T0,
        "merge_commit_sha": "c" * 40,
    }
    first = core.PullRequestMerge(**values)
    assert postgres_store.store_pull_request_merge(first)
    duplicate = postgres_store.store_pull_request_merge_receipt(
        core.PullRequestMerge(**{**values, "merge_id": "later", "repo": "acme/new"})
    )
    assert duplicate.fact == first and not duplicate.stored
    with pytest.raises(core.RepositoryIdentityConflict):
        postgres_store.store_pull_request_merge(
            core.PullRequestMerge(**{**values, "head_repository_id": "777"})
        )


def test_concurrent_competing_repository_claims_keep_one_ci_identity(postgres_store):
    from concurrent.futures import ThreadPoolExecutor

    def submit(identifier):
        try:
            return postgres_store.store_ci_outcome_receipt(ci(repository_id=identifier))
        except core.RepositoryIdentityConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        receipts = list(pool.map(submit, ("101", "202")))
    assert sum(receipt is not None and receipt.stored for receipt in receipts) == 1
    assert receipts.count(None) == 1
    assert len(postgres_store.read_ci_outcomes("acme")) == 1


def interned(store):
    with store._engine.connect() as connection:
        return connection.execute(
            text(
                "SELECT repository_pk, org_id, provider, host, provider_repository_id "
                "FROM repositories ORDER BY repository_pk"
            )
        ).all()


def merge(**overrides):
    return core.PullRequestMerge(
        **{
            **revision().model_dump(exclude={"schema_version"}),
            "merged_at": T0,
            "merge_commit_sha": "c" * 40,
            **overrides,
        }
    )


NO_HEAD = dict.fromkeys(
    (
        "head_repo",
        "head_repository_provider",
        "head_repository_host",
        "head_repository_id",
    )
)


def test_every_fact_shares_one_interned_identity_per_organization(postgres_store):
    postgres_store.store_push(push(push_id="source"))
    postgres_store.store_ci_outcome(ci())
    postgres_store.store_pull_request_revision(
        revision(head_repo="acme/old", head_repository_id="12345")
    )
    # A repeated receipt, a renamed name and a Fact conflict intern nothing new.
    postgres_store.store_push(push(repo="acme/new"))
    with pytest.raises(core.RepositoryIdentityConflict):
        postgres_store.store_ci_outcome(ci(repository_id="999"))
    assert [row[1:] for row in interned(postgres_store)] == [
        ("acme", "github", "github.com", "12345")
    ]
    postgres_store.store_push(push(org_id="foreign"))
    postgres_store.store_push(push(repository_host="git.acme.test"))
    assert len(interned(postgres_store)) == 3


def test_concurrent_first_writers_share_one_key(postgres_store):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    ready = Barrier(8)

    def store(index):
        ready.wait()
        # Opposite base and head order would deadlock without one intern order.
        pair = ("12345", "999") if index % 2 else ("999", "12345")
        return postgres_store.store_pull_request_revision(
            revision(
                pr_number=index + 1,
                repository_id=pair[0],
                head_repository_id=pair[1],
            )
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert all(pool.map(store, range(8)))
    assert len(interned(postgres_store)) == 2
    assert {
        (row.repository_id, row.head_repository_id)
        for row in postgres_store.read_pull_request_revisions("acme")
    } == {("12345", "999"), ("999", "12345")}


def test_failed_fact_leaves_no_interned_identity(postgres_store):
    postgres_store.store_push(push(push_id="taken"))
    with pytest.raises(core.RepositoryIdentityConflict):
        postgres_store.store_push(push(push_id="taken", repository_id="999"))
    assert [row[-1] for row in interned(postgres_store)] == ["12345"]


@pytest.mark.parametrize("column", ["repository_pk", "head_repository_pk"])
def test_database_rejects_a_cross_tenant_repository(postgres_store, column):
    postgres_store.store_pull_request_revision(revision(revision_id="ours"))
    postgres_store.store_push(push(org_id="foreign"))
    [foreign] = [row[0] for row in interned(postgres_store) if row[1] == "foreign"]
    with pytest.raises(IntegrityError, match="foreign key"):
        with postgres_store._engine.begin() as connection:
            connection.execute(
                text(f"UPDATE pull_request_revisions SET {column} = :key"),
                {"key": foreign},
            )


@pytest.mark.parametrize("kind", ["merge", "revision"])
def test_deleted_fork_keeps_the_pull_request_fact(postgres_store, kind):
    build = merge if kind == "merge" else revision
    store = getattr(postgres_store, f"store_pull_request_{kind}_receipt")
    read = getattr(postgres_store, f"read_pull_request_{kind}s")
    first = build(**NO_HEAD)
    assert store(first).stored
    assert read("acme") == [first]
    with postgres_store._engine.connect() as connection:
        table = f"pull_request_{kind}s"
        assert (
            connection.scalar(text(f"SELECT head_repository_pk FROM {table}")) is None
        )
    # The other direction: a delivery repeats after the fork's deletion.
    whole = build(pr_number=2)
    assert store(whole).stored
    repeated = store(build(pr_number=2, **NO_HEAD))
    assert not repeated.stored and repeated.fact == whole
    # Reverse order: a duplicate delivery carrying a previously unseen head
    # against a stored deleted-fork PR must not orphan a row in `repositories`.
    before_interned = interned(postgres_store)
    reverse_dup = store(build(pr_number=1, head_repository_id="888"))
    assert not reverse_dup.stored and reverse_dup.fact == first
    assert interned(postgres_store) == before_interned
    # A different head still contradicts the retained one.
    with pytest.raises(core.RepositoryIdentityConflict):
        store(build(pr_number=2, head_repository_id="777"))


def test_concurrent_competing_repository_renames_keep_one_identity(postgres_store):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    ready = Barrier(4)

    def store(repo_id: str):
        ready.wait()
        try:
            return postgres_store.store_repository_rename(
                core.RepositoryRename(
                    rename_id=f"rename-{repo_id}",
                    org_id="acme",
                    repository_provider="github",
                    repository_host="github.com",
                    repository_id=repo_id,
                    old_repo="acme/old",
                    new_repo="acme/new",
                    source_event_id="delivery-race-1",
                    captured_at=T0,
                )
            )
        except core.RepositoryIdentityConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(store, ["101", "202", "303", "404"]))
    assert results.count(True) == 1
    assert results.count("conflict") == 3
    assert len(postgres_store.read_repository_renames("acme")) == 1


def test_repository_writes_hold_read_committed_even_on_repeatable_read_engine(
    postgres_database_factory,
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy import create_engine

    engine = create_engine(
        postgres_database_factory(), isolation_level="REPEATABLE READ"
    )
    try:
        store = core.FactStore(engine)
        ready = Barrier(4)

        def write_ci(repo_id: str):
            ready.wait()
            try:
                return store.store_ci_outcome(
                    ci(outcome_id=f"rr-{repo_id}", repository_id=repo_id)
                )
            except core.RepositoryIdentityConflict:
                return "conflict"

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(write_ci, ["101", "202", "303", "404"]))
        assert results.count(True) == 1
        assert results.count("conflict") == 3
        assert len(store.read_ci_outcomes("acme")) == 1

        intern_ready = Barrier(6)

        def write_same_repo(index: int):
            intern_ready.wait()
            return store.store_push(
                push(
                    push_id=f"rr-push-{index}",
                    ref=f"refs/heads/rr-{index}",
                    repository_id="555",
                )
            )

        with ThreadPoolExecutor(max_workers=6) as pool:
            assert all(pool.map(write_same_repo, range(6)))
    finally:
        engine.dispose()


def test_absent_run_attempt_is_one_natural_key(postgres_store):
    first = ci(run_attempt=None)
    assert postgres_store.store_ci_outcome(first)
    assert not postgres_store.store_ci_outcome(ci(run_attempt=None))
    assert postgres_store.store_ci_outcome(ci(run_attempt=1))
    assert (
        postgres_store.read_ci_outcome_by_run(
            "acme", core.CIProvider.GITHUB_ACTIONS, "run-1", run_attempt=None
        )
        == first
    )
