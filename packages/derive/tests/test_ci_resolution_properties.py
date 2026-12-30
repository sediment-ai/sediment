# SPDX-License-Identifier: AGPL-3.0-or-later
"""Resolve generated provider histories before scrambling their delivery."""

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta

from hypothesis import example, given, settings, strategies as st

from sediment_core import CIOutcome, CIProvider, CIResult, ForgeProvider
from sediment_derive import build_repository_context, derive_ci_resolution_result
from sediment_derive.ci_resolution import CIResolutionPolicy, CommitVerdictPolicy
from sediment_derive.repository_identity import repository_identity_evidence_of

BASE = datetime(2026, 1, 1, tzinfo=UTC)
SHA = "a" * 40
BINARY = (CIResult.PASSED, CIResult.FAILED)
POLICIES = (
    CIResolutionPolicy(),
    CIResolutionPolicy(
        clean_reliability=0.8,
        suspected_flake_reliability=0.2,
        non_verdict_reliability=0.4,
        policy_version="test",
    ),
    CIResolutionPolicy(
        clean_reliability=0.8,
        suspected_flake_reliability=0.2,
        non_verdict_reliability=0.4,
        commit_verdict=CommitVerdictPolicy("any_failed_fails"),
        policy_version="test-any",
    ),
)


@st.composite
def _run(draw):
    results = draw(st.lists(st.sampled_from(CIResult), min_size=1, max_size=4))
    conflict = None
    if len(results) > 1:
        conflict = draw(
            st.sampled_from([None, None, "repository", "commit", "workflow", "branch"])
        )
    return draw(st.integers(1, 2)), conflict, draw(st.booleans()), results


@st.composite
def _population(draw):
    runs = draw(st.lists(_run(), min_size=1, max_size=4))
    size = sum(len(results) for *_, results in runs)
    times = draw(st.lists(st.integers(0, 10), min_size=size, max_size=size))
    # Draw identifiers separately so neither delivery nor ID order encodes retries.
    identifiers = draw(st.permutations(range(size)))
    return runs, times, identifiers, draw(st.permutations(range(size)))


def _facts(runs, times, identifiers):
    facts = []
    valid = defaultdict(list)
    for index, (repo, conflict, unnumbered, results) in enumerate(runs):
        history = []
        for position, result in enumerate(results):
            change = conflict if position == len(results) - 1 else None
            repository = 3 - repo if change == "repository" else repo
            attempt = None if unnumbered and position == 0 else 1 + 3 * position
            row = CIOutcome(
                org_id="acme",
                provider=CIProvider.GITHUB_ACTIONS,
                repository_provider=ForgeProvider.GITHUB,
                repository_host="github.com",
                repository_id=str(repository),
                repo=f"acme/repo-{repository}",
                commit_sha="b" * 40 if change == "commit" else SHA,
                branch="dev" if change == "branch" else "main",
                run_id=f"run-{index}",
                run_attempt=attempt,
                workflow_id="changed" if change == "workflow" else f"workflow-{index}",
                workflow_name=f"tests-{index}",
                outcome_id=f"outcome-{identifiers[len(facts)]}",
                result=result,
                provider_result=result.value,
                captured_at=BASE + timedelta(seconds=times[len(facts)]),
            )
            history.append(row)
            facts.append(row)
        if conflict is None:
            valid[str(repo)].append(history)
    return facts, valid


def _ids(rows):
    return tuple(sorted(r.outcome_id for r in rows))


def _check_commit(row, histories, policy):
    # Histories already follow provider order. A non-verdict caps reliability
    # even when it belongs to a workflow with no binary result at all.
    assert len(row.workflow_resolutions) == len(histories)
    selected = []
    neutral = []
    workflow_info = []
    for history in histories:
        (workflow,) = (
            w for w in row.workflow_resolutions if w.run_id == history[0].run_id
        )
        votes = [r for r in history if r.result in BINARY]
        others = [r for r in history if r.result not in BINARY]
        last = votes[-1] if votes else None
        flake = all(any(r.result == value for r in votes) for value in BINARY)
        limits = []
        if last:
            selected.append(last)
            limits.append(
                policy.suspected_flake_reliability
                if flake
                else policy.clean_reliability
            )
        if others:
            limits.append(policy.non_verdict_reliability)
        neutral.extend(others)
        workflow_info.append((last.result if last else None, min(limits), flake))
        assert workflow.source_outcome_ids == _ids(history)
        assert workflow.non_verdict_outcome_ids == _ids(others)
        assert workflow.verdict_outcome_id == (last.outcome_id if last else None)
        assert workflow.verdict == (last.result if last else None)
        assert workflow.suspected_flake is flake
        assert workflow.reliability == min(limits)

    consensus = {r.result for r in selected}
    expected_verdict = policy.commit_verdict.aggregate(consensus, disputed=False)
    assert row.source_outcome_ids == _ids(r for history in histories for r in history)
    assert row.verdict_outcome_ids == _ids(selected)
    assert row.non_verdict_outcome_ids == _ids(neutral)
    assert row.verdict == expected_verdict
    if expected_verdict is not None:
        contributing = [
            info for info in workflow_info if info[0] in (expected_verdict, None)
        ]
        assert row.reliability == min(info[1] for info in contributing)
        assert row.suspected_flake is any(info[2] for info in contributing)
    else:
        assert row.reliability is None
        assert row.suspected_flake is any(info[2] for info in workflow_info)
    return bool(consensus) and expected_verdict is None


@settings(max_examples=100, derandomize=True)
@given(_population())
@example(
    (
        [
            (1, None, True, [CIResult.FAILED, CIResult.PASSED, CIResult.ERROR]),
            (1, None, False, [CIResult.FAILED]),
            (2, None, False, [CIResult.PASSED]),
            (2, "repository", False, [CIResult.PASSED, CIResult.FAILED]),
        ],
        [5, 1, 0, 4, 3, 4, 2],
        [2, 6, 1, 0, 3, 5, 4],
        [3, 1, 6, 5, 4, 2, 0],
    )
)
def test_provider_histories(population):
    runs, times, identifiers, order = population
    facts, valid = _facts(runs, times, identifiers)
    context = build_repository_context(
        [repository_identity_evidence_of(r) for r in facts],
        (),
        "acme",
        as_of=BASE + timedelta(seconds=10),
    )
    for policy in POLICIES:
        result = derive_ci_resolution_result(facts, policy, repository_context=context)
        skips = Counter(
            "conflicting_run_identity" for _, conflict, _, _ in runs if conflict
        )
        assert sorted(
            r.repository_identity.repository_id for r in result.resolutions
        ) == sorted(valid)
        assert {
            (key.repository.identity.repository_id, key.commit_sha): _ids(outcomes)
            for key, outcomes in result.outcomes_by_commit.items()
        } == {
            (repo, SHA): _ids(r for history in histories for r in history)
            for repo, histories in valid.items()
        }
        for row in result.resolutions:
            repo = row.repository_identity.repository_id
            assert (row.repo, row.commit_sha) == (f"acme/repo-{repo}", SHA)
            if _check_commit(row, valid[repo], policy):
                skips["ambiguous_workflow_verdicts"] += 1
        assert result.skipped == skips
        for arrival in (facts[::-1], [facts[i] for i in order]):
            assert (
                derive_ci_resolution_result(arrival, policy, repository_context=context)
                == result
            )
