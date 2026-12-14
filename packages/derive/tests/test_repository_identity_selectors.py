# SPDX-License-Identifier: AGPL-3.0-or-later
"""Selectors choose a canonical captured repository lifetime."""

from datetime import UTC, datetime, timedelta
from itertools import permutations

import pytest
from sediment_core import (
    CIOutcome,
    CIProvider,
    CIResult,
    OperationalReportLimitExceeded,
    RepositoryReadAmbiguous,
    RepositoryRename,
)
from sediment_derive.repository_identity import (
    RepositoryIdentity,
    RepositoryKey,
    build_repository_context,
    repository_identity_evidence_of,
    repository_read_key,
)
from sediment_derive import repository_context

ORG = "acme-corp"
T0 = datetime(2026, 9, 5, tzinfo=UTC)
IDENTITY = RepositoryIdentity("github", "github.com", "101")


def _fact(fact_id="outcome", **overrides):
    values = dict(
        outcome_id=fact_id,
        org_id=ORG,
        provider=CIProvider.GITHUB_ACTIONS,
        run_id=fact_id,
        repo="acme-corp/old",
        commit_sha="a" * 40,
        branch="main",
        result=CIResult.PASSED,
        workflow_name="CI",
        captured_at=T0,
        repository_provider="github",
        repository_host="github.com",
        repository_id="101",
    )
    values.update(overrides)
    return CIOutcome(**values)


def _context(*facts, renames=(), as_of=T0):
    return build_repository_context(
        [repository_identity_evidence_of(item) for item in facts],
        renames,
        ORG,
        as_of=as_of,
    )


def test_name_selector_resolves_canonical_identity():
    context = _context(_fact())
    selected = context.select_repository(ORG, repo=" ACME-CORP/OLD ")
    assert selected == RepositoryKey(ORG, IDENTITY)
    assert repository_read_key(selected) == ("github", "github.com", "101")


def test_selector_ambiguity_is_order_independent_and_exact_identity_stays_available():
    for facts in permutations((_fact(), _fact("fork", repository_id="202"))):
        context = _context(*facts)
        with pytest.raises(RepositoryReadAmbiguous):
            context.select_repository(ORG, repo="acme-corp/old")
        assert context.select_repository(
            ORG, repository_identity=IDENTITY
        ) == RepositoryKey(ORG, IDENTITY)
        with pytest.raises(ValueError, match="not declared"):
            context.select_repository(
                ORG, repository_identity=IDENTITY, repo="acme-corp/unrelated"
            )
        assert (
            context.select_repository("foreign", repository_identity=IDENTITY) is None
        )
        assert (
            context.select_repository(
                ORG,
                repository_identity=RepositoryIdentity("github", "github.com", "303"),
            )
            is None
        )


def test_conflicting_source_cannot_authorize_a_selector():
    context = _context(_fact(), _fact(repository_id="202"))
    with pytest.raises(RepositoryReadAmbiguous):
        context.select_repository(ORG, repo="acme-corp/old")


def test_rename_boundary_controls_name_selector_visibility():
    rename = RepositoryRename(
        org_id=ORG,
        repository_provider="github",
        repository_host="github.com",
        repository_id="101",
        old_repo="acme-corp/old",
        new_repo="acme-corp/new",
        captured_at=T0 + timedelta(seconds=1),
    )
    before = _context(renames=(rename,))
    assert before.select_repository(ORG, repo="acme-corp/new") is None
    after = _context(renames=(rename,), as_of=rename.captured_at)
    assert after.select_repository(ORG, repo="acme-corp/new") == RepositoryKey(
        ORG, IDENTITY
    )


def test_context_loader_bounds_rename_read_before_pure_resolution(
    postgres_store, monkeypatch
):
    store = postgres_store
    monkeypatch.setattr(
        repository_context, "REPOSITORY_IDENTITY_LIMIT", 2, raising=False
    )
    for index in range(3):
        store.store_repository_rename(
            RepositoryRename(
                rename_id=f"rename-{index}",
                org_id=ORG,
                repository_provider="github",
                repository_host="github.com",
                repository_id="101",
                old_repo=f"acme-corp/old{index}",
                new_repo=f"acme-corp/new{index}",
                captured_at=T0,
            )
        )
    with store.read_snapshot() as snapshot:
        with pytest.raises(OperationalReportLimitExceeded):
            repository_context.read_repository_context(snapshot, ORG, as_of=T0)
