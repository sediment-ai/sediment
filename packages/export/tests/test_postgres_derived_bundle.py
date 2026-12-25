# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sediment_core import (
    OperationalReportLimitExceeded,
    AgentHarness,
    CIOutcome,
    CIProvider,
    CIResult,
    DeveloperDecision,
    GatewayProvider,
    InferenceCall,
    InferenceMessage,
    InteractionMode,
    TextPart,
)
from sediment_core import FactStore
from sediment_derive import MirrorManager, derive_recovery_result
from sediment_export import build_derived_bundle

T0 = datetime(2026, 8, 22, 12, 0, tzinfo=UTC)


def _call() -> InferenceCall:
    return InferenceCall(
        inference_call_id="inference-1",
        org_id="acme",
        session_id="session-1",
        user_id="developer-1",
        gateway_provider=GatewayProvider.LITELLM,
        model_provider="anthropic",
        model="claude-sonnet",
        input_messages=[
            InferenceMessage(role="user", parts=[TextPart(content="Fix storage")])
        ],
        output_messages=[
            InferenceMessage(role="assistant", parts=[TextPart(content="Done")])
        ],
        model_call_id="model-call-1",
        observed_at=T0,
        captured_at=T0,
        raw={"large-provider-field": "x" * 100_000},
    )


def _decision() -> DeveloperDecision:
    return DeveloperDecision(
        decision_id="decision-1",
        org_id="acme",
        session_id="session-1",
        user_id="developer-1",
        agent_harness=AgentHarness.CLAUDE_CODE,
        file_path="src/store.py",
        accepted=True,
        explicit=True,
        interaction_mode=InteractionMode.AGENT,
        call_id="model-call-1",
        occurred_at=T0 + timedelta(seconds=1),
        captured_at=T0 + timedelta(seconds=2),
        raw={"decision-audit": "kept"},
    )


def test_postgres_bundle_is_deterministic_and_exact_after_shuffled_ingest(
    postgres_database_factory,
    tmp_path,
) -> None:
    populations = []
    for index, facts in enumerate(((_call(), _decision()), (_decision(), _call()))):
        engine = create_engine(postgres_database_factory())
        try:
            store = FactStore(engine)
            for fact in facts:
                if isinstance(fact, InferenceCall):
                    store.store_inference_call(fact)
                else:
                    store.store_decision(fact)
            mirrors = MirrorManager(tmp_path / f"mirrors-{index}")
            first = build_derived_bundle(store, mirrors, "acme")
            repeated = build_derived_bundle(store, mirrors, "acme")
            assert repeated == first
            populations.append(first)
        finally:
            engine.dispose()

    assert populations[0] == populations[1]
    [stored_call] = populations[0].inference_calls
    [rollout] = populations[0].rollouts
    [turn] = rollout.segments[0]
    [stored_decision] = turn.decisions
    assert stored_call.raw == _call().raw
    assert stored_decision.raw == _decision().raw


def test_postgres_recovery_accepts_projected_ci_enums(
    postgres_database_factory,
    tmp_path,
) -> None:
    engine = create_engine(postgres_database_factory())
    try:
        store = FactStore(engine)
        store.store_ci_outcome(
            CIOutcome(
                org_id="acme",
                provider=CIProvider.GITHUB_ACTIONS,
                run_id="run-1",
                repo="acme/project",
                commit_sha="a" * 40,
                branch="main",
                result=CIResult.FAILED,
                workflow_name="tests",
                captured_at=T0,
                repository_provider="github",
                repository_host="github.com",
                repository_id="101",
            )
        )

        result = derive_recovery_result(
            store,
            MirrorManager(tmp_path / "mirrors-recovery"),
            "acme",
        )

        assert result.pairs == []
    finally:
        engine.dispose()


def add_unrelated_history(engine, org_id, at):
    """Bulk seed alias-free calls in a Session without commit observations."""
    with engine.begin() as connection:
        connection.exec_driver_sql(
            """INSERT INTO sessions (org_id,session_id,first_observed_at,last_observed_at)
               VALUES (%s,'prior',%s,%s)""",
            (org_id, at, at),
        )
        connection.exec_driver_sql(
            """INSERT INTO inference_calls
               (inference_call_id,org_id,session_id,gateway_provider,
                observed_at,captured_at,call_alias_count,input_messages,output_messages,raw)
               SELECT 'prior-'||i,%s,'prior','litellm',%s,%s,0,'[]','[]','{}'
               FROM generate_series(1,50001) i""",
            (org_id, at, at),
        )


def test_scoped_sessions_match_small_population(
    postgres_store, postgres_engine, tmp_path
):
    from sediment_export.derived_bundle import DerivationScope

    store = postgres_store
    store.store_decision(_decision())
    store.store_inference_call(_call())
    store.store_inference_call(
        _call().model_copy(
            update=dict(
                observed_at=T0 - timedelta(days=14),
                captured_at=T0 - timedelta(days=14),
                inference_call_id="early",
                model_call_id="early",
            )
        )
    )
    mirrors = MirrorManager(tmp_path / "mirrors")
    scope = DerivationScope(
        since=T0, until=T0 + timedelta(seconds=1), users=("developer-1",)
    )
    reference = build_derived_bundle(store, mirrors, "acme", scope=scope)
    assert len(reference.inference_calls) == 2
    assert len(reference.rollouts) == 1
    add_unrelated_history(postgres_engine, "acme", T0 - timedelta(days=90))
    assert build_derived_bundle(store, mirrors, "acme", scope=scope) == reference


def test_disjoint_scoring_windows_include_endpoints_and_skip_history(
    postgres_store, postgres_engine
):
    # Collect statistics before the first batch for the target organization.
    postgres_store.store_inference_call(_call().model_copy(update={"org_id": "other"}))
    with postgres_engine.begin() as connection:
        connection.exec_driver_sql("ANALYZE inference_calls")
    early = T0 - timedelta(days=90)
    for identity, when in (("last", T0), ("first", early)):
        postgres_store.store_inference_call(
            _call().model_copy(
                update={
                    "inference_call_id": identity,
                    "model_call_id": identity,
                    "observed_at": when,
                    "captured_at": when,
                }
            )
        )
    add_unrelated_history(postgres_engine, "acme", T0 - timedelta(days=45))
    calls = postgres_store.read_training_candidates("acme", [(early, early), (T0, T0)])
    assert [c.inference_call_id for c in calls] == ["first", "last"]


def _seed_scoped_calls(engine, org_id, at, count, *, one_session: bool) -> None:
    """Insert alias-free calls inside one scoped instant."""
    with engine.begin() as connection:
        if one_session:
            connection.exec_driver_sql(
                """INSERT INTO sessions
                   (org_id,session_id,first_observed_at,last_observed_at)
                   VALUES (%s,'only',%s,%s)""",
                (org_id, at, at),
            )
            connection.exec_driver_sql(
                """INSERT INTO inference_calls
                   (inference_call_id,org_id,session_id,gateway_provider,
                    observed_at,captured_at,call_alias_count,input_messages,output_messages,raw)
                   SELECT 'call-'||i,%s,'only','litellm',%s,%s,0,'[]','[]','{}'
                   FROM generate_series(1,%s) i""",
                (org_id, at, at, count),
            )
            return
        connection.exec_driver_sql(
            """INSERT INTO sessions
               (org_id,session_id,first_observed_at,last_observed_at)
               SELECT %s,'sess-'||i,%s,%s FROM generate_series(1,%s) i""",
            (org_id, at, at, count),
        )
        connection.exec_driver_sql(
            """INSERT INTO inference_calls
               (inference_call_id,org_id,session_id,gateway_provider,
                observed_at,captured_at,call_alias_count,input_messages,output_messages,raw)
               SELECT 'call-'||i,%s,'sess-'||i,'litellm',%s,%s,0,'[]','[]','{}'
               FROM generate_series(1,%s) i""",
            (org_id, at, at, count),
        )


def test_scoped_export_accepts_30001_one_call_sessions(
    postgres_store, postgres_engine, tmp_path
):
    from sediment_export.derived_bundle import DerivationScope

    _seed_scoped_calls(postgres_engine, "acme", T0, 30_001, one_session=False)
    bundle = build_derived_bundle(
        postgres_store,
        MirrorManager(tmp_path / "mirrors"),
        "acme",
        scope=DerivationScope(since=T0, until=T0 + timedelta(seconds=1)),
    )
    assert len(bundle.inference_calls) == 30_001
    assert len({call.session_id for call in bundle.inference_calls}) == 30_001
    assert len(bundle.rollouts) == 30_001


def test_scoped_export_over_50000_calls_uses_the_call_budget(
    postgres_store, postgres_engine, tmp_path
):
    from sediment_export.derived_bundle import DerivationScope

    _seed_scoped_calls(postgres_engine, "acme", T0, 50_001, one_session=True)
    with pytest.raises(
        OperationalReportLimitExceeded, match="Inference call cohort exceeds 50000"
    ):
        build_derived_bundle(
            postgres_store,
            MirrorManager(tmp_path / "mirrors"),
            "acme",
            scope=DerivationScope(since=T0, until=T0 + timedelta(seconds=1)),
        )


def test_session_filter_names_itself_at_the_call_budget(postgres_store):
    from sediment_core.store import INFERENCE_REPORT_ROW_LIMIT

    session_ids = {f"sess-{index}" for index in range(INFERENCE_REPORT_ROW_LIMIT + 1)}
    with pytest.raises(OperationalReportLimitExceeded) as caught:
        postgres_store.read_inference_call_summaries("acme", session_ids=session_ids)
    message = str(caught.value)
    assert message == "Inference call session filter exceeds 50000 IDs"
    assert "identity" not in message
