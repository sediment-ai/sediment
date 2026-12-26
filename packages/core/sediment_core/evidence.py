# SPDX-License-Identifier: AGPL-3.0-or-later
"""Versioned, read-only evidence projections over canonical Inference calls."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import BeforeValidator, ConfigDict, Field, TypeAdapter

from .models import (
    AwareDatetime,
    CommitSha,
    ForgeHost,
    ForgeProvider,
    InferenceMessage,
    InferenceMessagePart,
    ModelName,
    NonEmptyId,
    ProviderRepositoryId,
    ScalarIdentity,
)

EVIDENCE_INVENTORY_LIMIT = 1_000
EVIDENCE_REFERENCE_LIMIT = 32
EVIDENCE_REQUEST_BYTES_LIMIT = 64 * 1024
EVIDENCE_SOURCE_BYTES_LIMIT = 8 * 1024 * 1024
EVIDENCE_RESPONSE_BYTES_LIMIT = 1024 * 1024
CONTEXT_DISCOVERY_SESSION_LIMIT = 32
CONTEXT_SCAN_SOURCE_BYTES_LIMIT = 64 * 1024 * 1024
CONTEXT_SCAN_ROW_BYTES_LIMIT = 8 * 1024 * 1024
CONTEXT_SCAN_METADATA_BYTES_LIMIT = 8 * 1024 * 1024
CONTEXT_SCAN_PART_LIMIT = 16_384

EvidenceSide = Literal["input", "output"]
EvidenceIndex = Annotated[int, Field(strict=True, ge=0)]


def _version_one(value: object) -> object:
    if type(value) is not int or value != 1:
        raise ValueError("unsupported evidence schema version")
    return value


EvidenceSchemaVersion = Annotated[Literal[1], BeforeValidator(_version_one)]
_ID = TypeAdapter(NonEmptyId)


@dataclass(frozen=True)
class EvidenceReference:
    """One immutable occurrence, independent of tool or provider call aliases."""

    __pydantic_config__ = ConfigDict(extra="forbid", revalidate_instances="always")

    inference_call_id: NonEmptyId
    side: EvidenceSide
    message_index: EvidenceIndex
    part_index: EvidenceIndex

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "inference_call_id", _ID.validate_python(self.inference_call_id)
        )
        if self.side not in ("input", "output"):
            raise ValueError("invalid evidence side")
        if any(
            type(index) is not int or index < 0
            for index in (self.message_index, self.part_index)
        ):
            raise ValueError("evidence indices must be nonnegative integers")


@dataclass(frozen=True)
class EvidenceCallMetadata:
    __pydantic_config__ = ConfigDict(extra="forbid", revalidate_instances="always")

    inference_call_id: NonEmptyId
    observed_at: AwareDatetime
    model_provider: ScalarIdentity | None
    model: ModelName | None


@dataclass(frozen=True, kw_only=True)
class EvidenceInventory:
    __pydantic_config__ = ConfigDict(extra="forbid", revalidate_instances="always")

    session_id: NonEmptyId
    quarantine_revision: EvidenceIndex
    found: Annotated[bool, Field(strict=True)]
    visible_inference_calls: EvidenceIndex
    quarantined_inference_calls: EvidenceIndex
    calls: tuple[EvidenceCallMetadata, ...]
    capture_completeness: Literal["unknown"]
    schema_version: EvidenceSchemaVersion


@dataclass(frozen=True)
class EvidenceManifestPart:
    __pydantic_config__ = ConfigDict(extra="forbid", revalidate_instances="always")

    type: Literal["text", "reasoning", "tool_call", "tool_call_response"]
    reference: EvidenceReference


@dataclass(frozen=True)
class EvidenceManifestMessage:
    __pydantic_config__ = ConfigDict(extra="forbid", revalidate_instances="always")

    side: EvidenceSide
    message_index: EvidenceIndex
    role: str
    finish_reason: str | None
    parts: tuple[EvidenceManifestPart, ...]


@dataclass(frozen=True, kw_only=True)
class EvidenceManifest:
    __pydantic_config__ = ConfigDict(extra="forbid", revalidate_instances="always")

    session_id: NonEmptyId
    quarantine_revision: EvidenceIndex
    call: EvidenceCallMetadata
    messages: tuple[EvidenceManifestMessage, ...]
    schema_version: EvidenceSchemaVersion


@dataclass(frozen=True)
class EvidenceReadItem:
    __pydantic_config__ = ConfigDict(extra="forbid", revalidate_instances="always")

    reference: EvidenceReference
    observed_at: AwareDatetime
    role: str
    finish_reason: str | None
    part: InferenceMessagePart


@dataclass(frozen=True, kw_only=True)
class EvidenceRead:
    __pydantic_config__ = ConfigDict(extra="forbid", revalidate_instances="always")

    session_id: NonEmptyId
    quarantine_revision: EvidenceIndex
    items: tuple[EvidenceReadItem, ...]
    schema_version: EvidenceSchemaVersion


@dataclass(frozen=True)
class EvidencePartSource:
    """One extracted part and its message metadata; never persisted."""

    observed_at: AwareDatetime
    role: str
    finish_reason: str | None
    part: InferenceMessagePart


_ANCHOR_ADAPTERS: tuple[tuple[str, TypeAdapter[object]], ...] = (
    ("repository_provider", TypeAdapter(ForgeProvider)),
    ("repository_host", TypeAdapter(ForgeHost)),
    ("repository_id", TypeAdapter(ProviderRepositoryId)),
    ("commit_sha", TypeAdapter(CommitSha)),
)


@dataclass(frozen=True)
class ContextCommitAnchor:
    """An exact repository-qualified commit hint, never read authority."""

    __pydantic_config__ = ConfigDict(extra="forbid", revalidate_instances="always")

    repository_provider: ForgeProvider
    repository_host: ForgeHost
    repository_id: ProviderRepositoryId
    commit_sha: CommitSha

    def __post_init__(self) -> None:
        for name, adapter in _ANCHOR_ADAPTERS:
            object.__setattr__(self, name, adapter.validate_python(getattr(self, name)))


@dataclass(frozen=True)
class ContextCommitMatch:
    __pydantic_config__ = ConfigDict(extra="forbid", revalidate_instances="always")

    observation_id: NonEmptyId
    captured_at: AwareDatetime


@dataclass(frozen=True)
class ContextScanSession:
    """Found Session metadata for a snapshot-owned keyword scan."""

    session_id: NonEmptyId
    commit_match: ContextCommitMatch | None


@dataclass(frozen=True, kw_only=True)
class ContextScanMetadata:
    """Content-free scope for one complete keyword stream; never persisted."""

    authorized_sessions: EvidenceIndex
    quarantine_revision: EvidenceIndex
    visible_inference_calls: EvidenceIndex
    quarantined_inference_calls: EvidenceIndex
    sessions: tuple[ContextScanSession, ...]
    commit: ContextCommitAnchor | None


def validate_context_session_ids(session_ids) -> tuple[NonEmptyId, ...]:
    """Validate the complete deployment grant before entering a database read."""
    if not isinstance(session_ids, (list, tuple, set, frozenset)) or not (
        1 <= len(session_ids) <= CONTEXT_DISCOVERY_SESSION_LIMIT
    ):
        raise ValueError("invalid context Session grant")
    normalized = tuple(_ID.validate_python(value) for value in session_ids)
    if len(set(normalized)) != len(normalized):
        raise ValueError("invalid context Session grant")
    return tuple(sorted(normalized))


class EvidenceReadError(ValueError):
    """Content-free complete-response refusal, mapped to HTTP 409 by the API."""

    def __init__(
        self,
        reason: Literal[
            "evidence_inventory_limit",
            "evidence_source_limit",
            "evidence_response_limit",
            "evidence_unavailable",
            "evidence_part_absent",
            "retrieval_part_limit",
            "retrieval_state_limit",
            "non_finite_number",
        ],
        **details: int,
    ) -> None:
        self.detail = {"reason": reason, **details}
        super().__init__(reason)


def validate_evidence_references(
    references: Sequence[EvidenceReference],
) -> tuple[EvidenceReference, ...]:
    """Validate the complete selection before a caller issues SQL or HTTP."""
    if not 1 <= len(references) <= EVIDENCE_REFERENCE_LIMIT:
        raise ValueError("evidence selection must contain between 1 and 32 references")
    result = tuple(references)
    if any(not isinstance(reference, EvidenceReference) for reference in result):
        raise ValueError("invalid evidence reference")
    if len(set(result)) != len(result):
        raise ValueError("duplicate evidence reference")
    return result


def project_evidence_inventory(
    session_id: NonEmptyId,
    quarantine_revision: int,
    *,
    found: bool,
    calls: Sequence[EvidenceCallMetadata],
    quarantined_inference_calls: int,
) -> EvidenceInventory:
    """Order a complete visible population independently of insertion order."""
    ordered = tuple(
        sorted(
            calls,
            key=lambda call: (call.observed_at.astimezone(UTC), call.inference_call_id),
        )
    )
    return EvidenceInventory(
        schema_version=1,
        capture_completeness="unknown",
        session_id=session_id,
        quarantine_revision=quarantine_revision,
        found=found,
        visible_inference_calls=len(ordered),
        quarantined_inference_calls=quarantined_inference_calls,
        calls=ordered,
    )


def project_evidence_manifest(
    session_id: NonEmptyId,
    quarantine_revision: int,
    call: EvidenceCallMetadata,
    input_messages: Sequence[InferenceMessage],
    output_messages: Sequence[InferenceMessage],
) -> EvidenceManifest:
    """Describe canonical occurrences without emitting part content."""
    messages = []
    for side, source in (("input", input_messages), ("output", output_messages)):
        for message_index, message in enumerate(source):
            messages.append(
                EvidenceManifestMessage(
                    side=side,
                    message_index=message_index,
                    role=message.role,
                    finish_reason=message.finish_reason,
                    parts=tuple(
                        EvidenceManifestPart(
                            type=part.type,
                            reference=EvidenceReference(
                                call.inference_call_id, side, message_index, part_index
                            ),
                        )
                        for part_index, part in enumerate(message.parts)
                    ),
                )
            )
    return EvidenceManifest(
        schema_version=1,
        session_id=session_id,
        quarantine_revision=quarantine_revision,
        call=call,
        messages=tuple(messages),
    )


def project_evidence_read(
    session_id: NonEmptyId,
    quarantine_revision: int,
    references: Sequence[EvidenceReference],
    sources: Mapping[EvidenceReference, EvidencePartSource | None],
) -> EvidenceRead:
    """Resolve the whole ordered selection or refuse without a partial packet.

    A reference missing from ``sources`` names no visible call. ``None`` means
    that the call is visible and has no such part.
    """
    items = []
    for index, reference in enumerate(validate_evidence_references(references)):
        if reference not in sources:
            raise EvidenceReadError("evidence_unavailable", reference_index=index)
        source = sources[reference]
        if source is None:
            raise EvidenceReadError("evidence_part_absent", reference_index=index)
        items.append(
            EvidenceReadItem(
                reference=reference,
                observed_at=source.observed_at,
                role=source.role,
                finish_reason=source.finish_reason,
                part=source.part,
            )
        )
    return EvidenceRead(
        schema_version=1,
        session_id=session_id,
        quarantine_revision=quarantine_revision,
        items=tuple(items),
    )


def validate_evidence_numbers(value: object) -> None:
    """Refuse non-finite JSON numbers without including captured values."""
    if isinstance(value, float) and not math.isfinite(value):
        raise EvidenceReadError("non_finite_number")
    if isinstance(value, dict):
        for key, item in value.items():
            validate_evidence_numbers(key)
            validate_evidence_numbers(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            validate_evidence_numbers(item)


@lru_cache(maxsize=32)
def _class_adapter(contract: type[object]) -> TypeAdapter[object]:
    """Reuse bounded compiled schemas; never retain evidence values or results."""
    return TypeAdapter(contract)


def _adapter_for(contract: object) -> TypeAdapter[object]:
    """Reuse cached adapters for classes while accepting unhashable contracts."""
    if isinstance(contract, type):
        return _class_adapter(contract)
    return TypeAdapter(contract)


def _encode_evidence_default(value: object) -> object:
    if isinstance(value, datetime):
        return _class_adapter(datetime).dump_python(value, mode="json")
    raise TypeError(f"unsupported query response value: {type(value).__name__}")


def encode_evidence_json(
    value: object,
    contract: object,
    *,
    exclude_none: bool = False,
    max_bytes: int | None = None,
) -> bytes:
    """Validate a Python contract, then emit exact strict ASCII JSON.

    Source limits already bound the value. HTTP exception translation belongs
    to the API, not this shared encoder.
    """
    adapter = _adapter_for(contract)
    payload = adapter.dump_python(
        adapter.validate_python(value), mode="python", exclude_none=exclude_none
    )
    try:
        encoded = json.dumps(
            payload,
            allow_nan=False,
            separators=(",", ":"),
            default=_encode_evidence_default,
        ).encode("ascii")
    except ValueError:
        validate_evidence_numbers(payload)
        raise
    if max_bytes is not None and len(encoded) > max_bytes:
        raise EvidenceReadError("evidence_response_limit", limit=max_bytes)
    return encoded
