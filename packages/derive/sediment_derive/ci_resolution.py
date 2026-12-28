# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pure attempt-aware resolution of immutable CI outcome facts."""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from itertools import groupby
from typing import Literal

from sediment_core import (
    AttestationSource,
    BranchName,
    CIOutcome,
    CIProvider,
    CIResult,
    CommitSha,
    ForgeHost,
    UtcRepresentableDatetime,
    NonEmptyId,
    OrgId,
    RequiredRepoSlug,
    WorkflowName,
)

from .attachment import index_ci_outcomes_by_commit_key_result
from .provenance import Provenance
from .repository_identity import (
    REPOSITORY_IDENTITY_SKIP_REASONS,
    CommitKey,
    RepositoryContext,
    RepositoryIdentity,
    RepositoryIdentitySkipReason,
    RepositoryKey,
    commit_sort_key,
    repository_identity_of,
)

_VERDICTS = frozenset({CIResult.PASSED, CIResult.FAILED})

CIResolutionSkipReason = (
    Literal[
        "conflicting_run_identity",
        "ambiguous_workflow_verdicts",
    ]
    | RepositoryIdentitySkipReason
)
CI_RESOLUTION_SKIP_REASONS: tuple[CIResolutionSkipReason, ...] = (
    "conflicting_run_identity",
    "ambiguous_workflow_verdicts",
    *sorted(REPOSITORY_IDENTITY_SKIP_REASONS),
)


@dataclass(frozen=True)
class CommitVerdictPolicy:
    """Aggregate independent workflow verdicts after resolving provider retries."""

    mode: Literal["unanimous_only", "any_failed_fails"] = "unanimous_only"
    policy_version: str = "1"

    def __post_init__(self) -> None:
        if self.mode not in ("unanimous_only", "any_failed_fails"):
            raise ValueError("unknown commit verdict mode")
        if not isinstance(self.policy_version, str) or not self.policy_version.strip():
            raise ValueError("commit verdict policy_version must be non-empty")

    def aggregate(self, verdicts: set[CIResult], disputed: bool) -> CIResult | None:
        if disputed:
            return None
        if self.mode == "any_failed_fails" and CIResult.FAILED in verdicts:
            return CIResult.FAILED
        return next(iter(verdicts)) if len(verdicts) == 1 else None


@dataclass(frozen=True, kw_only=True)
class CIProvenance(Provenance):
    commit_verdict: CommitVerdictPolicy


@dataclass(frozen=True)
class CIResolutionPolicy:
    """Versioned reliability policy for CI attempt resolution."""

    clean_reliability: float = 1.0
    suspected_flake_reliability: float = 0.0
    non_verdict_reliability: float = 1.0
    policy_version: str = "4"
    commit_verdict: CommitVerdictPolicy = field(default_factory=CommitVerdictPolicy)

    def __post_init__(self) -> None:
        if not isinstance(self.commit_verdict, CommitVerdictPolicy):
            raise ValueError("commit_verdict must be a CommitVerdictPolicy")
        for name in (
            "clean_reliability",
            "suspected_flake_reliability",
            "non_verdict_reliability",
        ):
            value = getattr(self, name)
            if not isinstance(value, int | float) or isinstance(value, bool):
                raise ValueError(f"CIResolutionPolicy.{name} must be a number")
            if not 0.0 <= value <= 1.0:
                raise ValueError(
                    f"CIResolutionPolicy.{name} must be in [0.0, 1.0] (got {value})"
                )
        if not isinstance(self.policy_version, str) or not self.policy_version.strip():
            raise ValueError("CIResolutionPolicy.policy_version must be non-empty")

    @property
    def digest(self) -> str:
        """Return a stable digest of every resolved policy value."""

        encoded = json.dumps(
            asdict(self), ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode()
        return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class WorkflowKey:
    """One workflow definition within a repository lifetime and CI instance."""

    repository: RepositoryKey
    branch: BranchName
    provider: CIProvider
    ci_instance_host: ForgeHost | None
    kind: Literal["id", "path"]
    value: NonEmptyId

    @classmethod
    def of(
        cls, repository: RepositoryKey, row: CIOutcome | WorkflowCIResolution
    ) -> WorkflowKey | None:
        definition = row.workflow_id or row.workflow_path
        if not definition:
            return None
        return cls(
            repository,
            row.branch,
            row.provider,
            row.ci_instance_host,
            "id" if row.workflow_id else "path",
            definition,
        )


@dataclass(frozen=True)
class WorkflowCIResolution:
    """One provider run lineage after ordering its observable attempts."""

    provider: CIProvider
    ci_instance_host: ForgeHost | None
    run_id: NonEmptyId
    verdict_occurred_at: UtcRepresentableDatetime | None
    attestations: tuple[AttestationSource, ...]
    workflow_id: NonEmptyId | None
    workflow_name: WorkflowName
    workflow_path: WorkflowName | None
    branch: BranchName
    verdict: CIResult | None
    reliability: float | None
    suspected_flake: bool
    source_outcome_ids: tuple[NonEmptyId, ...]
    verdict_outcome_id: NonEmptyId | None
    non_verdict_outcome_ids: tuple[NonEmptyId, ...]


@dataclass(frozen=True)
class CIResolution:
    """One commit's aggregate CI verdict, reliability, and exact evidence ids."""

    org_id: OrgId
    repo: RequiredRepoSlug
    commit_sha: CommitSha
    verdict: CIResult | None
    reliability: float | None
    suspected_flake: bool
    workflow_resolutions: tuple[WorkflowCIResolution, ...]
    source_outcome_ids: tuple[NonEmptyId, ...]
    verdict_outcome_ids: tuple[NonEmptyId, ...]
    non_verdict_outcome_ids: tuple[NonEmptyId, ...]
    provenance: CIProvenance
    repository_identity: RepositoryIdentity


@dataclass
class CIDiagnostics:
    """Each reason belongs to exactly one unit."""

    outcome_skips: Counter[str] = field(default_factory=Counter)
    run_skips: Counter[str] = field(default_factory=Counter)
    commit_skips: Counter[str] = field(default_factory=Counter)

    @property
    def skipped(self) -> dict[str, int]:
        """Disjoint reason lookup for projections with a flat wire contract."""
        return {**self.outcome_skips, **self.run_skips, **self.commit_skips}

    def by_unit(self) -> dict[str, dict[str, int]]:
        return {
            unit: dict(sorted(counts.items()))
            for unit, counts in (
                ("source_outcomes", self.outcome_skips),
                ("runs", self.run_skips),
                ("commits", self.commit_skips),
            )
            if counts
        }


@dataclass
class CIResolutionResult(CIDiagnostics):
    resolutions: list[CIResolution] = field(default_factory=list)
    disputed_workflows: set[tuple[WorkflowKey, CommitSha]] = field(default_factory=set)
    conflicting_commit_keys: frozenset[CommitKey] = field(default_factory=frozenset)
    outcomes_by_commit: dict[CommitKey, tuple[CIOutcome, ...]] = field(
        default_factory=dict
    )


def derive_ci_resolution_result(
    outcomes: Iterable[CIOutcome],
    policy: CIResolutionPolicy | None = None,
    *,
    quarantine_revision: int = 0,
    repository_context: RepositoryContext | None = None,
) -> CIResolutionResult:
    """Resolve attempts within captured repository identity and forge instance.

    Without a repository context, only legacy islands can resolve. A declined
    source prevents its run from becoming a falsely clean partial lineage.
    """

    policy = policy or CIResolutionPolicy()
    provenance = CIProvenance(
        commit_verdict=policy.commit_verdict,
        policy_version=policy.policy_version,
        quarantine_revision=quarantine_revision,
        policy_digest=policy.digest,
    )
    result = CIResolutionResult()

    outcomes = tuple(outcomes)
    if repository_context is not None:
        outcomes = tuple(
            outcome
            for outcome in outcomes
            if outcome.org_id == repository_context.org_id
            and outcome.captured_at.astimezone(UTC) <= repository_context.as_of
        )
    indexed = index_ci_outcomes_by_commit_key_result(
        outcomes,
        repository_context=repository_context,
    )
    result.outcome_skips.update(indexed.skipped)
    keys_by_source = defaultdict(set)
    for commit, sources in indexed.outcomes_by_commit.items():
        for outcome in sources:
            keys_by_source[(outcome.org_id, outcome.outcome_id)].add(commit)
    by_run = defaultdict(list)
    incomplete_runs = set()
    for outcome in outcomes:
        run_key = _run_key(outcome)
        by_run[run_key].append(outcome)
        source = (outcome.org_id, outcome.outcome_id)
        if source in indexed.declined_sources or not keys_by_source[source]:
            incomplete_runs.add(run_key)

    by_commit: dict[CommitKey, list[WorkflowCIResolution]] = defaultdict(list)
    sources_by_commit = defaultdict(list)
    for run_key, run_outcomes in by_run.items():
        keys = set().union(
            *(keys_by_source[(item.org_id, item.outcome_id)] for item in run_outcomes)
        )
        run_outcomes.sort(key=lambda row: row.run_attempt or 0)
        run = _resolve_run(run_outcomes)
        if run_key in incomplete_runs or run.conflict or len(keys) != 1:
            if run_key not in incomplete_runs:
                result.run_skips["conflicting_run_identity"] += 1
                result.conflicting_commit_keys |= keys
            for row in run_outcomes:
                for key in keys_by_source[(row.org_id, row.outcome_id)]:
                    if workflow := WorkflowKey.of(key.repository, row):
                        result.disputed_workflows.add((workflow, row.commit_sha))
            continue
        commit = next(iter(keys))
        sources_by_commit[commit].extend(run_outcomes)
        by_commit[commit].append(_resolve_workflow(run_outcomes, policy, run))

    for commit, sources in sources_by_commit.items():
        result.outcomes_by_commit[commit] = tuple(
            sorted(
                sources,
                key=lambda row: (row.captured_at.astimezone(UTC), row.outcome_id),
            )
        )

    for commit in sorted(by_commit, key=commit_sort_key):
        repository = commit.repository
        repository_identity = repository.identity
        repo = (
            repository_context.repo_for(repository)
            if repository_context is not None
            else min(filter(None, (i.repo for i in result.outcomes_by_commit[commit])))
        )
        workflows = tuple(sorted(by_commit[commit], key=_workflow_key))
        votes = _Votes()
        for workflow in workflows:
            votes.add(WorkflowKey.of(repository, workflow), workflow.verdict)
        verdict = votes.resolve(policy.commit_verdict, result)
        reliability = None
        if verdict is not None:
            reliability = min(
                item.reliability for item in workflows if item.reliability is not None
            )

        result.resolutions.append(
            CIResolution(
                org_id=repository.org_id,
                repo=repo,
                commit_sha=commit.commit_sha,
                verdict=verdict,
                reliability=reliability,
                suspected_flake=any(item.suspected_flake for item in workflows),
                workflow_resolutions=workflows,
                source_outcome_ids=tuple(
                    sorted(
                        outcome_id
                        for item in workflows
                        for outcome_id in item.source_outcome_ids
                    )
                ),
                verdict_outcome_ids=tuple(
                    sorted(
                        item.verdict_outcome_id
                        for item in workflows
                        if item.verdict_outcome_id is not None
                    )
                ),
                non_verdict_outcome_ids=tuple(
                    sorted(
                        outcome_id
                        for item in workflows
                        for outcome_id in item.non_verdict_outcome_ids
                    )
                ),
                provenance=provenance,
                repository_identity=repository_identity,
            )
        )
    return result


def _run_key(outcome: CIOutcome) -> tuple[str, ...]:
    # CI provider and repository provider are distinct captured namespaces. ID
    # stays outside this key: one run cannot claim two repository lifetimes.
    # Attestation stays outside too: independent receipts describe one attempt.
    return (
        outcome.org_id,
        outcome.provider.value,
        str(outcome.repository_provider),
        outcome.repository_host,
        outcome.ci_instance_host or "",
        outcome.run_id,
    )


@dataclass(frozen=True)
class _Run:
    representative: CIOutcome
    verdict: CIResult | None
    suspected_flake: bool
    missing_repo: int
    conflict: bool


_WORKFLOW_FIELDS = ("workflow_id", "workflow_path", "workflow_name")


def _resolve_run(ordered: Iterable[CIOutcome]) -> _Run:
    """Fold one attempt-ordered provider run, preserving one vote per attempt.

    Receipts of one attempt complete each other's absent workflow fields.
    Separate attempts never do.
    """
    selected = None
    definition = None
    target = None
    binary = set()
    missing = 0
    conflict = False
    for _, receipts in groupby(ordered, key=lambda row: row.run_attempt):
        known = {}
        for row in receipts:
            missing += int(row.repo is None)
            claim = (row.repository_id, row.commit_sha, row.branch)
            target = target or claim
            conflict |= claim != target
            claims = {name: getattr(row, name) for name in _WORKFLOW_FIELDS}
            claims["result"] = row.result
            if row.occurred_at is not None:
                claims["occurred_at"] = row.occurred_at.astimezone(UTC)
            for name, value in claims.items():
                if value:
                    conflict |= known.setdefault(name, value) != value
            if selected is None or (
                row.result in _VERDICTS
                and (
                    selected.run_attempt != row.run_attempt
                    or _source_rank(row) < _source_rank(selected)
                )
            ):
                selected = row
            if row.result in _VERDICTS:
                binary.add(row.result)
        attempt = tuple(known.get(name) for name in _WORKFLOW_FIELDS)
        definition = definition or attempt
        conflict |= attempt != definition
    assert selected is not None and definition is not None
    return _Run(
        selected.model_copy(
            update={
                name: value
                for name, value in zip(_WORKFLOW_FIELDS, definition, strict=True)
                if value
            }
        ),
        selected.result if binary else None,
        len(binary) > 1,
        missing,
        conflict,
    )


def _source_rank(row: CIOutcome) -> tuple:
    # Only equivalent copies of an already resolved attempt need a representative.
    return (
        row.occurred_at is None,
        row.attestation != AttestationSource.FORGE,
        row.attestation,
        row.outcome_id,
    )


@dataclass
class _Votes:
    binary: set[CIResult] = field(default_factory=set)
    previous: tuple[WorkflowKey, CIResult] | None = None
    disputed: bool = False

    def add(self, key: WorkflowKey | None, verdict: CIResult | None) -> None:
        if verdict is None:
            return
        self.binary.add(verdict)
        if key:
            if (
                self.previous
                and self.previous[0] == key
                and self.previous[1] != verdict
            ):
                self.disputed = True
            self.previous = (key, verdict)

    def resolve(
        self, policy: CommitVerdictPolicy, diagnostics: CIDiagnostics
    ) -> CIResult | None:
        verdict = policy.aggregate(self.binary, self.disputed)
        if self.binary and verdict is None:
            diagnostics.commit_skips["ambiguous_workflow_verdicts"] += 1
        return verdict


def _resolve_workflow(
    outcomes: list[CIOutcome], policy: CIResolutionPolicy, run: _Run
) -> WorkflowCIResolution:
    first = run.representative
    non_verdicts = [row for row in outcomes if row.result not in _VERDICTS]
    reliability = policy.non_verdict_reliability
    if run.verdict is not None:
        reliability = (
            policy.suspected_flake_reliability
            if run.suspected_flake
            else policy.clean_reliability
        )
        if non_verdicts:
            reliability = min(reliability, policy.non_verdict_reliability)
    return WorkflowCIResolution(
        provider=first.provider,
        ci_instance_host=first.ci_instance_host,
        run_id=first.run_id,
        workflow_id=first.workflow_id,
        workflow_name=first.workflow_name,
        workflow_path=first.workflow_path,
        branch=first.branch,
        verdict=run.verdict,
        verdict_occurred_at=first.occurred_at if run.verdict else None,
        attestations=tuple(sorted({row.attestation for row in outcomes})),
        reliability=reliability,
        suspected_flake=run.suspected_flake,
        source_outcome_ids=tuple(sorted(row.outcome_id for row in outcomes)),
        verdict_outcome_id=first.outcome_id if run.verdict else None,
        non_verdict_outcome_ids=tuple(sorted(row.outcome_id for row in non_verdicts)),
    )


def _workflow_key(resolution: WorkflowCIResolution) -> tuple:
    return (
        resolution.provider.value,
        resolution.ci_instance_host or "",
        resolution.branch,
        resolution.workflow_id or "",
        resolution.workflow_path or "",
        resolution.workflow_name,
        resolution.run_id,
    )


def report_ci_counts(
    snapshot,
    org_id: OrgId,
    as_of: datetime,
    policy: CIResolutionPolicy | None = None,
    *,
    sources_only: bool = False,
) -> CIDiagnostics:
    """Fold complete visible runs and commits with constant application state."""
    counts = CIDiagnostics()
    if sources_only:
        if missing := snapshot.count_unnamed_ci_outcomes(org_id, as_of):
            counts.outcome_skips["repository_identity_absent"] = missing
        return counts

    aggregate = (policy or CIResolutionPolicy()).commit_verdict
    current = None
    votes = _Votes()
    for _, attempts in groupby(snapshot.stream_ci_attempts(org_id, as_of), _run_key):
        run = _resolve_run(attempts)
        if run.missing_repo:
            counts.outcome_skips["repository_identity_absent"] += run.missing_repo
            continue
        if run.conflict:
            counts.run_skips["conflicting_run_identity"] += 1
            continue
        row = run.representative
        repository = RepositoryKey(org_id, repository_identity_of(row))
        commit = CommitKey(repository, row.commit_sha)
        if current != commit:
            votes.resolve(aggregate, counts)
            current = commit
            votes = _Votes()
        votes.add(WorkflowKey.of(repository, row), run.verdict)
    votes.resolve(aggregate, counts)
    return counts
