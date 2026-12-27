# SPDX-License-Identifier: AGPL-3.0-or-later
"""Build expected Turns from conversation edits, without comparing prefixes."""

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from hypothesis import given, settings, strategies as st

from sediment_capture.gateway import LiteLLMAdapter
from sediment_core import (
    AgentHarness,
    DeveloperDecision,
    GatewayProvider,
    InferenceCall,
    InferenceMessage,
    InteractionMode,
    ReasoningPart,
    TextPart,
    ToolCallPart,
    ToolCallResponsePart,
)
from sediment_derive import (
    MirrorManager,
    RolloutPolicy,
    derive_rollout_result,
    project_session_turns,
)

BASE = datetime(2026, 1, 1, tzinfo=UTC)
STEPS = st.lists(
    st.tuples(
        st.sampled_from(
            ["replay", "cache", "compact", "reasoning", "tool_cache", "reorder"]
        ),
        st.sampled_from(["shared", "other", "model"]),
        st.sampled_from(["single", "multiple", "absent"]),
    ),
    max_size=4,
)


def _prompt(session, text, cached):
    block = {"type": "text", "text": text}
    if cached:
        block["cache_control"] = {"type": "ephemeral"}
    prompt = (
        LiteLLMAdapter()
        .normalize(
            {"messages": [{"role": "user", "content": [block]}]},
            session_id=session,
            user_id="dev",
            org_id="acme",
        )
        .input_messages[0]
    )
    assert prompt == InferenceMessage(role="user", parts=[TextPart(content=text)])
    return prompt


def _result(key, value):
    return InferenceMessage(
        role="tool",
        parts=[ToolCallResponsePart(id=key, result={"cache_control": value})],
    )


@dataclass(frozen=True)
class Conversation:
    calls: list[InferenceCall]
    decisions: list[DeveloperDecision]
    segments: list[list[tuple]]
    attached: dict[str, list[DeveloperDecision]]
    skips: Counter[str]
    fragments: Counter[str]


def _response(shape, fact, key):
    if shape == "absent":
        return [], (), ""
    edit = ToolCallPart(id=key, name="Edit", arguments={"cache_control": "keep"})
    plan = ReasoningPart(content="plan")
    text = TextPart(content=fact)
    if shape == "multiple":
        read = ToolCallPart(id=f"read-{fact}", name="Read", arguments={"path": "a.py"})
        parts = [plan, read, text, edit]
        tools = (read, edit)
        completion = f"a.py\n{fact}\nkeep"
    else:
        parts = [plan, text, edit]
        tools = (edit,)
        completion = f"{fact}\nkeep"
    output = InferenceMessage(role="assistant", finish_reason="tool_calls", parts=parts)
    return [output], tools, completion


def _conversation(session, steps):
    # Generate in Turn order. Adjacent calls can tie on time. Across pairs,
    # descending IDs make ordering by identity alone observably wrong.
    calls = []
    segments = []
    fragments = Counter()
    owners = {}
    prompt = "start"
    cached = False
    history = [_prompt(session, prompt, cached)]
    for i, (edit, alias, shape) in enumerate([("start", "shared", "single"), *steps]):
        key = f"{session}-0" if alias == "model" else alias
        fact = f"{session}-{5 - i // 2}-{i}"
        model = f"{session}-{i}"
        reason = None
        if calls and not calls[-1].output_messages:
            # A retry cannot prove continuity without a captured response.
            if edit == "compact":
                prompt = f"summary {i}"
                history = [_prompt(session, prompt, cached)]
            reason = "prior_output_absent"
        elif calls:
            previous = calls[-1]
            echo = previous.output_messages[0].model_copy(
                update={"finish_reason": None}
            )
            previous_tool = echo.parts[-1]
            assert isinstance(previous_tool, ToolCallPart)
            suffix = [echo]
            suffix.extend(
                _result(part.id, "keep")
                for part in echo.parts
                if isinstance(part, ToolCallPart)
            )
            if edit == "cache":
                cached = not cached
                history = [_prompt(session, prompt, cached), *history[1:]]
            elif edit == "compact":
                prompt = f"summary {i}"
                history = [_prompt(session, prompt, cached)]
                reason = "input_history_changed"
            elif edit == "tool_cache" and history[-1].role == "tool":
                history = [
                    *history[:-1],
                    _result(history[-1].parts[0].id, f"changed {i}"),
                ]
                reason = "input_history_changed"
            elif edit in ("reasoning", "tool_cache", "reorder"):
                changed = echo.model_copy(deep=True)
                if edit == "reasoning":
                    changed.parts[0] = ReasoningPart(content="different")
                elif edit == "tool_cache":
                    changed.parts[-1] = previous_tool.model_copy(
                        update={"arguments": {"cache_control": "different"}}
                    )
                else:
                    changed.parts.reverse()
                suffix[0] = changed
                reason = "prior_output_not_replayed"
            history = history + suffix
        if reason:
            fragments[reason] += 1
        if not calls or reason:
            segments.append([])
            suffix = history
        outputs, tools, completion = _response(shape, fact, key)
        calls.append(
            InferenceCall(
                org_id="acme",
                session_id=session,
                inference_call_id=fact,
                model_call_id=model,
                observed_at=BASE + timedelta(seconds=i // 2),
                captured_at=BASE + timedelta(seconds=i // 2),
                gateway_provider=GatewayProvider.LITELLM,
                input_messages=history,
                output_messages=outputs,
            )
        )
        # A tool can reuse a model call's text. The namespace keeps them apart.
        for ref in {("model_call", model), *(("tool_call", t.id) for t in tools)}:
            owners.setdefault(ref, []).append(fact)
        segments[-1].append((fact, suffix, completion, tools))

    decisions, attached, skips = _decisions(session, owners, calls)
    return Conversation(calls, decisions, segments, attached, skips, fragments)


def _decisions(session, owners, calls):
    attached = {c.inference_call_id: [] for c in calls}
    skips = Counter()
    decisions = []
    refs = [
        ("tool_call", "shared"),
        ("tool_call", "other"),
        ("tool_call", f"{session}-0"),
        ("model_call", f"{session}-0"),
    ]
    for n, (kind, identifier) in enumerate(refs):
        decision = DeveloperDecision(
            org_id="acme",
            session_id=session,
            decision_id=f"{session}-d{n}",
            call_ref_kind=kind,
            call_ref_id=identifier,
            agent_harness=AgentHarness.CLAUDE_CODE,
            interaction_mode=InteractionMode.AGENT,
            file_path=f"{n}.py",
            verdict_kind="explicit_accept",
            occurred_at=BASE,
            captured_at=BASE,
        )
        decisions.append(decision)
        matches = owners.get((kind, identifier), [])
        if len(matches) == 1:
            attached[matches[0]].append(decision)
        else:
            skips[
                "ambiguous_decision_call_ref"
                if matches
                else "unmatched_decision_call_ref"
            ] += 1
    return decisions, attached, skips


def _check_turns(segments, expected: Conversation):
    assert [
        [
            (t.inference_call_id, t.new_messages, t.completion, t.tool_calls)
            for t in segment
        ]
        for segment in segments
    ] == expected.segments
    for segment in segments:
        for turn in segment:
            assert list(turn.decisions) == expected.attached[turn.inference_call_id]


@settings(max_examples=80, derandomize=True)
@given(STEPS, st.data())
def test_typed_replay(steps, data):
    expected = _conversation("s", steps)
    calls, decisions = expected.calls, expected.decisions
    for population, votes in [
        (calls, decisions),
        (data.draw(st.permutations(calls)), data.draw(st.permutations(decisions))),
    ]:
        segments, losses, breaks = project_session_turns(population, votes)
        assert breaks == expected.fragments
        assert losses == expected.skips
        _check_turns(segments, expected)


def test_session_reconstruction(fresh_postgres_store, tmp_path):
    mirrors = MirrorManager(str(tmp_path))
    policy = RolloutPolicy(eval_fraction=0.5)

    session_ids = st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=5)

    @settings(max_examples=8, derandomize=True, deadline=None)
    @given(st.dictionaries(session_ids, STEPS, min_size=2, max_size=2), st.data())
    def check(plans, data):
        sessions = {sid: _conversation(sid, steps) for sid, steps in plans.items()}
        left, right = sessions.values()
        facts = [
            fact
            for case in sessions.values()
            for fact in [*case.calls, *case.decisions]
        ]
        for arrival in (facts, data.draw(st.permutations(facts))):
            store = fresh_postgres_store()
            for fact in arrival:
                if isinstance(fact, InferenceCall):
                    store.store_inference_call(fact)
                else:
                    store.store_decision(fact)
            result = derive_rollout_result(store, mirrors, "acme", policy)
            assert [r.session_id for r in result.rollouts] == sorted(sessions)
            assert result.skipped == left.skips + right.skips
            assert result.fragmented == left.fragments + right.fragments
            for row in result.rollouts:
                _check_turns(row.segments, sessions[row.session_id])
                # At one half the high bit alone determines membership.
                assert row.split == (
                    "eval"
                    if sha256(row.session_id.encode()).digest()[0] < 128
                    else "train"
                )

    check()
