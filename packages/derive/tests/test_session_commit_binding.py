# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pure observation binding retains qualified source scope and UTC ordering."""

from datetime import UTC, datetime, timedelta, timezone
from itertools import permutations

import pytest

from sediment_core import ForgeProvider, Push, SessionCommitObservation
from sediment_derive.repository_identity import (
    CommitKey,
    RepositoryIdentity,
    RepositoryKey,
    build_repository_context,
    repository_identity_evidence_of,
)
from sediment_derive.session_commit import bind_session_commit_keys_result


def test_binding_is_deterministic_inclusive_and_utc_ordered():
    boundary = datetime(2026, 9, 6, 12, tzinfo=UTC)
    identity = RepositoryIdentity(ForgeProvider.GITHUB, "github.com", "101")
    pushes = [
        Push(
            push_id=push_id,
            org_id="acme",
            provider=ForgeProvider.GITHUB,
            repo="acme/repo",
            repository_provider=ForgeProvider.GITHUB,
            repository_host="github.com",
            repository_id="101",
            clone_url="https://github.com/acme/repo.git",
            ref=f"refs/heads/{push_id}",
            before_sha="0" * 40,
            after_sha="a" * 40,
            captured_at=boundary,
        )
        for push_id in ("push-a", "push-b")
    ]
    template = SessionCommitObservation(
        observation_id="b",
        org_id="acme",
        session_id="session",
        repo="acme/repo",
        repository_provider=ForgeProvider.GITHUB,
        repository_host="github.com",
        repository_id="101",
        commit_sha="a" * 40,
        source_push_id="push-b",
        captured_at=boundary.astimezone(timezone(timedelta(hours=3))),
    )
    earlier_id = template.model_copy(
        update={
            "observation_id": "a",
            "source_push_id": "push-a",
            "captured_at": boundary,
        }
    )
    late = template.model_copy(
        update={
            "observation_id": "late",
            "captured_at": boundary + timedelta(microseconds=1),
        }
    )
    foreign = template.model_copy(
        update={"observation_id": "foreign", "org_id": "other"}
    )
    context = build_repository_context(
        [
            repository_identity_evidence_of(item)
            for item in (*pushes, template, earlier_id, late)
        ],
        (),
        "acme",
        as_of=boundary,
    )
    commit_key = CommitKey(RepositoryKey("acme", identity), "a" * 40)
    expected = {(commit_key, "session"): (earlier_id, template)}
    for facts in permutations((template, earlier_id, late, foreign)):
        result = bind_session_commit_keys_result(
            facts, "acme", as_of=boundary, repository_context=context
        )
        assert result.bindings == expected
        assert result.skipped == {}
    empty = bind_session_commit_keys_result(
        [], "acme", as_of=boundary, repository_context=context
    )
    assert empty.bindings == {}


def test_binding_rejects_naive_boundary_even_with_no_sources():
    context = build_repository_context(
        (), (), "acme", as_of=datetime(2026, 9, 6, tzinfo=UTC)
    )
    with pytest.raises(ValueError, match="aware datetime"):
        bind_session_commit_keys_result(
            [],
            "acme",
            as_of=datetime(2026, 9, 6),
            repository_context=context,
        )
