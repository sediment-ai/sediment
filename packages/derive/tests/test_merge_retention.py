# SPDX-License-Identifier: AGPL-3.0-or-later
"""Merge-retention Derivation tests over real facts and git repositories."""

from datetime import UTC, datetime, timedelta
from contextlib import nullcontext
from pathlib import Path
from typing import get_type_hints

import pytest
from gitfixtures import CART, FIB, commit_all, make_remote, make_work_repo, run_git
from sediment_core import (
    CIOutcome,
    CIProvider,
    CIResult,
    CommitSha,
    FactStore,
    ForgeProvider,
    NonEmptyId,
    OrgId,
    PullRequestMerge,
    PullRequestRevision,
    Push,
    RequiredRepoSlug,
    SessionCommitObservation,
)
from sediment_derive import (
    Attribution,
    MirrorManager,
    Provenance,
    RepositoryIdentity,
    build_repository_context,
    derive_merge_retention_result,
)
from sediment_derive.attribution import AttributionSource
from sediment_derive.merge_retention import (
    MergeMembershipOutcome,
    MergeRetention,
    MergeRetentionResult,
)
from sediment_derive.mirror import RepoMirror
from sediment_derive.repository_identity import repository_identity_evidence_of

ORG = "acme-corp"
REPO = "acme-corp/backend-service"
IDENTITY = RepositoryIdentity(ForgeProvider.GITHUB, "github.com", "101")
T0 = datetime(2026, 9, 3, 12, 0, tzinfo=UTC)
_REPO_FIELDS = dict(
    repository_provider=IDENTITY.provider,
    repository_host=IDENTITY.host,
    repository_id=IDENTITY.repository_id,
)
_PR_FIELDS = dict(
    **_REPO_FIELDS,
    head_repository_provider=IDENTITY.provider,
    head_repository_host=IDENTITY.host,
    head_repository_id=IDENTITY.repository_id,
)


def _identity_for(repo: str) -> RepositoryIdentity:
    if repo == REPO:
        return IDENTITY
    return RepositoryIdentity(ForgeProvider.GITHUB, "github.com", "202")


def _anchor_push(
    repo: str = REPO, *, push_id: str = "push-1", after_sha: str = "a" * 40
) -> Push:
    ident = _identity_for(repo)
    return Push(
        push_id=push_id,
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=repo,
        repository_provider=ident.provider,
        repository_host=ident.host,
        repository_id=ident.repository_id,
        clone_url="https://github.com/acme-corp/backend-service.git",
        ref=f"refs/heads/{push_id}",
        before_sha=None,
        after_sha=after_sha,
        captured_at=T0,
    )


def _context_for(facts, *, as_of: datetime = T0):
    evidence = []
    for fact in facts:
        evidence.append(repository_identity_evidence_of(fact))
        if isinstance(fact, (PullRequestMerge, PullRequestRevision)):
            evidence.append(repository_identity_evidence_of(fact, role="head_repo"))
    return build_repository_context(evidence, (), ORG, as_of=as_of)


class _BoundaryStore:
    def repository_facts_as_of(self, org_id):
        return None

    def read_repository_evidence(self, org_id, **kwargs):
        return [], []

    def read_snapshot(self):
        return nullcontext(self)

    def quarantine_revision(self, org_id: str) -> int:
        return 0

    def read_pull_request_merges(self, org_id: str):
        raise AssertionError("merge fallback read called")

    def read_pull_request_revisions(self, org_id: str):
        raise AssertionError("revision fallback read called")

    def read_ci_outcomes(self, org_id: str):
        raise AssertionError("CI outcome fallback read called")


def test_merge_retention_identity_fields_use_validated_domain_types() -> None:
    hints = get_type_hints(MergeRetention, include_extras=True)

    assert hints["org_id"] == OrgId
    assert hints["repo"] == RequiredRepoSlug
    assert hints["merge_id"] == NonEmptyId
    assert hints["inference_call_id"] == NonEmptyId
    assert hints["session_id"] == NonEmptyId
    assert hints["source_commit_sha"] == CommitSha
    assert hints["head_commit_sha"] == CommitSha
    assert hints["merge_commit_sha"] == CommitSha

    membership_hints = get_type_hints(MergeMembershipOutcome, include_extras=True)
    assert membership_hints["org_id"] == OrgId
    assert membership_hints["repo"] == RequiredRepoSlug
    assert membership_hints["inference_call_id"] == NonEmptyId
    assert membership_hints["session_id"] == NonEmptyId
    assert membership_hints["source_commit_sha"] == CommitSha
    assert membership_hints["merge_id"] == NonEmptyId | None


def _attribution(
    source_sha: str,
    *,
    file_path: str = "math_utils.py",
    suffix: str = "boundary",
    repo: str = REPO,
    source_push_id: str = "push-1",
) -> Attribution:
    return Attribution(
        org_id=ORG,
        repo=repo,
        repository_identity=_identity_for(repo),
        commit_sha=source_sha,
        file_path=file_path,
        inference_call_id=f"inference-{suffix}",
        session_id=f"session-{suffix}",
        similarity_score=1.0,
        attribution_source=AttributionSource.SESSION_COMMIT_OBSERVATION,
        provenance=Provenance(policy_version="1", quarantine_revision=0),
        source_push_id=source_push_id,
    )


def _observations(attributions):
    return [
        SessionCommitObservation(
            observation_id=f"observation/{item.commit_sha}/{item.session_id}",
            org_id=item.org_id,
            repo=item.repo,
            repository_provider=item.repository_identity.provider,
            repository_host=item.repository_identity.host,
            repository_id=item.repository_identity.repository_id,
            commit_sha=item.commit_sha,
            session_id=item.session_id,
            captured_at=T0,
        )
        for item in {
            (item.repo, item.commit_sha, item.session_id): item for item in attributions
        }.values()
    ]


def _store_observations(
    store: FactStore, attributions
) -> list[SessionCommitObservation]:
    observations = _observations(attributions)
    for obs in observations:
        store.store_session_commit_observation(obs)
    return observations


def test_preloaded_merge_evidence_is_authoritative(tmp_path: Path) -> None:
    attrs = [_attribution("a" * 40)]
    obs = _observations(attrs)
    context = _context_for([_anchor_push(), *obs])
    result = derive_merge_retention_result(
        _BoundaryStore(),
        MirrorManager(str(tmp_path / "mirrors")),
        ORG,
        attributions=attrs,
        merges=[],
        revisions=[],
        ci_outcomes=[],
        session_commit_observations=obs,
        repository_context=context,
    )

    assert result.attributed_candidates == 1
    assert result.membership == {"attribution_without_merge": 1}


def test_shuffled_preloaded_inputs_produce_identical_membership(
    tmp_path: Path,
) -> None:
    attributions = [
        _attribution("b" * 40, suffix="second"),
        _attribution("a" * 40, suffix="first"),
    ]
    obs = _observations(attributions)
    context = _context_for([_anchor_push(), *obs])
    kwargs = {
        "merges": [],
        "revisions": [],
        "ci_outcomes": [],
        "repository_context": context,
    }

    first = derive_merge_retention_result(
        _BoundaryStore(),
        MirrorManager(str(tmp_path / "first")),
        ORG,
        attributions=attributions,
        **kwargs,
        session_commit_observations=obs,
    )
    second = derive_merge_retention_result(
        _BoundaryStore(),
        MirrorManager(str(tmp_path / "second")),
        ORG,
        attributions=list(reversed(attributions)),
        **kwargs,
        session_commit_observations=_observations(list(reversed(attributions))),
    )

    assert first == second


def _derive_boundaries(
    tmp_path: Path,
    store: FactStore,
    work: Path,
    *,
    base_sha: str,
    source_sha: str,
    head_sha: str,
    merge_sha: str,
    file_path: str = "math_utils.py",
) -> MergeRetentionResult:
    remote = make_remote(tmp_path, work)
    push = Push(
        push_id="push-1",
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        **_REPO_FIELDS,
        clone_url=str(remote),
        ref="refs/heads/main",
        before_sha=base_sha,
        after_sha=merge_sha,
        captured_at=T0,
    )
    mirrors = MirrorManager(str(tmp_path / "mirrors"))
    mirrors.ensure(push)
    store.store_push(push)
    store.store_pull_request_merge(
        PullRequestMerge(
            merge_id="merge-boundary",
            org_id=ORG,
            provider=ForgeProvider.GITHUB,
            repo=REPO,
            **_PR_FIELDS,
            pr_number=41,
            head_repo=REPO,
            head_ref="feature/query",
            head_sha=head_sha,
            base_ref="main",
            base_sha=base_sha,
            merge_commit_sha=merge_sha,
            merged_at=T0,
            captured_at=T0,
        )
    )
    attrs = [_attribution(source_sha, file_path=file_path)]
    obs = _store_observations(store, attrs)
    return derive_merge_retention_result(
        store,
        mirrors,
        ORG,
        attributions=attrs,
        session_commit_observations=obs,
    )


def test_merge_retention_scores_source_text_at_head_and_merge(
    tmp_path: Path, postgres_store, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = make_work_repo(tmp_path)
    (work / "README.md").write_text("base\n")
    base = commit_all(work, "base")
    (work / "math_utils.py").write_text(FIB)
    (work / "cart.py").write_text(CART)
    source = commit_all(work, "add fibonacci")
    (work / "README.md").write_text("reviewed\n")
    head = commit_all(work, "address review")
    (work / "README.md").write_text("reviewed and merged\n")
    merged = commit_all(work, "merge boundary")
    remote = make_remote(tmp_path, work)
    push = Push(
        push_id="push-1",
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        **_REPO_FIELDS,
        clone_url=str(remote),
        ref="refs/heads/main",
        before_sha=base,
        after_sha=merged,
        captured_at=T0,
    )
    mirrors = MirrorManager(str(tmp_path / "mirrors"))
    mirrors.ensure(push)
    postgres_store.store_push(push)
    merge = PullRequestMerge(
        merge_id="merge-41",
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        **_PR_FIELDS,
        pr_number=41,
        head_repo=REPO,
        head_ref="feature/query",
        head_sha=head,
        base_ref="main",
        base_sha=base,
        merge_commit_sha=merged,
        merged_at=T0,
        captured_at=T0,
    )
    postgres_store.store_pull_request_merge(merge)
    ancestry_calls = 0
    original_is_ancestor = RepoMirror.is_ancestor

    def count_is_ancestor(
        repo_mirror: RepoMirror, ancestor: str, descendant: str
    ) -> bool:
        nonlocal ancestry_calls
        ancestry_calls += 1
        return original_is_ancestor(repo_mirror, ancestor, descendant)

    monkeypatch.setattr(RepoMirror, "is_ancestor", count_is_ancestor)
    attribution = Attribution(
        org_id=ORG,
        repo=REPO,
        repository_identity=IDENTITY,
        commit_sha=source,
        file_path="math_utils.py",
        inference_call_id="inference-1",
        session_id="session-1",
        similarity_score=1.0,
        attribution_source=AttributionSource.SESSION_COMMIT_OBSERVATION,
        provenance=Provenance(policy_version="1", quarantine_revision=0),
        source_push_id="push-1",
    )
    cart_attribution = Attribution(
        org_id=ORG,
        repo=REPO,
        repository_identity=IDENTITY,
        commit_sha=source,
        file_path="cart.py",
        inference_call_id="inference-2",
        session_id="session-2",
        similarity_score=1.0,
        attribution_source=AttributionSource.TOKEN_SIMILARITY,
        provenance=Provenance(policy_version="1", quarantine_revision=0),
        source_push_id="push-1",
    )
    obs = _store_observations(postgres_store, [attribution, cart_attribution])

    result = derive_merge_retention_result(
        postgres_store,
        mirrors,
        ORG,
        attributions=[attribution, cart_attribution],
        session_commit_observations=obs,
    )

    assert result.attributed_candidates == 2
    assert result.joined_candidates == 2
    assert result.membership == {}
    assert result.skipped == {}
    row = next(row for row in result.rows if row.source_file_path == "math_utils.py")
    assert row.pr_number == 41
    assert row.merge_id == "merge-41"
    assert row.source_commit_sha == source
    assert row.source_file_path == "math_utils.py"
    assert row.head_commit_sha == head
    assert row.merge_commit_sha == merged
    assert row.head_retention_score == 1.0
    assert row.merge_retention_score == 1.0
    assert row.inference_call_id == "inference-1"
    assert row.session_id == "session-1"
    assert result.provenance == Provenance(policy_version="3", quarantine_revision=0)
    assert (
        derive_merge_retention_result(
            postgres_store,
            mirrors,
            ORG,
            attributions=[cart_attribution, attribution],
            session_commit_observations=_observations([cart_attribution, attribution]),
        )
        == result
    )
    assert ancestry_calls == 4


def test_merge_retention_uses_exact_ci_membership_when_ancestry_does_not_speak(
    tmp_path: Path, postgres_store
) -> None:
    work = make_work_repo(tmp_path)
    (work / "math_utils.py").write_text("")
    base = commit_all(work, "scaffold")
    run_git(work, "checkout", "-q", "-b", "feature")
    (work / "math_utils.py").write_text(FIB)
    source = commit_all(work, "feature implementation")
    run_git(work, "checkout", "-q", "main")
    (work / "math_utils.py").write_text(FIB)
    head = commit_all(work, "independent integration")
    remote = make_remote(tmp_path, work)
    push = Push(
        push_id="push-1",
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        **_REPO_FIELDS,
        clone_url=str(remote),
        ref="refs/heads/main",
        before_sha=base,
        after_sha=head,
        captured_at=T0,
    )
    mirrors = MirrorManager(str(tmp_path / "mirrors"))
    mirrors.ensure(push)
    postgres_store.store_push(push)
    postgres_store.store_pull_request_merge(
        PullRequestMerge(
            merge_id="merge-ci",
            org_id=ORG,
            provider=ForgeProvider.GITHUB,
            repo=REPO,
            **_PR_FIELDS,
            pr_number=41,
            head_repo=REPO,
            head_ref="feature",
            head_sha=head,
            base_ref="main",
            base_sha=base,
            merge_commit_sha=head,
            merged_at=T0,
            captured_at=T0,
        )
    )
    postgres_store.store_ci_outcome(
        CIOutcome(
            outcome_id="ci-41",
            org_id=ORG,
            provider=CIProvider.GITHUB_ACTIONS,
            run_id="run-41",
            repo=REPO,
            **_REPO_FIELDS,
            commit_sha=source,
            branch="feature",
            result=CIResult.PASSED,
            workflow_name="CI",
            pr_numbers=[41],
            captured_at=T0,
        )
    )
    attribution = Attribution(
        org_id=ORG,
        repo=REPO,
        repository_identity=IDENTITY,
        commit_sha=source,
        file_path="math_utils.py",
        inference_call_id="inference-ci",
        session_id="session-ci",
        similarity_score=1.0,
        attribution_source=AttributionSource.TOKEN_SIMILARITY,
        provenance=Provenance(policy_version="1", quarantine_revision=0),
        source_push_id="push-1",
    )
    obs = _store_observations(postgres_store, [attribution])

    result = derive_merge_retention_result(
        postgres_store,
        mirrors,
        ORG,
        attributions=[attribution],
        session_commit_observations=obs,
    )

    assert result.joined_candidates == 1
    assert result.membership == {}
    assert len(result.rows) == 1
    assert result.rows[0].merge_retention_score == 1.0


def test_merge_retention_joins_merge_reported_after_the_as_of_boundary(
    tmp_path: Path, postgres_store
) -> None:
    """A merge with a ``captured_at`` on time and a ``merged_at`` after
    ``as_of`` still joins. Eligibility is a captured-boundary and
    identity-resolution concern, not a policy filter on the merge's own
    reported timestamp."""
    work = make_work_repo(tmp_path)
    (work / "math_utils.py").write_text("")
    base = commit_all(work, "scaffold")
    run_git(work, "checkout", "-q", "-b", "feature")
    (work / "math_utils.py").write_text(FIB)
    source = commit_all(work, "feature implementation")
    run_git(work, "checkout", "-q", "main")
    (work / "math_utils.py").write_text(FIB)
    head = commit_all(work, "independent integration")
    remote = make_remote(tmp_path, work)
    push = Push(
        push_id="push-1",
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        **_REPO_FIELDS,
        clone_url=str(remote),
        ref="refs/heads/main",
        before_sha=base,
        after_sha=head,
        captured_at=T0,
    )
    mirrors = MirrorManager(str(tmp_path / "mirrors"))
    mirrors.ensure(push)
    postgres_store.store_push(push)
    postgres_store.store_pull_request_merge(
        PullRequestMerge(
            merge_id="merge-late-report",
            org_id=ORG,
            provider=ForgeProvider.GITHUB,
            repo=REPO,
            **_PR_FIELDS,
            pr_number=42,
            head_repo=REPO,
            head_ref="feature",
            head_sha=head,
            base_ref="main",
            base_sha=base,
            merge_commit_sha=head,
            merged_at=T0 + timedelta(days=30),
            captured_at=T0,
        )
    )
    postgres_store.store_ci_outcome(
        CIOutcome(
            outcome_id="ci-42",
            org_id=ORG,
            provider=CIProvider.GITHUB_ACTIONS,
            run_id="run-42",
            repo=REPO,
            **_REPO_FIELDS,
            commit_sha=source,
            branch="feature",
            result=CIResult.PASSED,
            workflow_name="CI",
            pr_numbers=[42],
            captured_at=T0,
        )
    )
    attribution = Attribution(
        org_id=ORG,
        repo=REPO,
        repository_identity=IDENTITY,
        commit_sha=source,
        file_path="math_utils.py",
        inference_call_id="inference-late-report",
        session_id="session-late-report",
        similarity_score=1.0,
        attribution_source=AttributionSource.TOKEN_SIMILARITY,
        provenance=Provenance(policy_version="1", quarantine_revision=0),
        source_push_id="push-1",
    )
    obs = _store_observations(postgres_store, [attribution])

    result = derive_merge_retention_result(
        postgres_store,
        mirrors,
        ORG,
        attributions=[attribution],
        session_commit_observations=obs,
        as_of=T0,
    )

    assert result.joined_candidates == 1
    assert result.membership == {}
    assert len(result.rows) == 1


def test_merge_retention_uses_earlier_revision_after_rebase(
    tmp_path: Path, postgres_store
) -> None:
    work = make_work_repo(tmp_path)
    (work / "README.md").write_text("base\n")
    base = commit_all(work, "base")
    run_git(work, "checkout", "-q", "-b", "original-head")
    (work / "math_utils.py").write_text(FIB)
    source = commit_all(work, "original implementation")
    run_git(work, "checkout", "-q", "main")
    (work / "README.md").write_text("updated base\n")
    rebased_base = commit_all(work, "advance base")
    run_git(work, "checkout", "-q", "-b", "rebased-head")
    (work / "math_utils.py").write_text(FIB)
    final_head = commit_all(work, "rebased implementation")
    remote = make_remote(tmp_path, work)
    push = Push(
        push_id="push-1",
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        **_REPO_FIELDS,
        clone_url=str(remote),
        ref="refs/heads/main",
        before_sha=base,
        after_sha=final_head,
        captured_at=T0,
    )
    mirrors = MirrorManager(str(tmp_path / "mirrors"))
    mirrors.ensure(push)
    postgres_store.store_push(push)
    postgres_store.store_pull_request_revision(
        PullRequestRevision(
            revision_id="revision-original",
            org_id=ORG,
            provider=ForgeProvider.GITHUB,
            repo=REPO,
            **_PR_FIELDS,
            pr_number=41,
            head_repo=REPO,
            head_ref="feature/query",
            head_sha=source,
            base_ref="main",
            base_sha=base,
            captured_at=T0,
        )
    )
    postgres_store.store_pull_request_merge(
        PullRequestMerge(
            merge_id="merge-rebased",
            org_id=ORG,
            provider=ForgeProvider.GITHUB,
            repo=REPO,
            **_PR_FIELDS,
            pr_number=41,
            head_repo=REPO,
            head_ref="feature/query",
            head_sha=final_head,
            base_ref="main",
            base_sha=rebased_base,
            merge_commit_sha=final_head,
            merged_at=T0,
            captured_at=T0,
        )
    )
    attrs = [_attribution(source, suffix="earlier-revision")]
    obs = _store_observations(postgres_store, attrs)

    result = derive_merge_retention_result(
        postgres_store,
        mirrors,
        ORG,
        attributions=attrs,
        session_commit_observations=obs,
    )

    assert result.membership == {}
    assert result.joined_candidates == 1
    assert len(result.rows) == 1
    assert result.rows[0].pr_number == 41
    assert result.rows[0].head_commit_sha == final_head
    assert result.rows[0].merge_commit_sha == final_head
    assert result.rows[0].head_retention_score == 1.0
    assert result.rows[0].merge_retention_score == 1.0


def test_merge_retention_uses_previous_head_when_opened_event_is_absent(
    tmp_path: Path, postgres_store
) -> None:
    work = make_work_repo(tmp_path)
    (work / "README.md").write_text("base\n")
    base = commit_all(work, "base")
    run_git(work, "checkout", "-q", "-b", "original-head")
    (work / "math_utils.py").write_text(FIB)
    source = commit_all(work, "original implementation")
    run_git(work, "checkout", "-q", "main")
    (work / "README.md").write_text("updated base\n")
    rebased_base = commit_all(work, "advance base")
    run_git(work, "checkout", "-q", "-b", "rebased-head")
    (work / "math_utils.py").write_text(FIB)
    final_head = commit_all(work, "rebased implementation")
    remote = make_remote(tmp_path, work)
    push = Push(
        push_id="push-1",
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        **_REPO_FIELDS,
        clone_url=str(remote),
        ref="refs/heads/main",
        before_sha=base,
        after_sha=final_head,
        captured_at=T0,
    )
    mirrors = MirrorManager(str(tmp_path / "mirrors-previous"))
    mirrors.ensure(push)
    postgres_store.store_push(push)
    postgres_store.store_pull_request_revision(
        PullRequestRevision(
            revision_id="revision-sync",
            org_id=ORG,
            provider=ForgeProvider.GITHUB,
            repo=REPO,
            **_PR_FIELDS,
            pr_number=41,
            head_repo=REPO,
            head_ref="feature/query",
            head_sha=final_head,
            base_ref="main",
            base_sha=rebased_base,
            previous_head_sha=source,
            captured_at=T0,
        )
    )
    postgres_store.store_pull_request_merge(
        PullRequestMerge(
            merge_id="merge-rebased-previous",
            org_id=ORG,
            provider=ForgeProvider.GITHUB,
            repo=REPO,
            **_PR_FIELDS,
            pr_number=41,
            head_repo=REPO,
            head_ref="feature/query",
            head_sha=final_head,
            base_ref="main",
            base_sha=rebased_base,
            merge_commit_sha=final_head,
            merged_at=T0,
            captured_at=T0,
        )
    )
    attrs = [_attribution(source, suffix="previous-head")]
    obs = _store_observations(postgres_store, attrs)

    result = derive_merge_retention_result(
        postgres_store,
        mirrors,
        ORG,
        attributions=attrs,
        session_commit_observations=obs,
    )

    assert result.membership == {}
    assert result.joined_candidates == 1
    assert len(result.rows) == 1
    assert result.rows[0].pr_number == 41


def test_merge_retention_drops_join_when_another_pull_request_head_is_unreachable(
    tmp_path: Path, postgres_store
) -> None:
    """An unreadable captured head leaves pull-request membership unresolved."""
    work = make_work_repo(tmp_path)
    (work / "README.md").write_text("base\n")
    base = commit_all(work, "base")
    (work / "math_utils.py").write_text(FIB)
    source = commit_all(work, "add fibonacci")
    (work / "cart.py").write_text(CART)
    later = commit_all(work, "add cart")
    remote = make_remote(tmp_path, work)
    push = Push(
        push_id="push-1",
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        **_REPO_FIELDS,
        clone_url=str(remote),
        ref="refs/heads/main",
        before_sha=base,
        after_sha=later,
        captured_at=T0,
    )
    mirrors = MirrorManager(str(tmp_path / "mirrors-unreachable"))
    mirrors.ensure(push)
    postgres_store.store_push(push)
    for pr_number, merge_id, head_sha, base_sha in (
        (41, "merge-source", source, base),
        (42, "merge-later", later, source),
    ):
        postgres_store.store_pull_request_merge(
            PullRequestMerge(
                merge_id=merge_id,
                org_id=ORG,
                provider=ForgeProvider.GITHUB,
                repo=REPO,
                **_PR_FIELDS,
                pr_number=pr_number,
                head_repo=REPO,
                head_ref=f"feature/{pr_number}",
                head_sha=head_sha,
                base_ref="main",
                base_sha=base_sha,
                merge_commit_sha=head_sha,
                merged_at=T0,
                captured_at=T0,
            )
        )
    postgres_store.store_pull_request_revision(
        PullRequestRevision(
            revision_id="revision-force-pushed-away",
            org_id=ORG,
            provider=ForgeProvider.GITHUB,
            repo=REPO,
            **_PR_FIELDS,
            pr_number=42,
            head_repo=REPO,
            head_ref="feature/42",
            head_sha=later,
            base_ref="main",
            base_sha=source,
            previous_head_sha="0" * 39 + "1",
            captured_at=T0,
        )
    )
    attrs = [_attribution(source, suffix="unreachable-sibling")]
    obs = _store_observations(postgres_store, attrs)

    result = derive_merge_retention_result(
        postgres_store,
        mirrors,
        ORG,
        attributions=attrs,
        session_commit_observations=obs,
    )

    assert result.membership == {"ancestry_check_failed": 1}
    assert [outcome.status for outcome in result.membership_outcomes] == [
        "ancestry_unresolved"
    ]
    assert result.joined_candidates == 0
    assert result.rows == []


def test_merge_retention_drops_ambiguous_pull_request_membership(
    tmp_path: Path, postgres_store
) -> None:
    work = make_work_repo(tmp_path)
    (work / "README.md").write_text("base\n")
    base = commit_all(work, "base")
    (work / "math_utils.py").write_text(FIB)
    source = commit_all(work, "add fibonacci")
    (work / "README.md").write_text("later\n")
    later = commit_all(work, "later work")
    remote = make_remote(tmp_path, work)
    push = Push(
        push_id="push-1",
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        **_REPO_FIELDS,
        clone_url=str(remote),
        ref="refs/heads/main",
        before_sha=None,
        after_sha=later,
        captured_at=T0,
    )
    mirrors = MirrorManager(str(tmp_path / "mirrors"))
    mirrors.ensure(push)
    postgres_store.store_push(push)
    for number, head in ((41, source), (42, later)):
        postgres_store.store_pull_request_merge(
            PullRequestMerge(
                merge_id=f"merge-{number}",
                org_id=ORG,
                provider=ForgeProvider.GITHUB,
                repo=REPO,
                **_PR_FIELDS,
                pr_number=number,
                head_repo=REPO,
                head_ref=f"feature-{number}",
                head_sha=head,
                base_ref="main",
                base_sha=base,
                merge_commit_sha=head,
                merged_at=T0,
                captured_at=T0,
            )
        )
    attribution = Attribution(
        org_id=ORG,
        repo=REPO,
        repository_identity=IDENTITY,
        commit_sha=source,
        file_path="math_utils.py",
        inference_call_id="inference-ambiguous",
        session_id="session-ambiguous",
        similarity_score=1.0,
        attribution_source=AttributionSource.SESSION_COMMIT_OBSERVATION,
        provenance=Provenance(policy_version="1", quarantine_revision=0),
        source_push_id="push-1",
    )
    obs = _store_observations(postgres_store, [attribution])

    result = derive_merge_retention_result(
        postgres_store,
        mirrors,
        ORG,
        attributions=[attribution],
        session_commit_observations=obs,
    )

    assert result.rows == []
    assert result.joined_candidates == 0
    assert result.membership == {"ambiguous_pr_membership": 1}
    assert [outcome.status for outcome in result.membership_outcomes] == ["ambiguous"]
    assert result.membership_outcomes[0].pr_number is None
    assert result.membership_outcomes[0].merge_id is None


def test_merge_retention_excludes_source_commit_already_in_later_pr_base(
    tmp_path: Path, postgres_store
) -> None:
    work = make_work_repo(tmp_path)
    (work / "README.md").write_text("base\n")
    base = commit_all(work, "base")
    run_git(work, "checkout", "-q", "-b", "feature-one")
    (work / "math_utils.py").write_text(FIB)
    source = commit_all(work, "add fibonacci")
    run_git(work, "checkout", "-q", "main")
    run_git(work, "merge", "--no-ff", "feature-one", "-m", "merge feature one")
    first_merge = run_git(work, "rev-parse", "HEAD").strip()
    run_git(work, "checkout", "-q", "-b", "feature-two")
    (work / "cart.py").write_text(CART)
    second_head = commit_all(work, "add cart")
    run_git(work, "checkout", "-q", "main")
    run_git(work, "merge", "--no-ff", "feature-two", "-m", "merge feature two")
    second_merge = run_git(work, "rev-parse", "HEAD").strip()
    remote = make_remote(tmp_path, work)
    push = Push(
        push_id="push-1",
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        **_REPO_FIELDS,
        clone_url=str(remote),
        ref="refs/heads/main",
        before_sha=base,
        after_sha=second_merge,
        captured_at=T0,
    )
    mirrors = MirrorManager(str(tmp_path / "mirrors"))
    mirrors.ensure(push)
    postgres_store.store_push(push)
    for merge in (
        PullRequestMerge(
            merge_id="merge-41",
            org_id=ORG,
            provider=ForgeProvider.GITHUB,
            repo=REPO,
            **_PR_FIELDS,
            pr_number=41,
            head_repo=REPO,
            head_ref="feature-one",
            head_sha=source,
            base_ref="main",
            base_sha=base,
            merge_commit_sha=first_merge,
            merged_at=T0,
            captured_at=T0,
        ),
        PullRequestMerge(
            merge_id="merge-42",
            org_id=ORG,
            provider=ForgeProvider.GITHUB,
            repo=REPO,
            **_PR_FIELDS,
            pr_number=42,
            head_repo=REPO,
            head_ref="feature-two",
            head_sha=second_head,
            base_ref="main",
            base_sha=first_merge,
            merge_commit_sha=second_merge,
            merged_at=T0,
            captured_at=T0,
        ),
    ):
        postgres_store.store_pull_request_merge(merge)
    attribution = Attribution(
        org_id=ORG,
        repo=REPO,
        repository_identity=IDENTITY,
        commit_sha=source,
        file_path="math_utils.py",
        inference_call_id="inference-sequential",
        session_id="session-sequential",
        similarity_score=1.0,
        attribution_source=AttributionSource.SESSION_COMMIT_OBSERVATION,
        provenance=Provenance(policy_version="1", quarantine_revision=0),
        source_push_id="push-1",
    )
    obs = _store_observations(postgres_store, [attribution])

    result = derive_merge_retention_result(
        postgres_store,
        mirrors,
        ORG,
        attributions=[attribution],
        session_commit_observations=obs,
    )

    assert result.membership == {}
    assert result.joined_candidates == 1
    assert [row.pr_number for row in result.rows] == [41]
    assert result.rows[0].merge_commit_sha == first_merge
    assert result.rows[0].merge_retention_score == 1.0


def test_merge_retention_drops_ci_candidate_when_other_membership_is_unresolved(
    tmp_path: Path, postgres_store
) -> None:
    work = make_work_repo(tmp_path)
    (work / "math_utils.py").write_text(FIB)
    source = commit_all(work, "add fibonacci")
    remote = make_remote(tmp_path, work)
    push = Push(
        push_id="push-1",
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        **_REPO_FIELDS,
        clone_url=str(remote),
        ref="refs/heads/main",
        before_sha=None,
        after_sha=source,
        captured_at=T0,
    )
    mirrors = MirrorManager(str(tmp_path / "mirrors"))
    mirrors.ensure(push)
    postgres_store.store_push(push)
    for number, head_sha in ((41, source), (42, "f" * 40)):
        postgres_store.store_pull_request_merge(
            PullRequestMerge(
                merge_id=f"merge-{number}",
                org_id=ORG,
                provider=ForgeProvider.GITHUB,
                repo=REPO,
                **_PR_FIELDS,
                pr_number=number,
                head_repo=REPO,
                head_ref=f"feature-{number}",
                head_sha=head_sha,
                base_ref="main",
                base_sha=source,
                merge_commit_sha=head_sha,
                merged_at=T0,
                captured_at=T0,
            )
        )
    postgres_store.store_ci_outcome(
        CIOutcome(
            outcome_id="ci-41",
            org_id=ORG,
            provider=CIProvider.GITHUB_ACTIONS,
            run_id="run-41",
            repo=REPO,
            **_REPO_FIELDS,
            commit_sha=source,
            branch="feature-41",
            result=CIResult.PASSED,
            workflow_name="CI",
            pr_numbers=[41],
            captured_at=T0,
        )
    )
    attribution = Attribution(
        org_id=ORG,
        repo=REPO,
        repository_identity=IDENTITY,
        commit_sha=source,
        file_path="math_utils.py",
        inference_call_id="inference-unresolved",
        session_id="session-unresolved",
        similarity_score=1.0,
        attribution_source=AttributionSource.SESSION_COMMIT_OBSERVATION,
        provenance=Provenance(policy_version="1", quarantine_revision=0),
        source_push_id="push-1",
    )
    obs = _store_observations(postgres_store, [attribution])

    result = derive_merge_retention_result(
        postgres_store,
        mirrors,
        ORG,
        attributions=[attribution],
        session_commit_observations=obs,
    )

    assert result.rows == []
    assert result.joined_candidates == 0
    assert result.membership == {"ancestry_check_failed": 1}
    assert [outcome.status for outcome in result.membership_outcomes] == [
        "ancestry_unresolved"
    ]


def test_merge_retention_scores_squash_merge_copy(
    tmp_path: Path, postgres_store
) -> None:
    work = make_work_repo(tmp_path)
    (work / "README.md").write_text("base\n")
    base = commit_all(work, "base")
    run_git(work, "checkout", "-q", "-b", "feature")
    (work / "math_utils.py").write_text(FIB)
    source = commit_all(work, "add fibonacci")
    run_git(work, "checkout", "-q", "main")
    run_git(work, "merge", "--squash", "feature")
    merged = commit_all(work, "squash feature")

    result = _derive_boundaries(
        tmp_path,
        postgres_store,
        work,
        base_sha=base,
        source_sha=source,
        head_sha=source,
        merge_sha=merged,
    )

    assert result.skipped == {}
    assert len(result.rows) == 1
    assert result.rows[0].head_retention_score == 1.0
    assert result.rows[0].merge_retention_score == 1.0


def test_merge_retention_scores_rebased_copy(tmp_path: Path, postgres_store) -> None:
    work = make_work_repo(tmp_path)
    (work / "README.md").write_text("base\n")
    original_base = commit_all(work, "base")
    run_git(work, "checkout", "-q", "-b", "feature")
    (work / "math_utils.py").write_text(FIB)
    source = commit_all(work, "add fibonacci")
    run_git(work, "checkout", "-q", "main")
    (work / "base.txt").write_text("base advanced\n")
    merge_base = commit_all(work, "advance base")
    run_git(work, "cherry-pick", source)
    merged = run_git(work, "rev-parse", "HEAD").strip()

    result = _derive_boundaries(
        tmp_path,
        postgres_store,
        work,
        base_sha=merge_base,
        source_sha=source,
        head_sha=source,
        merge_sha=merged,
    )

    assert original_base != merge_base
    assert not result.membership
    assert len(result.rows) == 1
    assert result.rows[0].merge_retention_score == 1.0


def test_merge_retention_scores_later_refactor_below_one(
    tmp_path: Path, postgres_store
) -> None:
    work = make_work_repo(tmp_path)
    (work / "README.md").write_text("base\n")
    base = commit_all(work, "base")
    (work / "math_utils.py").write_text(FIB)
    source = commit_all(work, "add fibonacci")
    (work / "math_utils.py").write_text(
        "def fibonacci(n: int) -> int:\n"
        "    values = [0, 1]\n"
        "    for _ in range(2, n + 1):\n"
        "        values.append(values[-1] + values[-2])\n"
        "    return values[n]\n"
    )
    head = commit_all(work, "refactor fibonacci")

    result = _derive_boundaries(
        tmp_path,
        postgres_store,
        work,
        base_sha=base,
        source_sha=source,
        head_sha=head,
        merge_sha=head,
    )

    assert len(result.rows) == 1
    assert 0.0 < result.rows[0].head_retention_score < 1.0
    assert result.rows[0].merge_retention_score == result.rows[0].head_retention_score


def test_merge_retention_counts_deleted_source_file(
    tmp_path: Path, postgres_store
) -> None:
    work = make_work_repo(tmp_path)
    (work / "README.md").write_text("base\n")
    base = commit_all(work, "base")
    (work / "math_utils.py").write_text(FIB)
    source = commit_all(work, "add fibonacci")
    (work / "math_utils.py").unlink()
    head = commit_all(work, "delete fibonacci")

    result = _derive_boundaries(
        tmp_path,
        postgres_store,
        work,
        base_sha=base,
        source_sha=source,
        head_sha=head,
        merge_sha=head,
    )

    assert result.rows == []
    assert result.joined_candidates == 1
    assert result.skipped == {"head_path_unresolved": 1}


def test_merge_retention_follows_unique_rename(tmp_path: Path, postgres_store) -> None:
    work = make_work_repo(tmp_path)
    (work / "README.md").write_text("base\n")
    base = commit_all(work, "base")
    (work / "old.py").write_text(FIB)
    source = commit_all(work, "add fibonacci")
    (work / "old.py").rename(work / "new.py")
    head = commit_all(work, "rename fibonacci")

    result = _derive_boundaries(
        tmp_path,
        postgres_store,
        work,
        base_sha=base,
        source_sha=source,
        head_sha=head,
        merge_sha=head,
        file_path="old.py",
    )

    assert result.skipped == {}
    assert len(result.rows) == 1
    assert result.rows[0].head_file_path == "new.py"
    assert result.rows[0].merge_file_path == "new.py"


def test_merge_retention_counts_missing_mirror_after_exact_ci_membership(
    tmp_path: Path, postgres_store
) -> None:
    source = "a" * 40
    postgres_store.store_push(_anchor_push(after_sha=source))
    postgres_store.store_pull_request_merge(
        PullRequestMerge(
            merge_id="merge-missing-mirror",
            org_id=ORG,
            provider=ForgeProvider.GITHUB,
            repo=REPO,
            **_PR_FIELDS,
            pr_number=41,
            head_repo=REPO,
            head_ref="feature",
            head_sha="b" * 40,
            base_ref="main",
            base_sha="c" * 40,
            merge_commit_sha="d" * 40,
            merged_at=T0,
            captured_at=T0,
        )
    )
    postgres_store.store_ci_outcome(
        CIOutcome(
            outcome_id="ci-missing-mirror",
            org_id=ORG,
            provider=CIProvider.GITHUB_ACTIONS,
            run_id="run-missing-mirror",
            repo=REPO,
            **_REPO_FIELDS,
            commit_sha=source,
            branch="feature",
            result=CIResult.PASSED,
            workflow_name="CI",
            pr_numbers=[41],
            captured_at=T0,
        )
    )
    attrs = [_attribution(source, suffix="missing-mirror")]
    obs = _store_observations(postgres_store, attrs)

    result = derive_merge_retention_result(
        postgres_store,
        MirrorManager(str(tmp_path / "missing-mirrors")),
        ORG,
        attributions=attrs,
        session_commit_observations=obs,
    )

    assert result.rows == []
    assert result.joined_candidates == 1
    assert result.skipped == {"mirror_absent": 1}
    assert len(result.membership_outcomes) == 1
    outcome = result.membership_outcomes[0]
    assert outcome.status == "joined"
    assert outcome.pr_number == 41
    assert outcome.merge_id == "merge-missing-mirror"
    assert outcome.source_commit_sha == source
    assert outcome.source_file_path == "math_utils.py"


def test_merge_retention_preserves_outcome_without_pull_request_membership(
    tmp_path: Path, postgres_store
) -> None:
    source = "a" * 40
    postgres_store.store_push(_anchor_push(after_sha=source))
    attrs = [_attribution(source, suffix="without-merge")]
    obs = _store_observations(postgres_store, attrs)

    result = derive_merge_retention_result(
        postgres_store,
        MirrorManager(str(tmp_path / "missing-mirrors")),
        ORG,
        attributions=attrs,
        session_commit_observations=obs,
    )

    assert result.rows == []
    assert result.membership == {"attribution_without_merge": 1}
    assert len(result.membership_outcomes) == result.attributed_candidates == 1
    outcome = result.membership_outcomes[0]
    assert outcome.status == "without_merge"
    assert outcome.pr_number is None
    assert outcome.merge_id is None


def test_merge_retention_is_independent_of_fact_insertion_order(
    tmp_path: Path, postgres_store_factory
) -> None:
    work = make_work_repo(tmp_path)
    (work / "README.md").write_text("base\n")
    base = commit_all(work, "base")
    (work / "math_utils.py").write_text(FIB)
    (work / "cart.py").write_text(CART)
    source = commit_all(work, "add fibonacci")
    (work / "README.md").write_text("reviewed\n")
    final_head = commit_all(work, "address review")
    remote = make_remote(tmp_path, work)
    push = Push(
        push_id="push-order",
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        **_REPO_FIELDS,
        clone_url=str(remote),
        ref="refs/heads/main",
        before_sha=base,
        after_sha=final_head,
        captured_at=T0,
    )
    merge = PullRequestMerge(
        merge_id="merge-order",
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        **_PR_FIELDS,
        pr_number=41,
        head_repo=REPO,
        head_ref="feature",
        head_sha=final_head,
        base_ref="main",
        base_sha=base,
        merge_commit_sha=final_head,
        merged_at=T0,
        captured_at=T0,
    )
    ci = CIOutcome(
        outcome_id="ci-order",
        org_id=ORG,
        provider=CIProvider.GITHUB_ACTIONS,
        run_id="run-order",
        repo=REPO,
        **_REPO_FIELDS,
        commit_sha=source,
        branch="feature",
        result=CIResult.PASSED,
        workflow_name="CI",
        pr_numbers=[41],
        captured_at=T0,
    )
    first_revision = PullRequestRevision(
        revision_id="revision-order-first",
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        **_PR_FIELDS,
        pr_number=41,
        head_repo=REPO,
        head_ref="feature",
        head_sha=source,
        base_ref="main",
        base_sha=base,
        captured_at=T0,
    )
    second_revision = PullRequestRevision(
        revision_id="revision-order-second",
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        **_PR_FIELDS,
        pr_number=41,
        head_repo=REPO,
        head_ref="feature",
        head_sha=final_head,
        base_ref="main",
        base_sha=base,
        previous_head_sha=source,
        captured_at=T0,
    )
    mirrors = MirrorManager(str(tmp_path / "mirrors"))
    mirrors.ensure(push)
    _, first = postgres_store_factory()
    _, second = postgres_store_factory()
    attributions = [
        _attribution(source, suffix="order-fib", source_push_id=push.push_id),
        _attribution(
            source,
            file_path="cart.py",
            suffix="order-cart",
            source_push_id=push.push_id,
        ),
    ]
    observations = _observations(attributions)
    first.store_push(push)
    for obs in observations:
        first.store_session_commit_observation(obs)
    first.store_pull_request_merge(merge)
    first.store_pull_request_revision(first_revision)
    first.store_pull_request_revision(second_revision)
    first.store_ci_outcome(ci)
    second.store_ci_outcome(ci)
    second.store_pull_request_revision(second_revision)
    second.store_pull_request_revision(first_revision)
    second.store_pull_request_merge(merge)
    second.store_push(push)
    for obs in reversed(observations):
        second.store_session_commit_observation(obs)

    first_result = derive_merge_retention_result(
        first,
        mirrors,
        ORG,
        attributions=attributions,
        session_commit_observations=observations,
    )
    second_result = derive_merge_retention_result(
        second,
        mirrors,
        ORG,
        attributions=list(reversed(attributions)),
        session_commit_observations=list(reversed(observations)),
    )

    assert first_result == second_result


def test_unobserved_candidate_is_coverage_gap_before_merge_interpretation(
    tmp_path: Path, postgres_store
) -> None:
    postgres_store.store_push(_anchor_push())
    result = derive_merge_retention_result(
        postgres_store,
        MirrorManager(str(tmp_path / "mirrors")),
        ORG,
        attributions=[
            _attribution("a" * 40),
            _attribution("a" * 40, file_path="other.py"),
        ],
        merges=[],
        revisions=[],
        ci_outcomes=[],
        session_commit_observations=[],
    )
    assert result.membership_outcomes == []
    assert result.rows == []
    assert result.skipped["session_commit_unobserved"] == 1
    assert result.membership == {}


def test_merge_retention_uses_exact_quoted_additions_and_counts_each_section_once(
    tmp_path: Path, postgres_store_factory
) -> None:
    _, postgres_store = postgres_store_factory()
    work = make_work_repo(tmp_path)
    (work / "README.md").write_text("base\n")
    base = commit_all(work, "base")
    paths = ['quoted"file.js', "space file.js"]
    for path in paths:
        (work / path).write_text("++counter;\n" * 4)
    (work / "binary.js").write_bytes(b"binary\x00text")
    source = commit_all(work, "authored counters")
    initial = _derive_boundaries(
        tmp_path,
        postgres_store,
        work,
        base_sha=base,
        source_sha=source,
        head_sha=source,
        merge_sha=source,
        file_path=paths[0],
    )
    assert len(initial.rows) == 1
    assert initial.skipped == {"unsupported_diff_section": 1}
    mirrors = MirrorManager(str(tmp_path / "mirrors"))
    attributions = [
        _attribution(source, file_path=path, suffix=str(index))
        for index, path in enumerate(paths)
    ]
    for observation in _observations(attributions):
        postgres_store.store_session_commit_observation(observation)
    result = derive_merge_retention_result(
        postgres_store, mirrors, ORG, attributions=attributions
    )
    assert len(result.rows) == 2
    assert result.skipped == {"unsupported_diff_section": 1}
    assert all(
        row.head_retention_score == row.merge_retention_score == 1.0
        for row in result.rows
    )
    assert result.provenance.policy_version == "3"
    assert (
        derive_merge_retention_result(
            postgres_store, mirrors, ORG, attributions=attributions
        )
        == result
    )
    assert (
        derive_merge_retention_result(
            postgres_store, mirrors, ORG, attributions=list(reversed(attributions))
        )
        == result
    )

    _, shuffled_store = postgres_store_factory()
    for merge in postgres_store.read_pull_request_merges(ORG):
        shuffled_store.store_pull_request_merge(merge)
    for push in postgres_store.read_pushes(ORG):
        shuffled_store.store_push(push)
    for observation in reversed(postgres_store.read_session_commit_observations(ORG)):
        shuffled_store.store_session_commit_observation(observation)
    assert (
        derive_merge_retention_result(
            shuffled_store, mirrors, ORG, attributions=list(reversed(attributions))
        )
        == result
    )


def test_preloaded_joined_pull_requests_count_qualified_repo_prs(tmp_path):
    """Preloaded merge boundaries can exceed the store's one-PR UNIQUE key."""
    from sediment_core import ForgeProvider

    work = make_work_repo(tmp_path)
    (work / "README").write_text("base")
    base = commit_all(work, "base")
    run_git(work, "checkout", "-b", "first")
    (work / "math_utils.py").write_text(FIB)
    first = commit_all(work, "first head")
    run_git(work, "checkout", "-b", "second", base)
    (work / "math_utils.py").write_text(CART)
    second = commit_all(work, "second head")
    remote = make_remote(tmp_path, work)
    mirrors = MirrorManager(str(tmp_path / "mirrors"))
    other_repo = "acme-corp/other"
    pushes = []
    for push_id, repo in (("push-1", REPO), ("push-2", other_repo)):
        ident = _identity_for(repo)
        p = Push(
            push_id=push_id,
            org_id=ORG,
            provider=ForgeProvider.GITHUB,
            repo=repo,
            repository_provider=ident.provider,
            repository_host=ident.host,
            repository_id=ident.repository_id,
            clone_url=str(remote),
            ref="refs/heads/second",
            before_sha=base,
            after_sha=second,
            captured_at=T0,
        )
        mirrors.ensure(p)
        pushes.append(p)
    attributions = [
        _attribution(first, suffix="first", source_push_id="push-1"),
        _attribution(second, suffix="second", source_push_id="push-1"),
        _attribution(first, suffix="other", repo=other_repo, source_push_id="push-2"),
    ]
    merges = [
        PullRequestMerge(
            merge_id=f"merge-{index}",
            org_id=ORG,
            provider=ForgeProvider.GITHUB,
            repo=item.repo,
            repository_provider=item.repository_identity.provider,
            repository_host=item.repository_identity.host,
            repository_id=item.repository_identity.repository_id,
            pr_number=41,
            head_repo=item.repo,
            head_repository_provider=item.repository_identity.provider,
            head_repository_host=item.repository_identity.host,
            head_repository_id=item.repository_identity.repository_id,
            head_ref="feature",
            head_sha=item.commit_sha,
            base_ref="main",
            base_sha=base,
            merge_commit_sha=item.commit_sha,
            merged_at=T0,
            captured_at=T0,
        )
        for index, item in enumerate(attributions)
    ]
    obs = _observations(attributions)
    context = _context_for([*pushes, *merges, *obs])

    def derive(attrs, facts):
        return derive_merge_retention_result(
            _BoundaryStore(),
            mirrors,
            ORG,
            attributions=attrs,
            merges=facts,
            revisions=[],
            ci_outcomes=[],
            session_commit_observations=_observations(attrs),
            repository_context=context,
            as_of=T0,
        )

    result = derive(attributions, merges)
    assert len(result.rows) == 3
    assert result.joined_pull_requests == 2
    assert result == derive(list(reversed(attributions)), list(reversed(merges)))


def test_merge_candidate_file_and_unobserved_edge_counts_are_distinct(tmp_path):
    observed = [_attribution("a" * 40, file_path=name) for name in ("a.py", "b.py")]
    unobserved = [
        _attribution("b" * 40, file_path=name, suffix="unobserved")
        for name in ("a.py", "b.py")
    ]
    obs = _observations(observed)
    context = _context_for([_anchor_push(), *obs])
    result = derive_merge_retention_result(
        _BoundaryStore(),
        MirrorManager(str(tmp_path / "mirrors")),
        ORG,
        attributions=[*observed, *unobserved],
        merges=[],
        revisions=[],
        ci_outcomes=[],
        session_commit_observations=obs,
        repository_context=context,
        as_of=T0,
    )
    assert result.attributed_candidates == 2
    assert result.skipped["session_commit_unobserved"] == 1
    assert result.membership["attribution_without_merge"] == 2


def test_unresolvable_facts_do_not_poison_unrelated_prs_in_base_repo(
    tmp_path: Path, postgres_store
) -> None:
    work = make_work_repo(tmp_path)
    (work / "README.md").write_text("base\n")
    base = commit_all(work, "base")
    (work / "math_utils.py").write_text(FIB)
    source = commit_all(work, "add fibonacci")
    remote = make_remote(tmp_path, work)
    push = Push(
        push_id="push-1",
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        **_REPO_FIELDS,
        clone_url=str(remote),
        ref="refs/heads/main",
        before_sha=base,
        after_sha=source,
        captured_at=T0,
    )
    normal_merge = PullRequestMerge(
        merge_id="merge-normal",
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        **_PR_FIELDS,
        pr_number=10,
        head_repo=REPO,
        head_ref="feature",
        head_sha=source,
        base_ref="main",
        base_sha=base,
        merge_commit_sha=source,
        merged_at=T0,
        captured_at=T0,
    )
    deleted_fork_merge = PullRequestMerge(
        merge_id="merge-deleted-fork",
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        **_REPO_FIELDS,
        pr_number=99,
        head_repo=None,
        head_repository_provider=None,
        head_repository_host=None,
        head_repository_id=None,
        head_ref="contributor-branch",
        head_sha="9" * 40,
        base_ref="main",
        base_sha=base,
        merge_commit_sha=base,
        merged_at=T0,
        captured_at=T0,
    )
    postgres_store.store_push(push)
    postgres_store.store_pull_request_merge(normal_merge)
    postgres_store.store_pull_request_merge(deleted_fork_merge)
    # Neither does a nameless CI outcome for another commit.
    postgres_store.store_ci_outcome(
        CIOutcome(
            org_id=ORG,
            provider="github_actions",
            run_id="nameless",
            repo=None,
            commit_sha="7" * 40,
            branch="other",
            result="passed",
            pr_numbers=[555],
            captured_at=T0,
            **_REPO_FIELDS,
        )
    )
    mirrors = MirrorManager(str(tmp_path / "mirrors"))
    mirrors.ensure(push, repository_context=_context_for([push]))
    attrs = [_attribution(source, file_path="math_utils.py")]
    obs = _store_observations(postgres_store, attrs)

    result = derive_merge_retention_result(
        postgres_store,
        mirrors,
        ORG,
        attributions=attrs,
        session_commit_observations=obs,
    )
    assert result.membership == {}
    assert result.joined_candidates == 1
    assert len(result.rows) == 1
    assert result.rows[0].pr_number == 10


@pytest.mark.parametrize("same_commit", [True, False])
def test_declined_repo_less_ci_outcome_marks_only_its_commit_uncertain(
    tmp_path: Path, postgres_store, same_commit
) -> None:
    source = "a" * 40
    postgres_store.store_push(_anchor_push(after_sha=source))
    postgres_store.store_ci_outcome(
        CIOutcome(
            outcome_id="ci-no-repo",
            org_id=ORG,
            provider="github_actions",
            run_id="run-no-repo",
            repo=None,
            commit_sha=source if same_commit else "7" * 40,
            branch="main",
            result="passed",
            pr_numbers=[7],
            captured_at=T0,
            **_REPO_FIELDS,
        )
    )
    attrs = [_attribution(source, suffix="no-repo-ci")]
    obs = _store_observations(postgres_store, attrs)
    result = derive_merge_retention_result(
        postgres_store,
        MirrorManager(str(tmp_path / "missing-mirrors")),
        ORG,
        attributions=attrs,
        session_commit_observations=obs,
    )
    reason, status = (
        ("ancestry_check_failed", "ancestry_unresolved")
        if same_commit
        else ("attribution_without_merge", "without_merge")
    )
    assert result.membership == {reason: 1}
    assert [outcome.status for outcome in result.membership_outcomes] == [status]
