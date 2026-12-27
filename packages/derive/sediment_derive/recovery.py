# SPDX-License-Identifier: AGPL-3.0-or-later
"""Mine clean failed-to-fixed transitions within one workflow definition.

Attempts use provider order. Git must prove a single chain of distinct
commits, even when notifications arrive backwards. Provider completion
times can rule out transitions but cannot establish ancestry. A cancellation
does not spend a failure. A disputed check breaks the chain. Only the last
failure before the first pass supplies a candidate, even if its diff is
unavailable or exceeds the size cap.

**Size cap.** ``RecoveryPolicy.max_recovery_diff_lines`` (default 200) caps
the diff's changed-line count — every ``+``/``-`` line *inside a hunk*, i.e.
added-plus-removed, the same count ``git diff --shortstat`` reports as
insertions + deletions. Counting is hunk-aware (not a bare prefix filter) so
removed content that itself begins ``--`` (an SQL comment, say) renders as
``---…`` in the hunk and still counts, instead of being mistaken for a file
header. The result records every candidate diff's actual line count at this
gate, split into kept (``<=`` cap) and dropped (``>`` cap). Oversized diffs
are skipped and logged, never silently dropped.

**Enrichment.** Each pair's ``failed_inference_call_ids`` are the inference calls
``derive_attributions`` (notes or jaccard) attaches to the *failed* commit,
and its ``fixed_inference_call_ids`` the inference calls attached to the *fixed*
commit — the prompt/response context around the mistake and around its fix,
when any exists. Both come from the same org-wide attribution map, computed
once; projections read both sides (the eval split checks session membership
over the failed *and* fixed sides). This is best-effort: a
pair with no attributed completions on either side is a fine, expected
outcome and is never dropped for lacking them.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import cmp_to_key, lru_cache
from itertools import pairwise
from typing import Literal, assert_never

from sediment_core import (
    CIOutcome,
    CIProvider,
    CIResult,
    FactStore,
    ForgeHost,
    NonEmptyId,
)
from sediment_core.store import FactReader

from .attribution import AttributionPolicy, AttributionSource, derive_attributions
from .repository_context import resolve_derivation_context
from .ci_resolution import (
    CI_RESOLUTION_SKIP_REASONS,
    CIResolutionPolicy,
    CIProvenance,
    WorkflowKey,
    CIResolutionSkipReason,
    derive_ci_resolution_result,
)
from .mirror import MirrorError, MirrorManager, RepoMirror
from .repository_identity import (
    CommitKey,
    RepositoryContext,
    RepositoryIdentity,
    RepositoryKey,
    commit_sort_key,
    declared_repository_key,
    repository_sort_key,
)
from .session_commit import bind_session_commit_keys_result

logger = logging.getLogger("sediment.derive.recovery")

RECOVERY_IMPLEMENTATION_VERSION = "6"
DEFAULT_MAX_RECOVERY_DIFF_LINES = 200
type RecoverySkipReason = (
    CIResolutionSkipReason
    | Literal[
        "unreliable_ci_resolution",
        "workflow_identity_absent",
        "mirror_absent",
        "workflow_conflict",
        "workflow_time_tie",
        "source_time_conflict",
        "ancestry_check_failed",
        "not_ancestor",
        "diff_unavailable",
        "diff_oversized",
    ]
)
RECOVERY_SKIP_REASONS: tuple[RecoverySkipReason, ...] = (
    *CI_RESOLUTION_SKIP_REASONS,
    "unreliable_ci_resolution",
    "workflow_identity_absent",
    "mirror_absent",
    "workflow_conflict",
    "workflow_time_tie",
    "source_time_conflict",
    "ancestry_check_failed",
    "not_ancestor",
    "diff_unavailable",
    "diff_oversized",
)


@dataclass(frozen=True)
class RecoveryPolicy:
    """The tunable recovery-pairing semantics. ``policy_version`` stamps
    every sample's provenance; bump it when tuning any knob so derived
    datasets stay distinguishable. ``attribution`` drives the completion-id
    enrichment step (the same derivation `rollout.py` reuses for jaccard
    commit binding)."""

    max_recovery_diff_lines: int = DEFAULT_MAX_RECOVERY_DIFF_LINES
    policy_version: str = RECOVERY_IMPLEMENTATION_VERSION
    attribution: AttributionPolicy = field(default_factory=AttributionPolicy)
    ci_resolution: CIResolutionPolicy = field(default_factory=CIResolutionPolicy)


@dataclass(frozen=True)
class RecoveryAttributionEvidence:
    """Optional completion enrichment for one side of a Recovery pair."""

    inference_call_id: NonEmptyId
    session_id: NonEmptyId
    attribution_sources: tuple[AttributionSource, ...]
    session_commit_observation_ids: tuple[NonEmptyId, ...] = ()


@dataclass(frozen=True)
class RecoverySample:
    """One red-to-green CI transition and its fixing diff — NOT a fact,
    never persisted (ADR 0001). A projection output for error-recovery
    training rows, not a projected attributed completion — it reads CIOutcome
    facts and the mirror directly, not the attributed-completion layer."""

    org_id: str
    repo: str
    branch: str
    # The check that went red then green — the error state names *what* was
    # failing. Read off the FAILED outcome (the red run defines the error
    # state; both outcomes share the group's workflow identity).
    provider: CIProvider
    ci_instance_host: ForgeHost | None
    workflow_id: NonEmptyId | None
    workflow_name: str
    workflow_path: str | None
    failed_commit_sha: str
    fixed_commit_sha: str
    failed_outcome_id: str
    fixed_outcome_id: str
    recovery_diff: str
    # Attributed inference calls on the failed commit (the mistake side) and on
    # the fixed commit (the fix side). Both sides feed the projection-time
    # eval split — a fix authored by a captured session is eval evidence too.
    failed_inference_call_ids: list[str]
    fixed_inference_call_ids: list[str]
    provenance: CIProvenance
    repository_identity: RepositoryIdentity
    failed_attribution_evidence: tuple[RecoveryAttributionEvidence, ...] = ()
    fixed_attribution_evidence: tuple[RecoveryAttributionEvidence, ...] = ()


@dataclass
class RecoveryResult:
    """The result of recovery-pair derivation: the pairs to project, plus the
    skip tally (reason -> count). Mirrors ``rlvr.Projection``'s shape while
    keeping the domain name ``pairs`` for the emitted recovery samples.
    ``kept_diff_line_counts`` and ``dropped_diff_line_counts`` record the
    actual changed-line count for every candidate whose diff was available
    and reached the size gate, split at ``max_recovery_diff_lines``."""

    pairs: list[RecoverySample] = field(default_factory=list)
    skipped: Counter[str] = field(default_factory=Counter)
    max_recovery_diff_lines: int = DEFAULT_MAX_RECOVERY_DIFF_LINES
    kept_diff_line_counts: list[int] = field(default_factory=list)
    dropped_diff_line_counts: list[int] = field(default_factory=list)


def derive_recovery_pairs(
    store: FactStore,
    mirrors: MirrorManager,
    org_id: str,
    policy: RecoveryPolicy | None = None,
    *,
    policy_digest: str | None = None,
    repository_context: RepositoryContext | None = None,
    as_of: datetime | None = None,
) -> list[RecoverySample]:
    """Compatibility wrapper returning only the derived recovery pairs.

    Use ``derive_recovery_result`` when the caller also needs the structured
    skip-reason tally.
    """
    return derive_recovery_result(
        store,
        mirrors,
        org_id,
        policy,
        policy_digest=policy_digest,
        repository_context=repository_context,
        as_of=as_of,
    ).pairs


def derive_recovery_result(
    store: FactReader,
    mirrors: MirrorManager,
    org_id: str,
    policy: RecoveryPolicy | None = None,
    *,
    policy_digest: str | None = None,
    repository_context: RepositoryContext | None = None,
    as_of: datetime | None = None,
) -> RecoveryResult:
    """Derive workflow transitions within one repeatable-read snapshot."""
    with store.read_snapshot() as snapshot:
        return _derive_recovery_result(
            snapshot,
            mirrors,
            org_id,
            policy,
            policy_digest=policy_digest,
            repository_context=repository_context,
            as_of=as_of,
        )


def _derive_recovery_result(
    store: FactStore,
    mirrors: MirrorManager,
    org_id: str,
    policy: RecoveryPolicy | None = None,
    *,
    policy_digest: str | None = None,
    repository_context: RepositoryContext | None = None,
    as_of: datetime | None = None,
) -> RecoveryResult:
    """Derive recovery pairs inside the caller's fact snapshot."""

    if as_of is None and repository_context is None:
        as_of = store.training_as_of(org_id)
    context = resolve_derivation_context(
        store, org_id, as_of=as_of, repository_context=repository_context
    )
    policy = policy or RecoveryPolicy()
    provenance = CIProvenance(
        commit_verdict=policy.ci_resolution.commit_verdict,
        policy_version=policy.policy_version,
        quarantine_revision=store.quarantine_revision(org_id),
        policy_digest=policy_digest,
    )
    result = RecoveryResult(max_recovery_diff_lines=policy.max_recovery_diff_lines)

    outcomes = store.read_ci_outcomes(
        org_id, include_raw=False, captured_through=context.as_of
    )
    if not outcomes:
        return result

    outcome_by_id = {outcome.outcome_id: outcome for outcome in outcomes}
    ci_result = derive_ci_resolution_result(
        outcomes,
        policy.ci_resolution,
        quarantine_revision=provenance.quarantine_revision,
        repository_context=context,
    )
    result.skipped.update(ci_result.outcome_skips)
    result.skipped.update(ci_result.run_skips)
    by_lineage: dict[WorkflowKey, dict[str, list[CIOutcome]]] = defaultdict(
        lambda: defaultdict(list)
    )
    blocked = ci_result.disputed_workflows.copy()
    for resolution in ci_result.resolutions:
        repository = declared_repository_key(resolution)
        for workflow in resolution.workflow_resolutions:
            if workflow.verdict_outcome_id is None:
                continue
            key = WorkflowKey.of(repository, workflow)
            if workflow.suspected_flake:
                result.skipped["unreliable_ci_resolution"] += 1
                if key:
                    blocked.add((key, resolution.commit_sha))
            elif key is None:
                result.skipped["workflow_identity_absent"] += 1
            else:
                by_lineage[key][resolution.commit_sha].append(
                    outcome_by_id[workflow.verdict_outcome_id]
                )
    for key, sha in blocked:
        if key in by_lineage:
            by_lineage[key][sha] = []

    attribution_evidence_by_commit = _attribution_evidence_by_commit(
        store,
        mirrors,
        org_id,
        policy.attribution,
        policy_digest=policy_digest,
        repository_context=context,
        skipped=result.skipped,
    )

    completions_by_commit = {
        key: sorted({item.inference_call_id for item in value})
        for key, value in attribution_evidence_by_commit.items()
    }

    for lineage in sorted(by_lineage, key=_lineage_order):
        repository, branch = lineage.repository, lineage.branch
        repo = context.repo_for(repository)
        history = by_lineage[lineage]
        with mirrors.read_repository_snapshot([repository]):
            mirror = mirrors.open_repository(repository)
            if mirror is None:
                results = {row.result for rows in history.values() for row in rows}
                if len(results) == 2:
                    result.skipped["mirror_absent"] += 1
                continue
            for failed, outcome in _transitions(mirror, history, result.skipped):
                attempt = _try_pair(
                    mirror,
                    repository,
                    org_id,
                    repo,
                    branch,
                    failed,
                    outcome,
                    completions_by_commit,
                    policy,
                    provenance,
                )
                match attempt:
                    case RecoveryPaired(sample=sample, diff_line_count=diff_line_count):
                        result.pairs.append(
                            replace(
                                sample,
                                failed_attribution_evidence=attribution_evidence_by_commit.get(
                                    CommitKey(repository, sample.failed_commit_sha), ()
                                ),
                                fixed_attribution_evidence=attribution_evidence_by_commit.get(
                                    CommitKey(repository, sample.fixed_commit_sha), ()
                                ),
                            )
                        )
                        result.kept_diff_line_counts.append(diff_line_count)
                    case DiffOversized(diff_line_count=diff_line_count):
                        result.skipped["diff_oversized"] += 1
                        result.dropped_diff_line_counts.append(diff_line_count)
                    case TransitionSkipped(reason=reason):
                        result.skipped[reason] += 1
                    case _:
                        assert_never(attempt)
    return result


def _lineage_order(key: WorkflowKey) -> tuple:
    return (
        repository_sort_key(key.repository),
        key.branch,
        key.provider.value,
        key.ci_instance_host or "",
        key.kind,
        key.value,
    )


class _Incomparable(Exception):
    """No unique order exists for the observed commits."""


def _commit_order(mirror: RepoMirror, history: dict[str, list[CIOutcome]]) -> list[str]:
    @lru_cache(maxsize=4096)
    def precedes(a: str, b: str) -> bool:
        return mirror.is_ancestor(a, b)

    def compare(left: str, right: str) -> int:
        if precedes(left, right):
            return -1
        if precedes(right, left):
            return 1
        raise _Incomparable

    # Sorting a partial order can miss incomparable pairs. Prove the whole
    # chain by checking every adjacent edge before publishing any transition.
    ordered = sorted(history, key=cmp_to_key(compare))
    if any(not precedes(a, b) for a, b in pairwise(ordered)):
        raise _Incomparable
    return ordered


def _unique_check(rows: list[CIOutcome], skipped: Counter[str]) -> CIOutcome | None:
    if not rows:
        return None
    if len(rows) == 1:
        return rows[0]
    if len({row.result for row in rows}) > 1:
        skipped["workflow_conflict"] += 1
        return None
    times = [
        row.occurred_at.astimezone(UTC) if row.occurred_at else None for row in rows
    ]
    if None not in times:
        # Spend a failure on the first pass, even if a subsequent run on
        # that same commit would give a more convenient timestamp.
        boundary = max if rows[0].result == CIResult.FAILED else min
        selected = boundary(at for at in times if at is not None)
        if times.count(selected) == 1:
            return rows[times.index(selected)]
    skipped["workflow_time_tie"] += 1
    return None


def _transitions(
    mirror: RepoMirror, history: dict[str, list[CIOutcome]], skipped: Counter[str]
):
    checks = {sha: _unique_check(rows, skipped) for sha, rows in history.items()}
    if len({row.result for row in checks.values() if row}) < 2:
        return
    try:
        ordered = _commit_order(mirror, history)
    except _Incomparable:
        skipped["not_ancestor"] += 1
        return
    except MirrorError:
        skipped["ancestry_check_failed"] += 1
        return

    failed = None
    for sha in ordered:
        row = checks[sha]
        if row is None or row.result == CIResult.FAILED:
            failed = row
        elif failed is not None:
            start, end = failed.occurred_at, row.occurred_at
            if start and end and start.astimezone(UTC) >= end.astimezone(UTC):
                skipped["source_time_conflict"] += 1
            else:
                yield failed, row
            failed = None


@dataclass(frozen=True)
class RecoveryPaired:
    sample: RecoverySample
    diff_line_count: int


@dataclass(frozen=True)
class DiffOversized:
    diff_line_count: int


@dataclass(frozen=True)
class TransitionSkipped:
    reason: Literal["diff_unavailable"]


PairAttempt = RecoveryPaired | DiffOversized | TransitionSkipped


def _try_pair(
    mirror: RepoMirror,
    repository: RepositoryKey,
    org_id: str,
    repo: str,
    branch: str,
    failed: CIOutcome,
    fixed: CIOutcome,
    completions_by_commit: dict[CommitKey, list[str]],
    policy: RecoveryPolicy,
    provenance: CIProvenance,
) -> PairAttempt:
    """Evaluate one (FAILED, PASSED) transition through diff and size gates."""
    failed_sha, fixed_sha = failed.commit_sha, fixed.commit_sha
    try:
        diff = mirror.diff_range(failed_sha, fixed_sha)
    except MirrorError as exc:
        logger.warning(
            "recovery_diff_unavailable",
            extra={
                "repo": repo,
                "branch": branch,
                "failed_commit": failed_sha,
                "fixed_commit": fixed_sha,
                "error": str(exc),
            },
        )
        return TransitionSkipped("diff_unavailable")

    line_count = _diff_line_count(diff)
    if line_count > policy.max_recovery_diff_lines:
        logger.debug(
            "recovery_diff_oversized",
            extra={
                "repo": repo,
                "branch": branch,
                "failed_commit": failed_sha,
                "fixed_commit": fixed_sha,
                "lines": line_count,
                "max_lines": policy.max_recovery_diff_lines,
            },
        )
        return DiffOversized(line_count)

    return RecoveryPaired(
        sample=RecoverySample(
            org_id=org_id,
            repo=repo,
            branch=branch,
            provider=failed.provider,
            ci_instance_host=failed.ci_instance_host,
            workflow_id=failed.workflow_id,
            workflow_name=failed.workflow_name,
            workflow_path=failed.workflow_path,
            failed_commit_sha=failed_sha,
            fixed_commit_sha=fixed_sha,
            failed_outcome_id=failed.outcome_id,
            fixed_outcome_id=fixed.outcome_id,
            recovery_diff=diff,
            failed_inference_call_ids=list(
                completions_by_commit.get(CommitKey(repository, failed_sha), [])
            ),
            fixed_inference_call_ids=list(
                completions_by_commit.get(CommitKey(repository, fixed_sha), [])
            ),
            provenance=provenance,
            repository_identity=repository.identity,
        ),
        diff_line_count=line_count,
    )


def _diff_line_count(diff: str) -> int:
    """Changed lines in a unified diff: every ``+``/``-`` line inside a hunk
    — added-plus-removed, the same count ``git diff --shortstat`` reports as
    "insertions(+), deletions(-)". Hunk-aware rather than a bare prefix
    filter: the ``+++``/``---`` file headers only appear *outside* hunks, so
    removed content that itself begins ``--`` (an SQL comment) renders as
    ``---…`` inside a hunk and must still count."""
    count = 0
    in_hunk = False
    for line in diff.splitlines():
        if line.startswith("diff --git"):
            in_hunk = False
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line.startswith(("+", "-")):
            count += 1
    return count


def _attribution_evidence_by_commit(
    store: FactStore,
    mirrors: MirrorManager,
    org_id: str,
    policy: AttributionPolicy,
    *,
    policy_digest: str | None,
    repository_context: RepositoryContext,
    skipped: Counter[str],
) -> dict[CommitKey, tuple[RecoveryAttributionEvidence, ...]]:
    """Enrich within the pair's qualified commit namespace and exact boundary."""
    observations = store.read_session_commit_observations(
        org_id, as_of=repository_context.as_of
    )
    binding_result = bind_session_commit_keys_result(
        observations,
        org_id,
        as_of=repository_context.as_of,
        repository_context=repository_context,
    )
    skipped.update(binding_result.skipped)
    bindings = binding_result.bindings
    grouped: dict[CommitKey, dict[tuple[str, str], set[AttributionSource]]] = {}
    for item in derive_attributions(
        store,
        mirrors,
        org_id,
        policy,
        policy_digest=policy_digest,
        repository_context=repository_context,
        as_of=repository_context.as_of,
    ):
        key = repository_context.commit_key(
            org_id,
            item.repo,
            item.commit_sha,
            repository_identity=item.repository_identity,
        )
        if key is None:
            continue  # Attribution already reports its declined source.
        grouped.setdefault(key, {}).setdefault(
            (item.inference_call_id, item.session_id), set()
        ).add(item.attribution_source)
    return {
        key: tuple(
            RecoveryAttributionEvidence(
                inference_call_id=call_id,
                session_id=session_id,
                attribution_sources=tuple(
                    sorted(sources, key=lambda value: value.value)
                ),
                session_commit_observation_ids=tuple(
                    sorted(
                        {
                            item.observation_id
                            for item in bindings.get((key, session_id), ())
                        }
                    )
                ),
            )
            for (call_id, session_id), sources in sorted(grouped[key].items())
        )
        for key in sorted(grouped, key=commit_sort_key)
    }
