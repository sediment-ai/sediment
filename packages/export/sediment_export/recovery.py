# SPDX-License-Identifier: AGPL-3.0-or-later
"""Recovery training rows and operator yield summaries.

The Recovery derivation owns ancestry, same-commit and diff-size checks.
The projection stamps the split and recipe. The yield report summarizes
the resulting pairs and skipped candidates.

**Split lives here, not on ``RecoverySample``.** Every other training-row
format inherits its split from a canonical artifact that already carries one
(a ``AttributedCompletion``'s or ``Rollout``'s ``split``, stamped once at assembly time,
ADR 0004). A recovery pair has no such upstream: it is derived directly from
``CIOutcome`` facts and the mirror, and ``RecoverySample`` (packages/derive,
outside this package's scope) carries no split field. This module stamps one
at projection time using the exact same primitive every other split
assignment uses (``sediment_derive.split.split_of``) — never a second hash,
never a fabricated field on the derive-owned dataclass.

**Split key: the attributed inference calls' sessions on BOTH sides, eval
wins.** A recovery pair's ``failed_inference_call_ids`` are the inference calls
notes/token_similarity attribution attaches to the *failed* commit, and its
``fixed_inference_call_ids`` the inference calls attached to the *fixed* commit
(best-effort — ``recovery.py``'s own module docstring: absence is a fine,
expected outcome). The fix is as much session evidence as the mistake: a
captured session that authored the fixed commit must not see its work in
the train half of the holdout. Mirroring the multi-session rule
``split.py`` hands to any multi-constituent artifact (``dpo.py``'s
cross-session pair, "eval wins"), a recovery row is eval when ANY
resolvable inference call's session on EITHER side is eval, else train. An
``inference_call_id`` absent from the ``inference_calls`` lookup contributes
nothing to that computation — but it is no longer silent: every
unresolvable id on either side is counted in the projection's
``skipped["inference_call_not_found"]`` tally, mirroring ``dpo.py`` (rows are
never dropped over it; the tally exists so degradation is visible). A pair
with no resolvable inference calls has no session evidence either way
and defaults to train, matching the split-disabled default: no knowable
eval membership is never fabricated into one (house rule, "absent, never
guessed at").

**Known ceiling.** Fixes authored outside any captured session carry no
session evidence and fall to the train default — the holdout guarantee
covers captured sessions only.

**Representation eligibility.** Each pair declines once under
``non_finite_number`` or ``unrepresentable_unicode`` if an emitted value cannot
be represented for training. Omitted source-call content has no effect.
``inference_call_not_found`` counts unresolved source IDs, and
``attribution_evidence_absent`` counts missing source records per side and call.
Neither source gap excludes an otherwise eligible row.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from math import ceil
from statistics import median
from typing import Literal

from sediment_core import (
    CIOutcome,
    CIProvider,
    CIResult,
    FactStore,
    ForgeHost,
    InferenceCall,
    NonEmptyId,
)
from sediment_derive import (
    MirrorManager,
    RecoverySample,
    Split,
    derive_recovery_result,
    read_repository_context,
    split_of,
)
from sediment_derive.ci_resolution import CIProvenance
from sediment_derive.recovery import (
    RecoveryAttributionEvidence,
    RecoveryPolicy,
    RecoveryResult,
)
from sediment_derive.repository_context import validate_context_boundary
from sediment_derive.repository_identity import RepositoryContext, RepositoryIdentity
from sediment_derive.split import EVAL, TRAIN

from .jsonl import ExportRow
from .schema_identity import RECOVERY_ROW_SCHEMA_ID, RECOVERY_ROW_SCHEMA_VERSION
from .trainer import (
    TRAINING_REPRESENTATION_SKIP_REASONS,
    TrainerMappingError,
    TrainingRepresentationSkipReason,
    validate_training_representation,
)

logger = logging.getLogger("sediment.export.recovery")

RecoveryRecipeId = Literal["recovery_ci"]
RecoveryRecipeVersion = Literal[1]
RecoveryProjectionSkipReason = (
    TrainingRepresentationSkipReason
    | Literal["inference_call_not_found", "attribution_evidence_absent"]
)
RECOVERY_RECIPE_ID: RecoveryRecipeId = "recovery_ci"
RECOVERY_RECIPE_VERSION: RecoveryRecipeVersion = 1
RECOVERY_PROJECTION_SKIP_REASONS: tuple[RecoveryProjectionSkipReason, ...] = (
    *TRAINING_REPRESENTATION_SKIP_REASONS,
    "inference_call_not_found",
    "attribution_evidence_absent",
)


@dataclass(frozen=True)
class RecoveryRow:
    """One recovery-pair training row: ``RecoverySample``'s fields plus the
    eval-split stamp — see the module docstring for why the split is
    computed here rather than carried on ``RecoverySample`` itself."""

    org_id: str
    recipe_id: RecoveryRecipeId
    recipe_version: RecoveryRecipeVersion
    repo: str
    branch: str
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
    failed_inference_call_ids: list[str]
    fixed_inference_call_ids: list[str]
    provenance: CIProvenance
    split: Split
    repository_identity: RepositoryIdentity
    failed_attribution_evidence: tuple[RecoveryAttributionEvidence, ...] = ()
    fixed_attribution_evidence: tuple[RecoveryAttributionEvidence, ...] = ()
    schema_id: Literal[RECOVERY_ROW_SCHEMA_ID] = RECOVERY_ROW_SCHEMA_ID
    schema_version: Literal[6] = RECOVERY_ROW_SCHEMA_VERSION


@dataclass
class Projection:
    """Mirrors ``dpo.Projection``/``sft.Projection``/``diff_sft.Projection``:
    the rows to write plus the skip tally (reason -> count) for the
    structured summary log line. Representation failures count once per pair;
    the tally's ``inference_call_not_found`` entry counts attributed inference-call
    ids — either side — absent from the ``inference_calls`` lookup, so the
    best-effort degradation is visible rather than silent."""

    rows: list[RecoveryRow] = field(default_factory=list)
    skipped: Counter[RecoveryProjectionSkipReason] = field(default_factory=Counter)


def _pair_split(
    sample: RecoverySample,
    inference_calls: Mapping[str, InferenceCall],
    eval_fraction: float,
) -> Split:
    # ponytail: fixes authored outside any captured session carry no session
    # evidence and fall to the train default — the holdout guarantee covers
    # captured sessions only. Upgrade path: none in-pipeline; closing it
    # needs a non-session authorship signal (e.g. forge actor identity),
    # which is capture-side work, not a projection knob.
    sessions = [
        inference_calls[cid].session_id
        for cid in (*sample.failed_inference_call_ids, *sample.fixed_inference_call_ids)
        if cid in inference_calls
    ]
    if any(split_of(session_id, eval_fraction) == EVAL for session_id in sessions):
        return EVAL
    return TRAIN


def project_recovery(
    pairs: Iterable[RecoverySample],
    inference_calls: Mapping[str, InferenceCall],
    eval_fraction: float = 0.1,
) -> Projection:
    """Project ``RecoverySample`` pairs into ``RecoveryRow`` training rows.

    ``inference_calls`` maps an id to its inference-call fact, the same
    contract ``dpo.project_dpo`` and ``sft.project_sft`` take — used here only to
    resolve each attributed inference call's ``session_id`` for the split
    computation (module docstring), never to gate emission. ``eval_fraction``
    comes from the canonical derivation policy. The caller threads it through,
    matching ``AttributedCompletionPolicy.eval_fraction``'s contract.
    """
    if not 0.0 <= eval_fraction <= 0.5:
        raise ValueError(
            f"eval_fraction must be between 0.0 and 0.5 (got {eval_fraction})."
        )
    out = Projection()
    for sample in pairs:
        missing_sources = sum(
            len(set(ids) - {item.inference_call_id for item in evidence})
            for ids, evidence in (
                (sample.failed_inference_call_ids, sample.failed_attribution_evidence),
                (sample.fixed_inference_call_ids, sample.fixed_attribution_evidence),
            )
        )
        if missing_sources:
            out.skipped["attribution_evidence_absent"] += missing_sources
        unresolvable = sum(
            1
            for cid in (
                *sample.failed_inference_call_ids,
                *sample.fixed_inference_call_ids,
            )
            if cid not in inference_calls
        )
        if unresolvable:
            # Counter += 0 would still materialize a zero entry; only tally a
            # real degradation.
            out.skipped["inference_call_not_found"] += unresolvable
        row = RecoveryRow(
            org_id=sample.org_id,
            recipe_id=RECOVERY_RECIPE_ID,
            recipe_version=RECOVERY_RECIPE_VERSION,
            repo=sample.repo,
            repository_identity=sample.repository_identity,
            branch=sample.branch,
            provider=sample.provider,
            ci_instance_host=sample.ci_instance_host,
            workflow_id=sample.workflow_id,
            workflow_name=sample.workflow_name,
            workflow_path=sample.workflow_path,
            failed_commit_sha=sample.failed_commit_sha,
            fixed_commit_sha=sample.fixed_commit_sha,
            failed_outcome_id=sample.failed_outcome_id,
            fixed_outcome_id=sample.fixed_outcome_id,
            recovery_diff=sample.recovery_diff,
            failed_inference_call_ids=list(sample.failed_inference_call_ids),
            fixed_inference_call_ids=list(sample.fixed_inference_call_ids),
            provenance=sample.provenance,
            split=_pair_split(sample, inference_calls, eval_fraction),
            failed_attribution_evidence=sample.failed_attribution_evidence,
            fixed_attribution_evidence=sample.fixed_attribution_evidence,
        )
        try:
            validate_training_representation(row)
        except TrainerMappingError as exc:
            out.skipped[exc.reason] += 1
            continue
        out.rows.append(row)
    logger.info(
        "recovery_projected",
        extra={"rows": len(out.rows), "skipped": dict(out.skipped)},
    )
    return out


def to_export_rows(rows: Iterable[RecoveryRow]) -> list[ExportRow]:
    """Adapt ``RecoveryRow`` to ``jsonl.py``'s ``ExportRow`` destination
    shape — reused, not reforked (ADR 0004): the write path lives exactly
    once in ``jsonl.py``, for every projection."""
    return [ExportRow(split=row.split, body=asdict(row)) for row in rows]


_DIFF_SIZE_BUCKET_LIMITS = (0, 5, 10, 25, 50, 100, 200, 500, 1000)


@dataclass(frozen=True)
class DiffSizeStats:
    """Distribution stats for candidate recovery diffs in changed lines."""

    count: int
    min: int | None
    median: float | None
    p90: int | None
    max: int | None
    histogram: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class RecoveryDiffSizeDistribution:
    """Kept-vs-dropped candidate diff-size distribution at the active cap."""

    max_recovery_diff_lines: int
    kept: DiffSizeStats
    dropped: DiffSizeStats


def _empty_diff_size_stats() -> DiffSizeStats:
    return DiffSizeStats(
        count=0,
        min=None,
        median=None,
        p90=None,
        max=None,
        histogram={},
    )


def _default_diff_size_distribution() -> RecoveryDiffSizeDistribution:
    return RecoveryDiffSizeDistribution(
        max_recovery_diff_lines=RecoveryPolicy().max_recovery_diff_lines,
        kept=_empty_diff_size_stats(),
        dropped=_empty_diff_size_stats(),
    )


@dataclass(frozen=True)
class RecoveryYieldReport:
    """Recovery-pair yield over CI-outcome facts and the recovery derivation.

    ``total_failed_ci_runs`` is the denominator operators care about: every
    stored FAILED CI outcome for the org/window the caller passed in. A
    failed run can be absent from ``skipped`` when it never forms a
    FAILED->PASSED candidate transition at all (for example, still red at the
    end of history). ``skipped`` is the derivation's structured gate tally,
    reason -> count, mirroring the projection skip-counter pattern.
    ``diff_size_distribution`` summarizes actual changed-line counts for
    candidates that reached the recovery diff-size gate, split into kept
    and dropped at the active cap.
    """

    total_failed_ci_runs: int
    recovery_pairs: int
    recovery_yield_rate: float
    skipped: Counter[str] = field(default_factory=Counter)
    diff_size_distribution: RecoveryDiffSizeDistribution = field(
        default_factory=_default_diff_size_distribution
    )


def _diff_size_bucket_label(lower: int, upper: int) -> str:
    if lower == upper:
        return str(upper)
    return f"{lower}-{upper}"


def _diff_size_histogram(
    line_counts: Iterable[int],
    max_recovery_diff_lines: int,
) -> dict[str, int]:
    boundaries = sorted({*_DIFF_SIZE_BUCKET_LIMITS, max(0, max_recovery_diff_lines)})
    histogram: Counter[str] = Counter()
    for line_count in line_counts:
        previous = -1
        for boundary in boundaries:
            lower = previous + 1
            if line_count <= boundary:
                histogram[_diff_size_bucket_label(lower, boundary)] += 1
                break
            previous = boundary
        else:
            histogram[f">{boundaries[-1]}"] += 1
    return dict(histogram)


def _diff_size_stats(
    line_counts: Iterable[int],
    max_recovery_diff_lines: int,
) -> DiffSizeStats:
    ordered = sorted(line_counts)
    if not ordered:
        return _empty_diff_size_stats()
    return DiffSizeStats(
        count=len(ordered),
        min=ordered[0],
        median=median(ordered),
        p90=ordered[ceil(len(ordered) * 0.9) - 1],
        max=ordered[-1],
        histogram=_diff_size_histogram(ordered, max_recovery_diff_lines),
    )


def _recovery_diff_size_distribution(
    recovery: RecoveryResult,
) -> RecoveryDiffSizeDistribution:
    return RecoveryDiffSizeDistribution(
        max_recovery_diff_lines=recovery.max_recovery_diff_lines,
        kept=_diff_size_stats(
            recovery.kept_diff_line_counts,
            recovery.max_recovery_diff_lines,
        ),
        dropped=_diff_size_stats(
            recovery.dropped_diff_line_counts,
            recovery.max_recovery_diff_lines,
        ),
    )


def build_recovery_yield_report(
    ci_outcomes: Iterable[CIOutcome],
    recovery: RecoveryResult,
) -> RecoveryYieldReport:
    """Aggregate CI outcomes + recovery result into one yield summary row.

    Pure over the given facts and derived result: callers decide the org and
    quarantine/window read policy before passing values in. Rates are ``0.0``
    on a zero denominator.
    """
    total_failed = sum(
        1 for outcome in ci_outcomes if outcome.result == CIResult.FAILED
    )
    recovery_pairs = len(recovery.pairs)
    return RecoveryYieldReport(
        total_failed_ci_runs=total_failed,
        recovery_pairs=recovery_pairs,
        recovery_yield_rate=recovery_pairs / total_failed if total_failed else 0.0,
        skipped=Counter(recovery.skipped),
        diff_size_distribution=_recovery_diff_size_distribution(recovery),
    )


def generate_recovery_yield_report(
    store: FactStore,
    mirrors: MirrorManager,
    org_id: str,
    policy: RecoveryPolicy | None = None,
    *,
    now: datetime | None = None,
    repository_context: RepositoryContext | None = None,
) -> RecoveryYieldReport:
    """The whole recovery-yield report as one call: read CI outcomes, derive
    recovery pairs with skip reasons, and aggregate the operator-facing
    summary. ``sediment report recovery-yield`` wraps exactly this.
    """
    now = validate_context_boundary(org_id, now, repository_context) or datetime.now(
        UTC
    )
    with store.read_snapshot() as snapshot:
        repository_context = repository_context or read_repository_context(
            snapshot, org_id, as_of=now
        )
        ci_outcomes = snapshot.read_ci_outcomes(
            org_id, include_raw=False, captured_through=now
        )
        recovery = derive_recovery_result(
            snapshot,
            mirrors,
            org_id,
            policy,
            repository_context=repository_context,
            as_of=now,
        )
        return build_recovery_yield_report(ci_outcomes, recovery)
