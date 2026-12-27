# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pure keyword selection of exact evidence from bounded Session sources."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import BeforeValidator, ConfigDict, Field
from sediment_core import (
    ContextCommitAnchor,
    ContextCommitMatch,
    EvidenceReadItem,
    NonEmptyId,
)
from sediment_core.evidence import (
    CONTEXT_SCAN_PART_LIMIT,
    ContextScanMetadata,
    EvidenceIndex,
    EvidenceReadError,
    EvidenceSchemaVersion,
    encode_evidence_json,
    validate_evidence_numbers,
)

CONTEXT_QUERY_BYTES_LIMIT = 2_048
CONTEXT_MIN_RESPONSE_BYTES = 4_096
CONTEXT_MAX_RESPONSE_BYTES = 65_536
CONTEXT_DEFAULT_RESPONSE_BYTES = 16_384
CONTEXT_ENVELOPE_BYTES = 2_048
CONTEXT_ITEM_LIMIT = 8
CONTEXT_STATE_BYTES_LIMIT = 32 * 1024 * 1024
CONTEXT_STATE_ENTRY_BYTES = 512
CONTEXT_SKIP_REASONS = (
    "reasoning_part",
    "non_finite_number",
    "no_match",
    "repeated_content",
    "item_limit",
    "response_budget",
)
CONTEXT_DISCOVERY_SKIP_REASONS = (
    "reasoning_part",
    "non_finite_number",
    "unmatched_part",
    "unmatched_session",
    "candidate_limit",
    "response_budget",
)
_CONTEXT_STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "did",
        "do",
        "does",
        "for",
        "from",
        "how",
        "i",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "with",
    ]
)


def _policy_version(value: object) -> object:
    if type(value) is not int or value != 2:
        raise ValueError("unsupported context policy version")
    return value


ContextPolicyVersion = Annotated[Literal[2], BeforeValidator(_policy_version)]


@dataclass(frozen=True)
class ContextRetrievalPolicy:
    """Version 2 pins the token, ranking, exclusion, and packing rules."""

    policy_version: ContextPolicyVersion = 2

    def __post_init__(self) -> None:
        if type(self.policy_version) is not int or self.policy_version != 2:
            raise ValueError("unsupported context retrieval policy")


@dataclass(frozen=True)
class ContextRetrievalCoverage:
    __pydantic_config__ = ConfigDict(extra="forbid", revalidate_instances="always")

    visible_inference_calls: EvidenceIndex
    quarantined_inference_calls: EvidenceIndex
    scanned_parts: EvidenceIndex
    complete_visible_scan: Literal[True]


@dataclass(frozen=True)
class ContextRetrievalSkipped:
    __pydantic_config__ = ConfigDict(extra="forbid", revalidate_instances="always")

    reasoning_part: EvidenceIndex
    non_finite_number: EvidenceIndex
    no_match: EvidenceIndex
    repeated_content: EvidenceIndex
    item_limit: EvidenceIndex
    response_budget: EvidenceIndex


@dataclass(frozen=True)
class ContextRetrievalItem:
    __pydantic_config__ = ConfigDict(extra="forbid", revalidate_instances="always")

    score: Annotated[int, Field(strict=True, ge=1)]
    evidence: EvidenceReadItem


@dataclass(frozen=True, kw_only=True)
class ContextRetrievalResult:
    __pydantic_config__ = ConfigDict(extra="forbid", revalidate_instances="always")

    schema_version: EvidenceSchemaVersion
    policy_version: ContextPolicyVersion
    source_session_id: NonEmptyId
    quarantine_revision: EvidenceIndex
    status: Literal["matched", "no_match", "budget_exhausted"]
    capture_completeness: Literal["unknown"]
    coverage: ContextRetrievalCoverage
    skipped: ContextRetrievalSkipped
    items: Annotated[
        tuple[ContextRetrievalItem, ...], Field(max_length=CONTEXT_ITEM_LIMIT)
    ]


@dataclass(frozen=True)
class ContextDiscoveryPolicy:
    """Version 2 counts distinct matches within each authorized Session."""

    policy_version: ContextPolicyVersion = 2

    def __post_init__(self) -> None:
        if type(self.policy_version) is not int or self.policy_version != 2:
            raise ValueError("unsupported context discovery policy")


@dataclass(frozen=True)
class ContextDiscoveryCoverage:
    __pydantic_config__ = ConfigDict(extra="forbid", revalidate_instances="always")

    authorized_sessions: EvidenceIndex
    found_sessions: EvidenceIndex
    visible_inference_calls: EvidenceIndex
    quarantined_inference_calls: EvidenceIndex
    scanned_parts: EvidenceIndex
    matched_parts: EvidenceIndex
    complete_visible_scan: Literal[True]


@dataclass(frozen=True)
class ContextDiscoverySkipped:
    __pydantic_config__ = ConfigDict(extra="forbid", revalidate_instances="always")

    reasoning_part: EvidenceIndex
    non_finite_number: EvidenceIndex
    unmatched_part: EvidenceIndex
    unmatched_session: EvidenceIndex
    candidate_limit: EvidenceIndex
    response_budget: EvidenceIndex


@dataclass(frozen=True)
class ContextDiscoveryItem:
    __pydantic_config__ = ConfigDict(extra="forbid", revalidate_instances="always")

    session_id: NonEmptyId
    score: EvidenceIndex
    matched_parts: EvidenceIndex
    preview: EvidenceReadItem | None
    commit_match: ContextCommitMatch | None


@dataclass(frozen=True, kw_only=True)
class ContextDiscoveryResult:
    __pydantic_config__ = ConfigDict(extra="forbid", revalidate_instances="always")

    schema_version: EvidenceSchemaVersion
    policy_version: ContextPolicyVersion
    quarantine_revision: EvidenceIndex
    capture_completeness: Literal["unknown"]
    commit: ContextCommitAnchor | None
    status: Literal["matched", "no_match", "budget_exhausted"]
    coverage: ContextDiscoveryCoverage
    skipped: ContextDiscoverySkipped
    items: Annotated[
        tuple[ContextDiscoveryItem, ...], Field(max_length=CONTEXT_ITEM_LIMIT)
    ]


def _context_tokens(text: str) -> set[str]:
    """Lowercase ASCII identifiers and digit runs, dropping English stopwords."""
    return {
        match.group().lower()
        for match in re.finditer(r"[A-Za-z_][A-Za-z_0-9]*|[0-9]+", text)
    } - _CONTEXT_STOPWORDS


def context_query_tokens(query: str) -> set[str]:
    """Validate a question without echoing content; return meaningful tokens."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("invalid context query")
    try:
        encoded = query.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("invalid context query") from None
    if len(encoded) > CONTEXT_QUERY_BYTES_LIMIT:
        raise ValueError("invalid context query")
    tokens = _context_tokens(query)
    if not tokens:
        raise ValueError("invalid context query")
    return tokens


def _strict_json(value: object) -> str:
    validate_evidence_numbers(value)
    return json.dumps(
        value, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")
    )


def _search_text(item: EvidenceReadItem) -> str:
    part = item.part
    if part.type == "text":
        return part.content
    if part.type == "tool_call":
        malformed = part.arguments is None
        return f"{part.name} " + _strict_json(
            part.arguments_raw if malformed else part.arguments
        )
    if part.type == "tool_call_response":
        return _strict_json(part.result)
    raise ValueError("reasoning has no retrieval text")


def _rank_key(item: ContextRetrievalItem) -> tuple:
    reference = item.evidence.reference
    # A timedelta preserves microsecond ties across the entire datetime range;
    # floating-point Unix timestamps can collapse distinct observed instants.
    newest_first = datetime.max.replace(
        tzinfo=UTC
    ) - item.evidence.observed_at.astimezone(UTC)
    return (
        -item.score,
        newest_first,
        reference.inference_call_id,
        0 if reference.side == "input" else 1,
        reference.message_index,
        reference.part_index,
    )


def _content_key(item: EvidenceReadItem) -> str:
    # finish_reason stays out: an output carries one, its echo as input doesn't.
    return _strict_json(
        {"role": item.role, "part": item.part.model_dump(mode="python")}
    )


def _discovery_rank_key(item: ContextDiscoveryItem) -> tuple:
    return item.commit_match is None, -item.score, item.session_id


def _candidate(
    item: EvidenceReadItem,
    query_tokens: set[str],
    skipped: Counter[str],
    unmatched_reason: Literal["no_match", "unmatched_part"],
) -> ContextRetrievalItem | None:
    if item.part.type == "reasoning":
        skipped["reasoning_part"] += 1
        return None
    try:
        score = len(query_tokens & _context_tokens(_search_text(item)))
    except EvidenceReadError:
        skipped["non_finite_number"] += 1
        return None
    if not score:
        skipped[unmatched_reason] += 1
        return None
    return ContextRetrievalItem(score, item)


def _pack_candidates[Item](
    candidates: Iterable[Item], contract: type[Item], max_bytes: int
) -> tuple[tuple[Item, ...], int, int]:
    selected = []
    limited = oversized = 0
    remaining = max_bytes - CONTEXT_ENVELOPE_BYTES
    for candidate in candidates:
        if len(selected) == CONTEXT_ITEM_LIMIT:
            limited += 1
            continue
        comma_bytes = int(bool(selected))
        try:
            encoded = encode_evidence_json(
                candidate, contract, max_bytes=remaining - comma_bytes
            )
        except EvidenceReadError as exc:
            if exc.detail["reason"] != "evidence_response_limit":
                raise
            oversized += 1
            continue
        remaining -= len(encoded) + comma_bytes
        selected.append(candidate)
    return tuple(selected), limited, oversized


def _check_state_bytes(size: int) -> None:
    if size > CONTEXT_STATE_BYTES_LIMIT:
        raise EvidenceReadError(
            "retrieval_state_limit", limit_bytes=CONTEXT_STATE_BYTES_LIMIT
        )


def _state_encoding_size(value: ContextRetrievalItem) -> int:
    try:
        return len(
            encode_evidence_json(
                value, ContextRetrievalItem, max_bytes=CONTEXT_STATE_BYTES_LIMIT
            )
        )
    except EvidenceReadError as exc:
        if exc.detail["reason"] != "evidence_response_limit":
            raise
        raise EvidenceReadError(
            "retrieval_state_limit", limit_bytes=CONTEXT_STATE_BYTES_LIMIT
        ) from None


def _validate_response_budget(max_bytes: int) -> None:
    if (
        type(max_bytes) is not int
        or not CONTEXT_MIN_RESPONSE_BYTES <= max_bytes <= CONTEXT_MAX_RESPONSE_BYTES
    ):
        raise ValueError("invalid context response budget")


@dataclass
class _SessionMatches:
    """Distinct keys and retained winners, each with its largest encoded size."""

    keys: set[str | bytes] = field(default_factory=set)
    best: dict[str | bytes | None, tuple[ContextRetrievalItem, int]] = field(
        default_factory=dict
    )


def _distinct_matches(
    metadata: ContextScanMetadata,
    items: Iterable[tuple[NonEmptyId, EvidenceReadItem]],
    query_tokens: set[str],
    skipped: Counter[str],
    *,
    discovery: bool,
) -> tuple[dict[NonEmptyId, _SessionMatches], int]:
    """Count content keys per Session across the entire scan.

    Retrieval keeps one winner per key. Discovery needs only a count and one
    preview, so it keeps key digests and one winner per Session.
    """
    sessions = {session.session_id: _SessionMatches() for session in metadata.sessions}
    unmatched_reason = "unmatched_part" if discovery else "no_match"
    state_bytes = len(sessions) * CONTEXT_STATE_ENTRY_BYTES if discovery else 0
    _check_state_bytes(state_bytes)
    scanned_parts = distinct = 0
    for identifier, item in items:
        if identifier not in sessions:
            raise ValueError("context scan Session mismatch")
        scanned_parts += 1
        candidate = _candidate(item, query_tokens, skipped, unmatched_reason)
        if candidate is None:
            continue
        matches = sessions[identifier]
        content = _content_key(item)
        key = sha256(content.encode("ascii")).digest() if discovery else content
        if key not in matches.keys:
            distinct += 1
            if distinct > CONTEXT_SCAN_PART_LIMIT:
                raise EvidenceReadError(
                    "retrieval_state_limit", limit_bytes=CONTEXT_STATE_BYTES_LIMIT
                )
            # The entry allowance covers a digest.
            state_bytes += CONTEXT_STATE_ENTRY_BYTES + (0 if discovery else len(key))
            matches.keys.add(key)
        elif not discovery:
            skipped["repeated_content"] += 1
        size = _state_encoding_size(candidate)
        slot = None if discovery else key
        best, reserved = matches.best.get(slot, (candidate, 0))
        state_bytes += max(0, size - reserved)
        _check_state_bytes(state_bytes)
        matches.best[slot] = (
            min(best, candidate, key=_rank_key),
            max(size, reserved),
        )
    return sessions, scanned_parts


def retrieve_context_stream(
    metadata: ContextScanMetadata,
    items: Iterable[tuple[NonEmptyId, EvidenceReadItem]],
    query: str,
    max_bytes: int = CONTEXT_DEFAULT_RESPONSE_BYTES,
    policy: ContextRetrievalPolicy = ContextRetrievalPolicy(),
) -> ContextRetrievalResult:
    """Reduce a complete Session stream with exact keys and bounded state."""
    query_tokens = context_query_tokens(query)
    _validate_response_budget(max_bytes)
    if len(metadata.sessions) != 1:
        raise ValueError("retrieval scan requires one found Session")
    session_id = metadata.sessions[0].session_id
    skipped = Counter(dict.fromkeys(CONTEXT_SKIP_REASONS, 0))
    sessions, scanned_parts = _distinct_matches(
        metadata, items, query_tokens, skipped, discovery=False
    )
    groups = sessions[session_id].best
    selected, skipped["item_limit"], skipped["response_budget"] = _pack_candidates(
        sorted((best for best, _ in groups.values()), key=_rank_key),
        ContextRetrievalItem,
        max_bytes,
    )
    result = ContextRetrievalResult(
        schema_version=1,
        policy_version=policy.policy_version,
        source_session_id=session_id,
        quarantine_revision=metadata.quarantine_revision,
        status="matched" if selected else "budget_exhausted" if groups else "no_match",
        capture_completeness="unknown",
        coverage=ContextRetrievalCoverage(
            visible_inference_calls=metadata.visible_inference_calls,
            quarantined_inference_calls=metadata.quarantined_inference_calls,
            scanned_parts=scanned_parts,
            complete_visible_scan=True,
        ),
        skipped=ContextRetrievalSkipped(**skipped),
        items=selected,
    )
    encode_evidence_json(
        replace(result, items=()),
        ContextRetrievalResult,
        max_bytes=CONTEXT_ENVELOPE_BYTES,
    )
    encode_evidence_json(result, ContextRetrievalResult, max_bytes=max_bytes)
    return result


def discover_context_stream(
    metadata: ContextScanMetadata,
    items: Iterable[tuple[NonEmptyId, EvidenceReadItem]],
    query: str,
    max_bytes: int = CONTEXT_DEFAULT_RESPONSE_BYTES,
    policy: ContextDiscoveryPolicy = ContextDiscoveryPolicy(),
) -> ContextDiscoveryResult:
    """Count distinct matches and one best preview per found Session."""
    query_tokens = context_query_tokens(query)
    _validate_response_budget(max_bytes)
    skipped = Counter(dict.fromkeys(CONTEXT_DISCOVERY_SKIP_REASONS, 0))
    sessions, scanned_parts = _distinct_matches(
        metadata, items, query_tokens, skipped, discovery=True
    )
    matched_parts = sum(len(matches.keys) for matches in sessions.values())
    candidates = []
    for session in metadata.sessions:
        matches = sessions[session.session_id]
        best, _ = matches.best.get(None, (None, 0))
        if best is None and session.commit_match is None:
            skipped["unmatched_session"] += 1
            continue
        candidates.append(
            ContextDiscoveryItem(
                session.session_id,
                best.score if best else 0,
                len(matches.keys),
                best.evidence if best else None,
                session.commit_match,
            )
        )
    selected, skipped["candidate_limit"], skipped["response_budget"] = _pack_candidates(
        sorted(candidates, key=_discovery_rank_key),
        ContextDiscoveryItem,
        max_bytes,
    )
    result = ContextDiscoveryResult(
        schema_version=1,
        policy_version=policy.policy_version,
        quarantine_revision=metadata.quarantine_revision,
        capture_completeness="unknown",
        commit=metadata.commit,
        status="matched"
        if selected
        else "budget_exhausted"
        if candidates
        else "no_match",
        coverage=ContextDiscoveryCoverage(
            metadata.authorized_sessions,
            len(metadata.sessions),
            metadata.visible_inference_calls,
            metadata.quarantined_inference_calls,
            scanned_parts,
            matched_parts,
            True,
        ),
        skipped=ContextDiscoverySkipped(**skipped),
        items=selected,
    )
    encode_evidence_json(
        replace(result, items=()),
        ContextDiscoveryResult,
        max_bytes=CONTEXT_ENVELOPE_BYTES,
    )
    encode_evidence_json(result, ContextDiscoveryResult, max_bytes=max_bytes)
    return result
