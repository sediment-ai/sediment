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

Translators accept a verified organization and optional correlation batch:

  - No I/O; unit-tested against committed fixtures.
  - Takes the **whole batch payload** (decision/result pairs correlate by call
    ID across scopes and, with a correlator, across exports).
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

import itertools
import json
import logging
import math
import re
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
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


def _copilot_decisions(
    payload,
    *,
    org_id: str,
    batch: _Batch | None = None,
    _translated_records: set[int] | None = None,
) -> list[TranslatedFact]:
    """Feedback records are decisions. Survival records only report scores."""
    facts: list[TranslatedFact] = []
    for position, (resource, record) in enumerate(_iter_records(payload)):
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
            if len(facts) > before and _translated_records is not None:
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


# Expiry of an entry that waits for nothing more.
_DUE = float("-inf")
# Position of a decision that an earlier export delivered.
_EARLIER_EXPORT = -1

type _Record = tuple[dict[str, object], dict[str, object]]
# The last part separates decisions that failed to store from live entries.
type _Key = tuple[str, str, str, str, str | None, int]


@dataclass(frozen=True)
class _Waiting:
    expiry: float
    size: int
    decisions: tuple[_Record, ...]
    result: _Record | None


def _waiting(
    key: _Key, decisions: Sequence[_Record], result: _Record | None, expiry: float
) -> _Waiting:
    """Measure an entry, collapsing redelivered decisions."""
    unique = {json.dumps(row): row for row in decisions}
    size = len(json.dumps((key, result))) + sum(map(len, unique))
    return _Waiting(expiry, size, tuple(unique.values()), result)


def _storable(key: _Key, entry: _Waiting) -> bool:
    """Whether an expired entry still proves a verdict on an edit.

    A shell command without its result could be anything, so it proves nothing.
    """
    return bool(entry.decisions) and (
        key[3] != _CX_SHELL_TOOL or entry.result is not None
    )


@dataclass
class _Batch:
    scope: tuple[str, str, str]
    pending: dict[_Key, _Waiting]
    expired: dict[_Key, _Waiting]
    expiry: float
    limit: int
    # Earlier exports' decisions that this batch emitted, each with its result.
    # See ``restore``.
    consumed: list[tuple[_Key, tuple[_Record, ...], _Record | None]]

    @property
    def org_id(self) -> str:
        return self.scope[0]

    def retain(
        self,
        key: _Key,
        decisions: Sequence[_Record],
        result: _Record | None,
        expiry: float,
    ) -> bool:
        """Hold an entry, collapsing redelivered decisions. False if oversized."""
        try:
            entry = _waiting(key, decisions, result, expiry)
        except (ValueError, RecursionError):
            entry = None
        if entry is None or entry.size > self.limit:
            logger.warning("otlp_pending_oversized", extra={"org_id": self.org_id})
            return False
        self.pending[key] = entry
        return True


class ToolExportCorrelator:
    """Match the scrubbed halves of a tool call across exports.

    A batch reads and publishes one credential's entries under its lock.
    Store the Facts after the batch closes, so that a slow database never
    holds the lock, and call ``restore`` if storage fails.
    """

    def __init__(
        self,
        *,
        ttl_seconds: float = 900,
        max_entries: int = 2048,
        max_bytes: int = 8 * 1024 * 1024,
        max_entry_bytes: int = 512 * 1024,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._clock = clock
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._limit = max_entry_bytes
        self._lock = threading.Lock()
        self._writers = [threading.Lock() for _ in range(64)]
        self._attempts = itertools.count(1)
        self._waiting: OrderedDict[tuple[tuple[str, str, str], _Key], _Waiting] = (
            OrderedDict()
        )

    def _writer(self, scope: tuple[str, str, str]) -> threading.Lock:
        return self._writers[hash(scope) % len(self._writers)]

    def _prune(self, now: float) -> None:
        """Drop expired context, then enforce the limits, oldest entry first.

        An expired decision stays for its credential's next batch to store.
        Results go before decisions: a result only adds context to a verdict,
        and most of them already matched one.
        """
        for (scope, key), entry in list(self._waiting.items()):
            if now >= entry.expiry and not _storable(key, entry):
                del self._waiting[scope, key]
        size = sum(entry.size for entry in self._waiting.values())
        lost = 0
        for owner, entry in sorted(
            self._waiting.items(), key=lambda item: bool(item[1].decisions)
        ):
            if size <= self._max_bytes and len(self._waiting) <= self._max_entries:
                break
            del self._waiting[owner]
            size -= entry.size
            lost += len(entry.decisions)
        if lost:
            logger.warning("otlp_pending_decisions_evicted", extra={"count": lost})

    def __len__(self) -> int:
        with self._lock:
            self._prune(self._clock())
            return len(self._waiting)

    @contextmanager
    def batch(self, *, org_id: str, credential: tuple[str, str]) -> Iterator[_Batch]:
        scope = (org_id, *credential)
        with self._writer(scope):
            with self._lock:
                now = self._clock()
                self._prune(now)
                original = {
                    k: v for (owner, k), v in self._waiting.items() if owner == scope
                }
            expired = {k: v for k, v in original.items() if now >= v.expiry}
            pending = {k: v for k, v in original.items() if k not in expired}
            consumed = [(k, v.decisions, v.result) for k, v in expired.items()]
            yield _Batch(
                scope, pending, expired, now + self._ttl, self._limit, consumed
            )
            with self._lock:
                for key in original.keys() - pending.keys():
                    self._waiting.pop((scope, key), None)
                for key, value in pending.items():
                    if value is not original.get(key):
                        self._waiting[scope, key] = value
                        self._waiting.move_to_end((scope, key))
                self._prune(self._clock())

    def restore(self, batch: _Batch) -> None:
        """Hold earlier exports' decisions again after this batch failed to store.

        The sender retries the failed export only, so nothing else holds them.
        Each keeps the context that it already matched, apart from newer entries
        for its call ID, and goes out with the credential's next batch.
        """
        with self._writer(batch.scope), self._lock:
            for key, decisions, result in batch.consumed:
                entry = _waiting(key, decisions, result, _DUE)
                if entry.size > self._limit:
                    entry = _waiting(key, decisions, None, _DUE)
                self._waiting[batch.scope, (*key[:5], next(self._attempts))] = entry
            self._prune(self._clock())


def _tool_records(payload, *, codex: bool, batch: _Batch | None):
    """Keep all verdicts for one tool invocation. A result only supplies context."""
    session_field, call_field = (
        (_CX_CONV, "call_id") if codex else (_SESSION, "tool_use_id")
    )
    decision, result = (
        (_CX_DECISION, _CX_RESULT) if codex else (_CC_DECISION, _CC_RESULT)
    )
    evidence = "arguments" if codex else "tool_input"
    # Claude Code emits no result for a refusal. Codex reports one for every call.
    awaited = _CX_ACCEPT | _CX_REJECT if codex else {"accept"}
    grouped: dict[_Key, list[tuple[int, bool, _Record]]] = {}
    # No result came in time. The verdict stands without its file path.
    ready = [
        (_EARLIER_EXPORT, row, entry.result)
        for key, entry in (batch.expired.items() if batch else ())
        if key[0] == decision
        for row in entry.decisions
    ]
    for pos, (resource, record) in enumerate(_iter_records(payload)):
        attrs = _attrs(record.get("attributes"))
        name = attrs.get("event.name") if codex else _body(record)
        if name not in (decision, result):
            continue
        session = _id_or_none(attrs.get(session_field)) or _id_or_none(
            resource.get(session_field)
        )
        call = _id_or_none(attrs.get(call_field))
        tool = attrs.get("tool_name")
        if (
            name == result
            and tool is None
            and codex
            and _files_from_v4a(attrs.get("arguments"))
        ):
            tool = _CX_PATCH_TOOL
        valid_tool = isinstance(tool, str) and tool in (
            (_CX_PATCH_TOOL, _CX_SHELL_TOOL) if codex else _CC_EDIT_TOOLS
        )
        verdict = attrs.get("decision")
        waits = tool == _CX_SHELL_TOOL or (
            isinstance(verdict, str) and verdict in awaited
        )
        if (
            not session
            or not call
            or not valid_tool
            or (name == decision and not waits)
        ):
            if name == decision:
                ready.append((pos, (resource, record), None))
            continue
        user = canonical_user_id(resource.get(_USER)) or canonical_user_id(
            attrs.get(_USER)
        )
        key = (decision, session, call, tool, user, 0)
        clean = ({session_field: session, _USER: user}, _scrub_record(record))
        grouped.setdefault(key, []).append((pos, name == decision, clean))

    def emit(key, old, decisions, match) -> None:
        ready.extend((pos, row, match) for pos, row in decisions)
        if batch and old and old.decisions:
            batch.consumed.append((key, old.decisions, match))

    for key, items in grouped.items():
        old = batch.pending.pop(key, None) if batch else None
        decisions = [(pos, row) for pos, is_decision, row in items if is_decision]
        results = [row for _, is_decision, row in items if not is_decision]
        if old:
            decisions[:0] = [(items[0][0], row) for row in old.decisions]
            # A complete export supplies its own context, even if the
            # sender reused a call ID from a previous complete export.
            if old.result and not (decisions and results):
                results.insert(0, old.result)
        if results:
            matched = results[0]
            context = _attrs(matched[1].get("attributes")).get(evidence)
            if any(
                _attrs(row[1].get("attributes")).get(evidence) != context
                for row in results
            ):
                # Neither input is proven, but the verdict on the call is.
                logger.warning("otlp_ambiguous_tool_result")
                if key[3] != _CX_SHELL_TOOL:
                    emit(key, old, decisions, None)
                continue
            if key[3] == _CX_SHELL_TOOL and not _v4a_from_shell_arguments(context):
                continue
            if batch:
                # Later exports may carry another verdict on this call. Keep
                # the result, preserving its original expiry on every match.
                same = old is not None and old.result == matched
                batch.retain(key, (), matched, old.expiry if same else batch.expiry)
            emit(key, old, decisions, matched)
        elif not (
            batch
            and batch.retain(
                key,
                [row for _, row in decisions],
                None,
                old.expiry if old else batch.expiry,
            )
        ):
            emit(key, old, decisions, None)
    for pos, (resource, record), match in sorted(ready, key=lambda item: item[0]):
        yield (
            pos,
            resource,
            record,
            _attrs(record.get("attributes")),
            match[1] if match else None,
        )


def _claude_code_decisions(
    payload,
    *,
    org_id: str,
    _translated_records: set[int] | None = None,
    batch: _Batch | None = None,
) -> list[TranslatedFact]:
    out: list[TranslatedFact] = []
    for position, resource, record, attrs, matched in _tool_records(
        payload, codex=False, batch=batch
    ):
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
        result = (matched, _attrs(matched.get("attributes"))) if matched else None
        decision_source = attrs.get("source")
        explicit = (
            isinstance(decision_source, str) and decision_source in _CC_EXPLICIT_SOURCES
        )
        classifier = decision == "reject" and decision_source in (
            "auto_classifier",
            "auto_reviewer",
        )
        if not isinstance(decision_source, str) or (
            not classifier
            and not explicit
            and decision_source not in _CC_IMPLICIT_SOURCES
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
            continue
        try:
            out.append(
                DeveloperDecision(
                    org_id=org_id,
                    session_id=session_id,
                    user_id=canonical_user_id(resource.get(_USER))
                    or canonical_user_id(attrs.get(_USER)),
                    agent_harness=AgentHarness.CLAUDE_CODE,
                    file_path=_cc_file_path(result[1]) if result else None,
                    tool_name=tool_name,
                    verdict_kind=DecisionVerdictKind.AUTO_CLASSIFIER_DENY
                    if classifier
                    else _verdict(accepted=decision == "accept", human=explicit),
                    interaction_mode=InteractionMode.AGENT,
                    **_call_reference("tool_call", tool_use_id),
                    occurred_at=occurred,
                    raw={
                        "decision": _scrub_record(record),
                        "result": _scrub_record(result[0]) if result else None,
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


def _codex_decisions(
    payload,
    *,
    org_id: str,
    _translated_records: set[int] | None = None,
    batch: _Batch | None = None,
) -> list[TranslatedFact]:
    out: list[TranslatedFact] = []
    for position, resource, record, attrs, matched in _tool_records(
        payload, codex=True, batch=batch
    ):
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
        reviewer = normalized_source == _CX_REVIEWER
        classifier = reviewer and not accepted
        if not reviewer and normalized_source not in ("user", "config", "hook"):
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
            continue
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
        result = _attrs(matched.get("attributes")) if matched else None
        patch = result.get("arguments") if result else None
        if tool_name == _CX_SHELL_TOOL:
            patch = _v4a_from_shell_arguments(patch)
            if patch is None:
                continue
        files = _files_from_v4a(patch)
        if tool_name == _CX_SHELL_TOOL and not files:
            continue
        for file_path in files or [None]:  # one decision per patched file
            try:
                out.append(
                    DeveloperDecision(
                        org_id=org_id,
                        session_id=session_id,
                        user_id=canonical_user_id(resource.get(_USER)),
                        agent_harness=AgentHarness.CODEX,
                        file_path=file_path,
                        tool_name=tool_name,
                        verdict_kind=DecisionVerdictKind.AUTO_CLASSIFIER_DENY
                        if classifier
                        else _verdict(accepted=accepted, human=explicit),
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
    batch: _Batch | None = None,
    _translated_records: set[int] | None = None,
) -> list[TranslatedFact]:
    """Concatenate every vendor translator's output; each filters its own events."""
    return [
        fact
        for translate in _TRANSLATORS
        for fact in translate(
            payload, org_id=org_id, batch=batch, _translated_records=_translated_records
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


def parse_otlp_logs(
    payload: dict[str, object], *, org_id: str, batch: _Batch | None = None
) -> OTLPCaptureResult:
    """Walk the OTLP envelope once and dispatch external translators over the cached list."""
    counts: Counter[str] = Counter()
    records = list(_iter_records(payload, counts=counts))
    objects = len(records)
    translated: set[int] = set()
    if batch is not None and org_id != batch.org_id:
        raise ValueError("OTLP batch belongs to another organization")
    facts = _translate(
        records, org_id=org_id, batch=batch, _translated_records=translated
    )
    translated.discard(_EARLIER_EXPORT)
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
