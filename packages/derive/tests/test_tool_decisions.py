# SPDX-License-Identifier: AGPL-3.0-or-later
"""File-level decisions derived from split tool-call evidence (ADR 0033)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import permutations

import pytest
from sediment_core import DeveloperDecision, FactTable, ToolCallObservation
from sediment_derive import tool_decisions
from sediment_derive.tool_decisions import (
    derive_tool_decisions,
    iter_session_acceptance,
    read_developer_decisions,
)

T0 = datetime(2026, 12, 1, 9, tzinfo=UTC)
SCOPE = dict(
    org_id="acme",
    session_id="s1",
    user_id="dev",
    agent_harness="codex",
    client_id="laptop",
    tool_name="apply_patch",
    call_ref_kind="tool_call",
    call_ref_id="call",
    captured_at=T0 + timedelta(hours=1),
)


def verdict(at=0, kind="explicit_accept", **changes):
    return ToolCallObservation(
        **{
            **SCOPE,
            "phase": "decision",
            "verdict_kind": kind,
            "occurred_at": T0 + timedelta(seconds=at),
            "raw": {"half": "decision"},
            **changes,
        }
    )


def result(at=5, *files, **changes):
    files = files or ("a.py",)
    return ToolCallObservation(
        **{
            **SCOPE,
            "phase": "result",
            "file_paths": files,
            "tool_input": f"patch {files}",
            "occurred_at": None if at is None else T0 + timedelta(seconds=at),
            "raw": {"half": "result"},
            **changes,
        }
    )


def rows(evidence):
    return {(d.verdict_kind.value, d.file_path) for d in evidence.decisions}


def content(evidence):
    return [d.model_dump(exclude={"captured_at"}) for d in evidence.decisions]


SHELL = dict(tool_name="exec_command")
NO_PATCH = dict(SHELL, file_paths=[], tool_input=None)


def test_no_order_or_local_identity_changes_a_match():
    halves = [
        verdict(0, "implicit_apply"),
        verdict(1),
        result(5, "a.py", "b.py"),
        verdict(20),
        result(25, "c.py"),
    ]
    expected = derive_tool_decisions(halves)
    assert len(expected.decisions) == 5
    for index, order in enumerate(permutations(halves)):
        replayed = [
            half.model_copy(
                update={
                    "observation_id": f"replay-{index}-{position}",
                    "captured_at": T0 + timedelta(minutes=position),
                }
            )
            for position, half in enumerate(order)
        ]
        evidence = derive_tool_decisions(replayed)
        assert content(evidence) == content(expected)
        assert not evidence.skipped


def test_every_verdict_on_a_call_shares_its_result():
    evidence = derive_tool_decisions(
        [verdict(0, "implicit_apply"), result(5, "a.py", "b.py"), verdict(1)]
    )
    assert rows(evidence) == {
        ("implicit_apply", "a.py"),
        ("implicit_apply", "b.py"),
        ("explicit_accept", "a.py"),
        ("explicit_accept", "b.py"),
    }


def test_a_reused_call_id_keeps_each_calls_own_files():
    halves = [verdict(0), result(5, "a.py"), verdict(10), result(15, "b.py")]
    evidence = derive_tool_decisions(halves)
    assert [
        (d.occurred_at, d.file_path)
        for d in sorted(evidence.decisions, key=lambda d: d.occurred_at)
    ] == [
        (halves[0].occurred_at, "a.py"),
        (halves[2].occurred_at, "b.py"),
    ]
    # The second result is missing. The first one never fills in for it.
    late = derive_tool_decisions(halves[:3])
    assert {(d.occurred_at, d.file_path) for d in late.decisions} == {
        (halves[0].occurred_at, "a.py"),
        (halves[2].occurred_at, None),
    }
    assert late.skipped == {"missing_result": 1}


@pytest.mark.parametrize("tool", ["apply_patch", "exec_command"])
def test_conflicting_results_prove_no_file(tool):
    halves = [
        verdict(tool_name=tool),
        result(5, "a.py", tool_name=tool),
        result(6, "b.py", tool_name=tool),
    ]
    evidence = derive_tool_decisions(halves)
    # The verdict on an edit tool stands. A shell verdict proved nothing.
    assert rows(evidence) == (
        {("explicit_accept", None)} if tool == "apply_patch" else set()
    )
    assert evidence.skipped == {"conflicting_results": 1}


def test_results_that_differ_only_in_time_agree():
    evidence = derive_tool_decisions([verdict(), result(5), result(9)])
    assert rows(evidence) == {("explicit_accept", "a.py")}
    assert not evidence.skipped


def test_a_result_without_a_time_can_match_but_cannot_choose():
    undated = result(None)
    assert rows(derive_tool_decisions([verdict(), undated])) == {
        ("explicit_accept", "a.py")
    }
    evidence = derive_tool_decisions([verdict(), undated, result(5, "b.py")])
    assert rows(evidence) == {("explicit_accept", None)}
    assert evidence.skipped == {"conflicting_results": 1}


@pytest.mark.parametrize(
    ("halves", "expected", "skipped"),
    [
        ([verdict()], {("explicit_accept", None)}, {"missing_result": 1}),
        ([verdict(**SHELL)], set(), {"missing_result": 1}),
        ([result()], set(), {"unmatched_result": 1}),
        ([verdict(**SHELL), result(**NO_PATCH)], set(), {"not_an_edit": 1}),
        (
            [verdict(), result(file_paths=[], tool_input="?")],
            {("explicit_accept", None)},
            {"result_without_file": 1},
        ),
        (
            [verdict(9), result(5)],
            {("explicit_accept", None)},
            {"missing_result": 1, "unmatched_result": 1},
        ),
    ],
)
def test_missing_and_unproven_halves_are_counted(halves, expected, skipped):
    evidence = derive_tool_decisions(halves)
    assert rows(evidence) == expected
    assert evidence.skipped == skipped


def test_a_claude_refusal_needs_no_result_and_takes_none():
    claude = dict(agent_harness="claude-code", tool_name="Edit")
    refusal = verdict(0, "explicit_reject", **claude)
    assert rows(derive_tool_decisions([refusal])) == {("explicit_reject", None)}
    assert not derive_tool_decisions([refusal]).skipped
    evidence = derive_tool_decisions([refusal, verdict(3, **claude), result(**claude)])
    assert rows(evidence) == {("explicit_reject", None), ("explicit_accept", "a.py")}
    assert not evidence.skipped


@pytest.mark.parametrize(
    "other",
    [
        {"org_id": "rival"},
        {"client_id": "desktop"},
        {"attestation": "platform"},
        {"agent_harness": "claude-code"},
        {"session_id": "s2"},
        {"tool_name": "exec_command"},
        {"call_ref_id": "another"},
        {"call_ref_kind": "model_call"},
        {"user_id": "colleague"},
    ],
)
def test_a_result_never_crosses_its_scope(other):
    evidence = derive_tool_decisions([verdict(), result(**other)])
    assert rows(evidence) == {("explicit_accept", None)}
    reason = "incompatible_user" if "user_id" in other else "missing_result"
    assert evidence.skipped == {reason: 1, "unmatched_result": 1}


def test_an_unknown_user_contradicts_nobody():
    [decision] = derive_tool_decisions([verdict(user_id=None), result()]).decisions
    assert (decision.user_id, decision.file_path) == ("dev", "a.py")


def test_one_event_from_two_credentials_is_one_decision():
    halves = [
        half.model_copy(
            update={"client_id": client, "observation_id": f"{client}-{phase}"}
        )
        for client in ("laptop", "desktop")
        for phase, half in (("verdict", verdict()), ("result", result()))
    ]
    evidence = derive_tool_decisions(halves)
    [decision] = evidence.decisions
    assert evidence.observation_ids == {
        decision.decision_id: ("desktop-verdict", "desktop-result")
    }


@pytest.mark.parametrize("reverse", [False, True])
def test_a_tie_between_two_tools_ignores_delivery_order(reverse):
    halves = [
        verdict(agent_harness="claude-code", tool_name=tool, observation_id=tool)
        for tool in ("Write", "Edit")
    ]
    evidence = derive_tool_decisions(halves[::-1] if reverse else halves)
    assert [d.tool_name for d in evidence.decisions] == ["Edit"]


def test_repeated_verdicts_on_one_call_scan_its_results_once(monkeypatch):
    count = 300
    halves = [verdict(n / 1000) for n in range(count)]
    halves += [result(5 + n / 1000) for n in range(count)]
    scans = []
    original = tool_decisions._Call._select

    def select(self, window, user):
        scans.append(len(window))
        return original(self, window, user)

    monkeypatch.setattr(tool_decisions._Call, "_select", select)
    assert len(derive_tool_decisions(halves).decisions) == count
    assert scans == [count]


def test_keyless_verdicts_stay_apart():
    keyless = dict(call_ref_kind=None, call_ref_id=None)
    evidence = derive_tool_decisions([verdict(**keyless), verdict(**keyless)])
    assert len(evidence.decisions) == 2
    assert all(d.call_ref is None for d in evidence.decisions)


def test_a_decision_carries_the_audit_of_both_halves():
    change = dict(operation="redacted", reason="bearer_token", count=1)
    [decision] = derive_tool_decisions(
        [
            verdict(ingest_transformations=[dict(change, location="/raw")]),
            result(
                ingest_transformations=[
                    dict(change, location="/raw"),
                    dict(change, location="/tool_input"),
                ]
            ),
        ]
    ).decisions
    assert [item.location for item in decision.ingest_transformations] == [
        "/raw/decision",
        "/raw/result",
        "/raw/tool_input",
    ]
    assert decision.raw == {
        "decision": {"half": "decision"},
        "result": {"half": "result"},
        "tool_input": "patch ('a.py',)",
    }


def test_contradictory_results_at_one_instant_both_persist(postgres_store):
    halves = [result(5, "a.py"), result(5, "b.py"), result(5, "a.py")]
    receipts = postgres_store.store_session_facts(halves)
    assert [receipt.stored for receipt in receipts] == [True, True, False]
    assert receipts[2].fact_id == halves[0].observation_id
    keyless = verdict(call_ref_kind=None, call_ref_id=None)
    again = keyless.model_copy(update={"observation_id": "second"})
    assert all(r.stored for r in postgres_store.store_session_facts([keyless, again]))


def test_a_stored_decision_with_the_same_identity_wins(postgres_store):
    halves = [verdict(), result()]
    [derived] = derive_tool_decisions(halves).decisions
    stored = DeveloperDecision(
        **{**derived.model_dump(), "decision_id": "stored", "raw": {}}
    )
    postgres_store.store_session_facts([stored, *halves])
    evidence = read_developer_decisions(postgres_store, "acme", limit=1)
    assert [d.decision_id for d in evidence.decisions] == ["stored"]
    assert evidence.observation_ids == {}


def test_a_derived_decision_can_be_read_again_by_its_id(postgres_store):
    postgres_store.store_session_facts([verdict(), result(5, "a.py", "b.py")])
    listed = read_developer_decisions(postgres_store, "acme", include_raw=False)
    assert all(d.raw == {} for d in listed.decisions)
    first = listed.decisions[0]
    [again] = read_developer_decisions(
        postgres_store, "acme", decision_ids={first.decision_id}
    ).decisions
    assert again.raw["tool_input"] == "patch ('a.py', 'b.py')"
    assert again.model_copy(update={"raw": {}}) == first


def test_session_acceptance_merges_stored_and_derived_decisions(postgres_store):
    stored = dict(
        org_id="acme",
        agent_harness="cursor",
        interaction_mode="agent",
        verdict_kind="explicit_reject",
        occurred_at=T0,
        file_path="z.py",
        captured_at=T0,
    )
    facts = [
        DeveloperDecision(session_id="Both", **stored),
        DeveloperDecision(session_id="a-stored", **stored),
        verdict(session_id="Both"),
        verdict(0, "explicit_reject", session_id="refused"),
        # A shell command that never proved an edit is no decision.
        verdict(session_id="shell", **SHELL),
        verdict(session_id="excluded"),
    ]
    postgres_store.store_session_facts(facts)
    scope = dict(
        captured_through=T0 + timedelta(days=1), exclude_session_ids={"excluded"}
    )
    assert list(iter_session_acceptance(postgres_store, "acme", **scope)) == [
        ("Both", True),
        ("a-stored", False),
        ("refused", False),
    ]
    half = facts[2].observation_id
    postgres_store.quarantine_fact(
        "acme", FactTable.TOOL_CALL_OBSERVATIONS, half, reason="review"
    )
    assert dict(iter_session_acceptance(postgres_store, "acme", **scope))["Both"] is (
        False
    )
