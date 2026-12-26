# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Translate external vendor OTLP/JSON *log* exports from coding agents into
``DeveloperDecision`` and ``VendorRetentionObservation`` facts. Committed
sanitized fixtures cover Claude Code 2.1.200, Copilot Chat, and Codex CLI
0.142.5 wire payloads. First-party Sediment clients post native typed JSON to ``POST /v1/events`` instead of
wrapping Facts inside OTLP envelopes.

Pure payload→fact translation — no I/O, no storage, no attribution at ingest
(ADR 0001). ``org_id`` arrives as a parameter: the payload's own org
attributes are untrusted and never read for tenancy; binding the tenant to
the ingest credential is the routes' job.

The generic plumbing here (``_as_list``, ``_scalar``, ``_attrs``,
``_iter_records``, ``_occurred_at``, ``_body``) is source-agnostic. Per-agent
knowledge lives in *translator* functions listed in ``_TRANSLATORS``.
``parse_otlp_logs`` walks the envelope once and returns the translated Facts
with record and container counts.

A translator is a pure function ``(payload, *, org_id) -> list[TranslatedFact]``:

  - No I/O; unit-tested against committed fixtures.
  - Takes the **whole batch payload** (decision/result pairs correlate by call
    id within a batch), not a single record.
  - Self-filters by event name — it silently skips events it doesn't
    recognize. There is no central dispatch; each translator owns its match.
  - Best-effort per record: one malformed record never sinks the batch.
  - Accepts the private ``_translated_records`` set and marks its object-only
    record position after emitting a Fact. Several emitted Facts still mark
    one position. Supporting tool-result records emit no Facts themselves.

Record counts partition every supplied ``logRecords`` list entry: translated
(one or more Facts), untranslated (an object emitting none), or malformed
(not an object). The envelope walker counts non-list repeated fields and
non-object resource/scope entries separately as malformed containers, without
guessing how many records they hide. Missing repeated fields mean empty lists.

Two fields are mandatory:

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
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from pydantic import ValidationError

from sediment_core import (
    AgentHarness,
    CallRefKind,
    DecisionVerdictKind,
    DeveloperDecision,
    InteractionMode,
    VendorRetentionMetric,
    VendorRetentionObservation,
    normalize_commit_sha,
    trim_identity,
)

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
# Account metadata is excluded from Claude Code and Codex raw provenance.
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
    """Map an OTLP timestamp to event time; None when absent or unparseable.

    Zero is proto3's "unset" (Codex serializes it as the string "0"), so
    non-positive values are unset — never the 1970 epoch, which would corrupt
    the dedup key occurred_at is part of. OverflowError/OSError from a
    crafted out-of-range value must skip the record, not sink the batch.
    """
    if isinstance(time_unix_nano, bool):  # bool is an int; True → epoch+1ns
        return None
    try:
        nanos = int(time_unix_nano)
    except (TypeError, ValueError, OverflowError):
        return None
    if nanos <= 0:
        return None
    try:
        return datetime.fromtimestamp(nanos / 1_000_000_000, tz=UTC)
    except (ValueError, OverflowError, OSError):
        return None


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
    payload: dict[str, object] | Sequence[tuple[dict[str, object], dict[str, object]]],
    *,
    counts: Counter[str] | None = None,
) -> Iterator[tuple[dict[str, object], dict[str, object]]]:
    """Walk the OTLP envelope once (or reuse pre-collected records)."""
    if not isinstance(payload, dict):
        yield from payload
        return
    counts = counts if counts is not None else Counter()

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
    if event_name == "copilot_chat.edit.survival":
        # Agent (apply_patch) edits only; inline survival would double-count
        # with copilot_chat.inline.done.
        if attrs.get("edit_source") != "apply_patch":
            return None
        if (
            _in_range(attrs.get("survival_rate_no_revert"), 1.0) is None
            and _in_range(attrs.get("survival_rate_four_gram"), 1.0) is None
        ):
            return None  # malformed vendor retention rate — don't guess
        # Copilot measures survival only for an edit that it applied. How much
        # stayed, even nothing, is a VendorRetentionObservation, not a verdict.
        return DecisionVerdictKind.IMPLICIT_APPLY, InteractionMode.AGENT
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


def _copilot_retention(
    attrs: dict[str, object], decision: DeveloperDecision
) -> list[VendorRetentionObservation]:
    """Extract the scores in one ``copilot_chat.edit.survival`` record.

    ``survival_rate_four_gram`` is the n-gram overlap between the applied and
    the later text. ``survival_rate_no_revert`` is the share that nobody
    reverted. ``time_delay_ms`` is the window that both were measured at: 0,
    5 s, 30 s, 2 min or 5 min per the Copilot client source. Only the first is
    wire-captured so far. A malformed score drops that score, and a malformed
    window drops only the window.
    """
    if decision.call_ref_kind is None or decision.call_ref_id is None:
        # A score for an unnamed call can never join its edit.
        logger.warning(
            "otlp_retention_missing_call_ref",
            extra={"org_id": decision.org_id, "source": "copilot"},
        )
        return []
    window = _in_range(attrs.get("time_delay_ms"), 2**63 - 1)
    return [
        VendorRetentionObservation(
            org_id=decision.org_id,
            session_id=decision.session_id,
            user_id=decision.user_id,
            agent_harness=decision.agent_harness,
            call_ref_kind=decision.call_ref_kind,
            call_ref_id=decision.call_ref_id,
            file_path=decision.file_path,
            observation_delay_ms=None if window is None else int(window),
            metric_kind=metric,
            score=float(score),
            occurred_at=decision.occurred_at,
            raw=decision.raw,
        )
        for attribute, metric in _COPILOT_METRICS.items()
        if (score := _in_range(attrs.get(attribute), 1.0)) is not None
    ]


def _copilot_decisions(
    payload: dict[str, object],
    *,
    org_id: str,
    _translated_records: set[int] | None = None,
) -> list[TranslatedFact]:
    """Translate GitHub Copilot Chat OTLP logs.

    Copilot exports the accept/reject decision as OTLP **logs** (not metrics),
    discriminated by an ``event.name`` attribute. Three events carry a usable
    decision:

      - ``copilot_chat.edit.feedback`` — explicit accept/reject (``outcome``)
      - ``copilot_chat.inline.done`` — explicit inline accept/reject (``accepted``)
      - ``copilot_chat.edit.survival`` — an implicit apply, plus one
        VendorRetentionObservation per score that the record carries

    ``request_id`` names the model request, so it is a ``model_call`` reference.

    All other event names (``gen_ai.*``, ``tool.call``, ``agent.turn``, …) are
    ignored. Best-effort per record — one bad record never sinks the batch.
    """
    facts: list[TranslatedFact] = []
    for position, (resource, record) in enumerate(_iter_records(payload)):
        attrs = _attrs(record.get("attributes"))
        event_name = str(attrs.get("event.name", ""))
        mapped = _outcome(event_name, attrs)
        if mapped is None:
            continue
        verdict_kind, interaction_mode = mapped

        # Require a real file path (wire-verified: all three events carry
        # one): skip a record that contradicts the wire contract.
        file_path = _required(
            _str_or_none(attrs.get(_FILE)), "file_path", "copilot", org_id
        )
        occurred = _required(
            _occurred_at(record.get("timeUnixNano")), "time", "copilot", org_id
        )
        session_id = _required(
            _str_or_none(resource.get(_SESSION)), "session", "copilot", org_id
        )
        if file_path is None or occurred is None or session_id is None:
            continue

        # A junk sha degrades to absent rather than sinking the decision:
        # commit_sha is nullable and DeveloperDecision validates it — absent,
        # never guessed.
        commit_sha = _str_or_none(attrs.get(_COMMIT))
        if commit_sha is not None:
            try:
                commit_sha = normalize_commit_sha(commit_sha)
            except ValueError:
                logger.warning(
                    "copilot_invalid_commit_sha",
                    extra={
                        "org_id": org_id,
                        "call_id": _str_or_none(attrs.get("request_id")),
                    },
                )
                commit_sha = None

        try:
            decision = DeveloperDecision(
                org_id=org_id,
                session_id=session_id,
                user_id=_id_or_none(resource.get(_USER)),
                agent_harness=AgentHarness.COPILOT,
                file_path=file_path,
                verdict_kind=verdict_kind,
                interaction_mode=interaction_mode,
                commit_sha=commit_sha,
                **_call_reference("model_call", attrs.get("request_id")),
                occurred_at=occurred,
                raw=record,
            )
            retentions = (
                _copilot_retention(attrs, decision)
                if event_name == "copilot_chat.edit.survival"
                else []
            )
            facts.append(decision)
            facts.extend(retentions)
            if _translated_records is not None:
                _translated_records.add(position)
        except Exception:
            logger.warning(
                "otlp_record_invalid",
                extra={
                    "org_id": org_id,
                    "source": "copilot",
                    "call_id": _str_or_none(attrs.get("request_id")),
                },
            )
    return facts


# Claude Code wires. The namespaced event name lives in the record BODY
# ("claude_code.tool_decision"); the event.name attribute is the bare
# "tool_decision", which another agent could also use — so translators
# discriminate on the body.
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
# The automatic complement — the two sets are the closed vocabulary. A value
# in neither maps to implicit (fail-safe: never a fabricated human gesture)
# but logs, so new wire vocabulary — auto mode's classifier verdicts,
# defaulting 2026-08-14 — is visible on day one. Compared raw, not
# casefolded: every wire-verified value is lowercase snake_case, and the
# Codex casefold exists only to absorb that wire's Capitalization quirk.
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
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    return _str_or_none(parsed.get("file_path") or parsed.get("notebook_path"))


def _cc_scrub(record: dict[str, object]) -> dict[str, object]:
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


def _claude_code_decisions(
    payload: dict[str, object],
    *,
    org_id: str,
    _translated_records: set[int] | None = None,
) -> list[TranslatedFact]:
    """Translate Claude Code OTLP logs (``claude_code.tool_decision``).

    ``tool_decision`` carries ground-truth accept/reject per tool call but no
    file path; the path is joined from the ``tool_result`` sharing the same
    ``tool_use_id`` **within the batch**. Two wire-verified gaps leave the
    path absent rather than dropping the decision (rejects are the scarce,
    high-value half of the reward):

      - a rejected tool call never emits a ``tool_result`` at all;
      - a decision and its result can straddle an export-batch boundary.

    ``tool_use_id`` is unique per call, so the ``tool_call`` reference keeps
    the dedup key precise without a path.
    """
    results: dict[tuple[str, str], tuple[dict[str, object], dict[str, object]]] = {}
    decisions: list[
        tuple[int, dict[str, object], dict[str, object], dict[str, object]]
    ] = []
    for position, (resource, record) in enumerate(_iter_records(payload)):
        body = _body(record)
        if body == _CC_RESULT:
            attrs = _attrs(record.get("attributes"))
            tool_use_id = _id_or_none(attrs.get("tool_use_id"))
            session_id = _id_or_none(attrs.get(_SESSION)) or _id_or_none(
                resource.get(_SESSION)
            )
            if session_id is not None and tool_use_id is not None:
                results[(session_id, tool_use_id)] = (record, attrs)
        elif body == _CC_DECISION:
            decisions.append(
                (position, resource, record, _attrs(record.get("attributes")))
            )

    out: list[TranslatedFact] = []
    for position, resource, record, attrs in decisions:
        tool_name = attrs.get("tool_name")
        if not isinstance(tool_name, str) or tool_name not in _CC_EDIT_TOOLS:
            logger.info(
                "otlp_record_unsupported_tool",
                extra={
                    "org_id": org_id,
                    "source": "claude-code",
                    "record_position": position,
                    "reason": "unsupported_discriminator"
                    if isinstance(tool_name, str)
                    else "malformed_discriminator",
                },
            )
            continue
        tool_use_id = _str_or_none(attrs.get("tool_use_id"))
        decision = attrs.get("decision")
        if not isinstance(decision, str) or decision not in ("accept", "reject"):
            logger.warning(
                "otlp_record_unknown_decision",
                extra={
                    "org_id": org_id,
                    "source": "claude-code",
                    "call_id": tool_use_id,
                    "decision": decision,
                    "record_position": position,
                    "reason": "unsupported_discriminator"
                    if isinstance(decision, str)
                    else "malformed_discriminator",
                },
            )
            continue
        occurred = _required(
            _occurred_at(record.get("timeUnixNano")), "time", "claude-code", org_id
        )
        # session.id/user.id are record-scope on this wire (the record user.id
        # is an anonymous per-install hash; the resource user.id comes from
        # OTEL_RESOURCE_ATTRIBUTES and is the reliable identity when set).
        session_id = _required(
            _id_or_none(attrs.get(_SESSION)) or _id_or_none(resource.get(_SESSION)),
            "session",
            "claude-code",
            org_id,
        )
        if occurred is None or session_id is None:
            continue
        normalized_tool_use_id = _id_or_none(tool_use_id)
        result = (
            results.get((session_id, normalized_tool_use_id))
            if normalized_tool_use_id is not None
            else None
        )
        decision_source = attrs.get("source")
        explicit = (
            isinstance(decision_source, str) and decision_source in _CC_EXPLICIT_SOURCES
        )
        if not isinstance(decision_source, str) or (
            not explicit and decision_source not in _CC_IMPLICIT_SOURCES
        ):
            logger.warning(
                "otlp_record_unknown_source",
                extra={
                    "org_id": org_id,
                    "source": "claude-code",
                    "call_id": tool_use_id,
                    "decision_source": decision_source,
                    "record_position": position,
                    "reason": "unsupported_discriminator"
                    if isinstance(decision_source, str)
                    else "malformed_discriminator",
                },
            )
        try:
            out.append(
                DeveloperDecision(
                    org_id=org_id,
                    session_id=session_id,
                    user_id=_id_or_none(resource.get(_USER))
                    or _id_or_none(attrs.get(_USER)),
                    agent_harness=AgentHarness.CLAUDE_CODE,
                    file_path=_cc_file_path(result[1]) if result else None,
                    tool_name=tool_name,
                    verdict_kind=_verdict(
                        accepted=decision == "accept", human=explicit
                    ),
                    interaction_mode=InteractionMode.AGENT,
                    **_call_reference("tool_call", tool_use_id),
                    occurred_at=occurred,
                    raw={
                        "decision": _cc_scrub(record),
                        "result": _cc_scrub(result[0]) if result else None,
                    },
                )
            )
            if _translated_records is not None:
                _translated_records.add(position)
        except ValidationError:
            logger.warning(
                "otlp_record_invalid",
                extra={
                    "org_id": org_id,
                    "source": "claude-code",
                    "call_id": tool_use_id,
                    "record_position": position,
                    "reason": "invalid_fact",
                },
            )
    return out


# Codex CLI wires (captured live against Codex 0.142.5). Unlike Claude Code,
# the namespaced name is a record ATTRIBUTE ("codex.tool_decision"), not the
# body; decision/result pair by ``call_id``
# within a batch. Two wire-format details the translator must handle (both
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


def _cx_scrub(attrs: object) -> object:
    """Drop per-developer PII from a flattened attrs dict for the ``raw`` field.

    ``raw`` is opaque audit provenance; it must honour the same privacy promise
    as the extracted fields. Passes ``None`` through so a missing
    ``tool_result`` stays ``None``.
    """
    if not isinstance(attrs, dict):
        return attrs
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
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    command = parsed.get("cmd")
    if not isinstance(command, str):
        return None
    first_line = command.lstrip().partition("\n")[0]
    if not first_line.startswith("apply_patch <<"):
        return None
    return command


def _codex_decisions(
    payload: dict[str, object],
    *,
    org_id: str,
    _translated_records: set[int] | None = None,
) -> list[TranslatedFact]:
    """Translate Codex CLI OTLP logs (``codex.tool_decision``).

    ``tool_decision`` carries the verdict per tool call but no file path. The
    path comes from the V4A diff in the matching ``tool_result``. Codex can
    carry that diff in its native ``apply_patch`` tool or in a shell-wrapped
    ``apply_patch`` sent through ``exec_command``. One patch can touch several
    files → one decision per file. ``source=user`` (reviewed approval) is an
    explicit accept, ``source=config`` (auto-approve) an implicit one.

    The supported Codex interactive patch-approval UI offers **no plain
    deny** — its only reject option ("No, and tell Codex what to do
    differently", esc) interrupts the turn before the approval resolves, so an
    interactive reject emits no ``tool_decision``. The
    ``denied``/``abort`` emit path does exist upstream (codex-rs
    ``tools/orchestrator.rs`` emits whatever ``ReviewDecision`` resolves,
    lowercased) and is reachable via permission-request hooks / policy / the
    automated reviewer — so the reject branch below is kept, as one decision
    without a path (the reject convention shared with Claude Code).
    Non-patch tools (``exec_command`` reads) are ignored. Best-effort per
    record.
    """
    results: dict[tuple[str, str], dict[str, object]] = {}
    decisions: list[
        tuple[int, dict[str, object], dict[str, object], dict[str, object]]
    ] = []
    for position, (resource, record) in enumerate(_iter_records(payload)):
        attrs = _attrs(record.get("attributes"))
        name = attrs.get("event.name")
        if name == _CX_RESULT:
            call_id = _id_or_none(attrs.get("call_id"))
            session_id = _id_or_none(attrs.get(_CX_CONV)) or _id_or_none(
                resource.get(_CX_CONV)
            )
            if session_id is not None and call_id is not None:
                results[(session_id, call_id)] = attrs
        elif name == _CX_DECISION:
            decisions.append((position, resource, record, attrs))

    out: list[TranslatedFact] = []
    for position, resource, record, attrs in decisions:
        tool_name = attrs.get("tool_name")
        if not isinstance(tool_name, str) or tool_name not in {
            _CX_PATCH_TOOL,
            _CX_SHELL_TOOL,
        }:
            logger.info(
                "otlp_record_unsupported_tool",
                extra={
                    "org_id": org_id,
                    "source": "codex",
                    "record_position": position,
                    "reason": "unsupported_discriminator"
                    if isinstance(tool_name, str)
                    else "malformed_discriminator",
                },
            )
            continue
        decision = attrs.get("decision")
        if isinstance(decision, str) and decision in _CX_ACCEPT:
            accepted = True
        elif isinstance(decision, str) and decision in _CX_REJECT:
            accepted = False
        else:
            logger.warning(
                "otlp_record_unknown_decision",
                extra={
                    "org_id": org_id,
                    "source": "codex",
                    "call_id": _str_or_none(attrs.get("call_id")),
                    "decision": decision,
                    "record_position": position,
                    "reason": "unsupported_discriminator"
                    if isinstance(decision, str)
                    else "malformed_discriminator",
                },
            )
            continue  # unknown verdict — don't guess
        source = attrs.get("source")
        normalized_source = source.casefold() if isinstance(source, str) else None
        explicit = normalized_source == "user"
        call_id = _id_or_none(attrs.get("call_id"))
        if normalized_source not in ("user", "config"):
            logger.warning(
                "otlp_record_unknown_source",
                extra={
                    "org_id": org_id,
                    "source": "codex",
                    "call_id": call_id,
                    "decision_source": source,
                    "record_position": position,
                    "reason": "unsupported_discriminator"
                    if isinstance(source, str)
                    else "malformed_discriminator",
                },
            )
        # Codex sends timeUnixNano="0" (unset — _occurred_at maps it to None);
        # the real event time is in observedTimeUnixNano.
        occurred = _occurred_at(record.get("timeUnixNano")) or _occurred_at(
            record.get("observedTimeUnixNano")
        )
        occurred = _required(occurred, "time", "codex", org_id)
        session_id = _required(
            _id_or_none(attrs.get(_CX_CONV)) or _id_or_none(resource.get(_CX_CONV)),
            "session",
            "codex",
            org_id,
        )
        if occurred is None or session_id is None:
            continue
        result = results.get((session_id, call_id)) if call_id is not None else None
        patch = result.get("arguments") if result else None
        if tool_name == _CX_SHELL_TOOL:
            patch = _v4a_from_shell_arguments(patch)
            if patch is None:
                continue
        files = _files_from_v4a(patch)
        for file_path in files or [None]:  # one decision per patched file
            try:
                out.append(
                    DeveloperDecision(
                        org_id=org_id,
                        session_id=session_id,
                        user_id=_id_or_none(resource.get(_USER)),
                        agent_harness=AgentHarness.CODEX,
                        file_path=file_path,
                        tool_name=tool_name,
                        verdict_kind=_verdict(accepted=accepted, human=explicit),
                        interaction_mode=InteractionMode.AGENT,
                        **_call_reference("tool_call", call_id),
                        occurred_at=occurred,
                        # Store scrubbed flattened attrs (not the raw record):
                        # account identity attributes must not be persisted.
                        raw={
                            "decision": _cx_scrub(attrs),
                            "result": _cx_scrub(result),
                        },
                    )
                )
                if _translated_records is not None:
                    _translated_records.add(position)
            except ValidationError:
                logger.warning(
                    "otlp_record_invalid",
                    extra={
                        "org_id": org_id,
                        "source": "codex",
                        "call_id": call_id,
                        "record_position": position,
                        "reason": "invalid_fact",
                    },
                )
    return out


_TRANSLATORS = [
    _copilot_decisions,
    _claude_code_decisions,
    _codex_decisions,
]


def _translate(
    payload: dict[str, object] | Sequence[tuple[dict[str, object], dict[str, object]]],
    *,
    org_id: str,
    _translated_records: set[int] | None = None,
) -> list[TranslatedFact]:
    """Concatenate every vendor translator's output; each filters its own events."""
    return [
        fact
        for translate in _TRANSLATORS
        for fact in translate(
            payload, org_id=org_id, _translated_records=_translated_records
        )
    ]


def parse_otlp_decisions(
    payload: dict[str, object], *, org_id: str
) -> list[DeveloperDecision]:
    """Map an OTLP/JSON ExportLogsServiceRequest into DeveloperDecision facts."""
    return parse_otlp_logs(payload, org_id=org_id).decisions


@dataclass(frozen=True)
class OTLPCaptureResult:
    """Parsed external-vendor Facts and record/container counts for one OTLP batch."""

    decisions: list[DeveloperDecision]
    vendor_retention_observations: list[VendorRetentionObservation]
    records_received: int
    records_translated: int
    records_untranslated: int
    records_malformed: int
    malformed_containers: int


def parse_otlp_logs(payload: dict[str, object], *, org_id: str) -> OTLPCaptureResult:
    """Walk the OTLP envelope once and dispatch external translators over the cached list."""
    counts: Counter[str] = Counter()
    records = list(_iter_records(payload, counts=counts))
    objects = len(records)
    translated: set[int] = set()
    facts = _translate(records, org_id=org_id, _translated_records=translated)
    return OTLPCaptureResult(
        decisions=[fact for fact in facts if isinstance(fact, DeveloperDecision)],
        vendor_retention_observations=[
            fact for fact in facts if isinstance(fact, VendorRetentionObservation)
        ],
        records_received=objects + counts["records_malformed"],
        records_translated=len(translated),
        records_untranslated=objects - len(translated),
        records_malformed=counts["records_malformed"],
        malformed_containers=counts["malformed_containers"],
    )
