# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Pure schema and validation for native first-party Fact events (``POST /v1/events``).

No I/O, no FastAPI, no Settings dependency: ``apps/api/sediment_api/routers/events.py``
handles HTTP, auth, and storage while this module owns the strict Pydantic
discriminated union and per-item fail-soft conversion to core Fact models.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Literal, assert_never

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    model_validator,
)
from pydantic_core import PydanticCustomError
from sediment_core import (
    AgentHarness,
    CallRefKind,
    CommitSha,
    DecisionVerdictKind,
    DeveloperDecision,
    EditContextCoverage,
    EditObservation,
    EditOperation,
    ForgeHost,
    ForgeProvider,
    InteractionMode,
    NonEmptyId,
    NonEmptyScalar,
    ProviderRepositoryId,
    RejectedEdit,
    RequiredRepoSlug,
    RetryLinkage,
    ScalarIdentity,
    SessionCommitObservation,
    UtcRepresentableDatetime,
    trim_identity,
)

logger = logging.getLogger("sediment.capture.events")

MAX_EVENTS_PER_BATCH = 5000
MAX_TEXT_BYTES = 256 * 1024
MAX_CONTEXT_BYTES = 4 * 1024

_KNOWN_KINDS = frozenset(
    {
        "developer_decision",
        "edit_observation",
        "rejected_edit",
        "retry_linkage",
        "session_commit_observation",
    }
)


class EventSkipReason(StrEnum):
    """Closed skip reasons for per-item fail-soft declines on POST /v1/events."""

    CLIENT_ORG_ID = "client_org_id"
    MALFORMED_EVENT = "malformed_event"
    MALFORMED_DISCRIMINATOR = "malformed_discriminator"
    UNSUPPORTED_KIND = "unsupported_kind"
    OVERSIZED_TEXT = "oversized_text"
    INVALID_EVENT = "invalid_event"
    # A call ID arrived without a kind, or with one that Sediment doesn't know.
    UNSUPPORTED_CALL_REF = "unsupported_call_ref"
    # The producer reused an event ID for different content.
    SOURCE_EVENT_CONFLICT = "source_event_conflict"
    REPOSITORY_IDENTITY_CONFLICT = "repository_identity_conflict"

    @property
    def retryable(self) -> bool:
        """Whether the same bytes could store on a later attempt.

        Only a kind that a newer server adds can. Every other reason judges the
        event itself. A storage failure is an HTTP error, never a skip.
        """
        return self is EventSkipReason.UNSUPPORTED_KIND


def _bounded_text(value: str) -> str:
    if len(value.encode("utf-8", "replace")) > MAX_TEXT_BYTES:
        raise PydanticCustomError("oversized_text", "text exceeds 256 KiB UTF-8 limit")
    return value


def _bounded_context(value: str) -> str:
    if len(value.encode("utf-8", "replace")) > MAX_CONTEXT_BYTES:
        raise PydanticCustomError("oversized_text", "context exceeds 4 KiB UTF-8 limit")
    return value


def _stripped_file_path(value: str) -> str:
    value = trim_identity(value)
    if not value:
        raise ValueError("event file path must be non-empty")
    return value


def _absent_optional_id(value: object) -> object:
    """A blank or non-string optional id is absent, not a failed Fact."""
    if not isinstance(value, str):
        return None
    return trim_identity(value) or None


def _absent_optional_count(value: object) -> object:
    """Junk line counts are absent so a valid text pair still stores.

    Absent means no window covered the call. A boolean, non-integer, negative,
    or past-int64 count is the same claim as an omitted count. ``bool`` is an
    ``int`` in Python, so it is excluded explicitly.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0 or value > 2**63 - 1:
        return None
    return value


BoundedText = Annotated[str, AfterValidator(_bounded_text)]
BoundedContext = Annotated[str, AfterValidator(_bounded_context)]
BoundedInt = Annotated[int, Field(ge=0, le=2**63 - 1, strict=True)]
OptionalUserId = Annotated[NonEmptyId | None, BeforeValidator(_absent_optional_id)]
OptionalCount = Annotated[BoundedInt | None, BeforeValidator(_absent_optional_count)]
EventFilePath = Annotated[ScalarIdentity, AfterValidator(_stripped_file_path)]


class _EventModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: NonEmptyId


class _AgentEventModel(_EventModel):
    user_id: OptionalUserId = None
    agent_harness: AgentHarness


class DeveloperDecisionEvent(_AgentEventModel):
    """One Developer decision emitted by a first-party capture client."""

    kind: Literal["developer_decision"]
    source_event_id: NonEmptyId | None = None
    verdict_kind: DecisionVerdictKind
    interaction_mode: InteractionMode = InteractionMode.AGENT
    file_path: EventFilePath | None = None
    tool_name: NonEmptyScalar | None = None
    commit_sha: CommitSha | None = None
    call_ref_kind: CallRefKind | None = None
    call_ref_id: NonEmptyId | None = None
    occurred_at: UtcRepresentableDatetime | None = None

    @model_validator(mode="after")
    def _require_a_complete_reference(self) -> DeveloperDecisionEvent:
        if (self.call_ref_kind is None) != (self.call_ref_id is None):
            raise PydanticCustomError(
                "unsupported_call_ref", "a call reference needs both kind and ID"
            )
        return self


class _EditEventModel(_AgentEventModel):
    """One part of one edit that a call applied or proposed."""

    source_event_id: NonEmptyId | None = None
    call_ref_kind: CallRefKind
    call_ref_id: NonEmptyId
    tool_name: NonEmptyScalar | None = None
    operation: EditOperation
    removed_text: BoundedText | None = None
    context_before: BoundedContext | None = None
    context_after: BoundedContext | None = None
    context_coverage: EditContextCoverage = EditContextCoverage.UNKNOWN
    file_path: EventFilePath
    edit_part_index: BoundedInt | None = None
    occurred_at: UtcRepresentableDatetime


class EditObservationEvent(_EditEventModel):
    """One applied edit and the file at one later moment (ADR 0007)."""

    kind: Literal["edit_observation"]
    applied_text: BoundedText
    observed_file_text: BoundedText
    observed_at: UtcRepresentableDatetime | None = None
    external_lines_added: OptionalCount = None
    external_lines_removed: OptionalCount = None


class RejectedEditEvent(_EditEventModel):
    """One developer-refused edit proposal captured at Session end (ADR 0007)."""

    kind: Literal["rejected_edit"]
    proposed: BoundedText


class RetryLinkageEvent(_AgentEventModel):
    """One rejected edit call and the accepted retry that followed it."""

    kind: Literal["retry_linkage"]
    file_path: EventFilePath
    tool_name: NonEmptyId
    rejected_call_id: NonEmptyId
    accepted_call_id: NonEmptyId
    occurred_at: UtcRepresentableDatetime

    @model_validator(mode="after")
    def _require_distinct_calls(self) -> RetryLinkageEvent:
        if self.rejected_call_id == self.accepted_call_id:
            raise ValueError("rejected and accepted call ids must differ")
        return self


class SessionCommitObservationEvent(_EventModel):
    """One observed Session-to-commit edge."""

    kind: Literal["session_commit_observation"]
    repo: RequiredRepoSlug
    commit_sha: CommitSha
    repository_provider: ForgeProvider
    repository_host: ForgeHost
    repository_id: ProviderRepositoryId


NativeEvent = Annotated[
    DeveloperDecisionEvent
    | EditObservationEvent
    | RejectedEditEvent
    | RetryLinkageEvent
    | SessionCommitObservationEvent,
    Field(discriminator="kind"),
]


class NativeEventBatch(BaseModel):
    """Versioned native event batch envelope for POST /v1/events."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = Field(
        description="Native event batch envelope version; must be integer 1"
    )
    events: list[NativeEvent] = Field(
        max_length=MAX_EVENTS_PER_BATCH,
        description="Bounded ordered list of first-party Fact events",
    )


@dataclass(frozen=True)
class NativeEventsResult:
    """Validated Facts and closed per-item skip counts for one native event batch."""

    decisions: list[DeveloperDecision]
    edit_observations: list[EditObservation]
    rejected_edits: list[RejectedEdit]
    retry_linkages: list[RetryLinkage]
    session_commit_observations: list[SessionCommitObservation]
    skips: Counter[EventSkipReason]


_EVENT_ADAPTER: TypeAdapter[NativeEvent] = TypeAdapter(NativeEvent)


def _skip_reason(error: ValidationError) -> EventSkipReason:
    """Name the most specific cause that a client can act on."""
    errors = error.errors()
    if any(item["type"] == "oversized_text" for item in errors):
        return EventSkipReason.OVERSIZED_TEXT
    if any(
        item["type"] == "unsupported_call_ref" or "call_ref_kind" in item["loc"]
        for item in errors
    ):
        return EventSkipReason.UNSUPPORTED_CALL_REF
    return EventSkipReason.INVALID_EVENT


def _record_skip(
    skips: Counter[EventSkipReason],
    reason: EventSkipReason,
    *,
    org_id: str,
    position: int,
    kind: str | None = None,
) -> None:
    skips[reason] += 1
    extra: dict[str, object] = {
        "org_id": org_id,
        "record_position": position,
        "reason": reason.value,
    }
    if kind is not None:
        extra["kind"] = kind
    logger.warning("native_event_skipped", extra=extra)


def validate_native_events(
    raw_events: list[object], *, org_id: str
) -> NativeEventsResult:
    """Validate raw event dicts into core Fact models with fail-soft per-item skips."""
    decisions: list[DeveloperDecision] = []
    observations: list[EditObservation] = []
    rejected: list[RejectedEdit] = []
    retry_linkages: list[RetryLinkage] = []
    commit_observations: list[SessionCommitObservation] = []
    skips: Counter[EventSkipReason] = Counter()

    for position, item in enumerate(raw_events):
        if not isinstance(item, dict):
            _record_skip(
                skips, EventSkipReason.MALFORMED_EVENT, org_id=org_id, position=position
            )
            continue
        if "org_id" in item:
            raw_kind = item.get("kind")
            _record_skip(
                skips,
                EventSkipReason.CLIENT_ORG_ID,
                org_id=org_id,
                position=position,
                kind=raw_kind if isinstance(raw_kind, str) else None,
            )
            continue
        kind = item.get("kind")
        if not isinstance(kind, str):
            _record_skip(
                skips,
                EventSkipReason.MALFORMED_DISCRIMINATOR,
                org_id=org_id,
                position=position,
            )
            continue
        if kind not in _KNOWN_KINDS:
            _record_skip(
                skips,
                EventSkipReason.UNSUPPORTED_KIND,
                org_id=org_id,
                position=position,
            )
            continue
        try:
            event = _EVENT_ADAPTER.validate_python(item)
            fields = event.model_dump(exclude={"kind"})
            match event:
                case DeveloperDecisionEvent():
                    decisions.append(DeveloperDecision(org_id=org_id, **fields))
                case EditObservationEvent():
                    observations.append(EditObservation(org_id=org_id, **fields))
                case RejectedEditEvent():
                    rejected.append(RejectedEdit(org_id=org_id, **fields))
                case RetryLinkageEvent():
                    retry_linkages.append(RetryLinkage(org_id=org_id, **fields))
                case SessionCommitObservationEvent():
                    commit_observations.append(
                        SessionCommitObservation(org_id=org_id, **fields)
                    )
                case _ as unreachable:
                    assert_never(unreachable)
        except ValidationError as exc:
            _record_skip(
                skips, _skip_reason(exc), org_id=org_id, position=position, kind=kind
            )

    return NativeEventsResult(
        decisions=decisions,
        edit_observations=observations,
        rejected_edits=rejected,
        retry_linkages=retry_linkages,
        session_commit_observations=commit_observations,
        skips=skips,
    )
