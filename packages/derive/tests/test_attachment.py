# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Tests for the shared decision and Inference call join (ADR 0004, ADR 0023).

A reference resolves inside its organization, Session and namespace. A decision
that a producer stored again without its path is subsumed by the siblings that
name one. A decision that has no such sibling always stays.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import permutations

import pytest

from sediment_core import (
    AgentHarness,
    DeveloperDecision,
    InteractionMode,
    GatewayProvider,
    InferenceCall,
    InferenceMessage,
    TextPart,
    ToolCallPart,
)
from sediment_derive.attachment import (
    DECISION_ATTACHMENT_SKIP_REASONS,
    join_decisions_by_call_ref,
    join_decisions_by_call_ref_result,
)

ORG = "acme-corp"
AT = datetime(2026, 7, 15, 12, 0, 0, tzinfo=UTC)


def _inference_call(
    session_id: str,
    call_id: str,
    tool_calls: list[ToolCallPart] | None = None,
    *,
    org_id: str = ORG,
) -> InferenceCall:
    return InferenceCall(
        org_id=org_id,
        session_id=session_id,
        user_id="dev",
        gateway_provider=GatewayProvider.LITELLM,
        model="claude-sonnet-5",
        input_messages=[InferenceMessage(role="user", parts=[TextPart(content="hi")])],
        output_messages=[
            InferenceMessage(
                role="assistant",
                parts=[TextPart(content="ok"), *(tool_calls or [])],
            )
        ],
        input_tokens=10,
        output_tokens=5,
        duration_ms=50,
        model_call_id=call_id,
        observed_at=AT,
        captured_at=AT,
    )


def _tool_call(call_id: str) -> ToolCallPart:
    return ToolCallPart(id=call_id, name="Edit", arguments={"file_path": "a.py"})


def _decision(
    call_id: str | None,
    *,
    file_path: str | None,
    agent_harness: AgentHarness = AgentHarness.CODEX,
    accepted: bool = True,
    occurred_at: datetime = AT,
    org_id: str = ORG,
    session_id: str = "s1",
) -> DeveloperDecision:
    return DeveloperDecision(
        org_id=org_id,
        session_id=session_id,
        user_id="dev",
        agent_harness=agent_harness,
        file_path=file_path,
        verdict_kind=("explicit_accept" if accepted else "explicit_reject"),
        interaction_mode=InteractionMode.AGENT,
        # Agents name tools `tool...`. Everything else is a gateway ID.
        call_ref_kind=call_id
        and ("tool_call" if call_id.startswith("tool") else "model_call"),
        call_ref_id=call_id,
        occurred_at=occurred_at,
    )


def _ordered(*decisions: DeveloperDecision) -> list[DeveloperDecision]:
    return sorted(
        decisions, key=lambda decision: (decision.occurred_at, decision.decision_id)
    )


def test_pathless_row_dropped_when_keyed_siblings_present() -> None:
    """A Codex redelivery's file_path=None row is subsumed by its keyed
    per-file siblings and dropped; the siblings themselves are kept."""
    completion = _inference_call("s1", "call-1")
    empty = _decision("call-1", file_path=None)
    sib_a = _decision("call-1", file_path="a.py")
    sib_b = _decision("call-1", file_path="b.py")

    decisions_for = join_decisions_by_call_ref([completion], [empty, sib_a, sib_b])

    assert decisions_for[completion.inference_call_id] == _ordered(sib_a, sib_b)


def test_pathless_row_kept_when_no_keyed_siblings() -> None:
    """A genuine no-path Codex decision (no keyed sibling for its call_id)
    is a real decision, not a subsumed redelivery artifact — it passes
    through the join untouched."""
    completion = _inference_call("s1", "call-2")
    empty = _decision("call-2", file_path=None)

    decisions_for = join_decisions_by_call_ref([completion], [empty])

    assert decisions_for[completion.inference_call_id] == [empty]


@pytest.mark.parametrize("harness", list(AgentHarness))
def test_the_pathless_collapse_does_not_depend_on_the_harness(harness) -> None:
    """Any producer can lose a tool result at an export batch boundary."""
    completion = _inference_call("s1", "call-3")
    pathless = _decision("call-3", file_path=None, agent_harness=harness)
    sibling = _decision("call-3", file_path="a.py", agent_harness=harness)

    decisions_for = join_decisions_by_call_ref([completion], [pathless, sibling])

    assert decisions_for[completion.inference_call_id] == [sibling]


def test_undated_rows_are_never_proven_equal() -> None:
    completion = _inference_call("s1", "call-3")
    rows = [
        _decision("call-3", file_path=path).model_copy(update={"occurred_at": None})
        for path in (None, "a.py")
    ]
    [attached] = join_decisions_by_call_ref([completion], rows).values()
    assert {row.file_path for row in attached} == {None, "a.py"}


def test_codex_keyed_siblings_stay_distinct_from_each_other() -> None:
    """The collapse is asymmetric: only the empty-path row is subsumed.
    Per-file keyed rows never collapse into each other, even though they
    share the same (org_id, agent_harness, call_id) group."""
    completion = _inference_call("s1", "call-4")
    accept_a = _decision("call-4", file_path="a.py", accepted=True)
    reject_b = _decision("call-4", file_path="b.py", accepted=False)

    decisions_for = join_decisions_by_call_ref([completion], [accept_a, reject_b])

    assert decisions_for[completion.inference_call_id] == _ordered(accept_a, reject_b)


def test_pathless_collapse_is_scoped_per_call_id() -> None:
    """Two different call_ids under the same org/agent_harness do not bleed into
    each other's collapse decision: call-5's empty row has a keyed sibling
    and is dropped; call-6's empty row has none and survives."""
    completion_5 = _inference_call("s1", "call-5")
    completion_6 = _inference_call("s1", "call-6")
    empty_5 = _decision("call-5", file_path=None)
    sib_5 = _decision("call-5", file_path="a.py")
    empty_6 = _decision("call-6", file_path=None)

    decisions_for = join_decisions_by_call_ref(
        [completion_5, completion_6], [empty_5, sib_5, empty_6]
    )

    assert decisions_for[completion_5.inference_call_id] == [sib_5]
    assert decisions_for[completion_6.inference_call_id] == [empty_6]


def test_codex_distinct_verdict_on_same_call_id_is_never_collapsed() -> None:
    """A genuine deny precedes an approved fan-out on the same call_id (the
    hook/policy re-prompt path): the reject's file_path=None row differs from
    the keyed accept siblings in accepted/occurred_at, so it is a distinct
    decision — collapsing it would flip the attributed completion's label from rejected to
    accept-only. Only a true redelivery (identical natural key minus
    file_path) is subsumed."""
    completion = _inference_call("s1", "call-7")
    reject = _decision(
        "call-7",
        file_path=None,
        accepted=False,
        occurred_at=AT,
    )
    accept_a = _decision(
        "call-7",
        file_path="a.py",
        accepted=True,
        occurred_at=AT + timedelta(seconds=30),
    )

    decisions_for = join_decisions_by_call_ref([completion], [reject, accept_a])

    assert decisions_for[completion.inference_call_id] == _ordered(reject, accept_a)


@pytest.mark.parametrize("same_instant", [False, True])
def test_codex_subsumption_uses_instants_in_repeated_hour(same_instant):
    from zoneinfo import ZoneInfo

    early = datetime(2026, 10, 25, 1, 30, tzinfo=ZoneInfo("Europe/London"), fold=0)
    other = early.astimezone(UTC) if same_instant else early.replace(fold=1)
    call = _inference_call("s1", "call-fold")
    empty = _decision("call-fold", file_path=None, occurred_at=early)
    keyed = _decision("call-fold", file_path="a.py", occurred_at=other)
    for inputs in permutations((empty, keyed)):
        result = join_decisions_by_call_ref_result([call], inputs)
        assert result.skipped == {}
        assert result.decisions_by_completion[call.inference_call_id] == (
            [keyed] if same_instant else [empty, keyed]
        )


# ── tool-call-id join ─────────────────────────────────────────────────────
# On real gateway traffic the completion's call_id is the gateway's own id
# (a LiteLLM UUID) while the decision carries the agent's tool-use id
# (toolu_…). These identifiers have different namespaces. The
# completion is therefore also reachable under its response tool-call ids.


def test_decision_joins_via_response_tool_call_id() -> None:
    completion = _inference_call(
        "s1", "litellm-uuid-1", tool_calls=[_tool_call("toolu_1")]
    )
    decision = _decision("toolu_1", file_path="a.py")

    decisions_for = join_decisions_by_call_ref([completion], [decision])

    assert decisions_for[completion.inference_call_id] == [decision]


def test_gateway_call_id_and_tool_call_id_join_the_same_inference_call() -> None:
    completion = _inference_call(
        "s1", "litellm-uuid-2", tool_calls=[_tool_call("toolu_2")]
    )
    via_gateway = _decision("litellm-uuid-2", file_path="a.py")
    via_tool = _decision("toolu_2", file_path="b.py")

    decisions_for = join_decisions_by_call_ref([completion], [via_gateway, via_tool])

    assert decisions_for[completion.inference_call_id] == _ordered(
        via_gateway, via_tool
    )


def test_model_call_id_and_structured_tool_call_id_join_the_same_fact() -> None:
    call = InferenceCall(
        inference_call_id="inference-1",
        org_id=ORG,
        session_id="s1",
        user_id="dev",
        gateway_provider=GatewayProvider.LITELLM,
        input_messages=[],
        output_messages=[
            InferenceMessage(
                role="assistant",
                parts=[
                    ToolCallPart(id="toolu-v2", name="Edit", arguments={"path": "a.py"})
                ],
            )
        ],
        model_call_id="model-v2",
        observed_at=AT,
        captured_at=AT,
    )
    via_model = _decision("model-v2", file_path="a.py")
    via_tool = _decision("toolu-v2", file_path="b.py")

    decisions_for = join_decisions_by_call_ref([call], [via_model, via_tool])

    assert decisions_for[call.inference_call_id] == _ordered(via_model, via_tool)


def test_tool_call_id_shared_by_two_completions_is_ambiguous() -> None:
    """Unique-or-drop applies to tool-call ids exactly as to gateway ids: an
    id resolving to two completions drops the decision (zero-poisoning)."""
    first = _inference_call("s1", "uuid-a", tool_calls=[_tool_call("toolu_dup")])
    second = _inference_call("s1", "uuid-b", tool_calls=[_tool_call("toolu_dup")])
    decision = _decision("toolu_dup", file_path="a.py")

    decisions_for = join_decisions_by_call_ref([first, second], [decision])

    assert decisions_for == {}


def test_equal_text_in_two_namespaces_names_two_calls() -> None:
    """A tool call ID can equal another call's gateway ID in the same Session."""
    by_model = _inference_call("s1", "tool-shared")
    by_tool = _inference_call("s1", "uuid", tool_calls=[_tool_call("tool-shared")])
    via_tool = _decision("tool-shared", file_path="a.py")
    via_model = _decision("tool-shared", file_path="b.py").model_copy(
        update={"call_ref_kind": "model_call"}
    )

    result = join_decisions_by_call_ref_result(
        [by_model, by_tool], [via_tool, via_model]
    )

    assert result.decisions_by_completion == {
        by_model.inference_call_id: [via_model],
        by_tool.inference_call_id: [via_tool],
    }
    assert not result.skipped


@pytest.mark.parametrize(
    "partial",
    [
        {"call_ref_kind": None},
        {"call_ref_id": None},
        {"call_ref_kind": "request"},
    ],
)
def test_an_incomplete_reference_is_unsupported_not_guessed(partial) -> None:
    """Storage refuses these. An offline caller can still supply one."""
    call = _inference_call("s1", "model", [_tool_call("tool")])
    decision = _decision("model", file_path="a.py").model_copy(update=partial)
    result = join_decisions_by_call_ref_result([call], [decision])
    assert not result.decisions_by_completion
    assert result.skipped == {"unsupported_decision_call_ref": 1}


def test_duplicate_tool_call_ids_within_one_completion_still_join() -> None:
    """The same tool-use id repeated inside one completion's tool_calls is
    one join candidate — within-completion repetition is not cross-completion
    ambiguity."""
    completion = _inference_call(
        "s1", "uuid-c", tool_calls=[_tool_call("toolu_3"), _tool_call("toolu_3")]
    )
    decision = _decision("toolu_3", file_path="a.py")

    decisions_for = join_decisions_by_call_ref([completion], [decision])

    assert decisions_for[completion.inference_call_id] == [decision]


def test_attachment_result_counts_each_unattached_decision_once() -> None:
    completion = _inference_call("s1", "matched")
    attached = _decision("matched", file_path="a.py")
    missing = _decision(None, file_path="b.py")
    unmatched = _decision("absent", file_path="c.py")
    ambiguous = _decision("tool-duplicate", file_path="d.py")
    duplicate_a = _inference_call("s1", "a", [_tool_call("tool-duplicate")])
    duplicate_b = _inference_call("s1", "b", [_tool_call("tool-duplicate")])

    result = join_decisions_by_call_ref_result(
        [completion, duplicate_a, duplicate_b],
        [attached, missing, unmatched, ambiguous],
    )

    assert result.decisions_by_completion == {completion.inference_call_id: [attached]}
    assert result.skipped == {
        "missing_decision_call_ref": 1,
        "unmatched_decision_call_ref": 1,
        "ambiguous_decision_call_ref": 1,
    }


def test_attachment_result_is_deterministic_under_shuffled_input() -> None:
    first = _inference_call("s1", "first")
    second = _inference_call("s2", "second")
    earlier = _decision(
        "first", file_path="a.py", occurred_at=AT - timedelta(seconds=1)
    )
    later = _decision("first", file_path="b.py")
    second_decision = _decision("second", file_path="c.py", session_id="s2")
    missing = _decision(None, file_path="d.py")
    unmatched = _decision("absent", file_path="e.py")

    ordered = join_decisions_by_call_ref_result(
        [first, second], [earlier, later, second_decision, missing, unmatched]
    )
    shuffled = join_decisions_by_call_ref_result(
        [second, first], [unmatched, second_decision, later, missing, earlier]
    )

    assert shuffled == ordered


@pytest.mark.parametrize("identity", ["gateway", "tool"])
@pytest.mark.parametrize(
    ("org_id", "session_id", "expected_reason"),
    [
        (ORG, "s1", None),
        (ORG, "s2", "unmatched_decision_call_ref"),
        ("other-org", "s1", "unmatched_decision_call_ref"),
        ("other-org", "s2", "unmatched_decision_call_ref"),
    ],
)
def test_unique_decision_attachment_requires_matching_scope(
    identity, org_id, session_id, expected_reason, caplog
) -> None:
    call = _inference_call("s1", "gateway", [_tool_call("tool")])
    decision = _decision(
        identity, file_path="private-body.py", org_id=org_id, session_id=session_id
    )

    result = join_decisions_by_call_ref_result([call], [decision])

    assert result.decisions_by_completion == (
        {call.inference_call_id: [decision]} if expected_reason is None else {}
    )
    assert result.skipped == ({expected_reason: 1} if expected_reason else {})
    if expected_reason:
        assert expected_reason in caplog.text
        assert decision.decision_id in caplog.text
        assert "private-body.py" not in caplog.text


def test_each_session_owns_its_references_in_any_input_order() -> None:
    calls = [
        _inference_call("s1", "shared", [_tool_call("tool-dup")]),
        _inference_call("s2", "shared"),
        _inference_call("s1", "shared", org_id="other-org"),
        _inference_call("s1", "second", [_tool_call("tool-dup")]),
    ]
    owned = [
        _decision("shared", file_path="a.py"),
        _decision("shared", file_path="b.py", session_id="s2"),
        _decision("shared", file_path="c.py", org_id="other-org"),
    ]
    declined = [
        _decision("tool-dup", file_path="d.py"),
        _decision("absent", file_path="e.py"),
        _decision(None, file_path="f.py"),
        _decision("shared", file_path="g.py").model_copy(
            update={"call_ref_kind": None}
        ),
    ]
    expected = join_decisions_by_call_ref_result(calls, [*owned, *declined])
    assert expected.decisions_by_completion == {
        call.inference_call_id: [decision]
        for call, decision in zip(calls, owned, strict=False)
    }
    assert expected.skipped == dict.fromkeys(DECISION_ATTACHMENT_SKIP_REASONS, 1)
    for candidates in permutations(calls):
        assert (
            join_decisions_by_call_ref_result(candidates, [*declined, *reversed(owned)])
            == expected
        )


def test_dropping_an_owner_would_invent_uniqueness() -> None:
    """Why callers must supply the whole Session before they filter a cohort."""
    calls = [
        _inference_call("s1", name, [_tool_call("tool-dup")]) for name in ("a", "b")
    ]
    decision = _decision("tool-dup", file_path="a.py")
    assert not join_decisions_by_call_ref(calls, [decision])
    assert join_decisions_by_call_ref(calls[:1], [decision])


@pytest.mark.parametrize(
    "first,second", [("a", "b"), ("a", None), (None, "b"), ("a", "a")]
)
def test_pathless_decisions_require_matching_source_identity(first, second):
    call = _inference_call("s1", "call-1")
    pathless = _decision("call-1", file_path=None).model_copy(
        update={"source_event_id": first}
    )
    named = _decision("call-1", file_path="a.py").model_copy(
        update={"source_event_id": second}
    )
    expected = [named] if first == second else _ordered(pathless, named)
    for pair in permutations([pathless, named]):
        assert join_decisions_by_call_ref([call], pair) == {
            call.inference_call_id: expected
        }
