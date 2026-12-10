# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Pure schema and validation for native first-party Fact events (``POST /v1/events``).

No I/O, no FastAPI, no Settings dependency: ``apps/api/sediment_api/routers/events.py``
handles HTTP, auth, and storage while this module owns the strict Pydantic
discriminated union and per-item fail-soft conversion to core Fact models.
"""

from __future__ import annotations

import hashlib
import json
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
    CommitSha,
    DeveloperDecision,
    EditObservation,
    ForgeHost,
    ForgeProvider,
    InteractionMode,
    NonEmptyId,
    ProviderRepositoryId,
    RejectedEdit,
    RequiredRepoSlug,
    RetryLinkage,
    ScalarIdentity,
    SessionCommitObservation,
    UtcRepresentableDatetime,
)

logger = logging.getLogger("sediment.capture.events")

MAX_EVENTS_PER_BATCH = 5000
MAX_TEXT_BYTES = 256 * 1024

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
    REPOSITORY_IDENTITY_CONFLICT = "repository_identity_conflict"


def _bounded_text(value: str) -> str:
    if len(value.encode("utf-8", "replace")) > MAX_TEXT_BYTES:
        raise PydanticCustomError("oversized_text", "text exceeds 256 KiB UTF-8 limit")
    return value


def _non_empty_file_path(value: str) -> str:
    if not value:
        raise ValueError("file_path must be non-empty")
    return value


def _stripped_file_path(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("retry linkage file path must be non-empty")
    return value


def _absent_optional_id(value: object) -> object:
    """A blank or non-string optional id is absent, not a failed Fact."""
    if not isinstance(value, str):
        return None
    return value.strip() or None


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
BoundedInt = Annotated[int, Field(ge=0, le=2**63 - 1, strict=True)]
OptionalUserId = Annotated[NonEmptyId | None, BeforeValidator(_absent_optional_id)]
OptionalCount = Annotated[BoundedInt | None, BeforeValidator(_absent_optional_count)]
RequiredFilePath = Annotated[ScalarIdentity, AfterValidator(_non_empty_file_path)]
RetryFilePath = Annotated[ScalarIdentity, AfterValidator(_stripped_file_path)]


class _EventModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: NonEmptyId


class _AgentEventModel(_EventModel):
    user_id: OptionalUserId = None
    agent_harness: AgentHarness
    occurred_at: UtcRepresentableDatetime


class DeveloperDecisionEvent(_AgentEventModel):
    """One Developer decision emitted by a first-party capture client."""

    kind: Literal["developer_decision"]
    file_path: ScalarIdentity = ""
    accepted: bool = Field(strict=True)
    explicit: bool = Field(strict=True)
    interaction_mode: InteractionMode = InteractionMode.AGENT
    call_id: NonEmptyId | None = None
    tool_name: ScalarIdentity | None = None
    commit_sha: CommitSha | None = None


class EditObservationEvent(_AgentEventModel):
    """One applied edit text pair captured at Session end (ADR 0007)."""

    kind: Literal["edit_observation"]
    file_path: RequiredFilePath
    call_id: NonEmptyId
    tool_name: ScalarIdentity | None = None
    applied_text: BoundedText
    observed_file_text: BoundedText
    edit_part_index: OptionalCount = None
    external_lines_added: OptionalCount = None
    external_lines_removed: OptionalCount = None


class RejectedEditEvent(_AgentEventModel):
    """One developer-refused edit proposal captured at Session end (ADR 0007)."""

    kind: Literal["rejected_edit"]
    file_path: RequiredFilePath
    call_id: NonEmptyId
    tool_name: ScalarIdentity | None = None
    proposed: BoundedText


class RetryLinkageEvent(_AgentEventModel):
    """One rejected edit call and the accepted retry that followed it."""

    kind: Literal["retry_linkage"]
    file_path: RetryFilePath
    tool_name: Literal["Edit", "Write"]
    rejected_call_id: NonEmptyId
    accepted_call_id: NonEmptyId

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
    source_push_id: NonEmptyId
    repository_provider: ForgeProvider | None = None
    repository_host: ForgeHost | None = None
    repository_id: ProviderRepositoryId | None = None

    @model_validator(mode="after")
    def _require_complete_repository_identity(self) -> SessionCommitObservationEvent:
        present = (
            self.repository_provider is not None,
            self.repository_host is not None,
            self.repository_id is not None,
        )
        if any(present) and not all(present):
            raise ValueError("repository identity must be wholly present or absent")
        return self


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


def _raw_tool(tool_name: str | None) -> dict[str, object]:
    return {"tool_name": tool_name} if tool_name is not None else {}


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


def _decision_fact(event: DeveloperDecisionEvent, *, org_id: str) -> DeveloperDecision:
    fact = DeveloperDecision(
        org_id=org_id,
        raw=_raw_tool(event.tool_name),
        **event.model_dump(exclude={"kind", "tool_name"}),
    )
    if (
        fact.agent_harness is AgentHarness.CURSOR
        and event.tool_name == "Write"
        and fact.accepted
        and not fact.explicit
        and fact.call_id is not None
    ):
        identity = (
            fact.org_id,
            fact.agent_harness.value,
            fact.session_id,
            fact.call_id,
            fact.file_path,
            fact.accepted,
            fact.explicit,
            fact.interaction_mode.value,
            "Write",
        )
        encoded = json.dumps(identity, separators=(",", ":")).encode("ascii")
        fact = fact.model_copy(
            update={
                "decision_id": "cursor-write-v1:" + hashlib.sha256(encoded).hexdigest()
            }
        )
    return fact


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
        except ValidationError as exc:
            reason = (
                EventSkipReason.OVERSIZED_TEXT
                if any(err.get("type") == "oversized_text" for err in exc.errors())
                else EventSkipReason.INVALID_EVENT
            )
            _record_skip(skips, reason, org_id=org_id, position=position, kind=kind)
            continue

        match event:
            case DeveloperDecisionEvent():
                decisions.append(_decision_fact(event, org_id=org_id))
            case EditObservationEvent():
                observations.append(
                    EditObservation(
                        org_id=org_id,
                        raw=_raw_tool(event.tool_name),
                        **event.model_dump(exclude={"kind", "tool_name"}),
                    )
                )
            case RejectedEditEvent():
                rejected.append(
                    RejectedEdit(
                        org_id=org_id,
                        raw=_raw_tool(event.tool_name),
                        **event.model_dump(exclude={"kind", "tool_name"}),
                    )
                )
            case RetryLinkageEvent():
                retry_linkages.append(
                    RetryLinkage(org_id=org_id, **event.model_dump(exclude={"kind"}))
                )
            case SessionCommitObservationEvent():
                commit_observations.append(
                    SessionCommitObservation(
                        org_id=org_id, **event.model_dump(exclude={"kind"})
                    )
                )
            case _ as unreachable:
                assert_never(unreachable)

    return NativeEventsResult(
        decisions=decisions,
        edit_observations=observations,
        rejected_edits=rejected,
        retry_linkages=retry_linkages,
        session_commit_observations=commit_observations,
        skips=skips,
    )
