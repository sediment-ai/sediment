# SPDX-License-Identifier: AGPL-3.0-or-later
"""Deterministic policy, scope, and bundle primitives for derivation runs."""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import tempfile
import tomllib
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, is_dataclass, replace
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Literal, TypeVar, cast, get_args

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    WithJsonSchema,
)
from sediment_core import (
    CIOutcome,
    CommitSha,
    DeveloperDecision,
    FactStore,
    FactTable,
    INFERENCE_SESSION_BYTES_LIMIT,
    InferenceCall,
    InferenceMessage,
    OrgId,
    REPOSITORY_IDENTITY_LIMIT,
    RepositoryIdentityEvidence,
    RepositoryRename,
    ToolCallPart,
    ToolCallResponsePart,
)
from sediment_core.models import ScalarIdentity
from sediment_core.store import InferenceCallIdentity
from sediment_derive import (
    AbandonmentPolicy,
    AttributionPolicy,
    MirrorManager,
    Provenance,
    Rollout,
    RolloutPolicy,
    SimilarityPolicy,
    Turn,
    derive_abandonment,
    derive_ci_resolution_result,
    derive_rollout_result,
    inference_fact_id,
    inference_observed_at,
    split_of,
)
from sediment_derive.attachment import join_decisions_by_call_id_result
from sediment_derive.inference_call import model_call_ids
from sediment_derive.repository_identity import (
    CommitKey,
    RepositoryContext,
    build_repository_context,
    repository_sort_key,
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
    AttributedCompletionAssemblyResult,
    assemble_attributed_completions_result,
)

_ARTIFACT_FILES = {
    "attributed_completions": "attributed_completions.jsonl",
    "rollouts": "rollouts.jsonl",
    "inference_calls": "inference_calls.jsonl",
    "inference_call_identities": "inference_call_identities.jsonl",
    "repository_identities": "repository_identities.jsonl",
    "repository_renames": "repository_renames.jsonl",
}
_BUNDLE_SCHEMA_VERSION = 4
_IDENTITY_POPULATION = "organization-through-as-of-v1"
_IDENTITY_LIMIT = 50_000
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


NonNegativeInt = Annotated[int, Field(ge=0)]
PositiveInt = Annotated[int, Field(gt=0)]
UnitFloat = Annotated[float, Field(ge=0.0, le=1.0)]
EvalFraction = Annotated[float, Field(ge=0.0, le=0.5)]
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
    """Integrity metadata for the complete repository projection population."""

    path: Literal["repository_identities.jsonl"]


@dataclass(frozen=True)
class BundleRepositoryRenamesFile(BundleFileMetadata):
    """Integrity metadata for the complete RepositoryRename population."""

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
    git_notes: BundleSimilarityPolicy
    jaccard: BundleSimilarityPolicy


@dataclass(frozen=True)
class BundleSplitPolicy:
    """The closed split policy serialized in a bundle manifest."""

    eval_fraction: EvalFraction


@dataclass(frozen=True)
class BundlePolicy:
    """Every resolved derivation policy value serialized in a manifest."""

    schema_version: Literal[1]
    attribution: BundleAttributionPolicy
    split: BundleSplitPolicy


@dataclass(frozen=True)
class BundleImplementationVersions:
    """Implementation versions required by this bundle reader."""

    abandonment: Literal[AbandonmentPolicy().policy_version]
    attribution: Literal[AttributionPolicy().policy_version]
    attributed_completion: Literal[ATTRIBUTED_COMPLETION_IMPLEMENTATION_VERSION]
    rollout: Literal[ROLLOUT_IMPLEMENTATION_VERSION]
    repository_identity: Literal["1"]


@dataclass(frozen=True)
class BundleManifest:
    """The deterministic top-level contract in ``manifest.json``."""

    bundle_schema_version: Literal[4]
    record_encoding: Literal["sediment-record-json-v1"]
    identity_population: Literal["organization-through-as-of-v1"]
    repository_population: Literal["organization-through-as-of-v1"]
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


type _ProtocolValue = (
    bool | int | float | str | list[_ProtocolValue] | dict[str, _ProtocolValue] | None
)
_PROTOCOL_DICT: TypeAdapter[dict[str, _ProtocolValue]] = TypeAdapter(
    dict[str, _ProtocolValue], config=ConfigDict(strict=True, allow_inf_nan=True)
)
_PROTOCOL_VALUE: TypeAdapter[_ProtocolValue] = TypeAdapter(
    _ProtocolValue, config=ConfigDict(strict=True, allow_inf_nan=True)
)
_SCALAR_IDENTITY: TypeAdapter[ScalarIdentity] = TypeAdapter(ScalarIdentity)
_COMMIT_SHA: TypeAdapter[CommitSha] = TypeAdapter(CommitSha)
_MANIFEST_ADAPTER: TypeAdapter[BundleManifest] = TypeAdapter(BundleManifest)
_METADATA_ADAPTER: TypeAdapter[_BundleMetadataContract] = TypeAdapter(
    _BundleMetadataContract
)
_RECORD_ENVELOPE_ADAPTER: TypeAdapter[BundleRecord] = TypeAdapter(BundleRecord)
_ATTRIBUTED_ADAPTER: TypeAdapter[AttributedCompletion] = TypeAdapter(
    AttributedCompletion
)
_ROLLOUT_ADAPTER: TypeAdapter[Rollout] = TypeAdapter(Rollout)
_TURN_ADAPTER: TypeAdapter[Turn] = TypeAdapter(Turn)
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

    schema_version: int = 1
    attribution: AttributionPolicy = field(default_factory=AttributionPolicy)
    eval_fraction: float = 0.1

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != 1:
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
        encoded = json.dumps(
            self.to_dict(),
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
        return hashlib.sha256(encoded).hexdigest()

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
                return _strict_load(adapter, raw, label)

            return super().records(name, encode=_encode_private_record, decode=decode)

        def decode_public(data: bytes, row_name: str) -> object:
            return _strict_load(adapter, _decode_envelope(data, row_name), label)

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
    """Build and validate a canonical run backed by private disposable records."""
    with BundleRecordStore(
        limits=limits, temporary_parent=temporary_parent, private=True
    ) as stage:
        yield _build_derived_bundle(store, mirrors, org_id, policy, scope, stage)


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
        pushes = snapshot.read_pushes(org_id)
        inference_calls = snapshot.read_inference_call_summaries(org_id)
        decisions = snapshot.read_decisions(org_id, include_raw=False)
        edit_observations = snapshot.read_edit_observations(org_id, include_raw=False)
        ci_outcomes = snapshot.read_ci_outcomes(org_id, include_raw=False)
        session_observations = snapshot.read_session_commit_observations(org_id)
        through = datetime.max.replace(tzinfo=UTC)
        repository_identities = tuple(
            snapshot.read_repository_identities(
                org_id, captured_through=through, limit=REPOSITORY_IDENTITY_LIMIT
            )
        )
        repository_renames = tuple(
            snapshot.read_repository_renames(
                org_id, captured_through=through, limit=REPOSITORY_IDENTITY_LIMIT
            )
        )
        timestamps = [
            inference_observed_at(fact).astimezone(UTC) for fact in inference_calls
        ]
        timestamps.extend(
            fact.captured_at.astimezone(UTC)
            for fact in (
                *decisions,
                *edit_observations,
                *ci_outcomes,
                *pushes,
                *session_observations,
                *repository_identities,
                *repository_renames,
            )
        )
        as_of = max(timestamps, default=None)
        context = build_repository_context(
            repository_identities,
            repository_renames,
            org_id,
            as_of=as_of or datetime.min.replace(tzinfo=UTC),
        )
        disk_repositories = tuple(
            sorted(mirrors.list_mirrored_repositories(org_id), key=repository_sort_key)
        )
        lock_repositories = set(disk_repositories)
        for push in pushes:
            resolved = context.resolve_fact(push)
            if resolved.key is not None:
                lock_repositories.add(resolved.key)
        identity_evidence = (
            tuple(
                snapshot.read_inference_call_identities(
                    org_id, observed_through=as_of, limit=_IDENTITY_LIMIT
                )
            )
            if as_of is not None
            else ()
        )
        with mirrors.read_repository_snapshot(lock_repositories) as mirror_snapshot:
            mirror_revisions = {
                _mirror_revision_key(key): mirror.refs()
                for key in disk_repositories
                if (mirror := mirror_snapshot.open_repository(key)) is not None
            }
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
                decisions=decisions,
                edit_observations=edit_observations,
                ci_population=ci_outcomes,
                ci_population_includes_raw=False,
                abandonment=abandonment,
                policy_digest=policy.digest,
                session_commit_observations=session_observations,
                as_of=context.as_of,
                repository_context=context,
            )
            del abandonment, edit_observations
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
            referenced = stage.records("inference_calls")
            with contextlib.closing(
                snapshot.iter_inference_calls_by_ids(org_id, referenced_ids)
            ) as calls:
                referenced.extend(calls)
            referenced.seal()
            bundle = DerivedBundle(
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
            validate_derived_bundle(bundle)
            return bundle


def _stage_attributed_completions(
    result: AttributedCompletionAssemblyResult,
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
    budget: list[int],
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
            if budget[0] + size > limits.max_staging_bytes:
                raise BundleCapacityError("bundle staging exceeds byte budget")
            handle.write(line)
            digest.update(line)
            budget[0] += size
            byte_count += size
            row_count += 1
        handle.flush()
        os.fsync(handle.fileno())
    return row_count, byte_count, digest.hexdigest()


def write_derived_bundle(
    bundle: DerivedBundle, destination: Path, *, limits: BundleLimits | None = None
) -> Path:
    """Write a private bundle atomically without replacing a destination."""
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
    budget = [0]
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
                budget=budget,
            )
        manifest = BundleManifest(
            bundle_schema_version=_BUNDLE_SCHEMA_VERSION,
            record_encoding=_RECORD_ENCODING,
            identity_population=_IDENTITY_POPULATION,
            repository_population=_IDENTITY_POPULATION,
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
        if budget[0] + len(manifest_bytes) > limits.max_staging_bytes:
            raise BundleCapacityError("bundle staging exceeds byte budget")
        _record_storage._write_private(temporary / "manifest.json", manifest_bytes)
        _fsync_directory(temporary)
        if destination.exists():
            raise FileExistsError(
                f"derived bundle destination already exists: {destination}"
            )
        temporary.rename(destination)
        _fsync_directory(destination.parent)
    return destination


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
    manifest = cast(BundleManifest, _restore_direct_integers(raw, manifest))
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
        if name == "inference_call_identities" and meta.rows > _IDENTITY_LIMIT:
            raise BundleValidationError("identity population exceeds row limit")
        if (
            name in {"repository_identities", "repository_renames"}
            and meta.rows > REPOSITORY_IDENTITY_LIMIT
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
    validate_derived_bundle(bundle)
    return bundle


def _annotation_is_protocol(annotation: object) -> bool:
    return annotation is Any or Any in get_args(annotation)


def _ensure_canonical_tree(value: object, *, protocol: bool = False) -> None:
    if not protocol and isinstance(value, BaseModel):
        for name, field_info in type(value).model_fields.items():
            _ensure_canonical_tree(
                getattr(value, name),
                protocol=_annotation_is_protocol(field_info.annotation),
            )
        return
    if not protocol and isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise BundleValidationError("canonical timestamp must be timezone-aware")
        return
    if not protocol and isinstance(value, Enum):
        _ensure_canonical_tree(value.value)
        return
    if not protocol and is_dataclass(value) and not isinstance(value, type):
        for item in fields(value):
            _ensure_canonical_tree(getattr(value, item.name))
        return
    if isinstance(value, dict) or (not protocol and isinstance(value, Mapping)):
        if any(not isinstance(key, str) for key in value):
            raise BundleValidationError("canonical record object keys must be strings")
        for item in value.values():
            _ensure_canonical_tree(item, protocol=protocol)
        return
    if isinstance(value, list) or (not protocol and isinstance(value, tuple)):
        for item in value:
            _ensure_canonical_tree(item, protocol=protocol)
        return
    if value is None or type(value) in (str, int, float, bool):
        return
    raise BundleValidationError(
        f"unsupported canonical value type {type(value).__name__}"
    )


def _json_default(value: object) -> object:
    if isinstance(value, BaseModel):
        return {name: getattr(value, name) for name in type(value).model_fields}
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise BundleValidationError("canonical timestamp must be timezone-aware")
        return value.astimezone(UTC).isoformat()
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: getattr(value, item.name) for item in fields(value)}
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise BundleValidationError("canonical record object keys must be strings")
        return dict(value)
    raise BundleValidationError(
        f"unsupported canonical value type {type(value).__name__}"
    )


def canonical_json_bytes(value: object, *, extended: bool = True) -> bytes:
    """Serialize a canonical value to deterministic sorted ASCII JSON bytes."""
    try:
        _ensure_canonical_tree(value)
        return json.dumps(
            value,
            default=_json_default,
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
    _ensure_canonical_tree(row)
    return (
        json.dumps(
            row,
            default=_json_default,
            ensure_ascii=False,
            allow_nan=True,
            separators=(",", ":"),
        ).encode("utf-8", "surrogatepass")
        + b"\n"
    )


def _canonical_digest(value: object) -> bytes:
    return hashlib.sha256(canonical_json_bytes(value, extended=True)).digest()


def _parse_extended_constant(token: str) -> float:
    return _EXTENDED_CONSTANTS[token]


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
    except (ValueError, TypeError) as exc:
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


def _check_protocol_dict(value: object, name: str) -> None:
    _check_protocol_value(value, name, _PROTOCOL_DICT)


def _check_protocol_value(
    value: object, name: str, adapter: TypeAdapter[object] = _PROTOCOL_VALUE
) -> None:
    try:
        adapter.validate_python(value)
    except ValidationError as exc:
        raise BundleValidationError(
            f"{name}: canonical protocol value is invalid: {exc}"
        ) from exc


def _check_non_empty_scalars(
    obj: object, field_names: tuple[str, ...], prefix: str
) -> None:
    for field_name in field_names:
        value = getattr(obj, field_name)
        if not isinstance(value, str) or not value.strip():
            raise BundleValidationError(
                f"{prefix}.{field_name} must be a non-empty string"
            )
        try:
            _SCALAR_IDENTITY.validate_python(value, strict=True)
        except ValidationError as exc:
            raise BundleValidationError(
                f"{prefix}.{field_name} is invalid: {exc}"
            ) from exc


def _check_messages_protocol(messages: Sequence[InferenceMessage], name: str) -> None:
    for msg in messages:
        for part in msg.parts:
            if isinstance(part, ToolCallPart):
                _check_protocol_dict(part.arguments, f"{name}.arguments")
            elif isinstance(part, ToolCallResponsePart):
                _check_protocol_value(part.result, f"{name}.result")


def _validate_domain_record(row: object, name: str) -> None:
    if isinstance(row, InferenceCall):
        _check_protocol_dict(row.raw, f"{name}.raw")
        _check_messages_protocol(row.input_messages, f"{name}.input_messages")
        _check_messages_protocol(row.output_messages, f"{name}.output_messages")
    elif isinstance(row, DeveloperDecision | CIOutcome):
        _check_protocol_dict(row.raw, f"{name}.raw")
    elif isinstance(row, InferenceCallIdentity):
        if tuple(sorted(set(row.call_ids))) != row.call_ids:
            raise BundleValidationError(f"{name} aliases must be sorted and distinct")
    elif isinstance(row, Turn):
        _check_non_empty_scalars(row, ("inference_call_id",), name)
        _check_messages_protocol(row.new_messages, f"{name}.new_messages")
        for tool in row.tool_calls:
            _check_protocol_dict(tool.arguments, f"{name}.tool_calls")
        for decision in row.decisions:
            _check_protocol_dict(decision.raw, f"{name}.decisions")
    elif isinstance(row, AttributedCompletion):
        _check_non_empty_scalars(
            row, ("org_id", "session_id", "inference_call_id"), name
        )
        if row.abandonment is None:
            _check_non_empty_scalars(row, ("repo", "file_path"), name)
            try:
                _COMMIT_SHA.validate_python(row.commit_sha, strict=True)
            except ValidationError as exc:
                raise BundleValidationError(
                    f"{name}.commit_sha must be a full lowercase commit SHA"
                ) from exc
            if (
                not isinstance(row.similarity_score, int | float)
                or isinstance(row.similarity_score, bool)
                or not math.isfinite(row.similarity_score)
                or not 0.0 <= row.similarity_score <= 1.0
            ):
                raise BundleValidationError(
                    f"{name}.similarity_score must be a finite number between 0 and 1"
                )
        else:
            ab = row.abandonment
            _check_non_empty_scalars(
                ab, ("org_id", "session_id"), f"{name}.abandonment"
            )
            if (
                type(ab.accepted_decisions) is not int
                or ab.accepted_decisions < 1
                or type(ab.explicit_accepted_decisions) is not int
                or not 0 <= ab.explicit_accepted_decisions <= ab.accepted_decisions
                or ab.as_of < ab.last_decision_at
            ):
                raise BundleValidationError(f"{name}.abandonment is invalid")
        for fact in (*row.decisions, *row.ci_outcomes):
            _check_protocol_dict(fact.raw, f"{name}.raw")
    elif isinstance(row, Rollout):
        _check_non_empty_scalars(row, ("org_id", "session_id"), name)
        for outcome in row.terminal_outcomes:
            _check_protocol_dict(outcome.raw, f"{name}.terminal_outcomes")
        for segment in row.segments:
            for turn in segment:
                _validate_domain_record(turn, f"{name}.turn")


def _assert_uncoerced(raw: object, canonical: object, name: str) -> None:
    if isinstance(canonical, BaseModel) or (
        is_dataclass(canonical) and not isinstance(canonical, type)
    ):
        label = "CI outcome" if isinstance(canonical, CIOutcome) else name
        expected = (
            set(type(canonical).model_fields)
            if isinstance(canonical, BaseModel)
            else {item.name for item in fields(canonical)}
        )
        if not isinstance(raw, dict) or set(raw) != expected:
            raise BundleValidationError(
                f"{label} fields do not match the bundle schema"
            )
        for key in expected:
            _assert_uncoerced(raw[key], getattr(canonical, key), f"{label}.{key}")
        return
    if isinstance(canonical, datetime):
        try:
            parsed = _strict_rfc3339(raw)
        except ValueError as exc:
            raise BundleValidationError(f"{name} timestamp was coerced") from exc
        if parsed != canonical:
            raise BundleValidationError(f"{name} timestamp was coerced")
        return
    if isinstance(canonical, Enum):
        canonical = canonical.value
    if isinstance(canonical, dict):
        if not isinstance(raw, dict) or raw.keys() != canonical.keys():
            raise BundleValidationError(f"{name} object was coerced")
        for key in canonical:
            _assert_uncoerced(raw[key], canonical[key], f"{name}.{key}")
        return
    if isinstance(canonical, list | tuple):
        if not isinstance(raw, list) or len(raw) != len(canonical):
            raise BundleValidationError(f"{name} array was coerced")
        for index, (orig, item) in enumerate(zip(raw, canonical, strict=True)):
            _assert_uncoerced(orig, item, f"{name}[{index}]")
        return
    if (
        type(canonical) is float
        and type(raw) in (int, float)
        and (raw == canonical or (math.isnan(raw) and math.isnan(canonical)))
    ):
        return
    if type(raw) is not type(canonical) or raw != canonical:
        raise BundleValidationError(f"{name} value was coerced or normalized")


_T = TypeVar("_T")


def _restore_direct_integers(raw: object, canonical: object) -> object:
    """Keep JSON integers that dataclass construction used to assign directly."""
    if isinstance(canonical, BaseModel):
        return canonical
    if is_dataclass(canonical) and not isinstance(canonical, type):
        if not isinstance(raw, dict):
            return canonical
        updates = {}
        for item in fields(canonical):
            if item.name not in raw:
                continue
            current = getattr(canonical, item.name)
            source = raw[item.name]
            if type(source) is int and type(current) is float and source == current:
                updates[item.name] = source
                continue
            restored = _restore_direct_integers(source, current)
            if restored is not current:
                updates[item.name] = restored
        if not updates:
            return canonical
        return replace(canonical, **updates)
    if (
        isinstance(canonical, list | tuple)
        and isinstance(raw, list)
        and len(raw) == len(canonical)
    ):
        restored_items = [
            _restore_direct_integers(source, item)
            for source, item in zip(raw, canonical, strict=True)
        ]
        if any(
            new is not old for new, old in zip(restored_items, canonical, strict=True)
        ):
            if isinstance(canonical, tuple):
                return tuple(restored_items)
            return restored_items
    return canonical


def _strict_load(adapter: TypeAdapter[_T], raw: object, name: str) -> _T:
    if not isinstance(raw, dict):
        raise BundleValidationError(f"{name} must be an object")
    try:
        obj = adapter.validate_python(raw, extra="forbid")
    except (ValidationError, TypeError, ValueError) as exc:
        raise BundleValidationError(f"{name} is invalid: {exc}") from exc
    obj = cast(_T, _restore_direct_integers(raw, obj))
    _assert_uncoerced(raw, obj, name)
    _validate_domain_record(obj, name)
    return obj


def _validate_in_memory(row: object, adapter: TypeAdapter[_T], name: str) -> _T:
    _validate_domain_record(row, name)
    try:
        encoded = json.dumps(
            row,
            default=_json_default,
            ensure_ascii=False,
            allow_nan=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        if isinstance(exc, BundleValidationError):
            raise
        raise BundleValidationError(f"{name} is invalid: {exc}") from exc
    raw = json.loads(encoded, parse_constant=_parse_extended_constant)
    return _strict_load(adapter, raw, name)


def _validate_artifact_record(
    row: AttributedCompletion | Rollout, attributed: bool
) -> None:
    if attributed:
        _validate_in_memory(row, _ATTRIBUTED_ADAPTER, "attributed completion")
        return
    if not isinstance(row, Rollout):
        raise BundleValidationError("rollout must be a canonical Rollout")
    if not isinstance(row.segments, list | tuple):
        raise BundleValidationError("rollout segments must be an array")
    _validate_in_memory(replace(row, segments=[]), _ROLLOUT_ADAPTER, "rollout")
    for segment in row.segments:
        if not isinstance(segment, list | tuple):
            raise BundleValidationError("every rollout segment must be an array")
        for turn in segment:
            _validate_in_memory(turn, _TURN_ADAPTER, "rollout turn")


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
        schema_version=1,
        attribution=BundleAttributionPolicy(
            post_push_grace_period_minutes=attr.post_push_grace_period_minutes,
            max_commits_per_push=attr.max_commits_per_push,
            git_notes=_project_fields(attr.git_notes, BundleSimilarityPolicy),
            jaccard=_project_fields(attr.jaccard, BundleSimilarityPolicy),
        ),
        split=BundleSplitPolicy(eval_fraction=policy.eval_fraction),
    )


def _derivation_policy_from_manifest(policy: BundlePolicy) -> DerivationPolicy:
    attr = policy.attribution
    try:
        return DerivationPolicy(
            schema_version=policy.schema_version,
            attribution=AttributionPolicy(
                post_push_grace_period_minutes=attr.post_push_grace_period_minutes,
                max_commits_per_push=attr.max_commits_per_push,
                git_notes=_project_fields(attr.git_notes, SimilarityPolicy),
                jaccard=_project_fields(attr.jaccard, SimilarityPolicy),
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
        rollout=ROLLOUT_IMPLEMENTATION_VERSION,
        repository_identity="1",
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


def _bundle_repository_context(bundle: DerivedBundle) -> RepositoryContext:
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
        if len(population) > REPOSITORY_IDENTITY_LIMIT:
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
            _validate_in_memory(item, adapter, label)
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
        return build_repository_context(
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
    identities: dict[str, InferenceCallIdentity]
    identities_by_session: dict[str, list[InferenceCallIdentity]]
    calls: dict[str, int]
    call_content_bytes: dict[str, int]
    facts: dict[tuple[type, str], bytes] = field(default_factory=dict)
    carried_outcomes: dict[str, CIOutcome] = field(default_factory=dict)
    artifacts: dict[tuple[object, ...], bytes] = field(default_factory=dict)
    decision_views: dict[tuple[bool, str], DeveloperDecision] = field(
        default_factory=dict
    )
    decision_digests: dict[tuple[bool, str], tuple[bytes, bytes]] = field(
        default_factory=dict
    )
    referenced: set[str] = field(default_factory=set)

    def remember_decision(
        self, decision: DeveloperDecision, *, attributed: bool, identity: str
    ) -> None:
        key = (attributed, decision.decision_id)
        payload = _canonical_digest(decision)
        captured_fields = _canonical_digest(
            {
                name: getattr(decision, name)
                for name in type(decision).model_fields
                if name != "edit_retention_score"
            }
        )
        other = self.decision_digests.get(key)
        if other is not None and other[0] != payload:
            raise BundleValidationError(
                f"{identity}: conflicting decision_id {decision.decision_id!r} within artifact view"
            )
        opposite_key = (not attributed, decision.decision_id)
        opposite = self.decision_views.get(opposite_key)
        if opposite is not None:
            derived, captured = (
                (decision, opposite) if attributed else (opposite, decision)
            )
            if self.decision_digests[opposite_key][1] != captured_fields or (
                captured.edit_retention_score is not None
                and derived.edit_retention_score != captured.edit_retention_score
            ):
                raise BundleValidationError(
                    f"{identity}: conflicting captured fields for decision_id {decision.decision_id!r}"
                )
        self.decision_views[key] = decision.model_copy(update={"raw": {}})
        self.decision_digests[key] = payload, captured_fields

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
        try:
            _validate_artifact_record(row, attributed)
        except BundleValidationError as exc:
            raise BundleValidationError(f"{identity}: {exc}") from exc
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
            self.referenced.add(call_id)
        for decision in decisions:
            if (decision.org_id, decision.session_id) != (row.org_id, row.session_id):
                raise BundleValidationError(
                    f"{identity}: Developer decision {decision.decision_id!r} org_id or session_id does not match artifact"
                )
            self.remember_decision(decision, attributed=attributed, identity=identity)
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
            commits = {
                self.context.commit_key(
                    row.org_id,
                    commit.repo,
                    commit.commit_sha,
                    repository_identity=commit.repository_identity,
                )
                for commit in row.commits
            }
            if None in commits:
                raise BundleValidationError(
                    f"{identity}: repository identity is unresolved"
                )
            self.check_carried_facts(
                row,
                attributed=False,
                identity=identity,
                call_ids=[turn.inference_call_id for turn in turns],
                decisions=[d for turn in turns for d in turn.decisions],
                outcomes=row.terminal_outcomes,
                commits={c for c in commits if c is not None},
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
        attributed_decisions = [
            decision
            for (attributed, _), decision in self.decision_views.items()
            if attributed
        ]
        attached = join_decisions_by_call_id_result(
            self.identities.values(), attributed_decisions
        ).decisions_by_completion
        attached_ids = {
            call_id: {d.decision_id for d in decs} for call_id, decs in attached.items()
        }
        for row in self.bundle.attributed_completions:
            for decision in row.decisions:
                if decision.decision_id not in attached_ids.get(
                    row.inference_call_id, ()
                ):
                    raise BundleValidationError(
                        f"Attributed completion {row.inference_call_id!r}: Decision {decision.decision_id!r} attachment does not match"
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
            decisions = list(
                {d.decision_id: d for turn in turns for d in turn.decisions}.values()
            )
            if (
                sum(self.call_content_bytes[cid] for cid in turn_ids)
                > INFERENCE_SESSION_BYTES_LIMIT
            ):
                raise BundleCapacityError(
                    f"{name}: input/output content exceeds Session byte budget"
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


def _validate_bundle_identities(
    bundle: DerivedBundle,
) -> tuple[dict[str, InferenceCallIdentity], dict[str, list[InferenceCallIdentity]]]:
    if not isinstance(bundle.inference_call_identities, tuple):
        raise BundleValidationError("identity population must be an explicit tuple")
    if len(bundle.inference_call_identities) > _IDENTITY_LIMIT:
        raise BundleValidationError("identity population exceeds row limit")
    identities: dict[str, InferenceCallIdentity] = {}
    by_session: dict[str, list[InferenceCallIdentity]] = {}
    for item in bundle.inference_call_identities:
        if not isinstance(item, InferenceCallIdentity):
            raise BundleValidationError(
                "identity population requires canonical identity records"
            )
        witness = _validate_in_memory(
            item, _IDENTITY_ADAPTER, "Inference call identity"
        )
        name = f"Inference call identity {witness.inference_call_id!r}"
        if witness.inference_call_id in identities:
            raise BundleValidationError(f"{name}: duplicate identity")
        if witness.org_id != bundle.org_id:
            raise BundleValidationError(f"{name}: org_id does not match manifest")
        if bundle.as_of is None or witness.observed_at.astimezone(
            UTC
        ) > bundle.as_of.astimezone(UTC):
            raise BundleValidationError(f"{name}: observed_at exceeds or lacks as_of")
        identities[witness.inference_call_id] = witness
        by_session.setdefault(witness.session_id, []).append(witness)
    return identities, by_session


def _validate_bundle_calls(
    bundle: DerivedBundle, identities: dict[str, InferenceCallIdentity]
) -> tuple[dict[str, int], dict[str, int]]:
    calls: dict[str, int] = {}
    call_content_bytes: dict[str, int] = {}
    for call_index, call in enumerate(bundle.inference_calls):
        identity = f"Inference call {call.inference_call_id!r}"
        _validate_in_memory(call, _INFERENCE_CALL_ADAPTER, "inference-call fact")
        if call.inference_call_id in calls:
            raise BundleValidationError(f"{identity}: duplicate inference-call ID")
        if call.org_id != bundle.org_id:
            raise BundleValidationError(f"{identity}: org_id does not match manifest")
        projected = InferenceCallIdentity(
            inference_call_id=call.inference_call_id,
            org_id=call.org_id,
            session_id=call.session_id,
            observed_at=call.observed_at.astimezone(UTC),
            call_ids=tuple(sorted(model_call_ids(call))),
        )
        witness = identities.get(call.inference_call_id)
        if (
            witness is None
            or replace(witness, observed_at=witness.observed_at.astimezone(UTC))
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

    context = _bundle_repository_context(bundle)
    identities, identities_by_session = _validate_bundle_identities(bundle)
    calls, call_content_bytes = _validate_bundle_calls(bundle, identities)
    state = _BundleConsistencyState(
        bundle,
        context,
        meta.quarantine_revision,
        identities,
        identities_by_session,
        calls,
        call_content_bytes,
    )
    state.validate_attributed_completions()
    state.validate_rollouts()
    state.validate_cross_artifact_replay()
    return context


def load_derivation_policy(path: Path) -> DerivationPolicy:
    """Load and strictly validate a derivation policy TOML file."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"cannot load derivation policy {path}: {exc}") from exc

    def _section(
        parent: dict[str, object], key: str, allowed: set[str], prefix: str
    ) -> dict[str, object]:
        table = parent.get(key, {})
        if not isinstance(table, dict):
            raise ValueError(f"{key} must be a TOML table")
        if extra := sorted(set(table) - allowed):
            raise ValueError(
                f"unknown derivation policy field: {', '.join(f'{prefix}{n}' for n in extra)}"
            )
        return table

    if extra := sorted(set(data) - {"schema_version", "attribution", "split"}):
        raise ValueError(f"unknown derivation policy field: {', '.join(extra)}")
    if "schema_version" not in data:
        raise ValueError("derivation policy requires schema_version = 1")
    if type(data["schema_version"]) is not int:
        raise ValueError("schema_version must be an integer")
    attr = _section(
        data,
        "attribution",
        {
            "post_push_grace_period_minutes",
            "max_commits_per_push",
            "git_notes",
            "jaccard",
        },
        "attribution.",
    )
    sim_keys = {"min_similarity", "lookback_window_minutes"}
    gn = _section(attr, "git_notes", sim_keys, "attribution.git_notes.")
    jc = _section(attr, "jaccard", sim_keys, "attribution.jaccard.")
    sp = _section(data, "split", {"eval_fraction"}, "split.")
    defaults = AttributionPolicy()
    return DerivationPolicy(
        schema_version=data["schema_version"],
        attribution=AttributionPolicy(
            post_push_grace_period_minutes=attr.get(
                "post_push_grace_period_minutes",
                defaults.post_push_grace_period_minutes,
            ),
            max_commits_per_push=attr.get(
                "max_commits_per_push", defaults.max_commits_per_push
            ),
            git_notes=SimilarityPolicy(
                min_similarity=gn.get(
                    "min_similarity", defaults.git_notes.min_similarity
                ),
                lookback_window_minutes=gn.get(
                    "lookback_window_minutes",
                    defaults.git_notes.lookback_window_minutes,
                ),
            ),
            jaccard=SimilarityPolicy(
                min_similarity=jc.get(
                    "min_similarity", defaults.jaccard.min_similarity
                ),
                lookback_window_minutes=jc.get(
                    "lookback_window_minutes",
                    defaults.jaccard.lookback_window_minutes,
                ),
            ),
        ),
        eval_fraction=sp.get("eval_fraction", 0.1),
    )
