# SPDX-License-Identifier: AGPL-3.0-or-later
"""Attributed-completion assembly, the first canonical derived artifact.

``assemble_attributed_completions`` is a pure function of (facts, mirrors,
policy). It reads the organization's attributions, session abandonments,
decisions, and CI outcomes through quarantine-excluding fact-store reads. It
emits attribution evidence and explicit-accept abandonment evidence when the
accepted decision joins uniquely to an inference call.

- the developer decision(s) joined by typed call reference, unique-or-drop
  within the Session (``sediment_derive.attachment.join_decisions_by_call_ref``,
  the same primitive that ``rollout.py`` uses);
- the CI outcome(s) for canonical ``CommitKey`` (never ``commit_sha`` alone,
  using ``sediment_derive.attachment.index_ci_outcomes_by_commit_key_result`` —
  the same keying ``rollout.py`` uses).

Each decision carries one score in ``edit_retentions``, labeled with its source.
A complete derived score comes first, then the lower of a partial or vendor
score. The decisions stay the captured Facts. The scores feed the ladder's interpolation rung for implicit applies,
the graded evidence path once auto-approval is the harness default.

Every attribution produces one attributed completion, even without a decision
or CI outcome (ADR 0004). An abandoned session contributes one additional row
per inference call carrying a joined
explicit accept. Implicit-only sessions and unjoined explicit accepts remain
visible in the assembly result's closed skip counter instead of becoming
guessed labels.

Provenance and the eval split are stamped here, once, so every projection
built over attributed completions inherits them. ``split`` uses the same
``sediment_derive.split.split_of`` primitive as the rollout derivation, so an
inference call carries one split across both artifacts.

Purity constraints (ADR 0001): ordering is a pure function of the facts —
attributed completions sort attribution evidence on
``(repo, commit_sha, file_path, inference_call_id)`` and abandonment evidence on
``(session_id, inference_call_id)``. Every internal tie breaks on fact
identity, never ingest or read order, so shuffled inputs reproduce a
byte-identical list. The organization's ``quarantine_revision`` and the policy
version form each artifact's provenance.
"""

from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import islice
from typing import Annotated

from pydantic import Field, ValidatorFunctionWrapHandler, WrapValidator
from sediment_core import (
    TRAINING_FACT_ROW_LIMIT,
    CIOutcome,
    DecisionVerdictKind,
    DeveloperDecision,
    EditObservation,
    FactStore,
    FactTable,
    InferenceCall,
    NonEmptyId,
    OperationalReportLimitExceeded,
    SessionCommitObservation,
    VendorRetentionObservation,
)
from sediment_core.store import InferenceCallIdentity
from sediment_derive import (
    AbandonmentPolicy,
    Attribution,
    AttributionPolicy,
    MirrorManager,
    Provenance,
    SessionAbandonment,
    Split,
    derive_abandonment,
    derive_attribution_result,
    split_of,
)
from sediment_derive.abandonment import AbandonmentResult
from sediment_derive.attachment import (
    drop_subsumed_pathless_decisions,
    join_decisions_by_call_ref_result,
)
from sediment_derive.attribution import AttributionSource
from sediment_derive.ci_resolution import (
    CIResolutionResult,
    derive_ci_resolution_result,
)
from sediment_derive.inference_call import inference_fact_id
from sediment_derive.repository_context import (
    resolve_derivation_context,
    validate_context_boundary,
)
from sediment_derive.repository_identity import (
    CommitKey,
    RepositoryContext,
    RepositoryIdentity,
    repository_identity_of,
)
from sediment_derive.session_commit import bind_session_commit_keys_result
from sediment_derive.survival import (
    EditRetention,
    EditRetentionResult,
    derive_edit_retention_result,
)
from sediment_derive.survival_scoring import four_gram_containment
from sediment_derive.tool_decisions import read_developer_decisions

logger = logging.getLogger("sediment.export.attributed_completions")

SKIP_IMPLICIT_ONLY_SESSION = "implicit_only_session"
SKIP_EXPLICIT_ACCEPT_UNJOINED = "explicit_accept_unjoined"


ATTRIBUTED_COMPLETION_IMPLEMENTATION_VERSION = "8"


def preserve_integer(value: object, handler: ValidatorFunctionWrapHandler) -> float:
    """Validate the number while retaining integer spelling in bundle v4."""
    validated = handler(value)
    return value if type(value) is int else validated


@dataclass(frozen=True)
class AttributedCompletion:
    """One resolved *(completion, decision, survival, reward)* record — the
    attributed completion (ADR 0004), the canonical derived export artifact.
    Derived, never persisted (ADR 0001). Evidence is exactly one complete
    attribution or one session abandonment."""

    org_id: str
    session_id: str  # the attributed completion's REAL session (ADR 0002)
    inference_call_id: str
    repo: str | None
    commit_sha: str | None
    file_path: str | None
    similarity_score: (
        Annotated[float, Field(strict=True), WrapValidator(preserve_integer)] | None
    )
    attribution_source: AttributionSource | None  # GIT_NOTES | JACCARD | absent
    decisions: list[DeveloperDecision]  # joined by call reference, unique-or-drop
    ci_outcomes: list[CIOutcome]  # joined by (repo, commit_sha), never sha alone
    provenance: Provenance
    split: Split  # split_of(session_id, eval_fraction) — same primitive as Rollout
    abandonment: SessionAbandonment | None = None
    session_commit_observations: tuple[SessionCommitObservation, ...] = ()
    repository_identity: RepositoryIdentity | None = None
    source_push_id: NonEmptyId | None = None
    # Scores for the decisions above that have one, in the same order.
    edit_retentions: tuple[EditRetention, ...] = ()
    disputed_ci_outcome_ids: tuple[NonEmptyId, ...] = ()

    def __post_init__(self) -> None:
        # Both are ordered and unique, so one pass finds any duplicate, unknown,
        # repeated or moved score.
        retention_ids = [item.decision_id for item in self.edit_retentions]
        if len(retention_ids) != len(set(retention_ids)):
            raise ValueError("edit retention must have distinct decision_id values")
        decision_ids = iter(decision.decision_id for decision in self.decisions)
        if not all(item.decision_id in decision_ids for item in self.edit_retentions):
            raise ValueError("edit retention must follow the row's decisions")
        attribution_fields = (
            self.repo,
            self.commit_sha,
            self.file_path,
            self.similarity_score,
            self.attribution_source,
            self.repository_identity,
        )
        has_complete_attribution = all(
            value is not None for value in attribution_fields
        )
        has_no_attribution = all(value is None for value in attribution_fields)
        if self.abandonment is None:
            valid_variant = has_complete_attribution
        else:
            valid_variant = has_no_attribution and self.source_push_id is None
        if not valid_variant:
            raise ValueError(
                "AttributedCompletion must carry exactly one evidence variant: "
                "complete attribution fields or abandonment"
            )
        if self.abandonment is None:
            return
        if (
            self.org_id != self.abandonment.org_id
            or self.session_id != self.abandonment.session_id
        ):
            raise ValueError(
                "AttributedCompletion and abandonment evidence must share org_id "
                "and session_id"
            )
        if self.ci_outcomes:
            raise ValueError("abandonment evidence cannot carry CI outcomes")
        if self.abandonment.explicit_accepted_decisions < 1 or not any(
            decision.session_id == self.session_id
            and decision.verdict_kind is DecisionVerdictKind.EXPLICIT_ACCEPT
            for decision in self.decisions
        ):
            raise ValueError(
                "abandonment evidence requires a joined explicit accepted decision"
            )


@dataclass(frozen=True)
class AttributedCompletionResult:
    """Attributed completions plus abandonment derivation and projection skips."""

    rows: list[AttributedCompletion] = field(default_factory=list)
    abandonment: AbandonmentResult = field(default_factory=AbandonmentResult)
    abandonment_skipped: Counter[str] = field(default_factory=Counter)
    skipped: Counter[str] = field(default_factory=Counter)
    repository_context: RepositoryContext | None = None
    retention_evidence: EditRetentionResult | None = None


@dataclass(frozen=True)
class AbandonmentSummary:
    """Audit counts for abandonment derivation and label projection."""

    abandoned_sessions: int = 0
    grade_eligible_sessions: int = 0
    implicit_only_sessions: int = 0
    negative_completions: int = 0
    explicit_accepts_unjoined: int = 0
    derivation_skipped: dict[str, int] = field(default_factory=dict)
    provenance: Provenance | None = None


def build_abandonment_summary(
    result: AttributedCompletionResult,
) -> AbandonmentSummary:
    """Build the shared deterministic abandonment audit summary."""
    grade_eligible_sessions = sum(
        1
        for session in result.abandonment.sessions
        if session.explicit_accepted_decisions > 0
    )
    return AbandonmentSummary(
        abandoned_sessions=len(result.abandonment.sessions),
        grade_eligible_sessions=grade_eligible_sessions,
        implicit_only_sessions=(
            len(result.abandonment.sessions) - grade_eligible_sessions
        ),
        negative_completions=sum(
            1 for row in result.rows if row.abandonment is not None
        ),
        explicit_accepts_unjoined=result.abandonment_skipped[
            SKIP_EXPLICIT_ACCEPT_UNJOINED
        ],
        derivation_skipped=dict(sorted(result.abandonment.skipped.items())),
        provenance=result.abandonment.provenance,
    )


@dataclass(frozen=True)
class AttributedCompletionPolicy:
    """The tunable attributed-completion-assembly semantics. ``attribution`` drives the
    underlying attribution derivation (notes/jaccard commit binding) —
    reused, not reforked. ``policy_version`` stamps every attributed_completion's
    provenance; bump it when tuning any knob so derived datasets stay
    distinguishable."""

    attribution: AttributionPolicy = field(default_factory=AttributionPolicy)
    abandonment: AbandonmentPolicy = field(default_factory=AbandonmentPolicy)
    # Version 6 resolves typed references and keeps scores beside decisions.
    policy_version: str = ATTRIBUTED_COMPLETION_IMPLEMENTATION_VERSION
    # Eval-holdout share, hashed on session_id. The canonical version-1 policy
    # defaults to 0.1. A caller can set 0.0 to disable the split.
    eval_fraction: float = 0.1

    def __post_init__(self) -> None:
        if self.abandonment.attribution != self.attribution:
            raise ValueError(
                "AttributedCompletionPolicy.attribution must match "
                "AttributedCompletionPolicy.abandonment.attribution"
            )
        if not 0.0 <= self.eval_fraction <= 0.5:
            raise ValueError(
                f"AttributedCompletionPolicy.eval_fraction must be between 0.0 and 0.5 "
                f"(got {self.eval_fraction})."
            )


def assemble_attributed_completions(
    store: FactStore,
    mirrors: MirrorManager,
    org_id: str,
    policy: AttributedCompletionPolicy | None = None,
    *,
    policy_digest: str | None = None,
    repository_context: RepositoryContext | None = None,
    as_of: datetime | None = None,
) -> list[AttributedCompletion]:
    """Assemble the org's attributed completions from its facts and mirrors.

    Every Attribution is emitted whether or not it resolves a decision or CI
    outcome. Matching captured observations retain their Session scope.
    Missing observations cannot derive abandonment. Completions, decisions,
    and CI outcomes are read quarantine-excluded (the default path, ADR 0001).
    The decision join sees every visible call of each Session, so two owners
    of one reference are always found.

    Ordering is a function of the facts alone (ADR 0001), so a re-run — or a
    run over the same facts ingested in a different order — reproduces an
    identical attributed completions list.
    """
    return assemble_attributed_completions_result(
        store,
        mirrors,
        org_id,
        policy,
        policy_digest=policy_digest,
        repository_context=repository_context,
        as_of=as_of,
    ).rows


def _evidence_sort_key(row: AttributedCompletion) -> tuple:
    """Order attribution rows as before, then abandonment rows by identity."""
    if row.abandonment is None:
        return (
            0,
            _identity_sort_key(row),
            row.repo,
            row.commit_sha,
            row.file_path,
            row.inference_call_id,
        )
    return (1, row.session_id, row.inference_call_id, "", "")


def assemble_attributed_completions_result(
    store: FactStore,
    mirrors: MirrorManager,
    org_id: str,
    policy: AttributedCompletionPolicy | None = None,
    *,
    policy_digest: str | None = None,
    attributions: list[Attribution] | None = None,
    completions: list[InferenceCall] | None = None,
    decisions: list[DeveloperDecision] | None = None,
    decision_identities: list[InferenceCallIdentity] | None = None,
    edit_observations: list[EditObservation] | None = None,
    vendor_retention_observations: list[VendorRetentionObservation] | None = None,
    ci_outcomes: list[CIOutcome] | None = None,
    ci_population: Iterable[CIOutcome] | None = None,
    ci_population_includes_raw: bool = True,
    abandonment: AbandonmentResult | None = None,
    session_commit_observations: list[SessionCommitObservation] | None = None,
    as_of: datetime | None = None,
    repository_context: RepositoryContext | None = None,
    hydrate_raw: bool = True,
) -> AttributedCompletionResult:
    """Assemble attribution and explicit-abandonment evidence populations.

    Supplied ``decision_identities`` is authoritative, even when empty. It retains
    attachment witnesses outside a caller's completion cohort. Omission uses the
    full supplied completion population, or the organization-wide store read.
    ``ci_population`` declares complete CI evidence through the boundary; omission
    reads it from the same snapshot. Set ``ci_population_includes_raw=False``
    for a population read with ``include_raw=False``. Exact ``ci_outcomes`` copies select commits,
    retaining every qualified attempt for each selected commit.
    """

    with store.read_snapshot() as snapshot:
        return _assemble_attributed_completions_result(
            snapshot,
            mirrors,
            org_id,
            policy,
            policy_digest=policy_digest,
            attributions=attributions,
            completions=completions,
            decisions=decisions,
            decision_identities=decision_identities,
            edit_observations=edit_observations,
            vendor_retention_observations=vendor_retention_observations,
            ci_outcomes=ci_outcomes,
            ci_population=ci_population,
            ci_population_includes_raw=ci_population_includes_raw,
            abandonment=abandonment,
            session_commit_observations=session_commit_observations,
            as_of=as_of,
            repository_context=repository_context,
            hydrate_raw=hydrate_raw,
        )


def _load_and_verify_ci_population(
    store: FactStore,
    org_id: str,
    ci_population: Iterable[CIOutcome] | None,
    ci_outcomes: list[CIOutcome] | None,
    as_of: datetime | None,
    *,
    projected: bool,
) -> tuple[tuple[CIOutcome, ...], dict[str, CIOutcome]]:
    """Load bounded CI population and verify selected CI outcomes match it."""
    loaded = (
        tuple(
            store.read_ci_outcomes(
                org_id,
                include_raw=False,
                captured_through=as_of or datetime.max.replace(tzinfo=UTC),
                limit=TRAINING_FACT_ROW_LIMIT,
            )
        )
        if ci_population is None
        else tuple(islice(ci_population, TRAINING_FACT_ROW_LIMIT + 1))
    )
    if len(loaded) > TRAINING_FACT_ROW_LIMIT:
        raise OperationalReportLimitExceeded("CI population exceeds limit")
    if ci_population is None and ci_outcomes is None:
        return loaded, {}
    population_by_id = {(row.org_id, row.outcome_id): row for row in loaded}
    if len(population_by_id) != len(loaded):
        raise ValueError("CI population repeats a source Outcome")
    if not ci_outcomes:
        return loaded, {}
    for item in ci_outcomes:
        source = population_by_id.get((item.org_id, item.outcome_id))
        if source is None or not _same_ci_source(
            item, source, compare_raw=not projected
        ):
            raise ValueError("selected CI evidence contradicts its population")
    full_sources = {}
    if projected:
        full_sources = {
            item.outcome_id: item
            for item in store.read_ci_outcomes(
                org_id, outcome_ids={row.outcome_id for row in ci_outcomes}
            )
        }
        for item in ci_outcomes:
            exact = full_sources.get(item.outcome_id)
            if exact is None or not _same_ci_source(item, exact, compare_raw=True):
                raise ValueError("selected CI evidence contradicts its population")
    return loaded, full_sources


def _derive_default_attributions(
    store: FactStore,
    mirrors: MirrorManager,
    org_id: str,
    policy: AttributedCompletionPolicy,
    observation_bindings: dict[
        tuple[CommitKey, str], tuple[SessionCommitObservation, ...]
    ],
    context: RepositoryContext,
    boundary: datetime,
    policy_digest: str | None,
) -> tuple[list[Attribution], Counter[str]]:
    """Derive org attributions split by repository-identity support."""
    observed_sessions: dict[CommitKey, set[str]] = defaultdict(set)
    for commit, session_id in observation_bindings:
        observed_sessions[commit].add(session_id)
    captured_notes = {
        commit: frozenset(sessions) for commit, sessions in observed_sessions.items()
    }
    pushes = store.read_pushes(org_id)
    if not pushes:
        return [], Counter()
    attribution_result = derive_attribution_result(
        store,
        mirrors,
        org_id,
        policy.attribution,
        pushes=pushes,
        note_session_ids_by_commit=captured_notes,
        policy_digest=policy_digest,
        repository_context=context,
        as_of=boundary,
    )
    return list(attribution_result.attributions), Counter(attribution_result.skipped)


def _decline_attribution_reason(
    attribution: Attribution,
    context: RepositoryContext,
    commit: CommitKey | None,
) -> str | None:
    """Return skip reason when an Attribution cannot bind inside context."""
    if commit is None:
        return "repository_identity_unresolved"
    source = context.resolve_source(FactTable.PUSHES, attribution.source_push_id)
    if source.key is None:
        return source.reason
    if source.key != commit.repository:
        return "repository_identity_conflict"
    return None


def _retentions(
    decisions: list[DeveloperDecision], retention: dict[str, EditRetention]
) -> tuple[EditRetention, ...]:
    return tuple(
        retention[item.decision_id]
        for item in decisions
        if item.decision_id in retention
    )


def _emit_attributed_rows(
    attributions: list[Attribution],
    *,
    org_id: str,
    context: RepositoryContext,
    decisions_by_completion: dict[str, list[DeveloperDecision]],
    retention: dict[str, EditRetention],
    ci_result: CIResolutionResult,
    observation_bindings: dict[
        tuple[CommitKey, str], tuple[SessionCommitObservation, ...]
    ],
    provenance: Provenance,
    eval_fraction: float,
    result: AttributedCompletionResult,
) -> None:
    """Append attributed completion rows in deterministic identity order."""
    # Ties break on the attribution's own identity tuple (repo, commit_sha,
    # file_path, inference_call_id) — fact identity, never ingest or read order.
    ordered = sorted(
        attributions,
        key=lambda c: (
            _identity_sort_key(c),
            c.repo,
            c.commit_sha,
            c.file_path,
            c.inference_call_id,
        ),
    )
    for attribution in ordered:
        commit = context.commit_key(
            attribution.org_id,
            attribution.repo,
            attribution.commit_sha,
            repository_identity=attribution.repository_identity,
        )
        reason = _decline_attribution_reason(attribution, context, commit)
        if reason is not None or commit is None:
            declined = reason or "repository_identity_unresolved"
            result.skipped[declined] += 1
            logger.warning(
                "attributed_completion_repository_declined reason=%s count=1", declined
            )
            continue
        turn_decisions = list(
            decisions_by_completion.get(attribution.inference_call_id, ())
        )
        outcomes = sorted(
            ci_result.outcomes_by_commit.get(commit, ()),
            key=lambda o: o.outcome_id,
        )
        result.rows.append(
            AttributedCompletion(
                org_id=org_id,
                session_id=attribution.session_id,
                inference_call_id=attribution.inference_call_id,
                repo=context.repo_for(commit.repository),
                repository_identity=attribution.repository_identity,
                source_push_id=attribution.source_push_id,
                commit_sha=attribution.commit_sha,
                file_path=attribution.file_path,
                similarity_score=attribution.similarity_score,
                attribution_source=attribution.attribution_source,
                decisions=turn_decisions,
                edit_retentions=_retentions(turn_decisions, retention),
                ci_outcomes=outcomes,
                disputed_ci_outcome_ids=ci_result.disputed_ids_for(outcomes),
                provenance=provenance,
                split=split_of(attribution.session_id, eval_fraction),
                session_commit_observations=observation_bindings.get(
                    (commit, attribution.session_id),
                    (),
                ),
            )
        )


def _emit_abandoned_rows(
    completions: list[InferenceCall],
    decisions: list[DeveloperDecision],
    decisions_by_completion: dict[str, list[DeveloperDecision]],
    retention: dict[str, EditRetention],
    abandonment: AbandonmentResult,
    *,
    org_id: str,
    provenance: Provenance,
    eval_fraction: float,
    result: AttributedCompletionResult,
) -> Counter[str]:
    """Append abandoned-session explicit-accept rows and return skip counts."""
    completions_by_session: dict[str, list[InferenceCall]] = {}
    for completion in completions:
        completions_by_session.setdefault(completion.session_id, []).append(completion)
    abandonment_skipped: Counter[str] = Counter()
    joined_explicit_accept_ids: set[str] = set()
    abandoned_sessions = {item.session_id: item for item in abandonment.sessions}
    for session_id in sorted(abandoned_sessions):
        evidence = abandoned_sessions[session_id]
        if evidence.explicit_accepted_decisions == 0:
            abandonment_skipped[SKIP_IMPLICIT_ONLY_SESSION] += 1
            continue
        for completion in sorted(
            completions_by_session.get(session_id, ()),
            key=inference_fact_id,
        ):
            turn_decisions = list(
                decisions_by_completion.get(inference_fact_id(completion), ())
            )
            explicit_accepts = [
                decision
                for decision in turn_decisions
                if decision.verdict_kind is DecisionVerdictKind.EXPLICIT_ACCEPT
            ]
            if not explicit_accepts:
                continue
            joined_explicit_accept_ids.update(
                decision.decision_id for decision in explicit_accepts
            )
            result.rows.append(
                AttributedCompletion(
                    org_id=org_id,
                    session_id=session_id,
                    inference_call_id=inference_fact_id(completion),
                    repo=None,
                    commit_sha=None,
                    file_path=None,
                    similarity_score=None,
                    attribution_source=None,
                    decisions=turn_decisions,
                    edit_retentions=_retentions(turn_decisions, retention),
                    ci_outcomes=[],
                    provenance=provenance,
                    split=split_of(session_id, eval_fraction),
                    abandonment=evidence,
                )
            )
    for decision in decisions:
        if (
            decision.session_id in abandoned_sessions
            and abandoned_sessions[decision.session_id].explicit_accepted_decisions
            and decision.verdict_kind is DecisionVerdictKind.EXPLICIT_ACCEPT
            and decision.decision_id not in joined_explicit_accept_ids
        ):
            abandonment_skipped[SKIP_EXPLICIT_ACCEPT_UNJOINED] += 1
    return abandonment_skipped


def _hydrate_completion_facts(
    store: FactStore,
    org_id: str,
    rows: list[AttributedCompletion],
    *,
    as_of: datetime | None,
    projected_ci: bool,
    verified_ci: dict[str, CIOutcome],
) -> list[AttributedCompletion]:
    """Hydrate only projections referenced by emitted rows in the same snapshot."""
    decision_ids = {decision.decision_id for row in rows for decision in row.decisions}
    exact_decisions = {
        decision.decision_id: decision
        for decision in read_developer_decisions(
            store,
            org_id,
            decision_ids=decision_ids,
            session_ids={row.session_id for row in rows},
            captured_through=as_of,
        ).decisions
    }
    exact_outcomes = verified_ci.copy()
    if projected_ci:
        selected = {item.outcome_id: item for row in rows for item in row.ci_outcomes}
        missing = selected.keys() - verified_ci.keys()
        if missing:
            exact_outcomes.update(
                (fact.outcome_id, fact)
                for fact in store.read_ci_outcomes(org_id, outcome_ids=missing)
            )
        for identifier, item in selected.items():
            exact = exact_outcomes.get(identifier)
            if exact is None or not _same_ci_source(item, exact, compare_raw=False):
                raise ValueError("CI population lacks its exact captured Fact")
    return [
        replace(
            row,
            decisions=[
                exact_decisions[decision.decision_id] for decision in row.decisions
            ],
            ci_outcomes=[
                exact_outcomes[outcome.outcome_id] if projected_ci else outcome
                for outcome in row.ci_outcomes
            ],
        )
        for row in rows
    ]


def _assemble_attributed_completions_result(
    store: FactStore,
    mirrors: MirrorManager,
    org_id: str,
    policy: AttributedCompletionPolicy | None,
    *,
    policy_digest: str | None,
    attributions: list[Attribution] | None = None,
    completions: list[InferenceCall] | None = None,
    decisions: list[DeveloperDecision] | None = None,
    decision_identities: list[InferenceCallIdentity] | None = None,
    edit_observations: list[EditObservation] | None = None,
    vendor_retention_observations: list[VendorRetentionObservation] | None = None,
    ci_outcomes: list[CIOutcome] | None = None,
    ci_population: Iterable[CIOutcome] | None = None,
    ci_population_includes_raw: bool = True,
    abandonment: AbandonmentResult | None = None,
    session_commit_observations: list[SessionCommitObservation] | None = None,
    as_of: datetime | None = None,
    repository_context: RepositoryContext | None = None,
    hydrate_raw: bool = True,
) -> AttributedCompletionResult:
    """Assemble rows and structured skips inside the caller's snapshot."""

    skipped: Counter[str] = Counter()
    policy = policy or AttributedCompletionPolicy()
    provenance = Provenance(
        policy_version=policy.policy_version,
        quarantine_revision=store.quarantine_revision(org_id),
        policy_digest=policy_digest,
    )
    as_of = validate_context_boundary(org_id, as_of, repository_context)
    projected_ci = ci_population is None or not ci_population_includes_raw
    loaded_ci, verified_ci = _load_and_verify_ci_population(
        store, org_id, ci_population, ci_outcomes, as_of, projected=projected_ci
    )
    observation_facts = (
        store.read_session_commit_observations(org_id, as_of=as_of)
        if session_commit_observations is None
        else session_commit_observations
    )
    # Standalone assembly sees the whole org. Cohort callers supply
    # decision_identities, so calls outside the cohort remain witnesses.
    if completions is None:
        completions = store.read_report_inference_calls(org_id)
    latest_half = None
    if decisions is None:
        tool_decisions = read_developer_decisions(
            store, org_id, include_raw=False, captured_through=as_of
        )
        decisions = list(tool_decisions.decisions)
        latest_half = tool_decisions.latest_observation_at
        skipped.update(
            {
                f"tool_decision.{reason}": count
                for reason, count in tool_decisions.skipped.items()
            }
        )
    if edit_observations is None:
        edit_observations = store.read_edit_observations(org_id, include_raw=False)
    if vendor_retention_observations is None:
        vendor_retention_observations = store.read_vendor_retention_observations(
            org_id, include_raw=False
        )
    context = resolve_derivation_context(
        store,
        org_id,
        as_of=as_of,
        repository_context=repository_context,
        implicit_latest=lambda ctx: max(
            ctx.as_of,
            latest_half or ctx.as_of,
            max(
                (item.captured_at.astimezone(UTC) for item in completions),
                default=datetime.min.replace(tzinfo=UTC),
            ),
            max(
                (
                    item.captured_at.astimezone(UTC)
                    for item in (
                        *decisions,
                        *edit_observations,
                        *vendor_retention_observations,
                        *loaded_ci,
                        *observation_facts,
                    )
                    if item.org_id == org_id
                ),
                default=datetime.min.replace(tzinfo=UTC),
            ),
        ),
    )
    boundary = context.as_of
    completions = [
        item for item in completions if item.captured_at.astimezone(UTC) <= boundary
    ]
    decisions = [
        item for item in decisions if item.captured_at.astimezone(UTC) <= boundary
    ]
    edit_observations = [
        item
        for item in edit_observations
        if item.captured_at.astimezone(UTC) <= boundary
    ]
    vendor_retention_observations = [
        item
        for item in vendor_retention_observations
        if item.captured_at.astimezone(UTC) <= boundary
    ]
    if decision_identities is not None:
        decision_identities = [
            item
            for item in decision_identities
            if item.captured_at.astimezone(UTC) <= boundary
        ]
    decisions = drop_subsumed_pathless_decisions(decisions)
    evidence = derive_edit_retention_result(
        decisions,
        edit_observations,
        four_gram_containment,
        vendor_retention_observations,
        quarantine_revision=provenance.quarantine_revision,
    )
    retention = evidence.attached()
    skipped.update(
        {
            f"edit_retention.{reason}": count
            for reason, count in evidence.skipped.items()
        }
    )
    observation_result = bind_session_commit_keys_result(
        observation_facts, org_id, as_of=boundary, repository_context=context
    )
    skipped.update(observation_result.skipped)
    observation_bindings = observation_result.bindings
    if attributions is None:
        attributions, attr_skipped = _derive_default_attributions(
            store,
            mirrors,
            org_id,
            policy,
            observation_bindings,
            context,
            boundary,
            policy_digest,
        )
        skipped.update(attr_skipped)

    attachment_result = join_decisions_by_call_ref_result(
        completions if decision_identities is None else decision_identities, decisions
    )
    skipped.update(attachment_result.skipped)
    decisions_by_completion = attachment_result.decisions_by_completion
    outcome_result = derive_ci_resolution_result(
        loaded_ci,
        repository_context=context,
        quarantine_revision=provenance.quarantine_revision,
    )
    skipped.update(outcome_result.outcome_skips)
    skipped.update(outcome_result.run_skips)
    if ci_outcomes is not None:
        selected_keys = {
            CommitKey(resolved.key, item.commit_sha)
            for item in ci_outcomes
            if (resolved := context.resolve_fact(item)).key is not None
        }
        outcome_result.outcomes_by_commit = {
            key: items
            for key, items in outcome_result.outcomes_by_commit.items()
            if key in selected_keys
        }
    if abandonment is None:
        abandonment = derive_abandonment(
            store,
            mirrors,
            org_id,
            policy.abandonment,
            attributions=attributions,
            policy_digest=policy_digest,
            session_commit_observations=observation_facts,
            as_of=boundary,
            repository_context=context,
        )

    result = AttributedCompletionResult(
        skipped=skipped,
        abandonment=abandonment,
        repository_context=context,
        retention_evidence=evidence,
    )
    _emit_attributed_rows(
        attributions,
        org_id=org_id,
        context=context,
        decisions_by_completion=decisions_by_completion,
        retention=retention,
        ci_result=outcome_result,
        observation_bindings=observation_bindings,
        provenance=provenance,
        eval_fraction=policy.eval_fraction,
        result=result,
    )
    abandonment_skipped = _emit_abandoned_rows(
        completions,
        decisions,
        decisions_by_completion,
        retention,
        abandonment,
        org_id=org_id,
        provenance=provenance,
        eval_fraction=policy.eval_fraction,
        result=result,
    )
    result.rows.sort(key=_evidence_sort_key)
    rows = (
        _hydrate_completion_facts(
            store,
            org_id,
            result.rows,
            as_of=as_of,
            projected_ci=projected_ci,
            verified_ci=verified_ci,
        )
        if hydrate_raw
        else result.rows
    )

    logger.info(
        "attributed_completions_assembled",
        extra={
            "org_id": org_id,
            "attributions": len(attributions),
            "attributed_completions": len(rows),
            "abandoned_sessions": len(abandonment.sessions),
            "abandonment_skipped": dict(sorted(abandonment_skipped.items())),
        },
    )
    return replace(result, rows=rows, abandonment_skipped=abandonment_skipped)


def _same_ci_source(left: CIOutcome, right: CIOutcome, *, compare_raw: bool) -> bool:
    """Compare every projected source field by value and UTC instant."""
    for name in CIOutcome.model_fields:
        if name == "raw":
            continue
        left_value, right_value = getattr(left, name), getattr(right, name)
        if name == "captured_at":
            left_value, right_value = (
                left_value.astimezone(UTC),
                right_value.astimezone(UTC),
            )
        if left_value != right_value:
            return False
    if compare_raw:
        # JSON spelling makes non-finite raw values reflexive without treating
        # strings, booleans, or changed provider payloads as the same evidence.
        return json.dumps(left.raw, sort_keys=True, ensure_ascii=False) == json.dumps(
            right.raw, sort_keys=True, ensure_ascii=False
        )
    return True


def _identity_sort_key(row) -> tuple[str, ...]:
    identity = row.repository_identity
    return (
        ("", "", "")
        if identity is None
        else (identity.provider, identity.host, identity.repository_id)
    )


def session_commit_observation_ids(
    row: AttributedCompletion, *, repository_context: RepositoryContext | None = None
) -> tuple[str, ...]:
    """Return original observation IDs on this artifact's qualified Session edge.

    Complete context is required to inherit identity from a legacy source Push.
    Without it, trusted canonical rows can match only explicit identical identity.
    """
    if row.abandonment is not None:
        return ()
    commit = (
        None
        if repository_context is None
        else repository_context.commit_key(
            row.org_id,
            row.repo,
            row.commit_sha,
            repository_identity=row.repository_identity,
        )
    )
    ids = set()
    for item in row.session_commit_observations:
        if (item.org_id, item.commit_sha, item.session_id) != (
            row.org_id,
            row.commit_sha,
            row.session_id,
        ):
            continue
        if repository_context is not None:
            resolved = repository_context.resolve_fact(item)
            matches = commit is not None and resolved.key == commit.repository
        else:
            matches = repository_identity_of(item) == row.repository_identity
        if matches:
            ids.add(item.observation_id)
    return tuple(sorted(ids))
