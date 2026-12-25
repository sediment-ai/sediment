# SPDX-License-Identifier: AGPL-3.0-or-later
"""Deterministic basic credential redaction for facts before storage."""

from __future__ import annotations

import re
from collections import Counter
from enum import StrEnum
from typing import TypeVar, cast
from collections.abc import Callable
from urllib.parse import quote

from .models import (
    CIOutcome,
    CI_REASON_MAX_LENGTH,
    DeveloperDecision,
    EditObservation,
    InferenceCall,
    InferenceMessage,
    Push,
    RejectedEdit,
    RetryLinkage,
    ReasoningPart,
    TextPart,
    ToolCallPart,
    ToolCallResponsePart,
)

REDACTION_MARKER = "[REDACTED_CREDENTIAL]"


class RedactionReason(StrEnum):
    """Closed vocabulary for counted credential replacements."""

    STRUCTURED_CREDENTIAL = "structured_credential"
    AUTHORIZATION_HEADER = "authorization_header"
    API_KEY_ASSIGNMENT = "api_key_assignment"
    BEARER_TOKEN = "bearer_token"
    PROVIDER_KEY = "provider_key"
    URL_CREDENTIALS = "url_credentials"


RedactableFact = (
    InferenceCall
    | DeveloperDecision
    | EditObservation
    | RejectedEdit
    | RetryLinkage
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
    reason: RedactionReason,
    counts: Counter[RedactionReason],
    replacement: Callable[[re.Match[str]], str],
) -> str:
    def apply(match: re.Match[str]) -> str:
        counts[reason] += 1
        return replacement(match)

    return pattern.sub(apply, value)


def _redact_text(value: str, counts: Counter[RedactionReason]) -> str:
    value = _replace(
        _AUTHORIZATION_HEADER,
        value,
        RedactionReason.AUTHORIZATION_HEADER,
        counts,
        lambda match: match.group("prefix") + REDACTION_MARKER,
    )

    def redact_quoted_assignment(match: re.Match[str]) -> str:
        key = match.group("key")
        credential = match.group("credential")
        if not _credential_key(key) or credential == REDACTION_MARKER:
            return match.group(0)
        counts[RedactionReason.STRUCTURED_CREDENTIAL] += 1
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
        counts[RedactionReason.API_KEY_ASSIGNMENT] += 1
        quote = match.group("quote") or ""
        closing_quote = match.group("closing_quote") or ""
        return match.group("prefix") + quote + REDACTION_MARKER + closing_quote

    value = _API_KEY_ASSIGNMENT.sub(redact_assignment, value)
    value = _replace(
        _BEARER,
        value,
        RedactionReason.BEARER_TOKEN,
        counts,
        lambda match: match.group("prefix") + REDACTION_MARKER,
    )
    return _replace(
        _PROVIDER_KEY,
        value,
        RedactionReason.PROVIDER_KEY,
        counts,
        lambda _match: REDACTION_MARKER,
    )


def _redact_structured(value: str, counts: Counter[RedactionReason]) -> str:
    if value in {REDACTION_MARKER, f"Bearer {REDACTION_MARKER}"}:
        return value
    bearer = _BEARER.fullmatch(value)
    counts[RedactionReason.STRUCTURED_CREDENTIAL] += 1
    if bearer is not None:
        return bearer.group("prefix") + REDACTION_MARKER
    return REDACTION_MARKER


def _redact_json(value: object, counts: Counter[RedactionReason]) -> object:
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


def _structured_credentials(value: object) -> set[str]:
    credentials: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if _credential_key(key) and isinstance(item, str):
                if item in {REDACTION_MARKER, f"Bearer {REDACTION_MARKER}"}:
                    continue
                bearer = _BEARER.fullmatch(item)
                credential = bearer.group("credential") if bearer is not None else item
                if credential:
                    credentials.add(credential)
            else:
                credentials.update(_structured_credentials(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            credentials.update(_structured_credentials(item))
    return credentials


def _known_credentials_pattern(credentials: set[str]) -> re.Pattern[str] | None:
    """Compile once per Fact; every string leaf reuses the pattern."""
    ordered = sorted(credentials, key=lambda item: (-len(item), item))
    if not ordered:
        return None
    alternatives = "|".join(re.escape(credential) for credential in ordered)
    return re.compile(rf"^(?:{alternatives})$", re.MULTILINE)


def _redact_known_credentials(
    value: str,
    pattern: re.Pattern[str] | None,
    counts: Counter[RedactionReason],
) -> str:
    if pattern is None:
        return value
    return _replace(
        pattern,
        value,
        RedactionReason.STRUCTURED_CREDENTIAL,
        counts,
        lambda _match: REDACTION_MARKER,
    )


def _redact_known_credentials_json(
    value: object,
    pattern: re.Pattern[str] | None,
    counts: Counter[RedactionReason],
) -> object:
    """Propagate structured credentials through every JSON string leaf."""
    if isinstance(value, dict):
        return {
            key: _redact_known_credentials_json(item, pattern, counts)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_known_credentials_json(item, pattern, counts) for item in value]
    if isinstance(value, tuple):
        return tuple(
            _redact_known_credentials_json(item, pattern, counts) for item in value
        )
    if isinstance(value, str):
        return _redact_known_credentials(value, pattern, counts)
    return value


def _redact_inference_message(
    message: InferenceMessage,
    pattern: re.Pattern[str] | None,
    counts: Counter[RedactionReason],
) -> InferenceMessage:
    parts = []
    for part in message.parts:
        if isinstance(part, (TextPart, ReasoningPart)):
            text = _redact_text(part.content, counts)
            parts.append(
                part.model_copy(
                    update={"content": _redact_known_credentials(text, pattern, counts)}
                )
            )
        elif isinstance(part, ToolCallPart):
            arguments = _redact_json(part.arguments, counts)
            parts.append(
                part.model_copy(
                    update={
                        "arguments": _redact_known_credentials_json(
                            arguments, pattern, counts
                        )
                    }
                )
            )
        elif isinstance(part, ToolCallResponsePart):
            result = _redact_json(part.result, counts)
            parts.append(
                part.model_copy(
                    update={
                        "result": _redact_known_credentials_json(
                            result, pattern, counts
                        )
                    }
                )
            )
    return message.model_copy(update={"parts": parts})


def redact_fact(fact: FactT) -> tuple[FactT, Counter[RedactionReason]]:
    """Return a redacted model copy and per-reason replacement counts."""
    counts: Counter[RedactionReason] = Counter()
    if isinstance(fact, Push):

        def redact_url_credentials(match: re.Match[str]) -> str:
            if match.group("userinfo") == _URL_REDACTION_MARKER:
                return match.group(0)
            counts[RedactionReason.URL_CREDENTIALS] += 1
            return match.group("prefix") + _URL_REDACTION_MARKER + "@"

        clone_url = _URL_CREDENTIALS.sub(redact_url_credentials, fact.clone_url)
        clone_url = _redact_text(clone_url, counts)
        return cast(FactT, fact.model_copy(update={"clone_url": clone_url})), counts
    updates: dict[str, object] = {"raw": _redact_json(fact.raw, counts)}
    if isinstance(fact, InferenceCall):
        pattern = _known_credentials_pattern(
            {
                credential
                for message in (*fact.input_messages, *fact.output_messages)
                for part in message.parts
                if isinstance(part, (ToolCallPart, ToolCallResponsePart))
                for credential in _structured_credentials(
                    part.arguments if isinstance(part, ToolCallPart) else part.result
                )
            }
        )
        updates.update(
            raw=_redact_known_credentials_json(updates["raw"], pattern, counts),
            input_messages=[
                _redact_inference_message(message, pattern, counts)
                for message in fact.input_messages
            ],
            output_messages=[
                _redact_inference_message(message, pattern, counts)
                for message in fact.output_messages
            ],
        )
    elif isinstance(fact, EditObservation):
        updates.update(
            applied_text=_redact_text(fact.applied_text, counts),
            observed_file_text=_redact_text(fact.observed_file_text, counts),
        )
    elif isinstance(fact, RejectedEdit):
        updates["proposed"] = _redact_text(fact.proposed, counts)
    elif isinstance(fact, CIOutcome) and fact.reason is not None:
        pattern = _known_credentials_pattern(_structured_credentials(fact.raw))
        reason = _redact_text(fact.reason, counts)
        reason = _redact_known_credentials(reason, pattern, counts)
        if len(reason) > CI_REASON_MAX_LENGTH:
            reason = (
                reason[: CI_REASON_MAX_LENGTH - len(REDACTION_MARKER)]
                + REDACTION_MARKER
            )
        updates["reason"] = reason
    redacted = fact.model_copy(update=updates)
    return cast(FactT, redacted), counts
