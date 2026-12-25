# SPDX-License-Identifier: AGPL-3.0-or-later
"""Scoped evidence proves names and claims without reading the organization."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, func, select, text

from sediment_core import (
    CIOutcome,
    FactTable,
    Push,
    RepositoryRename,
    SessionCommitObservation,
)
from sediment_core.postgres_schema import repositories

T0 = datetime(2026, 9, 20, tzinfo=UTC)
ORG = "acme"
IDENTITY = dict(
    repository_provider="github", repository_host="github.com", repository_id="101"
)


def ci(identifier, **overrides):
    return CIOutcome(
        **dict(
            outcome_id=identifier,
            org_id=ORG,
            provider="github_actions",
            run_id=identifier,
            repo="acme/project",
            commit_sha="a" * 40,
            branch="main",
            result="passed",
            captured_at=T0,
            **IDENTITY,
        )
        | overrides
    )


def push(identifier, **overrides):
    return Push(
        **dict(
            push_id=identifier,
            org_id=ORG,
            provider="github",
            repo="acme/project",
            clone_url="https://github.com/acme/project.git",
            ref=f"refs/heads/{identifier}",
            before_sha="0" * 40,
            after_sha="a" * 40,
            captured_at=T0,
            **IDENTITY,
        )
        | overrides
    )


def observation(identifier, source, **overrides):
    return SessionCommitObservation(
        **dict(
            observation_id=identifier,
            org_id=ORG,
            repo="acme/project",
            commit_sha="a" * 40,
            session_id=identifier,
            source_push_id=source,
            captured_at=T0,
            **IDENTITY,
        )
        | overrides
    )


def rename(identifier, old, new, **overrides):
    return RepositoryRename(
        **dict(
            rename_id=identifier,
            org_id=ORG,
            old_repo=old,
            new_repo=new,
            captured_at=T0,
            **IDENTITY,
        )
        | overrides
    )


def key(identifier):
    return ("github", "github.com", identifier)


def read(store, **selection):
    return store.read_repository_evidence(ORG, captured_through=T0, **selection)


def ids(rows):
    return {row.source_fact_id for row in rows}


def test_one_source_represents_each_name_beside_requested_sources(postgres_store):
    for identifier in ("c", "b", "a"):
        postgres_store.store_ci_outcome(ci(identifier))
    postgres_store.store_ci_outcome(ci("renamed", repo="acme/earlier-name"))
    postgres_store.store_ci_outcome(ci("unnamed", repo=None))
    rows, renames = read(
        postgres_store, source_keys={(FactTable.CI_OUTCOMES, "c", "repo")}
    )
    assert ids(rows) == {"a", "c", "renamed"}
    assert renames == []
    assert ids(read(postgres_store, repositories={key("101")})[0]) == {"a", "renamed"}
    every = read(postgres_store, repositories=None)[0]
    assert ids(every) == {"a", "b", "c", "renamed", "unnamed"}
    assert read(postgres_store) == ([], [])


def test_selection_follows_names_to_every_claim_and_no_further(postgres_store):
    """A name leads to its claimants, whose other names lead to theirs."""
    for identifier, repo, repository in (
        ("selected", "acme/first", "101"),
        ("claims-first", "acme/first", "202"),
        ("other-name", "acme/second", "202"),
        ("claims-second", "acme/second", "303"),
        ("unrelated", "acme/unrelated", "404"),
    ):
        postgres_store.store_ci_outcome(
            ci(identifier, repo=repo, repository_id=repository)
        )
    postgres_store.store_repository_rename(
        rename("edge", "acme/third", "acme/fourth", repository_id="303")
    )
    postgres_store.store_repository_rename(
        rename("reused", "acme/fifth", "acme/third", repository_id="505")
    )
    postgres_store.store_repository_rename(
        rename("unrelated-edge", "acme/six", "acme/seven", repository_id="606")
    )
    expected = {"selected", "claims-first", "other-name", "claims-second"}
    for selection in (
        {"repositories": {key("101")}},
        {"names": {"acme/fifth"}},
        {"source_keys": {(FactTable.CI_OUTCOMES, "other-name", "repo")}},
    ):
        rows, renames = read(postgres_store, **selection)
        assert ids(rows) == expected
        assert [row.rename_id for row in renames] == ["edge", "reused"]


def test_interned_identity_alone_is_not_visible_membership(postgres_store):
    postgres_store.store_push(push("only"))
    postgres_store.quarantine_fact(ORG, FactTable.PUSHES, "only", reason="test")
    with postgres_store._engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(repositories)) == 1
    for selection in (
        {"repositories": {key("101")}},
        {"names": {"acme/project"}},
        {"repositories": None},
    ):
        assert read(postgres_store, **selection) == ([], [])


def test_observations_bring_their_own_visible_source_pushes(postgres_store):
    for identifier in ("first", "second", "late"):
        postgres_store.store_push(
            push(identifier, captured_at=T0 + timedelta(seconds=identifier == "late"))
        )
    for identifier, source in (("a", "late"), ("b", "first"), ("c", "second")):
        postgres_store.store_session_commit_observation(observation(identifier, source))
    rows, _ = read(
        postgres_store,
        source_keys={(FactTable.SESSION_COMMIT_OBSERVATIONS, "c", "repo")},
    )
    # "a" lacks a visible source, so it can't stand for the supported name.
    assert ids(rows) == {"first", "second", "a", "b", "c"}
    assert {row.source_push_id for row in rows if row.source_push_id} == {
        "first",
        "second",
        "late",
    }
    assert all(row.captured_at <= T0 for row in rows)


@pytest.mark.parametrize(
    "keys",
    [
        {(FactTable.INFERENCE_CALLS, "call", "repo")},
        {(FactTable.CI_OUTCOMES, "outcome", "head_repo")},
        {(FactTable.CI_OUTCOMES, "", "repo")},
        {(FactTable.CI_OUTCOMES, "outcome", "bogus")},
    ],
)
def test_source_keys_reject_invalid_roles(postgres_store, keys):
    with pytest.raises(ValueError):
        read(postgres_store, source_keys=keys)


def test_evidence_keeps_snapshot_visibility_and_selects_no_content(postgres_store):
    postgres_store.store_ci_outcome(ci("a"))
    selection = {"repositories": {key("101")}}
    statements = []

    def capture(_connection, _cursor, statement, *_args):
        statements.append(statement)

    event.listen(postgres_store._engine, "before_cursor_execute", capture)
    try:
        with postgres_store.read_snapshot() as snapshot:
            before = read(snapshot, **selection)
            assert ids(before[0]) == {"a"}
            postgres_store.quarantine_fact(
                ORG, FactTable.CI_OUTCOMES, "a", reason="test"
            )
            postgres_store.store_ci_outcome(
                ci("future", captured_at=T0 + timedelta(seconds=1))
            )
            postgres_store.store_ci_outcome(ci("foreign", org_id="elsewhere"))
            statements.clear()
            assert read(snapshot, **selection) == before
            reads = list(statements)
        assert read(postgres_store, **selection) == ([], [])
        postgres_store.release_fact(ORG, FactTable.CI_OUTCOMES, "a", reason="test")
        assert read(postgres_store, **selection) == before
    finally:
        event.remove(postgres_store._engine, "before_cursor_execute", capture)
    assert reads
    for statement in reads:
        for result in statement.split("UNION ALL"):
            selected = result.partition("FROM")[0]
            assert "clone_url" not in selected and "raw" not in selected


def test_unrelated_repositories_neither_refuse_nor_enter_a_selection(postgres_store):
    """The former reader refused an organization above 50,000 identities."""
    postgres_store.store_push(push("selected"))
    with postgres_store._engine.begin() as connection:
        connection.execute(
            text("""
            INSERT INTO repositories (org_id, provider, host, provider_repository_id)
            SELECT 'acme', 'github', 'github.com', (1000 + i)::text
            FROM generate_series(1, 50001) i
        """)
        )
        connection.execute(
            text("""
            INSERT INTO pushes (schema_version, push_id, org_id, repository_pk, repo,
                clone_url, ref, before_sha, after_sha, forced, captured_at)
            SELECT 2, 'unrelated-' || repository_pk, org_id, repository_pk,
                'unrelated/' || provider_repository_id, '""', 'refs/heads/main',
                repeat('0', 40), repeat('a', 40), false, :at
            FROM repositories WHERE provider_repository_id <> '101'
        """),
            {"at": T0},
        )
        connection.execute(text("ANALYZE repositories"))
        connection.execute(text("ANALYZE pushes"))
    plans = []

    def explain(connection, _cursor, statement, parameters, *_args):
        if statement.startswith("SELECT") and "FROM pushes" in statement:
            plans.append(
                "\n".join(
                    row[0]
                    for row in connection.connection.cursor()
                    .execute(f"EXPLAIN {statement}", parameters)
                    .fetchall()
                )
            )

    event.listen(postgres_store._engine, "before_cursor_execute", explain)
    try:
        for selection in (
            {"repositories": {key("101")}},
            {"names": {"acme/project"}},
            {"source_keys": {(FactTable.PUSHES, "selected", "repo")}},
        ):
            assert ids(read(postgres_store, **selection)[0]) == {"selected"}
    finally:
        event.remove(postgres_store._engine, "before_cursor_execute", explain)
    assert plans
    assert not any("Seq Scan on pushes" in plan for plan in plans)
    rows, _ = read(postgres_store, repositories=None)
    assert len(rows) == 50_002


def test_evidence_read_validates_boundary_and_organization(postgres_store):
    with pytest.raises(ValueError):
        postgres_store.read_repository_evidence(
            ORG, captured_through=T0.replace(tzinfo=None)
        )
    with pytest.raises(ValueError):
        postgres_store.read_repository_evidence("bad org", captured_through=T0)


def test_repository_facts_as_of_tracks_visible_facts(postgres_store):
    assert postgres_store.repository_facts_as_of(ORG) is None
    t1 = T0 + timedelta(hours=1)
    t2 = T0 + timedelta(hours=2)
    postgres_store.store_push(push("p1", captured_at=T0))
    postgres_store.store_ci_outcome(ci("c1", captured_at=t1))
    postgres_store.store_repository_rename(
        RepositoryRename(
            rename_id="r1",
            org_id=ORG,
            old_repo="acme/old",
            new_repo="acme/project",
            captured_at=t2,
            **IDENTITY,
        )
    )
    postgres_store.store_push(
        push("other-p", org_id="other", captured_at=T0 + timedelta(hours=5))
    )
    assert postgres_store.repository_facts_as_of(ORG) == t2
    postgres_store.quarantine_fact(
        ORG, FactTable.REPOSITORY_RENAMES, "r1", reason="hide rename"
    )
    assert postgres_store.repository_facts_as_of(ORG) == t1
    postgres_store.release_fact(
        ORG, FactTable.REPOSITORY_RENAMES, "r1", reason="restore rename"
    )
    assert postgres_store.repository_facts_as_of(ORG) == t2


def test_read_pushes_preserves_serialized_clone_url_losslessly(postgres_store):
    exotic_url = 'https://github.com/acme/project\x00\ud800"quoted".git'
    postgres_store.store_push(push("p-exotic", clone_url=exotic_url, captured_at=T0))
    rows = postgres_store.read_pushes(ORG, captured_through=T0)
    assert len(rows) == 1
    assert rows[0].clone_url == exotic_url
    assert rows[0].captured_at == T0


def test_evidence_read_normalizes_names_and_rejects_invalid_names(postgres_store):
    postgres_store.store_push(push("p-case", repo="acme/project"))
    rows, _ = read(postgres_store, names={"Acme/Project"})
    assert ids(rows) == {"p-case"}
    with pytest.raises(ValueError):
        read(postgres_store, names={"acme/project\x00"})


def test_evidence_read_handles_deleted_fork_pr_and_non_expanding_selector(
    postgres_store,
):
    from sediment_core import PullRequestMerge, PullRequestRevision

    postgres_store.store_pull_request_merge(
        PullRequestMerge(
            merge_id="m-deleted",
            org_id=ORG,
            provider="github",
            repo="acme/base",
            pr_number=1,
            head_repo=None,
            head_repository_provider=None,
            head_repository_host=None,
            head_repository_id=None,
            head_ref="fork-branch",
            head_sha="a" * 40,
            base_ref="main",
            base_sha="b" * 40,
            merge_commit_sha="c" * 40,
            merged_at=T0,
            captured_at=T0,
            **IDENTITY,
        )
    )
    postgres_store.store_pull_request_revision(
        PullRequestRevision(
            revision_id="rev-deleted",
            org_id=ORG,
            provider="github",
            repo="acme/base",
            pr_number=1,
            head_repo=None,
            head_repository_provider=None,
            head_repository_host=None,
            head_repository_id=None,
            head_ref="fork-branch",
            head_sha="a" * 40,
            base_ref="main",
            base_sha="b" * 40,
            captured_at=T0,
            **IDENTITY,
        )
    )
    postgres_store.store_repository_rename(
        RepositoryRename(
            rename_id="r-chain-1",
            org_id=ORG,
            old_repo="acme/base",
            new_repo="acme/mid",
            captured_at=T0,
            **IDENTITY,
        )
    )
    postgres_store.store_push(push("p-competing", repo="acme/mid", repository_id="202"))
    rows, renames = read(postgres_store, repositories={key("101")})
    assert {"m-deleted", "rev-deleted", "p-competing"} <= ids(rows)
    assert all(row.role == "repo" for row in rows)
    assert [r.rename_id for r in renames] == ["r-chain-1"]

    # expand=False returns direct matches for the requested key without walking
    # into competing repositories via rename targets.
    direct_rows, direct_renames = postgres_store.read_repository_evidence(
        ORG, captured_through=T0, repositories={key("101")}, expand=False
    )
    assert "p-competing" not in ids(direct_rows)
    assert [r.rename_id for r in direct_renames] == ["r-chain-1"]


def test_snapshot_caches_quarantine_revision_in_single_query(postgres_store):
    rev_queries: list[str] = []

    def record(_conn, _cursor, statement, *_args):
        if "fact_quarantine" in statement:
            rev_queries.append(statement)

    event.listen(postgres_store._engine, "before_cursor_execute", record)
    try:
        with postgres_store.read_snapshot() as snapshot:
            first = snapshot.quarantine_revision(ORG)
            second = snapshot.quarantine_revision(ORG)
            third = snapshot.quarantine_revision(ORG)
        assert first == second == third == 0
    finally:
        event.remove(postgres_store._engine, "before_cursor_execute", record)
    assert len(rev_queries) == 1
