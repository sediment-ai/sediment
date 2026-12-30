# SPDX-License-Identifier: AGPL-3.0-or-later
"""Deterministic, audited content transformations before storage (ADR 0032).

Basic redaction replaces recognized credentials. Representation handling
replaces what PostgreSQL's TEXT and JSON can't hold. Both apply to descriptive
content only; models reject the same values in identities.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from itertools import chain
from typing import TypeVar, cast
from collections.abc import Callable, Iterable
from urllib.parse import quote

from .models import (
    CIOutcome,
    CI_REASON_MAX_LENGTH,
    DeveloperDecision,
    EditObservation,
    InferenceCall,
    InferenceMessage,
    IngestTransformation,
    Push,
    RejectedEdit,
    RetryLinkage,
    ReasoningPart,
    TextPart,
    ToolCallObservation,
    ToolCallPart,
    ToolCallResponsePart,
    TransformationOperation,
    TransformationReason,
    VendorRetentionObservation,
    tool_input_digest,
)

REDACTION_MARKER = "[REDACTED_CREDENTIAL]"


RedactableFact = (
    InferenceCall
    | DeveloperDecision
    | EditObservation
    | RejectedEdit
    | RetryLinkage
    | VendorRetentionObservation
    | ToolCallObservation
    | CIOutcome
    | Push
)
FactT = TypeVar("FactT", bound=RedactableFact)

_BEARER = re.compile(
    r"(?i)(?P<prefix>\bBearer[ \t]+)"
    r"(?P<credential>[A-Za-z0-9\-._~+/]{16,}=*)"
)
_AUTHORIZATION_HEADER = re.compile(
    r"(?i)(?P<prefix>\bAuthorization\s*[:=]\s*Bearer[ \t]+)"
    r"(?P<credential>[A-Za-z0-9\-._~+/]{16,}=*)"
)
# A backslash always starts an escape and never a plain character, so a quoted
# value has one tiling and the possessive loop never backtracks into it.
# A line break terminates a truncated credential, including a trailing escape.
_QUOTED_STRUCTURED_ASSIGNMENT = re.compile(
    r"(?P<prefix>(?P<label_quote>['\"])(?P<key>[^'\"]+)"
    r"(?P=label_quote)\s*:\s*)"
    r"(?P<quote>['\"])"
    r"(?P<credential>(?:\\[^\n]?|(?!(?P=quote))[^\\\n])++)"
    r"(?:(?P<closing_quote>(?P=quote))|(?=\n)|\Z)"
)
_API_KEY_ASSIGNMENT = re.compile(
    # Scan each whole label once, including leading CLI hyphens. Starting
    # again after each hyphen makes a long nonmatching label quadratic.
    r"(?i)(?<![A-Za-z0-9_-])(?P<prefix>(?P<label_quote>['\"]?)"
    r"(?:[A-Za-z0-9_-]*[_-])?api[_ -]?key(?P=label_quote)\s*[:=]\s*)"
    r"(?:"
    r"(?P<quote>['\"])(?P<quoted>[^'\"\s]{8,})"
    r"(?:(?P<closing_quote>(?P=quote))|\Z)"
    r"|(?P<bare>[A-Za-z0-9\-._~+/]{16,}=*)"
    r")"
)
_PROVIDER_KEY = re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{16,}(?![A-Za-z0-9_-])")
# Find each authority delimiter, even in embedded URLs. urlsplit ignores
# tabs and line breaks. Match through them without rewriting unrelated text.
# Greediness picks the last @ before the end of the authority.
_URL_CREDENTIALS = re.compile(
    r"(?<=[A-Za-z0-9+.-])(?P<prefix>[\t\r\n]*:[\t\r\n]*/[\t\r\n]*/)"
    r"(?P<userinfo>[^/?#]+)@"
)
_URL_REDACTION_MARKER = quote(REDACTION_MARKER, safe="")


def _credential_key(key: object) -> bool:
    if not isinstance(key, str):
        return False
    normalized = key.casefold().replace("-", "_")
    return normalized in {
        "authorization",
        "proxy_authorization",
        "x_api_key",
        "api_key",
        "apikey",
    } or normalized.endswith("_api_key")


def _replace(
    pattern: re.Pattern[str],
    value: str,
    reason: TransformationReason,
    counts: Counter[TransformationReason],
    replacement: Callable[[re.Match[str]], str],
) -> str:
    def apply(match: re.Match[str]) -> str:
        counts[reason] += 1
        return replacement(match)

    return pattern.sub(apply, value)


def _redact_text(value: str, counts: Counter[TransformationReason]) -> str:
    value = _replace(
        _AUTHORIZATION_HEADER,
        value,
        TransformationReason.AUTHORIZATION_HEADER,
        counts,
        lambda match: match.group("prefix") + REDACTION_MARKER,
    )

    def redact_quoted_assignment(match: re.Match[str]) -> str:
        key = match.group("key")
        credential = match.group("credential")
        if not _credential_key(key) or credential == REDACTION_MARKER:
            return match.group(0)
        counts[TransformationReason.STRUCTURED_CREDENTIAL] += 1
        return (
            match.group("prefix")
            + match.group("quote")
            + REDACTION_MARKER
            + (match.group("closing_quote") or "")
        )

    value = _QUOTED_STRUCTURED_ASSIGNMENT.sub(redact_quoted_assignment, value)

    def redact_assignment(match: re.Match[str]) -> str:
        credential = match.group("quoted") or match.group("bare")
        if credential == REDACTION_MARKER:
            return match.group(0)
        counts[TransformationReason.API_KEY_ASSIGNMENT] += 1
        quote = match.group("quote") or ""
        closing_quote = match.group("closing_quote") or ""
        return match.group("prefix") + quote + REDACTION_MARKER + closing_quote

    value = _API_KEY_ASSIGNMENT.sub(redact_assignment, value)
    value = _replace(
        _BEARER,
        value,
        TransformationReason.BEARER_TOKEN,
        counts,
        lambda match: match.group("prefix") + REDACTION_MARKER,
    )
    return _replace(
        _PROVIDER_KEY,
        value,
        TransformationReason.PROVIDER_KEY,
        counts,
        lambda _match: REDACTION_MARKER,
    )


def _redact_structured(value: str, counts: Counter[TransformationReason]) -> str:
    if value in {REDACTION_MARKER, f"Bearer {REDACTION_MARKER}"}:
        return value
    bearer = _BEARER.fullmatch(value)
    counts[TransformationReason.STRUCTURED_CREDENTIAL] += 1
    if bearer is not None:
        return bearer.group("prefix") + REDACTION_MARKER
    return REDACTION_MARKER


def _redact_json(value: object, counts: Counter[TransformationReason]) -> object:
    if isinstance(value, dict):
        return {
            key: (
                _redact_structured(item, counts)
                if _credential_key(key) and isinstance(item, str)
                else _redact_json(item, counts)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_json(item, counts) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_json(item, counts) for item in value)
    if isinstance(value, str):
        return _redact_text(value, counts)
    return value


# A shorter value, or one of these words, can be an ordinary line of text.
_MIN_PROPAGATED_CREDENTIAL_LENGTH = 8
_PLACEHOLDER_CREDENTIALS = frozenset(
    {
        "anything",
        "no-key-required",
        "not-needed",
        "not-required",
        "placeholder",
        "sk-no-key-required",
        "undefined",
        "your-api-key",
        "your_api_key",
    }
)


def _propagates(credential: str) -> bool:
    """Say whether a line that equals this value identifies the credential."""
    return (
        len(credential) >= _MIN_PROPAGATED_CREDENTIAL_LENGTH
        and "\n" not in credential
        and credential.casefold() not in _PLACEHOLDER_CREDENTIALS
    )


def _collect_credentials(value: object, known: set[str]) -> None:
    """Add each structured credential that whole-line propagation can match.

    A credential that doesn't propagate is still redacted where it was captured.
    """
    if isinstance(value, dict):
        for key, item in value.items():
            if _credential_key(key) and isinstance(item, str):
                bearer = _BEARER.fullmatch(item)
                credential = bearer.group("credential") if bearer is not None else item
                if _propagates(credential):
                    known.add(credential)
            else:
                _collect_credentials(item, known)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_credentials(item, known)


def _known_credentials(values: Iterable[object]) -> frozenset[str]:
    known: set[str] = set()
    for value in values:
        _collect_credentials(_storable_json(value, Counter()), known)
    return frozenset(known - {REDACTION_MARKER, f"Bearer {REDACTION_MARKER}"})


def _redact_known_credentials(
    value: str, known: frozenset[str], counts: Counter[TransformationReason]
) -> str:
    """Replace whole lines by set lookup, so work is linear in the Fact's size."""
    if not known:
        return value
    lines = value.split("\n")
    for index, line in enumerate(lines):
        if line in known:
            lines[index] = REDACTION_MARKER
            counts[TransformationReason.STRUCTURED_CREDENTIAL] += 1
    return "\n".join(lines)


def _redact_known_credentials_json(
    value: object,
    known: frozenset[str],
    counts: Counter[TransformationReason],
) -> object:
    """Propagate structured credentials through every JSON string leaf."""
    if isinstance(value, dict):
        return {
            key: _redact_known_credentials_json(item, known, counts)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_known_credentials_json(item, known, counts) for item in value]
    if isinstance(value, tuple):
        return tuple(
            _redact_known_credentials_json(item, known, counts) for item in value
        )
    if isinstance(value, str):
        return _redact_known_credentials(value, known, counts)
    return value


_REPLACEMENT = "\ufffd"
_UNSTORABLE_CODE_POINT = re.compile("[\x00\ud800-\udfff]")
# CPython refuses to print an integer above 4,300 digits by default.
_MAX_INTEGER_BITS = 14_000
_REPRESENTATION_OPERATIONS = {
    TransformationReason.NUL_CODE_POINT: TransformationOperation.REPLACED,
    TransformationReason.UNPAIRED_SURROGATE: TransformationOperation.REPLACED,
    TransformationReason.NON_FINITE_NUMBER: TransformationOperation.NULLED,
    TransformationReason.NUMBER_OUT_OF_RANGE: TransformationOperation.NULLED,
}


def _storable_text(value: str, counts: Counter[TransformationReason]) -> str:
    """Replace each code point that PostgreSQL TEXT can't hold with U+FFFD."""

    def replace(match: re.Match[str]) -> str:
        counts[
            TransformationReason.NUL_CODE_POINT
            if match.group() == "\x00"
            else TransformationReason.UNPAIRED_SURROGATE
        ] += 1
        return _REPLACEMENT

    return _UNSTORABLE_CODE_POINT.sub(replace, value)


def _storable_number(
    value: int | float, counts: Counter[TransformationReason]
) -> int | float | None:
    """Null a number that JSON can't represent, without guessing a value."""
    if isinstance(value, float) and not math.isfinite(value):
        counts[TransformationReason.NON_FINITE_NUMBER] += 1
        return None
    if isinstance(value, int) and value.bit_length() > _MAX_INTEGER_BITS:
        counts[TransformationReason.NUMBER_OUT_OF_RANGE] += 1
        return None
    return value


def _storable_object(
    value: dict[object, object], counts: Counter[TransformationReason]
) -> dict[str, object]:
    """Keep every member and its order, even when two keys become equal."""
    names: list[str] = []
    for key in value:
        if isinstance(key, str):
            names.append(_storable_text(key, counts))
        elif isinstance(key, (int, float)) and _storable_number(key, counts) is None:
            names.append(_REPLACEMENT)
        else:
            names.append(json.dumps(key))
    # An unchanged key keeps its name; a changed one yields to it.
    taken = {name for key, name in zip(value, names, strict=True) if key == name}
    result: dict[str, object] = {}
    for (key, item), name in zip(value.items(), names, strict=True):
        if key != name:
            while name in taken:
                name += _REPLACEMENT
            taken.add(name)
        result[name] = _storable_json(item, counts)
    return result


def _storable_json(value: object, counts: Counter[TransformationReason]) -> object:
    if isinstance(value, str):
        return _storable_text(value, counts)
    if isinstance(value, dict):
        return _storable_object(value, counts)
    if isinstance(value, (list, tuple)):
        return [_storable_json(item, counts) for item in value]
    if isinstance(value, (int, float)):
        return _storable_number(value, counts)
    return value


def _count_markers(value: object) -> int:
    if isinstance(value, str):
        return value.count(REDACTION_MARKER)
    if isinstance(value, dict):
        return sum(map(_count_markers, value.values()))
    if isinstance(value, (list, tuple)):
        return sum(map(_count_markers, value))
    return 0


class _Audit:
    """Collect transformations by safe location, with one total for the log.

    A sender can redact content before it stores or sends it (ADR 0017). The
    marker is the only trace of that, so ``content`` records one that no earlier
    pass explains. Training then excludes the text like any other changed text.
    """

    def __init__(self, earlier: Iterable[IngestTransformation] = ()) -> None:
        self.explained = {item.location for item in earlier}
        self.entries: list[IngestTransformation] = []
        self.totals: Counter[TransformationReason] = Counter()

    def record(self, location: str, counts: Counter[TransformationReason]) -> None:
        self.totals.update(counts)
        self.entries.extend(
            IngestTransformation(
                location=location,
                operation=_REPRESENTATION_OPERATIONS.get(
                    reason, TransformationOperation.REDACTED
                ),
                reason=reason,
                count=counts[reason],
            )
            for reason in TransformationReason
            if counts[reason]
        )

    def content(self, location: str, value: object) -> None:
        if location not in self.explained and (found := _count_markers(value)):
            reason = TransformationReason.STRUCTURED_CREDENTIAL
            self.record(location, Counter({reason: found}))

    def text(
        self,
        location: str,
        value: str,
        redact: Callable[[str, Counter[TransformationReason]], str] | None = None,
    ) -> str:
        counts: Counter[TransformationReason] = Counter()
        value = _storable_text(value, counts)
        if redact is not None:
            value = redact(value, counts)
        self.record(location, counts)
        return value

    def json(
        self, location: str, value: object, known: frozenset[str] = frozenset()
    ) -> object:
        counts: Counter[TransformationReason] = Counter()
        value = _redact_json(_storable_json(value, counts), counts)
        value = _redact_known_credentials_json(value, known, counts)
        self.record(location, counts)
        return value


def _transform_message(
    message: InferenceMessage,
    known: frozenset[str],
    audit: _Audit,
    location: str,
) -> InferenceMessage:
    def redact(value: str, counts: Counter[TransformationReason]) -> str:
        return _redact_known_credentials(_redact_text(value, counts), known, counts)

    parts = []
    for index, part in enumerate(message.parts):
        path = f"{location}/parts/{index}"
        updates: dict[str, object]
        for name in ("content", "name", "arguments", "arguments_raw", "result"):
            audit.content(f"{path}/{name}", getattr(part, name, None))
        if isinstance(part, (TextPart, ReasoningPart)):
            updates = {"content": audit.text(f"{path}/content", part.content, redact)}
        elif isinstance(part, ToolCallPart):
            updates = {
                "name": audit.text(f"{path}/name", part.name),
                "arguments": audit.json(f"{path}/arguments", part.arguments, known),
                "arguments_raw": audit.json(
                    f"{path}/arguments_raw", part.arguments_raw, known
                ),
            }
        else:
            updates = {"result": audit.json(f"{path}/result", part.result, known)}
        parts.append(part.model_copy(update=updates))
    audit.content(f"{location}/role", message.role)
    updates = {"parts": parts, "role": audit.text(f"{location}/role", message.role)}
    if message.finish_reason is not None:
        audit.content(f"{location}/finish_reason", message.finish_reason)
        updates["finish_reason"] = audit.text(
            f"{location}/finish_reason", message.finish_reason
        )
    return message.model_copy(update=updates)


def _redact_clone_url(value: str, counts: Counter[TransformationReason]) -> str:
    def replace(match: re.Match[str]) -> str:
        if match.group("userinfo") == _URL_REDACTION_MARKER:
            return match.group(0)
        counts[TransformationReason.URL_CREDENTIALS] += 1
        return match.group("prefix") + _URL_REDACTION_MARKER + "@"

    return _redact_text(_URL_CREDENTIALS.sub(replace, value), counts)


def _transform_inference_call(fact: InferenceCall, audit: _Audit) -> dict[str, object]:
    tool_values = (
        (part.arguments if part.arguments is not None else part.arguments_raw)
        if isinstance(part, ToolCallPart)
        else part.result
        for message in (*fact.input_messages, *fact.output_messages)
        for part in message.parts
        if isinstance(part, (ToolCallPart, ToolCallResponsePart))
    )
    known = _known_credentials(chain((fact.raw,), tool_values))
    return {
        "raw": audit.json("/raw", fact.raw, known),
        **{
            side: [
                _transform_message(message, known, audit, f"/{side}/{index}")
                for index, message in enumerate(getattr(fact, side))
            ]
            for side in ("input_messages", "output_messages")
        },
    }


# These name a source contract or location. Redaction covers `reason` and `raw`.
_CI_DESCRIPTIVE_FIELDS = (
    "workflow_name",
    "run_url",
    "provider_result",
    "error_type",
    "source_event_type",
    "source_spec_version",
)


def _transform_ci_outcome(fact: CIOutcome, audit: _Audit) -> dict[str, object]:
    updates: dict[str, object] = {"raw": audit.json("/raw", fact.raw)}
    for name in _CI_DESCRIPTIVE_FIELDS:
        if (value := getattr(fact, name)) is not None:
            updates[name] = audit.text(f"/{name}", value)
    if fact.reason is not None:
        known = _known_credentials([fact.raw])
        reason = audit.text(
            "/reason",
            fact.reason,
            lambda value, counts: _redact_known_credentials(
                _redact_text(value, counts), known, counts
            ),
        )
        if len(reason) > CI_REASON_MAX_LENGTH:
            reason = (
                reason[: CI_REASON_MAX_LENGTH - len(REDACTION_MARKER)]
                + REDACTION_MARKER
            )
        updates["reason"] = reason
    return updates


def redact_fact(fact: FactT) -> tuple[FactT, Counter[TransformationReason]]:
    """Return a storable model copy and its per-reason replacement counts.

    The copy's ``ingest_transformations`` says where each change happened. A
    second pass over a stored Fact changes and records nothing.
    """
    audit = _Audit(fact.ingest_transformations)
    updates: dict[str, object]
    if isinstance(fact, Push):
        updates = {
            "clone_url": audit.text("/clone_url", fact.clone_url, _redact_clone_url)
        }
    elif isinstance(fact, InferenceCall):
        updates = _transform_inference_call(fact, audit)
    elif isinstance(fact, CIOutcome):
        updates = _transform_ci_outcome(fact, audit)
    else:
        updates = {"raw": audit.json("/raw", fact.raw)}
        fields: tuple[str, ...] = ()
        if isinstance(fact, EditObservation):
            fields = (
                "applied_text",
                "removed_text",
                "context_before",
                "context_after",
                "observed_file_text",
            )
        elif isinstance(fact, RejectedEdit):
            fields = ("proposed", "removed_text", "context_before", "context_after")
        elif isinstance(fact, ToolCallObservation):
            fields = ("tool_input",)
            safe_paths = []
            for path in fact.file_paths:
                audit.content("/file_paths", path)
                cleaned = audit.text("/file_paths", path, _redact_text)
                if cleaned == path and REDACTION_MARKER not in path:
                    safe_paths.append(path)
            updates["file_paths"] = safe_paths
        for name in fields:
            if (value := getattr(fact, name)) is not None:
                audit.content(f"/{name}", value)
                updates[name] = audit.text(f"/{name}", value, _redact_text)
        if isinstance(stored := updates.get("tool_input"), str):
            # Never keep a digest of the unredacted input.
            updates["tool_input_sha256"] = tool_input_digest(stored)
    updates["ingest_transformations"] = [*fact.ingest_transformations, *audit.entries]
    return cast(FactT, fact.model_copy(update=updates)), audit.totals
