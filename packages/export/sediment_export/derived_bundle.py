# SPDX-License-Identifier: AGPL-3.0-or-later
"""Deterministic policy, scope, and bundle primitives for derivation runs."""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import tomllib
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, is_dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from types import UnionType
from typing import Annotated, Any, Literal, TypeVar, Union, cast, get_args, get_origin

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    WithJsonSchema,
    WrapValidator,
)
from sediment_core import (
    INFERENCE_SESSION_BYTES_LIMIT,
    TRAINING_FACT_ROW_LIMIT,
    CIOutcome,
    CommitSha,
    DeveloperDecision,
    FactStore,
    FactTable,
    InferenceCall,
    OrgId,
    Push,
    OperationalReportLimitExceeded,
    RepositoryIdentityEvidence,
    RepositoryReadKey,
    RepositoryRename,
    RepositorySourceReadKey,
)
from sediment_core.models import ScalarIdentity
from sediment_core.store import (
    InferenceCallIdentity,
    InferenceCallSummary,
    ReportInferenceCall,
    _FactSnapshot,
)
from sediment_derive.provenance import policy_hash
from sediment_derive.survival_scoring import RETENTION_SCORER_VERSION
from sediment_derive import (
    AbandonmentPolicy,
    AttributionPolicy,
    MirrorManager,
    Provenance,
    Rollout,
    RolloutPolicy,
    SimilarityPolicy,
    bind_session_commit_keys_result,
    derive_abandonment,
    derive_attribution_result,
    derive_ci_resolution_result,
    derive_rollout_result,
    split_of,
)
from sediment_derive.attachment import join_decisions_by_call_ref_result
from sediment_derive.inference_call import (
    inference_fact_id,
    inference_observed_at,
    inference_call_identity,
)
from sediment_derive.repository_context import ScopedRepositoryReader
from sediment_derive.repository_identity import (
    REPOSITORY_IDENTITY_POLICY_VERSION,
    CommitKey,
    RepositoryContext,
    repository_sort_key,
    repository_read_key,
    resolve_repository_rows,
)
from sediment_derive.rollout import (
    ROLLOUT_IMPLEMENTATION_VERSION,
    RolloutFragmentReason,
    project_session_turns,
)

from . import _record_storage
from ._record_storage import RecordStore, StagedRecords, _fsync_directory
from .attributed_completions import (
    ATTRIBUTED_COMPLETION_IMPLEMENTATION_VERSION,
    AttributedCompletion,
    AttributedCompletionPolicy,
    AttributedCompletionResult,
    assemble_attributed_completions_result,
    preserve_integer,
)
from .operational_scope import _attribution_candidates, scoped_attribution_commits

_ARTIFACT_FILES = {
    "attributed_completions": "attributed_completions.jsonl",
    "rollouts": "rollouts.jsonl",
    "inference_calls": "inference_calls.jsonl",
    "inference_call_identities": "inference_call_identities.jsonl",
    "repository_identities": "repository_identities.jsonl",
    "repository_renames": "repository_renames.jsonl",
}
_BUNDLE_SCHEMA_VERSION = 12
_IDENTITY_POPULATION = "complete-sessions-v1"
_IDENTITY_LIMIT = 50_000
# An untrusted bundle may not make a reader build an unbounded context.
_REPOSITORY_ROW_LIMIT = 50_000
_RECORD_ENCODING = "sediment-record-json-v1"
_TIMESTAMP_PATTERN = (
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)
_EXTENDED_CONSTANTS = {"NaN": math.nan, "Infinity": math.inf, "-Infinity": -math.inf}


def _strict_rfc3339(value: object) -> object:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamp must be timezone-aware")
        return value
    if not isinstance(value, str) or not re.fullmatch(_TIMESTAMP_PATTERN, value):
        raise ValueError("timestamp must be an RFC 3339 string")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return parsed


NonNegativeInt = Annotated[int, Field(strict=True, ge=0)]
PositiveInt = Annotated[int, Field(strict=True, gt=0)]
UnitFloat = Annotated[
    float, Field(strict=True, ge=0.0, le=1.0), WrapValidator(preserve_integer)
]
EvalFraction = Annotated[
    float, Field(strict=True, ge=0.0, le=0.5), WrapValidator(preserve_integer)
]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
ManifestTimestamp = Annotated[
    datetime,
    BeforeValidator(_strict_rfc3339),
    WithJsonSchema(
        {
            "type": "string",
            "format": "date-time",
            "pattern": _TIMESTAMP_PATTERN,
        }
    ),
]
ManifestUserId = Annotated[str, Field(pattern=r"\S")]
ManifestUsers = Annotated[list[ManifestUserId], Field(min_length=1)]


class BundleValidationError(ValueError):
    """A derived bundle failed its local integrity or schema checks."""


@dataclass(frozen=True)
class BundleFileMetadata:
    """Integrity metadata for one canonical JSONL file."""

    path: str
    rows: NonNegativeInt
    bytes: NonNegativeInt
    sha256: Sha256


@dataclass(frozen=True)
class BundleAttributedCompletionsFile(BundleFileMetadata):
    """Integrity metadata for ``attributed_completions.jsonl``."""

    path: Literal["attributed_completions.jsonl"]


@dataclass(frozen=True)
class BundleRolloutsFile(BundleFileMetadata):
    """Integrity metadata for ``rollouts.jsonl``."""

    path: Literal["rollouts.jsonl"]


@dataclass(frozen=True)
class BundleInferenceCallsFile(BundleFileMetadata):
    """Integrity metadata for ``inference_calls.jsonl``."""

    path: Literal["inference_calls.jsonl"]


@dataclass(frozen=True)
class BundleInferenceCallIdentitiesFile(BundleFileMetadata):
    """Integrity metadata for the complete declared identity population."""

    path: Literal["inference_call_identities.jsonl"]


@dataclass(frozen=True)
class BundleRepositoryIdentitiesFile(BundleFileMetadata):
    """Integrity metadata for repository source and state witnesses."""

    path: Literal["repository_identities.jsonl"]


@dataclass(frozen=True)
class BundleRepositoryRenamesFile(BundleFileMetadata):
    """Integrity metadata for the distinct RepositoryRename edges."""

    path: Literal["repository_renames.jsonl"]


@dataclass(frozen=True)
class BundleFiles:
    """The six canonical JSONL files in a derived bundle."""

    attributed_completions: BundleAttributedCompletionsFile
    rollouts: BundleRolloutsFile
    inference_calls: BundleInferenceCallsFile
    inference_call_identities: BundleInferenceCallIdentitiesFile
    repository_identities: BundleRepositoryIdentitiesFile
    repository_renames: BundleRepositoryRenamesFile


@dataclass(frozen=True)
class BundleArtifactCounts:
    """Row counts for the six canonical JSONL files."""

    attributed_completions: NonNegativeInt
    rollouts: NonNegativeInt
    inference_calls: NonNegativeInt
    inference_call_identities: NonNegativeInt
    repository_identities: NonNegativeInt
    repository_renames: NonNegativeInt


@dataclass(frozen=True)
class BundleScope:
    """The closed cohort scope serialized in a bundle manifest."""

    since: ManifestTimestamp | None
    until: ManifestTimestamp | None
    users: ManifestUsers | None


@dataclass(frozen=True)
class BundleSimilarityPolicy:
    """One serialized similarity policy."""

    min_similarity: UnitFloat
    lookback_window_minutes: PositiveInt


@dataclass(frozen=True)
class BundleAttributionPolicy:
    """The closed attribution policy serialized in a bundle manifest."""

    post_push_grace_period_minutes: NonNegativeInt
    max_commits_per_push: PositiveInt
    extensions: tuple[str, ...]
    exclude_patterns: tuple[str, ...]
    scorer_version: str
    session_commit_observation: BundleSimilarityPolicy
    token_similarity: BundleSimilarityPolicy


@dataclass(frozen=True)
class BundleSplitPolicy:
    """The closed split policy serialized in a bundle manifest."""

    eval_fraction: EvalFraction


@dataclass(frozen=True)
class BundlePolicy:
    """Every resolved derivation policy value serialized in a manifest."""

    schema_version: Literal[2]
    attribution: BundleAttributionPolicy
    split: BundleSplitPolicy


@dataclass(frozen=True)
class BundleImplementationVersions:
    """Implementation versions required by this bundle reader."""

    abandonment: Literal[AbandonmentPolicy().policy_version]
    attribution: Literal[AttributionPolicy().policy_version]
    attributed_completion: Literal[ATTRIBUTED_COMPLETION_IMPLEMENTATION_VERSION]
    edit_retention: Literal[RETENTION_SCORER_VERSION]
    rollout: Literal[ROLLOUT_IMPLEMENTATION_VERSION]
    repository_identity: Literal["3"]


@dataclass(frozen=True)
class BundleManifest:
    """The deterministic top-level contract in ``manifest.json``."""

    bundle_schema_version: Literal[12]
    record_encoding: Literal["sediment-record-json-v1"]
    identity_population: Literal["complete-sessions-v1"]
    repository_population: Literal["scoped-repository-witnesses-v1"]
    org_id: Annotated[OrgId, Field(min_length=1)]
    scope: BundleScope
    policy: BundlePolicy
    policy_digest: Sha256
    implementation_versions: BundleImplementationVersions
    quarantine_revision: NonNegativeInt
    as_of: ManifestTimestamp | None
    mirror_revisions: Mapping[str, Mapping[str, str]]
    counts: BundleArtifactCounts
    skipped: Mapping[str, NonNegativeInt]
    excluded: Mapping[str, NonNegativeInt]
    files: BundleFiles
    fragmented: Mapping[RolloutFragmentReason, NonNegativeInt]


@dataclass(frozen=True)
class BundleRecord:
    """A strict JSON envelope containing one lossless canonical record."""

    record_json: str


class _BundleMetadataContract(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    org_id: Annotated[OrgId, Field(min_length=1)]
    quarantine_revision: NonNegativeInt
    as_of: ManifestTimestamp | None
    policy: BundlePolicy
    scope: BundleScope
    skipped: Mapping[str, NonNegativeInt]
    excluded: Mapping[str, NonNegativeInt]
    fragmented: Mapping[RolloutFragmentReason, NonNegativeInt]
    mirror_revisions: Mapping[str, Mapping[str, str]]


_STRICT = ConfigDict(strict=True, extra="forbid", allow_inf_nan=True)
_ArtifactKey = Annotated[ScalarIdentity, Field(pattern=r"\S")]
_ARTIFACT_KEYS = TypeAdapter(tuple[_ArtifactKey, ...], config=_STRICT)
_ATTRIBUTION_FIELDS = TypeAdapter(
    tuple[_ArtifactKey, CommitSha, _ArtifactKey, UnitFloat], config=_STRICT
)
_MANIFEST_ADAPTER: TypeAdapter[BundleManifest] = TypeAdapter(BundleManifest)
_METADATA_ADAPTER: TypeAdapter[_BundleMetadataContract] = TypeAdapter(
    _BundleMetadataContract
)
_RECORD_ENVELOPE_ADAPTER: TypeAdapter[BundleRecord] = TypeAdapter(BundleRecord)
_ATTRIBUTED_ADAPTER: TypeAdapter[AttributedCompletion] = TypeAdapter(
    AttributedCompletion
)
_ROLLOUT_ADAPTER: TypeAdapter[Rollout] = TypeAdapter(Rollout)
_INFERENCE_CALL_ADAPTER: TypeAdapter[InferenceCall] = TypeAdapter(InferenceCall)
_IDENTITY_ADAPTER: TypeAdapter[InferenceCallIdentity] = TypeAdapter(
    InferenceCallIdentity
)
_REPOSITORY_EVIDENCE_ADAPTER: TypeAdapter[RepositoryIdentityEvidence] = TypeAdapter(
    RepositoryIdentityEvidence
)
_REPOSITORY_RENAME_ADAPTER: TypeAdapter[RepositoryRename] = TypeAdapter(
    RepositoryRename
)
_RECORD_ADAPTERS: dict[str, tuple[TypeAdapter[object], str]] = {
    "attributed_completions": (_ATTRIBUTED_ADAPTER, "attributed completion"),
    "rollouts": (_ROLLOUT_ADAPTER, "rollout"),
    "inference_calls": (_INFERENCE_CALL_ADAPTER, "inference-call fact"),
    "inference_call_identities": (_IDENTITY_ADAPTER, "Inference call identity"),
    "repository_identities": (_REPOSITORY_EVIDENCE_ADAPTER, "repository evidence"),
    "repository_renames": (_REPOSITORY_RENAME_ADAPTER, "RepositoryRename"),
}


@dataclass(frozen=True)
class DerivationPolicy:
    """The fully resolved policy shared by both canonical artifacts."""

    schema_version: int = 2
    attribution: AttributionPolicy = field(default_factory=AttributionPolicy)
    eval_fraction: float = 0.1

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != 2:
            raise ValueError(
                f"unsupported derivation policy schema_version {self.schema_version}"
            )
        if not isinstance(self.eval_fraction, int | float) or isinstance(
            self.eval_fraction, bool
        ):
            raise ValueError("eval_fraction must be a number")
        if not 0.0 <= self.eval_fraction <= 0.5:
            raise ValueError(
                f"eval_fraction must be between 0.0 and 0.5 (got {self.eval_fraction})"
            )

    @property
    def digest(self) -> str:
        """Return the stable SHA-256 digest of every resolved policy value."""
        return policy_hash(self.to_dict())

    def to_dict(self) -> dict[str, object]:
        """Return the manifest-ready resolved policy."""
        return asdict(_bundle_policy(self))


@dataclass(frozen=True)
class DerivationScope:
    """A post-derivation cohort selection within one configured organization."""

    since: datetime | None = None
    until: datetime | None = None
    users: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        for name, value in (("since", self.since), ("until", self.until)):
            if value is not None and (
                value.tzinfo is None or value.utcoffset() is None
            ):
                raise ValueError(f"{name} must be timezone-aware")
        if (
            self.since is not None
            and self.until is not None
            and self.since >= self.until
        ):
            raise ValueError("since must be earlier than until")
        if self.users is not None:
            normalized = tuple(sorted({user.strip() for user in self.users}))
            if not normalized or "" in normalized:
                raise ValueError("users must contain at least one non-empty user ID")
            object.__setattr__(self, "users", normalized)

    def includes(self, *, user_id: str, occurred_at: datetime) -> bool:
        """Return whether a completion belongs to this cohort."""
        if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
            raise ValueError("occurred_at must be timezone-aware")
        if self.users is not None and user_id not in self.users:
            return False
        if self.since is not None and occurred_at < self.since:
            return False
        return self.until is None or occurred_at < self.until


@dataclass(frozen=True)
class DerivedBundle:
    """One canonical run, backed by tuples or a live private record store."""

    org_id: str
    policy: DerivationPolicy
    scope: DerivationScope
    as_of: datetime | None
    quarantine_revision: int
    mirror_revisions: Mapping[str, Mapping[str, str]]
    attributed_completions: Sequence[AttributedCompletion]
    rollouts: Sequence[Rollout]
    inference_calls: Sequence[InferenceCall]
    inference_call_identities: tuple[InferenceCallIdentity, ...]
    skipped: Mapping[str, int]
    excluded: Mapping[str, int]
    fragmented: Mapping[RolloutFragmentReason, int] = field(default_factory=dict)
    repository_identities: tuple[RepositoryIdentityEvidence, ...] = ()
    repository_renames: tuple[RepositoryRename, ...] = ()


class BundleCapacityError(BundleValidationError):
    """A complete bundle cannot fit its declared execution resource budget."""


@dataclass(frozen=True)
class BundleLimits:
    """Byte ceilings for one encoded record, private stage, and materialization."""

    max_record_bytes: int = 512 * 1024 * 1024
    max_staging_bytes: int = 8 * 1024 * 1024 * 1024
    max_materialized_bytes: int = 64 * 1024 * 1024

    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{item.name} must be a positive integer")


class BundleRecordStore(RecordStore):
    """Own six canonical populations with private quota-limited JSONL staging."""

    def __init__(
        self,
        *,
        limits: BundleLimits | None = None,
        temporary_parent: Path | None = None,
        _prefix: str = ".sediment-bundle-",
        private: bool = False,
    ) -> None:
        self._private = private
        super().__init__(
            limits=limits or BundleLimits(),
            capacity_error=BundleCapacityError,
            validation_error=BundleValidationError,
            temporary_parent=temporary_parent,
            _prefix=_prefix,
            compress=private,
        )

    def records(self, name: str) -> StagedRecords[object]:
        if name not in _ARTIFACT_FILES:
            raise ValueError("unknown canonical artifact population")
        adapter, label = _RECORD_ADAPTERS[name]
        if self._private:

            def decode(data: bytes, row_name: str) -> object:
                raw = parse_strict_json(
                    data.decode("utf-8", "surrogatepass"), row_name, extended=True
                )
                return _parse_record(adapter, raw, label)

            return super().records(name, encode=_encode_private_record, decode=decode)

        def decode_public(data: bytes, row_name: str) -> object:
            return _parse_record(adapter, _decode_envelope(data, row_name), label)

        return super().records(name, encode=encode_bundle_record, decode=decode_public)


def build_derived_bundle(
    store: FactStore,
    mirrors: MirrorManager,
    org_id: str,
    *,
    policy: DerivationPolicy | None = None,
    scope: DerivationScope | None = None,
    limits: BundleLimits | None = None,
    temporary_parent: Path | None = None,
) -> DerivedBundle:
    """Explicitly materialize a small canonical run within its byte budget."""
    limits = limits or BundleLimits()
    with build_derived_bundle_context(
        store,
        mirrors,
        org_id,
        policy=policy,
        scope=scope,
        limits=limits,
        temporary_parent=temporary_parent,
    ) as bundle:
        return _materialize_bundle(bundle, limits)


@contextmanager
def build_derived_bundle_context(
    store: FactStore,
    mirrors: MirrorManager,
    org_id: str,
    *,
    policy: DerivationPolicy | None = None,
    scope: DerivationScope | None = None,
    limits: BundleLimits | None = None,
    temporary_parent: Path | None = None,
) -> Iterator[DerivedBundle]:
    """Build a canonical run backed by private disposable records."""
    with BundleRecordStore(
        limits=limits, temporary_parent=temporary_parent, private=True
    ) as stage:
        yield _build_derived_bundle(store, mirrors, org_id, policy, scope, stage)


def _training_identities(
    snapshot: _FactSnapshot,
    org_id: str,
    boundary: datetime,
    calls: list[InferenceCallSummary],
) -> tuple[InferenceCallIdentity, ...]:
    """Read the identity of every visible call in the selected Sessions.

    A reference resolves inside its Session, so an offline reader can check
    each attachment against this population without another witness.
    """
    if not calls:
        return ()
    return tuple(
        snapshot.read_inference_call_identities(
            org_id,
            captured_through=boundary,
            inference_call_ids={call.inference_call_id for call in calls},
            limit=_IDENTITY_LIMIT,
        )
    )


def _merged_windows(
    times: list[datetime], before: timedelta, after: timedelta
) -> list[tuple[datetime, datetime]]:
    """Union inclusive windows around ascending Fact timestamps."""
    windows = []
    for instant in times:
        lo, hi = instant - before, instant + after
        if windows and lo <= windows[-1][1]:
            windows[-1] = (windows[-1][0], hi)
        else:
            windows.append((lo, hi))
    return windows


def _training_attribution_inputs(
    snapshot: _FactSnapshot,
    org_id: str,
    calls: list[InferenceCallSummary],
    policy: AttributionPolicy,
) -> tuple[list[Push], set[str], list[tuple[ReportInferenceCall, frozenset[str]]]]:
    """Keep earlier Push owners, but score only windows able to select a Session call."""
    if not calls:
        return [], set(), []
    token_similarity = timedelta(
        minutes=policy.token_similarity.lookback_window_minutes
    )
    notes = timedelta(minutes=policy.session_commit_observation.lookback_window_minutes)
    lookback = max(token_similarity, notes)
    grace = timedelta(minutes=policy.post_push_grace_period_minutes)
    times = [call.observed_at for call in calls]
    pushes = snapshot.read_training_pushes(
        org_id, _merged_windows(times, grace, lookback)
    )
    relevant = []
    for push in pushes:
        lo, hi = push.captured_at - lookback, push.captured_at + grace
        index = bisect_left(times, lo)
        if index == len(times) or times[index] > hi:
            continue
        relevant.append(push)
    if not relevant:
        return [], set(), []
    push_times = [p.captured_at for p in relevant]
    candidates = snapshot.read_training_candidates(
        org_id,
        _merged_windows(push_times, token_similarity, grace),
        note_windows=_merged_windows(push_times, notes, grace)
        if notes > token_similarity
        else None,
    )
    return (
        pushes,
        {p.push_id for p in relevant},
        _attribution_candidates(candidates, relevant, policy),
    )


def _build_derived_bundle(
    store: FactStore,
    mirrors: MirrorManager,
    org_id: str,
    policy: DerivationPolicy | None,
    scope: DerivationScope | None,
    stage: BundleRecordStore,
) -> DerivedBundle:
    policy = policy or DerivationPolicy()
    scope = scope or DerivationScope()
    with store.read_snapshot() as snapshot:
        as_of = snapshot.training_as_of(org_id)
        boundary = as_of or datetime.min.replace(tzinfo=UTC)
        inference_calls = snapshot.read_training_sessions(
            org_id, since=scope.since, until=scope.until, users=scope.users
        )
        sessions = {call.session_id for call in inference_calls}
        decisions = snapshot.read_decisions(
            org_id, session_ids=sessions, include_raw=False, limit=_IDENTITY_LIMIT
        )
        edit_observations = snapshot.read_edit_observations(
            org_id, session_ids=sessions, include_raw=False, limit=_IDENTITY_LIMIT
        )
        vendor_observations = snapshot.read_vendor_retention_observations(
            org_id, session_ids=sessions, include_raw=False, limit=_IDENTITY_LIMIT
        )
        identity_evidence = _training_identities(
            snapshot, org_id, boundary, inference_calls
        )

        pushes, scoring_push_ids, candidates = _training_attribution_inputs(
            snapshot, org_id, inference_calls, policy.attribution
        )
        observation_sessions = sessions | {call.session_id for call, _ in candidates}
        if len(observation_sessions) > TRAINING_FACT_ROW_LIMIT:
            raise OperationalReportLimitExceeded(
                "Session observation filter exceeds limit"
            )
        session_observations = snapshot.read_session_commit_observations(
            org_id,
            session_ids=observation_sessions,
            limit=TRAINING_FACT_ROW_LIMIT,
        )
        repository_reader = ScopedRepositoryReader(snapshot, org_id, boundary)
        context = repository_reader.include(pushes, session_observations)
        disk_repositories = tuple(
            sorted(mirrors.list_mirrored_repositories(org_id), key=repository_sort_key)
        )
        lock_repositories = set(disk_repositories)
        for push in pushes:
            resolved = context.resolve_fact(push)
            if resolved.key is not None:
                lock_repositories.add(resolved.key)
        with mirrors.read_repository_snapshot(lock_repositories) as mirror_snapshot:
            mirror_revisions = {
                _mirror_revision_key(key): mirror.refs()
                for key in disk_repositories
                if (mirror := mirror_snapshot.open_repository(key)) is not None
            }
            bindings = bind_session_commit_keys_result(
                session_observations, org_id, as_of=boundary, repository_context=context
            ).bindings
            notes: dict[CommitKey, set[str]] = {}
            for key, sid in bindings:
                notes.setdefault(key, set()).add(sid)
            attribution = derive_attribution_result(
                snapshot,
                mirror_snapshot,
                org_id,
                policy.attribution,
                pushes=pushes,
                scoring_push_ids=scoring_push_ids,
                candidates=candidates,
                policy_digest=policy.digest,
                repository_context=context,
                as_of=boundary,
                note_session_ids_by_commit={
                    key: frozenset(ids) for key, ids in notes.items()
                },
            )
            attribution.attributions = [
                a for a in attribution.attributions if a.session_id in sessions
            ]
            commits = scoped_attribution_commits(attribution.attributions, context)
            commits.update(key for key, sid in bindings if sid in sessions)
            ci_outcomes = snapshot.read_training_ci(
                org_id,
                {
                    (repository_read_key(key.repository), key.commit_sha)
                    for key in commits
                },
            )
            context = repository_reader.include(ci_outcomes)
            del candidates
            assembly_policy = AttributedCompletionPolicy(
                attribution=policy.attribution,
                abandonment=AbandonmentPolicy(attribution=policy.attribution),
                policy_version=ATTRIBUTED_COMPLETION_IMPLEMENTATION_VERSION,
                eval_fraction=policy.eval_fraction,
            )
            abandonment = derive_abandonment(
                snapshot,
                mirror_snapshot,
                org_id,
                assembly_policy.abandonment,
                decisions=decisions,
                pushes=pushes,
                completions=inference_calls,
                policy_digest=policy.digest,
                session_commit_observations=session_observations,
                as_of=context.as_of,
                repository_context=context,
            )
            attributed_result = assemble_attributed_completions_result(
                snapshot,
                mirror_snapshot,
                org_id,
                assembly_policy,
                attributions=attribution.attributions,
                completions=inference_calls,
                decision_identities=list(identity_evidence),
                decisions=decisions,
                edit_observations=edit_observations,
                vendor_retention_observations=vendor_observations,
                ci_population=ci_outcomes,
                ci_population_includes_raw=False,
                abandonment=abandonment,
                policy_digest=policy.digest,
                session_commit_observations=session_observations,
                as_of=context.as_of,
                repository_context=context,
            )
            attributed_result.skipped.update(attribution.skipped)
            del abandonment, edit_observations, vendor_observations
            by_id = {inference_fact_id(call): call for call in inference_calls}
            excluded: Counter[str] = Counter()
            skipped: Counter[str] = Counter()
            selected_attributed = stage.records("attributed_completions")
            referenced_ids = _stage_attributed_completions(
                attributed_result, by_id, scope, selected_attributed, skipped, excluded
            )
            del attributed_result
            selected_rollouts = stage.records("rollouts")

            def collect_rollout(rollout: Rollout) -> None:
                if _select_rollout(rollout, by_id, scope, skipped, excluded):
                    selected_rollouts.append(rollout)
                    referenced_ids.update(
                        turn.inference_call_id
                        for segment in rollout.segments
                        for turn in segment
                    )

            rollout_result = derive_rollout_result(
                snapshot,
                mirror_snapshot,
                org_id,
                RolloutPolicy(
                    attribution=policy.attribution,
                    policy_version=ROLLOUT_IMPLEMENTATION_VERSION,
                    eval_fraction=policy.eval_fraction,
                ),
                policy_digest=policy.digest,
                session_commit_observations=session_observations,
                as_of=context.as_of,
                repository_context=context,
                decisions=decisions,
                ci_population=ci_outcomes,
                call_summaries=inference_calls,
                attribution_result=attribution,
                rollout_sink=collect_rollout,
            )
            del decisions, ci_outcomes
            selected_rollouts.seal()
            skipped.update(
                {
                    f"rollout.{key}": value
                    for key, value in rollout_result.skipped.items()
                }
            )
            quarantine_revision = snapshot.quarantine_revision(org_id)
            bundle_repos: set[RepositoryReadKey] = set()
            bundle_sources: set[RepositorySourceReadKey] = set()
            for attributed_row in cast(
                Sequence[AttributedCompletion], selected_attributed
            ):
                if attributed_row.abandonment is None:
                    bundle_sources.add(
                        (FactTable.PUSHES, attributed_row.source_push_id, "repo")
                    )
                    if attributed_row.repository_identity is not None:
                        bundle_repos.add(
                            (
                                attributed_row.repository_identity.provider,
                                attributed_row.repository_identity.host,
                                attributed_row.repository_identity.repository_id,
                            )
                        )
                for outcome in attributed_row.ci_outcomes:
                    bundle_sources.add(
                        (FactTable.CI_OUTCOMES, outcome.outcome_id, "repo")
                    )
                for observation in attributed_row.session_commit_observations:
                    bundle_sources.add(
                        (
                            FactTable.SESSION_COMMIT_OBSERVATIONS,
                            observation.observation_id,
                            "repo",
                        )
                    )
            for rollout_row in cast(Sequence[Rollout], selected_rollouts):
                for commit in rollout_row.commits:
                    if commit.repository_identity is not None:
                        bundle_repos.add(
                            (
                                commit.repository_identity.provider,
                                commit.repository_identity.host,
                                commit.repository_identity.repository_id,
                            )
                        )
                for outcome in rollout_row.terminal_outcomes:
                    bundle_sources.add(
                        (FactTable.CI_OUTCOMES, outcome.outcome_id, "repo")
                    )
                for observation in rollout_row.session_commit_observations:
                    bundle_sources.add(
                        (
                            FactTable.SESSION_COMMIT_OBSERVATIONS,
                            observation.observation_id,
                            "repo",
                        )
                    )
            if bundle_repos or bundle_sources:
                bundle_reader = ScopedRepositoryReader(snapshot, org_id, boundary)
                bundle_reader.read(
                    repositories=bundle_repos, source_keys=bundle_sources
                )
                repository_identities = tuple(
                    sorted(bundle_reader.evidence, key=_repository_evidence_sort_key)
                )
                repository_renames = tuple(bundle_reader.renames)
            else:
                repository_identities = ()
                repository_renames = ()
            if (
                max(len(repository_identities), len(repository_renames))
                > _REPOSITORY_ROW_LIMIT
            ):
                raise OperationalReportLimitExceeded(
                    "Repository evidence exceeds the bundle row limit"
                )
            referenced = stage.records("inference_calls")
            with contextlib.closing(
                snapshot.iter_inference_calls_by_ids(org_id, referenced_ids)
            ) as calls:
                referenced.extend(calls)
            referenced.seal()
            return DerivedBundle(
                org_id=org_id,
                policy=policy,
                scope=scope,
                as_of=as_of,
                quarantine_revision=quarantine_revision,
                mirror_revisions=mirror_revisions,
                attributed_completions=cast(
                    Sequence[AttributedCompletion], selected_attributed
                ),
                rollouts=cast(Sequence[Rollout], selected_rollouts),
                inference_calls=cast(Sequence[InferenceCall], referenced),
                inference_call_identities=identity_evidence,
                repository_identities=repository_identities,
                repository_renames=repository_renames,
                skipped=dict(sorted(skipped.items())),
                excluded=dict(sorted(excluded.items())),
                fragmented=dict(sorted(rollout_result.fragmented.items())),
            )


def _stage_attributed_completions(
    result: AttributedCompletionResult,
    by_id: Mapping[str, object],
    scope: DerivationScope,
    rows: StagedRecords[object],
    skipped: Counter[str],
    excluded: Counter[str],
) -> set[str]:
    for counts, prefix in (
        (result.skipped, "attributed_completion"),
        (result.abandonment.skipped, "attributed_completion.abandonment"),
        (result.abandonment_skipped, "attributed_completion"),
    ):
        skipped.update({f"{prefix}.{key}": value for key, value in counts.items()})
    referenced_ids: set[str] = set()
    for row in result.rows:
        completion = by_id.get(row.inference_call_id)
        if completion is None:
            skipped["attributed_completion.inference_call_not_found"] += 1
            continue
        if scope.users is not None and completion.user_id not in scope.users:
            excluded["attributed_completion_user_scope"] += 1
            continue
        if not _in_time_scope(scope, inference_observed_at(completion)):
            excluded["attributed_completion_time_scope"] += 1
            continue
        rows.append(row)
        referenced_ids.add(row.inference_call_id)
    rows.seal()
    return referenced_ids


def _select_rollout(
    rollout: Rollout,
    by_id: Mapping[str, object],
    scope: DerivationScope,
    skipped: Counter[str],
    excluded: Counter[str],
) -> bool:
    completions = [
        by_id.get(turn.inference_call_id)
        for segment in rollout.segments
        for turn in segment
    ]
    if any(completion is None for completion in completions):
        skipped["rollout.inference_call_not_found"] += 1
        return False
    if scope.users is not None:
        allowed = [completion.user_id in scope.users for completion in completions]
        if not all(allowed):
            reason = "mixed_user_rollout" if any(allowed) else "rollout_user_scope"
            excluded[reason] += 1
            return False
    if (scope.since is not None or scope.until is not None) and not any(
        _in_time_scope(scope, inference_observed_at(completion))
        for completion in completions
    ):
        excluded["rollout_time_scope"] += 1
        return False
    return True


def _in_time_scope(scope: DerivationScope, occurred_at: datetime) -> bool:
    if scope.since is not None and occurred_at < scope.since:
        return False
    return scope.until is None or occurred_at < scope.until


def _write_jsonl_member(
    path: Path,
    rows: Iterable[object],
    *,
    limits: BundleLimits,
    replay_budget: list[int],
) -> tuple[int, int, str]:
    """Stream canonical BundleRecord JSONL lines directly to a 0600 file."""
    _record_storage._write_private(path, b"")
    digest = hashlib.sha256()
    row_count = 0
    byte_count = 0
    with path.open("wb") as handle:
        for row in rows:
            line = encode_bundle_record(row)
            size = len(line)
            if size > limits.max_record_bytes:
                raise BundleCapacityError("bundle record exceeds byte budget")
            replay_budget[0] -= len(_record_storage.packed_record(line))
            if replay_budget[0] < 0:
                raise BundleCapacityError("offline bundle staging exceeds byte budget")
            handle.write(line)
            digest.update(line)
            byte_count += size
            row_count += 1
            del line
        handle.flush()
        os.fsync(handle.fileno())
    return row_count, byte_count, digest.hexdigest()


def write_derived_bundle(
    bundle: DerivedBundle, destination: Path, *, limits: BundleLimits | None = None
) -> Path:
    """Write a private bundle atomically without replacing a destination."""
    write_bundle_with_digests(bundle, destination, limits=limits)
    return destination


def write_bundle_with_digests(
    bundle: DerivedBundle, destination: Path, *, limits: BundleLimits | None = None
) -> dict[str, str]:
    """Publish once and return the SHA-256 digests computed during the write."""
    if destination.exists():
        raise FileExistsError(
            f"derived bundle destination already exists: {destination}"
        )
    parent = destination.parent
    if not parent.is_dir():
        raise FileNotFoundError(f"derived bundle parent does not exist: {parent}")

    limits = limits or BundleLimits()
    validate_derived_bundle(bundle)
    populations: dict[str, Iterable[object]] = {
        "attributed_completions": bundle.attributed_completions,
        "rollouts": bundle.rollouts,
        "inference_calls": bundle.inference_calls,
        "repository_identities": tuple(
            sorted(bundle.repository_identities, key=_repository_evidence_sort_key)
        ),
        "repository_renames": tuple(
            sorted(
                bundle.repository_renames,
                key=lambda row: (row.captured_at.astimezone(UTC), row.rename_id),
            )
        ),
        "inference_call_identities": tuple(
            sorted(
                bundle.inference_call_identities,
                key=lambda item: (
                    item.observed_at.astimezone(UTC),
                    item.inference_call_id,
                ),
            )
        ),
    }
    # The sibling directory becomes the destination. Budget the independent
    # reader's private snapshot instead of charging final bytes as scratch.
    replay_budget = [limits.max_staging_bytes]
    with tempfile.TemporaryDirectory(
        prefix=f".{destination.name}.", dir=parent
    ) as tmp_name:
        temporary = Path(tmp_name)
        os.chmod(temporary, 0o700)
        file_meta: dict[str, tuple[int, int, str]] = {}
        for name, values in populations.items():
            file_meta[name] = _write_jsonl_member(
                temporary / _ARTIFACT_FILES[name],
                values,
                limits=limits,
                replay_budget=replay_budget,
            )
        manifest = BundleManifest(
            bundle_schema_version=_BUNDLE_SCHEMA_VERSION,
            record_encoding=_RECORD_ENCODING,
            identity_population=_IDENTITY_POPULATION,
            repository_population="scoped-repository-witnesses-v1",
            org_id=bundle.org_id,
            scope=_bundle_scope(bundle.scope),
            policy=_bundle_policy(bundle.policy),
            policy_digest=bundle.policy.digest,
            implementation_versions=_implementation_versions(),
            quarantine_revision=bundle.quarantine_revision,
            as_of=bundle.as_of,
            mirror_revisions=bundle.mirror_revisions,
            counts=BundleArtifactCounts(
                **{name: file_meta[name][0] for name in _ARTIFACT_FILES}
            ),
            skipped=bundle.skipped,
            excluded=bundle.excluded,
            files=BundleFiles(
                **{
                    name: cls(_ARTIFACT_FILES[name], *file_meta[name])
                    for name, cls in _FILE_METADATA_CLASSES.items()
                }
            ),
            fragmented=bundle.fragmented,
        )
        manifest_bytes = canonical_json_bytes(manifest, extended=False) + b"\n"
        if len(manifest_bytes) > min(limits.max_record_bytes, 8 * 1024 * 1024):
            raise BundleCapacityError("bundle manifest exceeds byte budget")
        if len(manifest_bytes) > replay_budget[0]:
            raise BundleCapacityError("offline bundle staging exceeds byte budget")
        _record_storage._write_private(temporary / "manifest.json", manifest_bytes)
        _fsync_directory(temporary)
        if destination.exists():
            raise FileExistsError(
                f"derived bundle destination already exists: {destination}"
            )
        temporary.rename(destination)
        _fsync_directory(destination.parent)
    return {
        "manifest.json": hashlib.sha256(manifest_bytes).hexdigest(),
        **{path: file_meta[key][2] for key, path in _ARTIFACT_FILES.items()},
    }


def read_derived_bundle(
    source: Path, *, limits: BundleLimits | None = None
) -> DerivedBundle:
    """Explicitly materialize a validated small bundle, within its byte budget."""
    limits = limits or BundleLimits()
    with open_derived_bundle(source, limits=limits) as bundle:
        return _materialize_bundle(bundle, limits)


def _materialize_bundle(bundle: DerivedBundle, limits: BundleLimits) -> DerivedBundle:
    size = sum(
        getattr(bundle, name).encoded_bytes
        for name in ("attributed_completions", "rollouts", "inference_calls")
    )
    if size > limits.max_materialized_bytes:
        raise BundleCapacityError(
            "bundle materialization exceeds byte budget; use "
            "open_derived_bundle or build_derived_bundle_context"
        )
    return replace(
        bundle,
        attributed_completions=tuple(bundle.attributed_completions),
        rollouts=tuple(bundle.rollouts),
        inference_calls=tuple(bundle.inference_calls),
    )


@contextmanager
def open_derived_bundle(
    source: Path,
    *,
    limits: BundleLimits | None = None,
    temporary_parent: Path | None = None,
) -> Iterator[DerivedBundle]:
    """Yield validated staged records from a private immutable snapshot."""
    with BundleRecordStore(limits=limits, temporary_parent=temporary_parent) as stage:
        yield _read_derived_bundle(source, stage)


def _read_derived_bundle(source: Path, stage: BundleRecordStore) -> DerivedBundle:
    manifest_path = source / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise BundleValidationError("manifest.json is missing or not a regular file")
    try:
        with manifest_path.open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            if size > min(stage.limits.max_record_bytes, 8 * 1024 * 1024):
                raise BundleCapacityError("bundle manifest exceeds byte budget")
            data = handle.read(size + 1)
        if len(data) != size:
            raise BundleValidationError("bundle manifest changed while reading")
        stage._reserve(len(data))
        raw = parse_strict_json(data.decode("utf-8"), "manifest.json")
    except (OSError, UnicodeError) as exc:
        raise BundleValidationError(f"manifest.json is invalid: {exc}") from exc
    if not isinstance(raw, dict):
        raise BundleValidationError("manifest.json must contain an object")
    version = raw.get("bundle_schema_version")
    if type(version) is not int or version != _BUNDLE_SCHEMA_VERSION:
        raise BundleValidationError(
            f"unsupported bundle_schema_version {version!r}; recompute the bundle from Facts"
        )
    try:
        manifest = _MANIFEST_ADAPTER.validate_json(data, strict=True, extra="forbid")
    except (ValidationError, ValueError) as exc:
        raise BundleValidationError(f"manifest.json is invalid: {exc}") from exc
    if manifest.org_id != raw.get("org_id"):
        raise BundleValidationError("org_id must already be canonical")
    policy = _derivation_policy_from_manifest(manifest.policy)
    if manifest.policy_digest != policy.digest:
        raise BundleValidationError("policy_digest does not match the resolved policy")
    try:
        scope = DerivationScope(
            since=manifest.scope.since,
            until=manifest.scope.until,
            users=(
                tuple(manifest.scope.users)
                if manifest.scope.users is not None
                else None
            ),
        )
    except ValueError as exc:
        raise BundleValidationError(f"scope is invalid: {exc}") from exc
    if manifest.scope.users is not None and list(scope.users) != manifest.scope.users:
        raise BundleValidationError("scope.users must be normalized, sorted and unique")

    decoded: dict[str, StagedRecords[object]] = {}
    for name, expected_path in _ARTIFACT_FILES.items():
        meta = getattr(manifest.files, name)
        if (
            name in {"inference_calls", "inference_call_identities"}
            and meta.rows > _IDENTITY_LIMIT
        ):
            raise BundleValidationError("identity population exceeds row limit")
        if (
            name in {"repository_identities", "repository_renames"}
            and meta.rows > _REPOSITORY_ROW_LIMIT
        ):
            raise BundleValidationError("repository population exceeds row limit")
        decoded[name] = stage.records(name).capture_jsonl(source / expected_path, meta)

    expected_counts = BundleArtifactCounts(
        **{name: len(decoded[name]) for name in _ARTIFACT_FILES}
    )
    if manifest.counts != expected_counts:
        raise BundleValidationError("manifest counts do not match artifact rows")
    bundle = DerivedBundle(
        org_id=manifest.org_id,
        policy=policy,
        scope=scope,
        as_of=manifest.as_of,
        quarantine_revision=manifest.quarantine_revision,
        mirror_revisions={
            key: dict(sorted(nested.items()))
            for key, nested in sorted(manifest.mirror_revisions.items())
        },
        attributed_completions=cast(
            Sequence[AttributedCompletion], decoded["attributed_completions"]
        ),
        rollouts=cast(Sequence[Rollout], decoded["rollouts"]),
        inference_calls=cast(Sequence[InferenceCall], decoded["inference_calls"]),
        inference_call_identities=cast(
            tuple[InferenceCallIdentity, ...],
            tuple(decoded["inference_call_identities"]),
        ),
        repository_identities=cast(
            tuple[RepositoryIdentityEvidence, ...],
            tuple(decoded["repository_identities"]),
        ),
        repository_renames=cast(
            tuple[RepositoryRename, ...], tuple(decoded["repository_renames"])
        ),
        skipped=dict(sorted(manifest.skipped.items())),
        excluded=dict(sorted(manifest.excluded.items())),
        fragmented=dict(sorted(manifest.fragmented.items())),
    )
    _validate_consistency(bundle, decoded=True)
    return bundle


# The v4 recursive protocol adapter accepted 255 values along a path.
# The outer dict of raw/arguments is a typed container, outside that union.
_PROTOCOL_DEPTH = 255


def _protocol_depth(annotation: object) -> int | None:
    if annotation is Any:
        return _PROTOCOL_DEPTH
    if Any in get_args(annotation):
        return _PROTOCOL_DEPTH + 1
    if get_origin(annotation) in (Union, UnionType):
        depths = map(_protocol_depth, get_args(annotation))
        return max((depth for depth in depths if depth is not None), default=None)
    return None


def _check_protocol(value: object, remaining: int) -> None:
    """Check opaque JSON in place, bounding recursion even for cyclic Python inputs."""
    if remaining <= 0:
        raise BundleValidationError(
            "canonical protocol value is cyclic or too deeply nested"
        )
    if value is None or type(value) in (str, bool, float):
        return
    if type(value) is int:
        # Match the interpreter's decimal conversion limit without formatting normal ints.
        if value.bit_length() > sys.int_info.str_digits_check_threshold:
            try:
                str(value)
            except ValueError as exc:
                raise BundleValidationError(
                    "canonical protocol integer exceeds digit limit"
                ) from exc
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise BundleValidationError(
                    "canonical record object keys must be strings"
                )
            _check_protocol(item, remaining - 1)
        return
    if isinstance(value, list):
        for item in value:
            _check_protocol(item, remaining - 1)
        return
    raise BundleValidationError(
        f"unsupported canonical value type {type(value).__name__}"
    )


def _canonical_tree(value: object, *, for_validation: bool = False) -> object:
    """Project typed fields, sharing opaque trees with the encoder and validator."""
    if value is None or type(value) in (str, int, float, bool):
        return value
    if isinstance(value, BaseModel):
        result = {}
        for name, info in type(value).model_fields.items():
            item = getattr(value, name)
            if (depth := _protocol_depth(info.annotation)) is not None:
                # _check_wire_fields checks these once for both validation paths.
                if not for_validation:
                    _check_protocol(item, depth)
                result[name] = item
            else:
                result[name] = _canonical_tree(item, for_validation=for_validation)
        return result
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            raise BundleValidationError("canonical timestamp must be timezone-aware")
        return value.astimezone(UTC).isoformat()
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {
            item.name: _canonical_tree(
                getattr(value, item.name), for_validation=for_validation
            )
            for item in fields(value)
        }
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise BundleValidationError("canonical record object keys must be strings")
        return {
            key: _canonical_tree(item, for_validation=for_validation)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [_canonical_tree(item, for_validation=for_validation) for item in value]
    raise BundleValidationError(
        f"unsupported canonical value type {type(value).__name__}"
    )


def canonical_json_bytes(value: object, *, extended: bool = True) -> bytes:
    """Serialize a canonical value to deterministic sorted ASCII JSON bytes."""
    try:
        return json.dumps(
            _canonical_tree(value),
            ensure_ascii=True,
            allow_nan=extended,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("ascii")
    except (TypeError, ValueError) as exc:
        if isinstance(exc, BundleValidationError):
            raise
        raise BundleValidationError(
            f"canonical value is not serializable: {exc}"
        ) from exc


def encode_bundle_record(row: object) -> bytes:
    """Encode one canonical record into its strict outer BundleRecord JSONL line."""
    inner = canonical_json_bytes(row, extended=True).decode("ascii")
    return _RECORD_ENVELOPE_ADAPTER.dump_json(BundleRecord(inner)) + b"\n"


def _encode_private_record(row: object) -> bytes:
    # Private execution staging preserves source key order and surrogate pairs.
    return (
        json.dumps(
            _canonical_tree(row),
            ensure_ascii=False,
            allow_nan=True,
            separators=(",", ":"),
        ).encode("utf-8", "surrogatepass")
        + b"\n"
    )


def _canonical_digest(value: object) -> bytes:
    return hashlib.sha256(canonical_json_bytes(value, extended=True)).digest()


def parse_strict_json(text: str, name: str, *, extended: bool = False) -> object:
    """Parse JSON rejecting duplicate keys, trailing data, and optional non-finite tokens."""

    def reject_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
        out: dict[str, object] = {}
        for key, value in pairs:
            if key in out:
                raise BundleValidationError(
                    f"{name} contains duplicate object key {key!r}"
                )
            out[key] = value
        return out

    def handle_constant(token: str) -> float:
        if not extended:
            raise BundleValidationError(
                f"{name} contains non-finite numeric token {token}"
            )
        return _EXTENDED_CONSTANTS[token]

    try:
        return json.loads(
            text, object_pairs_hook=reject_duplicates, parse_constant=handle_constant
        )
    except (ValueError, TypeError, RecursionError) as exc:
        if isinstance(exc, BundleValidationError):
            raise
        raise BundleValidationError(f"{name} is invalid JSON: {exc}") from exc


def _decode_envelope(data: bytes, name: str) -> dict[str, object]:
    try:
        parse_strict_json(data.decode("utf-8"), name)
        envelope = _RECORD_ENVELOPE_ADAPTER.validate_json(
            data, strict=True, extra="forbid"
        )
    except (UnicodeError, ValidationError) as exc:
        raise BundleValidationError(f"{name} envelope is invalid: {exc}") from exc
    record = parse_strict_json(
        envelope.record_json, f"{name} record_json", extended=True
    )
    if not isinstance(record, dict):
        raise BundleValidationError(f"{name} record_json must contain an object")
    return record


def _check_artifact_fields(row: object) -> None:
    if isinstance(row, InferenceCallIdentity):
        if tuple(sorted(set(row.tool_call_ids))) != row.tool_call_ids:
            raise ValueError("tool call IDs must be sorted and distinct")
    elif isinstance(row, AttributedCompletion):
        _ARTIFACT_KEYS.validate_python(
            (row.org_id, row.session_id, row.inference_call_id)
        )
        for retention in row.edit_retentions:
            if not 0.0 <= retention.edit_retention_score <= 1.0:
                raise ValueError("edit retention score is outside its bounds")
            ids = retention.observation_ids
            if not ids or tuple(sorted(set(ids))) != ids:
                raise ValueError(
                    "edit retention requires sorted, distinct observation IDs"
                )
        if row.abandonment is None:
            _ATTRIBUTION_FIELDS.validate_python(
                (row.repo, row.commit_sha, row.file_path, row.similarity_score)
            )
        else:
            ab = row.abandonment
            if not 1 <= ab.explicit_accepted_decisions <= ab.accepted_decisions or (
                ab.last_decision_at is not None and ab.as_of < ab.last_decision_at
            ):
                raise ValueError("abandonment is invalid")
    elif isinstance(row, Rollout):
        _ARTIFACT_KEYS.validate_python((row.org_id, row.session_id))
        for segment in row.segments:
            for turn in segment:
                _ARTIFACT_KEYS.validate_python((turn.inference_call_id,))


_T = TypeVar("_T")


def _check_wire_fields(raw: object, parsed: object, name: str) -> None:
    """Require even defaulted fields and reject implicit normalization by Fact validators."""
    if isinstance(parsed, BaseModel) or is_dataclass(parsed):
        names = (
            type(parsed).model_fields
            if isinstance(parsed, BaseModel)
            else {f.name for f in fields(parsed)}
        )
        if not isinstance(raw, dict) or raw.keys() != set(names):
            label = "CI outcome" if isinstance(parsed, CIOutcome) else name
            raise BundleValidationError(
                f"{label} fields do not match the bundle schema"
            )
        for key in names:
            if isinstance(parsed, BaseModel):
                annotation = type(parsed).model_fields[key].annotation
                if (depth := _protocol_depth(annotation)) is not None:
                    _check_protocol(raw[key], depth)
                    continue
            _check_wire_fields(raw[key], getattr(parsed, key), f"{name}.{key}")
        return
    if isinstance(parsed, list | tuple):
        if not isinstance(raw, list) or len(raw) != len(parsed):
            raise BundleValidationError(f"{name} must be an array")
        for source, item in zip(raw, parsed, strict=True):
            _check_wire_fields(source, item, name)
        return
    if isinstance(parsed, datetime):
        raw = _strict_rfc3339(raw)
    if isinstance(parsed, Enum):
        parsed = parsed.value
    if type(parsed) is float and type(raw) is int and raw == parsed:
        return
    if raw is not parsed and (type(raw) is not type(parsed) or raw != parsed):
        raise BundleValidationError(f"{name} was coerced or normalized")


def _parse_record(adapter: TypeAdapter[_T], raw: object, name: str) -> _T:
    try:
        row = adapter.validate_python(raw, extra="forbid")
        _check_wire_fields(raw, row, name)
        _check_artifact_fields(row)
        return row
    except (TypeError, ValueError) as exc:
        raise BundleValidationError(f"canonical {name} is invalid: {exc}") from exc


def _check_record(row: object, adapter: TypeAdapter[_T], name: str) -> None:
    _parse_record(adapter, _canonical_tree(row, for_validation=True), name)


def _bundle_scope(scope: DerivationScope) -> BundleScope:
    return BundleScope(
        since=scope.since,
        until=scope.until,
        users=list(scope.users) if scope.users is not None else None,
    )


def _project_fields(source: object, target_cls: type[_T]) -> _T:
    return target_cls(
        **{item.name: getattr(source, item.name) for item in fields(target_cls)}
    )


_FILE_METADATA_CLASSES: dict[str, type[BundleFileMetadata]] = {
    "attributed_completions": BundleAttributedCompletionsFile,
    "rollouts": BundleRolloutsFile,
    "inference_calls": BundleInferenceCallsFile,
    "inference_call_identities": BundleInferenceCallIdentitiesFile,
    "repository_identities": BundleRepositoryIdentitiesFile,
    "repository_renames": BundleRepositoryRenamesFile,
}


def _bundle_policy(policy: DerivationPolicy) -> BundlePolicy:
    attr = policy.attribution
    return BundlePolicy(
        schema_version=2,
        attribution=BundleAttributionPolicy(
            post_push_grace_period_minutes=attr.post_push_grace_period_minutes,
            max_commits_per_push=attr.max_commits_per_push,
            extensions=attr.extensions,
            exclude_patterns=attr.exclude_patterns,
            scorer_version=attr.scorer_version,
            session_commit_observation=_project_fields(
                attr.session_commit_observation, BundleSimilarityPolicy
            ),
            token_similarity=_project_fields(
                attr.token_similarity, BundleSimilarityPolicy
            ),
        ),
        split=BundleSplitPolicy(eval_fraction=policy.eval_fraction),
    )


def _derivation_policy_from_manifest(policy: BundlePolicy) -> DerivationPolicy:
    attr = policy.attribution
    if attr.scorer_version != AttributionPolicy().scorer_version:
        raise BundleValidationError("unsupported Attribution scorer_version")
    try:
        return DerivationPolicy(
            schema_version=policy.schema_version,
            attribution=AttributionPolicy(
                post_push_grace_period_minutes=attr.post_push_grace_period_minutes,
                max_commits_per_push=attr.max_commits_per_push,
                extensions=attr.extensions,
                exclude_patterns=attr.exclude_patterns,
                scorer_version=attr.scorer_version,
                session_commit_observation=_project_fields(
                    attr.session_commit_observation, SimilarityPolicy
                ),
                token_similarity=_project_fields(
                    attr.token_similarity, SimilarityPolicy
                ),
            ),
            eval_fraction=policy.split.eval_fraction,
        )
    except (TypeError, ValueError) as exc:
        raise BundleValidationError(f"policy is invalid: {exc}") from exc


def _implementation_versions() -> BundleImplementationVersions:
    return BundleImplementationVersions(
        abandonment=AbandonmentPolicy().policy_version,
        attribution=AttributionPolicy().policy_version,
        attributed_completion=ATTRIBUTED_COMPLETION_IMPLEMENTATION_VERSION,
        edit_retention=RETENTION_SCORER_VERSION,
        rollout=ROLLOUT_IMPLEMENTATION_VERSION,
        repository_identity=REPOSITORY_IDENTITY_POLICY_VERSION,
    )


def _mirror_revision_key(key: object) -> str:
    return json.dumps(repository_sort_key(key), separators=(",", ":"))


def _repository_evidence_sort_key(
    row: RepositoryIdentityEvidence,
) -> tuple[datetime, str, str, str]:
    return (
        row.captured_at.astimezone(UTC),
        row.source_table,
        row.source_fact_id,
        row.role,
    )


def _bundle_repository_context(
    bundle: DerivedBundle, *, decoded: bool
) -> RepositoryContext:
    seen_sources: set[tuple[str, str, str]] = set()
    seen_renames: set[str] = set()
    for population, expected_type, adapter, label in (
        (
            bundle.repository_identities,
            RepositoryIdentityEvidence,
            _REPOSITORY_EVIDENCE_ADAPTER,
            "repository evidence",
        ),
        (
            bundle.repository_renames,
            RepositoryRename,
            _REPOSITORY_RENAME_ADAPTER,
            "RepositoryRename",
        ),
    ):
        if not isinstance(population, tuple):
            raise BundleValidationError(
                "repository population must be an explicit tuple"
            )
        if len(population) > _REPOSITORY_ROW_LIMIT:
            raise BundleValidationError("repository population exceeds row limit")
        for item in population:
            if not isinstance(item, expected_type):
                raise BundleValidationError(
                    "repository population requires canonical records"
                )
            if (
                item.org_id != bundle.org_id
                or bundle.as_of is None
                or item.captured_at.astimezone(UTC) > bundle.as_of.astimezone(UTC)
            ):
                raise BundleValidationError(
                    "repository population organization or capture boundary disagrees"
                )
            if not decoded:
                _check_record(item, adapter, label)
            if isinstance(item, RepositoryIdentityEvidence):
                source = (item.source_table, item.source_fact_id, item.role)
                if source in seen_sources:
                    raise BundleValidationError("duplicate repository source role")
                seen_sources.add(source)
            else:
                if item.rename_id in seen_renames:
                    raise BundleValidationError("duplicate repository rename")
                seen_renames.add(item.rename_id)
    try:
        return resolve_repository_rows(
            bundle.repository_identities,
            bundle.repository_renames,
            bundle.org_id,
            as_of=bundle.as_of or datetime.min.replace(tzinfo=UTC),
        )
    except (TypeError, ValueError) as exc:
        raise BundleValidationError("repository population is invalid") from exc


@dataclass
class _BundleConsistencyState:
    """Tracks cross-artifact identity and Fact agreement during bundle validation."""

    bundle: DerivedBundle
    context: RepositoryContext
    revision: int
    decoded: bool
    identities: dict[str, InferenceCallIdentity]
    identities_by_session: dict[str, list[InferenceCallIdentity]]
    calls: dict[str, int]
    call_content_bytes: dict[str, int]
    facts: dict[tuple[type, str], bytes] = field(default_factory=dict)
    carried_outcomes: dict[str, CIOutcome] = field(default_factory=dict)
    attempts_by_commit: dict[CommitKey, dict[str, bool]] = field(default_factory=dict)
    artifacts: dict[tuple[object, ...], bytes] = field(default_factory=dict)
    retention_claims: dict[str, bytes | None] = field(default_factory=dict)
    all_decisions: dict[str, DeveloperDecision] = field(default_factory=dict)
    referenced: set[str] = field(default_factory=set)

    def remember(self, fact: BaseModel, field_name: str, identity: str) -> None:
        key = (type(fact), getattr(fact, field_name))
        payload = _canonical_digest(fact)
        if key in self.facts and self.facts[key] != payload:
            raise BundleValidationError(
                f"{identity}: conflicting {field_name} {key[1]!r}"
            )
        self.facts[key] = payload

    def check_common_artifact(
        self,
        row: AttributedCompletion | Rollout,
        *,
        attributed: bool,
        identity: str,
        row_key: tuple[object, ...],
    ) -> None:
        if not self.decoded:
            _check_record(
                row, _ATTRIBUTED_ADAPTER if attributed else _ROLLOUT_ADAPTER, identity
            )
        if row.org_id != self.bundle.org_id:
            raise BundleValidationError(f"{identity}: org_id does not match manifest")
        if row.split != split_of(row.session_id, self.bundle.policy.eval_fraction):
            raise BundleValidationError(f"{identity}: split does not match policy")
        expected_version = (
            ATTRIBUTED_COMPLETION_IMPLEMENTATION_VERSION
            if attributed
            else ROLLOUT_IMPLEMENTATION_VERSION
        )
        if row.provenance != Provenance(
            expected_version, self.revision, self.bundle.policy.digest
        ):
            raise BundleValidationError(
                f"{identity}: provenance does not match manifest"
            )
        payload = _canonical_digest(row)
        if row_key in self.artifacts and self.artifacts[row_key] != payload:
            raise BundleValidationError(f"{identity}: conflicting artifact identity")
        self.artifacts[row_key] = payload

    def check_carried_facts(
        self,
        row: AttributedCompletion | Rollout,
        *,
        attributed: bool,
        identity: str,
        call_ids: Sequence[str],
        decisions: Sequence[DeveloperDecision],
        outcomes: Sequence[CIOutcome],
        commits: set[CommitKey],
    ) -> None:
        for call_id in call_ids:
            call = self.identities.get(call_id) if call_id in self.calls else None
            if call is None:
                raise BundleValidationError(
                    f"{identity}: inference call {call_id!r} is absent"
                )
            if (call.org_id, call.session_id) != (row.org_id, row.session_id):
                raise BundleValidationError(
                    f"{identity}: Inference call {call_id!r} org_id or session_id does not match artifact"
                )
            if attributed and not _in_time_scope(
                self.bundle.scope, call.observed_at.astimezone(UTC)
            ):
                raise BundleValidationError(f"{identity}: call outside time scope")
            self.referenced.add(call_id)
        for decision in decisions:
            if (decision.org_id, decision.session_id) != (row.org_id, row.session_id):
                raise BundleValidationError(
                    f"{identity}: Developer decision {decision.decision_id!r} org_id or session_id does not match artifact"
                )
            if self.bundle.as_of is None or decision.captured_at.astimezone(
                UTC
            ) > self.bundle.as_of.astimezone(UTC):
                raise BundleValidationError(
                    f"{identity}: Decision captured_at exceeds as_of"
                )
            self.remember(decision, "decision_id", identity)
            self.all_decisions[decision.decision_id] = decision.model_copy(
                update={"raw": {}}
            )
        disputed = set(row.disputed_ci_outcome_ids)
        if tuple(
            sorted(disputed)
        ) != row.disputed_ci_outcome_ids or not disputed.issubset(
            outcome.outcome_id for outcome in outcomes
        ):
            raise BundleValidationError(f"{identity}: invalid disputed CI outcome IDs")
        attempts: dict[CommitKey, dict[str, bool]] = {key: {} for key in commits}
        for outcome in outcomes:
            repo_key = self.context.resolve_fact(outcome).key
            if (
                outcome.org_id != row.org_id
                or repo_key is None
                or CommitKey(repo_key, outcome.commit_sha) not in commits
            ):
                raise BundleValidationError(
                    f"{identity}: CI outcome {outcome.outcome_id!r} org_id or repository-qualified commit does not match artifact"
                )
            self.remember(outcome, "outcome_id", identity)
            self.carried_outcomes[outcome.outcome_id] = outcome.model_copy(
                update={"raw": {}}
            )
            key = CommitKey(repo_key, outcome.commit_sha)
            if outcome.outcome_id in attempts[key]:
                raise BundleValidationError(f"{identity}: duplicate CI attempt")
            attempts[key][outcome.outcome_id] = outcome.outcome_id in disputed
        for key, ids in attempts.items():
            if self.attempts_by_commit.setdefault(key, ids) != ids:
                raise BundleValidationError(
                    f"{identity}: inconsistent CI attempts for commit {key.commit_sha}"
                )
        for observation in row.session_commit_observations:
            if self.bundle.as_of is None:
                raise BundleValidationError(
                    f"{identity}: Session observation requires non-null as_of"
                )
            obs_key = self.context.resolve_fact(observation).key
            if (
                (observation.org_id, observation.session_id)
                != (row.org_id, row.session_id)
                or obs_key is None
                or CommitKey(obs_key, observation.commit_sha) not in commits
            ):
                raise BundleValidationError(
                    f"{identity}: Session observation {observation.observation_id!r} org_id, session_id or repository-qualified commit does not match artifact"
                )
            if observation.captured_at.astimezone(UTC) > self.bundle.as_of.astimezone(
                UTC
            ):
                raise BundleValidationError(
                    f"{identity}: Session observation {observation.observation_id!r} captured_at exceeds as_of"
                )
            self.remember(observation, "observation_id", identity)

    def validate_attributed_completions(self) -> None:
        for row in self.bundle.attributed_completions:
            identity = f"Attributed completion {row.inference_call_id!r} {row.repo!r}/{row.commit_sha!r}/{row.file_path!r}"
            row_key = (
                "attributed",
                row.org_id,
                row.session_id,
                row.inference_call_id,
                row.repository_identity,
                row.repo,
                row.commit_sha,
                row.file_path,
            )
            self.check_common_artifact(
                row, attributed=True, identity=identity, row_key=row_key
            )
            claims = {
                item.decision_id: _canonical_digest(item)
                for item in row.edit_retentions
            }
            if len(claims) != len(row.edit_retentions):
                raise BundleValidationError(
                    f"{identity}: duplicate edit retention decision_id"
                )
            for decision in row.decisions:
                key = decision.decision_id
                claim = claims.get(key)
                if self.retention_claims.setdefault(key, claim) != claim:
                    raise BundleValidationError(
                        f"{identity}: conflicting edit retention for decision_id {key!r}"
                    )
            commits: set[CommitKey] = set()
            if row.abandonment is None:
                commit = self.context.commit_key(
                    row.org_id,
                    row.repo,
                    row.commit_sha,
                    repository_identity=row.repository_identity,
                )
                if commit is None:
                    raise BundleValidationError(
                        f"{identity}: repository identity is unresolved"
                    )
                if row.repo != self.context.repo_for(commit.repository):
                    raise BundleValidationError(
                        f"{identity}: repository label does not match resolved evidence"
                    )
                source = self.context.resolve_source(
                    FactTable.PUSHES, row.source_push_id
                )
                if source.key is None or source.key != commit.repository:
                    raise BundleValidationError(
                        f"{identity}: source Push identity is absent or disagrees"
                    )
                commits.add(commit)
            elif row.abandonment.provenance != Provenance(
                AbandonmentPolicy().policy_version,
                self.revision,
                self.bundle.policy.digest,
            ):
                raise BundleValidationError(
                    f"{identity}: abandonment provenance does not match manifest"
                )
            self.check_carried_facts(
                row,
                attributed=True,
                identity=identity,
                call_ids=[row.inference_call_id],
                decisions=row.decisions,
                outcomes=row.ci_outcomes,
                commits=commits,
            )

    def validate_rollouts(self) -> None:
        for row in self.bundle.rollouts:
            identity = f"Rollout Session {row.session_id!r}"
            self.check_common_artifact(
                row,
                attributed=False,
                identity=identity,
                row_key=("rollout", row.org_id, row.session_id),
            )
            turns = [turn for segment in row.segments for turn in segment]
            commits: set[CommitKey] = set()
            for commit in row.commits:
                resolved = self.context.commit_key(
                    row.org_id,
                    commit.repo,
                    commit.commit_sha,
                    repository_identity=commit.repository_identity,
                )
                if resolved is None:
                    raise BundleValidationError(
                        f"{identity}: repository identity is unresolved"
                    )
                if commit.repo != self.context.repo_for(resolved.repository):
                    raise BundleValidationError(
                        f"{identity}: repository label does not match resolved evidence"
                    )
                commits.add(resolved)
            self.check_carried_facts(
                row,
                attributed=False,
                identity=identity,
                call_ids=[turn.inference_call_id for turn in turns],
                decisions=[d for turn in turns for d in turn.decisions],
                outcomes=row.terminal_outcomes,
                commits=commits,
            )

    def validate_cross_artifact_replay(self) -> None:
        ci_population = derive_ci_resolution_result(
            self.carried_outcomes.values(), repository_context=self.context
        )
        if ci_population.skipped.get("conflicting_run_identity"):
            raise BundleValidationError("bundle contains a conflicting CI run")
        if self.calls.keys() != self.referenced:
            raise BundleValidationError(
                f"bundle contains an unreferenced inference call: {sorted(self.calls.keys() - self.referenced)!r}"
            )
        attached = join_decisions_by_call_ref_result(
            self.identities.values(), self.all_decisions.values()
        ).decisions_by_completion
        attached_ids = {
            call_id: {d.decision_id for d in decs} for call_id, decs in attached.items()
        }
        attributed_decisions: dict[str, set[str]] = {}
        for row in self.bundle.attributed_completions:
            row_decision_ids = {d.decision_id for d in row.decisions}
            if len(row_decision_ids) != len(row.decisions) or not (
                row_decision_ids <= attached_ids.get(row.inference_call_id, set())
            ):
                raise BundleValidationError(
                    f"Attributed completion {row.inference_call_id!r}: Decision attachment does not match"
                )
            if (
                attributed_decisions.setdefault(row.inference_call_id, row_decision_ids)
                != row_decision_ids
            ):
                raise BundleValidationError(
                    f"Attributed completion {row.inference_call_id!r}: inconsistent Decision attachment across rows"
                )
        for rollout in self.bundle.rollouts:
            name = f"Rollout Session {rollout.session_id!r}"
            turns = [turn for segment in rollout.segments for turn in segment]
            turn_ids = [turn.inference_call_id for turn in turns]
            session_ids = {
                item.inference_call_id
                for item in self.identities_by_session.get(rollout.session_id, ())
            }
            if (
                not turn_ids
                or len(set(turn_ids)) != len(turn_ids)
                or set(turn_ids) != session_ids
            ):
                raise BundleValidationError(
                    f"{name}: incomplete or duplicate Session Turn coverage"
                )
            if not any(
                _in_time_scope(
                    self.bundle.scope, self.identities[cid].observed_at.astimezone(UTC)
                )
                for cid in turn_ids
            ):
                raise BundleValidationError(f"{name}: no Turn in time scope")
            for turn in turns:
                turn_decision_ids = {d.decision_id for d in turn.decisions}
                if len(turn_decision_ids) != len(turn.decisions) or not (
                    turn_decision_ids <= attached_ids.get(turn.inference_call_id, set())
                ):
                    raise BundleValidationError(
                        f"{name}: Turn {turn.inference_call_id!r} Decision attachment does not match"
                    )
                attributed_for_call = attributed_decisions.get(turn.inference_call_id)
                if (
                    attributed_for_call
                    and turn_decision_ids
                    and attributed_for_call != turn_decision_ids
                ):
                    raise BundleValidationError(
                        f"{name}: Turn {turn.inference_call_id!r} Decision attachment disagrees with Attributed completion"
                    )
            decisions = list(
                {d.decision_id: d for turn in turns for d in turn.decisions}.values()
            )
            content_size = sum(self.call_content_bytes[cid] for cid in turn_ids)
            if content_size > INFERENCE_SESSION_BYTES_LIMIT:
                raise BundleCapacityError(
                    f"{name}: input/output content exceeds Session byte budget ({content_size} > {INFERENCE_SESSION_BYTES_LIMIT})"
                )
            session_calls = [
                self.bundle.inference_calls[self.calls[cid]].model_copy(
                    update={"raw": {}}
                )
                for cid in turn_ids
            ]
            segments, _, _ = project_session_turns(session_calls, decisions)
            if _canonical_digest(segments) != _canonical_digest(rollout.segments):
                raise BundleValidationError(
                    f"{name}: Turn projection or Decision attachment does not match captured calls"
                )
            del session_calls, segments, turns


def _validate_bundle_identities(
    bundle: DerivedBundle,
    *,
    decoded: bool,
) -> tuple[dict[str, InferenceCallIdentity], dict[str, list[InferenceCallIdentity]]]:
    if not isinstance(bundle.inference_call_identities, tuple):
        raise BundleValidationError("identity population must be an explicit tuple")
    if len(bundle.inference_call_identities) > _IDENTITY_LIMIT:
        raise BundleValidationError("identity population exceeds row limit")
    identities: dict[str, InferenceCallIdentity] = {}
    by_session: dict[str, list[InferenceCallIdentity]] = {}
    for witness in bundle.inference_call_identities:
        if not isinstance(witness, InferenceCallIdentity):
            raise BundleValidationError(
                "identity population requires canonical identity records"
            )
        if not decoded:
            _check_record(witness, _IDENTITY_ADAPTER, "Inference call identity")
        name = f"Inference call identity {witness.inference_call_id!r}"
        if witness.inference_call_id in identities:
            raise BundleValidationError(f"{name}: duplicate identity")
        if witness.org_id != bundle.org_id:
            raise BundleValidationError(f"{name}: org_id does not match manifest")
        if bundle.as_of is None or witness.captured_at.astimezone(
            UTC
        ) > bundle.as_of.astimezone(UTC):
            raise BundleValidationError(f"{name}: captured_at exceeds or lacks as_of")
        identities[witness.inference_call_id] = witness
        by_session.setdefault(witness.session_id, []).append(witness)
    return identities, by_session


def _validate_bundle_calls(
    bundle: DerivedBundle,
    identities: dict[str, InferenceCallIdentity],
    *,
    decoded: bool,
) -> tuple[dict[str, int], dict[str, int]]:
    calls: dict[str, int] = {}
    call_content_bytes: dict[str, int] = {}
    allowed_users = set(bundle.scope.users or ())
    for call_index, call in enumerate(bundle.inference_calls):
        identity = f"Inference call {call.inference_call_id!r}"
        if not decoded:
            _check_record(call, _INFERENCE_CALL_ADAPTER, "inference-call fact")
        if call.inference_call_id in calls:
            raise BundleValidationError(f"{identity}: duplicate inference-call ID")
        if call.org_id != bundle.org_id:
            raise BundleValidationError(f"{identity}: org_id does not match manifest")
        if bundle.scope.users is not None and call.user_id not in allowed_users:
            raise BundleValidationError(f"{identity}: call outside user scope")
        projected = inference_call_identity(call)
        witness = identities.get(call.inference_call_id)
        if (
            witness is None
            or replace(
                witness,
                observed_at=witness.observed_at.astimezone(UTC),
                captured_at=witness.captured_at.astimezone(UTC),
            )
            != projected
        ):
            raise BundleValidationError(
                f"{identity}: identity evidence is absent or disagrees"
            )
        calls[call.inference_call_id] = call_index
        call_content_bytes[call.inference_call_id] = len(
            canonical_json_bytes(call.input_messages)
        ) + len(canonical_json_bytes(call.output_messages))
    return calls, call_content_bytes


def validate_derived_bundle(bundle: DerivedBundle) -> RepositoryContext:
    """Reject inconsistent internal claims against declared complete identities."""
    context, _ = _validate_consistency(bundle, decoded=False)
    return context


def _validate_consistency(
    bundle: DerivedBundle, *, decoded: bool
) -> tuple[RepositoryContext, dict[str, int]]:
    """Freshly decoded records already passed their adapters during staging."""
    if bundle.as_of is not None and not isinstance(bundle.as_of, datetime):
        raise BundleValidationError("as_of must be an aware datetime or null")
    try:
        meta = _METADATA_ADAPTER.validate_python(
            {
                "org_id": bundle.org_id,
                "quarantine_revision": bundle.quarantine_revision,
                "as_of": bundle.as_of,
                "policy": _bundle_policy(bundle.policy),
                "scope": _bundle_scope(bundle.scope),
                "skipped": bundle.skipped,
                "excluded": bundle.excluded,
                "fragmented": bundle.fragmented,
                "mirror_revisions": bundle.mirror_revisions,
            },
            strict=True,
            extra="forbid",
        )
    except (ValidationError, AttributeError, TypeError, ValueError) as exc:
        raise BundleValidationError(f"bundle metadata is invalid: {exc}") from exc
    if meta.org_id != bundle.org_id:
        raise BundleValidationError("org_id must already be canonical")
    try:
        scope = DerivationScope(
            since=bundle.scope.since,
            until=bundle.scope.until,
            users=bundle.scope.users,
        )
    except ValueError as exc:
        raise BundleValidationError(f"scope is invalid: {exc}") from exc
    if bundle.scope.users is not None and scope.users != bundle.scope.users:
        raise BundleValidationError("scope.users must be normalized, sorted and unique")

    context = _bundle_repository_context(bundle, decoded=decoded)
    identities, identities_by_session = _validate_bundle_identities(
        bundle, decoded=decoded
    )
    calls, call_content_bytes = _validate_bundle_calls(
        bundle, identities, decoded=decoded
    )
    state = _BundleConsistencyState(
        bundle,
        context,
        meta.quarantine_revision,
        decoded,
        identities,
        identities_by_session,
        calls,
        call_content_bytes,
    )
    state.validate_attributed_completions()
    state.validate_rollouts()
    state.validate_cross_artifact_replay()
    return context, calls


_POLICY_ADAPTER = TypeAdapter(BundlePolicy)


def _policy_defaults(defaults: dict, overrides: dict) -> dict:
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(defaults.get(key), dict):
            _policy_defaults(defaults[key], value)
        else:
            defaults[key] = value
    return defaults


def load_derivation_policy(path: Path) -> DerivationPolicy:
    """Resolve partial TOML against the same closed policy as the manifest."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"cannot load derivation policy {path}: {exc}") from exc
    if type(data.get("schema_version")) is not int:
        raise ValueError("derivation policy requires schema_version = 2")
    try:
        policy = _POLICY_ADAPTER.validate_python(
            _policy_defaults(DerivationPolicy().to_dict(), data), extra="forbid"
        )
    except ValidationError as exc:
        for error in exc.errors():
            if error["type"] == "unexpected_keyword_argument":
                key = ".".join(map(str, error["loc"]))
                raise ValueError(f"unknown derivation policy field: {key}") from exc
            if error["type"] == "float_type" and error["loc"] == (
                "split",
                "eval_fraction",
            ):
                raise ValueError("eval_fraction must be a number") from exc
        raise
    return _derivation_policy_from_manifest(policy)
