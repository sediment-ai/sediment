# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Translate external vendor OTLP/JSON *log* exports from coding agents into Facts.
Copilot Chat records become ``DeveloperDecision`` and ``VendorRetentionObservation``
Facts. Claude Code and Codex report a tool call as two events, and each one
becomes its own ``ToolCallObservation`` (ADR 0033). Committed sanitized fixtures
cover Claude Code 2.1.200, Copilot Chat, and Codex CLI 0.142.5 wire payloads.
First-party Sediment clients post native typed JSON to ``POST /v1/events`` instead
of wrapping Facts inside OTLP envelopes.

Pure payload→fact translation — no I/O, no storage, no matching or attribution
at ingest (ADR 0001). ``org_id`` and ``client_id`` arrive as parameters: the
payload's own org attributes are untrusted and never read for tenancy; binding
the tenant and the credential is the route's job.

``parse_otlp_logs`` walks the envelope once and returns the translated Facts with
record and container counts. Each translator filters by event name, and one
malformed record never sinks the batch. A record counts as translated when it
emits a Fact.

Record counts partition every supplied ``logRecords`` list entry: translated
(one or more Facts), untranslated (an object emitting none), or malformed
(not an object). The envelope walker counts non-list repeated fields and
non-object resource/scope entries separately as malformed containers, without
guessing how many records they hide. Missing repeated fields mean empty lists.

Decision records require two fields:

  - ``occurred_at`` maps from the record's ``timeUnixNano`` (Codex:
    ``observedTimeUnixNano`` fallback) and is part of the dedup key — a
    record with no parseable event time is skipped with a warning, never
    backfilled from ingest time (that would break redelivery collapse).
  - ``session_id`` comes from OTel ``session.id`` / ``conversation.id``.
    Placeholder session ids are banned (ADR 0002): a record without one is a
    capture bug to surface, so it is skipped with a warning, not stored as
    "unknown".
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from pydantic import TypeAdapter, ValidationError

from sediment_core import (
    AgentHarness,
    CallRefKind,
    DecisionVerdictKind,
    DeveloperDecision,
    InteractionMode,
    NonEmptyScalar,
    ToolCallObservation,
    ToolCallPhase,
    VendorRetentionMetric,
    VendorRetentionObservation,
    normalize_commit_sha,
    trim_identity,
)

from .session_identity import canonical_user_id

logger = logging.getLogger("sediment.capture.otlp")

TranslatedFact = DeveloperDecision | VendorRetentionObservation


def _call_reference(kind: CallRefKind, value: object) -> dict[str, str]:
    """Reference fields for a nullable ID, or none of them when it's absent.

    Each translator states the namespace that its source documents.
    """
    identifier = _id_or_none(value)
    return (
        {} if identifier is None else {"call_ref_kind": kind, "call_ref_id": identifier}
    )


def _verdict(*, accepted: bool, human: bool) -> DecisionVerdictKind:
    """Never report an automatic verdict as a person's."""
    if human:
        return (
            DecisionVerdictKind.EXPLICIT_ACCEPT
            if accepted
            else DecisionVerdictKind.EXPLICIT_REJECT
        )
    return (
        DecisionVerdictKind.IMPLICIT_APPLY
        if accepted
        else DecisionVerdictKind.POLICY_DENY
    )


# OTLP attribute keys (record scope unless noted).
_FILE = "copilot_chat.file.relative_path"
_COMMIT = "github.copilot.git.commit_sha"
_SESSION = "session.id"  # Copilot: resource scope; Claude Code: record scope
_USER = "user.id"  # resource scope (from OTEL_RESOURCE_ATTRIBUTES, if set)
# Account metadata is excluded from all vendors’ raw provenance.
# Explicit user.id and the captured source content remain evidence.
_ACCOUNT_IDENTITY_ATTRS = frozenset(
    {"user.email", "user.account_id", "user.account_uuid"}
)


def _as_list(value: object) -> list[object]:
    """OTLP input is untrusted — coerce a missing/non-list field to []."""
    return value if isinstance(value, list) else []


def _scalar(value: object) -> object:
    """Unwrap an OTLP AnyValue to a Python scalar; keep raw for arrays/kvlists."""
    if not isinstance(value, dict):
        return value
    for key in ("stringValue", "boolValue", "doubleValue"):
        if key in value:
            return value[key]
    if "intValue" in value:  # OTLP/JSON encodes int64 as a string
        raw_int = value["intValue"]
        if isinstance(raw_int, bool):
            return raw_int
        try:
            return int(raw_int)
        except (TypeError, ValueError, OverflowError):
            return raw_int
    return value


def _attrs(items: object) -> dict[str, object]:
    """Flatten an OTLP attribute list to {key: scalar}, tolerating junk.

    Skips any item that isn't a ``{"key": <str>, "value": ...}`` dict so one
    malformed attribute can't raise out of the per-record handling — a
    non-string (possibly unhashable) crafted key must be dropped, not raise
    TypeError at insertion.
    """
    out: dict[str, object] = {}
    for item in _as_list(items):
        if isinstance(item, dict) and isinstance(item.get("key"), str):
            out[item["key"]] = _scalar(item.get("value", {}))
    return out


def _occurred_at(time_unix_nano: object) -> datetime | None:
    return _event_time(time_unix_nano, split=False)[0]


def _event_time(
    time_unix_nano: object, *, split: bool = True
) -> tuple[datetime | None, int]:
    """Map an OTLP timestamp to event time; None when absent or unparseable.

    Zero is proto3's "unset" (Codex serializes it as the string "0"), so
    non-positive values are unset — never the 1970 epoch, which would corrupt
    the dedup key occurred_at is part of. OverflowError/OSError from a
    crafted out-of-range value must skip the record, not sink the batch.
    """
    if isinstance(time_unix_nano, bool):  # bool is an int; True → epoch+1ns
        return None, 0
    try:
        nanos = int(time_unix_nano)
        if nanos <= 0:
            return None, 0
        if not split:
            # Preserve the existing Copilot natural key on redelivery.
            return datetime.fromtimestamp(nanos / 1_000_000_000, tz=UTC), 0
        seconds, fraction = divmod(nanos, 1_000_000_000)
        micros, remainder = divmod(fraction, 1000)
        return datetime.fromtimestamp(seconds, tz=UTC).replace(
            microsecond=micros
        ), remainder
    except (TypeError, ValueError, OverflowError, OSError):
        return None, 0


def _id_or_none(value: object) -> str | None:
    """A nullable join id: non-string or blank degrades to None — absent,
    never a padded id that raises NonEmptyId at the schema and sinks the whole
    record. A required ID keeps the record-level skip."""
    value = _str_or_none(value)
    if value is None:
        return None
    return trim_identity(value) or None


def _str_or_none(value: object) -> str | None:
    """Non-empty str or None. OTLP attr values are untrusted: an intValue
    where a string belongs must degrade (fallback / None / skip-with-trail),
    never raise at fact construction."""
    return value if isinstance(value, str) and value else None


def _required(value: object, field: str, source: str, org_id: str) -> object | None:
    """Gate a mandatory identity field: a missing/empty/junk value means the
    record is skipped (with a trail) — never papered over with a placeholder
    (ADR 0002) or backfilled (occurred_at is part of the dedup key)."""
    if value:
        return value
    logger.warning(
        "otlp_record_missing_%s", field, extra={"org_id": org_id, "source": source}
    )
    return None


def _iter_records(
    payload: dict[str, object], *, counts: Counter[str]
) -> Iterator[tuple[dict[str, object], dict[str, object]]]:
    """Walk the OTLP envelope once."""

    def items(container: dict[str, object], key: str) -> list[object]:
        value = container.get(key, [])
        if not isinstance(value, list):
            counts["malformed_containers"] += 1
            return []
        return value

    for resource_logs in items(payload, "resourceLogs"):
        if not isinstance(resource_logs, dict):
            counts["malformed_containers"] += 1
            continue
        resource_obj = resource_logs.get("resource")
        resource = _attrs(
            resource_obj.get("attributes") if isinstance(resource_obj, dict) else None
        )
        for scope_logs in items(resource_logs, "scopeLogs"):
            if not isinstance(scope_logs, dict):
                counts["malformed_containers"] += 1
                continue
            for record in items(scope_logs, "logRecords"):
                if isinstance(record, dict):
                    yield resource, record
                else:
                    counts["records_malformed"] += 1


def _body(record: dict[str, object]) -> str:
    """The record body as a string; the discriminator for every wire that
    namespaces its event name there rather than in an attribute."""
    value = _scalar(record.get("body"))
    return value if isinstance(value, str) else ""


def _outcome(
    event_name: str, attrs: dict[str, object]
) -> tuple[DecisionVerdictKind, InteractionMode] | None:
    """Return the verdict and interaction mode for a Copilot decision."""
    if event_name == "copilot_chat.edit.feedback":
        outcome = attrs.get("outcome")
        if outcome not in ("accepted", "rejected"):
            return None  # e.g. "saved" — not an accept/reject decision
        interaction_mode = (
            InteractionMode.INLINE
            if attrs.get("edit_surface") == "inline_chat"
            else InteractionMode.AGENT
        )
        return _verdict(accepted=outcome == "accepted", human=True), interaction_mode
    if event_name == "copilot_chat.inline.done":
        accepted = attrs.get("accepted")
        if not isinstance(accepted, bool):  # untrusted: require a real bool
            return None
        return _verdict(accepted=accepted, human=True), InteractionMode.INLINE
    return None


_COPILOT_METRICS = {
    "survival_rate_four_gram": VendorRetentionMetric.FOUR_GRAM_SYMMETRIC,
    "survival_rate_no_revert": VendorRetentionMetric.NO_REVERT,
}


def _in_range(value: object, upper: float) -> int | float | None:
    """A finite number in ``[0, upper]``, or None.

    ``json.loads`` accepts ``NaN`` and ``Infinity``, and a huge integer
    overflows a float comparison or a BIGINT. One bad field must not sink its
    record, let alone the batch.
    """
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value if 0 <= value <= upper else None


def _copilot_facts(
    payload: Sequence[_Record], *, org_id: str, _translated_records: set[int]
) -> list[TranslatedFact]:
    """Feedback records are decisions. Survival records only report scores."""
    facts: list[TranslatedFact] = []
    for position, (resource, record) in enumerate(payload):
        attrs = _attrs(record.get("attributes"))
        name = _str_or_none(attrs.get("event.name"))
        survival = name == "copilot_chat.edit.survival"
        outcome = _outcome(name or "", attrs)
        if not survival and outcome is None:
            continue
        file_path = _required(
            _id_or_none(attrs.get(_FILE)), "file_path", "copilot", org_id
        )
        session = _required(
            _id_or_none(resource.get(_SESSION)), "session", "copilot", org_id
        )
        occurred = _occurred_at(record.get("timeUnixNano"))
        if (
            not file_path
            or not session
            or (not survival and not _required(occurred, "time", "copilot", org_id))
        ):
            continue
        common = dict(
            org_id=org_id,
            agent_harness=AgentHarness.COPILOT,
            session_id=session,
            user_id=canonical_user_id(resource.get(_USER)),
            file_path=file_path,
            occurred_at=occurred,
            raw=_scrub_record(record),
            **_call_reference("model_call", attrs.get("request_id")),
        )
        before = len(facts)
        try:
            if survival:
                if "call_ref_id" not in common:
                    logger.warning(
                        "otlp_retention_missing_call_ref",
                        extra={"org_id": org_id, "source": "copilot"},
                    )
                    continue
                window = _in_range(attrs.get("time_delay_ms"), 2**63 - 1)
                for field, metric in _COPILOT_METRICS.items():
                    score = _in_range(attrs.get(field), 1.0)
                    if score is not None:
                        facts.append(
                            VendorRetentionObservation(
                                **common,
                                metric_kind=metric,
                                score=float(score),
                                observation_delay_ms=window
                                if type(window) is int
                                else None,
                            )
                        )
            elif outcome is not None:
                commit_sha = _str_or_none(attrs.get(_COMMIT))
                if commit_sha:
                    try:
                        commit_sha = normalize_commit_sha(commit_sha)
                    except ValueError:
                        logger.warning(
                            "copilot_invalid_commit_sha", extra={"org_id": org_id}
                        )
                        commit_sha = None
                facts.append(
                    DeveloperDecision(
                        **common,
                        verdict_kind=outcome[0],
                        interaction_mode=outcome[1],
                        commit_sha=commit_sha,
                    )
                )
            if len(facts) > before:
                _translated_records.add(position)
        except ValidationError:
            logger.warning(
                "otlp_record_invalid",
                extra={
                    "org_id": org_id,
                    "record_position": position,
                    "source": "copilot",
                },
            )
    return facts


_CC_DECISION = "claude_code.tool_decision"
_CC_RESULT = "claude_code.tool_result"
# MultiEdit no longer exists as a tool in Claude Code 2.x (wire-verified) but is
# kept for older clients; NotebookEdit's input uses notebook_path, not file_path.
_CC_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
# decision "source" values where a human decided at the permission prompt.
# config (allowedTools / acceptEdits / bypassPermissions) and hook are automatic.
_CC_EXPLICIT_SOURCES = frozenset(
    {"user_permanent", "user_temporary", "user_abort", "user_reject"}
)
# Classifier denials have their own verdict. Skip unknown sources and
# log them so changes to the wire vocabulary are visible.
_CC_IMPLICIT_SOURCES = frozenset({"config", "hook"})


def _cc_file_path(result_attrs: dict[str, object]) -> str | None:
    """Recover file_path from a tool_result's serialized ``tool_input``.

    Requires OTEL_LOG_TOOL_DETAILS=1 on the client. Long attribute values are
    truncated in-place ("…[N chars]") but the JSON stays valid and file_path
    survives (wire-verified); a path we can't parse is absent.
    """
    tool_input = result_attrs.get("tool_input")
    if not isinstance(tool_input, str):
        return None
    try:
        parsed = json.loads(tool_input)
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    return _str_or_none(parsed.get("file_path") or parsed.get("notebook_path"))


def _scrub_record(record: dict[str, object]) -> dict[str, object]:
    """Copy a raw OTLP record without its account identity attributes."""
    attrs = record.get("attributes")
    if not isinstance(attrs, list):
        return dict(record)
    return {
        **record,
        "attributes": [
            item
            for item in attrs
            if not (
                isinstance(item, dict)
                and isinstance(item.get("key"), str)
                and item["key"] in _ACCOUNT_IDENTITY_ATTRS
            )
        ],
    }


type _Record = tuple[dict[str, object], dict[str, object]]
_FILE_NAME = TypeAdapter(NonEmptyScalar)


def _without(record: dict[str, object], key: str) -> dict[str, object]:
    """Copy a scrubbed record without one attribute that another field stores."""
    attrs = record.get("attributes")
    if not isinstance(attrs, list):
        return record
    return {
        **record,
        "attributes": [
            item
            for item in attrs
            if not (isinstance(item, dict) and item.get("key") == key)
        ],
    }


def _named_files(paths: Iterable[str], source: str, org_id: str) -> list[str]:
    """Keep the paths that a Fact can hold. One bad name can't sink its siblings."""
    named = []
    for path in paths:
        try:
            named.append(_FILE_NAME.validate_python(path))
        except ValidationError:
            logger.warning(
                "otlp_result_invalid_path", extra={"org_id": org_id, "source": source}
            )
    return named


def _skip(
    message: str, source: str, org_id: str, position: int, value: object, **extra
) -> None:
    """Leave a trail for a discriminator that no translator documents."""
    logger.warning(
        message,
        extra={
            "org_id": org_id,
            "source": source,
            "record_position": position,
            "reason": "unsupported_discriminator"
            if isinstance(value, str)
            else "malformed_discriminator",
            **extra,
        },
    )


def _claude_verdict(attrs: dict[str, object], org_id: str, position: int):
    decision, source = attrs.get("decision"), attrs.get("source")
    call = _str_or_none(attrs.get("tool_use_id"))
    if not isinstance(decision, str) or decision not in ("accept", "reject"):
        _skip(
            "otlp_record_unknown_decision",
            "claude-code",
            org_id,
            position,
            decision,
            call_id=call,
            decision=decision,
        )
        return None
    if isinstance(source, str):
        if decision == "reject" and source in ("auto_classifier", "auto_reviewer"):
            return DecisionVerdictKind.AUTO_CLASSIFIER_DENY
        explicit = source in _CC_EXPLICIT_SOURCES
        if explicit or source in _CC_IMPLICIT_SOURCES:
            return _verdict(accepted=decision == "accept", human=explicit)
    _skip(
        "otlp_record_unknown_source",
        "claude-code",
        org_id,
        position,
        source,
        call_id=call,
        decision_source=source,
    )
    return None


def _claude_input(
    attrs: dict[str, object], record: dict[str, object]
) -> tuple[str | None, list[str], dict[str, object]]:
    path = _cc_file_path(attrs)
    return (
        _str_or_none(attrs.get("tool_input")),
        [path] if path else [],
        _without(_scrub_record(record), "tool_input"),
    )


# Codex CLI wires (captured live against Codex 0.142.5). Unlike Claude Code,
# the namespaced name is a record ATTRIBUTE ("codex.tool_decision"), not the
# body. Two wire-format details the translator must handle (both
# would otherwise corrupt or drop every Codex decision):
#   - ``source`` is Capitalized on the wire ("Config"/"User"), so compare
#     case-folded;
#   - ``timeUnixNano`` is "0" — the real time is in ``observedTimeUnixNano`` —
#     and occurred_at must never collapse to the 1970 epoch (it is part of the
#     dedup key), so we fall back to the observed time.
_CX_DECISION = "codex.tool_decision"
_CX_RESULT = "codex.tool_result"
_CX_CONV = "conversation.id"
_CX_PATCH_TOOL = "apply_patch"
_CX_SHELL_TOOL = "exec_command"
# The terminal verdicts the apply_patch path emits (codex-rs ReviewDecision
# to_opaque_string). Non-terminal variants — "timed_out" (auto-review
# timeout), execpolicy/MCP/network amendments — are not routine for edit
# tools, so they skip with otlp_record_unknown_decision, not a quiet-list.
_CX_ACCEPT = frozenset({"approved", "approved_for_session"})
_CX_REJECT = frozenset({"denied", "abort"})
# codex-rs ToolDecisionSource::AutomatedReviewer, casefolded.
_CX_REVIEWER = "automatedreviewer"


# All that a shell command without a patch leaves behind. Its text and output
# were never evidence of an edit.
_CX_CALL_ATTRS = frozenset(
    {"event.name", "event.timestamp", "tool_name", _CX_CONV, "call_id", "success"}
)


def _cx_scrub(attrs: dict[str, object]) -> dict[str, object]:
    """Drop per-developer PII from a flattened attrs dict for the ``raw`` field.

    ``raw`` is opaque audit provenance; it must honour the same privacy promise
    as the extracted fields.
    """
    return {k: v for k, v in attrs.items() if k not in _ACCOUNT_IDENTITY_ATTRS}


def _files_from_v4a(arguments: object) -> list[str]:
    """Extract file paths from an apply_patch V4A diff (``tool_result.arguments``).

    Paths follow the ``*** Add/Update/Delete File: <path>`` markers, matched
    at column 0 only: V4A body lines are prefixed (space for context, +/- for
    edits), so a stripped match would fabricate phantom paths out of patched
    content that merely quotes a marker. Order is preserved and duplicates
    collapsed; a non-string or path-less diff yields ``[]`` (the caller then
    emits one path-less decision).
    """
    if not isinstance(arguments, str):
        return []
    markers = ("*** Update File: ", "*** Add File: ", "*** Delete File: ")
    paths: list[str] = []
    for line in arguments.splitlines():
        for marker in markers:
            if line.startswith(marker):
                path = line[len(marker) :].strip()
                if path and path not in paths:
                    paths.append(path)
                break
    return paths


def _v4a_from_shell_arguments(arguments: object) -> str | None:
    """Return a V4A diff from an ``exec_command`` apply_patch invocation.

    OpenAI-compatible providers can expose Codex's patch operation through the
    shell tool. Match only a command whose first nonblank line invokes
    ``apply_patch`` with a heredoc. A command that mentions or prints patch text
    is not an edit decision.
    """
    if not isinstance(arguments, str):
        return None
    try:
        parsed = json.loads(arguments)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    command = parsed.get("cmd")
    if not isinstance(command, str):
        return None
    lines = command.strip().splitlines()
    match = (
        re.fullmatch(r"""apply_patch\s+<<-?\s*(['"]?)(\w+)\1""", lines[0])
        if lines
        else None
    )
    if not match or len(lines) < 5:
        return None
    if "<<-" in lines[0]:
        lines = [line.lstrip("\t") for line in lines]
    if lines[-1] != match[2] or match[2] in lines[1:-1]:
        return None
    if lines[1] != "*** Begin Patch" or lines[-2] != "*** End Patch":
        return None
    return "\n".join(lines[1:-1])


def _codex_verdict(attrs: dict[str, object], org_id: str, position: int):
    decision, source = attrs.get("decision"), attrs.get("source")
    call = _str_or_none(attrs.get("call_id"))
    accepted = isinstance(decision, str) and decision in _CX_ACCEPT
    if not accepted and not (isinstance(decision, str) and decision in _CX_REJECT):
        # An unknown verdict is never guessed.
        _skip(
            "otlp_record_unknown_decision",
            "codex",
            org_id,
            position,
            decision,
            call_id=call,
            decision=decision,
        )
        return None
    kind = source.casefold() if isinstance(source, str) else None
    if kind == _CX_REVIEWER and not accepted:
        return DecisionVerdictKind.AUTO_CLASSIFIER_DENY
    if kind in (_CX_REVIEWER, "user", "config", "hook"):
        return _verdict(accepted=accepted, human=kind == "user")
    _skip(
        "otlp_record_unknown_source",
        "codex",
        org_id,
        position,
        source,
        call_id=call,
        decision_source=source,
    )
    return None


def _codex_input(
    attrs: dict[str, object], record: dict[str, object]
) -> tuple[str | None, list[str], dict[str, object]]:
    """Keep a patch and its files. Any other shell command leaves no content."""
    arguments = _str_or_none(attrs.get("arguments"))
    patch: object = arguments
    if attrs.get("tool_name") == _CX_SHELL_TOOL:
        patch = _v4a_from_shell_arguments(arguments)
    files = _files_from_v4a(patch)
    if attrs.get("tool_name") == _CX_SHELL_TOOL and not files:
        return None, [], {k: v for k, v in attrs.items() if k in _CX_CALL_ATTRS}
    raw = _cx_scrub(attrs)
    raw.pop("arguments", None)
    return arguments, files, raw


@dataclass(frozen=True)
class _Wire:
    """How one harness spells the two halves of a tool call."""

    harness: AgentHarness
    decision: str
    result: str
    session: str
    call: str
    tools: frozenset[str]
    # The namespaced event name is the record body, or else ``event.name``.
    name_in_body: bool
    verdict: Callable[[dict[str, object], str, int], DecisionVerdictKind | None]
    tool_input: Callable[
        [dict[str, object], dict[str, object]],
        tuple[str | None, list[str], dict[str, object]],
    ]


_WIRES = (
    _Wire(
        AgentHarness.CLAUDE_CODE,
        _CC_DECISION,
        _CC_RESULT,
        _SESSION,
        "tool_use_id",
        _CC_EDIT_TOOLS,
        True,
        _claude_verdict,
        _claude_input,
    ),
    _Wire(
        AgentHarness.CODEX,
        _CX_DECISION,
        _CX_RESULT,
        _CX_CONV,
        "call_id",
        frozenset({_CX_PATCH_TOOL, _CX_SHELL_TOOL}),
        False,
        _codex_verdict,
        _codex_input,
    ),
)


def _tool_call_half(
    wire: _Wire,
    position: int,
    resource: dict[str, object],
    record: dict[str, object],
    attrs: dict[str, object],
    *,
    org_id: str,
    client_id: str,
) -> ToolCallObservation | None:
    """Translate one half on its own. Matching belongs to a Derivation."""
    source = wire.harness.value
    is_result = (_body(record) if wire.name_in_body else attrs["event.name"]) == (
        wire.result
    )
    tool = attrs.get("tool_name")
    if (
        is_result
        and tool is None
        and wire.harness is AgentHarness.CODEX
        and _files_from_v4a(attrs.get("arguments"))
    ):
        tool = _CX_PATCH_TOOL
    if not isinstance(tool, str) or tool not in wire.tools:
        if not is_result:
            logger.info(
                "otlp_record_unsupported_tool",
                extra={
                    "org_id": org_id,
                    "source": source,
                    "record_position": position,
                    "reason": "unsupported_discriminator"
                    if isinstance(tool, str)
                    else "malformed_discriminator",
                },
            )
        return None
    call = _id_or_none(attrs.get(wire.call))
    if is_result and call is None:
        # No verdict can ever name it.
        logger.warning(
            "otlp_result_missing_call_ref", extra={"org_id": org_id, "source": source}
        )
        return None
    verdict = None if is_result else wire.verdict(attrs, org_id, position)
    if not is_result and verdict is None:
        return None
    # Codex sends zero as timeUnixNano and its real time as the observed one.
    occurred, remainder = _event_time(record.get("timeUnixNano"))
    if occurred is None and wire.harness is AgentHarness.CODEX:
        occurred, remainder = _event_time(record.get("observedTimeUnixNano"))
    if not is_result and not _required(occurred, "time", source, org_id):
        return None
    session = _required(
        _id_or_none(attrs.get(wire.session)) or _id_or_none(resource.get(wire.session)),
        "session",
        source,
        org_id,
    )
    if session is None:
        return None
    text, files = None, []
    if is_result:
        text, files, raw = wire.tool_input({**attrs, "tool_name": tool}, record)
        files = _named_files(files, source, org_id)
    elif wire.name_in_body:
        raw = _scrub_record(record)
    elif tool == _CX_SHELL_TOOL:
        raw = {
            k: v
            for k, v in attrs.items()
            if k in _CX_CALL_ATTRS or k in ("decision", "source")
        }
    else:
        raw = _cx_scrub(attrs)
    try:
        return ToolCallObservation(
            org_id=org_id,
            session_id=session,
            # The resource user comes from OTEL_RESOURCE_ATTRIBUTES. Claude Code's
            # record user is an anonymous hash of the installation.
            user_id=canonical_user_id(resource.get(_USER))
            or canonical_user_id(attrs.get(_USER)),
            agent_harness=wire.harness,
            client_id=client_id,
            phase=ToolCallPhase.RESULT if is_result else ToolCallPhase.DECISION,
            tool_name=tool,
            verdict_kind=verdict,
            file_paths=files,
            tool_input=text,
            submicrosecond_ns=remainder,
            occurred_at=occurred,
            raw=raw,
            **_call_reference("tool_call", call),
        )
    except ValidationError:
        logger.warning(
            "otlp_record_invalid",
            extra={
                "org_id": org_id,
                "source": source,
                "call_id": call,
                "record_position": position,
                "reason": "invalid_fact",
            },
        )
        return None


def _tool_call_observations(
    payload: Sequence[_Record],
    *,
    org_id: str,
    client_id: str,
    _translated_records: set[int],
) -> list[ToolCallObservation]:
    halves = []
    for position, (resource, record) in enumerate(payload):
        attrs = _attrs(record.get("attributes"))
        for wire in _WIRES:
            name = _body(record) if wire.name_in_body else attrs.get("event.name")
            if name not in (wire.decision, wire.result):
                continue
            half = _tool_call_half(
                wire,
                position,
                resource,
                record,
                attrs,
                org_id=org_id,
                client_id=client_id,
            )
            if half is not None:
                halves.append(half)
                _translated_records.add(position)
    return halves


@dataclass(frozen=True)
class OTLPCaptureResult:
    """Parsed external-vendor Facts and record/container counts for one OTLP batch."""

    decisions: list[DeveloperDecision]
    vendor_retention_observations: list[VendorRetentionObservation]
    tool_call_observations: list[ToolCallObservation]
    records_received: int
    records_translated: int
    records_untranslated: int
    records_malformed: int
    malformed_containers: int


def parse_otlp_logs(
    payload: dict[str, object], *, org_id: str, client_id: str
) -> OTLPCaptureResult:
    """Walk the OTLP envelope once and dispatch external translators over the cached list.

    ``client_id`` names the verified credential. The payload can't supply it.
    """
    counts: Counter[str] = Counter()
    records = list(_iter_records(payload, counts=counts))
    objects = len(records)
    translated: set[int] = set()
    facts = _copilot_facts(records, org_id=org_id, _translated_records=translated)
    halves = _tool_call_observations(
        records, org_id=org_id, client_id=client_id, _translated_records=translated
    )
    return OTLPCaptureResult(
        decisions=[fact for fact in facts if isinstance(fact, DeveloperDecision)],
        vendor_retention_observations=[
            fact for fact in facts if isinstance(fact, VendorRetentionObservation)
        ],
        tool_call_observations=halves,
        records_received=objects + counts["records_malformed"],
        records_translated=len(translated),
        records_untranslated=objects - len(translated),
        records_malformed=counts["records_malformed"],
        malformed_containers=counts["malformed_containers"],
    )
