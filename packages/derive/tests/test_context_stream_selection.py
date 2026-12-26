# SPDX-License-Identifier: AGPL-3.0-or-later
"""Streamed keyword selection preserves accounting and order independence."""

from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta, timezone
import itertools
import json
import random

import pytest

import sediment_core as core
from sediment_core.evidence import (
    ContextScanMetadata,
    ContextScanSession,
    EvidenceReadError,
    encode_evidence_json,
)
from sediment_derive import context_retrieval as retrieval

T0 = datetime(2026, 9, 23, tzinfo=UTC)


def item(content, identifier="call", **changes):
    part = core.TextPart(content=content) if isinstance(content, str) else content
    return replace(
        core.EvidenceReadItem(
            core.EvidenceReference(identifier, "input", 0, 0),
            T0,
            "user",
            None,
            part,
        ),
        **changes,
    )


def source(*items):
    return ContextScanMetadata(
        authorized_sessions=1,
        quarantine_revision=7,
        visible_inference_calls=len({i.reference.inference_call_id for i in items}),
        quarantined_inference_calls=2,
        sessions=(ContextScanSession("session", None),),
        commit=None,
    ), [("session", i) for i in items]


def session(identifier, items, match):
    return ContextScanSession(identifier, match), items


def discovery_source(*sessions):
    items = [(header.session_id, i) for header, parts in sessions for i in parts]
    return ContextScanMetadata(
        authorized_sessions=len(sessions) + 1,
        quarantine_revision=7,
        visible_inference_calls=len({i.reference.inference_call_id for _, i in items}),
        quarantined_inference_calls=2,
        sessions=tuple(header for header, _ in sessions),
        commit=core.ContextCommitAnchor("github", "github.com", "42", "a" * 40),
    ), items


def streamed(value, query="parser", budget=16384, *, order=None):
    name = (
        "discover_context_stream"
        if value[0].commit is not None
        else "retrieve_context_stream"
    )
    selector = getattr(retrieval, name, None)
    assert callable(selector), f"{name} must reduce a complete one-shot stream"
    metadata, items = value
    consumed = []

    def once():
        for occurrence in items if order is None else order:
            consumed.append(occurrence)
            yield occurrence

    result = selector(metadata, once(), query, budget)
    assert len(consumed) == len(items)
    return result


def wire(result, budget=65536):
    return encode_evidence_json(result, type(result), max_bytes=budget)


def assert_parity(value, query="parser", budget=16384, *, order=None, repeats=0):
    result = streamed(value, query, budget, order=order)
    if order is not None:
        assert wire(result, budget) == wire(streamed(value, query, budget), budget)
    skipped, coverage = asdict(result.skipped), result.coverage
    if value[0].commit is not None:
        assert coverage.scanned_parts == len(value[1])
        assert coverage.scanned_parts == (
            repeats
            + coverage.matched_parts
            + skipped["reasoning_part"]
            + skipped["non_finite_number"]
            + skipped["unmatched_part"]
        )
        assert coverage.found_sessions == (
            len(result.items)
            + skipped["unmatched_session"]
            + skipped["candidate_limit"]
            + skipped["response_budget"]
        )
    else:
        assert coverage.scanned_parts == len(result.items) + sum(skipped.values())
    return result


def test_retrieval_stream_preserves_occurrences_under_every_permutation():
    value = source(
        item("parser failure", "older", observed_at=T0 - timedelta(days=1)),
        item("parser failure", "winner"),
        item("parser different", "other"),
        item(core.ReasoningPart(content="parser"), "reasoning"),
        item("unrelated", "no-match"),
    )
    _, items = value
    for order in itertools.permutations(items):
        result = assert_parity(value, "parser failure", order=order)
        assert result.items[0].evidence.reference.inference_call_id == "winner"


def test_discovery_stream_counts_distinct_matches_and_commit_only_sessions():
    witness = core.ContextCommitMatch("observation", "push", T0)
    value = discovery_source(
        session(
            "text", (item("parser failure", "z"), item("parser failure", "a")), None
        ),
        session("empty", (), None),
        session("commit-only", (), witness),
        session("anchored", (item("parser"),), witness),
    )
    _, items = value
    for order in itertools.permutations(items):
        result = assert_parity(value, "parser failure", order=order, repeats=1)
        assert result.coverage.matched_parts == 2
        assert result.items[-1].matched_parts == 1
        assert result.items[-1].preview.reference.inference_call_id == "a"
        assert result.items[1].preview is None


@pytest.mark.parametrize("discovery", [False, True])
def test_stream_keeps_strict_scalar_bytes_and_full_key_equivalence(discovery):
    original = core.ToolCallPart(
        id="unsearchable_alias",
        name="parser",
        arguments={"z": "\x00\ud800😀", "n": 2**100, "f": -0.0, "a": True},
    )
    reordered = original.model_copy(
        update={"arguments": dict(reversed(list(original.arguments.items())))}
    )
    parts = (
        item(original, "a"),
        item(reordered, "z"),
        item(original.model_copy(update={"id": "different"}), "tool-id"),
        item(original, "role", role="assistant"),
        item(original, "finish", finish_reason="stop"),
        item("parser 😀", "emoji"),
        item("parser \ud83d\ude00", "surrogates"),
        item("parser", "role-scalar", role="😀"),
        item("parser", "role-pair", role="\ud83d\ude00"),
        item("parser", "finish-scalar", finish_reason="😀"),
        item("parser", "finish-pair", finish_reason="\ud83d\ude00"),
        item(core.ToolCallResponsePart(id="nan", result={"q": float("nan")}), "nan"),
        item(
            core.ToolCallPart(id="inf", name="other", arguments={"x": [float("inf")]}),
            "inf",
        ),
        item(core.ReasoningPart(content="parser"), "reasoning"),
    )
    value = discovery_source(session("s", parts, None)) if discovery else source(*parts)
    _, occurrences = value
    for order in (occurrences, list(reversed(occurrences))):
        result = assert_parity(value, budget=65536, order=order, repeats=5)
        assert result.skipped.non_finite_number == 2
        assert result.skipped.reasoning_part == 1
        assert b'"z":' in wire(result)
        assert b'"f":-0.0' in wire(result)
        assert wire(result).index(b'"z":') < wire(result).index(b'"n":')
    assert_parity(value, "unsearchable_alias")


def test_stream_rank_preserves_precise_instants_and_reference_ties():
    latest = datetime.max.replace(tzinfo=UTC) - timedelta(days=1)
    specs = (
        ("z", "input", 0, 0, latest),
        ("a", "input", 0, 0, latest - timedelta(microseconds=1)),
        ("a", "input", 0, 1, T0),
        ("a", "input", 1, 0, T0),
        ("a", "output", 0, 0, T0.astimezone(timezone(timedelta(hours=2)))),
        ("b", "input", 0, 0, T0),
    )
    value = source(
        *(
            item(
                f"parser {n}",
                reference=core.EvidenceReference(identifier, side, message, part),
                observed_at=observed,
            )
            for n, (identifier, side, message, part, observed) in enumerate(specs)
        )
    )
    _, occurrences = value
    occurrences = occurrences.copy()
    random.Random(101).shuffle(occurrences)
    assert_parity(value, order=occurrences)


def test_stream_keeps_packing_precedence_and_continues_after_oversized_group():
    huge = "parser " + "x" * 5000
    value = source(item(huge, "a"), item(huge, "b"), item("parser small", "c"))
    result = assert_parity(value, budget=4096)
    assert result.skipped.repeated_content == result.skipped.response_budget == 1
    value = source(
        *(item(f"parser {n}", f"{n:02}") for n in range(10)),
        item("parser 0", "duplicate"),
    )
    result = assert_parity(value, budget=65536)
    assert result.skipped.item_limit == 2 and result.skipped.repeated_content == 1
    first, second = item("parser " + "x" * 1400, "a"), item("parser " + "y" * 1400, "b")
    size = len(
        encode_evidence_json(
            retrieval.ContextRetrievalItem(1, first), retrieval.ContextRetrievalItem
        )
    )
    budget = 2048 + 2 * size + 1
    assert len(assert_parity(source(first, second), budget=budget).items) == 2
    assert len(assert_parity(source(first, second), budget=budget - 1).items) == 1


@pytest.mark.parametrize("commit", [False, True])
def test_discovery_keeps_oversized_best_preview_even_with_smaller_match(commit):
    value = discovery_source(
        session(
            "s",
            (item("parser failure " + "x" * 5000, "a"), item("parser", "b")),
            core.ContextCommitMatch("observation", "push", T0) if commit else None,
        )
    )
    result = assert_parity(value, "parser failure", budget=4096)
    assert result.status == "budget_exhausted"
    assert result.coverage.matched_parts == 2


def group_bytes(part):
    key = json.dumps(
        {
            "role": part.role,
            "part": part.part.model_dump(mode="python"),
        },
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return len(key) + item_bytes(part) + 512


def item_bytes(part):
    candidate = retrieval.ContextRetrievalItem(1, part)
    return len(encode_evidence_json(candidate, type(candidate)))


@pytest.mark.parametrize("discovery", [False, True])
def test_state_reservation_is_exact_monotone_and_permutation_independent(
    monkeypatch, discovery
):
    small = item("parser", "a")
    large = item("parser", "z" * 4096)
    value = (
        discovery_source(session("s", (small, large), None))
        if discovery
        else source(small, large)
    )
    _, occurrences = value
    size = item_bytes(large) + 2 * 512 if discovery else group_bytes(large)
    for order in itertools.permutations(occurrences):
        monkeypatch.setattr(retrieval, "CONTEXT_STATE_BYTES_LIMIT", size, raising=False)
        assert_parity(value, order=order, repeats=1)
        monkeypatch.setattr(retrieval, "CONTEXT_STATE_BYTES_LIMIT", size - 1)
        with pytest.raises(EvidenceReadError) as caught:
            streamed(value, order=order)
        assert caught.value.detail == {
            "reason": "retrieval_state_limit",
            "limit_bytes": size - 1,
        }


@pytest.mark.parametrize("field", ["role", "finish_reason", "inference_call_id"])
def test_long_shared_metadata_has_explicit_state_refusal(field):
    # One stored call/message carries this metadata once for its 100 parts.
    long = "r" * (400 * 1024)
    value = source(
        *(
            item(
                f"parser {n}",
                reference=core.EvidenceReference(
                    long if field == "inference_call_id" else "call", "input", 0, n
                ),
                **({field: long} if field != "inference_call_id" else {}),
            )
            for n in range(100)
        )
    )
    with pytest.raises(EvidenceReadError) as caught:
        streamed(value)
    assert caught.value.detail == {
        "reason": "retrieval_state_limit",
        "limit_bytes": 32 * 1024 * 1024,
    }


@pytest.mark.parametrize("discovery", [False, True])
def test_empty_and_unmatched_streams_preserve_complete_status(discovery):
    for parts in ((), (item("unrelated"),)):
        value = (
            discovery_source(session("s", parts, None)) if discovery else source(*parts)
        )
        assert assert_parity(value).status == "no_match"


@pytest.mark.parametrize("discovery", [False, True])
def test_stream_validates_query_and_budget_before_consuming(discovery):
    name = "discover_context_stream" if discovery else "retrieve_context_stream"
    selector = getattr(retrieval, name, None)
    assert callable(selector), f"{name} must validate before scanning"
    metadata, _ = source()

    def forbidden():
        raise AssertionError("invalid request consumed the source")
        yield

    for query, budget in (("the and", 4096), ("parser", True), ("parser", 4095)):
        with pytest.raises(ValueError):
            selector(metadata, forbidden(), query, budget)


def test_discovery_charges_every_found_session_even_without_matches(monkeypatch):
    value = discovery_source(*(session(str(n), (), None) for n in range(3)))
    monkeypatch.setattr(retrieval, "CONTEXT_STATE_BYTES_LIMIT", 3 * 512)
    assert assert_parity(value).skipped.unmatched_session == 3
    monkeypatch.setattr(retrieval, "CONTEXT_STATE_BYTES_LIMIT", 3 * 512 - 1)
    with pytest.raises(EvidenceReadError) as caught:
        streamed(value)
    assert caught.value.detail == {
        "reason": "retrieval_state_limit",
        "limit_bytes": 3 * 512 - 1,
    }


@pytest.mark.parametrize("discovery", [False, True])
def test_state_bounds_the_aggregate_of_distinct_groups_or_sessions(
    monkeypatch, discovery
):
    parts = (item("parser one", "a"), item("parser two", "b"))
    value = (
        discovery_source(
            *(session(str(n), (part,), None) for n, part in enumerate(parts))
        )
        if discovery
        else source(*parts)
    )
    size = (
        sum(map(item_bytes, parts)) + 4 * 512
        if discovery
        else sum(map(group_bytes, parts))
    )
    _, occurrences = value
    for order in itertools.permutations(occurrences):
        monkeypatch.setattr(retrieval, "CONTEXT_STATE_BYTES_LIMIT", size)
        assert_parity(value, order=order)
        monkeypatch.setattr(retrieval, "CONTEXT_STATE_BYTES_LIMIT", size - 1)
        with pytest.raises(EvidenceReadError) as caught:
            streamed(value, order=order)
        assert caught.value.detail == {
            "reason": "retrieval_state_limit",
            "limit_bytes": size - 1,
        }


@pytest.mark.parametrize("discovery", [False, True])
def test_stream_declines_an_individually_oversized_state_encoding(
    monkeypatch, discovery
):
    part = item("parser " + "x" * 3000)
    value = discovery_source(session("s", (part,), None)) if discovery else source(part)
    monkeypatch.setattr(retrieval, "CONTEXT_STATE_BYTES_LIMIT", 2048)
    with pytest.raises(EvidenceReadError) as caught:
        streamed(value)
    assert caught.value.detail == {
        "reason": "retrieval_state_limit",
        "limit_bytes": 2048,
    }


def test_stream_never_replaces_an_oversized_winner_with_a_smaller_duplicate():
    value = source(
        item("parser", "a" * 4096),
        item("parser", "z"),
        item("parser small", "other"),
    )
    result = assert_parity(value, budget=4096)
    assert [part.evidence.reference.inference_call_id for part in result.items] == [
        "other"
    ]
    assert result.skipped.repeated_content == result.skipped.response_budget == 1


@pytest.mark.parametrize("discovery", [False, True])
def test_stream_propagates_interruption_without_a_partial_result(discovery):
    selector = (
        retrieval.discover_context_stream
        if discovery
        else retrieval.retrieve_context_stream
    )
    metadata, _ = source()

    def interrupted():
        yield "session", item("parser")
        raise RuntimeError("source interrupted")

    with pytest.raises(RuntimeError, match="source interrupted"):
        selector(metadata, interrupted(), "parser")


@pytest.mark.parametrize("discovery", [False, True])
def test_stream_reduces_all_10100_growing_history_occurrences(discovery):
    parts = []
    for call in range(100):
        for message in range(2 * call + 2):
            output = message == 2 * call + 1
            parts.append(
                item(
                    f"parser message{message}",
                    reference=core.EvidenceReference(
                        f"call-{call:03}",
                        "output" if output else "input",
                        0 if output else message,
                        0,
                    ),
                    observed_at=T0 + timedelta(seconds=call),
                    role="assistant" if message % 2 else "user",
                    finish_reason="stop" if output else None,
                )
            )
    value = (
        discovery_source(session("session", tuple(parts), None))
        if discovery
        else source(*parts)
    )
    _, occurrences = value
    occurrences = occurrences.copy()
    random.Random(101).shuffle(occurrences)
    result = assert_parity(value, budget=65536, order=occurrences, repeats=9900)
    assert result.coverage.scanned_parts == 10_100
    if discovery:
        assert result.coverage.matched_parts == 200
        assert result.items[0].matched_parts == 200
    else:
        assert result.skipped.repeated_content == 9900
        assert result.skipped.item_limit == 192


@pytest.mark.parametrize("discovery", [False, True])
def test_stream_bounds_distinct_group_count_across_sessions(monkeypatch, discovery):
    monkeypatch.setattr(retrieval, "CONTEXT_SCAN_PART_LIMIT", 1)
    a, b = item("parser", "a"), item("parser", "b")
    assert_parity(
        discovery_source(session("s", (a, b), None)) if discovery else source(a, b),
        repeats=1,
    )
    value = (
        discovery_source(session("s", (a,), None), session("t", (b,), None))
        if discovery
        else source(a, item("parser two", "b"))
    )
    _, occurrences = value
    for order in itertools.permutations(occurrences):
        with pytest.raises(EvidenceReadError) as caught:
            streamed(value, order=order)
        assert caught.value.detail == {
            "reason": "retrieval_state_limit",
            "limit_bytes": 32 * 1024 * 1024,
        }


@pytest.mark.parametrize("discovery", [False, True])
def test_stream_rejects_occurrences_outside_its_header(discovery):
    selector = (
        retrieval.discover_context_stream
        if discovery
        else retrieval.retrieve_context_stream
    )
    metadata, _ = source()
    with pytest.raises(ValueError, match="scan Session mismatch"):
        selector(metadata, iter((("different", item("parser")),)), "parser")


def test_retrieval_stream_requires_exactly_one_found_session():
    metadata, _ = source()
    with pytest.raises(ValueError, match="requires one found Session"):
        retrieval.retrieve_context_stream(
            replace(metadata, sessions=()), iter(()), "parser"
        )


@pytest.mark.parametrize("discovery", [False, True])
def test_chunked_stream_matches_eager_text_selection_at_exact_limits(
    monkeypatch, discovery
):
    text = "parser " + "x" * 2200
    old = item(text, "old")
    new = item(text, "new", observed_at=T0 + timedelta(seconds=1))
    extra = item("parser alternative", "extra")
    value = (
        discovery_source(session("session", (old, extra, new), None))
        if discovery
        else source(old, extra, new)
    )
    _, occurrences = value
    eager = {}
    for _, part in sorted(
        occurrences, key=lambda pair: pair[1].observed_at, reverse=True
    ):
        eager.setdefault(part.part.content, part)
    representatives = tuple(
        retrieval.ContextRetrievalItem(1, part) for part in eager.values()
    )
    expected = (
        (retrieval.ContextDiscoveryItem("session", 1, len(eager), new, None),)
        if discovery
        else representatives
    )
    state = (
        max(map(item_bytes, eager.values())) + (1 + len(eager)) * 512
        if discovery
        else sum(map(group_bytes, eager.values()))
    )
    budget = 2048 + len(b",".join(encode_evidence_json(i, type(i)) for i in expected))
    for order in itertools.permutations(occurrences):
        for width in (1, 2, 3):

            def chunks():
                return itertools.chain.from_iterable(itertools.batched(order, width))

            monkeypatch.setattr(retrieval, "CONTEXT_STATE_BYTES_LIMIT", state)
            result = assert_parity(value, budget=budget, order=chunks(), repeats=1)
            assert result.items == expected
            short = streamed(value, budget=budget - 1, order=chunks())
            assert short.items == expected[:-1]
            assert short.skipped.response_budget == 1
            monkeypatch.setattr(retrieval, "CONTEXT_STATE_BYTES_LIMIT", state - 1)
            with pytest.raises(EvidenceReadError) as caught:
                streamed(value, order=chunks())
            assert caught.value.detail == {
                "reason": "retrieval_state_limit",
                "limit_bytes": state - 1,
            }


@pytest.mark.parametrize("discovery", [False, True])
def test_captured_output_and_its_input_echo_count_once(discovery):
    from sediment_capture.gateway import LiteLLMAdapter

    question = {"role": "user", "content": "why did the parser fail"}
    answer = {"role": "assistant", "content": "the parser failed on tabs"}
    turns = (
        ([question], answer),
        (
            [question, answer, {"role": "user", "content": "thanks"}],
            {"role": "assistant", "content": "welcome"},
        ),
    )
    parts = []
    for n, (messages, output) in enumerate(turns):
        call = LiteLLMAdapter().normalize(
            {
                "messages": messages,
                "response": {"choices": [{"finish_reason": "stop", "message": output}]},
            },
            session_id="session",
            user_id=None,
            org_id="testorg",
        )
        for side in ("input", "output"):
            for index, message in enumerate(getattr(call, f"{side}_messages")):
                parts.append(
                    item(
                        message.parts[0],
                        reference=core.EvidenceReference(f"call-{n}", side, index, 0),
                        observed_at=T0 + timedelta(seconds=n),
                        role=message.role,
                        finish_reason=message.finish_reason,
                    )
                )
    assert [p.finish_reason for p in parts if p.role == "assistant"] == [
        "stop",
        None,
        "stop",
    ]
    value = (
        discovery_source(session("session", tuple(parts), None))
        if discovery
        else source(*parts)
    )
    for order in itertools.permutations(value[1]):
        result = assert_parity(value, order=order, repeats=2)
        if discovery:
            assert result.items[0].matched_parts == 2
        else:
            assert result.skipped.repeated_content == len(result.items) == 2


def test_discovery_state_grows_by_one_entry_per_distinct_match(monkeypatch):
    parts = tuple(item(f"parser {n:03} " + "x" * 4096, f"{n:03}") for n in range(100))
    value = discovery_source(session("s", parts, None))
    size = item_bytes(parts[0]) + 101 * 512
    assert size < sum(map(group_bytes, parts)) // 10
    monkeypatch.setattr(retrieval, "CONTEXT_STATE_BYTES_LIMIT", size)
    assert assert_parity(value).items[0].matched_parts == 100
    monkeypatch.setattr(retrieval, "CONTEXT_STATE_BYTES_LIMIT", size - 1)
    with pytest.raises(EvidenceReadError):
        streamed(value)
