# SPDX-License-Identifier: AGPL-3.0-or-later
"""Synthetic evidence shared by the ontology contracts."""

from datetime import UTC, datetime, timedelta

from sediment_core import (
    CIOutcome,
    ComputeAllocation,
    DeveloperDecision,
    EditObservation,
    InferenceCall,
    PullRequestMerge,
    PullRequestRevision,
    Push,
    RejectedEdit,
    RepositoryRename,
    RetryLinkage,
    SessionCommitObservation,
    ToolCallObservation,
    VendorRetentionObservation,
)
from sediment_derive import MirrorManager

from packages.derive.tests.gitfixtures import FIB, FIB_TEST, ITERATIVE, OntologyHistory
from packages.export.tests.export_factories import inference_call, message

START = datetime(2026, 9, 12, 12, tzinfo=UTC)
CUTOFF = START + timedelta(minutes=6)
# Earlier than alpha's newest Fact, so a cross-tenant as_of read is visible.
BETA_AS_OF = CUTOFF - timedelta(seconds=30)
REPO = dict(
    repo="demo/math",
    repository_provider="github",
    repository_host="github.com",
    repository_id="101",
)


def scenario_facts(history: OntologyHistory):
    calls = []
    decisions = []
    for org, session, name, reference, output, path, accepted, minute in (
        ("alpha", "one", "recursive", "first", FIB + FIB_TEST, "fibonacci.py", True, 1),
        ("alpha", "one", "alternative", "shared", ITERATIVE, "iterative.py", False, 2),
        ("beta", "two", "independent", "shared", ITERATIVE, "iterative.py", True, 2),
    ):
        observed = START + timedelta(minutes=minute)
        calls.append(
            inference_call(
                name,
                org_id=org,
                session_id=session,
                model_call_id=reference,
                input_messages=[message("user", "Implement Fibonacci")],
                output=output,
                observed_at=observed,
            )
        )
        decisions.append(
            DeveloperDecision(
                decision_id=f"decision-{name}",
                org_id=org,
                session_id=session,
                user_id="dev",
                agent_harness="claude-code",
                interaction_mode="agent",
                file_path=path,
                call_ref_kind="model_call",
                call_ref_id=reference,
                verdict_kind=("explicit_accept" if accepted else "explicit_reject"),
                occurred_at=observed + timedelta(seconds=10),
                captured_at=START + timedelta(minutes=3, seconds=minute),
            )
        )
    # A second Decision on the same call. Its ID sorts before the first one's, while
    # its source time sorts after, so neither IDs nor receipts can stand in for it.
    recursive = decisions[0]
    decisions.append(
        recursive.model_copy(
            update=dict(
                decision_id="decision-added-test",
                file_path="test_fibonacci.py",
                occurred_at=recursive.occurred_at + timedelta(seconds=5),
                captured_at=START + timedelta(minutes=3, seconds=9),
            )
        )
    )
    push = Push(
        org_id="alpha",
        push_id="both",
        provider="github",
        **REPO,
        clone_url=str(history.remote),
        ref="refs/heads/main",
        before_sha=history.base,
        after_sha=history.head,
        captured_at=START + timedelta(minutes=5),
    )
    other = push.model_copy(
        update=dict(
            org_id="beta",
            push_id="last",
            before_sha=history.source,
            captured_at=BETA_AS_OF,
        )
    )
    observation = SessionCommitObservation(
        observation_id="note",
        org_id="alpha",
        session_id="one",
        **REPO,
        commit_sha=history.source,
        captured_at=push.captured_at,
    )
    check = dict(
        **REPO,
        org_id="alpha",
        provider="github_actions",
        workflow_id="tests",
        workflow_name="tests",
        branch="main",
        commit_sha=history.source,
        captured_at=CUTOFF,
    )
    passed = CIOutcome.model_validate(
        {**check, "outcome_id": "green", "run_id": "run-1", "result": "passed"}
    )
    # Same name and commit, different repository lifetime.
    reused = CIOutcome.model_validate(
        {
            **check,
            "outcome_id": "red",
            "run_id": "run-2",
            "repository_id": "202",
            "result": "failed",
        }
    )
    return (*calls, *decisions, push, other, observation, passed, reused)


def deliver(store, mirrors: MirrorManager, facts, *, allow_duplicates: bool = False):
    writers = {
        InferenceCall: store.store_inference_call,
        DeveloperDecision: store.store_decision,
        EditObservation: store.store_edit_observation,
        RejectedEdit: store.store_rejected_edit,
        RetryLinkage: store.store_retry_linkage,
        VendorRetentionObservation: store.store_vendor_retention_observation,
        ToolCallObservation: store.store_tool_call_observation,
        ComputeAllocation: store.store_compute_allocation,
        Push: store.store_push,
        SessionCommitObservation: store.store_session_commit_observation,
        CIOutcome: store.store_ci_outcome,
        PullRequestMerge: store.store_pull_request_merge,
        PullRequestRevision: store.store_pull_request_revision,
        RepositoryRename: store.store_repository_rename,
    }
    for fact in facts:
        inserted = writers[type(fact)](fact)
        if not allow_duplicates:
            assert inserted
        if isinstance(fact, Push):
            mirrors.ensure(fact)
