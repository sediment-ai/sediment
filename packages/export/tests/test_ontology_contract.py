# SPDX-License-Identifier: AGPL-3.0-or-later
"""Passing cross-phase controls for the current evidence model."""

import json
from random import Random

import pytest
from sediment_core import DeveloperDecision, FactTable
from sediment_derive import MirrorManager
from sediment_export import build_derived_bundle
from sediment_export.bounded_training import project_training_bundle
from sediment_export.derived_bundle import DerivationScope
from sediment_export.jsonl import write_jsonl

from packages.export.tests.ontology_fixtures import CUTOFF, START, deliver


@pytest.fixture()
def replay(postgres_store_factory, tmp_path_factory):
    def load(facts):
        _, store = postgres_store_factory()
        mirrors = MirrorManager(tmp_path_factory.mktemp("mirrors"))
        deliver(store, mirrors, facts)
        return store, mirrors, _snapshot(store, mirrors, "alpha")

    return load


def _snapshot(store, mirrors, org):
    bundle = build_derived_bundle(
        store, mirrors, org, scope=DerivationScope(since=START, until=CUTOFF)
    )
    assert bundle.as_of == CUTOFF
    for row in (*bundle.attributed_completions, *bundle.rollouts):
        assert row.provenance.quarantine_revision == bundle.quarantine_revision
    return bundle


def _evidence(bundle):
    """Compare source relationships independently of receipt and revision metadata."""
    return (
        bundle.inference_call_identities,
        bundle.repository_identities,
        [
            (
                row.org_id,
                row.session_id,
                row.inference_call_id,
                row.repository_identity,
                row.source_push_id,
                row.commit_sha,
                row.file_path,
                row.attribution_source,
                tuple(d.model_dump(exclude={"captured_at"}) for d in row.decisions),
                tuple(o.outcome_id for o in row.ci_outcomes),
                tuple(o.observation_id for o in row.session_commit_observations),
            )
            for row in bundle.attributed_completions
        ],
        [
            (
                rollout.session_id,
                rollout.commits,
                [
                    [
                        (
                            turn.inference_call_id,
                            tuple(d.decision_id for d in turn.decisions),
                        )
                        for turn in segment
                    ]
                    for segment in rollout.segments
                ],
            )
            for rollout in bundle.rollouts
        ],
        bundle.skipped,
        bundle.excluded,
        bundle.fragmented,
    )


def _training(bundle, mirrors, directory):
    directory.mkdir()
    outputs = {}
    for objective in ("sft", "dpo", "diff-sft"):
        path = directory / f"{objective}.jsonl"
        with project_training_bundle(
            bundle, objective=objective, mirrors=mirrors
        ) as result:
            write_jsonl(result.rows, path, split_enabled=False)
            outputs[objective] = path.read_bytes(), dict(result.skipped)
    return outputs


def _receipts(store):
    return tuple(
        d.captured_at
        for d in sorted(
            store.read_decisions("alpha", captured_through=CUTOFF),
            key=lambda d: d.decision_id,
        )
    )


def test_replay_preserves_evidence_and_training(ontology_facts, replay, tmp_path):
    store, mirrors, original = replay(ontology_facts)
    receipts = _receipts(store)
    assert len(receipts) == 2 and receipts[0] != receipts[1]
    swapped = dict(zip(receipts, reversed(receipts), strict=True))
    changed = [
        fact.model_copy(update={"captured_at": swapped[fact.captured_at]})
        if isinstance(fact, DeveloperDecision) and fact.org_id == "alpha"
        else fact
        for fact in ontology_facts
    ]
    Random(611).shuffle(changed)
    fresh, new_mirrors, repeated = replay(changed)
    assert _receipts(fresh) == receipts[::-1]
    assert original.quarantine_revision == repeated.quarantine_revision == 0
    assert _evidence(original) == _evidence(repeated)

    outputs = _training(original, mirrors, tmp_path / "original")
    assert outputs == _training(repeated, new_mirrors, tmp_path / "repeated")
    sft, reasons = outputs["sft"]
    assert reasons["explicit_reject"] == 1
    assert json.loads(sft)["metadata"]["completion_id"] == "recursive"
    pair = json.loads(outputs["dpo"][0])["metadata"]
    assert (pair["chosen_completion_id"], pair["rejected_completion_id"]) == (
        "recursive",
        "alternative",
    )
    diff = json.loads(outputs["diff-sft"][0])
    assert diff["metadata"]["source_ids"]["decision_ids"] == ["decision-recursive"]
    patch = diff["completion"][0]["content"]
    assert "+++ b/fibonacci.py" in patch and "+++ b/test_fibonacci.py" in patch


def test_qualified_sources_and_tenant_isolation(
    ontology_facts, ontology_history, replay
):
    store, mirrors, alpha = replay(ontology_facts)
    beta = _snapshot(store, mirrors, "beta")
    assert {
        (c.org_id, c.session_id, c.inference_call_id) for c in alpha.inference_calls
    } == {("alpha", "one", "recursive"), ("alpha", "one", "alternative")}
    assert {
        (c.org_id, c.session_id, c.inference_call_id) for c in beta.inference_calls
    } == {("beta", "two", "independent")}
    assert len(alpha.attributed_completions) == 3
    source = [
        row
        for row in alpha.attributed_completions
        if row.commit_sha == ontology_history.source
    ]
    assert sorted(row.file_path for row in source) == [
        "fibonacci.py",
        "test_fibonacci.py",
    ]
    for row in source:
        assert row.inference_call_id == "recursive"
        assert row.repository_identity.repository_id == "101"
        assert row.source_push_id == "both"
        assert [o.observation_id for o in row.session_commit_observations] == ["note"]
        assert [o.outcome_id for o in row.ci_outcomes] == ["green"]
    [declined] = [
        row
        for row in alpha.attributed_completions
        if row.commit_sha == ontology_history.head
    ]
    [accepted] = beta.attributed_completions
    assert accepted.commit_sha == declined.commit_sha
    [reject] = declined.decisions
    [accept] = accepted.decisions
    assert reject.call_id == accept.call_id == "shared"
    assert not reject.accepted and accept.accepted
    assert (reject.decision_id, accept.decision_id) == (
        "decision-alternative",
        "decision-independent",
    )


def test_changed_decision_identity_breaks_replay(ontology_facts, replay):
    _, _, original = replay(ontology_facts)
    changed = [
        fact.model_copy(update={"decision_id": "replacement"})
        if isinstance(fact, DeveloperDecision)
        and fact.decision_id == "decision-recursive"
        else fact
        for fact in ontology_facts
    ]
    _, _, substituted = replay(changed)
    assert original.inference_call_identities == substituted.inference_call_identities
    assert len(original.attributed_completions) == len(
        substituted.attributed_completions
    )
    assert _evidence(original) != _evidence(substituted)


def test_restored_evidence_is_independent_of_revision_allocation(
    ontology_facts, replay
):
    restored = []
    for tenants in (("alpha",), ("beta", "alpha")):
        store, mirrors, before = replay(ontology_facts)
        for org in tenants:
            decision = (
                "decision-recursive" if org == "alpha" else "decision-independent"
            )
            store.quarantine_fact(
                org, FactTable.DEVELOPER_DECISIONS, decision, reason="review"
            )
            if org == "alpha":
                hidden = _snapshot(store, mirrors, org)
                assert _evidence(hidden) != _evidence(before)
            store.release_fact(
                org, FactTable.DEVELOPER_DECISIONS, decision, reason="cleared"
            )
        after = _snapshot(store, mirrors, "alpha")
        assert after.quarantine_revision > before.quarantine_revision
        assert _evidence(after) == _evidence(before)
        restored.append(after)
    first, second = restored
    assert first.quarantine_revision != second.quarantine_revision
    assert _evidence(first) == _evidence(second)
