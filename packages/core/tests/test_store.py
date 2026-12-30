# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from urllib.parse import quote
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from sediment_core import (
    AgentHarness,
    CIOutcome,
    CIProvider,
    CIResult,
    ComputeAllocation,
    ComputeAllocationSource,
    DeveloperDecision,
    EditObservation,
    InteractionMode,
    ForgeProvider,
    FactTable,
    GatewayProvider,
    InferenceCall,
    InferenceMessage,
    PullRequestMerge,
    PullRequestRevision,
    Push,
    QuarantineAction,
    RejectedEdit,
    RepositoryRename,
    RetryLinkage,
    SessionCommitObservation,
    TextPart,
    ToolCallObservation,
    ToolCallPart,
    FactStore,
    VendorRetentionObservation,
)
from sediment_core.postgres_schema import developer_decisions
from sediment_core.redaction import REDACTION_MARKER
from sediment_core import store as store_module

T0 = datetime(2026, 8, 22, 12, 0, tzinfo=UTC)


def _session_commit_observation(**overrides) -> SessionCommitObservation:
    commit_sha = str(overrides.get("commit_sha", "a" * 40))
    values = {
        "observation_id": "session-commit-observation-1",
        "org_id": "acme",
        "repo": "acme/service",
        "repository_provider": ForgeProvider.GITHUB,
        "repository_host": "github.com",
        "repository_id": "101",
        "commit_sha": commit_sha,
        "session_id": "session-from-note",
        "captured_at": T0,
    }
    values.update(overrides)
    return SessionCommitObservation(**values)


def test_postgres_session_commit_observation_round_trip_and_session_identity(
    postgres_store,
) -> None:
    observation = _session_commit_observation()

    assert postgres_store.store_session_commit_observation(observation) is True
    assert postgres_store.read_session_commit_observations("acme") == [observation]
    session = next(
        row
        for row in postgres_store.read_sessions("acme")
        if row.session_id == observation.session_id
    )
    assert session.first_observed_at == T0
    assert session.last_observed_at == T0


def test_postgres_session_commit_observation_preserves_first_natural_key_row(
    postgres_store,
) -> None:
    first = _session_commit_observation()
    duplicate = _session_commit_observation(
        observation_id="session-commit-observation-2",
        source_push_id="local-post-commit:" + "b" * 40,
        captured_at=T0 + timedelta(hours=1),
    )

    assert postgres_store.store_session_commit_observation(first) is True
    assert postgres_store.store_session_commit_observation(duplicate) is False
    assert postgres_store.read_session_commit_observations("acme") == [first]


def test_postgres_session_commit_observation_historical_boundary_is_inclusive(
    postgres_store,
) -> None:
    first = _session_commit_observation()
    second = _session_commit_observation(
        observation_id="session-commit-observation-2",
        commit_sha="b" * 40,
        captured_at=T0 + timedelta(seconds=1),
    )
    for observation in (second, first):
        postgres_store.store_session_commit_observation(observation)

    assert postgres_store.read_session_commit_observations("acme", as_of=T0) == [first]
    assert postgres_store.read_session_commit_observations(
        "acme", as_of=T0 + timedelta(seconds=1)
    ) == [first, second]


def test_postgres_session_commit_observation_is_quarantine_aware(
    postgres_store,
) -> None:
    observation = _session_commit_observation()
    postgres_store.store_session_commit_observation(observation)

    postgres_store.quarantine_fact(
        "acme",
        FactTable.SESSION_COMMIT_OBSERVATIONS,
        observation.observation_id,
        reason="incorrect note",
    )

    assert postgres_store.read_session_commit_observations("acme") == []
    assert postgres_store.read_session_commit_observations(
        "acme", include_quarantined=True
    ) == [observation]


def test_postgres_session_commit_observation_order_is_insertion_independent(
    postgres_store_factory,
) -> None:
    _, store_a = postgres_store_factory()
    _, store_b = postgres_store_factory()
    first = _session_commit_observation(
        observation_id="a-observation", commit_sha="a" * 40
    )
    second = _session_commit_observation(
        observation_id="b-observation", commit_sha="b" * 40
    )

    for store, observations in (
        (store_a, (first, second)),
        (store_b, (second, first)),
    ):
        for observation in observations:
            store.store_session_commit_observation(observation)

    assert store_a.read_session_commit_observations("acme") == [first, second]
    assert store_b.read_session_commit_observations("acme") == [first, second]


def test_postgres_session_commit_observation_ties_order_by_edge_identity(
    postgres_store,
) -> None:
    first = _session_commit_observation(
        observation_id="z-observation",
        session_id="session-1",
    )
    second = _session_commit_observation(
        observation_id="a-observation",
        session_id="session-2",
    )
    for observation in (second, first):
        postgres_store.store_session_commit_observation(observation)

    assert postgres_store.read_session_commit_observations("acme") == [first, second]


def test_postgres_session_commit_observation_rejects_naive_boundary(
    postgres_store,
) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        postgres_store.read_session_commit_observations(
            "acme", as_of=datetime(2026, 8, 22, 12, 0)
        )


def test_postgres_session_commit_observations_bound_edges_and_cardinality(
    postgres_store,
) -> None:
    selected = _session_commit_observation()
    unrelated = _session_commit_observation(
        observation_id="session-commit-observation-2",
        repo="acme/other",
        commit_sha="b" * 40,
    )
    postgres_store.store_session_commit_observation(selected)
    postgres_store.store_session_commit_observation(unrelated)

    assert postgres_store.read_session_commit_observations(
        "acme",
        repository_commits={
            (
                (
                    selected.repository_provider,
                    selected.repository_host,
                    selected.repository_id,
                ),
                selected.commit_sha,
            )
        },
        limit=1,
    ) == [selected]
    with pytest.raises(ValueError, match="exceeds 1"):
        postgres_store.read_session_commit_observations("acme", limit=1)


def test_postgres_session_commit_observations_filter_sessions(
    postgres_store,
) -> None:
    selected = _session_commit_observation()
    unrelated = _session_commit_observation(
        observation_id="session-commit-observation-other",
        commit_sha="b" * 40,
        session_id="session-other",
    )
    postgres_store.store_session_commit_observation(unrelated)
    postgres_store.store_session_commit_observation(selected)

    assert postgres_store.read_session_commit_observations(
        "acme", session_ids={selected.session_id}, limit=1
    ) == [selected]


def test_postgres_supporting_fact_reads_apply_scope_boundary_and_exact_keys(
    postgres_store,
) -> None:
    included_decision = _decision(
        decision_id="decision-included",
        session_id="session-included",
        call_ref_kind="tool_call",
        call_ref_id="call-included",
        captured_at=T0,
    )
    later_decision = _decision(
        decision_id="decision-later",
        session_id="session-included",
        call_ref_kind="tool_call",
        call_ref_id="call-later",
        captured_at=T0 + timedelta(seconds=1),
    )
    other_decision = _decision(
        decision_id="decision-other",
        session_id="session-other",
        call_ref_kind="tool_call",
        call_ref_id="call-included",
        captured_at=T0,
    )
    for decision in (later_decision, other_decision, included_decision):
        postgres_store.store_decision(decision)

    included_observation = _observation(
        observation_id="observation-included",
        session_id="session-included",
        call_ref_kind="tool_call",
        call_ref_id="call-included",
        captured_at=T0,
    )
    later_observation = _observation(
        observation_id="observation-later",
        session_id="session-included",
        call_ref_kind="tool_call",
        call_ref_id="call-later",
        captured_at=T0 + timedelta(seconds=1),
    )
    for observation in (later_observation, included_observation):
        postgres_store.store_edit_observation(observation)

    included_retry = _retry_linkage(
        retry_linkage_id="retry-included",
        session_id="session-included",
        captured_at=T0,
    )
    later_retry = _retry_linkage(
        retry_linkage_id="retry-later",
        session_id="session-included",
        rejected_call_id="reject-later",
        accepted_call_id="accept-later",
        captured_at=T0 + timedelta(seconds=1),
    )
    for retry in (later_retry, included_retry):
        postgres_store.store_retry_linkage(retry)

    included_ci = _ci_outcome(
        outcome_id="ci-included",
        repo="acme/service",
        commit_sha="a" * 40,
        captured_at=T0,
    )
    later_ci = _ci_outcome(
        outcome_id="ci-later",
        run_id="run-later",
        repo="acme/service",
        commit_sha="a" * 40,
        captured_at=T0 + timedelta(seconds=1),
    )
    other_ci = _ci_outcome(
        outcome_id="ci-other",
        run_id="run-other",
        repo="acme/other",
        commit_sha="b" * 40,
        captured_at=T0,
    )
    for outcome in (later_ci, other_ci, included_ci):
        postgres_store.store_ci_outcome(outcome)

    with postgres_store.read_snapshot() as snapshot:
        assert snapshot.read_decisions(
            "acme",
            captured_through=T0,
            session_ids={"session-included"},
            limit=1,
        ) == [included_decision]
        assert snapshot.read_edit_observations(
            "acme",
            captured_through=T0,
            session_ids={"session-included"},
            limit=1,
        ) == [included_observation]
        assert snapshot.read_retry_linkages(
            "acme",
            captured_through=T0,
            session_ids={"session-included"},
            limit=1,
        ) == [included_retry]
        assert [
            outcome.outcome_id
            for outcome in snapshot.read_ci_outcomes(
                "acme",
                captured_through=T0,
                repository_commits={
                    ((ForgeProvider.GITHUB, "github.com", "101"), "a" * 40)
                },
                limit=1,
            )
        ] == [included_ci.outcome_id]


def test_postgres_supporting_fact_reads_reject_overflow_and_naive_boundary(
    postgres_store,
) -> None:
    postgres_store.store_decision(_decision(decision_id="decision-1"))
    postgres_store.store_decision(
        _decision(
            decision_id="decision-2", call_ref_kind="tool_call", call_ref_id="call-2"
        )
    )
    postgres_store.store_edit_observation(_observation(observation_id="edit-1"))
    postgres_store.store_edit_observation(
        _observation(
            observation_id="edit-2",
            call_ref_kind="tool_call",
            call_ref_id="edit-call-2",
        )
    )
    postgres_store.store_retry_linkage(_retry_linkage(retry_linkage_id="retry-1"))
    postgres_store.store_retry_linkage(
        _retry_linkage(
            retry_linkage_id="retry-2",
            rejected_call_id="reject-2",
            accepted_call_id="accept-2",
        )
    )
    postgres_store.store_ci_outcome(_ci_outcome(outcome_id="ci-1"))
    postgres_store.store_ci_outcome(_ci_outcome(outcome_id="ci-2", run_id="run-2"))

    with postgres_store.read_snapshot() as snapshot:
        for read in (
            snapshot.read_decisions,
            snapshot.read_edit_observations,
            snapshot.read_retry_linkages,
            snapshot.read_ci_outcomes,
        ):
            with pytest.raises(ValueError, match="exceeds 1"):
                read("acme", limit=1)
            with pytest.raises(ValueError, match="timezone-aware"):
                read("acme", captured_through=datetime(2026, 8, 22, 12, 0))


def test_postgres_bounded_supporting_fact_reads_preserve_quarantine_visibility(
    postgres_store,
) -> None:
    decision = _decision(decision_id="bounded-quarantined")
    postgres_store.store_decision(decision)
    postgres_store.quarantine_fact(
        "acme",
        FactTable.DEVELOPER_DECISIONS,
        decision.decision_id,
        reason="bad bounded evidence",
    )

    with postgres_store.read_snapshot() as snapshot:
        assert (
            snapshot.read_decisions(
                "acme", captured_through=T0, session_ids={decision.session_id}, limit=1
            )
            == []
        )
        assert snapshot.read_decisions(
            "acme",
            captured_through=T0,
            session_ids={decision.session_id},
            limit=1,
            include_quarantined=True,
        ) == [decision]


def _inference_call(**overrides) -> InferenceCall:
    values = {
        "inference_call_id": "inference-1",
        "org_id": "acme",
        "session_id": "session-inference",
        "user_id": "developer-1",
        "gateway_provider": GatewayProvider.LITELLM,
        "model_provider": "anthropic",
        "model": "claude-sonnet",
        "input_messages": [
            InferenceMessage(role="user", parts=[TextPart(content="Fix storage")])
        ],
        "output_messages": [
            InferenceMessage(role="assistant", parts=[TextPart(content="Done")])
        ],
        "input_tokens": 4,
        "output_tokens": 1,
        "duration_ms": 50,
        "model_call_id": "model-call-1",
        "observed_at": T0,
        "captured_at": T0,
        "raw": {"source": "contract-test"},
    }
    values.update(overrides)
    return InferenceCall(**values)


def _decision(**overrides) -> DeveloperDecision:
    values = {
        "decision_id": "decision-1",
        "org_id": "acme",
        "session_id": "session-1",
        "user_id": "developer-1",
        "agent_harness": AgentHarness.CLAUDE_CODE,
        "file_path": "src/store.py",
        "verdict_kind": "explicit_accept",
        "interaction_mode": InteractionMode.AGENT,
        "commit_sha": "a" * 40,
        "call_ref_kind": "tool_call",
        "call_ref_id": "tool-call-1",
        "edit_retention_score": 0.75,
        "observation_delay_ms": 5000,
        "occurred_at": T0,
        "captured_at": T0,
        "raw": {"source": "contract-test"},
    }
    values.update(overrides)
    return DeveloperDecision(**values)


def _observation(**overrides) -> EditObservation:
    values = {
        "observation_id": "observation-1",
        "org_id": "acme",
        "session_id": "session-observation",
        "user_id": None,
        "agent_harness": AgentHarness.CODEX,
        "file_path": "src/store.py",
        "call_ref_kind": "tool_call",
        "call_ref_id": "edit-call-1",
        "operation": "replace",
        "applied_text": "café 🙂",
        "observed_file_text": "café 🙂\nkept=True",
        "external_lines_added": None,
        "external_lines_removed": 0,
        "occurred_at": T0,
        "captured_at": T0,
        "raw": {"source": "contract-test"},
    }
    values.update(overrides)
    return EditObservation(**values)


def _rejected_edit(**overrides) -> RejectedEdit:
    values = {
        "rejection_id": "rejection-1",
        "org_id": "acme",
        "session_id": "session-rejection",
        "user_id": "developer-1",
        "agent_harness": AgentHarness.PI,
        "file_path": "src/store.py",
        "call_ref_kind": "tool_call",
        "call_ref_id": "reject-call-1",
        "operation": "replace",
        "proposed": "café 🙂",
        "occurred_at": T0,
        "captured_at": T0,
        "raw": {"source": "contract-test"},
    }
    values.update(overrides)
    return RejectedEdit(**values)


def _retry_linkage(**overrides) -> RetryLinkage:
    values = {
        "retry_linkage_id": "retry-linkage-1",
        "org_id": "acme",
        "session_id": "session-retry",
        "user_id": "developer-1",
        "agent_harness": AgentHarness.CLAUDE_CODE,
        "file_path": "src/store.py",
        "tool_name": "Edit",
        "rejected_call_id": "reject-call-1",
        "accepted_call_id": "accept-call-2",
        "occurred_at": T0,
        "captured_at": T0,
        "raw": {"source": "session-end"},
    }
    values.update(overrides)
    return RetryLinkage(**values)


def _ci_outcome(**overrides) -> CIOutcome:
    values = {
        "outcome_id": "outcome-1",
        "org_id": "acme",
        "provider": CIProvider.GITHUB_ACTIONS,
        "run_id": "run-1",
        "run_attempt": None,
        "repo": "acme/backend",
        "repository_provider": ForgeProvider.GITHUB,
        "repository_host": "github.com",
        "repository_id": "101",
        "commit_sha": "b" * 40,
        "branch": "main",
        "result": CIResult.ERROR,
        "workflow_name": "CI",
        "workflow_id": "workflow-1",
        "workflow_path": ".github/workflows/ci.yml",
        "run_url": "https://example.test/runs/1",
        "provider_result": "action_required",
        "error_type": "runner_unavailable",
        "reason": "runner pool unavailable",
        "source_event_type": "github.workflow_run.completed",
        "source_spec_version": "1",
        "source_event_id": "delivery-1",
        "pr_number": 7,
        "captured_at": T0,
        "raw": {"z": 1, "a": [1.0, 10**100, None]},
    }
    values.update(overrides)
    return CIOutcome(**values)


def _push(**overrides) -> Push:
    values = {
        "push_id": "push-1",
        "org_id": "acme",
        "provider": ForgeProvider.GITHUB,
        "repo": "acme/backend",
        "repository_provider": ForgeProvider.GITHUB,
        "repository_host": "github.com",
        "repository_id": "101",
        "clone_url": "https://example.test/acme/backend.git",
        "ref": "refs/heads/main",
        "before_sha": "a" * 40,
        "after_sha": "b" * 40,
        "forced": True,
        "captured_at": T0,
    }
    values.update(overrides)
    return Push(**values)


def _repository_rename(**overrides) -> RepositoryRename:
    values = {
        "rename_id": "rename-1",
        "org_id": "acme",
        "repository_provider": ForgeProvider.GITHUB,
        "repository_host": "github.com",
        "repository_id": "101",
        "old_repo": "acme/backend",
        "new_repo": "acme/renamed",
        "captured_at": T0,
    }
    values.update(overrides)
    return RepositoryRename(**values)


def _pull_request_merge(**overrides) -> PullRequestMerge:
    values = {
        "merge_id": "merge-1",
        "org_id": "acme",
        "provider": ForgeProvider.GITHUB,
        "repo": "acme/backend",
        "repository_provider": ForgeProvider.GITHUB,
        "repository_host": "github.com",
        "repository_id": "101",
        "pr_number": 7,
        "head_repo": "acme/backend",
        "head_repository_provider": ForgeProvider.GITHUB,
        "head_repository_host": "github.com",
        "head_repository_id": "101",
        "head_ref": "feature/query",
        "head_sha": "a" * 40,
        "base_ref": "main",
        "base_sha": "b" * 40,
        "merge_commit_sha": "c" * 40,
        "merged_at": T0,
        "source_event_id": "delivery-1",
        "captured_at": T0,
    }
    values.update(overrides)
    return PullRequestMerge(**values)


def _pull_request_revision(**overrides) -> PullRequestRevision:
    values = {
        "revision_id": "revision-1",
        "org_id": "acme",
        "provider": ForgeProvider.GITHUB,
        "repo": "acme/backend",
        "repository_provider": ForgeProvider.GITHUB,
        "repository_host": "github.com",
        "repository_id": "101",
        "pr_number": 7,
        "head_repo": "acme/backend",
        "head_repository_provider": ForgeProvider.GITHUB,
        "head_repository_host": "github.com",
        "head_repository_id": "101",
        "head_ref": "feature/query",
        "head_sha": "d" * 40,
        "base_ref": "main",
        "base_sha": "b" * 40,
        "previous_head_sha": "a" * 40,
        "source_event_id": "delivery-2",
        "captured_at": T0,
    }
    values.update(overrides)
    return PullRequestRevision(**values)


def test_postgres_decision_round_trip_and_session_read(postgres_engine) -> None:
    store = FactStore(postgres_engine)
    decision = _decision()

    assert store.store_decision(decision) is True
    assert store.read_decisions("acme") == [decision]
    [session] = store.read_sessions("acme")
    assert session.org_id == "acme"
    assert session.session_id == "session-1"
    assert session.user_id == "developer-1"
    assert session.user_id_conflict is False
    assert session.first_observed_at == T0
    assert session.last_observed_at == T0


def test_postgres_edit_observation_round_trip_and_session_identity(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    observation = _observation()

    assert store.store_edit_observation(observation) is True
    assert store.read_edit_observations("acme") == [observation]
    [session] = store.read_sessions("acme")
    assert session.session_id == "session-observation"
    assert session.user_id is None


def test_postgres_batched_edit_rejected_and_retry_stores(
    postgres_store: FactStore,
) -> None:
    observations = [
        _observation(
            observation_id="batch-edit-1",
            call_ref_kind="tool_call",
            call_ref_id="batch-edit-1",
        ),
        _observation(
            observation_id="batch-edit-2",
            call_ref_kind="tool_call",
            call_ref_id="batch-edit-2",
        ),
        _observation(
            observation_id="batch-edit-1",
            call_ref_kind="tool_call",
            call_ref_id="batch-edit-1",
        ),
    ]
    rejected = [
        _rejected_edit(
            rejection_id="batch-rej-1",
            call_ref_kind="tool_call",
            call_ref_id="batch-rej-1",
        ),
        _rejected_edit(
            rejection_id="batch-rej-2",
            call_ref_kind="tool_call",
            call_ref_id="batch-rej-2",
        ),
    ]
    retries = [
        _retry_linkage(
            retry_linkage_id="batch-retry-1",
            rejected_call_id="batch-rej-1",
            accepted_call_id="batch-acc-1",
        ),
        _retry_linkage(
            retry_linkage_id="batch-retry-1",
            rejected_call_id="batch-rej-1",
            accepted_call_id="batch-acc-1",
        ),
    ]

    assert postgres_store.store_edit_observations(observations) == [True, True, False]
    assert postgres_store.store_rejected_edits(rejected) == [True, True]
    assert postgres_store.store_retry_linkages(retries) == [True, False]
    assert {
        item.observation_id for item in postgres_store.read_edit_observations("acme")
    } >= {"batch-edit-1", "batch-edit-2"}
    assert len(postgres_store.read_rejected_edits("acme")) >= 2
    assert {
        item.retry_linkage_id for item in postgres_store.read_retry_linkages("acme")
    } >= {"batch-retry-1"}


def test_postgres_fact_inventory_counts_match_individual_counts(
    postgres_store: FactStore,
) -> None:
    postgres_store.store_edit_observation(_observation())
    postgres_store.store_rejected_edit(_rejected_edit())
    inventory = postgres_store.count_fact_inventory("acme")
    assert inventory["sessions"] == postgres_store.count_sessions("acme")
    assert inventory["quarantine_revision"] == postgres_store.quarantine_revision(
        "acme"
    )
    for table, counts in inventory["tables"].items():
        assert counts["total"] == postgres_store.count_facts(
            "acme", FactTable(table), include_quarantined=True
        )
        assert counts["visible"] == postgres_store.count_facts("acme", FactTable(table))
    session_inventory = postgres_store.count_session_fact_inventory(
        "acme", "session-observation"
    )
    assert session_inventory["edit_observations"] == {"total": 1, "visible": 1}
    assert list(session_inventory) == [
        table.value for table in store_module._SESSION_FACT_TABLE_ORDER
    ]


def test_postgres_edit_observation_allows_same_call_across_files(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    first = _observation(observation_id="observation-a", file_path="calc.py")
    second = _observation(observation_id="observation-b", file_path="util.py")
    duplicate = first.model_copy(
        update={
            "observation_id": "observation-a-redelivery",
            "observed_file_text": "changed-later",
        }
    )

    assert store.store_edit_observation(first) is True
    assert store.store_edit_observation(second) is True
    assert store.store_edit_observation(duplicate) is False
    assert {
        observation.file_path: observation.observed_file_text
        for observation in store.read_edit_observations("acme")
    } == {
        "calc.py": first.observed_file_text,
        "util.py": second.observed_file_text,
    }


def test_postgres_edit_observation_allows_same_call_parts(
    postgres_store: FactStore,
) -> None:
    first = _observation(
        observation_id="edit-part-0",
        call_ref_kind="tool_call",
        call_ref_id="toolu-multi",
        file_path="app.py",
        edit_part_index=0,
        applied_text="A",
    )
    second = _observation(
        observation_id="edit-part-1",
        call_ref_kind="tool_call",
        call_ref_id="toolu-multi",
        file_path="app.py",
        edit_part_index=1,
        applied_text="B",
    )
    duplicate = _observation(
        observation_id="edit-part-dup",
        call_ref_kind="tool_call",
        call_ref_id="toolu-multi",
        file_path="app.py",
        edit_part_index=0,
        applied_text="A2",
    )
    assert postgres_store.store_edit_observation(first) is True
    assert postgres_store.store_edit_observation(second) is True
    assert postgres_store.store_edit_observation(duplicate) is False
    stored = {
        (o.edit_part_index, o.applied_text)
        for o in postgres_store.read_edit_observations("acme")
        if o.call_ref_id == "toolu-multi"
    }
    assert stored == {(0, "A"), (1, "B")}


def test_postgres_rejected_edit_round_trip_and_first_write_wins(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    rejected = _rejected_edit()

    assert store.store_rejected_edit(rejected) is True
    assert (
        store.store_rejected_edit(
            rejected.model_copy(
                update={"rejection_id": "rejection-2", "proposed": "changed"}
            )
        )
        is False
    )
    assert store.read_rejected_edits("acme") == [rejected]
    assert store.read_sessions("acme")[0].session_id == "session-rejection"


def test_postgres_retry_linkage_round_trip_and_redelivery(postgres_engine) -> None:
    store = FactStore(postgres_engine)
    linkage = _retry_linkage()

    assert store.store_retry_linkage(linkage) is True
    assert (
        store.store_retry_linkage(
            linkage.model_copy(update={"retry_linkage_id": "retry-linkage-2"})
        )
        is False
    )
    assert store.read_retry_linkages("acme") == [linkage]
    assert store.read_sessions("acme")[0].session_id == "session-retry"


def test_postgres_retry_linkage_quarantine_hides_fact_but_keeps_dedup(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    linkage = _retry_linkage()
    assert store.store_retry_linkage(linkage) is True

    store.quarantine_fact(
        "acme",
        FactTable.RETRY_LINKAGES,
        linkage.retry_linkage_id,
        reason="bad transcript linkage",
    )
    assert store.read_retry_linkages("acme") == []
    assert store.read_retry_linkages("acme", include_quarantined=True) == [linkage]
    assert (
        store.store_retry_linkage(
            linkage.model_copy(update={"retry_linkage_id": "retry-linkage-redelivery"})
        )
        is False
    )


def _tool_call(**changes) -> ToolCallObservation:
    values = dict(
        org_id="acme",
        session_id="session-tool-call",
        user_id="user-1",
        agent_harness="codex",
        client_id="laptop",
        phase="result",
        tool_name="apply_patch",
        call_ref_kind="tool_call",
        call_ref_id="call-1",
        file_paths=["a.py"],
        tool_input="*** Add File: a.py",
        occurred_at=T0,
        captured_at=T0,
    )
    return ToolCallObservation(**{**values, **changes})


def _vendor_retention(**changes) -> VendorRetentionObservation:
    return VendorRetentionObservation(
        **{
            "retention_observation_id": "retention-1",
            "org_id": "acme",
            "session_id": "session-retention",
            "agent_harness": AgentHarness.COPILOT,
            "call_ref_kind": "model_call",
            "call_ref_id": "request-1",
            "file_path": "app.py",
            "observation_delay_ms": 5_000,
            "metric_kind": "four_gram_symmetric",
            "score": 0.5,
            "occurred_at": T0,
            "captured_at": T0,
            **changes,
        }
    )


def _compute_allocation(**changes) -> ComputeAllocation:
    values = dict(
        allocation_id="allocation-1",
        org_id="acme",
        session_id="session-compute",
        allocation_source=ComputeAllocationSource.DEFAULT,
        cpu_millicores=2000,
        memory_bytes=4 * 2**30,
        occurred_at=T0,
        captured_at=T0 + timedelta(seconds=5),
    )
    values.update(changes)
    return ComputeAllocation(**values)


def test_postgres_compute_allocation_receipt_collapses_redelivery(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    allocation = _compute_allocation()

    first = store.store_compute_allocation_receipt(allocation)
    assert (first.fact_id, first.stored) == ("allocation-1", True)
    # A redelivery carries a fresh generated ID; the natural key returns the
    # retained one, including when a limit is absent.
    again = store.store_compute_allocation_receipt(
        allocation.model_copy(update={"allocation_id": "allocation-redelivery"})
    )
    assert (again.fact_id, again.stored) == ("allocation-1", False)
    cpu_only = _compute_allocation(allocation_id="allocation-cpu", memory_bytes=None)
    assert store.store_compute_allocation(cpu_only) is True
    assert (
        store.store_compute_allocation_receipt(
            cpu_only.model_copy(update={"allocation_id": "allocation-cpu-again"})
        ).fact_id
        == "allocation-cpu"
    )
    with pytest.raises(ValueError, match="conflicts with a retained Fact"):
        store.store_compute_allocation(
            allocation.model_copy(update={"cpu_millicores": 4000})
        )
    # A resize at the same instant is distinct evidence, not a redelivery.
    resized = _compute_allocation(
        allocation_id="allocation-2",
        allocation_source=ComputeAllocationSource.AGENT_REQUEST,
        cpu_millicores=8000,
    )
    assert store.store_compute_allocation(resized) is True
    assert store.read_compute_allocations("acme") == [
        allocation,
        resized,
        cpu_only,
    ]
    [session] = store.read_sessions("acme")
    assert session.session_id == "session-compute"
    assert session.first_observed_at == T0 + timedelta(seconds=5)
    assert session.user_id is None


def test_postgres_compute_allocation_reads_filter_and_quarantine(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    kept = _compute_allocation()
    other = _compute_allocation(allocation_id="allocation-other", session_id="other")
    later = _compute_allocation(
        allocation_id="allocation-later",
        occurred_at=T0 + timedelta(minutes=1),
        captured_at=T0 + timedelta(minutes=2),
    )
    for allocation in (kept, other, later):
        assert store.store_compute_allocation(allocation) is True

    assert store.read_compute_allocations("acme", session_ids={"other"}) == [other]
    assert store.read_compute_allocations("acme", session_ids=set()) == []
    assert store.read_compute_allocations(
        "acme", captured_through=T0 + timedelta(minutes=1)
    ) == [other, kept]
    assert store.read_compute_allocations(
        "acme",
        captured_between=(T0 + timedelta(minutes=2), T0 + timedelta(minutes=3)),
    ) == [later]
    assert store.read_compute_allocations(
        "acme",
        captured_between=(T0, T0 + timedelta(minutes=2)),
    ) == [other, kept]
    assert (
        store.read_compute_allocations(
            "acme",
            captured_between=(
                T0 + timedelta(minutes=2, seconds=1),
                T0 + timedelta(minutes=3),
            ),
        )
        == []
    )
    with pytest.raises(ValueError, match="precede"):
        store.read_compute_allocations(
            "acme", captured_between=(T0 + timedelta(minutes=1), T0)
        )
    with pytest.raises(store_module.OperationalReportLimitExceeded):
        store.read_compute_allocations("acme", limit=2)

    store.quarantine_fact(
        "acme",
        FactTable.COMPUTE_ALLOCATIONS,
        later.allocation_id,
        reason="resize posted by a misconfigured sender",
    )
    with store.read_snapshot() as snapshot:
        assert snapshot.read_compute_allocations("acme") == [other, kept]
        dossier = snapshot.read_session_dossier("acme", "session-compute")
    assert store.read_compute_allocations("acme", include_quarantined=True) == [
        other,
        kept,
        later,
    ]
    assert dossier is not None
    coverage = dossier.coverage["compute_allocations"]
    assert (coverage.total, coverage.visible, coverage.quarantined) == (2, 1, 1)
    # Visible compute allocations appear in the dossier timeline; quarantined ones do not.
    allocation_rows = [
        row for row in dossier.timeline if row.event_type == "compute_allocation"
    ]
    assert [
        (row.fact_id, row.allocation_source, row.cpu_millicores)
        for row in allocation_rows
    ] == [
        (kept.allocation_id, kept.allocation_source, kept.cpu_millicores),
    ]
    # Quarantine never releases the dedup key.
    assert (
        store.store_compute_allocation(
            later.model_copy(update={"allocation_id": "allocation-later-again"})
        )
        is False
    )


def test_postgres_compute_allocation_check_constraints_match_the_model(
    postgres_engine,
) -> None:
    with pytest.raises(IntegrityError):
        with postgres_engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO compute_allocations (allocation_id, org_id, "
                    "session_id, allocation_source, occurred_at, captured_at) "
                    "VALUES ('a', 'acme', 's', 'default', now(), now())"
                )
            )
    with pytest.raises(IntegrityError):
        with postgres_engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO compute_allocations (allocation_id, org_id, "
                    "session_id, allocation_source, cpu_millicores, occurred_at, "
                    "captured_at) VALUES ('a', 'acme', 's', 'autoscaler', 1, "
                    "now(), now())"
                )
            )


def test_postgres_ci_outcome_round_trip_and_expression_dedup(postgres_engine) -> None:
    store = FactStore(postgres_engine)
    outcome = _ci_outcome()

    assert store.store_ci_outcome(outcome) is True
    assert (
        store.store_ci_outcome(
            outcome.model_copy(update={"outcome_id": "outcome-redelivery"})
        )
        is False
    )
    [stored] = store.read_ci_outcomes("acme")
    assert stored == outcome
    assert list(stored.raw) == ["z", "a"]


def test_postgres_ci_outcome_exact_run_lookup_distinguishes_attempts(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    first = _ci_outcome(outcome_id="outcome-attempt-1", run_attempt=1)
    second = _ci_outcome(outcome_id="outcome-attempt-2", run_attempt=2)
    store.store_ci_outcome(first)
    store.store_ci_outcome(second)

    found = store.read_ci_outcome_by_run(
        "acme", CIProvider.GITHUB_ACTIONS, "run-1", run_attempt=2
    )

    assert found is not None
    assert found.outcome_id == "outcome-attempt-2"
    assert found.run_attempt == 2
    assert found.provider_result == "action_required"
    assert found.raw == {}


def test_postgres_ci_failure_search_is_bounded_and_keyset_paginated(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    for index, result in enumerate(
        [CIResult.FAILED, CIResult.PASSED, CIResult.FAILED], start=1
    ):
        store.store_ci_outcome(
            _ci_outcome(
                outcome_id=f"outcome-{index}",
                run_id=f"run-{index}",
                run_attempt=1,
                result=result,
                captured_at=T0 + timedelta(minutes=index),
            )
        )
    store.store_ci_outcome(
        _ci_outcome(
            outcome_id="other-org",
            org_id="other",
            run_id="other-run",
            run_attempt=1,
            result=CIResult.FAILED,
            captured_at=T0 + timedelta(minutes=4),
        )
    )

    first_page = store.read_ci_outcome_summaries(
        "acme",
        repository_key=(ForgeProvider.GITHUB, "github.com", "101"),
        result=CIResult.FAILED,
        captured_between=(T0, T0 + timedelta(hours=1)),
        limit=1,
    )
    second_page = store.read_ci_outcome_summaries(
        "acme",
        repository_key=(ForgeProvider.GITHUB, "github.com", "101"),
        result=CIResult.FAILED,
        captured_between=(T0, T0 + timedelta(hours=1)),
        before=(first_page[0].captured_at, first_page[0].outcome_id),
        limit=1,
    )

    assert [row.outcome_id for row in first_page] == ["outcome-3"]
    assert [row.outcome_id for row in second_page] == ["outcome-1"]


def test_postgres_ci_outcome_reason_redaction_overflow_stores_and_dedups(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    reason = "a" * 4082 + '"api_key": "x"'
    assert len(reason) == 4096
    outcome = _ci_outcome(
        run_id="run-overflow",
        run_attempt=1,
        result=CIResult.FAILED,
        reason=reason,
        raw={},
    )

    assert store.store_ci_outcome(outcome) is True
    assert (
        store.store_ci_outcome(
            outcome.model_copy(update={"outcome_id": "outcome-redelivery"})
        )
        is False
    )
    [stored] = store.read_ci_outcomes("acme")
    assert len(stored.reason) <= 4096
    assert stored.reason.endswith(REDACTION_MARKER)
    assert '"x"' not in stored.reason


def test_postgres_push_round_trip_and_natural_key_dedup(postgres_engine) -> None:
    store = FactStore(postgres_engine)
    push = _push()

    assert store.store_push(push) is True
    assert (
        store.store_push(push.model_copy(update={"push_id": "push-redelivery"}))
        is False
    )
    assert store.read_pushes("acme") == [push]


@pytest.mark.parametrize("scheme", ["https", "ssh", "git"])
@pytest.mark.parametrize("password", ["synthetic-password", "p@synthetic-password"])
def test_postgres_push_redacts_clone_credentials_before_storage(
    postgres_engine, scheme: str, password: str
) -> None:
    store = FactStore(postgres_engine)
    push = _push(clone_url=f"{scheme}://user:{password}@github.com/acme/backend.git")

    receipt = store.store_push_receipt(push)
    assert receipt.stored is True
    assert receipt.fact.clone_url == (
        f"{scheme}://{quote(REDACTION_MARKER, safe='')}@github.com/acme/backend.git"
    )
    assert store.read_pushes("acme") == [receipt.fact]
    assert push.clone_url == f"{scheme}://user:{password}@github.com/acme/backend.git"
    assert (
        store.store_push(push.model_copy(update={"push_id": "push-redelivery"}))
        is False
    )
    with postgres_engine.connect() as connection:
        stored_url = connection.execute(
            text("SELECT clone_url FROM pushes")
        ).scalar_one()
    assert "synthetic-password" not in stored_url


@pytest.mark.parametrize(
    "prefix", ["\x1b", "https://github.com/acme/backend.git?next="]
)
def test_postgres_push_redacts_prefixed_url(postgres_engine, prefix: str) -> None:
    store = FactStore(postgres_engine)
    userinfo = "dev:synthetic-password"
    push = _push(clone_url=f"{prefix}https://{userinfo}@forge.example/repo")
    assert store.store_push(push)
    [stored] = store.read_pushes("acme")
    assert "synthetic-password" not in stored.clone_url
    assert stored.clone_url.endswith(
        f"https://{quote(REDACTION_MARKER, safe='')}@forge.example/repo"
    )


def test_postgres_pull_request_merge_round_trip_and_natural_key_dedup(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    merge = _pull_request_merge()

    assert store.store_pull_request_merge(merge) is True
    assert (
        store.store_pull_request_merge(
            merge.model_copy(update={"merge_id": "merge-redelivery"})
        )
        is False
    )
    assert store.read_pull_request_merges("acme") == [merge]
    assert store.count_facts("acme", FactTable.PULL_REQUEST_MERGES) == 1


def test_postgres_pull_request_merge_quarantine_visibility(postgres_engine) -> None:
    store = FactStore(postgres_engine)
    merge = _pull_request_merge()
    store.store_pull_request_merge(merge)

    store.quarantine_fact(
        "acme", FactTable.PULL_REQUEST_MERGES, merge.merge_id, reason="bad boundary"
    )

    assert store.read_pull_request_merges("acme") == []
    assert store.read_pull_request_merges("acme", include_quarantined=True) == [merge]


def test_postgres_pull_request_revision_round_trip_and_natural_key_dedup(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    revision = _pull_request_revision()

    assert store.store_pull_request_revision(revision) is True
    assert (
        store.store_pull_request_revision(
            revision.model_copy(
                update={
                    "revision_id": "revision-redelivery",
                    "previous_head_sha": "f" * 40,
                }
            )
        )
        is False
    )
    assert store.read_pull_request_revisions("acme") == [revision]
    assert store.count_facts("acme", FactTable.PULL_REQUEST_REVISIONS) == 1


def test_postgres_pull_request_revision_quarantine_visibility(postgres_engine) -> None:
    store = FactStore(postgres_engine)
    revision = _pull_request_revision()
    store.store_pull_request_revision(revision)

    store.quarantine_fact(
        "acme",
        FactTable.PULL_REQUEST_REVISIONS,
        revision.revision_id,
        reason="bad boundary",
    )

    assert store.read_pull_request_revisions("acme") == []
    assert store.read_pull_request_revisions("acme", include_quarantined=True) == [
        revision
    ]


def test_postgres_pull_request_reads_apply_boundaries_and_exact_pr_keys(
    postgres_store,
) -> None:
    selected_merge = _pull_request_merge(merge_id="merge-selected")
    late_capture_merge = _pull_request_merge(
        merge_id="merge-late-capture",
        pr_number=8,
        captured_at=T0 + timedelta(seconds=1),
    )
    late_event_merge = _pull_request_merge(
        merge_id="merge-late-event",
        pr_number=9,
        merged_at=T0 + timedelta(seconds=1),
    )
    for merge in (late_capture_merge, late_event_merge, selected_merge):
        postgres_store.store_pull_request_merge(merge)

    selected_revision = _pull_request_revision(revision_id="revision-selected")
    late_revision = _pull_request_revision(
        revision_id="revision-late",
        pr_number=8,
        head_sha="e" * 40,
        captured_at=T0 + timedelta(seconds=1),
    )
    for revision in (late_revision, selected_revision):
        postgres_store.store_pull_request_revision(revision)

    with postgres_store.read_snapshot() as snapshot:
        assert snapshot.read_pull_request_merges(
            "acme",
            captured_through=T0,
            merged_through=T0,
            repository_prs={((ForgeProvider.GITHUB, "github.com", "101"), 7)},
            limit=1,
        ) == [selected_merge]
        assert snapshot.read_pull_request_revisions(
            "acme",
            captured_through=T0,
            repository_prs={((ForgeProvider.GITHUB, "github.com", "101"), 7)},
            limit=1,
        ) == [selected_revision]


def test_postgres_pull_request_reads_empty_filters_overflow_and_validation(
    postgres_store,
) -> None:
    postgres_store.store_pull_request_merge(_pull_request_merge(merge_id="merge-1"))
    postgres_store.store_pull_request_merge(
        _pull_request_merge(merge_id="merge-2", pr_number=8)
    )
    postgres_store.store_pull_request_revision(
        _pull_request_revision(revision_id="revision-1")
    )
    postgres_store.store_pull_request_revision(
        _pull_request_revision(revision_id="revision-2", pr_number=8, head_sha="e" * 40)
    )

    with postgres_store.read_snapshot() as snapshot:
        assert snapshot.read_pull_request_merges("acme", repository_prs=set()) == []
        assert snapshot.read_pull_request_revisions("acme", repository_prs=set()) == []
        for read in (
            snapshot.read_pull_request_merges,
            snapshot.read_pull_request_revisions,
        ):
            with pytest.raises(ValueError, match="exceeds 1"):
                read("acme", limit=1)
            with pytest.raises(ValueError, match="timezone-aware"):
                read("acme", captured_through=datetime(2026, 8, 22, 12, 0))


def test_postgres_bounded_pull_request_reads_preserve_quarantine_and_order(
    postgres_store_factory,
) -> None:
    _, store_a = postgres_store_factory()
    _, store_b = postgres_store_factory()
    first = _pull_request_revision(
        revision_id="z-revision", pr_number=7, head_sha="a" * 40
    )
    second = _pull_request_revision(
        revision_id="a-revision", pr_number=8, head_sha="b" * 40
    )
    for store, revisions in ((store_a, (first, second)), (store_b, (second, first))):
        for revision in revisions:
            store.store_pull_request_revision(revision)

    assert store_a.read_pull_request_revisions("acme", limit=2) == [first, second]
    assert store_b.read_pull_request_revisions("acme", limit=2) == [first, second]
    store_a.quarantine_fact(
        "acme",
        FactTable.PULL_REQUEST_REVISIONS,
        first.revision_id,
        reason="bad bounded revision",
    )
    assert store_a.read_pull_request_revisions("acme", limit=1) == [second]
    assert store_a.read_pull_request_revisions(
        "acme", limit=2, include_quarantined=True
    ) == [first, second]


def test_postgres_session_and_fact_counts(postgres_engine) -> None:
    store = FactStore(postgres_engine)
    store.store_decision(_decision())
    store.store_edit_observation(_observation())
    store.store_retry_linkage(_retry_linkage())
    store.store_push(_push())

    assert store.count_sessions("acme") == 3
    assert store.count_facts("acme", FactTable.DEVELOPER_DECISIONS) == 1
    assert store.count_facts("acme", FactTable.EDIT_OBSERVATIONS) == 1
    assert store.count_facts("acme", FactTable.RETRY_LINKAGES) == 1
    assert store.count_facts("acme", FactTable.PUSHES) == 1
    assert (
        store.count_session_fact_inventory("acme", "session-1")["developer_decisions"][
            "visible"
        ]
        == 1
    )
    assert (
        store.count_session_fact_inventory("acme", "session-retry")["retry_linkages"][
            "visible"
        ]
        == 1
    )


def test_available_fact_tables_tracks_physical_schema_without_mutation(
    postgres_database_factory,
) -> None:
    from alembic import command
    from sqlalchemy import inspect
    from sediment_core.postgres_migrations import _alembic_config, upgrade_database

    url = postgres_database_factory(migrated=False)
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            config = _alembic_config()
            config.attributes["connection"] = connection
            command.upgrade(config, "0008_session_commit_observations")
        store = FactStore(engine)
        before = inspect(engine).get_table_names()
        expected = set(FactTable) - {
            FactTable.REPOSITORY_RENAMES,
            FactTable.COMPUTE_ALLOCATIONS,
            FactTable.VENDOR_RETENTION_OBSERVATIONS,
            FactTable.TOOL_CALL_OBSERVATIONS,
        }
        assert set(store.available_fact_tables()) == expected
        assert inspect(engine).get_table_names() == before
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0008_session_commit_observations"
            )
        # Absent tables remain errors for callers explicitly requesting a count.
        with pytest.raises(DBAPIError):
            store.count_facts("acme", FactTable.REPOSITORY_RENAMES)
        upgrade_database(url)
        assert set(store.available_fact_tables()) == set(FactTable)
        assert store.count_facts("acme", FactTable.REPOSITORY_RENAMES) == 0
    finally:
        engine.dispose()


def test_postgres_decision_batch_is_atomic_and_preserves_input_flags(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    first = _decision(decision_id="decision-a", user_id=None)
    duplicate = first.model_copy(update={"decision_id": "decision-duplicate"})
    second = _decision(
        decision_id="decision-b",
        session_id="session-2",
        call_ref_kind="tool_call",
        call_ref_id="tool-call-2",
        occurred_at=T0.replace(minute=1),
        captured_at=T0.replace(minute=2),
    )

    assert store.store_decisions([first, duplicate, second]) == [True, False, True]
    assert store.read_decisions("acme") == [first, second]
    assert [session.session_id for session in store.read_sessions("acme")] == [
        "session-1",
        "session-2",
    ]


def _large_decision_batch(size: int) -> list[DeveloperDecision]:
    return [
        _decision(
            decision_id=f"batch-{index}",
            call_ref_kind="tool_call",
            call_ref_id=f"call-{index}",
        )
        for index in range(size)
    ]


@pytest.mark.parametrize("extra_rows", [0, 1, 4_001])
def test_postgres_decision_statements_respect_real_parameter_budget(
    postgres_engine, extra_rows
) -> None:
    # Inspect the emitted driver parameters so added columns or statement-level
    # bindings cannot silently exceed the conservative PostgreSQL budget.
    row_parameters = len(developer_decisions.columns)
    row_budget = 60_000 // row_parameters
    decisions = _large_decision_batch(row_budget + extra_rows)
    writes = []

    def inspect_statement(connection, cursor, statement, parameters, context, many):
        if statement.startswith("INSERT INTO developer_decisions"):
            assert not many
            assert len(parameters) <= 60_000
            writes.append((id(connection), len(parameters)))

    event.listen(postgres_engine, "before_cursor_execute", inspect_statement)
    try:
        store = FactStore(postgres_engine)
        assert store.store_decisions(decisions) == [True] * len(decisions)
    finally:
        event.remove(postgres_engine, "before_cursor_execute", inspect_statement)
    assert [count for _, count in writes] == [
        min(row_budget, len(decisions) - offset) * row_parameters
        for offset in range(0, len(decisions), row_budget)
    ]
    assert len({connection for connection, _ in writes}) == 1
    assert {row.decision_id for row in store.read_decisions("acme")} == {
        row.decision_id for row in decisions
    }


@pytest.mark.parametrize("harness", [AgentHarness.CLAUDE_CODE, AgentHarness.CODEX])
def test_postgres_chunked_decisions_preserve_conflict_winners_and_order(
    postgres_store, harness
) -> None:
    row_budget = 60_000 // len(developer_decisions.columns)
    existing = _decision(
        decision_id="existing",
        call_ref_kind="tool_call",
        call_ref_id="existing-call",
        agent_harness=harness,
    )
    assert postgres_store.store_decision(existing)
    first = _decision(
        decision_id="first",
        call_ref_kind="tool_call",
        call_ref_id="first",
        agent_harness=harness,
    )
    natural_duplicate = first.model_copy(update={"decision_id": "natural-duplicate"})
    primary_duplicate = first.model_copy(
        update={"session_id": "never-inserted", "call_ref_id": "primary-duplicate"}
    )
    filler = _large_decision_batch(row_budget - 4)
    # The last input in the first chunk loses its natural key. Its primary key
    # remains available for the first input in the next chunk.
    loser = existing.model_copy(update={"decision_id": "shared-id"})
    winner = _decision(
        decision_id="shared-id",
        session_id="winner-session",
        call_ref_kind="tool_call",
        call_ref_id="winner-call",
        agent_harness=harness,
    )
    candidates = [
        first,
        natural_duplicate,
        primary_duplicate,
        *filler,
        loser,
        winner,
        winner.model_copy(update={"decision_id": "winner-natural-duplicate"}),
        winner.model_copy(update={"session_id": "never-inserted"}),
        first,
    ]
    assert postgres_store.store_decisions(candidates) == [
        True,
        False,
        False,
        *([True] * len(filler)),
        False,
        True,
        False,
        False,
        False,
    ]
    retained = postgres_store.read_decisions("acme")
    assert {row.decision_id: row for row in retained} == {
        row.decision_id: row for row in [existing, first, *filler, winner]
    }
    assert {row.session_id for row in postgres_store.read_sessions("acme")} == {
        "session-1",
        "winner-session",
    }
    assert postgres_store.store_decisions(candidates) == [False] * len(candidates)


@pytest.mark.parametrize("reverse", [False, True])
def test_postgres_chunked_session_metadata_uses_all_inserted_utc_instants(
    postgres_store, reverse
) -> None:
    row_budget = 60_000 // len(developer_decisions.columns)
    local = datetime(2026, 10, 25, 1, 30, tzinfo=ZoneInfo("Europe/London"))
    early = _decision(
        decision_id="early",
        call_ref_kind="tool_call",
        call_ref_id="early",
        user_id="first-user",
        occurred_at=local,
        captured_at=local,
    )
    equivalent = early.model_copy(
        update={
            "decision_id": "equivalent",
            "occurred_at": local.astimezone(UTC),
            "captured_at": local.astimezone(UTC),
        }
    )
    late = _decision(
        decision_id="late",
        call_ref_kind="tool_call",
        call_ref_id="late",
        user_id="second-user",
        occurred_at=local.replace(fold=1),
        captured_at=local.replace(fold=1),
    )
    candidates = [early, *([equivalent] * (row_budget - 1)), late]
    if reverse:
        candidates.reverse()
    inserted = postgres_store.store_decisions(candidates)
    assert sum(inserted) == 2
    [session] = postgres_store.read_sessions("acme")
    assert session.first_observed_at == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    assert session.last_observed_at == datetime(2026, 10, 25, 1, 30, tzinfo=UTC)
    assert session.user_id is None
    assert session.user_id_conflict is True
    assert postgres_store.store_decision(
        early.model_copy(
            update={
                "decision_id": "later-call",
                "call_ref_id": "later-call",
            }
        )
    )
    assert postgres_store.read_sessions("acme") == [session]


@pytest.mark.parametrize("failure", ["later_chunk", "session_insert"])
def test_postgres_chunked_decision_failure_rolls_back_and_retries_once(
    postgres_engine, caplog, failure
) -> None:
    store = FactStore(postgres_engine)
    seed = _decision(
        decision_id="seed",
        session_id="a-existing",
        call_ref_kind="tool_call",
        call_ref_id="seed",
    )
    assert store.store_decision(seed)
    before_sessions = store.read_sessions("acme")
    row_budget = 60_000 // len(developer_decisions.columns)
    candidates = [
        row.model_copy(
            update={
                "session_id": "a-existing",
                "user_id": "another-user",
                "captured_at": T0 + timedelta(hours=1),
                "raw": {"authorization": "Bearer secret-test-credential"},
            }
        )
        for row in _large_decision_batch(row_budget)
    ]
    candidates.append(
        _decision(
            decision_id="last",
            call_ref_kind="tool_call",
            call_ref_id="fail-chunk",
            session_id="z-failure",
        )
    )
    table, condition = (
        ("developer_decisions", "call_ref_id <> 'fail-chunk'")
        if failure == "later_chunk"
        else ("sessions", "session_id <> 'z-failure'")
    )
    with postgres_engine.begin() as connection:
        connection.exec_driver_sql(
            f"ALTER TABLE {table} ADD CONSTRAINT reject_batch CHECK ({condition})"
        )
    completed_chunks = []

    def observe_success(connection, cursor, statement, parameters, context, many):
        if statement.startswith("INSERT INTO developer_decisions"):
            completed_chunks.append(len(parameters) // len(developer_decisions.columns))

    event.listen(postgres_engine, "after_cursor_execute", observe_success)
    caplog.set_level("INFO", logger="sediment_core.store")
    caplog.clear()
    try:
        with pytest.raises(IntegrityError):
            store.store_decisions(candidates)
    finally:
        event.remove(postgres_engine, "after_cursor_execute", observe_success)
        with postgres_engine.begin() as connection:
            connection.exec_driver_sql(
                f"ALTER TABLE {table} DROP CONSTRAINT reject_batch"
            )
    assert completed_chunks == (
        [row_budget] if failure == "later_chunk" else [row_budget, 1]
    )
    assert store.read_decisions("acme") == [seed]
    assert store.read_sessions("acme") == before_sessions
    assert not any(record.name == "sediment_core.store" for record in caplog.records)
    assert store.store_decisions(candidates) == [True] * len(candidates)
    retained = store.read_decisions("acme")
    assert len(retained) == len(candidates) + 1
    assert all(
        row.raw == {"authorization": f"Bearer {REDACTION_MARKER}"}
        for row in retained
        if row.decision_id.startswith("batch-")
    )
    assert store.store_decisions(candidates) == [False] * len(candidates)
    assert store.read_decisions("acme") == retained


@pytest.mark.parametrize("fold", [None, 0, 1])
def test_postgres_decision_batch_matches_returned_row_to_its_input(
    postgres_engine,
    fold,
) -> None:
    store = FactStore(postgres_engine)
    existing = _decision(decision_id="decision-existing")
    loser = existing.model_copy(update={"decision_id": "decision-shared"})
    winner_time = (
        T0 + timedelta(minutes=1)
        if fold is None
        else datetime(2026, 10, 25, 1, 30, tzinfo=ZoneInfo("Europe/London"), fold=fold)
    )
    winner = _decision(
        decision_id="decision-shared",
        session_id="session-winner",
        call_ref_kind="tool_call",
        call_ref_id="tool-call-winner",
        occurred_at=winner_time,
        captured_at=winner_time,
    )
    assert store.store_decision(existing) is True

    assert store.store_decisions([loser, winner]) == [False, True]
    assert {session.session_id for session in store.read_sessions("acme")} == {
        "session-1",
        "session-winner",
    }
    stored = {
        decision.decision_id: decision for decision in store.read_decisions("acme")
    }
    assert stored["decision-shared"] == winner.model_copy(
        update={
            "occurred_at": winner_time.astimezone(UTC),
            "captured_at": winner_time.astimezone(UTC),
        }
    )


@pytest.mark.parametrize("field", ["occurred_at", "captured_at"])
@pytest.mark.parametrize("fold", [0, 1])
@pytest.mark.parametrize("batch", [False, True])
def test_postgres_decision_receipt_matches_ambiguous_local_time(
    postgres_store,
    field,
    fold,
    batch,
) -> None:
    local_time = datetime(
        2026, 10, 25, 1, 30, tzinfo=ZoneInfo("Europe/London"), fold=fold
    )
    decision = _decision(**{field: local_time})

    if batch:
        assert postgres_store.store_decisions([decision]) == [True]
    else:
        assert postgres_store.store_decision(decision) is True

    [stored] = postgres_store.read_decisions("acme")
    assert stored == decision.model_copy(update={field: local_time.astimezone(UTC)})
    [session] = postgres_store.read_sessions("acme")
    assert session.session_id == decision.session_id
    assert session.user_id == decision.user_id
    assert session.first_observed_at == decision.captured_at.astimezone(UTC)
    assert session.last_observed_at == decision.captured_at.astimezone(UTC)


def test_postgres_decision_natural_redelivery_matches_same_instant(
    postgres_store,
) -> None:
    first_time = datetime(2026, 10, 25, 1, 30, tzinfo=ZoneInfo("Europe/London"))
    capture_time = first_time.replace(fold=1)
    first = _decision(
        agent_harness=AgentHarness.CODEX,
        call_ref_kind=None,
        call_ref_id=None,
        occurred_at=first_time,
        captured_at=capture_time,
    )
    duplicate = _decision(
        decision_id="redelivered",
        agent_harness=AgentHarness.CODEX,
        call_ref_kind=None,
        call_ref_id=None,
        occurred_at=first_time.astimezone(UTC),
        captured_at=capture_time.astimezone(UTC) + timedelta(hours=1),
    )

    assert postgres_store.store_decisions([first, duplicate]) == [True, False]
    assert len(postgres_store.read_decisions("acme")) == 1
    [session] = postgres_store.read_sessions("acme")
    assert session.first_observed_at == capture_time.astimezone(UTC)
    assert session.last_observed_at == capture_time.astimezone(UTC)


@pytest.mark.parametrize("reverse", [False, True])
def test_postgres_decision_batch_preserves_both_fold_instants(
    postgres_store, reverse
) -> None:
    decisions = [
        _decision(
            decision_id=f"decision-fold-{fold}",
            agent_harness=AgentHarness.CODEX,
            call_ref_kind=None,
            call_ref_id=None,
            occurred_at=datetime(
                2026, 10, 25, 1, 30, tzinfo=ZoneInfo("Europe/London"), fold=fold
            ),
            captured_at=datetime(
                2026, 10, 25, 1, 30, tzinfo=ZoneInfo("Europe/London"), fold=fold
            ),
        )
        for fold in (0, 1)
    ]

    assert postgres_store.store_decisions(
        list(reversed(decisions)) if reverse else decisions
    ) == [True, True]
    assert [d.occurred_at for d in postgres_store.read_decisions("acme")] == [
        datetime(2026, 10, 25, hour, 30, tzinfo=UTC) for hour in (0, 1)
    ]
    [session] = postgres_store.read_sessions("acme")
    assert session.first_observed_at == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    assert session.last_observed_at == datetime(2026, 10, 25, 1, 30, tzinfo=UTC)


def test_postgres_decision_batch_rolls_back_facts_and_sessions(postgres_engine) -> None:
    store = FactStore(postgres_engine)
    invalid = _decision(decision_id="decision-invalid").model_copy(
        update={"org_id": "   "}
    )

    with pytest.raises(IntegrityError):
        store.store_decisions([_decision(), invalid])

    assert store.count_facts("acme", FactTable.DEVELOPER_DECISIONS) == 0
    assert store.count_sessions("acme") == 0


def test_postgres_concurrent_duplicate_writers_store_one_fact(postgres_engine) -> None:
    barrier = Barrier(2)

    def write(fact_id: str) -> bool:
        barrier.wait()
        return FactStore(postgres_engine).store_inference_call(
            _inference_call(inference_call_id=fact_id)
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(write, ("inference-a", "inference-b")))

    assert sorted(results) == [False, True]
    assert (
        FactStore(postgres_engine).count_facts("acme", FactTable.INFERENCE_CALLS) == 1
    )


def test_postgres_quarantine_excludes_by_revision_and_audit_can_include(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    decision = _decision()
    store.store_decision(decision)

    assert store.quarantine_revision("acme") == 0
    store.quarantine_fact(
        "acme",
        FactTable.DEVELOPER_DECISIONS,
        decision.decision_id,
        reason="forged decision",
    )
    assert store.quarantine_revision("acme") == 1
    assert store.read_decisions("acme") == []
    assert store.read_decisions("acme", include_quarantined=True) == [decision]
    assert store.count_facts("acme", FactTable.DEVELOPER_DECISIONS) == 0
    assert (
        store.count_facts(
            "acme", FactTable.DEVELOPER_DECISIONS, include_quarantined=True
        )
        == 1
    )

    store.release_fact(
        "acme",
        FactTable.DEVELOPER_DECISIONS,
        decision.decision_id,
        reason="verified delivery",
    )
    assert store.quarantine_revision("acme") == 2
    assert store.read_decisions("acme") == [decision]
    assert [record.action for record in store.read_quarantine_log("acme")] == [
        QuarantineAction.QUARANTINE,
        QuarantineAction.RELEASE,
    ]


def test_postgres_quarantine_log_limit_selects_newest_ascending(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    for index in range(5):
        store.quarantine_fact(
            "acme",
            FactTable.INFERENCE_CALLS,
            f"call-{index}",
            reason=f"reason-{index}",
        )

    assert store.count_quarantine_log("acme") == 5
    assert [record.fact_id for record in store.read_quarantine_log("acme")] == [
        f"call-{index}" for index in range(5)
    ]
    limited = store.read_quarantine_log("acme", limit=2)
    assert [record.fact_id for record in limited] == ["call-3", "call-4"]
    assert store.read_quarantine_log("acme", limit=5) == store.read_quarantine_log(
        "acme"
    )
    assert store.read_quarantine_log("acme", limit=50) == store.read_quarantine_log(
        "acme"
    )
    with pytest.raises(ValueError, match="quarantine log limit must be positive"):
        store.read_quarantine_log("acme", limit=0)
    with pytest.raises(ValueError, match="quarantine log limit must be positive"):
        store.read_quarantine_log("acme", limit=-1)


def test_postgres_quarantine_log_limit_scales_past_default_tail(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    for index in range(100):
        store.quarantine_fact(
            "acme",
            FactTable.INFERENCE_CALLS,
            f"bulk-{index}",
            reason="bulk",
        )

    assert store.count_quarantine_log("acme") == 100
    newest = store.read_quarantine_log("acme", limit=20)
    assert len(newest) == 20
    assert [record.fact_id for record in newest] == [
        f"bulk-{index}" for index in range(80, 100)
    ]
    assert store.read_quarantine_log("other") == []
    assert store.count_quarantine_log("other") == 0


def test_postgres_bulk_quarantine_filters_and_dry_run_are_atomic(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    matching = _inference_call(
        inference_call_id="inference-match",
        model_call_id="model-match",
        session_id="session-target",
        observed_at=T0,
    )
    other_session = _inference_call(
        inference_call_id="inference-other",
        model_call_id="model-other",
        session_id="session-other",
        observed_at=T0,
    )
    outside_window = _inference_call(
        inference_call_id="inference-late",
        model_call_id="model-late",
        session_id="session-target",
        # Observed in the window, but received after it.
        observed_at=T0,
        captured_at=T0 + timedelta(days=2),
    )
    for call in (outside_window, other_session, matching):
        store.store_inference_call(call)

    filters = {
        "captured_between": (T0 - timedelta(hours=1), T0 + timedelta(hours=1)),
        "session_id": "session-target",
        "provider": matching.gateway_provider,
        "reason": "incident-559",
    }
    assert store.quarantine_inference_calls_where("acme", dry_run=True, **filters) == 1
    assert store.read_quarantine_log("acme") == []
    assert store.quarantine_inference_calls_where("acme", **filters) == 1
    assert store.read_inference_calls("acme") == [outside_window, other_session]

    try:
        store.quarantine_inference_calls_where(
            "acme",
            captured_between=(datetime(2026, 8, 22), T0),
            reason="invalid window",
        )
    except ValueError as exc:
        assert "timezone-aware" in str(exc)
    else:  # pragma: no cover - assertion guard
        raise AssertionError("naive time bound was accepted")


def test_postgres_reconciliation_read_projects_and_bounds_one_session(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    target = _inference_call(
        inference_call_id="inference-target",
        model_call_id="model-target",
        session_id="session-target",
        output_messages=[
            InferenceMessage(
                role="assistant",
                parts=[ToolCallPart(id="tool-target", name="Edit")],
            )
        ],
    )
    store.store_inference_call(target)

    [row] = store.read_inference_call_reconciliation("acme", "session-target", limit=1)

    assert row.inference_call_id == "inference-target"
    assert row.model_call_id == "model-target"
    assert row.model == target.model
    [join_row] = store.read_compatibility_inference_evidence(
        "acme", "session-target", limit=1
    )
    assert join_row.tool_call_ids == ("tool-target",)
    with pytest.raises(ValueError, match="exceeds the reconciliation limit"):
        store.read_inference_call_reconciliation("acme", "session-target", limit=0)
    with pytest.raises(ValueError, match="exceeds the compatibility limit"):
        store.read_compatibility_inference_evidence("acme", "session-target", limit=0)


def test_postgres_compatibility_edits_project_join_fields_for_one_session(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    for session in ("session-target", "session-other"):
        store.store_edit_observation(
            _observation(
                observation_id=session,
                session_id=session,
                call_ref_kind="tool_call",
                call_ref_id=f"tool-{session}",
            )
        )
    [edit] = store.read_compatibility_edits("acme", "session-target", limit=1)
    assert edit.call_ref_id == "tool-session-target"
    with pytest.raises(ValueError, match="exceeds the compatibility limit"):
        store.read_compatibility_edits("acme", "session-target", limit=0)


def test_postgres_bulk_quarantine_rolls_back_on_database_failure(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    for fact_id in ("inference-a", "inference-b"):
        store.store_inference_call(
            _inference_call(inference_call_id=fact_id, model_call_id=fact_id)
        )
    with postgres_engine.begin() as connection:
        connection.execute(
            text(
                "CREATE FUNCTION fail_second_quarantine() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN "
                "IF NEW.fact_id = 'inference-b' THEN "
                "RAISE EXCEPTION 'forced quarantine failure'; END IF; "
                "RETURN NEW; END $$"
            )
        )
        connection.execute(
            text(
                "CREATE TRIGGER fail_second_quarantine BEFORE INSERT "
                "ON fact_quarantine FOR EACH ROW "
                "EXECUTE FUNCTION fail_second_quarantine()"
            )
        )
    try:
        with pytest.raises(DBAPIError, match="forced quarantine failure"):
            store.quarantine_inference_calls_where("acme", reason="incident")
        assert store.read_quarantine_log("acme") == []
        assert len(store.read_inference_calls("acme")) == 2
    finally:
        with postgres_engine.begin() as connection:
            connection.execute(
                text("DROP TRIGGER fail_second_quarantine ON fact_quarantine")
            )
            connection.execute(text("DROP FUNCTION fail_second_quarantine()"))


def test_postgres_inference_call_redacts_long_labels_and_truncated_values(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    secret = "synthetic0123456789"
    call = _inference_call(
        input_messages=[
            InferenceMessage(
                role="user",
                parts=[TextPart(content=f"A_B_C_D_E_F_G_H_I_API_KEY={secret}")],
            )
        ],
        raw={"arguments": '"authorization":"' + secret + '\\"tail\nnext line'},
    )

    assert store.store_inference_call(call)
    [retained] = store.read_inference_calls("acme")

    assert retained.input_messages[0].parts[0].content == (
        f"A_B_C_D_E_F_G_H_I_API_KEY={REDACTION_MARKER}"
    )
    assert retained.raw == {
        "arguments": f'"authorization":"{REDACTION_MARKER}\nnext line'
    }
    assert secret not in retained.model_dump_json()


def test_postgres_content_fact_writes_apply_basic_redaction(postgres_engine) -> None:
    store = FactStore(postgres_engine)
    credential = "sk-proj-abcdefghijklmnopqrstuvwxyz"
    store.store_decision(_decision(raw={"authorization": f"Bearer {credential}"}))
    store.store_edit_observation(
        _observation(
            applied_text=f"Authorization: Bearer {credential}",
            raw={"token": credential},
        )
    )
    store.store_rejected_edit(
        _rejected_edit(
            proposed=f"Authorization: Bearer {credential}",
            raw={"token": credential},
        )
    )
    store.store_retry_linkage(_retry_linkage(raw={"token": credential}))
    store.store_ci_outcome(_ci_outcome(raw={"token": credential}))

    serialized = repr(
        (
            store.read_decisions("acme")[0].model_dump(),
            store.read_edit_observations("acme")[0].model_dump(),
            store.read_rejected_edits("acme")[0].model_dump(),
            store.read_retry_linkages("acme")[0].model_dump(),
            store.read_ci_outcomes("acme")[0].model_dump(),
        )
    )
    assert credential not in serialized
    assert REDACTION_MARKER in serialized


def test_postgres_concurrent_quarantine_release_visibility_follows_revision(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    call = _inference_call()
    store.store_inference_call(call)
    barrier = Barrier(2)

    def append(action: QuarantineAction) -> None:
        barrier.wait()
        worker = FactStore(postgres_engine)
        if action is QuarantineAction.QUARANTINE:
            worker.quarantine_fact(
                "acme", FactTable.INFERENCE_CALLS, call.inference_call_id, reason="q"
            )
        else:
            worker.release_fact(
                "acme", FactTable.INFERENCE_CALLS, call.inference_call_id, reason="r"
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(
            executor.map(
                append, (QuarantineAction.QUARANTINE, QuarantineAction.RELEASE)
            )
        )

    log = store.read_quarantine_log("acme")
    assert store.quarantine_revision("acme") == 2
    expected_visible = log[-1].action is QuarantineAction.RELEASE
    assert bool(store.read_inference_calls("acme")) is expected_visible


def test_postgres_read_snapshot_is_read_only_repeatable_and_reentrant(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    first = _inference_call(inference_call_id="inference-first", model_call_id="first")
    second = _inference_call(
        inference_call_id="inference-second", model_call_id="second"
    )
    store.store_inference_call(first)
    checked_out_before = postgres_engine.pool.checkedout()

    with store.read_snapshot() as outer:
        assert postgres_engine.pool.checkedout() == checked_out_before + 1
        assert outer.read_inference_calls("acme") == [first]
        assert outer.quarantine_revision("acme") == 0
        with outer.read_snapshot() as inner:
            assert inner is outer
            store.store_inference_call(second)
            store.quarantine_fact(
                "acme",
                FactTable.INFERENCE_CALLS,
                first.inference_call_id,
                reason="concurrent incident",
            )
            assert inner.read_inference_calls("acme") == [first]
            assert inner.quarantine_revision("acme") == 0
        with pytest.raises(DBAPIError):
            outer._connection.execute(text("INSERT INTO sessions DEFAULT VALUES"))

    assert postgres_engine.pool.checkedout() == checked_out_before
    assert store.read_inference_calls("acme") == [second]
    assert store.quarantine_revision("acme") == 1


def test_postgres_read_snapshot_releases_connection_after_caller_failure(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    checked_out_before = postgres_engine.pool.checkedout()

    with pytest.raises(RuntimeError, match="caller failed"):
        with store.read_snapshot():
            raise RuntimeError("caller failed")

    assert postgres_engine.pool.checkedout() == checked_out_before


def test_postgres_snapshot_projections_do_not_hydrate_omitted_text(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    call = _inference_call()
    store.store_inference_call(call)
    with postgres_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE inference_calls SET raw = '1', "
                'input_messages = \'{"not": "messages"}\''
            )
        )

    with store.read_snapshot() as snapshot:
        [summary] = snapshot.read_inference_call_summaries("acme")
        [candidate] = snapshot.read_attribution_candidates(
            "acme", observed_between=(T0 - timedelta(minutes=1), T0)
        )

    assert summary.inference_call_id == call.inference_call_id
    assert summary.model == call.model
    assert not hasattr(summary, "raw")
    assert not hasattr(summary, "input_messages")
    assert candidate.output_messages == call.output_messages
    assert not hasattr(candidate, "raw")
    assert not hasattr(candidate, "input_messages")


def test_postgres_attribution_candidates_reject_limit_overflow(
    postgres_store,
) -> None:
    postgres_store.store_inference_call(_inference_call(inference_call_id="first"))
    postgres_store.store_inference_call(
        _inference_call(inference_call_id="second", model_call_id="model-second")
    )

    with postgres_store.read_snapshot() as snapshot:
        with pytest.raises(ValueError, match="Attribution candidate cohort exceeds 1"):
            snapshot.read_attribution_candidates(
                "acme",
                observed_between=(T0 - timedelta(minutes=1), T0),
                limit=1,
            )


def test_postgres_inference_summaries_enforce_cohort_bounds_and_limit(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    for call_id, observed_at in (
        ("before", T0 - timedelta(days=2)),
        ("inside-a", T0),
        ("inside-b", T0 + timedelta(hours=1)),
        ("after", T0 + timedelta(days=2)),
    ):
        store.store_inference_call(
            _inference_call(
                inference_call_id=call_id,
                model_call_id=call_id,
                observed_at=observed_at,
            )
        )

    with store.read_snapshot() as snapshot:
        rows = snapshot.read_inference_call_summaries(
            "acme",
            observed_between=(T0, T0 + timedelta(days=1)),
            limit=2,
        )
        with pytest.raises(ValueError, match="Inference call cohort exceeds 1"):
            snapshot.read_inference_call_summaries(
                "acme",
                observed_between=(T0, T0 + timedelta(days=1)),
                limit=1,
            )

    assert [row.inference_call_id for row in rows] == ["inside-a", "inside-b"]


def test_postgres_snapshot_exact_id_read_hydrates_only_requested_facts(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    first = _inference_call(inference_call_id="inference-a", model_call_id="a")
    second = _inference_call(inference_call_id="inference-b", model_call_id="b")
    store.store_inference_call(second)
    store.store_inference_call(first)

    with store.read_snapshot() as snapshot:
        assert snapshot.read_inference_calls(
            "acme", inference_call_ids={first.inference_call_id}
        ) == [first]
        assert snapshot.read_inference_calls("acme", inference_call_ids=set()) == []


def test_raw_free_session_reads_respect_report_bounds(postgres_engine):
    store = FactStore(postgres_engine)
    for i in (1, 2):
        fields = dict(
            session_id=f"session-{i}",
            call_id=f"call-{i}",
            captured_at=T0 + timedelta(seconds=i),
        )
        store.store_decision(_decision(decision_id=f"d-{i}", **fields))
        store.store_edit_observation(_observation(observation_id=f"o-{i}", **fields))

    with store.read_snapshot() as snapshot:
        for read in (
            snapshot.read_decisions,
            snapshot.read_edit_observations,
        ):
            assert len(read("acme", include_raw=False)) == 2
            assert read("acme", include_raw=False, session_ids=set()) == []
            assert read("acme", include_raw=False, captured_through=T0) == []
            [first] = read(
                "acme",
                include_raw=False,
                captured_through=T0 + timedelta(seconds=1),
                limit=1,
            )
            assert first.session_id == "session-1"
            [second] = read(
                "acme", include_raw=False, session_ids={"session-2"}, limit=1
            )
            assert second.session_id == "session-2"
            with pytest.raises(store_module.OperationalReportLimitExceeded):
                read("acme", include_raw=False, limit=1)


def test_postgres_snapshot_derivation_projections_omit_unused_raw(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    call = _inference_call()
    decision = _decision()
    observation = _observation()
    outcome = _ci_outcome()
    store.store_inference_call(call)
    store.store_decision(decision)
    store.store_edit_observation(observation)
    store.store_ci_outcome(outcome)
    with postgres_engine.begin() as connection:
        for table in (
            "inference_calls",
            "developer_decisions",
            "edit_observations",
            "ci_outcomes",
        ):
            connection.execute(text(f"UPDATE {table} SET raw = '1'"))

    statements = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    with store.read_snapshot() as snapshot:
        event.listen(snapshot._connection, "before_cursor_execute", capture)
        [call_summary] = snapshot.read_inference_call_summaries("acme")
        [rollout_call] = snapshot.read_inference_calls("acme", include_raw=False)
        [projected_decision] = snapshot.read_decisions("acme", include_raw=False)
        [projected_observation] = snapshot.read_edit_observations(
            "acme", include_raw=False
        )
        [projected_outcome] = snapshot.read_ci_outcomes("acme", include_raw=False)

    # A joined read names every column in its subquery; only the outer list is read.
    assert all(".raw" not in sql.partition("FROM")[0] for sql in statements)
    assert call_summary.gateway_provider is GatewayProvider.LITELLM
    assert rollout_call.input_messages == call.input_messages
    assert rollout_call.output_messages == call.output_messages
    assert rollout_call.gateway_provider is GatewayProvider.LITELLM
    assert projected_decision.decision_id == decision.decision_id
    assert projected_decision.agent_harness is AgentHarness.CLAUDE_CODE
    assert projected_decision.interaction_mode is InteractionMode.AGENT
    assert projected_observation.applied_text == observation.applied_text
    assert projected_observation.agent_harness is AgentHarness.CODEX
    assert projected_outcome.outcome_id == outcome.outcome_id
    assert projected_outcome.provider is CIProvider.GITHUB_ACTIONS
    assert projected_outcome.result is CIResult.ERROR
    assert all(
        row.raw == {}
        for row in (
            rollout_call,
            projected_decision,
            projected_observation,
            projected_outcome,
        )
    )


def test_postgres_snapshot_exposes_complete_fact_reads(postgres_engine) -> None:
    store = FactStore(postgres_engine)
    decision = _decision()
    observation = _observation()
    rejected = _rejected_edit()
    retry_linkage = _retry_linkage()
    outcome = _ci_outcome()
    push = _push()
    merge = _pull_request_merge()
    revision = _pull_request_revision()
    for write, fact in (
        (store.store_decision, decision),
        (store.store_edit_observation, observation),
        (store.store_rejected_edit, rejected),
        (store.store_retry_linkage, retry_linkage),
        (store.store_ci_outcome, outcome),
        (store.store_push, push),
        (store.store_pull_request_merge, merge),
        (store.store_pull_request_revision, revision),
    ):
        assert write(fact) is True

    with store.read_snapshot() as snapshot:
        assert snapshot.read_decisions("acme") == [decision]
        assert snapshot.read_edit_observations("acme") == [observation]
        assert snapshot.read_rejected_edits("acme") == [rejected]
        assert snapshot.read_retry_linkages("acme") == [retry_linkage]
        [stored_outcome] = snapshot.read_ci_outcomes("acme")
        assert stored_outcome == outcome
        assert snapshot.read_pushes("acme") == [push]
        assert snapshot.read_pull_request_merges("acme") == [merge]
        assert snapshot.read_pull_request_revisions("acme") == [revision]


def test_postgres_null_dedup_keys_follow_each_fact_types_contract(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    keyless = _inference_call(model_call_id=None)
    replay = keyless.model_copy(update={"inference_call_id": "inference-2"})

    # The inference dedup index is partial (model_call_id IS NOT NULL), so a
    # keyless call is never a redelivery of another keyless call.
    assert store.store_inference_call(keyless) is True
    assert store.store_inference_call(replay) is True
    assert store.read_inference_calls("acme") == [keyless, replay]

    # A dated decision on a named file has a key without a call reference.
    assert store.store_decision(_decision(call_ref_kind=None, call_ref_id=None)) is True
    assert (
        store.store_decision(
            _decision(decision_id="decision-2", call_ref_kind=None, call_ref_id=None)
        )
        is False
    )


def test_postgres_reads_sessions_and_counts_are_org_scoped(postgres_engine) -> None:
    store = FactStore(postgres_engine)
    assert store.store_inference_call(_inference_call()) is True
    assert (
        store.store_inference_call(
            _inference_call(
                inference_call_id="inference-other",
                org_id="other",
                model_call_id="model-call-2",
            )
        )
        is True
    )
    assert store.store_rejected_edit(_rejected_edit()) is True
    assert (
        store.store_rejected_edit(
            _rejected_edit(rejection_id="rejection-other", org_id="other")
        )
        is True
    )

    assert store.read_inference_calls("other-org") == []
    assert [call.org_id for call in store.read_inference_calls("acme")] == ["acme"]
    assert [call.org_id for call in store.read_inference_calls("other")] == ["other"]
    assert len(store.read_rejected_edits("acme")) == 1
    assert len(store.read_rejected_edits("other")) == 1
    assert store.count_sessions("acme") == 2
    assert store.count_sessions("other") == 2
    assert {session.org_id for session in store.read_sessions("acme")} == {"acme"}


def test_postgres_push_reads_bound_capture_window_and_cardinality(
    postgres_store,
) -> None:
    before = _push(push_id="before", captured_at=T0 - timedelta(seconds=1))
    inside = _push(
        push_id="inside",
        ref="refs/heads/inside",
        after_sha="b" * 40,
        captured_at=T0,
    )
    upper = _push(
        push_id="upper",
        ref="refs/heads/upper",
        after_sha="c" * 40,
        captured_at=T0 + timedelta(hours=1),
    )
    for push in (upper, before, inside):
        postgres_store.store_push(push)

    assert postgres_store.read_pushes(
        "acme",
        captured_between=(T0, T0 + timedelta(hours=1)),
        limit=1,
    ) == [inside]
    with pytest.raises(ValueError, match="exceeds 1"):
        postgres_store.read_pushes("acme", limit=1)


def test_postgres_push_gc_iteration_is_keyset_bounded_and_quarantine_aware(
    postgres_engine,
) -> None:
    store = FactStore(postgres_engine)
    pushes = [
        _push(
            push_id=f"push-{index}",
            ref=f"refs/heads/branch-{index}",
            after_sha=f"{index + 1:x}" * 40,
            captured_at=T0 + timedelta(minutes=index),
        )
        for index in range(5)
    ]
    for push in reversed(pushes):
        store.store_push(push)
    store.quarantine_fact(
        "acme", FactTable.PUSHES, pushes[2].push_id, reason="exclude from GC"
    )

    with store.read_snapshot() as snapshot:
        rows = list(snapshot.iter_push_gc_rows("acme", batch_size=2))

    assert [(row.repo, row.captured_at) for row in rows] == [
        (push.repo, push.captured_at) for push in pushes if push is not pushes[2]
    ]
    assert all(
        row.ref is None and not hasattr(row, "raw") and not hasattr(row, "clone_url")
        for row in rows
    )
    with store.read_snapshot() as snapshot:
        with pytest.raises(ValueError, match="batch_size"):
            list(snapshot.iter_push_gc_rows("acme", batch_size=0))


def test_quarantine_reasons_are_native_text(postgres_store, postgres_engine) -> None:
    store = postgres_store
    store.store_inference_call(_inference_call(inference_call_id="call-1"))
    for write, reason in (
        (store.quarantine_fact, '"quoted" é'),
        (store.release_fact, "verified"),
    ):
        write("acme", FactTable.INFERENCE_CALLS, "call-1", reason=reason)
    assert (
        store.quarantine_inference_calls_where(
            "acme", session_id="session-inference", reason="incident"
        )
        == 1
    )
    expected = ['"quoted" é', "verified", "incident"]
    assert [record.reason for record in store.read_quarantine_log("acme")] == expected
    with postgres_engine.connect() as connection:
        stored = connection.scalars(
            text("SELECT reason FROM fact_quarantine ORDER BY quarantine_revision")
        ).all()
    assert stored == expected


def test_count_fact_inventory_runs_in_one_sql_statement(
    postgres_store, postgres_engine
) -> None:
    postgres_store.store_inference_call(_inference_call(inference_call_id="inv-call-1"))
    postgres_store.store_push(_push(push_id="inv-push-1"))
    postgres_store.quarantine_fact(
        "acme", FactTable.INFERENCE_CALLS, "inv-call-1", reason="audit"
    )
    statements: list[str] = []

    def record(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(postgres_engine, "before_cursor_execute", record)
    try:
        inventory = postgres_store.count_fact_inventory("acme")
    finally:
        event.remove(postgres_engine, "before_cursor_execute", record)
    assert len(statements) == 1
    assert inventory["sessions"] == 0
    assert inventory["quarantine_revision"] >= 1
    assert inventory["tables"]["inference_calls"] == {"total": 1, "visible": 0}
    assert inventory["tables"]["pushes"] == {"total": 1, "visible": 1}


def test_session_dossier_timeline_coalesces_visible_tables(
    postgres_store, postgres_engine
) -> None:
    call = _inference_call(inference_call_id="tl-call-1", session_id="tl-session")
    decision = _decision(decision_id="tl-dec-1", session_id="tl-session")
    postgres_store.store_inference_call(call)
    postgres_store.store_decision(decision)
    statements: list[str] = []

    def record(connection, cursor, statement, parameters, context, executemany):
        if not statement.lstrip().upper().startswith(("SET ", "SELECT SET_CONFIG")):
            statements.append(statement)

    event.listen(postgres_engine, "before_cursor_execute", record)
    try:
        dossier = postgres_store.read_session_dossier("acme", "tl-session")
    finally:
        event.remove(postgres_engine, "before_cursor_execute", record)
    assert dossier is not None
    assert [row.fact_id for row in dossier.timeline] == ["tl-dec-1", "tl-call-1"]
    assert all(row.occurred_at == T0 for row in dossier.timeline)
    timeline_queries = [sql for sql in statements if "json_build_array" in sql]
    assert len(timeline_queries) == 1
    assert "rejected_edits" not in timeline_queries[0]
    assert "retry_linkages" not in timeline_queries[0]


@pytest.mark.parametrize(
    "method", [name for name in dir(FactStore) if name.startswith("store_")]
)
def test_view_requiring_a_source_refuses_every_unsourced_write(method: str) -> None:
    offline = FactStore(create_engine("postgresql+psycopg://"))
    with pytest.raises(ValueError, match="verified source"):
        getattr(offline.requiring_source(), method)(object())
    assert offline._source_required is False


def _session_examples(postgres_store):
    owned = {
        kind
        for kind, table in store_module._STORED_TABLES.items()
        if "session_id" in table.c
    }
    assert set(store_module._SESSION_FACT_TABLE_ORDER) == owned
    examples = {
        FactTable.INFERENCE_CALLS: (
            postgres_store.store_inference_call,
            _inference_call(),
        ),
        FactTable.DEVELOPER_DECISIONS: (postgres_store.store_decision, _decision()),
        FactTable.EDIT_OBSERVATIONS: (
            postgres_store.store_edit_observation,
            _observation(),
        ),
        FactTable.REJECTED_EDITS: (
            postgres_store.store_rejected_edit,
            _rejected_edit(),
        ),
        FactTable.RETRY_LINKAGES: (
            postgres_store.store_retry_linkage,
            _retry_linkage(),
        ),
        FactTable.VENDOR_RETENTION_OBSERVATIONS: (
            postgres_store.store_vendor_retention_observation,
            _vendor_retention(),
        ),
        FactTable.TOOL_CALL_OBSERVATIONS: (
            postgres_store.store_tool_call_observation,
            _tool_call(),
        ),
        FactTable.COMPUTE_ALLOCATIONS: (
            postgres_store.store_compute_allocation,
            _compute_allocation(),
        ),
        FactTable.SESSION_COMMIT_OBSERVATIONS: (
            postgres_store.store_session_commit_observation,
            _session_commit_observation(),
        ),
    }
    assert examples.keys() == owned
    return examples


def test_session_coverage_matches_every_session_owned_fact(postgres_store):
    examples = _session_examples(postgres_store)
    for kind, (write, fact) in examples.items():
        table = store_module._STORED_TABLES[kind]
        assert any(
            list(index.columns.keys())[:3] == ["org_id", "session_id", "captured_at"]
            for index in table.indexes
        ), kind
        assert write(fact)
        [record] = postgres_store.read_sessions("acme")
        assert record.first_observed_at == record.last_observed_at == fact.captured_at
        assert record.user_id == getattr(fact, "user_id", None)
        assert not record.user_id_conflict
        dossier = postgres_store.read_session_dossier("acme", fact.session_id)
        assert dossier.coverage[kind.value].visible == 1
        inventory = postgres_store.count_session_fact_inventory("acme", fact.session_id)
        assert inventory[kind.value] == {"total": 1, "visible": 1}
        assert postgres_store.read_evidence_inventory("acme", fact.session_id).found
        key = getattr(fact, store_module._FACT_PRIMARY_KEYS[kind].name)
        postgres_store.quarantine_fact("acme", kind, key, reason="review")
        assert postgres_store.read_sessions("acme") == []
        assert postgres_store.count_fact_inventory("acme")["sessions"] == 0
        assert postgres_store.read_session_dossier("acme", fact.session_id) is None
        assert not postgres_store.read_evidence_inventory("acme", fact.session_id).found
        audit = postgres_store.read_session_dossier(
            "acme", fact.session_id, include_quarantined=True
        )
        assert audit.coverage[kind.value].quarantined == 1
    assert len(postgres_store.read_sessions("acme", include_quarantined=True)) == len(
        examples
    )


def test_session_conflict_reverses_only_in_next_snapshot(postgres_store):
    postgres_store.store_decision(_decision())
    call = _inference_call(
        session_id="session-1", user_id="different", captured_at=T0 - timedelta(days=1)
    )
    postgres_store.store_inference_call(call)
    with postgres_store.read_snapshot() as snapshot:
        [before] = snapshot.read_sessions("acme")
        assert before.user_id is None and before.user_id_conflict
        assert before.first_observed_at == call.captured_at
        assert before.last_observed_at == T0
        postgres_store.quarantine_fact(
            "acme", FactTable.INFERENCE_CALLS, call.inference_call_id, reason="review"
        )
        assert snapshot.read_sessions("acme") == [before]
        assert snapshot.quarantine_revision("acme") == 0
    [after] = postgres_store.read_sessions("acme")
    assert after.user_id == "developer-1" and not after.user_id_conflict
    assert after.first_observed_at == after.last_observed_at == T0
    assert postgres_store.read_sessions("acme", include_quarantined=True) == [before]


@pytest.mark.serial
def test_session_summary_plans(postgres_store, postgres_engine):
    """Exercise real dossier and inventory SQL with a selective tenant."""
    examples = _session_examples(postgres_store)
    for org, size in (("acme", 100), ("other", 10000)):
        for kind, (write, fact) in examples.items():
            table = store_module._STORED_TABLES[kind]
            pk = store_module._FACT_PRIMARY_KEYS[kind].name
            assert write(
                fact.model_copy(update={pk: org, "org_id": org, "session_id": "seed"})
            )
            columns = [c.name for c in table.c if c.computed is None]
            values = [
                f"{name} || i" if name in (pk, "session_id", "model_call_id") else name
                for name in columns
            ]
            with postgres_engine.begin() as connection:
                connection.exec_driver_sql(
                    f"INSERT INTO {table.name} ({', '.join(columns)}) "
                    f"SELECT {', '.join(values)} FROM {table.name}, generate_series(1, %s) i "
                    f"WHERE {pk} = %s",
                    (size, org),
                )
                connection.exec_driver_sql(f"ANALYZE {table.name}")
        with postgres_engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO sessions SELECT %s, 'seed' || i FROM generate_series(1, %s) i "
                "ON CONFLICT DO NOTHING",
                (org, size),
            )
    postgres_store.quarantine_fact(
        "acme", FactTable.INFERENCE_CALLS, "acme2", reason="review"
    )
    queries = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        if "session_facts" in statement:
            queries.append((statement, parameters))

    event.listen(postgres_engine, "before_cursor_execute", capture)
    try:
        cutoff = T0 + timedelta(minutes=1)
        assert postgres_store.read_session_dossier("acme", "seed1", as_of=cutoff)
        assert len(postgres_store.read_sessions("acme", as_of=cutoff)) == 101
    finally:
        event.remove(postgres_engine, "before_cursor_execute", capture)
    assert len(queries) == 2
    with postgres_engine.connect() as connection:
        for name, (statement, parameters) in zip(
            ("dossier", "inventory"), queries, strict=True
        ):
            rows = (
                connection.exec_driver_sql(
                    "EXPLAIN (ANALYZE, BUFFERS, TIMING OFF) " + statement, parameters
                )
                .scalars()
                .all()
            )
            for kind in examples:
                assert any(
                    f" on {kind.value} " in line
                    and (
                        "Index Scan" in line
                        or "Index Only Scan" in line
                        or "Bitmap Heap Scan" in line
                    )
                    for line in rows
                ), (name, kind, rows)


@pytest.mark.serial
def test_discovery_stops_at_the_first_visible_fact(postgres_store, postgres_engine):
    """A long Session costs an index probe, not a scan of its Facts."""
    size = 5000
    postgres_store.store_decision(_decision(decision_id="long", session_id="long"))
    table = store_module._STORED_TABLES[FactTable.DEVELOPER_DECISIONS]
    names = [column.name for column in table.c if column.computed is None]
    values = [
        f"{name} || i" if name in ("decision_id", "call_ref_id") else name
        for name in names
    ]
    with postgres_engine.begin() as connection:
        connection.exec_driver_sql(
            f"INSERT INTO developer_decisions ({', '.join(names)}) "
            f"SELECT {', '.join(values)} FROM developer_decisions, "
            f"generate_series(1, {size}) i"
        )
        connection.exec_driver_sql("ANALYZE developer_decisions")
    queries = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        if "requested_sessions" in statement:
            queries.append((statement, parameters))

    event.listen(postgres_engine, "before_cursor_execute", capture)
    try:
        with postgres_store.read_snapshot() as snapshot:
            with snapshot.stream_context_discovery_source(
                "acme", {"long", "absent"}
            ) as (metadata, items):
                assert list(items) == []
    finally:
        event.remove(postgres_engine, "before_cursor_execute", capture)
    assert [row.session_id for row in metadata.sessions] == ["long"]
    assert len(queries) == 2

    def rows_read(node):
        own = 0
        if node.get("Relation Name") == "developer_decisions":
            own = node["Actual Loops"] * (
                node["Actual Rows"] + node.get("Rows Removed by Filter", 0)
            )
        return own + sum(map(rows_read, node.get("Plans", ())))

    with postgres_engine.connect() as connection:
        for statement, parameters in queries:
            [plan] = connection.exec_driver_sql(
                "EXPLAIN (ANALYZE, FORMAT JSON) " + statement, parameters
            ).scalar_one()
            assert rows_read(plan["Plan"]) < 10
