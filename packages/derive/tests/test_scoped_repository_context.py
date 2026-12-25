# SPDX-License-Identifier: AGPL-3.0-or-later
"""A scoped context gives the whole organization's answers for its selection."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import insert

from sediment_core import (
    CIOutcome,
    FactTable,
    PullRequestMerge,
    PullRequestRevision,
    Push,
    RepositoryReadAmbiguous,
    RepositoryRename,
    SessionCommitObservation,
)
from sediment_core.postgres_schema import session_commit_observations
from sediment_core.store import _intern_repository
from sediment_derive.repository_context import (
    read_repository_context,
    read_scoped_repository_context,
)
from sediment_derive.repository_identity import (
    RepositoryIdentity,
    build_repository_context,
    repository_identity_evidence_of,
)

ORG = "acme"
T0 = datetime(2026, 9, 20, tzinfo=UTC)
IDENTITY = dict(
    repository_provider="github", repository_host="github.com", repository_id="101"
)


def _push(identifier, **changes):
    return Push(
        **(
            dict(
                push_id=identifier,
                org_id=ORG,
                provider="github",
                repo="acme/original",
                clone_url="https://github.com/acme/original.git",
                ref=f"refs/heads/{identifier}",
                before_sha="0" * 40,
                after_sha="a" * 40,
                captured_at=T0,
                **IDENTITY,
            )
            | changes
        )
    )


def _observation(identifier, source, **changes):
    return SessionCommitObservation(
        **(
            dict(
                observation_id=identifier,
                org_id=ORG,
                repo="acme/original",
                commit_sha="a" * 40,
                session_id=identifier,
                source_push_id=source,
                captured_at=T0,
                **IDENTITY,
            )
            | changes
        )
    )


def _source_keys(facts):
    return {
        (row.source_table, row.source_fact_id, row.role)
        for row in map(repository_identity_evidence_of, facts)
    }


def _contexts(store, facts, as_of=T0, names=frozenset({"acme/original", "acme/edge"})):
    with store.read_snapshot() as snapshot:
        return (
            read_repository_context(snapshot, ORG, as_of=as_of),
            read_scoped_repository_context(
                snapshot,
                ORG,
                as_of=as_of,
                source_keys=_source_keys(facts),
                names=names,
            ),
        )


def _metadata(context):
    return {key: context.observed_repo_slugs(key) for key in context.repository_keys()}


def _assert_parity(full, compact, sources):
    assert _metadata(compact) == _metadata(full)
    for fact in sources:
        assert compact.resolve_fact(fact) == full.resolve_fact(fact)
    names = {repo for names in _metadata(full).values() for repo in names}
    for name in names | {"acme/unknown"}:
        assert compact.resolve_reference(ORG, name) == full.resolve_reference(ORG, name)
        try:
            selected = full.select_repository(ORG, repo=name)
        except RepositoryReadAmbiguous:
            with pytest.raises(RepositoryReadAmbiguous):
                compact.select_repository(ORG, repo=name)
        else:
            assert compact.select_repository(ORG, repo=name) == selected
    for identifier in ("101", "202", "303", "999"):
        identity = RepositoryIdentity("github", "github.com", identifier)
        assert compact.select_repository(ORG, repository_identity=identity) == (
            full.select_repository(ORG, repository_identity=identity)
        )


def test_all_roles_renames_and_reused_slugs_preserve_metadata(postgres_store):
    store = postgres_store
    store.store_push(_push("first"))
    store.store_push(_push("second", repo="acme/second"))
    observed = _observation("observed", "second", repo="acme/inherited")
    store.store_session_commit_observation(observed)
    requested = CIOutcome(
        outcome_id="z-requested",
        org_id=ORG,
        provider="github_actions",
        run_id="requested",
        repo="acme/second",
        commit_sha="a" * 40,
        branch="main",
        result="passed",
        captured_at=T0,
        **IDENTITY,
    )
    store.store_ci_outcome(requested)
    store.store_ci_outcome(
        requested.model_copy(update={"outcome_id": "a-copy", "run_id": "copy"})
    )
    pr = dict(
        org_id=ORG,
        provider="github",
        repo="acme/target",
        pr_number=1,
        head_repo="acme/aaa-head",
        head_repository_provider="github",
        head_repository_host="github.com",
        head_repository_id="101",
        head_ref="feature",
        head_sha="a" * 40,
        base_ref="main",
        base_sha="b" * 40,
        captured_at=T0,
        **(IDENTITY | {"repository_id": "202"}),
    )
    store.store_pull_request_revision(PullRequestRevision(revision_id="revision", **pr))
    store.store_pull_request_merge(
        PullRequestMerge(
            merge_id="merge",
            merge_commit_sha="c" * 40,
            merged_at=T0,
            **(pr | {"head_repo": "acme/merge-head"}),
        )
    )
    for identifier, old, new, repository_id in (
        ("first-edge", "acme/original", "acme/renamed", "101"),
        ("duplicate-edge", "acme/original", "acme/renamed", "101"),
        ("second-edge", "acme/renamed", "acme/last", "101"),
        ("reuse", "acme/second", "acme/other-lifetime", "303"),
    ):
        store.store_repository_rename(
            RepositoryRename(
                rename_id=identifier,
                org_id=ORG,
                old_repo=old,
                new_repo=new,
                captured_at=T0,
                **(IDENTITY | {"repository_id": repository_id}),
            )
        )
    # The pull request's base is another Repository; nothing in 101's names leads
    # there, so this selection must name it.
    full, compact = _contexts(store, [requested, observed], names={"acme/target"})
    _assert_parity(full, compact, [requested, observed])
    key = compact.resolve_fact(requested).key
    # The rename chain ends here, whatever sorts first among the other names.
    assert compact.repo_for(key) == full.repo_for(key) == "acme/last"
    assert "acme/inherited" in compact.observed_repo_slugs(key)
    with pytest.raises(ValueError, match="not declared"):
        compact.select_repository(
            ORG, repo="acme/unknown", repository_identity=key.identity
        )
    with store.read_snapshot() as snapshot:
        evidence, renames = snapshot.read_repository_evidence(
            ORG,
            captured_through=T0,
            source_keys=_source_keys([requested, observed]),
            names={"acme/target"},
        )
    shuffled = build_repository_context(
        reversed(evidence), reversed(renames), ORG, as_of=T0
    )
    _assert_parity(compact, shuffled, [requested, observed])


@pytest.mark.parametrize(
    "source_state", ["visible", "future", "quarantined", "released"]
)
def test_observation_source_visibility_preserves_claims_names_and_reasons(
    postgres_store, source_state
):
    store = postgres_store
    source = _push("source", repo="acme/source-name")
    if source_state == "future":
        source = source.model_copy(update={"captured_at": T0 + timedelta(seconds=1)})
    store.store_push(source)
    identified = _observation("identified", "source", repo="acme/claim")
    store.store_session_commit_observation(identified)
    if source_state in ("quarantined", "released"):
        store.quarantine_fact(ORG, FactTable.PUSHES, source.push_id, reason="test")
    if source_state == "released":
        store.release_fact(ORG, FactTable.PUSHES, source.push_id, reason="test")
    full, compact = _contexts(store, [identified])
    _assert_parity(full, compact, [identified])
    assert compact.resolve_fact(identified).reason == (
        "repository_source_absent"
        if source_state in ("future", "quarantined")
        else None
    )
    if source_state == "future":
        later = source.captured_at
        _assert_parity(*_contexts(store, [identified], later), [identified])


def test_observation_representatives_do_not_merge_invalid_and_valid_sources(
    postgres_store,
):
    store = postgres_store
    store.store_push(_push("identified"))
    variants = [
        _observation("a-missing", "absent", repo="acme/edge"),
        _observation("b-valid", "identified", repo="acme/edge"),
        _observation("d-conflict", "identified", repo="acme/edge", repository_id="202"),
    ]
    # The store refuses these; seed them as a quarantined or late source would leave.
    with store._engine.begin() as connection:
        for row in variants:
            key = _intern_repository(
                connection,
                ORG,
                (row.repository_provider, row.repository_host, row.repository_id),
            )
            values = row.model_dump() | {"repository_pk": key}
            connection.execute(
                insert(session_commit_observations).values(
                    {
                        k: v
                        for k, v in values.items()
                        if k in session_commit_observations.c
                    }
                )
            )
    full, compact = _contexts(store, [])
    _assert_parity(full, compact, variants)
    expected = [
        "repository_source_absent",
        None,
        "repository_identity_conflict",
    ]
    assert [compact.resolve_fact(row).reason for row in variants] == expected


def test_scoped_reader_enforces_boundary_conflict_detection_and_logs_ambiguity(
    postgres_store, caplog
):
    import logging

    from sediment_derive.repository_context import ScopedRepositoryReader

    store = postgres_store
    in_bounds = _push("p-in", repo="acme/one", captured_at=T0)
    second_name = _push("p-two", repo="acme/two", captured_at=T0)
    future_push = _push(
        "p-future",
        repo="acme/future",
        repository_id="303",
        captured_at=T0 + timedelta(hours=1),
    )
    foreign_push = _push(
        "p-foreign", org_id="other-org", repo="other/repo", repository_id="404"
    )
    store.store_push(in_bounds)
    store.store_push(second_name)
    store.store_push(future_push)
    store.store_push(foreign_push)

    with caplog.at_level(logging.INFO, logger="sediment_derive.repository_context"):
        with store.read_snapshot() as snapshot:
            reader = ScopedRepositoryReader(snapshot, ORG, T0)
            ctx = reader.include([in_bounds, future_push, foreign_push])
            # Out-of-boundary and foreign Facts never enter evidence or context.
            assert {row.source_fact_id for row in reader.evidence} == {"p-in", "p-two"}
            assert {key.identity.repository_id for key in ctx.repository_keys()} == {
                "101"
            }
            assert ctx.ambiguous_labels == set(ctx.repository_keys())
            assert "repository_label_ambiguous org_id=acme count=1" in caplog.text

            # Re-including a conflicting copy of an already-loaded source must
            # surface repository_identity_conflict instead of overwriting it.
            conflicting = in_bounds.model_copy(update={"repo": "acme/tampered"})
            updated = reader.include([conflicting])
            assert (
                updated.resolve_source(FactTable.PUSHES, "p-in").reason
                == "repository_identity_conflict"
            )
            # Evidence property is deterministically sorted regardless of call order.
            assert reader.evidence == sorted(
                reader.evidence,
                key=lambda row: (
                    row.captured_at.astimezone(UTC),
                    row.source_table,
                    row.source_fact_id,
                    row.role,
                ),
            )
