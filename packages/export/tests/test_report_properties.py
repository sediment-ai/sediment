# SPDX-License-Identifier: AGPL-3.0-or-later
"""Compare public joins and model reports with exhaustive scans of small populations."""

from datetime import timedelta

from hypothesis import example, given, settings, strategies as st
from psycopg import ServerCursor
from sqlalchemy import event

from sediment_core import AgentHarness, DeveloperDecision, FactTable, InteractionMode
from sediment_core.store import _FactSnapshot
from sediment_derive import MirrorManager, project_session_turns
from sediment_derive.attachment import join_decisions_by_call_ref_result
from sediment_export.operational_scope import OperationalReportScope
from sediment_export.outcome_report import (
    OutcomeReportPolicy,
    build_model_report_result,
    generate_operational_model_report,
)
from export_factories import inference_call, tool_call
from report_oracle import AS_OF, END, START, Evidence, attachments, report

TICK = timedelta(microseconds=1)
SCOPE = OperationalReportScope(START, END, AS_OF)
POLICY = OutcomeReportPolicy()
ORGS = st.sampled_from(["acme", "other"])
SESSIONS = st.sampled_from(["s", "t"])
KEYS = st.sampled_from(["x", "y", None])
TIMES = st.sampled_from([START, START - TICK, END - TICK, END, AS_OF, AS_OF + TICK])


def _call(index, org, session, provider, tools, observed):
    return inference_call(
        f"c{index}",
        org_id=org,
        session_id=session,
        model=f"m{index}",
        model_call_id=provider,
        observed_at=observed,
        tool_calls=[tool_call(key, "Edit", {}) for key in tools],
    )


def _decision(index, org, session, key, accepted, captured, kind="tool_call"):
    return DeveloperDecision(
        decision_id=f"d{index}",
        org_id=org,
        session_id=session,
        call_ref_kind=key and kind,
        call_ref_id=key,
        agent_harness=AgentHarness.CLAUDE_CODE,
        file_path=f"{index}.py",
        verdict_kind=("explicit_accept" if accepted else "explicit_reject"),
        interaction_mode=InteractionMode.AGENT,
        occurred_at=captured,
        captured_at=captured,
    )


def _rows(result):
    return sorted(
        (r.model, r.completions, r.explicit_accepts, r.explicit_rejects)
        for r in result.rows
    )


@settings(max_examples=150, derandomize=True)
@given(
    st.lists(
        st.tuples(
            ORGS,
            SESSIONS,
            KEYS,
            st.lists(st.sampled_from(["x", "y"]), max_size=3),
            TIMES,
        ),
        max_size=5,
    ),
    st.lists(
        st.tuples(
            ORGS,
            st.sampled_from(["s", "t", "alone"]),
            KEYS,
            st.booleans(),
            TIMES,
            st.sampled_from(["model_call", "tool_call"]),
        ),
        min_size=1,
        max_size=6,
    ),
    st.data(),
)
def test_attachment_and_model_rows(call_specs, decision_specs, data):
    calls = [_call(i, *spec) for i, spec in enumerate(call_specs)]
    decisions = [_decision(i, *spec) for i, spec in enumerate(decision_specs)]
    expected = attachments(calls, decisions)
    for candidates, votes in (
        (calls, decisions),
        (data.draw(st.permutations(calls)), data.draw(st.permutations(decisions))),
    ):
        joined = join_decisions_by_call_ref_result(candidates, votes)
        assert (joined.decisions_by_completion, dict(joined.skipped)) == expected

        local = [c for c in candidates if c.org_id == "acme" and c.session_id == "s"]
        own = [d for d in votes if d.org_id == "acme" and d.session_id == "s"]
        if local:
            segments, skipped, _ = project_session_turns(local, own)
            attached = {
                t.inference_call_id: list(t.decisions)
                for segment in segments
                for t in segment
                if t.decisions
            }
            assert (attached, dict(skipped)) == attachments(local, own)

        # The pure builder receives one organization's snapshot through as_of.
        for scope in (None, SCOPE):
            result = build_model_report_result(
                [
                    c
                    for c in candidates
                    if c.org_id == "acme" and c.observed_at <= AS_OF
                ],
                [],
                decisions=[d for d in votes if d.org_id == "acme"],
                scope=scope,
                now=AS_OF,
                policy=POLICY,
            )
            assert (
                _rows(result)
                == report(calls, decisions, bounded=scope is not None).rows
            )


def _check_reports(store, mirrors, calls, decisions):
    revision = store.quarantine_revision("acme")
    for scope in (None, SCOPE):
        actual = generate_operational_model_report(
            store,
            mirrors,
            "acme",
            scope,
            now=AS_OF,
            report_policy=POLICY,
        )
        assert Evidence(
            sorted(c.inference_call_id for c in actual.completions),
            _rows(actual.result),
            actual.result.abandonment.derivation_skipped,
        ) == report(calls, decisions, bounded=scope is not None)
        for row in actual.result.rows:
            assert row.provenance.quarantine_revision == revision


def test_report_visibility(fresh_postgres_store, tmp_path_factory):
    # Each permutation starts empty, including during shrinking.
    @settings(max_examples=8, derandomize=True, deadline=None)
    @example("acme", "t", START - TICK, "x", True, list(range(7)))
    @example("acme", "t", AS_OF, "x", True, list(range(7)))
    @example("acme", "t", AS_OF + TICK, "x", True, list(range(7)))
    @example("other", "s", AS_OF, "x", False, list(range(7)))
    @given(ORGS, SESSIONS, TIMES, KEYS, st.booleans(), st.permutations(range(7)))
    def check(org, session, observed, key, accepted, order):
        calls = [
            _call(0, "acme", "s", "x", ["x"], START),
            _call(1, "acme", "t", "y", [], END),
            _call(2, org, session, None, [key] if key else [], observed),
        ]
        decisions = [
            _decision(0, "acme", "s", "x", True, AS_OF),
            _decision(1, "acme", "t", "y", False, START),
            _decision(2, "acme", "alone", key, accepted, observed),
            _decision(3, org, session, key, accepted, AS_OF + TICK),
        ]
        facts = calls + decisions
        for indices in (order, reversed(order)):
            store = fresh_postgres_store()
            mirrors = MirrorManager(tmp_path_factory.mktemp("mirrors"))
            for i in indices:
                fact = facts[i]
                if isinstance(fact, DeveloperDecision):
                    assert store.store_decision(fact)
                else:
                    assert store.store_inference_call(fact)

            # Permute Facts only. Each prefix of this action log has a
            # different visible population, including a possible lone decision.
            _check_reports(store, mirrors, calls, decisions)
            # Removing a competitor can make the in-window call unique.
            target = calls[2] if org == "acme" else calls[0]
            visible = [c for c in calls if c != target]
            store.quarantine_fact(
                "acme",
                FactTable.INFERENCE_CALLS,
                target.inference_call_id,
                reason="test",
            )
            _check_reports(store, mirrors, visible, decisions)
            if target == calls[2]:
                # c0 now uniquely owns x. Its acceptance must disappear and
                # return in both scopes while the competing call stays hidden.
                store.quarantine_fact(
                    "acme", FactTable.DEVELOPER_DECISIONS, "d0", reason="test"
                )
                _check_reports(store, mirrors, visible, decisions[1:])
                store.release_fact(
                    "acme", FactTable.DEVELOPER_DECISIONS, "d0", reason="test"
                )
                _check_reports(store, mirrors, visible, decisions)

            store.quarantine_fact(
                "acme", FactTable.DEVELOPER_DECISIONS, "d2", reason="test"
            )
            remaining = [d for d in decisions if d.decision_id != "d2"]
            _check_reports(store, mirrors, visible, remaining)
            store.release_fact(
                "acme",
                FactTable.INFERENCE_CALLS,
                target.inference_call_id,
                reason="test",
            )
            _check_reports(store, mirrors, calls, remaining)
            store.release_fact(
                "acme", FactTable.DEVELOPER_DECISIONS, "d2", reason="test"
            )
            _check_reports(store, mirrors, calls, decisions)

    check()


def test_history_keeps_one_snapshot_during_quarantine(
    postgres_store, tmp_path, monkeypatch
):
    call = _call(0, "acme", "s", "x", [], START)
    decision = _decision(0, "acme", "alone", "x", True, AS_OF)
    assert postgres_store.store_inference_call(call)
    assert postgres_store.store_decision(decision)
    mirrors = MirrorManager(tmp_path / "mirrors")
    before = postgres_store.quarantine_revision("acme")
    read = _FactSnapshot.read_inference_call_summaries

    def quarantine_after_cohort(snapshot, *args, **kwargs):
        summaries = read(snapshot, *args, **kwargs)
        # The report still holds its connection. Commit on a second one.
        postgres_store.quarantine_fact(
            "acme", FactTable.DEVELOPER_DECISIONS, decision.decision_id, reason="test"
        )
        return summaries

    with monkeypatch.context() as patch:
        patch.setattr(
            _FactSnapshot, "read_inference_call_summaries", quarantine_after_cohort
        )
        current = generate_operational_model_report(
            postgres_store, mirrors, "acme", None, now=AS_OF, report_policy=POLICY
        ).result
    assert postgres_store.quarantine_revision("acme") > before
    assert current.abandonment.derivation_skipped == {"session_commit_unobserved": 1}
    assert current.rows[0].provenance.quarantine_revision == before
    _check_reports(postgres_store, mirrors, [call], [])


def test_history_crosses_session_acceptance_fetch_boundary(
    postgres_store, postgres_engine, tmp_path
):
    # With no calls, only the streamed Session aggregate should read decisions.
    reads = []

    def record(connection, cursor, statement, parameters, context, executemany):
        if "FROM developer_decisions" in statement:
            reads.append(
                (statement, cursor, context.execution_options.get("yield_per"))
            )

    decisions = [
        _decision(i, "acme", f"s{i}", None, i % 2 == 0, AS_OF) for i in range(257)
    ]
    mirrors = MirrorManager(tmp_path / "mirrors")
    assert all(postgres_store.store_decisions(decisions[:256]))
    _check_reports(postgres_store, mirrors, [], decisions[:256])
    assert postgres_store.store_decision(decisions[-1])
    event.listen(postgres_engine, "after_cursor_execute", record)
    try:
        _check_reports(postgres_store, mirrors, [], decisions)
    finally:
        event.remove(postgres_engine, "after_cursor_execute", record)
    assert len(reads) == 1
    statement, cursor, batch_size = reads[0]
    assert isinstance(cursor, ServerCursor)
    assert batch_size == 256
    assert "GROUP BY developer_decisions.session_id" in statement
