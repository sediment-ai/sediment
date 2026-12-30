# SPDX-License-Identifier: AGPL-3.0-or-later
"""Per-model Attribution, CI, and direct Developer decisions.

Resolve CI against the complete evidence population before counting distinct
commits per model. Attach decisions independently of commit evidence (ADR 0014).
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from math import ceil
from types import MappingProxyType
from typing import Annotated, Literal

from pydantic import Field
from sediment_core import (
    CallRef,
    CIOutcome,
    CIResult,
    DecisionVerdictKind,
    DeveloperDecision,
    FactStore,
    FactTable,
    InferenceCall,
    ModelName,
    NonEmptyId,
    Push,
    SessionCommitObservation,
)
from sediment_core.store import (
    InferenceCallIdentity,
    InferenceCallSummary,
    OperationalReportLimitExceeded,
    _FactSnapshot,
)
from sediment_derive import (
    MirrorManager,
    Provenance,
    derive_abandonment,
    derive_attribution_result,
    derive_attribution_share,
    derive_ci_resolution_result,
    derive_fate_result,
    read_repository_context,
)
from sediment_derive.abandonment import session_skip_reason
from sediment_derive.attachment import (
    index_ci_outcomes_by_commit_key_result,
    join_decisions_by_call_ref_result,
)
from sediment_derive.attribution_share import (
    AttributionShareAlert,
    AttributionSharePolicy,
    RepoAttributionShare,
    check_attribution_share_alerts,
)
from sediment_derive.ci_resolution import (
    CIResolution,
    CIResolutionPolicy,
    CIResolutionResult,
    report_ci_counts,
    CIProvenance,
    WorkflowKey,
)
from sediment_derive.inference_call import (
    inference_fact_id,
    inference_model,
    inference_observed_at,
)
from sediment_derive.repository_context import validate_context_boundary
from sediment_derive.repository_identity import (
    REPOSITORY_IDENTITY_SKIP_REASONS,
    CommitKey,
    RepositoryContext,
    RepositoryKey,
    declared_repository_key,
    repository_identity_evidence_of,
    repository_identity_of,
    repository_read_key,
    resolve_repository_rows,
)
from sediment_derive.session_commit import (
    SessionCommitBindingResult,
    bind_session_commit_keys_result,
)
from sediment_derive.stats import MIN_DRIFT_CASES, wilson_score_interval
from sediment_derive.survival import FatePolicy, FateResult
from sediment_derive.survival_scoring import four_gram_containment

from .attributed_completions import (
    AbandonmentSummary,
    AttributedCompletion,
    AttributedCompletionPolicy,
    AttributedCompletionResult,
    assemble_attributed_completions_result,
    build_abandonment_summary,
)
from .operational_scope import (
    SUPPORTING_FACT_LIMIT,
    OperationalCohort,
    OperationalReportScope,
    ReportSources,
    load_operational_cohort,
    read_scoped_ci_outcomes,
    scoped_attribution_commits,
)

logger = logging.getLogger(__name__)

# Label for a failed CI run whose sender omitted ``workflow_name``. Keeping the
# empty string as a key would render as "=3" in the table and {"": 3} in the
# JSON; Sediment shows absent values visibly and never guesses them.
UNNAMED_WORKFLOW_LABEL = "unnamed"


def _report_now(now: datetime | None, context: RepositoryContext | None) -> datetime:
    boundary = (
        now if now is not None else (context.as_of if context else datetime.now(UTC))
    )
    if boundary.tzinfo is None or boundary.utcoffset() is None:
        raise ValueError("report boundary must be timezone-aware")
    boundary = boundary.astimezone(UTC)
    if context is not None and context.as_of != boundary:
        raise ValueError("repository context boundary differs from report boundary")
    return boundary


NonNegativeInt = Annotated[int, Field(ge=0)]
UnitRate = Annotated[float, Field(ge=0.0, le=1.0)]


class CIGrain(StrEnum):
    COMMIT = "commit"


@dataclass(frozen=True)
class OutcomeReportPolicy:
    """Resolve CI once per repository commit."""

    ci_resolution: CIResolutionPolicy = field(default_factory=CIResolutionPolicy)
    policy_version: str = "7"


@dataclass(frozen=True)
class ModelOutcomeReport:
    """One model's outcome row — attribution, CI, and acceptance.

    ``attribution_rate`` is a **lower bound**: JACCARD attribution
    matches on token overlap, so a completion that shipped after substantial
    edits can fall below the attribution threshold and never become an
    attributed completion. Compare it across models under the same conditions;
    do not interpret it as an absolute retention number.
    ``docs/agents/domain.md`` carries the comparison caveats.

    A rate, its interval, and ``mean_similarity`` are ``None`` when their
    denominator is zero. A measured zero keeps its positive denominator.
    """

    model: ModelName
    # The ``since_days`` this row was computed under; ``None`` means all
    # history. Carried on the row so a JSON consumer knows the window
    # without re-reading the CLI invocation.
    since_days: int | None
    completions: NonNegativeInt
    attributed_inference_calls: NonNegativeInt
    attribution_rate: UnitRate | None
    attribution_rate_ci: tuple[UnitRate, UnitRate] | None
    ci_linked: NonNegativeInt
    ci_passed: NonNegativeInt
    ci_pass_rate: UnitRate | None
    ci_pass_rate_ci: tuple[UnitRate, UnitRate] | None
    explicit_accepts: NonNegativeInt
    explicit_rejects: NonNegativeInt
    mean_similarity: UnitRate | None
    provenance: CIProvenance
    grain: CIGrain
    # Distinct repository-qualified commits behind ``attributed_inference_calls``.
    # ``ci_linked`` is already a unique commit count.
    attributed_commits: NonNegativeInt = 0
    attribution_rate_ci_unavailable_reason: (
        Literal["no_trials", "commit_identity_unresolved", "repeated_commit_calls"]
        | None
    ) = None
    ci_failures_by_workflow: dict[str, NonNegativeInt] = field(default_factory=dict)
    explicit_rejects_by_agent_harness: dict[str, NonNegativeInt] = field(
        default_factory=dict
    )
    fates: dict[str, NonNegativeInt] = field(default_factory=dict)
    explicit_accept_fates: dict[str, NonNegativeInt] = field(default_factory=dict)
    fates_with_external_changes: dict[str, NonNegativeInt] = field(default_factory=dict)
    session_commit_unobserved: NonNegativeInt = 0
    session_commit_observation_ids: tuple[NonEmptyId, ...] = ()


@dataclass(frozen=True)
class ModelCommitEvidence:
    """Commits behind one model's rates, for checking comparison assumptions.

    A call with any unresolved edge has unknown overlap, even when another
    edge for that same call resolves.
    """

    attributed_calls_by_commit: Mapping[CommitKey, frozenset[str]] = field(
        default_factory=dict
    )
    ci_passed_by_commit: Mapping[CommitKey, bool] = field(default_factory=dict)
    unresolved_call_ids: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if isinstance(self.attributed_calls_by_commit, Mapping):
            object.__setattr__(
                self,
                "attributed_calls_by_commit",
                MappingProxyType(dict(self.attributed_calls_by_commit)),
            )
        if isinstance(self.ci_passed_by_commit, Mapping):
            object.__setattr__(
                self,
                "ci_passed_by_commit",
                MappingProxyType(dict(self.ci_passed_by_commit)),
            )

    @property
    def repeated_commit_calls(self) -> bool:
        return any(len(calls) > 1 for calls in self.attributed_calls_by_commit.values())

    def validate_for(self, row: ModelOutcomeReport) -> None:
        calls = self.attributed_calls_by_commit
        trials = self.ci_passed_by_commit
        unresolved = self.unresolved_call_ids
        if (
            not isinstance(calls, Mapping)
            or not isinstance(trials, Mapping)
            or not isinstance(unresolved, (frozenset, set))
            or any(not isinstance(key, CommitKey) for key in calls)
            or any(not isinstance(key, CommitKey) for key in trials)
            or any(
                not isinstance(ids, (frozenset, set))
                or not ids
                or any(not isinstance(cid, str) or not cid for cid in ids)
                for ids in calls.values()
            )
            or any(not isinstance(cid, str) or not cid for cid in unresolved)
            or not isinstance(row.completions, int)
            or isinstance(row.completions, bool)
            or row.completions < 0
            or row.attributed_inference_calls > row.completions
        ):
            raise ValueError("commit evidence does not match model report row")
        call_ids = set(unresolved)
        for ids in calls.values():
            call_ids.update(ids)
        if (
            len(calls) != row.attributed_commits
            or len(call_ids) != row.attributed_inference_calls
            or len(trials) != row.ci_linked
            or not trials.keys() <= calls.keys()
            or any(type(verdict) is not bool for verdict in trials.values())
            or sum(trials.values()) != row.ci_passed
        ):
            raise ValueError("commit evidence does not match model report row")


@dataclass(frozen=True)
class ModelOutcomeReportResult:
    """Model rows, coverage diagnostics, and Attribution share for one cohort.

    ``commit_evidence`` is keyed by model and stays out of the serialized report.
    """

    rows: list[ModelOutcomeReport]
    attribution_share: list[RepoAttributionShare] = field(default_factory=list)
    attribution_alerts: list[AttributionShareAlert] = field(default_factory=list)
    abandonment: AbandonmentSummary = field(default_factory=AbandonmentSummary)
    fate_skipped: dict[str, int] = field(default_factory=dict)
    fate_provenance: Provenance | None = None
    repository_skipped: dict[str, dict[str, int]] = field(default_factory=dict)
    ci_skipped: dict[str, dict[str, int]] = field(default_factory=dict)
    commit_evidence: dict[str, ModelCommitEvidence] = field(default_factory=dict)


@dataclass(frozen=True)
class ModelReportInputsResult:
    """Selected inputs and separate source/edge repository loss units."""

    completions: list[InferenceCall]
    attributed_completions: list[AttributedCompletion]
    qualified_commits: tuple[CommitKey | None, ...]
    repository_skipped: dict[str, dict[str, int]]


def scope_model_report_evidence(
    completions: Iterable[InferenceCall],
    attributed_completions: Iterable[AttributedCompletion],
    scope: OperationalReportScope,
) -> tuple[list[InferenceCall], list[AttributedCompletion]]:
    """Select one Inference-call cohort and its evidence through ``as_of``."""
    cohort_start, cohort_end = (
        bound.astimezone(UTC) for bound in scope.observed_between
    )
    as_of = scope.as_of.astimezone(UTC)
    scoped_completions = [
        call
        for call in completions
        if call.captured_at.astimezone(UTC) <= as_of
        and cohort_start <= inference_observed_at(call).astimezone(UTC) < cohort_end
    ]
    cohort_ids = {inference_fact_id(call) for call in scoped_completions}
    scoped_rows = []
    for row in attributed_completions:
        if row.inference_call_id not in cohort_ids:
            continue
        decisions = [
            decision
            for decision in row.decisions
            if decision.captured_at.astimezone(UTC) <= as_of
        ]
        if row.abandonment is not None and (
            row.abandonment.as_of.astimezone(UTC) > as_of
            or not any(
                decision.verdict_kind is DecisionVerdictKind.EXPLICIT_ACCEPT
                for decision in decisions
            )
        ):
            continue
        kept_decision_ids = {decision.decision_id for decision in decisions}
        scoped_rows.append(
            replace(
                row,
                decisions=decisions,
                edit_retentions=tuple(
                    item
                    for item in row.edit_retentions
                    if item.decision_id in kept_decision_ids
                ),
                ci_outcomes=[
                    outcome
                    for outcome in row.ci_outcomes
                    if outcome.captured_at.astimezone(UTC) <= as_of
                ],
            )
        )
    return scoped_completions, scoped_rows


@dataclass(frozen=True)
class _ReportCIPopulation:
    result: CIResolutionResult
    resolutions: dict[CommitKey, CIResolution]


def _prepare_report_ci(
    population: Iterable[CIOutcome] | None,
    rows: Iterable[AttributedCompletion],
    context: RepositoryContext | None,
    boundary: datetime,
    policy: CIResolutionPolicy | None = None,
) -> _ReportCIPopulation:
    """Resolve the full CI population before filtering calls or splitting by model."""
    outcomes = tuple(
        _unique_report_facts(
            (
                fact
                for fact in (
                    population
                    if population is not None
                    else (fact for row in rows for fact in row.ci_outcomes)
                )
                if (context is None or fact.org_id == context.org_id)
                and fact.captured_at.astimezone(UTC) <= boundary
            ),
            "outcome_id",
        )
    )
    result = derive_ci_resolution_result(outcomes, policy, repository_context=context)
    resolutions = {}
    for resolution in result.resolutions:
        key = (
            context.commit_key(
                resolution.org_id,
                resolution.repo,
                resolution.commit_sha,
                repository_identity=resolution.repository_identity,
            )
            if context
            else CommitKey(
                RepositoryKey(resolution.org_id, resolution.repository_identity),
                resolution.commit_sha,
            )
        )
        if key is not None:
            resolutions[key] = resolution
    return _ReportCIPopulation(result, resolutions)


def _ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def model_report_inputs(
    completions: Iterable[InferenceCall],
    attributed_completions: Iterable[AttributedCompletion],
    since_days: int | None,
    now: datetime,
    *,
    repository_context: RepositoryContext | None = None,
    ci_population: Iterable[CIOutcome] | None = None,
) -> tuple[list[InferenceCall], list[AttributedCompletion]]:
    """Select report inputs and qualify CI by captured Session observations."""
    result = model_report_inputs_result(
        completions,
        attributed_completions,
        since_days,
        now,
        repository_context=repository_context,
        ci_population=ci_population,
    )
    return result.completions, result.attributed_completions


def model_report_inputs_result(
    completions: Iterable[InferenceCall],
    attributed_completions: Iterable[AttributedCompletion],
    since_days: int | None,
    now: datetime,
    *,
    repository_context: RepositoryContext | None = None,
    ci_population: Iterable[CIOutcome] | _ReportCIPopulation | None = None,
) -> ModelReportInputsResult:
    """Use complete repository context and the declared CI population.

    If ci_population is omitted, all supplied artifacts declare their carried CI
    as the whole available population. Store-backed consumers pass complete
    metadata through the same boundary before selecting a report cohort.
    """
    if now.utcoffset() is None:
        raise ValueError("now must be an aware datetime")
    if repository_context is not None and repository_context.as_of != now.astimezone(
        UTC
    ):
        raise ValueError("repository context must match report boundary")
    cutoff = now - timedelta(days=since_days) if since_days is not None else None
    now = now.astimezone(UTC)
    cutoff = cutoff.astimezone(UTC) if cutoff is not None else None
    all_completions = [
        call
        for call in completions
        if call.captured_at.astimezone(UTC) <= now
        and (repository_context is None or call.org_id == repository_context.org_id)
    ]
    all_rows = list(attributed_completions)
    if not isinstance(ci_population, _ReportCIPopulation):
        ci_population = _prepare_report_ci(
            ci_population, all_rows, repository_context, now
        )
    completions_by_id = {inference_fact_id(c): c for c in all_completions}

    def _in_window(observed_at: datetime) -> bool:
        observed_at = observed_at.astimezone(UTC)
        return observed_at <= now and (cutoff is None or observed_at >= cutoff)

    windowed_completions = [
        completion
        for completion in all_completions
        if _in_window(inference_observed_at(completion))
    ]
    windowed_attributed_completions = [
        attributed_completion
        for attributed_completion in all_rows
        if (
            completion := completions_by_id.get(attributed_completion.inference_call_id)
        )
        is not None
        and (completion.org_id, completion.session_id)
        == (attributed_completion.org_id, attributed_completion.session_id)
        and _in_window(inference_observed_at(completion))
    ]
    # Canonical evidence remains available to training. The report projects only
    # CI outcomes whose Session edge has a matching observation at this boundary.
    if repository_context is not None:
        contexts = {repository_context.org_id: repository_context}
    else:
        observations = _unique_report_facts(
            (fact for row in all_rows for fact in row.session_commit_observations),
            "observation_id",
        )
        outcomes = _unique_report_facts(
            (fact for row in all_rows for fact in row.ci_outcomes), "outcome_id"
        )
        contexts = {
            org_id: resolve_repository_rows(
                (
                    repository_identity_evidence_of(fact)
                    for fact in (*observations, *outcomes)
                    if fact.org_id == org_id
                ),
                (),
                org_id,
                as_of=now,
            )
            for org_id in {row.org_id for row in all_rows}
        }
    observations = _unique_report_facts(
        (
            fact
            for row in windowed_attributed_completions
            for fact in row.session_commit_observations
        ),
        "observation_id",
    )
    outcomes = _unique_report_facts(
        (fact for row in windowed_attributed_completions for fact in row.ci_outcomes),
        "outcome_id",
    )
    bindings = {}
    losses = {
        "attribution_edges": Counter(),
        "session_observations": Counter(),
        "ci_outcomes": Counter(),
    }
    ci_by_commit = {}
    for org_id, context in contexts.items():
        bound = bind_session_commit_keys_result(
            observations, org_id, as_of=now, repository_context=context
        )
        losses["session_observations"].update(bound.skipped)
        bindings.update(bound.bindings)
        indexed = index_ci_outcomes_by_commit_key_result(
            outcomes, repository_context=context
        )
        losses["ci_outcomes"].update(indexed.skipped)
        ci_by_commit.update(indexed.outcomes_by_commit)
    valid_ci_sources = {
        (item.org_id, item.outcome_id)
        for sources in ci_population.result.outcomes_by_commit.values()
        for item in sources
    }
    factual_rows = []
    qualified_commits = []
    declined_edges = set()
    for row in windowed_attributed_completions:
        context = contexts.get(row.org_id)
        commit = _report_commit_key(row, context)
        reason = None
        if row.abandonment is None:
            if commit is None:
                reason = "repository_identity_unresolved"
            elif repository_context is not None:
                source = context.resolve_source(FactTable.PUSHES, row.source_push_id)
                if source.key is None:
                    reason = source.reason
                elif source.key != commit.repository:
                    reason = "repository_identity_conflict"
        if reason is not None:
            edge = _report_edge_key(row)
            if edge not in declined_edges:
                losses["attribution_edges"][reason] += 1
                declined_edges.add(edge)
            commit = None
        qualified_commits.append(commit)
        exact_observations = tuple(
            fact
            for fact in bindings.get((commit, row.session_id), ())
            if fact in row.session_commit_observations
        )
        eligible_outcomes = ci_by_commit.get(commit, ()) if exact_observations else ()
        factual_rows.append(
            replace(
                row,
                session_commit_observations=exact_observations,
                ci_outcomes=[
                    item
                    for item in eligible_outcomes
                    if item in row.ci_outcomes
                    and (item.org_id, item.outcome_id) in valid_ci_sources
                ],
            )
        )
    for unit, reasons in losses.items():
        for reason, count in sorted(reasons.items()):
            logger.warning(
                "Model report repository loss unit=%s reason=%s count=%d",
                unit,
                reason,
                count,
            )
    return ModelReportInputsResult(
        windowed_completions,
        factual_rows,
        tuple(qualified_commits),
        {
            unit: dict(sorted(reasons.items()))
            for unit, reasons in losses.items()
            if reasons
        },
    )


def _unique_report_facts(facts: Iterable, identity_field: str) -> list:
    """Remove artifact fan-out while retaining contradictory copies for resolution."""
    grouped = defaultdict(list)
    for fact in facts:
        copies = grouped[(fact.org_id, getattr(fact, identity_field))]
        if fact not in copies:
            copies.append(fact)
    return [fact for key in sorted(grouped) for fact in grouped[key]]


def _report_commit_key(
    row: AttributedCompletion, context: RepositoryContext | None
) -> CommitKey | None:
    if row.abandonment is not None:
        return None
    if context is not None:
        return context.commit_key(
            row.org_id,
            row.repo,
            row.commit_sha,
            repository_identity=row.repository_identity,
        )
    return CommitKey(declared_repository_key(row), row.commit_sha)


def _report_edge_key(row: AttributedCompletion) -> tuple:
    return (declared_repository_key(row), row.commit_sha, row.session_id)


def build_model_report(
    completions: Iterable[InferenceCall],
    attributed_completions: Iterable[AttributedCompletion],
    since_days: int | None = None,
    *,
    scope: OperationalReportScope | None = None,
    decisions: Iterable[DeveloperDecision] | None = None,
    decision_identities: Iterable[InferenceCallIdentity] | None = None,
    now: datetime | None = None,
    policy: OutcomeReportPolicy | None = None,
    quarantine_revision: int = 0,
    policy_digest: str | None = None,
    fate_result: FateResult | None = None,
    repository_context: RepositoryContext | None = None,
    ci_population: Iterable[CIOutcome] | None = None,
) -> list[ModelOutcomeReport]:
    """Return per-model rows for the same population as the full report."""
    return build_model_report_result(
        completions,
        attributed_completions,
        since_days,
        scope=scope,
        decisions=decisions,
        decision_identities=decision_identities,
        now=now,
        policy=policy,
        quarantine_revision=quarantine_revision,
        policy_digest=policy_digest,
        fate_result=fate_result,
        repository_context=repository_context,
        ci_population=ci_population,
    ).rows


def _model_rows(
    inputs: ModelReportInputsResult,
    since_days: int | None,
    provenance: CIProvenance,
    decisions_by_completion: Mapping[str, Iterable[DeveloperDecision]] | None,
    fate_result: FateResult | None,
    ci_population: _ReportCIPopulation,
) -> tuple[list[ModelOutcomeReport], dict[str, ModelCommitEvidence]]:
    completions_by_model: dict[str, list[InferenceCall]] = defaultdict(list)
    models_by_id = {}
    for call in inputs.completions:
        if (model := inference_model(call)) is not None:
            completions_by_model[model].append(call)
            models_by_id[inference_fact_id(call)] = model

    by_model: dict[str, list[tuple[AttributedCompletion, CommitKey | None]]] = (
        defaultdict(list)
    )
    for row, commit in zip(
        inputs.attributed_completions, inputs.qualified_commits, strict=True
    ):
        if (model := models_by_id.get(row.inference_call_id)) is not None:
            by_model[model].append((row, commit))

    fates_by_call = defaultdict(list)
    if fate_result is not None:
        for fate in fate_result.fates:
            ref = CallRef(fate.session_id, fate.call_ref_kind, fate.call_ref_id)
            fates_by_call[fate.org_id, fate.agent_harness, ref].append(fate)

    rows: list[ModelOutcomeReport] = []
    evidence: dict[str, ModelCommitEvidence] = {}
    for model in sorted(completions_by_model):
        model_rows = by_model[model]
        attribution_rows = []
        calls_by_commit: dict[CommitKey, set[str]] = defaultdict(set)
        unresolved: set[str] = set()
        trials = {}
        for row, commit in model_rows:
            if row.abandonment is not None:
                continue
            attribution_rows.append(row)
            if commit is None:
                unresolved.add(row.inference_call_id)
                continue
            calls_by_commit[commit].add(row.inference_call_id)
            if row.session_commit_observations:
                resolution = ci_population.resolutions.get(commit)
                if resolution is not None and resolution.verdict is not None:
                    trials[commit] = resolution

        total = len(completions_by_model[model])
        attributed = len({t.inference_call_id for t in attribution_rows})
        attribution_rate = _ratio(attributed, total)
        ci_linked = len(trials)
        ci_passed = sum(
            resolution.verdict == CIResult.PASSED for resolution in trials.values()
        )
        ci_pass_rate = _ratio(ci_passed, ci_linked)
        ci_pass_rate_ci = wilson_score_interval(ci_passed, ci_linked)

        evidence[model] = ModelCommitEvidence(
            attributed_calls_by_commit={
                commit: frozenset(calls) for commit, calls in calls_by_commit.items()
            },
            ci_passed_by_commit={
                commit: resolution.verdict == CIResult.PASSED
                for commit, resolution in trials.items()
            },
            unresolved_call_ids=frozenset(unresolved),
        )
        interval_reason = None
        if unresolved:
            interval_reason = "commit_identity_unresolved"
        elif evidence[model].repeated_commit_calls:
            interval_reason = "repeated_commit_calls"

        # Count only resolved failing workflow lineages. Earlier failed
        # attempts in a passing retry remain evidence, not report failures.
        failed_workflows: dict[tuple, str] = {}
        for commit, resolution in trials.items():
            if resolution.verdict != CIResult.FAILED:
                continue
            for workflow in resolution.workflow_resolutions:
                if workflow.verdict != CIResult.FAILED:
                    continue
                workflow_key = (
                    commit,
                    WorkflowKey.of(commit.repository, workflow)
                    or (workflow.provider, workflow.ci_instance_host, workflow.run_id),
                )
                # A generic /ingest/ci sender may omit the name; keying on ""
                # would print an unlabeled "=N" row.
                failed_workflows[workflow_key] = (
                    workflow.workflow_name or UNNAMED_WORKFLOW_LABEL
                )
        ci_failures_by_workflow = Counter(failed_workflows.values())

        model_decisions = (
            [
                decision
                for call in completions_by_model[model]
                for decision in decisions_by_completion.get(inference_fact_id(call), ())
            ]
            if decisions_by_completion is not None
            else [decision for item, _ in model_rows for decision in item.decisions]
        )
        explicit = {
            d.decision_id: d for d in model_decisions if d.verdict_kind.explicit
        }
        explicit_accepts = sum(1 for d in explicit.values() if d.verdict_kind.applied)
        explicit_rejects = len(explicit) - explicit_accepts
        explicit_rejects_by_agent_harness = Counter(
            str(d.agent_harness)
            for d in explicit.values()
            if not d.verdict_kind.applied
        )

        decision_keys = {
            (d.org_id, d.agent_harness, d.call_ref)
            for d in model_decisions
            if d.call_ref is not None
        }
        explicit_accept_keys = {
            (d.org_id, d.agent_harness, d.call_ref)
            for d in model_decisions
            if d.call_ref is not None
            and d.verdict_kind is DecisionVerdictKind.EXPLICIT_ACCEPT
        }
        model_fates: Counter[str] = Counter()
        model_explicit_accept_fates: Counter[str] = Counter()
        model_external_change_fates: Counter[str] = Counter()
        seen_observations: set[str] = set()
        for key in sorted(decision_keys):
            for fate in fates_by_call.get(key, ()):
                if fate.observation_id in seen_observations:
                    continue
                seen_observations.add(fate.observation_id)
                label = fate.fate.value
                model_fates[label] += 1
                if key in explicit_accept_keys:
                    model_explicit_accept_fates[label] += 1
                if (fate.external_lines_added or 0) > 0 or (
                    fate.external_lines_removed or 0
                ) > 0:
                    model_external_change_fates[label] += 1

        scores = [t.similarity_score for t in attribution_rows]
        mean_similarity = sum(scores) / len(scores) if scores else None

        rows.append(
            ModelOutcomeReport(
                model=model,
                since_days=since_days,
                session_commit_unobserved=len(
                    {
                        _report_edge_key(item)
                        for item in attribution_rows
                        if not item.session_commit_observations
                    }
                ),
                session_commit_observation_ids=tuple(
                    sorted(
                        {
                            fact.observation_id
                            for item in attribution_rows
                            for fact in item.session_commit_observations
                        }
                    )
                ),
                completions=total,
                attributed_inference_calls=attributed,
                attribution_rate=attribution_rate,
                attribution_rate_ci=wilson_score_interval(attributed, total)
                if interval_reason is None
                else None,
                attribution_rate_ci_unavailable_reason=interval_reason,
                ci_linked=ci_linked,
                ci_passed=ci_passed,
                ci_pass_rate=ci_pass_rate,
                ci_pass_rate_ci=ci_pass_rate_ci,
                explicit_accepts=explicit_accepts,
                explicit_rejects=explicit_rejects,
                mean_similarity=mean_similarity,
                provenance=provenance,
                grain=CIGrain.COMMIT,
                attributed_commits=len(calls_by_commit),
                ci_failures_by_workflow=dict(sorted(ci_failures_by_workflow.items())),
                explicit_rejects_by_agent_harness=dict(
                    sorted(explicit_rejects_by_agent_harness.items())
                ),
                fates=dict(sorted(model_fates.items())),
                explicit_accept_fates=dict(sorted(model_explicit_accept_fates.items())),
                fates_with_external_changes=dict(
                    sorted(model_external_change_fates.items())
                ),
            )
        )
    return rows, evidence


def build_model_report_result(
    completions: Iterable[InferenceCall],
    attributed_completions: Iterable[AttributedCompletion],
    since_days: int | None = None,
    *,
    scope: OperationalReportScope | None = None,
    decisions: Iterable[DeveloperDecision] | None = None,
    decision_identities: Iterable[InferenceCallIdentity] | None = None,
    now: datetime | None = None,
    policy: OutcomeReportPolicy | None = None,
    attribution_share: list[RepoAttributionShare] | None = None,
    attribution_alerts: list[AttributionShareAlert] | None = None,
    quarantine_revision: int = 0,
    policy_digest: str | None = None,
    fate_result: FateResult | None = None,
    repository_context: RepositoryContext | None = None,
    ci_population: Iterable[CIOutcome] | None = None,
) -> ModelOutcomeReportResult:
    """Qualify one population for row metrics and repository loss counts."""
    if scope is not None and since_days is not None:
        raise ValueError("scope and since_days are mutually exclusive")
    now = (
        scope.as_of.astimezone(UTC)
        if scope is not None
        else _report_now(now, repository_context)
    )
    policy = policy if policy is not None else OutcomeReportPolicy()
    completions_list = list(completions)
    attributed_completions_list = list(attributed_completions)
    ci_population = _prepare_report_ci(
        ci_population,
        attributed_completions_list,
        repository_context,
        now,
        policy.ci_resolution,
    )
    provenance = CIProvenance(
        commit_verdict=policy.ci_resolution.commit_verdict,
        policy_version=policy.policy_version,
        quarantine_revision=quarantine_revision,
        policy_digest=policy_digest,
    )

    witnesses = completions_list if decision_identities is None else decision_identities
    decisions_by_completion = (
        join_decisions_by_call_ref_result(
            (
                witness
                for witness in witnesses
                if witness.captured_at.astimezone(UTC) <= now
            ),
            (
                decision
                for decision in decisions
                if decision.captured_at.astimezone(UTC) <= now
            ),
        ).decisions_by_completion
        if decisions is not None
        else None
    )
    if scope is not None:
        completions_list, attributed_completions_list = scope_model_report_evidence(
            completions_list, attributed_completions_list, scope
        )
    inputs = model_report_inputs_result(
        completions_list,
        attributed_completions_list,
        since_days,
        now,
        repository_context=repository_context,
        ci_population=ci_population,
    )
    rows, commit_evidence = _model_rows(
        inputs,
        scope.cohort_days if scope else since_days,
        provenance,
        decisions_by_completion,
        fate_result,
        ci_population,
    )
    return ModelOutcomeReportResult(
        rows=rows,
        commit_evidence=commit_evidence,
        attribution_share=attribution_share or [],
        attribution_alerts=attribution_alerts or [],
        fate_skipped=(
            dict(sorted(fate_result.skipped.items())) if fate_result is not None else {}
        ),
        fate_provenance=fate_result.provenance if fate_result is not None else None,
        ci_skipped=ci_population.result.by_unit(),
        repository_skipped=inputs.repository_skipped,
    )


def with_model_assembly_diagnostics(
    result: ModelOutcomeReportResult,
    assembly: AttributedCompletionResult,
) -> ModelOutcomeReportResult:
    """Retain assembly losses even when no canonical row can carry its source.

    This evaluated assembly population is separate from preload observations and
    report edges. These diagnostics are not additive across population units.
    """
    reasons = {
        reason: count
        for reason, count in sorted(assembly.skipped.items())
        if reason in REPOSITORY_IDENTITY_SKIP_REASONS
    }
    if not reasons:
        return result
    return replace(
        result,
        repository_skipped={**result.repository_skipped, "assembly_sources": reasons},
    )


def derive_model_report_attribution_share(
    store: FactStore,
    mirrors: MirrorManager,
    org_id: str,
    since_days: int | None = None,
    *,
    now: datetime | None = None,
    pushes: list[Push] | None = None,
    candidate_limit: int | None = None,
    note_session_ids_by_commit: dict[CommitKey, frozenset[str]] | None = None,
    repository_context: RepositoryContext | None = None,
    load_baseline: Callable[
        [set[RepositoryKey], datetime, datetime],
        tuple[list[Push], dict[CommitKey, frozenset[str]], RepositoryContext],
    ]
    | None = None,
) -> tuple[list[RepoAttributionShare], list[AttributionShareAlert]]:
    """Derive attribution share and alerts over the model report window.

    A bounded report uses the same lower time boundary for push facts that
    ``build_model_report`` uses for inference calls. Its alert baseline is the
    preceding ``AttributionSharePolicy.baseline_window_days`` period. An
    all-history report includes every push and has no preceding baseline.
    """
    now = _report_now(now, repository_context)
    if pushes is None:
        with store.read_snapshot() as snapshot:
            validate_context_boundary(org_id, now, repository_context)
            context = read_repository_context(snapshot, org_id, as_of=now)
            return derive_model_report_attribution_share(
                snapshot,
                mirrors,
                org_id,
                since_days,
                now=now,
                pushes=snapshot.read_pushes(org_id, captured_through=now),
                candidate_limit=candidate_limit,
                note_session_ids_by_commit=note_session_ids_by_commit,
                repository_context=context,
            )
    pushes = [
        push for push in pushes if push.org_id == org_id and push.captured_at <= now
    ]

    def key_of(push: Push) -> RepositoryKey | None:
        if repository_context is not None:
            return repository_context.resolve_fact(push).key
        return RepositoryKey(push.org_id, repository_identity_of(push))

    policy = AttributionSharePolicy(min_cases_for_decline_verdict=MIN_DRIFT_CASES)
    if since_days is None:
        current_pushes = pushes
        if pushes:
            first = min(push.captured_at for push in pushes)
            last = max(push.captured_at for push in pushes)
            window_days = max(1, ceil((last - first).total_seconds() / 86_400))
        else:
            window_days = 1
        baseline_pushes: list[Push] = []
        baseline_start = None
        cutoff = None
    else:
        cutoff = now - timedelta(days=since_days)
        current_pushes = [push for push in pushes if push.captured_at >= cutoff]
        window_days = since_days
        baseline_start = cutoff - timedelta(days=policy.baseline_window_days)
        baseline_pushes = [
            push for push in pushes if baseline_start <= push.captured_at < cutoff
        ]

    policy = replace(policy, window_days=window_days)
    current = derive_attribution_share(
        store,
        mirrors,
        org_id,
        policy,
        pushes=current_pushes,
        candidate_limit=candidate_limit,
        note_session_ids_by_commit=note_session_ids_by_commit,
        repository_context=repository_context,
        as_of=now,
    )
    if cutoff is None:
        bounds: dict[RepositoryKey, tuple[datetime, datetime]] = {}
        for push in current_pushes:
            key = key_of(push)
            if key is None:
                continue
            first, last = bounds.get(key, (push.captured_at, push.captured_at))
            bounds[key] = (
                min(first, push.captured_at),
                max(last, push.captured_at),
            )
        current = [
            replace(
                row,
                window_start=bounds[declared_repository_key(row)][0],
                window_end=bounds[declared_repository_key(row)][1],
            )
            for row in current
        ]
    else:
        current = [replace(row, window_start=cutoff, window_end=now) for row in current]
    if not current or cutoff is None or baseline_start is None:
        return current, check_attribution_share_alerts(current, [], policy)

    current_repos = {declared_repository_key(row) for row in current}
    if load_baseline is not None:
        baseline_pushes, note_session_ids_by_commit, repository_context = load_baseline(
            current_repos, baseline_start, cutoff
        )
    if not baseline_pushes:
        return current, check_attribution_share_alerts(current, [], policy)
    baseline = derive_attribution_share(
        store,
        mirrors,
        org_id,
        replace(policy, window_days=policy.baseline_window_days),
        pushes=[push for push in baseline_pushes if key_of(push) in current_repos],
        candidate_limit=candidate_limit,
        note_session_ids_by_commit=note_session_ids_by_commit,
        repository_context=repository_context,
        as_of=now,
    )
    baseline = [
        replace(row, window_start=baseline_start, window_end=cutoff) for row in baseline
    ]
    return current, check_attribution_share_alerts(current, baseline, policy)


def generate_model_report(
    store: FactStore,
    mirrors: MirrorManager,
    org_id: str,
    since_days: int | None = None,
    policy: AttributedCompletionPolicy | None = None,
    report_policy: OutcomeReportPolicy | None = None,
    fate_policy: FatePolicy | None = None,
    *,
    now: datetime | None = None,
    repository_context: RepositoryContext | None = None,
) -> list[ModelOutcomeReport]:
    """Read model rows from the shared report cohort."""
    return generate_model_report_result(
        store,
        mirrors,
        org_id,
        since_days,
        policy,
        report_policy,
        fate_policy=fate_policy,
        now=now,
        repository_context=repository_context,
    ).rows


class _TrailingModelScope(OperationalReportScope):
    """A since_days read includes the report instant, like the pure builder."""

    @property
    def observed_between(self) -> tuple[datetime, datetime]:
        return self.cohort_start, self.as_of + timedelta(microseconds=1)


def generate_model_report_result(
    store: FactStore,
    mirrors: MirrorManager,
    org_id: str,
    since_days: int | None = None,
    policy: AttributedCompletionPolicy | None = None,
    report_policy: OutcomeReportPolicy | None = None,
    fate_policy: FatePolicy | None = None,
    *,
    now: datetime | None = None,
    repository_context: RepositoryContext | None = None,
) -> ModelOutcomeReportResult:
    """Convert a trailing window to explicit bounds at the read boundary."""
    now = _report_now(now, repository_context)
    scope = (
        _TrailingModelScope.trailing_days(since_days, as_of=now)
        if since_days is not None
        else None
    )
    return generate_operational_model_report(
        store,
        mirrors,
        org_id,
        scope,
        assembly_policy=policy,
        report_policy=report_policy,
        fate_policy=fate_policy,
        now=now,
        repository_context=repository_context,
    ).result


def attribution_share_row_payload(row: RepoAttributionShare) -> dict[str, object]:
    payload = asdict(row)
    payload["window_start"] = row.window_start.isoformat()
    payload["window_end"] = row.window_end.isoformat()
    return payload


def attribution_share_alert_payload(
    alert: AttributionShareAlert,
) -> dict[str, object]:
    return {
        "org_id": alert.org_id,
        "repo": alert.repo,
        "repository_identity": (
            asdict(alert.repository_identity) if alert.repository_identity else None
        ),
        "kind": alert.kind.value,
        "current": attribution_share_row_payload(alert.current),
        "baseline": (
            attribution_share_row_payload(alert.baseline)
            if alert.baseline is not None
            else None
        ),
        "reason": alert.reason,
    }


def base_model_report_payload(result: ModelOutcomeReportResult) -> dict[str, object]:
    return {
        "rows": [asdict(row) for row in result.rows],
        "abandonment": asdict(result.abandonment),
        "fate_skipped": result.fate_skipped,
        "repository_skipped": result.repository_skipped,
        "ci_skipped": result.ci_skipped,
        "fate_provenance": (
            asdict(result.fate_provenance)
            if result.fate_provenance is not None
            else None
        ),
        "attribution_share": [
            attribution_share_row_payload(row) for row in result.attribution_share
        ],
        "attribution_alerts": [
            attribution_share_alert_payload(alert)
            for alert in result.attribution_alerts
        ],
    }


@dataclass(frozen=True)
class OperationalModelReport:
    """Canonical scoped model report plus its bounded cohort metadata."""

    result: ModelOutcomeReportResult
    completions: list[InferenceCallSummary]
    attributed_completions: list[AttributedCompletion]
    repository_context: RepositoryContext | None = None
    ci_population: tuple[CIOutcome, ...] = ()


@dataclass(frozen=True, kw_only=True)
class _ModelEvidence(ABC):
    """Select attachment and commit evidence together in the caller's snapshot."""

    snapshot: _FactSnapshot
    org_id: str
    context: RepositoryContext
    policy: AttributedCompletionPolicy
    supporting_fact_limit: int
    scope: OperationalReportScope | None
    sources: ReportSources | None = None
    cohort: OperationalCohort = field(init=False)
    share_bindings: SessionCommitBindingResult = field(init=False)

    def __post_init__(self) -> None:
        validate_context_boundary(
            self.org_id,
            self.scope.as_of if self.scope is not None else None,
            self.context,
        )
        cohort = load_operational_cohort(
            self.snapshot,
            self.org_id,
            self.scope,
            self.context,
            attribution_policy=self.policy.attribution,
            supporting_fact_limit=self.supporting_fact_limit,
            include_current_share=True,
            read_all_commit_observations=self.scope is None,
            sources=self.sources,
        )
        if self.sources is not None:
            object.__setattr__(self, "context", self.sources.context)
        bindings = (
            cohort.bindings
            if self.scope
            else bind_session_commit_keys_result(
                cohort.all_commit_observations,
                self.org_id,
                as_of=self.context.as_of,
                repository_context=self.context,
            )
        )
        object.__setattr__(self, "cohort", cohort)
        object.__setattr__(self, "share_bindings", bindings)

    @property
    @abstractmethod
    def abandonment_observations(self) -> list[SessionCommitObservation]:
        """Select commit observations for the audit population."""


@dataclass(frozen=True, kw_only=True)
class _HistoricalModelEvidence(_ModelEvidence):
    scope: None = field(default=None, init=False)

    @property
    def abandonment_observations(self) -> list[SessionCommitObservation]:
        return self.cohort.all_commit_observations

    def decision_only_skips(self) -> Counter[str]:
        """Stream the audit outside the Mirror lock without hydrating decisions."""
        observed = {session for _, session in self.share_bindings.bindings}
        skips = Counter(
            session_skip_reason(accepted=accepted, observed=session in observed)
            for session, accepted in self.snapshot.iter_session_acceptance(
                self.org_id,
                captured_through=self.context.as_of,
                exclude_session_ids=self.cohort.session_ids,
            )
        )
        if skips and not self.cohort.decisions:
            # Without cohort decisions derive_abandonment skips commit binding.
            skips.update(self.share_bindings.skipped)
        return skips


@dataclass(frozen=True, kw_only=True)
class _BoundedModelEvidence(_ModelEvidence):
    scope: OperationalReportScope

    def __post_init__(self) -> None:
        if not isinstance(self.scope, OperationalReportScope):
            raise ValueError("bounded model evidence requires an operational scope")
        super().__post_init__()

    @property
    def abandonment_observations(self) -> list[SessionCommitObservation]:
        return self.cohort.commit_observations


def generate_operational_model_report(
    store: FactStore,
    mirrors: MirrorManager,
    org_id: str,
    scope: OperationalReportScope | None,
    *,
    now: datetime | None = None,
    repository_context: RepositoryContext | None = None,
    fate_policy: FatePolicy | None = None,
    assembly_policy: AttributedCompletionPolicy | None = None,
    report_policy: OutcomeReportPolicy | None = None,
    supporting_fact_limit: int = SUPPORTING_FACT_LIMIT,
    attribution_share_fn: Callable[
        ..., tuple[list[RepoAttributionShare], list[AttributionShareAlert]]
    ]
    | None = None,
    hydrate_raw: bool = True,
) -> OperationalModelReport:
    """Build a scoped model report from one Fact and mirror snapshot."""
    boundary = _report_now(
        scope.as_of if scope is not None else now, repository_context
    )
    if scope is not None and now is not None and _report_now(now, None) != boundary:
        raise ValueError("scope and report boundary differ")
    assembly_policy = assembly_policy or AttributedCompletionPolicy()
    share_fn = attribution_share_fn or derive_model_report_attribution_share
    with store.read_snapshot() as snapshot:
        if scope is None:
            # A context returned by a scoped report is only a partial proof.
            validate_context_boundary(org_id, boundary, repository_context)
            repository_context = read_repository_context(
                snapshot, org_id, as_of=boundary
            )
            evidence = _HistoricalModelEvidence(
                snapshot=snapshot,
                org_id=org_id,
                context=repository_context,
                policy=assembly_policy,
                supporting_fact_limit=supporting_fact_limit,
            )
        else:
            sources = ReportSources(snapshot, org_id, boundary, repository_context)
            repository_context = sources.context
            evidence = _BoundedModelEvidence(
                sources=sources,
                snapshot=snapshot,
                org_id=org_id,
                context=repository_context,
                policy=assembly_policy,
                supporting_fact_limit=supporting_fact_limit,
                scope=scope,
            )
        return _assemble_model_report(
            evidence,
            mirrors,
            share_fn,
            report_policy,
            fate_policy,
            hydrate_raw=hydrate_raw,
        )


def _assemble_model_report(
    evidence: _HistoricalModelEvidence | _BoundedModelEvidence,
    mirrors: MirrorManager,
    share_fn: Callable[
        ..., tuple[list[RepoAttributionShare], list[AttributionShareAlert]]
    ],
    report_policy: OutcomeReportPolicy | None,
    fate_policy: FatePolicy | None,
    *,
    hydrate_raw: bool = True,
) -> OperationalModelReport:
    snapshot, org_id = evidence.snapshot, evidence.org_id
    repository_context = evidence.context
    now = repository_context.as_of
    assembly_policy = evidence.policy
    scope, cohort = evidence.scope, evidence.cohort
    resolved_pushes = [
        (push, repository_context.resolve_fact(push)) for push in cohort.share_pushes
    ]
    push_skips = Counter(
        resolved.reason for _, resolved in resolved_pushes if resolved.key is None
    )
    if evidence.sources and evidence.sources.missing_pushes:
        push_skips["repository_identity_absent"] += evidence.sources.missing_pushes
    keys = {resolved.key for _, resolved in resolved_pushes if resolved.key is not None}
    with mirrors.read_repository_snapshot(keys):
        share = AttributionSharePolicy(min_cases_for_decline_verdict=MIN_DRIFT_CASES)
        scoring = share.attribution
        seen_notes: set[str] = set()

        def load_notes(pushes: list[Push]) -> dict[CommitKey, frozenset[str]]:
            nonlocal repository_context
            share_bindings = evidence.share_bindings
            share_commits: dict[CommitKey, set[tuple[datetime, datetime]]] = (
                defaultdict(set)
            )
            for push in pushes:
                resolved = repository_context.resolve_fact(push)
                if resolved.key is None:
                    continue
                mirror = mirrors.open_repository(resolved.key)
                if mirror is not None:
                    window = (
                        push.captured_at
                        - timedelta(minutes=scoring.git_notes.lookback_window_minutes),
                        push.captured_at
                        + timedelta(minutes=scoring.post_push_grace_period_minutes),
                    )
                    for sha in mirror.list_push_commits(
                        push, scoring.max_commits_per_push
                    ):
                        share_commits[CommitKey(resolved.key, sha)].add(window)
            if evidence.sources is not None and share_commits:
                notes = snapshot.report_share_notes(
                    org_id,
                    as_of=now,
                    windows={
                        (repository_read_key(key.repository), key.commit_sha): windows
                        for key, windows in share_commits.items()
                    },
                    limit=evidence.supporting_fact_limit,
                )
                seen_notes.update(n.observation_id for n in notes)
                if len(seen_notes) > evidence.supporting_fact_limit:
                    raise OperationalReportLimitExceeded(
                        "Session commit observation population exceeds limit"
                    )
                repository_context = evidence.sources.include(notes)
                share_bindings = bind_session_commit_keys_result(
                    notes, org_id, as_of=now, repository_context=repository_context
                )
            share_notes: dict[CommitKey, set[str]] = defaultdict(set)
            for commit, session_id in share_bindings.bindings:
                if commit in share_commits:
                    share_notes[commit].add(session_id)
            return {key: frozenset(value) for key, value in share_notes.items()}

        def load_baseline(
            repositories: set[RepositoryKey], start: datetime, end: datetime
        ):
            nonlocal repository_context
            # Current share has already established the denominator. Its
            # repositories are locked, and some Pushes also served attribution.
            existing = [
                push
                for push, resolved in resolved_pushes
                if start <= push.captured_at < end and resolved.key in repositories
            ]
            remaining = evidence.supporting_fact_limit - len(cohort.share_pushes)
            extra = snapshot.report_baseline_pushes(
                org_id,
                {repository_read_key(key) for key in repositories},
                (start, end),
                {push.push_id for push in existing},
                max(1, remaining),
            )
            if len(extra) > remaining:
                raise OperationalReportLimitExceeded("Push cohort exceeds limit")
            repository_context = evidence.sources.include(extra)
            baseline = existing + extra
            notes = load_notes(baseline)
            return baseline, notes, repository_context

        current_pushes = cohort.share_pushes
        if scope:
            cutoff = now - timedelta(days=scope.cohort_days)
            current_pushes = [p for p in current_pushes if p.captured_at >= cutoff]
        share_note_session_ids_by_commit = load_notes(current_pushes)
        attribution = derive_attribution_result(
            snapshot,
            mirrors,
            org_id,
            assembly_policy.attribution,
            pushes=cohort.pushes,
            candidates=cohort.attribution_candidates,
            note_session_ids_by_commit=cohort.note_session_ids_by_commit,
            repository_context=repository_context,
            as_of=now,
        )
        if evidence.sources is not None:
            _, attempts = read_scoped_ci_outcomes(
                snapshot,
                org_id,
                attribution.attributions,
                repository_context,
                now,
                limit=evidence.supporting_fact_limit,
            )
            repository_context = evidence.sources.include(attempts)
            cohort = replace(cohort, ci_population=attempts)
        else:
            scoped_attribution_commits(attribution.attributions, repository_context)
        abandonment = derive_abandonment(
            snapshot,
            mirrors,
            org_id,
            assembly_policy.abandonment,
            attributions=attribution.attributions,
            decisions=cohort.decisions,
            pushes=cohort.pushes,
            completions=cohort.calls,
            as_of=now,
            session_commits=cohort.session_commits,
            session_commit_observations=evidence.abandonment_observations,
            repository_context=repository_context,
        )
        assembly = assemble_attributed_completions_result(
            snapshot,
            mirrors,
            org_id,
            assembly_policy,
            attributions=attribution.attributions,
            completions=cohort.calls,
            decisions=cohort.decisions,
            decision_identities=cohort.decision_identities,
            edit_observations=cohort.observations,
            vendor_retention_observations=cohort.vendor_observations,
            # Assembly resolves the entire cohort and hydrates only emitted CI Facts.
            ci_population=cohort.ci_population,
            ci_population_includes_raw=False,
            abandonment=abandonment,
            session_commit_observations=cohort.commit_observations,
            as_of=now,
            repository_context=repository_context,
            hydrate_raw=hydrate_raw,
        )
        since_days = scope.cohort_days if scope else None
        attribution_share, attribution_alerts = share_fn(
            snapshot,
            mirrors,
            org_id,
            since_days,
            now=now,
            pushes=current_pushes,
            load_baseline=load_baseline if scope else None,
            candidate_limit=evidence.supporting_fact_limit,
            note_session_ids_by_commit=share_note_session_ids_by_commit,
            repository_context=repository_context,
        )
    summary = build_abandonment_summary(assembly)
    if isinstance(evidence, _HistoricalModelEvidence):
        skips = Counter(summary.derivation_skipped)
        skips.update(evidence.decision_only_skips())
        summary = replace(summary, derivation_skipped=dict(sorted(skips.items())))
    quarantine_revision = snapshot.quarantine_revision(org_id)
    fate = derive_fate_result(
        cohort.observations,
        four_gram_containment,
        fate_policy,
        quarantine_revision=quarantine_revision,
    )
    result = build_model_report_result(
        cohort.calls,
        assembly.rows,
        ci_population=cohort.ci_population,
        scope=scope,
        now=now,
        repository_context=repository_context,
        decisions=cohort.decisions,
        decision_identities=cohort.decision_identities,
        policy=report_policy,
        attribution_share=attribution_share,
        attribution_alerts=attribution_alerts,
        quarantine_revision=quarantine_revision,
        fate_result=fate,
    )
    if evidence.sources is not None:
        counts = report_ci_counts(
            snapshot,
            org_id,
            now,
            (report_policy or OutcomeReportPolicy()).ci_resolution,
        )
        result = replace(result, ci_skipped=counts.by_unit())
        missing = counts.outcome_skips.get("repository_identity_absent", 0) - sum(
            not item.repo for item in cohort.ci_population
        )
        if missing:
            assembly.skipped["repository_identity_absent"] += missing
    result = with_model_assembly_diagnostics(result, assembly)
    skipped = dict(result.repository_skipped)
    if push_skips:
        skipped["push_sources"] = dict(sorted(push_skips.items()))
    if cohort.bindings.skipped:
        skipped["preload_session_observations"] = dict(cohort.bindings.skipped)
    result = replace(result, repository_skipped=skipped, abandonment=summary)

    return OperationalModelReport(
        result,
        cohort.summaries,
        assembly.rows,
        repository_context,
        tuple(cohort.ci_population),
    )


def row_for_model(
    rows: list[ModelOutcomeReport], model: str, since_days: int | None
) -> ModelOutcomeReport:
    for r in rows:
        if r.model == model:
            return r
    default_policy = OutcomeReportPolicy()
    provenance = (
        rows[0].provenance
        if rows
        else CIProvenance(
            policy_version=default_policy.policy_version,
            quarantine_revision=0,
            commit_verdict=default_policy.ci_resolution.commit_verdict,
        )
    )
    grain = rows[0].grain if rows else CIGrain.COMMIT
    return ModelOutcomeReport(
        model=model,
        since_days=since_days,
        completions=0,
        attributed_inference_calls=0,
        attribution_rate=None,
        attribution_rate_ci=None,
        attribution_rate_ci_unavailable_reason="no_trials",
        ci_linked=0,
        ci_passed=0,
        ci_pass_rate=None,
        ci_pass_rate_ci=None,
        explicit_accepts=0,
        explicit_rejects=0,
        mean_similarity=None,
        provenance=provenance,
        grain=grain,
    )
