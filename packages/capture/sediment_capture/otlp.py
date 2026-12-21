# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Translate external vendor OTLP/JSON *log* exports from coding agents into
``DeveloperDecision`` facts. Committed sanitized fixtures cover Claude Code
2.1.200, Copilot Chat, and Codex CLI 0.142.5 wire payloads. First-party
Sediment clients post native typed JSON to ``POST /v1/events`` instead of
wrapping Facts inside OTLP envelopes.

Pure payload→fact translation — no I/O, no storage, no attribution at ingest
(ADR 0001). ``org_id`` arrives as a parameter: the payload's own org
attributes are untrusted and never read for tenancy; binding the tenant to
the ingest credential is the routes' job.

The generic plumbing here (``_as_list``, ``_scalar``, ``_attrs``,
``_iter_records``, ``_occurred_at``, ``_body``) is source-agnostic. Per-agent
knowledge lives in *translator* functions listed in ``_TRANSLATORS``;
``parse_otlp_decisions`` concatenates them. ``parse_otlp_logs`` walks the
envelope once and returns translated decisions with record and container
counts.

A translator is a pure function ``(payload, *, org_id) -> list[DeveloperDecision]``:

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
import re
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from pydantic import ValidationError

from sediment_core import (
    AgentHarness,
    DeveloperDecision,
    InteractionMode,
    normalize_commit_sha,
)

logger = logging.getLogger("sediment.capture.otlp")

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
        try:
            return int(value["intValue"])
        except (TypeError, ValueError, OverflowError):
            return value["intValue"]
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
    record. For nullable id fields (call_id, user_id); a required id
    (EditObservation.call_id, the dedup key) keeps the record-level skip."""
    value = _str_or_none(value)
    if value is None:
        return None
    return value.strip() or None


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
) -> tuple[bool, bool, InteractionMode] | None:
    """Return (accepted, explicit, interaction mode) for a Copilot decision."""
    if event_name == "copilot_chat.edit.feedback":
        outcome = attrs.get("outcome")
        if outcome not in ("accepted", "rejected"):
            return None  # e.g. "saved" — not an accept/reject decision
        interaction_mode = (
            InteractionMode.INLINE
            if attrs.get("edit_surface") == "inline_chat"
            else InteractionMode.AGENT
        )
        return outcome == "accepted", True, interaction_mode
    if event_name == "copilot_chat.inline.done":
        accepted = attrs.get("accepted")
        if not isinstance(accepted, bool):  # untrusted: require a real bool
            return None
        return accepted, True, InteractionMode.INLINE
    if event_name == "copilot_chat.edit.survival":
        # Implicit-accept backstop for agent (apply_patch) edits only; inline
        # survival would double-count with copilot_chat.inline.done.
        if attrs.get("edit_source") != "apply_patch":
            return None
        rate = attrs.get("survival_rate_no_revert")
        if not isinstance(rate, (int, float)) or isinstance(rate, bool):
            return None  # malformed vendor retention rate — don't guess
        # Flattened to a bool here; the graded survival_rate_four_gram value
        # is captured separately onto DeveloperDecision.edit_retention_score by
        # _edit_retention_fields — this boolean is not derived from it. An explicit
        # decision and an implicit retention-inferred one for the same edit are
        # separate facts by design: weighing them and consuming the retention
        # score as continuous preference strength is derivation work, not capture.
        return rate > 0, False, InteractionMode.AGENT
    return None


def _edit_retention_fields(
    attrs: dict[str, object],
) -> tuple[float | None, int | None]:
    """Extract Copilot's graded edit-retention signal from a
    ``copilot_chat.edit.survival`` record's attributes.

    ``survival_rate_four_gram`` is the n-gram overlap between the AI output
    and the developer's subsequent edit, in [0, 1] — the only
    vendor-supplied *graded* edit-retention signal across all three agents.
    ``_outcome`` computes the ``accepted = rate > 0`` boolean from the separate
    ``survival_rate_no_revert`` field. ``time_delay_ms`` is the bucket the rate was measured at —
    0/5s/30s/2m/5m per the Copilot client source; only the bucket-0 record
    is wire-captured so far (the committed fixture), and whether the later
    buckets carry distinct ``timeUnixNano`` values is unverified, which is
    why the bucket sits in the store's natural dedup key defensively. A
    missing/malformed rate degrades to ``(None, None)`` rather than
    guessing; a present rate with a missing/malformed window keeps the rate
    and drops only the window.

    Malformed includes hostile numerics, not just wrong types: ``json.loads``
    accepts ``NaN``/``Infinity`` literals, ``int(nan)``/``int(inf)`` raise,
    and a finite-but-huge window overflows PostgreSQL BIGINT at bind
    time — any of which would 500 the whole batch instead of degrading one
    field. So the rate must be finite and in [0, 1] (its documented domain,
    enforced on the model too) and the window finite and in [0, 2**63).
    """
    rate = attrs.get("survival_rate_four_gram")
    # Integers are finite without float conversion, which can itself overflow.
    if (
        not isinstance(rate, (int, float))
        or isinstance(rate, bool)
        or (isinstance(rate, float) and not math.isfinite(rate))
        or not 0.0 <= rate <= 1.0
    ):
        return None, None
    window = attrs.get("time_delay_ms")
    if (
        not isinstance(window, (int, float))
        or isinstance(window, bool)
        or (isinstance(window, float) and not math.isfinite(window))
        or not 0 <= window < 2**63
    ):
        window = None
    else:
        window = int(window)
    return float(rate), window


def _copilot_decisions(
    payload: dict[str, object],
    *,
    org_id: str,
    _translated_records: set[int] | None = None,
) -> list[DeveloperDecision]:
    """Translate GitHub Copilot Chat OTLP logs into DeveloperDecisions.

    Copilot exports the accept/reject decision as OTLP **logs** (not metrics),
    discriminated by an ``event.name`` attribute. Three events carry a usable
    decision:

      - ``copilot_chat.edit.feedback`` — explicit accept/reject (``outcome``)
      - ``copilot_chat.inline.done`` — explicit inline accept/reject (``accepted``)
      - ``copilot_chat.edit.survival`` — implicit accept (``survival_rate_no_revert``);
        also the only event carrying the graded ``edit_retention_score``/
        ``observation_delay_ms`` fields (from ``survival_rate_four_gram`` /
        ``time_delay_ms``)

    All other event names (``gen_ai.*``, ``tool.call``, ``agent.turn``, …) are
    ignored. Best-effort per record — one bad record never sinks the batch.
    """
    decisions: list[DeveloperDecision] = []
    for position, (resource, record) in enumerate(_iter_records(payload)):
        attrs = _attrs(record.get("attributes"))
        event_name = str(attrs.get("event.name", ""))
        mapped = _outcome(event_name, attrs)
        if mapped is None:
            continue
        accepted, explicit, interaction_mode = mapped
        edit_retention_score, observation_delay_ms = (
            _edit_retention_fields(attrs)
            if event_name == "copilot_chat.edit.survival"
            else (None, None)
        )

        # Require a real file path (wire-verified: all three events carry
        # one): skip rather than store junk (file_path="") that would also
        # weaken the dedup key, which includes file_path.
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
            decisions.append(
                DeveloperDecision(
                    org_id=org_id,
                    session_id=session_id,
                    user_id=_id_or_none(resource.get(_USER)),
                    agent_harness=AgentHarness.COPILOT,
                    file_path=file_path,
                    accepted=accepted,
                    explicit=explicit,
                    interaction_mode=interaction_mode,
                    commit_sha=commit_sha,
                    call_id=_id_or_none(attrs.get("request_id")),
                    edit_retention_score=edit_retention_score,
                    observation_delay_ms=observation_delay_ms,
                    occurred_at=occurred,
                    raw=record,
                )
            )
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
    return decisions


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


def _cc_file_path(result_attrs: dict[str, object]) -> str:
    """Recover file_path from a tool_result's serialized ``tool_input``.

    Requires OTEL_LOG_TOOL_DETAILS=1 on the client. Long attribute values are
    truncated in-place ("…[N chars]") but the JSON stays valid and file_path
    survives (wire-verified); a path we can't parse degrades to "".
    """
    tool_input = result_attrs.get("tool_input")
    if not isinstance(tool_input, str):
        return ""
    try:
        parsed = json.loads(tool_input)
    except ValueError:
        return ""
    if not isinstance(parsed, dict):
        return ""
    path = parsed.get("file_path") or parsed.get("notebook_path")
    return path if isinstance(path, str) else ""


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
) -> list[DeveloperDecision]:
    """Translate Claude Code OTLP logs (``claude_code.tool_decision``).

    ``tool_decision`` carries ground-truth accept/reject per tool call but no
    file path; the path is joined from the ``tool_result`` sharing the same
    ``tool_use_id`` **within the batch**. Two wire-verified gaps degrade to
    ``file_path=""`` rather than dropping the decision (rejects are the
    scarce, high-value half of the reward):

      - a rejected tool call never emits a ``tool_result`` at all;
      - a decision and its result can straddle an export-batch boundary.

    ``call_id`` (= ``tool_use_id``, unique per call) keeps the dedup key
    precise despite the empty path.
    """
    results: dict[str, tuple[dict[str, object], dict[str, object]]] = {}
    decisions: list[
        tuple[int, dict[str, object], dict[str, object], dict[str, object]]
    ] = []
    for position, (resource, record) in enumerate(_iter_records(payload)):
        body = _body(record)
        if body == _CC_RESULT:
            attrs = _attrs(record.get("attributes"))
            tool_use_id = attrs.get("tool_use_id")
            if isinstance(tool_use_id, str) and tool_use_id:
                results[tool_use_id] = (record, attrs)
        elif body == _CC_DECISION:
            decisions.append(
                (position, resource, record, _attrs(record.get("attributes")))
            )

    out: list[DeveloperDecision] = []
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
            _str_or_none(attrs.get(_SESSION)) or _str_or_none(resource.get(_SESSION)),
            "session",
            "claude-code",
            org_id,
        )
        if occurred is None or session_id is None:
            continue
        result = results.get(tool_use_id) if tool_use_id else None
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
                    file_path=_cc_file_path(result[1]) if result else "",
                    accepted=decision == "accept",
                    explicit=explicit,
                    interaction_mode=InteractionMode.AGENT,
                    call_id=_id_or_none(tool_use_id),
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
_CX_HEREDOC_RE = re.compile(r"apply_patch <<(?:-)?\s*(?:'([^']+)'|\"([^\"]+)\"|(\w+))")

_CORRELATOR_DEFAULT_TTL_SECONDS = 900.0
_CORRELATOR_DEFAULT_MAX_ENTRIES = 2_048
_CORRELATOR_DEFAULT_MAX_BYTES = 8 * 1024 * 1024
_CORRELATOR_DEFAULT_MAX_ENTRY_BYTES = 512 * 1024


def _cx_scrub(attrs: object) -> object:
    """Drop per-developer PII from a flattened attrs dict for the ``raw`` field.

    ``raw`` is opaque audit provenance; it must honour the same privacy promise
    as the extracted fields. Passes ``None`` through so a missing
    ``tool_result`` stays ``None``.
    """
    if not isinstance(attrs, dict):
        return attrs
    return {k: v for k, v in attrs.items() if k not in _ACCOUNT_IDENTITY_ATTRS}


def _cx_session_id(resource: dict[str, object], attrs: dict[str, object]) -> str | None:
    return _str_or_none(attrs.get(_CX_CONV)) or _str_or_none(resource.get(_CX_CONV))


def _cx_estimate_bytes(value: object) -> int:
    try:
        return len(
            json.dumps(value, separators=(",", ":"), default=str).encode("utf-8")
        )
    except (TypeError, ValueError):
        return _CORRELATOR_DEFAULT_MAX_ENTRY_BYTES + 1


@dataclass(frozen=True)
class _PendingCodexDecision:
    user_id: str | None
    accepted: bool
    explicit: bool
    occurred_at: datetime
    decision_attrs: dict[str, object]
    size_bytes: int
    stored_at: float


@dataclass(frozen=True)
class _PendingCodexResult:
    files: tuple[str, ...]
    result_attrs: dict[str, object]
    size_bytes: int
    stored_at: float


_PendingCodexEntry = _PendingCodexDecision | _PendingCodexResult
_CodexScopeKey = tuple[str, str, str, str, str]


class _CodexShellPatchBatch:
    """Transactional handle over one OTLP batch's cross-batch correlation updates."""

    def __init__(
        self,
        correlator: CodexShellPatchCorrelator,
        org_id: str,
        credential: tuple[str, str],
    ) -> None:
        self._correlator = correlator
        self._org_id = org_id
        self._credential = credential
        self._restorations: dict[_CodexScopeKey, _PendingCodexEntry | None] = {}
        self._insertions: dict[_CodexScopeKey, _PendingCodexEntry] = {}

    def _key(self, session_id: str, call_id: str) -> _CodexScopeKey:
        return (
            self._org_id,
            self._credential[0],
            self._credential[1],
            session_id,
            call_id,
        )

    def __enter__(self) -> _CodexShellPatchBatch:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if exc_type is not None:
            self._correlator._rollback(self._restorations, self._insertions)

    def pair_decision(
        self,
        session_id: str,
        call_id: str,
        *,
        user_id: str | None,
        accepted: bool,
        explicit: bool,
        occurred_at: datetime,
        decision_attrs: dict[str, object],
    ) -> _PendingCodexResult | None:
        key = self._key(session_id, call_id)
        return self._correlator._pair_decision(
            key,
            user_id=user_id,
            accepted=accepted,
            explicit=explicit,
            occurred_at=occurred_at,
            decision_attrs=decision_attrs,
            restorations=self._restorations,
            insertions=self._insertions,
        )

    def pair_result(
        self,
        session_id: str,
        call_id: str,
        *,
        files: tuple[str, ...],
        result_attrs: dict[str, object],
    ) -> _PendingCodexDecision | None:
        key = self._key(session_id, call_id)
        return self._correlator._pair_result(
            key,
            files=files,
            result_attrs=result_attrs,
            restorations=self._restorations,
            insertions=self._insertions,
        )

    def clear_if_decision(self, session_id: str, call_id: str) -> None:
        self._correlator._clear(
            self._key(session_id, call_id),
            only_decision=True,
            restorations=self._restorations,
            insertions=self._insertions,
        )

    def clear(self, session_id: str, call_id: str) -> None:
        self._correlator._clear(
            self._key(session_id, call_id),
            only_decision=False,
            restorations=self._restorations,
            insertions=self._insertions,
        )


class CodexShellPatchCorrelator:
    """Bounded in-memory correlator for split Codex ``exec_command`` apply_patch exports.

    Isolates entries by ``(org_id, authority, client_id, session_id, call_id)``,
    scrubs account-identity attributes before retention, and enforces TTL,
    entry-count, and byte-size ceilings. Process-local only; never persisted.
    """

    def __init__(
        self,
        *,
        ttl_seconds: float = _CORRELATOR_DEFAULT_TTL_SECONDS,
        max_entries: int = _CORRELATOR_DEFAULT_MAX_ENTRIES,
        max_bytes: int = _CORRELATOR_DEFAULT_MAX_BYTES,
        max_entry_bytes: int = _CORRELATOR_DEFAULT_MAX_ENTRY_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._max_entry_bytes = max_entry_bytes
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[_CodexScopeKey, _PendingCodexEntry] = OrderedDict()
        self._total_bytes = 0

    def batch(
        self,
        *,
        org_id: str,
        credential: tuple[str, str] = ("", ""),
    ) -> _CodexShellPatchBatch:
        return _CodexShellPatchBatch(self, org_id, credential)

    def __len__(self) -> int:
        with self._lock:
            self._prune_expired(self._clock())
            return len(self._entries)

    def _prune_expired(self, now: float) -> None:
        cutoff = now - self._ttl_seconds
        while self._entries:
            oldest_key, oldest = next(iter(self._entries.items()))
            if oldest.stored_at > cutoff:
                break
            self._entries.pop(oldest_key)
            self._total_bytes -= oldest.size_bytes

    def _pop_entry(self, key: _CodexScopeKey) -> _PendingCodexEntry | None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._total_bytes -= entry.size_bytes
        return entry

    def _put_entry(self, key: _CodexScopeKey, entry: _PendingCodexEntry) -> bool:
        if (
            entry.size_bytes > self._max_entry_bytes
            or entry.size_bytes > self._max_bytes
        ):
            return False
        if self._max_entries <= 0:
            return False
        self._pop_entry(key)
        while self._entries and (
            len(self._entries) >= self._max_entries
            or self._total_bytes + entry.size_bytes > self._max_bytes
        ):
            _, evicted = self._entries.popitem(last=False)
            self._total_bytes -= evicted.size_bytes
        self._entries[key] = entry
        self._total_bytes += entry.size_bytes
        return True

    def _pair_decision(
        self,
        key: _CodexScopeKey,
        *,
        user_id: str | None,
        accepted: bool,
        explicit: bool,
        occurred_at: datetime,
        decision_attrs: dict[str, object],
        restorations: dict[_CodexScopeKey, _PendingCodexEntry | None],
        insertions: dict[_CodexScopeKey, _PendingCodexEntry],
    ) -> _PendingCodexResult | None:
        with self._lock:
            now = self._clock()
            self._prune_expired(now)
            existing = self._entries.get(key)
            if isinstance(existing, _PendingCodexResult):
                self._pop_entry(key)
                restorations.setdefault(key, existing)
                insertions.pop(key, None)
                return existing
            size_bytes = _cx_estimate_bytes(decision_attrs)
            pending = _PendingCodexDecision(
                user_id=user_id,
                accepted=accepted,
                explicit=explicit,
                occurred_at=occurred_at,
                decision_attrs=decision_attrs,
                size_bytes=size_bytes,
                stored_at=now,
            )
            restorations.setdefault(key, existing)
            if self._put_entry(key, pending):
                insertions[key] = pending
            return None

    def _pair_result(
        self,
        key: _CodexScopeKey,
        *,
        files: tuple[str, ...],
        result_attrs: dict[str, object],
        restorations: dict[_CodexScopeKey, _PendingCodexEntry | None],
        insertions: dict[_CodexScopeKey, _PendingCodexEntry],
    ) -> _PendingCodexDecision | None:
        with self._lock:
            now = self._clock()
            self._prune_expired(now)
            existing = self._entries.get(key)
            if isinstance(existing, _PendingCodexDecision):
                self._pop_entry(key)
                restorations.setdefault(key, existing)
                insertions.pop(key, None)
                return existing
            size_bytes = _cx_estimate_bytes(result_attrs)
            pending = _PendingCodexResult(
                files=files,
                result_attrs=result_attrs,
                size_bytes=size_bytes,
                stored_at=now,
            )
            restorations.setdefault(key, existing)
            if self._put_entry(key, pending):
                insertions[key] = pending
            return None

    def _clear(
        self,
        key: _CodexScopeKey,
        *,
        only_decision: bool,
        restorations: dict[_CodexScopeKey, _PendingCodexEntry | None],
        insertions: dict[_CodexScopeKey, _PendingCodexEntry],
    ) -> None:
        with self._lock:
            now = self._clock()
            self._prune_expired(now)
            existing = self._entries.get(key)
            if existing is None:
                return
            if only_decision and not isinstance(existing, _PendingCodexDecision):
                return
            self._pop_entry(key)
            restorations.setdefault(key, existing)
            insertions.pop(key, None)

    def _rollback(
        self,
        restorations: dict[_CodexScopeKey, _PendingCodexEntry | None],
        insertions: dict[_CodexScopeKey, _PendingCodexEntry],
    ) -> None:
        with self._lock:
            now = self._clock()
            self._prune_expired(now)
            for key, inserted in insertions.items():
                if self._entries.get(key) is inserted:
                    self._pop_entry(key)
            cutoff = now - self._ttl_seconds
            restored = False
            for key, previous in restorations.items():
                if previous is None or previous.stored_at <= cutoff:
                    continue
                if key not in self._entries and self._put_entry(key, previous):
                    restored = True
            if restored:
                self._entries = OrderedDict(
                    sorted(self._entries.items(), key=lambda item: item[1].stored_at)
                )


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
    shell tool. Match only a standalone ``apply_patch`` heredoc containing a
    complete ``*** Begin Patch`` / ``*** End Patch`` envelope. Commands that
    echo, pipe, chain, or print patch text are not edit decisions.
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
    lines = command.lstrip().splitlines()
    while lines[-1:] == [""]:
        lines.pop()
    if len(lines) < 5:
        return None
    header = _CX_HEREDOC_RE.fullmatch(lines[0])
    if header is None:
        return None
    delimiter = next(value for value in header.groups() if value is not None)
    closing = (
        lines[-1].lstrip("\t") if lines[0].startswith("apply_patch <<-") else lines[-1]
    )
    if closing != delimiter:
        return None
    patch = lines[1:-1]
    if len(patch) < 3 or patch[0] != "*** Begin Patch" or patch[-1] != "*** End Patch":
        return None
    return "\n".join(patch)


def _emit_codex_decisions(
    out: list[DeveloperDecision],
    *,
    org_id: str,
    session_id: str,
    user_id: str | None,
    call_id: str | None,
    accepted: bool,
    explicit: bool,
    occurred_at: datetime,
    files: Sequence[str],
    decision_attrs: object,
    result_attrs: object,
    position: int,
    translated_records: set[int] | None,
) -> None:
    for file_path in files or ("",):  # one decision per patched file
        try:
            out.append(
                DeveloperDecision(
                    org_id=org_id,
                    session_id=session_id,
                    user_id=user_id,
                    agent_harness=AgentHarness.CODEX,
                    file_path=file_path,
                    accepted=accepted,
                    explicit=explicit,
                    interaction_mode=InteractionMode.AGENT,
                    call_id=_id_or_none(call_id),
                    occurred_at=occurred_at,
                    # Store scrubbed flattened attrs (not the raw record):
                    # account identity attributes must not be persisted.
                    raw={
                        "decision": decision_attrs,
                        "result": result_attrs,
                    },
                )
            )
            if translated_records is not None:
                translated_records.add(position)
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


def _codex_decisions(
    payload: dict[str, object] | Sequence[tuple[dict[str, object], dict[str, object]]],
    *,
    org_id: str,
    _translated_records: set[int] | None = None,
    _shell_patch_batch: _CodexShellPatchBatch | None = None,
) -> list[DeveloperDecision]:
    """Translate Codex CLI OTLP logs (``codex.tool_decision``).

    ``tool_decision`` carries the verdict per tool call but no file path. The
    path comes from the V4A diff in the matching ``tool_result``. Codex can
    carry that diff in its native ``apply_patch`` tool or in a shell-wrapped
    ``apply_patch`` sent through ``exec_command``. One patch can touch several
    files → one decision per file. ``source=user`` (reviewed approval) is an
    explicit accept, ``source=config`` (auto-approve) an implicit one.

    When ``_shell_patch_batch`` is provided, ``exec_command`` decision and
    result records split across separate OTLP exports pair in either order by
    ``(org_id, credential, session_id, call_id)`` without emitting non-edit
    shell commands.

    The supported Codex interactive patch-approval UI offers **no plain
    deny** — its only reject option ("No, and tell Codex what to do
    differently", esc) interrupts the turn before the approval resolves, so an
    interactive reject emits no ``tool_decision``. The
    ``denied``/``abort`` emit path does exist upstream (codex-rs
    ``tools/orchestrator.rs`` emits whatever ``ReviewDecision`` resolves,
    lowercased) and is reachable via permission-request hooks / policy / the
    automated reviewer — so the reject branch below is kept, degrading to one
    ``file_path=""`` decision (the reject convention shared with Claude Code).
    Non-patch tools (``exec_command`` reads) are ignored. Best-effort per
    record.
    """
    results: dict[tuple[str, str], dict[str, object]] = {}
    shell_results: list[tuple[int, str, str, dict[str, object]]] = []
    decisions: list[
        tuple[int, dict[str, object], dict[str, object], dict[str, object]]
    ] = []
    for position, (resource, record) in enumerate(_iter_records(payload)):
        attrs = _attrs(record.get("attributes"))
        name = attrs.get("event.name")
        if name == _CX_RESULT:
            call_id = _id_or_none(attrs.get("call_id"))
            session_id = _cx_session_id(resource, attrs)
            if call_id is not None and session_id is not None:
                results[(session_id, call_id)] = attrs
                if attrs.get("tool_name") == _CX_SHELL_TOOL:
                    shell_results.append((position, session_id, call_id, attrs))
        elif name == _CX_DECISION:
            decisions.append((position, resource, record, attrs))

    out: list[DeveloperDecision] = []
    matched_shell_keys: set[tuple[str, str]] = set()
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
        explicit = isinstance(source, str) and source.casefold() == "user"
        call_id = _id_or_none(attrs.get("call_id"))
        # Codex sends timeUnixNano="0" (unset — _occurred_at maps it to None);
        # the real event time is in observedTimeUnixNano.
        occurred = _occurred_at(record.get("timeUnixNano")) or _occurred_at(
            record.get("observedTimeUnixNano")
        )
        occurred = _required(occurred, "time", "codex", org_id)
        session_id = _required(
            _cx_session_id(resource, attrs),
            "session",
            "codex",
            org_id,
        )
        if occurred is None or session_id is None:
            continue
        user_id = _id_or_none(resource.get(_USER))
        scrubbed_decision = _cx_scrub(attrs)
        result = results.get((session_id, call_id)) if call_id else None
        if tool_name == _CX_SHELL_TOOL:
            if result is not None:
                if call_id is not None:
                    matched_shell_keys.add((session_id, call_id))
                result_tool = result.get("tool_name")
                patch = (
                    _v4a_from_shell_arguments(result.get("arguments"))
                    if result_tool in (None, _CX_SHELL_TOOL)
                    else None
                )
                if patch is None:
                    if _shell_patch_batch is not None and call_id is not None:
                        _shell_patch_batch.clear_if_decision(session_id, call_id)
                    continue
                if _shell_patch_batch is not None and call_id is not None:
                    _shell_patch_batch.clear(session_id, call_id)
                _emit_codex_decisions(
                    out,
                    org_id=org_id,
                    session_id=session_id,
                    user_id=user_id,
                    call_id=call_id,
                    accepted=accepted,
                    explicit=explicit,
                    occurred_at=occurred,
                    files=_files_from_v4a(patch),
                    decision_attrs=scrubbed_decision,
                    result_attrs=_cx_scrub(result),
                    position=position,
                    translated_records=_translated_records,
                )
                continue
            if (
                _shell_patch_batch is None
                or call_id is None
                or not session_id.strip()
                or not isinstance(scrubbed_decision, dict)
            ):
                continue
            matched_result = _shell_patch_batch.pair_decision(
                session_id,
                call_id,
                user_id=user_id,
                accepted=accepted,
                explicit=explicit,
                occurred_at=occurred,
                decision_attrs=scrubbed_decision,
            )
            if matched_result is None:
                continue
            matched_shell_keys.add((session_id, call_id))
            _emit_codex_decisions(
                out,
                org_id=org_id,
                session_id=session_id,
                user_id=user_id,
                call_id=call_id,
                accepted=accepted,
                explicit=explicit,
                occurred_at=occurred,
                files=matched_result.files,
                decision_attrs=scrubbed_decision,
                result_attrs=matched_result.result_attrs,
                position=position,
                translated_records=_translated_records,
            )
            continue

        patch = result.get("arguments") if result else None
        _emit_codex_decisions(
            out,
            org_id=org_id,
            session_id=session_id,
            user_id=user_id,
            call_id=call_id,
            accepted=accepted,
            explicit=explicit,
            occurred_at=occurred,
            files=_files_from_v4a(patch),
            decision_attrs=scrubbed_decision,
            result_attrs=_cx_scrub(result),
            position=position,
            translated_records=_translated_records,
        )

    if _shell_patch_batch is not None:
        for position, session_id, call_id, attrs in shell_results:
            if (session_id, call_id) in matched_shell_keys or not session_id.strip():
                continue
            patch = _v4a_from_shell_arguments(attrs.get("arguments"))
            if patch is None:
                _shell_patch_batch.clear_if_decision(session_id, call_id)
                continue
            scrubbed_result = _cx_scrub(attrs)
            if not isinstance(scrubbed_result, dict):
                continue
            matched_decision = _shell_patch_batch.pair_result(
                session_id,
                call_id,
                files=tuple(_files_from_v4a(patch)),
                result_attrs=scrubbed_result,
            )
            if matched_decision is None:
                continue
            matched_shell_keys.add((session_id, call_id))
            _emit_codex_decisions(
                out,
                org_id=org_id,
                session_id=session_id,
                user_id=matched_decision.user_id,
                call_id=call_id,
                accepted=matched_decision.accepted,
                explicit=matched_decision.explicit,
                occurred_at=matched_decision.occurred_at,
                files=_files_from_v4a(patch),
                decision_attrs=matched_decision.decision_attrs,
                result_attrs=scrubbed_result,
                position=position,
                translated_records=_translated_records,
            )
    return out


_TRANSLATORS = [
    _copilot_decisions,
    _claude_code_decisions,
    _codex_decisions,
]


def parse_otlp_decisions(
    payload: dict[str, object] | Sequence[tuple[dict[str, object], dict[str, object]]],
    *,
    org_id: str,
    _translated_records: set[int] | None = None,
    _shell_patch_batch: _CodexShellPatchBatch | None = None,
) -> list[DeveloperDecision]:
    """Map an OTLP/JSON ExportLogsServiceRequest into DeveloperDecision facts.

    Concatenates every external vendor translator's output; each self-filters
    by event name.
    """
    out: list[DeveloperDecision] = []
    for translate in _TRANSLATORS:
        if translate is _codex_decisions:
            out.extend(
                _codex_decisions(
                    payload,
                    org_id=org_id,
                    _translated_records=_translated_records,
                    _shell_patch_batch=_shell_patch_batch,
                )
            )
        else:
            out.extend(
                translate(
                    payload, org_id=org_id, _translated_records=_translated_records
                )
            )
    return out


@dataclass(frozen=True)
class OTLPCaptureResult:
    """Parsed external-vendor Facts and record/container counts for one OTLP batch."""

    decisions: list[DeveloperDecision]
    records_received: int
    records_translated: int
    records_untranslated: int
    records_malformed: int
    malformed_containers: int


_FIRST_PARTY_RECORD_BODIES = frozenset(
    {
        "sediment.tool_decision",
        "sediment.edit_observation",
        "sediment.rejected_edit",
        "sediment.retry_linkage",
    }
)


def has_first_party_sediment_records(payload: dict[str, object]) -> bool:
    """True when a log record body is a retired first-party sediment event."""
    return any(
        _body(record) in _FIRST_PARTY_RECORD_BODIES
        for _, record in _iter_records(payload)
    )


def parse_otlp_logs(
    payload: dict[str, object],
    *,
    org_id: str,
    codex_shell_patch_batch: _CodexShellPatchBatch | None = None,
) -> OTLPCaptureResult:
    """Walk the OTLP envelope once and dispatch external translators over the cached list."""
    counts: Counter[str] = Counter()
    records = list(_iter_records(payload, counts=counts))
    objects = len(records)
    translated: set[int] = set()
    decisions = parse_otlp_decisions(
        records,
        org_id=org_id,
        _translated_records=translated,
        _shell_patch_batch=codex_shell_patch_batch,
    )
    return OTLPCaptureResult(
        decisions=decisions,
        records_received=objects + counts["records_malformed"],
        records_translated=len(translated),
        records_untranslated=objects - len(translated),
        records_malformed=counts["records_malformed"],
        malformed_containers=counts["malformed_containers"],
    )
