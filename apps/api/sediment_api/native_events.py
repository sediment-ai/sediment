# SPDX-License-Identifier: AGPL-3.0-or-later
"""First-party Fact ingest for ``POST /v1/events``.

The envelope is strict. Each item is validated on its own, so one malformed
record does not reject its siblings. Deployment tenancy comes from the
caller; a client ``org_id`` is a skip, never a tenant.

``cursor_write_decision_id`` identifies an implicit Cursor Write. The digest
covers the Fact fields after validation, including the deployment ``org_id``
and ``file_path`` (``""`` when the hook omits it). ``occurred_at`` is hook
receipt time and stays out of the digest, so a repeated call keeps one
decision.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    ValidationError,
    field_validator,
)
from sediment_core import (
    AgentHarness,
    DeveloperDecision,
    EditObservation,
    RejectedEdit,
    RepositoryIdentityConflict,
    RetryLinkage,
    SessionCommitObservation,
)
from sediment_core.store import FactStore

from .ingest_envelopes import NativeEventSkipCounts, NativeEventsReceipt

logger = logging.getLogger("sediment.api.events")

MAX_NATIVE_EVENTS = 262144
_MAX_TEXT_BYTES = 256 * 1024
_RECEIVER_ORG = "deployment"
_INT64_MAX = 9223372036854775807
_TEXT_FIELDS = {
    "edit_observation": ("applied_text", "observed_file_text"),
    "rejected_edit": ("proposed",),
}
_COUNT_FIELDS = ("edit_part_index", "external_lines_added", "external_lines_removed")
_CLOSED = ConfigDict(extra="forbid")


class DeveloperDecisionEvent(DeveloperDecision):
    model_config = _CLOSED
    kind: Literal["developer_decision"]
    tool_name: str | None = None


class EditObservationEvent(EditObservation):
    model_config = _CLOSED
    kind: Literal["edit_observation"]


class RejectedEditEvent(RejectedEdit):
    model_config = _CLOSED
    kind: Literal["rejected_edit"]


class RetryLinkageEvent(RetryLinkage):
    model_config = _CLOSED
    kind: Literal["retry_linkage"]


class SessionCommitObservationEvent(SessionCommitObservation):
    model_config = _CLOSED
    kind: Literal["session_commit_observation"]


NativeEvent = Annotated[
    DeveloperDecisionEvent
    | EditObservationEvent
    | RejectedEditEvent
    | RetryLinkageEvent
    | SessionCommitObservationEvent,
    Field(discriminator="kind"),
]
_EVENT_ADAPTER = TypeAdapter(NativeEvent)


class NativeEventsEnvelope(BaseModel):
    model_config = _CLOSED
    schema_version: int
    events: list[JsonValue] = Field(max_length=MAX_NATIVE_EVENTS)

    @field_validator("schema_version", mode="before")
    @classmethod
    def _version(cls, value: object) -> int:
        if type(value) is not int or value != 1:
            raise ValueError("schema_version must be 1")
        return value


@dataclass
class NativeEventPartition:
    decisions: list[DeveloperDecision] = field(default_factory=list)
    edit_observations: list[EditObservation] = field(default_factory=list)
    rejected_edits: list[RejectedEdit] = field(default_factory=list)
    retry_linkages: list[RetryLinkage] = field(default_factory=list)
    session_commit_observations: list[SessionCommitObservation] = field(
        default_factory=list
    )
    invalid_event: int = 0
    client_org_id: int = 0
    oversized_text: int = 0


def cursor_write_decision_id(fact: DeveloperDecision, tool_name: str) -> str:
    """Deterministic id for an implicit Cursor Write acceptance."""
    payload = json.dumps(
        [
            fact.org_id,
            fact.agent_harness.value,
            fact.session_id,
            fact.call_id,
            fact.file_path,
            fact.accepted,
            fact.explicit,
            fact.interaction_mode.value,
            tool_name,
        ],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return "cursor-write-v1:" + hashlib.sha256(payload.encode("ascii")).hexdigest()


def _count_or_none(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0 or value > _INT64_MAX:
        return None
    return value


def _prepare_event(raw: dict[str, JsonValue]) -> dict[str, JsonValue]:
    data = {key: item for key, item in raw.items() if key != "captured_at"}
    user = data.get("user_id")
    if "user_id" in data and (not isinstance(user, str) or not user.strip()):
        data["user_id"] = None
    if data.get("kind") == "edit_observation":
        for key in _COUNT_FIELDS:
            if key in data:
                data[key] = _count_or_none(data[key])
    data["org_id"] = _RECEIVER_ORG
    return data


def _utf8_size(value: str) -> int:
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError:
        return len(value.encode("utf-8", "surrogatepass"))


def _text_oversized(raw: dict[str, JsonValue]) -> bool:
    kind = raw.get("kind")
    names = _TEXT_FIELDS.get(kind) if isinstance(kind, str) else None
    if names is None:
        return False
    return any(
        isinstance(raw.get(name), str) and _utf8_size(raw[name]) > _MAX_TEXT_BYTES
        for name in names
    )


def _materialize(
    event: NativeEvent, org_id: str
) -> (
    DeveloperDecision
    | EditObservation
    | RejectedEdit
    | RetryLinkage
    | SessionCommitObservation
):
    exclude = {"kind"}
    if isinstance(event, DeveloperDecisionEvent):
        exclude.add("tool_name")
    dumped = event.model_dump(exclude=exclude)
    dumped["org_id"] = org_id
    if isinstance(event, DeveloperDecisionEvent):
        fact = DeveloperDecision.model_validate(dumped)
        if (
            fact.agent_harness is AgentHarness.CURSOR
            and event.tool_name == "Write"
            and fact.accepted
            and not fact.explicit
            and fact.call_id is not None
        ):
            fact = fact.model_copy(
                update={"decision_id": cursor_write_decision_id(fact, "Write")}
            )
        return fact
    if isinstance(event, EditObservationEvent):
        return EditObservation.model_validate(dumped)
    if isinstance(event, RejectedEditEvent):
        return RejectedEdit.model_validate(dumped)
    if isinstance(event, RetryLinkageEvent):
        return RetryLinkage.model_validate(dumped)
    return SessionCommitObservation.model_validate(dumped)


def _classify(raw: JsonValue, org_id: str, partition: NativeEventPartition) -> None:
    if not isinstance(raw, dict):
        partition.invalid_event += 1
        return
    if "org_id" in raw:
        partition.client_org_id += 1
        return
    if _text_oversized(raw):
        partition.oversized_text += 1
        return
    try:
        event = _EVENT_ADAPTER.validate_python(_prepare_event(raw))
    except ValidationError:
        partition.invalid_event += 1
        return
    fact = _materialize(event, org_id)
    if isinstance(fact, DeveloperDecision):
        partition.decisions.append(fact)
    elif isinstance(fact, EditObservation):
        partition.edit_observations.append(fact)
    elif isinstance(fact, RejectedEdit):
        partition.rejected_edits.append(fact)
    elif isinstance(fact, RetryLinkage):
        partition.retry_linkages.append(fact)
    else:
        partition.session_commit_observations.append(fact)


def partition_native_events(
    events: list[JsonValue], *, org_id: str
) -> NativeEventPartition:
    """Classify one authenticated batch without writing it."""
    partition = NativeEventPartition()
    for raw in events:
        _classify(raw, org_id, partition)
    return partition


def _skip_counts(partition: NativeEventPartition) -> NativeEventSkipCounts:
    return NativeEventSkipCounts(
        invalid_event=partition.invalid_event,
        client_org_id=partition.client_org_id,
        oversized_text=partition.oversized_text,
    )


def accept_native_events(
    envelope: NativeEventsEnvelope, store: FactStore, *, org_id: str
) -> NativeEventsReceipt:
    """Validate every item, then store the Facts that pass.

    Decisions share one transaction. Each other Fact commits on its own, so a
    later database failure can leave a committed prefix that replay dedups.
    The receipt log is emitted only after every write succeeds.
    """
    partition = partition_native_events(envelope.events, org_id=org_id)
    stored_flags = list(store.store_decisions(partition.decisions))
    for observation in partition.edit_observations:
        stored_flags.append(store.store_edit_observation(observation))
    for rejected in partition.rejected_edits:
        stored_flags.append(store.store_rejected_edit(rejected))
    for linkage in partition.retry_linkages:
        stored_flags.append(store.store_retry_linkage(linkage))
    for observation in partition.session_commit_observations:
        try:
            stored_flags.append(store.store_session_commit_observation(observation))
        except RepositoryIdentityConflict:
            partition.invalid_event += 1
            logger.warning(
                "native_event_skipped",
                extra={
                    "reason": "invalid_event",
                    "kind": "session_commit_observation",
                },
            )
    stored = sum(stored_flags)
    duplicates = len(stored_flags) - stored
    skipped = _skip_counts(partition)
    logger.info(
        "native_events_received org_id=%s events=%d stored=%d duplicates=%d skipped=%s",
        org_id,
        len(envelope.events),
        stored,
        duplicates,
        json.dumps(skipped.__dict__, sort_keys=True),
        extra={
            "org_id": org_id,
            "events": len(envelope.events),
            "stored": stored,
            "duplicates": duplicates,
            "skipped": skipped.__dict__,
        },
    )
    return NativeEventsReceipt(
        schema_version=1,
        stored=stored,
        duplicates=duplicates,
        skipped=skipped,
    )
