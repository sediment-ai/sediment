# SPDX-License-Identifier: AGPL-3.0-or-later
"""Exact commit reads retain all visible repository lifetimes before pagination."""

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest

from sediment_core import (
    CIOutcome,
    CIProvider,
    CIResult,
    FactTable,
    ForgeProvider,
    Push,
    SessionCommitObservation,
)

BOUNDARY = datetime(2026, 9, 22, tzinfo=UTC)
SHA = "a" * 40


@pytest.mark.parametrize("snapshot_read", [False, True])
@pytest.mark.parametrize("kind", ["observations", "ci"])
def test_exact_commit_filter_precedes_limits_and_preserves_visibility(
    postgres_store, snapshot_read, kind
):
    for identifier, overrides in (
        ("first", {"repo": "acme/a", "repository_id": "1"}),
        ("second", {"repo": "acme/b", "repository_id": "2"}),
        ("unrelated", {"commit_sha": "b" * 40, "repository_id": "3"}),
        ("foreign", {"org_id": "elsewhere", "repository_id": "4"}),
        (
            "future",
            {"captured_at": BOUNDARY + timedelta(microseconds=1), "repository_id": "5"},
        ),
        ("quarantined", {"repository_id": "6"}),
    ):
        common = dict(
            org_id="acme",
            repo="acme/repo",
            repository_provider=ForgeProvider.GITHUB,
            repository_host="github.com",
            repository_id="1",
            commit_sha=SHA,
            captured_at=BOUNDARY,
        )
        common.update(overrides)
        if kind == "observations":
            source_push = Push(
                push_id=f"push-{identifier}",
                org_id=common["org_id"],
                provider=ForgeProvider.GITHUB,
                repo=common["repo"],
                repository_provider=common["repository_provider"],
                repository_host=common["repository_host"],
                repository_id=common["repository_id"],
                clone_url="",
                ref=f"refs/heads/{identifier}",
                before_sha="0" * 40,
                after_sha=common["commit_sha"],
                captured_at=common["captured_at"],
            )
            postgres_store.store_push(source_push)
            fact = SessionCommitObservation(
                observation_id=identifier,
                session_id=identifier,
                source_push_id=source_push.push_id,
                **common,
            )
            postgres_store.store_session_commit_observation(fact)
        else:
            fact = CIOutcome(
                outcome_id=identifier,
                provider=CIProvider.GITHUB_ACTIONS,
                run_id=identifier,
                result=CIResult.PASSED,
                branch="main",
                raw={"evidence": identifier},
                **common,
            )
            postgres_store.store_ci_outcome(fact)
    postgres_store.quarantine_fact(
        "acme",
        FactTable.SESSION_COMMIT_OBSERVATIONS
        if kind == "observations"
        else FactTable.CI_OUTCOMES,
        "quarantined",
        reason="excluded",
    )
    with (
        postgres_store.read_snapshot()
        if snapshot_read
        else nullcontext(postgres_store) as reader
    ):
        method = (
            reader.read_session_commit_observations
            if kind == "observations"
            else reader.read_ci_outcomes
        )
        bounds = {"as_of" if kind == "observations" else "captured_through": BOUNDARY}
        expected = [fact for fact in method("acme", **bounds) if fact.commit_sha == SHA]
        assert method("acme", commit_sha=SHA.upper(), limit=2, **bounds) == expected
        assert method("acme", commit_sha="c" * 40, **bounds) == []
        with pytest.raises(ValueError):
            method("acme", commit_sha="invalid", **bounds)
