# SPDX-License-Identifier: AGPL-3.0-or-later
"""Passing cross-phase controls for the current evidence model."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from random import Random
from pathlib import Path
from sediment_capture import (
    parse_otlp_logs,
    parse_push,
    validate_native_events,
)
from threading import Barrier
from types import SimpleNamespace

import pytest
from sediment_core import (
    AttestationSource,
    CIOutcome,
    CIResult,
    DeveloperDecision,
    EditObservation,
    FactStore,
    FactTable,
    InferenceCall,
    Push,
    PushCommitCoverage,
    RejectedEdit,
    SessionCommitObservation,
    ToolCallObservation,
    ToolCallPart,
    DecisionVerdictKind,
)
from sediment_cli import transcript
from sediment_core.postgres_schema import push_commits, pushes
from sediment_derive import MirrorManager
from sediment_derive.attribution import AttributionSource
from sediment_derive.ci_resolution import (
    CIResolutionPolicy,
    CommitVerdictPolicy,
    derive_ci_resolution_result,
)
from sediment_derive.recovery import RecoveryPolicy, derive_recovery_result
from sediment_derive.repository_context import read_repository_context
from sediment_derive.tool_decisions import read_developer_decisions
from sediment_derive.survival import derive_fate_result, latest_snapshots
from sediment_derive.survival_scoring import four_gram_containment
from sediment_derive import derive_rollout_result
from sediment_export import build_derived_bundle
from sediment_export.attributed_completions import (
    assemble_attributed_completions_result,
)
from sediment_export.bounded_training import project_training_bundle
from sediment_export.derived_bundle import DerivationScope
from sediment_export.jsonl import write_jsonl
from sqlalchemy import NullPool, create_engine, insert, select
from sqlalchemy.exc import IntegrityError

from packages.derive.tests.gitfixtures import (
    isolate_ontology_git,
    make_ontology_history,
    make_work_repo,
    run_git,
)
from packages.export.tests.export_factories import inference_call, tool_call
from packages.export.tests.ontology_fixtures import BETA_AS_OF, CUTOFF, START, deliver


@pytest.fixture()
def replay(postgres_store_factory, tmp_path_factory):
    def load(facts):
        _, store = postgres_store_factory()
        mirrors = MirrorManager(tmp_path_factory.mktemp("mirrors"))
        deliver(store, mirrors, facts)
        return store, mirrors, _snapshot(store, mirrors, "alpha")

    return load


def _snapshot(store, mirrors, org, *, expected_as_of=CUTOFF):
    # DerivationScope selects InferenceCalls; bundle.as_of reflects the newest
    # visible Fact in the store until explicit cutoff reads land (#598/#603).
    bundle = build_derived_bundle(
        store, mirrors, org, scope=DerivationScope(since=START, until=CUTOFF)
    )
    if expected_as_of is not None:
        assert bundle.as_of == expected_as_of
    for row in (*bundle.attributed_completions, *bundle.rollouts):
        assert row.provenance.quarantine_revision == bundle.quarantine_revision
    return bundle


def _without_receipt(model):
    return model.model_dump(exclude={"captured_at"})


def _repository_evidence_without_receipt(item):
    return (
        item.source_table,
        item.source_fact_id,
        item.role,
        item.org_id,
        item.repo,
        item.repository_provider,
        item.repository_host,
        item.repository_id,
    )


def _evidence(bundle):
    """Compare source relationships independently of receipt and revision metadata."""
    return (
        bundle.inference_call_identities,
        tuple(
            sorted(
                _repository_evidence_without_receipt(item)
                for item in bundle.repository_identities
            )
        ),
        tuple(
            _without_receipt(item)
            for item in sorted(
                bundle.repository_renames, key=lambda item: item.rename_id
            )
        ),
        [
            (
                row.org_id,
                row.session_id,
                row.inference_call_id,
                row.repo,
                row.repository_identity,
                row.source_push_id,
                row.commit_sha,
                row.file_path,
                row.similarity_score,
                row.attribution_source,
                row.split,
                row.abandonment,
                tuple(_without_receipt(d) for d in row.decisions),
                tuple(_without_receipt(o) for o in row.ci_outcomes),
                tuple(_without_receipt(o) for o in row.session_commit_observations),
            )
            for row in bundle.attributed_completions
        ],
        [
            (
                rollout.org_id,
                rollout.session_id,
                rollout.commits,
                rollout.attribution_source,
                rollout.split,
                tuple(_without_receipt(o) for o in rollout.terminal_outcomes),
                tuple(_without_receipt(o) for o in rollout.session_commit_observations),
                [
                    [
                        (
                            turn.inference_call_id,
                            turn.new_messages,
                            turn.completion,
                            turn.tool_calls,
                            tuple(_without_receipt(d) for d in turn.decisions),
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
            content = path.read_bytes() if path.exists() else b""
            outputs[objective] = content, dict(result.skipped)
    return outputs


def _normalized_training(outputs, expected_revision: int):
    """Strip quarantine_revision from provenance after checking its value."""
    normalized = {}
    for objective, (raw, skipped) in outputs.items():
        rows = []
        for line in raw.decode().splitlines():
            row = json.loads(line)
            provenance = row["metadata"]["provenance"]
            if objective == "dpo":
                for side in ("chosen", "rejected"):
                    assert provenance[side]["quarantine_revision"] == expected_revision
                    provenance[side]["quarantine_revision"] = None
            else:
                assert provenance["quarantine_revision"] == expected_revision
                provenance["quarantine_revision"] = None
            rows.append(row)
        normalized[objective] = rows, skipped
    return normalized


def _receipts(store):
    return tuple(
        d.captured_at
        for d in sorted(
            store.read_decisions("alpha", captured_through=CUTOFF),
            key=lambda d: d.decision_id,
        )
    )


def test_ontology_history_is_isolated_from_tmp_path_and_git_env(
    ontology_history, tmp_path, monkeypatch, tmp_path_factory
):
    # Requesting ontology_history must not occupy the test's own tmp_path.
    work = make_work_repo(tmp_path)
    assert work.is_dir()

    with monkeypatch.context() as env:
        env.setenv("GIT_AUTHOR_NAME", "Ambient Author")
        env.setenv("GIT_AUTHOR_EMAIL", "ambient@example.com")
        env.setenv("GIT_COMMITTER_NAME", "Ambient Committer")
        env.setenv("GIT_COMMITTER_EMAIL", "committer@example.com")
        env.setenv("GIT_CONFIG_PARAMETERS", "'user.name=Override'")
        polluted = make_ontology_history(
            tmp_path_factory.mktemp("polluted-history"), env
        )

    assert (polluted.base, polluted.source, polluted.head) == (
        ontology_history.base,
        ontology_history.source,
        ontology_history.head,
    )


def test_ontology_mirror_leaves_inherited_repository_untouched(
    tmp_path, monkeypatch, request
):
    isolate_ontology_git(monkeypatch)
    unrelated = tmp_path / "unrelated.git"
    run_git(tmp_path, "init", "--bare", str(unrelated))
    run_git(unrelated, "remote", "add", "origin", str(tmp_path / "elsewhere.git"))
    config = (unrelated / "config").read_bytes()

    # Supply the inherited repository before pytest sets up the ontology fixtures.
    monkeypatch.setenv("GIT_DIR", str(unrelated))
    facts = request.getfixturevalue("ontology_facts")
    push = next(f for f in facts if isinstance(f, Push) and f.org_id == "alpha")
    mirror = MirrorManager(tmp_path / "mirrors").ensure(push)

    assert (unrelated / "config").read_bytes() == config
    assert run_git(unrelated, "for-each-ref") == ""
    assert mirror.refs()["refs/heads/main"] == push.after_sha


def test_replay_preserves_evidence_and_training(ontology_facts, replay, tmp_path):
    store, mirrors, original = replay(ontology_facts)
    original_beta = _snapshot(store, mirrors, "beta", expected_as_of=BETA_AS_OF)
    receipts = _receipts(store)
    assert len(set(receipts)) == 3
    # Reversal swaps the two receipts on the recursive call.
    swapped = dict(zip(receipts, reversed(receipts), strict=True))
    changed = []
    for fact in ontology_facts:
        if isinstance(fact, DeveloperDecision) and fact.org_id == "alpha":
            changed.append(
                fact.model_copy(update={"captured_at": swapped[fact.captured_at]})
            )
        elif isinstance(fact, CIOutcome) and fact.outcome_id == "red":
            changed.append(
                fact.model_copy(update={"captured_at": CUTOFF - timedelta(seconds=30)})
            )
        else:
            changed.append(fact)
    Random(611).shuffle(changed)
    fresh, new_mirrors, repeated = replay(changed)
    repeated_beta = _snapshot(fresh, new_mirrors, "beta", expected_as_of=BETA_AS_OF)
    assert _receipts(fresh) == receipts[::-1]
    assert original.quarantine_revision == repeated.quarantine_revision == 0
    assert _evidence(original) == _evidence(repeated)
    assert _evidence(original_beta) == _evidence(repeated_beta)

    outputs = _training(original, mirrors, tmp_path / "original")
    assert outputs == _training(repeated, new_mirrors, tmp_path / "repeated")
    sft_raw, sft_reasons = outputs["sft"]
    assert sft_reasons == {"explicit_reject": 1, "duplicate_completion": 1}
    sft_meta = json.loads(sft_raw)["metadata"]
    assert sft_meta["completion_id"] == "recursive"
    assert sft_meta["eligibility_source"] == "explicit_accept"

    dpo_raw, dpo_reasons = outputs["dpo"]
    assert dpo_reasons == {}
    pair = json.loads(dpo_raw)["metadata"]
    assert (pair["chosen_completion_id"], pair["rejected_completion_id"]) == (
        "recursive",
        "alternative",
    )
    assert (pair["chosen_label_source"], pair["rejected_label_source"]) == (
        "explicit_accept",
        "explicit_reject",
    )

    diff_raw, diff_reasons = outputs["diff-sft"]
    assert diff_reasons == {"explicit_reject": 1}
    diff = json.loads(diff_raw)
    assert diff["metadata"]["eligibility_source"] == "explicit_accept"
    assert diff["metadata"]["source_ids"]["decision_ids"] == [
        "decision-added-test",
        "decision-recursive",
    ]
    assert diff["metadata"]["source_ids"]["ci_outcome_ids"] == ["green"]
    assert diff["metadata"]["source_ids"]["session_commit_observation_ids"] == ["note"]
    patch = diff["completion"][0]["content"]
    assert "+++ b/fibonacci.py" in patch and "+++ b/test_fibonacci.py" in patch

    beta_outputs = _training(original_beta, mirrors, tmp_path / "original-beta")
    assert beta_outputs == _training(
        repeated_beta, new_mirrors, tmp_path / "repeated-beta"
    )
    beta_sft_raw, beta_sft_reasons = beta_outputs["sft"]
    assert beta_sft_reasons == {}
    assert json.loads(beta_sft_raw)["metadata"]["completion_id"] == "independent"
    assert beta_outputs["dpo"] == (b"", {})
    beta_diff_raw, beta_diff_reasons = beta_outputs["diff-sft"]
    assert beta_diff_reasons == {}
    beta_diff = json.loads(beta_diff_raw)
    assert beta_diff["metadata"]["source_ids"]["decision_ids"] == [
        "decision-independent"
    ]
    assert beta_diff["metadata"]["source_ids"]["ci_outcome_ids"] == []
    assert "+++ b/iterative.py" in beta_diff["completion"][0]["content"]


def test_qualified_sources_and_tenant_isolation(
    ontology_facts, ontology_history, replay
):
    store, mirrors, alpha = replay(ontology_facts)
    beta = _snapshot(store, mirrors, "beta", expected_as_of=BETA_AS_OF)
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
        assert row.org_id == "alpha"
        assert row.inference_call_id == "recursive"
        assert row.attribution_source == AttributionSource.GIT_NOTES
        assert row.repository_identity.repository_id == "101"
        assert row.source_push_id == "both"
        assert [d.decision_id for d in row.decisions] == [
            "decision-recursive",
            "decision-added-test",
        ]
        assert [o.observation_id for o in row.session_commit_observations] == ["note"]
        assert [o.outcome_id for o in row.ci_outcomes] == ["green"]
    [declined] = [
        row
        for row in alpha.attributed_completions
        if row.commit_sha == ontology_history.head
    ]
    [accepted] = beta.attributed_completions
    assert (declined.org_id, accepted.org_id) == ("alpha", "beta")
    assert (declined.inference_call_id, accepted.inference_call_id) == (
        "alternative",
        "independent",
    )
    assert declined.attribution_source == AttributionSource.JACCARD
    assert accepted.attribution_source == AttributionSource.JACCARD
    assert (declined.source_push_id, accepted.source_push_id) == ("both", "last")
    assert declined.ci_outcomes == [] and accepted.ci_outcomes == []
    assert (
        declined.session_commit_observations
        == accepted.session_commit_observations
        == ()
    )
    assert accepted.commit_sha == declined.commit_sha
    [reject] = declined.decisions
    [accept] = accepted.decisions
    assert reject.call_ref_id == accept.call_ref_id == "shared"
    assert not reject.verdict_kind.applied and accept.verdict_kind.applied
    assert (reject.decision_id, accept.decision_id) == (
        "decision-alternative",
        "decision-independent",
    )

    [alpha_rollout] = alpha.rollouts
    assert alpha_rollout.org_id == "alpha"
    assert alpha_rollout.session_id == "one"
    assert alpha_rollout.attribution_source == AttributionSource.GIT_NOTES
    assert [c.commit_sha for c in alpha_rollout.commits] == [ontology_history.source]
    assert [o.outcome_id for o in alpha_rollout.terminal_outcomes] == ["green"]
    assert [o.observation_id for o in alpha_rollout.session_commit_observations] == [
        "note"
    ]
    assert [
        (turn.inference_call_id, tuple(d.decision_id for d in turn.decisions))
        for segment in alpha_rollout.segments
        for turn in segment
    ] == [
        ("recursive", ("decision-recursive", "decision-added-test")),
        ("alternative", ("decision-alternative",)),
    ]

    [beta_rollout] = beta.rollouts
    assert beta_rollout.org_id == "beta"
    assert beta_rollout.session_id == "two"
    assert beta_rollout.attribution_source == AttributionSource.JACCARD
    assert [c.commit_sha for c in beta_rollout.commits] == [ontology_history.head]
    assert beta_rollout.terminal_outcomes == []
    assert beta_rollout.session_commit_observations == ()
    assert [
        (turn.inference_call_id, tuple(d.decision_id for d in turn.decisions))
        for segment in beta_rollout.segments
        for turn in segment
    ] == [("independent", ("decision-independent",))]


def test_changed_decision_identity_breaks_replay(ontology_facts, replay, tmp_path):
    _, original_mirrors, original = replay(ontology_facts)
    changed = [
        fact.model_copy(update={"decision_id": "replacement"})
        if isinstance(fact, DeveloperDecision)
        and fact.decision_id == "decision-recursive"
        else fact
        for fact in ontology_facts
    ]
    _, substituted_mirrors, substituted = replay(changed)
    assert original.inference_call_identities == substituted.inference_call_identities
    assert len(original.attributed_completions) == len(
        substituted.attributed_completions
    )
    assert _evidence(original) != _evidence(substituted)

    original_attributed = [
        tuple(d.decision_id for d in row.decisions)
        for row in original.attributed_completions
    ]
    substituted_attributed = [
        tuple(d.decision_id for d in row.decisions)
        for row in substituted.attributed_completions
    ]
    assert original_attributed != substituted_attributed

    original_rollout = [
        tuple(d.decision_id for d in turn.decisions)
        for rollout in original.rollouts
        for segment in rollout.segments
        for turn in segment
    ]
    substituted_rollout = [
        tuple(d.decision_id for d in turn.decisions)
        for rollout in substituted.rollouts
        for segment in rollout.segments
        for turn in segment
    ]
    assert original_rollout != substituted_rollout

    original_training = _training(original, original_mirrors, tmp_path / "original")
    substituted_training = _training(
        substituted, substituted_mirrors, tmp_path / "substituted"
    )
    assert original_training["diff-sft"][0] != substituted_training["diff-sft"][0]
    assert json.loads(substituted_training["diff-sft"][0])["metadata"]["source_ids"][
        "decision_ids"
    ] == ["decision-added-test", "replacement"]


def test_restored_evidence_is_independent_of_revision_allocation(
    ontology_facts, replay, tmp_path
):
    restored = []
    for index, tenants in enumerate((("alpha",), ("beta", "alpha"))):
        store, mirrors, before = replay(ontology_facts)
        before_training = _training(before, mirrors, tmp_path / f"before-{index}")
        for org in tenants:
            withheld = (
                {"decision-recursive", "decision-added-test"}
                if org == "alpha"
                else {"decision-independent"}
            )
            for decision in sorted(withheld):
                store.quarantine_fact(
                    org, FactTable.DEVELOPER_DECISIONS, decision, reason="review"
                )
            if org == "beta":
                unaffected = _snapshot(store, mirrors, "alpha")
                assert unaffected.quarantine_revision == before.quarantine_revision
                assert _evidence(unaffected) == _evidence(before)
            else:
                hidden = _snapshot(store, mirrors, org)
                assert _evidence(hidden) != _evidence(before)
                assert all(
                    withheld.isdisjoint(d.decision_id for d in row.decisions)
                    for row in hidden.attributed_completions
                )
                assert all(
                    withheld.isdisjoint(d.decision_id for d in turn.decisions)
                    for rollout in hidden.rollouts
                    for segment in rollout.segments
                    for turn in segment
                )
                hidden_training = _training(
                    hidden, mirrors, tmp_path / f"hidden-{index}"
                )
                assert all(raw == b"" for raw, _ in hidden_training.values())
            for decision in sorted(withheld):
                store.release_fact(
                    org, FactTable.DEVELOPER_DECISIONS, decision, reason="cleared"
                )
        after = _snapshot(store, mirrors, "alpha")
        after_training = _training(after, mirrors, tmp_path / f"after-{index}")
        assert after.quarantine_revision > before.quarantine_revision
        assert _evidence(after) == _evidence(before)
        assert _normalized_training(
            after_training, after.quarantine_revision
        ) == _normalized_training(before_training, before.quarantine_revision)
        restored.append((after, after_training))

    (first, first_training), (second, second_training) = restored
    assert first.quarantine_revision != second.quarantine_revision
    assert _evidence(first) == _evidence(second)
    assert first_training != second_training
    assert _normalized_training(
        first_training, first.quarantine_revision
    ) == _normalized_training(second_training, second.quarantine_revision)


def _replace(facts, kind, identifier, **changes):
    key = {
        InferenceCall: "inference_call_id",
        CIOutcome: "outcome_id",
        Push: "push_id",
        SessionCommitObservation: "observation_id",
    }[kind]
    return [
        fact.model_copy(update=changes)
        if isinstance(fact, kind) and getattr(fact, key) == identifier
        else fact
        for fact in facts
    ]


def test_tool_arguments_reach_the_sft_target_unchanged(
    ontology_facts, replay, tmp_path
):
    arguments = {
        "zeta": {"y": 1.0, "b": 1, "a": [100.0, 100, {"q": 2, "c": -0.0}]},
        "alpha": 1e2,
        "mid": 2**60,
    }
    [recursive] = [
        fact
        for fact in ontology_facts
        if isinstance(fact, InferenceCall) and fact.inference_call_id == "recursive"
    ]
    [answer] = recursive.output_messages
    call = tool_call("tool-1", "Edit", arguments)
    changed = answer.model_copy(update={"parts": [*answer.parts, call]})
    _, mirrors, bundle = replay(
        _replace(ontology_facts, InferenceCall, "recursive", output_messages=[changed])
    )
    raw, _ = _training(bundle, mirrors, tmp_path / "out")["sft"]
    [target] = json.loads(raw)["completion"]
    [emitted] = target["tool_calls"]
    # Compare text: a dict ignores key order, and Python calls 1 equal to 1.0.
    assert json.dumps(emitted["function"]["arguments"]) == json.dumps(arguments)


@pytest.mark.parametrize("signed_first", [True, False])
@pytest.mark.parametrize("agrees", [True, False])
def test_signed_and_integration_receipts_resolve_in_either_order(
    ontology_facts, postgres_store_factory, tmp_path, signed_first, agrees
):
    [green] = [
        fact
        for fact in ontology_facts
        if isinstance(fact, CIOutcome) and fact.outcome_id == "green"
    ]
    rest = [fact for fact in ontology_facts if fact is not green]
    receipts = [
        (green, AttestationSource.FORGE),
        (
            green.model_copy(
                update={
                    "outcome_id": "integration",
                    "result": CIResult.PASSED if agrees else CIResult.FAILED,
                }
            ),
            AttestationSource.CI,
        ),
    ]
    _, store = postgres_store_factory()
    mirrors = MirrorManager(tmp_path / "mirrors")
    deliver(store, mirrors, rest)
    for fact, source in receipts if signed_first else reversed(receipts):
        assert store.store_ci_outcome_receipt(fact, source=source).stored
        assert not store.store_ci_outcome_receipt(fact, source=source).stored
    ids = {"green", "integration"}
    outcomes = store.read_ci_outcomes("alpha")
    assert {o.outcome_id: o.attestation for o in outcomes if o.outcome_id in ids} == {
        "green": AttestationSource.FORGE,
        "integration": AttestationSource.CI,
    }
    with store.read_snapshot() as snapshot:
        result = derive_ci_resolution_result(
            outcomes, repository_context=read_repository_context(snapshot, "alpha")
        )
    resolved = [
        item for item in result.resolutions if ids & set(item.source_outcome_ids)
    ]
    bundle = _snapshot(store, mirrors, "alpha")
    [rollout] = bundle.rollouts
    raw, _ = _training(bundle, mirrors, tmp_path / "out")["diff-sft"]
    metadata = json.loads(raw)["metadata"]
    # The developer's accept trains either way; a contradiction proves no verdict.
    assert metadata["eligibility_source"] == "explicit_accept"
    if agrees:
        [resolution] = resolved
        assert resolution.verdict == "passed"
        assert set(resolution.source_outcome_ids) == ids
        assert {o.outcome_id for o in rollout.terminal_outcomes} == ids
    else:
        assert resolved == []
        assert result.skipped["conflicting_run_identity"] == 1
        assert rollout.terminal_outcomes == []


def test_an_event_received_after_the_cutoff_stays_out(
    ontology_facts, postgres_store_factory, tmp_path
):
    late = CUTOFF + timedelta(seconds=1)
    facts = _replace(
        ontology_facts, CIOutcome, "green", occurred_at=START, captured_at=late
    )
    facts = _replace(
        facts,
        SessionCommitObservation,
        "note",
        occurred_at=START,
        captured_at=late,
    )
    facts = _replace(facts, InferenceCall, "alternative", captured_at=late)
    _, store = postgres_store_factory()
    deliver(store, MirrorManager(tmp_path / "mirrors"), facts)
    # The events happened before the cutoff, but Sediment couldn't know them.
    visible = dict(captured_through=CUTOFF)
    assert [c.outcome_id for c in store.read_ci_outcomes("alpha", **visible)] == ["red"]
    assert store.read_session_commit_observations("alpha", as_of=CUTOFF) == []
    assert {
        call.inference_call_id
        for call in store.read_inference_call_summaries("alpha", **visible)
    } == {"recursive"}
    assert len(store.read_inference_call_summaries("alpha")) == 2


def test_push_commits_reference_only_their_own_tenant_and_repository(
    ontology_facts, ontology_history, postgres_store_factory, tmp_path
):
    url, store = postgres_store_factory()
    engine = create_engine(url, poolclass=NullPool)
    deliver(store, MirrorManager(tmp_path / "mirrors"), ontology_facts)
    with engine.connect() as connection:
        keys = {
            row.push_id: row
            for row in connection.execute(
                select(pushes.c.push_id, pushes.c.org_id, pushes.c.repository_pk)
            )
        }
    alpha, beta = keys["both"], keys["last"]
    for org, repository in (
        (beta.org_id, alpha.repository_pk),
        (alpha.org_id, beta.repository_pk),
        (beta.org_id, beta.repository_pk),
    ):
        with pytest.raises(IntegrityError) as error, engine.begin() as connection:
            connection.execute(
                insert(push_commits).values(
                    org_id=org,
                    repository_pk=repository,
                    push_id=alpha.push_id,
                    ordinal=0,
                    commit_sha=ontology_history.head,
                )
            )
        assert error.value.orig.diag.constraint_name == "fk_push_commits_push"


def test_a_payload_cannot_choose_its_own_source(ontology_facts, postgres_store_factory):
    _, store = postgres_store_factory()
    [green] = [
        fact
        for fact in ontology_facts
        if isinstance(fact, CIOutcome) and fact.outcome_id == "green"
    ]
    [note] = [f for f in ontology_facts if isinstance(f, SessionCommitObservation)]
    forged = {"attestation": AttestationSource.FORGE}
    ingest = store.requiring_source()
    ingest.store_ci_outcome_receipt(
        green.model_copy(update=forged), source=AttestationSource.CI
    )
    ingest.store_session_commit_observation(
        note.model_copy(update=forged), source=AttestationSource.CLIENT
    )
    assert [o.attestation for o in store.read_ci_outcomes("alpha")] == [
        AttestationSource.CI
    ]
    assert [o.attestation for o in store.read_session_commit_observations("alpha")] == [
        AttestationSource.CLIENT
    ]


def test_an_incomplete_commit_list_withholds_no_evidence(
    ontology_facts, ontology_history, replay
):
    """Coverage says what the forge listed; it never narrows the pushed range."""
    _, _, original = replay(ontology_facts)
    for coverage, commits, declared in (
        (PushCommitCoverage.PARTIAL, [ontology_history.head], 2),
        (PushCommitCoverage.UNKNOWN, [], None),
    ):
        store, _, bundle = replay(
            _replace(
                ontology_facts,
                Push,
                "both",
                commit_shas=commits,
                commit_coverage=coverage,
                declared_commit_count=declared,
            )
        )
        [push] = store.read_pushes("alpha")
        assert (push.commit_coverage, push.commit_shas) == (coverage, commits)
        assert _evidence(bundle) == _evidence(original)


@pytest.mark.parametrize("side", ["input_messages", "output_messages"])
def test_changed_content_trains_no_objective(ontology_facts, replay, tmp_path, side):
    """Both calls lose the same way, so equal replacements can't pair or match."""
    facts = []
    for fact in ontology_facts:
        if isinstance(fact, InferenceCall) and fact.org_id == "alpha":
            [first, *rest] = getattr(fact, side)
            parts = [
                part.model_copy(update={"content": f"{part.content}\n\x00"})
                for part in first.parts
            ]
            fact = fact.model_copy(
                update={side: [first.model_copy(update={"parts": parts}), *rest]}
            )
        facts.append(fact)
    store, mirrors, bundle = replay(facts)
    assert all(
        call.ingest_transformations for call in store.read_inference_calls("alpha")
    )
    outputs = _training(bundle, mirrors, tmp_path / "out")
    assert outputs["sft"][0] == outputs["dpo"][0] == b""
    # Three attributed files name the two calls. SFT drops the reject first.
    assert outputs["sft"][1]["transformed_content"] == 2
    assert outputs["dpo"][1]["transformed_content"] == 3
    raw, skipped = outputs["diff-sft"]
    if side == "input_messages":
        assert raw == b"" and skipped["transformed_content"] == 1
    else:
        # The commit supplies this target, so a changed output is never emitted.
        assert json.loads(raw)["metadata"]["eligibility_source"] == "explicit_accept"
        assert "transformed_content" not in skipped


@pytest.mark.parametrize("reverse", [False, True])
def test_session_replay_tracks_receipts_and_quarantine(
    ontology_facts, postgres_store_factory, tmp_path, reverse
):
    _, store = postgres_store_factory()
    early = START + timedelta(seconds=1)
    late = CUTOFF + timedelta(microseconds=1)
    call = next(f for f in ontology_facts if isinstance(f, InferenceCall))
    decision = next(f for f in ontology_facts if isinstance(f, DeveloperDecision))
    note = next(f for f in ontology_facts if isinstance(f, SessionCommitObservation))
    facts = [
        call.model_copy(update={"user_id": "dev", "captured_at": early}),
        note.model_copy(update={"captured_at": CUTOFF}),
        decision.model_copy(update={"user_id": "other", "captured_at": late}),
    ]
    deliver(
        store, MirrorManager(tmp_path / "mirrors"), facts[::-1] if reverse else facts
    )
    expected = (early, CUTOFF, "dev", False)
    conflict = (early, late, None, True)

    def check(revision, cutoff, values):
        for _ in range(2):
            with store.read_snapshot() as snapshot:
                assert snapshot.quarantine_revision("alpha") == revision
                records = snapshot.read_sessions("alpha", as_of=cutoff)
                dossier = snapshot.read_session_dossier("alpha", "one", as_of=cutoff)
                if values is None:
                    assert records == [] and dossier is None
                    continue
                [record] = records
                assert (
                    record.first_observed_at,
                    record.last_observed_at,
                    record.user_id,
                    record.user_id_conflict,
                ) == values
                assert (dossier.first_observed_at, dossier.last_observed_at) == values[
                    :2
                ]
                assert dossier.coverage["developer_decisions"].total == int(
                    cutoff >= late
                )
                assert dossier.coverage["developer_decisions"].visible == int(
                    values == conflict
                )
                assert [event.fact_id for event in dossier.timeline] == [
                    call.inference_call_id,
                    *([decision.decision_id] if values == conflict else []),
                ]

    check(0, CUTOFF, expected)
    check(0, late, conflict)
    keys = [
        (FactTable.DEVELOPER_DECISIONS, decision.decision_id),
        (FactTable.SESSION_COMMIT_OBSERVATIONS, note.observation_id),
        (FactTable.INFERENCE_CALLS, call.inference_call_id),
    ]
    for revision, key in enumerate(keys, 1):
        store.quarantine_fact("alpha", *key, reason="review")
        if revision == 1:
            check(revision, late, expected)
    check(3, late, None)
    assert not store.read_evidence_inventory("alpha", "one").found
    [audit] = store.read_sessions("alpha", as_of=late, include_quarantined=True)
    assert audit.user_id_conflict and audit.last_observed_at == late
    for revision, key in enumerate(reversed(keys), 4):
        store.release_fact("alpha", *key, reason="reviewed")
        if revision == 5:
            check(revision, late, expected)
    check(6, late, conflict)
    check(6, CUTOFF, expected)
    assert store.read_evidence_inventory("alpha", "one").found


# ── Typed references and edit Fact identity (#597) ─────────────────────────


def _alpha(facts, kind, **match):
    """The one alpha Fact of a type with these values."""
    [fact] = [
        fact
        for fact in facts
        if isinstance(fact, kind)
        and fact.org_id == "alpha"
        and all(getattr(fact, name) == value for name, value in match.items())
    ]
    return fact


def _attached(bundle):
    return {
        turn.inference_call_id: tuple(d.decision_id for d in turn.decisions)
        for rollout in bundle.rollouts
        for segment in rollout.segments
        for turn in segment
    }


def _edit_values(decision, **changes):
    return {
        "org_id": decision.org_id,
        "session_id": decision.session_id,
        "agent_harness": decision.agent_harness,
        "call_ref_kind": decision.call_ref_kind,
        "call_ref_id": decision.call_ref_id,
        "file_path": decision.file_path,
        "operation": "replace",
        "occurred_at": decision.occurred_at,
        "captured_at": decision.captured_at,
        **changes,
    }


def test_concurrent_redelivery_changes_no_training_row(
    ontology_facts, replay, postgres_store_factory, tmp_path
):
    _, mirrors, once = replay(ontology_facts)
    url, store = postgres_store_factory()
    decisions = [f for f in ontology_facts if isinstance(f, DeveloperDecision)]
    deliver(store, mirrors, [f for f in ontology_facts if f not in decisions])
    barrier = Barrier(4)

    def redeliver(_):
        engine = create_engine(url, poolclass=NullPool)
        # A retry can arrive with a later receipt time.
        retry = [d.model_copy(update={"captured_at": CUTOFF}) for d in decisions]
        barrier.wait(timeout=10)
        try:
            return FactStore(engine).store_decisions(retry)
        finally:
            engine.dispose()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(redeliver, range(4)))
    assert all(sum(column) == 1 for column in zip(*results, strict=True))
    repeated = _snapshot(store, mirrors, "alpha")
    assert _evidence(repeated) == _evidence(once)
    assert _training(repeated, mirrors, tmp_path / "repeated") == _training(
        once, mirrors, tmp_path / "once"
    )


def test_distinct_keyless_decisions_all_reach_their_call(ontology_facts, replay):
    accept = _alpha(ontology_facts, DeveloperDecision, decision_id="decision-recursive")
    undated = [
        accept.model_copy(update={"decision_id": name, "occurred_at": None})
        for name in ("undated-1", "undated-2")
    ]
    _, _, bundle = replay([*ontology_facts, *undated])
    # Nothing proves that these two are one gesture, so neither is dropped.
    assert _attached(bundle)["recursive"] == (
        "decision-recursive",
        "decision-added-test",
        "undated-1",
        "undated-2",
    )


def test_a_source_conflict_keeps_the_first_fact(ontology_facts, replay, tmp_path):
    accept = _alpha(ontology_facts, DeveloperDecision, decision_id="decision-recursive")
    keyed = accept.model_copy(update={"source_event_id": "event-1"})
    facts = [keyed if fact is accept else fact for fact in ontology_facts]
    store, mirrors, before = replay(facts)
    training = _training(before, mirrors, tmp_path / "before")
    changed = keyed.model_copy(
        update={
            "decision_id": "changed",
            "verdict_kind": DecisionVerdictKind.EXPLICIT_REJECT,
        }
    )
    [receipt] = store.store_session_facts([changed], source=AttestationSource.CLIENT)
    assert (receipt.fact_id, receipt.stored, receipt.conflict) == (
        "decision-recursive",
        False,
        True,
    )
    after = _snapshot(store, mirrors, "alpha")
    assert _evidence(after) == _evidence(before)
    assert _training(after, mirrors, tmp_path / "after") == training


def test_one_event_emits_every_edit_part(ontology_facts, replay):
    accept = _alpha(ontology_facts, DeveloperDecision, decision_id="decision-recursive")
    refused = _alpha(
        ontology_facts, DeveloperDecision, decision_id="decision-alternative"
    )
    parts = [
        EditObservation(
            **_edit_values(
                accept,
                source_event_id=f"sediment:read:v1:{'a' * 32}:2:present",
                edit_part_index=part,
            ),
            applied_text=text,
            observed_file_text="alpha beta gamma delta",
            observed_at=accept.occurred_at,
        )
        for part, text in enumerate(("alpha beta gamma delta", "one two three four"))
    ]
    refusals = [
        RejectedEdit(
            **_edit_values(refused, source_event_id="event-2", edit_part_index=part),
            proposed=f"part {part}",
        )
        for part in range(2)
    ]
    store, mirrors, bundle = replay([*ontology_facts, *parts, *refusals])
    assert {f.edit_part_index for f in store.read_edit_observations("alpha")} == {0, 1}
    assert {f.edit_part_index for f in store.read_rejected_edits("alpha")} == {0, 1}
    assert not any(
        receipt.stored or receipt.conflict
        for facts in (parts, refusals)
        for receipt in store.store_session_facts(facts, source=AttestationSource.CLIENT)
    )
    [retention] = {
        (item.edit_retention_score, item.observation_ids)
        for row in bundle.attributed_completions
        for item in row.edit_retentions
        if item.decision_id == accept.decision_id
    }
    assert retention[0] == 0.5
    assert set(retention[1]) == {part.observation_id for part in parts}
    key = ("alpha", FactTable.EDIT_OBSERVATIONS, parts[1].observation_id)
    store.quarantine_fact(*key, reason="test")
    partial = _snapshot(store, mirrors, "alpha")
    assert partial.skipped["attributed_completion.edit_retention.incomplete_parts"] == 1
    assert {
        (item.edit_retention_score, item.retention_source, item.observation_ids)
        for row in partial.attributed_completions
        for item in row.edit_retentions
        if item.decision_id == accept.decision_id
    } == {(1.0, "partial_edit_observation", (parts[0].observation_id,))}
    store.release_fact(*key, reason="test")
    released = _snapshot(store, mirrors, "alpha")
    assert {
        (item.edit_retention_score, item.observation_ids)
        for row in released.attributed_completions
        for item in row.edit_retentions
        if item.decision_id == accept.decision_id
    } == {retention}


def test_equal_identifiers_in_two_sessions_stay_apart(ontology_facts, replay):
    call = _alpha(ontology_facts, InferenceCall, inference_call_id="recursive")
    accept = _alpha(ontology_facts, DeveloperDecision, decision_id="decision-recursive")
    twin = call.model_copy(
        update={"inference_call_id": "twin", "session_id": "other-session"}
    )
    verdict = accept.model_copy(
        update={"decision_id": "decision-twin", "session_id": "other-session"}
    )
    _, _, bundle = replay([*ontology_facts, twin, verdict])
    attached = _attached(bundle)
    assert attached["recursive"] == ("decision-recursive", "decision-added-test")
    assert attached["twin"] == ("decision-twin",)


def test_equal_model_and_tool_text_name_different_calls(ontology_facts, replay):
    accept = _alpha(ontology_facts, DeveloperDecision, decision_id="decision-recursive")
    # "first" is already the model ID of the recursive call in this Session.
    tool_owner = inference_call(
        "tool-owner",
        org_id="alpha",
        session_id="one",
        model_call_id="tool-owner-model",
        tool_calls=[tool_call(accept.call_ref_id, "Edit", {})],
        observed_at=START + timedelta(minutes=3),
    )
    verdict = accept.model_copy(
        update={"decision_id": "decision-tool", "call_ref_kind": "tool_call"}
    )
    _, _, bundle = replay([*ontology_facts, tool_owner, verdict])
    attached = _attached(bundle)
    assert attached["recursive"] == ("decision-recursive", "decision-added-test")
    assert attached["tool-owner"] == ("decision-tool",)


def test_a_cohort_cannot_make_an_ambiguous_reference_unique(ontology_facts, replay):
    accept = _alpha(ontology_facts, DeveloperDecision, decision_id="decision-recursive")
    owners = [
        inference_call(
            name,
            org_id="alpha",
            session_id="one",
            user_id=user,
            model_call_id=f"{name}-model",
            tool_calls=[tool_call("reused-tool", "Edit", {})],
            observed_at=START + timedelta(minutes=minute),
        )
        for name, user, minute in (("owner-1", "dev", 3), ("owner-2", "colleague", 4))
    ]
    verdict = accept.model_copy(
        update={
            "decision_id": "decision-reused",
            "call_ref_kind": "tool_call",
            "call_ref_id": "reused-tool",
        }
    )
    store, mirrors, _ = replay([*ontology_facts, *owners, verdict])
    for scope in (
        DerivationScope(),
        DerivationScope(users=("dev",)),
        DerivationScope(users=("colleague",)),
        DerivationScope(since=START + timedelta(minutes=3, seconds=30)),
        DerivationScope(until=START + timedelta(minutes=3, seconds=30)),
    ):
        bundle = build_derived_bundle(store, mirrors, "alpha", scope=scope)
        assert "decision-reused" not in {
            decision
            for decisions in _attached(bundle).values()
            for decision in decisions
        }
        assert not any(
            decision.decision_id == "decision-reused"
            for row in bundle.attributed_completions
            for decision in row.decisions
        )


def test_capture_preserves_keyless_writes_and_declines_forged_provenance(
    postgres_store,
):
    write = dict(
        kind="developer_decision",
        session_id="one",
        agent_harness="cursor",
        tool_name="Write",
        verdict_kind="implicit_apply",
    )
    keyed = dict(write, source_event_id="evt")
    edge = dict(
        kind="session_commit_observation",
        session_id="one",
        repo="example/project",
        repository_provider="github",
        repository_host="github.com",
        repository_id="42",
        commit_sha="f" * 40,
    )
    capture = validate_native_events(
        [
            write,
            write,
            keyed,
            keyed,
            dict(write, session_id=""),
            dict(edge, attestation="forge_hmac"),
            dict(edge, source_push_id="bogus"),
            edge,
        ],
        org_id="alpha",
    )
    assert capture.skips == {"invalid_event": 3}
    [obs] = capture.session_commit_observations
    assert postgres_store.store_session_commit_observation(
        obs, source=AttestationSource.CLIENT
    )
    [stored] = postgres_store.read_session_commit_observations("alpha")
    assert stored.attestation is AttestationSource.CLIENT
    receipts = postgres_store.store_session_facts(
        capture.decisions, source=AttestationSource.CLIENT
    )
    assert [r.stored for r in receipts] == [True, True, True, False]
    assert len({r.fact_id for r in receipts}) == 3
    assert all(
        d.call_ref is None and d.occurred_at is None
        for d in postgres_store.read_decisions("alpha")
    )


@pytest.mark.parametrize(
    ("vendor", "fixture"),
    [("codex", "accept_user_explicit"), ("claude_code", "tool_decision_accept_user")],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_split_tool_exports_match_one_delivery(
    postgres_store_factory, vendor, fixture, reverse
):
    path = (
        Path(__file__).resolve().parents[2]
        / "capture/tests/fixtures/otlp"
        / vendor
        / f"{fixture}.json"
    )
    payload = json.loads(path.read_text())
    [resource] = payload["resourceLogs"]
    [scope] = resource["scopeLogs"]
    records = scope["logRecords"]
    assert len(records) == 2

    def replayed(*exports):
        _, store = postgres_store_factory()
        for export in exports:
            split = {
                "resourceLogs": [
                    dict(resource, scopeLogs=[dict(scope, logRecords=export)])
                ]
            }
            capture = parse_otlp_logs(split, org_id="alpha", client_id="alice")
            store.store_session_facts(
                capture.tool_call_observations, source=AttestationSource.CLIENT
            )
        assert store.read_decisions("alpha") == []
        return [
            _without_receipt(row)
            for row in read_developer_decisions(store, "alpha").decisions
        ]

    order = records[::-1] if reverse else records
    # Every replay agrees on the decision ID too, because the content names it.
    [row] = expected = replayed(records)
    assert row["file_path"] and row["call_ref_kind"] == "tool_call"
    assert replayed(*([half] for half in (*order, *records))) == expected


def _tool_call_halves(ontology_facts):
    """Replace one stored Decision with the two events that would report it."""
    decision = _alpha(
        ontology_facts, DeveloperDecision, decision_id="decision-recursive"
    )
    call = next(
        fact
        for fact in ontology_facts
        if isinstance(fact, InferenceCall) and fact.inference_call_id == "recursive"
    )
    message = call.output_messages[-1]
    named = call.model_copy(
        update={
            "output_messages": [
                message.model_copy(
                    update={
                        "parts": [
                            *message.parts,
                            ToolCallPart(id="split", name="apply_patch"),
                        ]
                    }
                )
            ]
        }
    )
    half = dict(
        org_id="alpha",
        session_id=decision.session_id,
        user_id=decision.user_id,
        agent_harness="codex",
        client_id="alice",
        tool_name="apply_patch",
        call_ref_kind="tool_call",
        call_ref_id="split",
    )
    verdict = ToolCallObservation(
        **half,
        observation_id="verdict",
        phase="decision",
        verdict_kind="explicit_accept",
        occurred_at=decision.occurred_at,
        captured_at=START + timedelta(minutes=3),
    )
    result = ToolCallObservation(
        **half,
        observation_id="result",
        phase="result",
        file_paths=["fibonacci.py", "test_fibonacci.py"],
        tool_input="patch",
        occurred_at=decision.occurred_at + timedelta(seconds=2),
        captured_at=START + timedelta(minutes=4),
    )
    others = [
        fact
        for fact in ontology_facts
        if fact is not call
        and not (
            isinstance(fact, DeveloperDecision)
            and fact.org_id == "alpha"
            and fact.verdict_kind.applied
        )
    ]
    return [named, *others], verdict, result


def _split_files(bundle):
    return {
        (decision.call_ref_id, decision.file_path)
        for row in bundle.attributed_completions
        for decision in row.decisions
        if decision.agent_harness == "codex"
    }


def test_split_tool_calls_replay_to_the_same_training_rows(
    ontology_facts, replay, tmp_path
):
    facts, verdict, result = _tool_call_halves(ontology_facts)
    facts = [*facts, verdict, result]
    _, mirrors, first = replay(facts)
    expected = _training(first, mirrors, tmp_path / "first")
    assert _split_files(first) == {
        ("split", "fibonacci.py"),
        ("split", "test_fibonacci.py"),
    }
    # The explicit verdict must reach a trainer, or equal bytes prove nothing.
    assert expected["sft"][0]
    for seed in range(4):
        shuffled = [
            fact.model_copy(
                update={
                    "observation_id": f"{fact.observation_id}-{seed}",
                    "captured_at": START + timedelta(minutes=5 - seed % 2),
                }
            )
            if isinstance(fact, ToolCallObservation)
            else fact
            for fact in facts
        ]
        Random(seed).shuffle(shuffled)
        _, mirrors, bundle = replay(shuffled)
        assert _evidence(bundle) == _evidence(first)
        assert _training(bundle, mirrors, tmp_path / str(seed)) == expected


@pytest.mark.parametrize("late", ["verdict", "result"])
def test_a_half_received_after_the_cutoff_changes_no_earlier_read(
    ontology_facts, postgres_store_factory, tmp_path, late
):
    facts, verdict, result = _tool_call_halves(ontology_facts)
    halves = {"verdict": verdict, "result": result}
    halves[late] = halves[late].model_copy(
        update={"captured_at": CUTOFF + timedelta(microseconds=1)}
    )
    early = halves["result" if late == "verdict" else "verdict"]

    def files(store, cutoff):
        evidence = read_developer_decisions(store, "alpha", captured_through=cutoff)
        return [d.file_path for d in evidence.decisions if d.call_ref_id == "split"]

    seen = []
    for delivered in ([early], [early, halves[late]], [halves[late], early]):
        _, store = postgres_store_factory()
        deliver(store, MirrorManager(tmp_path / f"m{len(seen)}"), [*facts, *delivered])
        seen.append(files(store, CUTOFF))
    # Before its result arrives the verdict stands without a file.
    assert seen == [[None] if late == "result" else []] * 3
    assert set(files(store, halves[late].captured_at)) == {
        "fibonacci.py",
        "test_fibonacci.py",
    }


def test_a_late_contradiction_reaches_every_standalone_reader(ontology_facts, replay):
    """The newest half can be one that no decision cites."""
    facts, verdict, result = _tool_call_halves(ontology_facts)
    late = result.model_copy(
        update={
            "observation_id": "late",
            "file_paths": ["other.py"],
            "tool_input": "another patch",
            "captured_at": CUTOFF + timedelta(minutes=5),
        }
    )
    store, mirrors, _ = replay([*facts, verdict, result])
    assert store.store_tool_call_observation(late)
    completions = assemble_attributed_completions_result(store, mirrors, "alpha")
    assert _split_files(SimpleNamespace(attributed_completions=completions.rows)) == {
        ("split", None)
    }
    rollouts = derive_rollout_result(store, mirrors, "alpha")
    for skipped in (completions.skipped, rollouts.skipped):
        assert skipped["tool_decision.conflicting_results"] == 1
    assert ("split", None) in {
        (decision.call_ref_id, decision.file_path)
        for rollout in rollouts.rollouts
        for segment in rollout.segments
        for turn in segment
        for decision in turn.decisions
    }


def test_quarantine_of_either_half_withholds_its_files_until_release(
    ontology_facts, replay, tmp_path
):
    facts, verdict, result = _tool_call_halves(ontology_facts)
    store, mirrors, before = replay([*facts, verdict, result])
    rows = _training(before, mirrors, tmp_path / "before")
    for index, (half, hidden_files, reason) in enumerate(
        (
            (result, {("split", None)}, "tool_decision.missing_result"),
            (verdict, set(), "tool_decision.unmatched_result"),
        )
    ):
        key = (FactTable.TOOL_CALL_OBSERVATIONS, half.observation_id)
        store.quarantine_fact("alpha", *key, reason="review")
        hidden = _snapshot(store, mirrors, "alpha")
        assert _split_files(hidden) == hidden_files
        assert hidden.skipped[reason] == 1
        store.release_fact("alpha", *key, reason="cleared")
        after = _snapshot(store, mirrors, "alpha")
        assert after.quarantine_revision == before.quarantine_revision + 2 * (index + 1)
        assert _evidence(after) == _evidence(before)
        assert _normalized_training(
            _training(after, mirrors, tmp_path / f"after-{index}"),
            after.quarantine_revision,
        ) == _normalized_training(rows, before.quarantine_revision)


@pytest.mark.parametrize("seed", range(3))
def test_client_extractions_replay_as_dated_evidence(postgres_store, tmp_path, seed):
    """Two readings of a multi-file patch, a deletion and a repeated gesture."""
    diff = "@@ -1,3 +1,2 @@\n a\n-gone\n c\n"
    changes = {
        "one.py": {"type": "add", "content": "alpha beta\n"},
        "two.py": {"type": "update", "unified_diff": diff},
        "three.py": {"type": "update", "unified_diff": "@@ -1 +0,0 @@\n-gone\n"},
    }
    patch = {"type": "patch_apply_end", "call_id": "call", "success": True}
    entries = [
        {"type": "session_meta", "payload": {"id": "s", "cwd": str(tmp_path)}},
        {
            "type": "event_msg",
            "timestamp": "2026-08-28T21:35:56Z",
            "payload": dict(patch, changes=changes),
        },
    ]
    batches = []
    for text in ("alpha beta\n", "replaced\n"):
        for name in changes:
            (tmp_path / name).write_text(text)
        pairs = transcript.build_pairs(entries, "s", agent="codex")
        batches.append(transcript.build_payload("s", pairs, agent="codex")["events"])
    gesture = dict(
        kind="developer_decision",
        session_id="s",
        agent_harness="codex",
        verdict_kind="explicit_accept",
    )
    batches += [batches[0], [gesture], [gesture]]
    Random(seed).shuffle(batches)

    stored = 0
    for events in batches:
        result = validate_native_events(events, org_id="alpha")
        assert not result.skips
        receipts = postgres_store.store_session_facts(
            [*result.decisions, *result.edit_observations],
            source=AttestationSource.CLIENT,
        )
        stored += sum(receipt.stored for receipt in receipts)
    # Redelivery adds nothing. Later readings and keyless gestures stay apart.
    assert stored == 2 * len(changes) + 2
    assert len(postgres_store.read_decisions("alpha")) == 2

    observations = postgres_store.read_edit_observations("alpha")
    latest = {item.file_path: item for item in latest_snapshots(observations)}
    assert {item.observed_file_text for item in latest.values()} == {"replaced\n"}
    located, unlocated = latest["two.py"], latest["three.py"]
    assert (located.operation, located.removed_text) == ("delete", "gone\n")
    assert (located.context_before, located.context_after) == ("a\n", "c")
    assert (located.context_coverage, unlocated.context_coverage) == (
        "partial",
        "unknown",
    )
    # A deletion never scores as retained text.
    fates = derive_fate_result(observations, four_gram_containment)
    assert [(fate.score, fate.fate) for fate in fates.fates] == [(0.0, "deleted")]
    reason = (
        "unsupported_operation"
        if fates.provenance.policy_version == "2"
        else "unknown_edit"
    )
    assert fates.skipped == {reason: 2}


@pytest.mark.parametrize(
    ("listed", "total", "coverage"),
    [
        (0, 0, "complete"),
        (2047, 2047, "complete"),
        (2048, 2048, "unknown"),
        (2048, 2049, "partial"),
        (2047, 2048, "partial"),
        (2048, None, "unknown"),
    ],
)
def test_push_coverage_survives_replay(postgres_store, listed, total, coverage):
    shas = [f"{number + 1:040x}" for number in range(listed)]
    payload = dict(
        ref="refs/heads/main",
        before="0" * 40,
        after=shas[-1] if shas else "a" * 40,
        repository={"id": 42, "full_name": "acme/project"},
        commits=[{"id": sha} for sha in shas],
    )
    if total is not None:
        payload["size"] = total
    for first in (True, False):
        push = parse_push(payload, org_id="alpha")
        assert push is not None
        assert postgres_store.store_push(push) is first
    [push] = postgres_store.read_pushes("alpha")
    assert push.before_sha is None
    assert push.commit_shas == shas
    assert (push.declared_commit_count, push.commit_coverage) == (total, coverage)


def test_deletion_snapshot_tie_withholds_training_until_quarantine(
    ontology_facts, replay, tmp_path
):
    accept = _alpha(ontology_facts, DeveloperDecision, decision_id="decision-recursive")
    # Leave the one implicit apply as the only possible source of eligibility.
    facts = [
        fact
        for fact in ontology_facts
        if not (
            isinstance(fact, DeveloperDecision)
            and fact.org_id == "alpha"
            and fact.verdict_kind.applied
        )
    ]
    applied = accept.model_copy(
        update={"verdict_kind": DecisionVerdictKind.IMPLICIT_APPLY}
    )
    # Without source IDs the snapshot UNIQUE index collapses the two deliveries.
    kept = EditObservation(
        **_edit_values(applied, operation="delete", source_event_id="read-1"),
        observation_id="kept",
        observed_at=applied.occurred_at,
        tool_name="Edit",
        applied_text="",
        removed_text="obsolete\n",
        context_coverage="complete",
        context_before="first\n",
        context_after="last\n",
        observed_file_text="first\nlast\n",
    )
    undone = kept.model_copy(
        update={
            "observation_id": "undone",
            "source_event_id": "read-2",
            "observed_file_text": "first\nobsolete\nlast\n",
        }
    )
    for index, order in enumerate(((kept, undone), (undone, kept))):
        store, mirrors, tied = replay([*facts, applied, *order])
        assert (
            tied.skipped["attributed_completion.edit_retention.ambiguous_snapshot"] == 1
        )
        assert not any(row.edit_retentions for row in tied.attributed_completions)
        assert _training(tied, mirrors, tmp_path / f"tied-{index}")["sft"][0] == b""

        store.quarantine_fact(
            "alpha", FactTable.EDIT_OBSERVATIONS, "undone", reason="test"
        )
        visible = _snapshot(store, mirrors, "alpha")
        raw, _ = _training(visible, mirrors, tmp_path / f"visible-{index}")["sft"]
        assert json.loads(raw)["metadata"]["eligibility_source"] == "edit_retention"
        store.release_fact(
            "alpha", FactTable.EDIT_OBSERVATIONS, "undone", reason="test"
        )
        released = _snapshot(store, mirrors, "alpha")
        assert released.skipped == tied.skipped
        assert (
            _training(released, mirrors, tmp_path / f"released-{index}")["sft"][0]
            == b""
        )


@pytest.mark.parametrize("mode", ["unanimous_only", "any_failed_fails"])
def test_workflow_recovery_survives_delayed_receipts(
    ontology_history, ontology_facts, postgres_store_factory, tmp_path, mode
):
    history = ontology_history
    seed = next(
        f
        for f in ontology_facts
        if isinstance(f, CIOutcome) and f.outcome_id == "green"
    )
    changes = (
        (history.base, "lint", CIResult.PASSED),
        (history.base, "tests", CIResult.FAILED),
        (history.source, "tests", CIResult.CANCELLED),
        (history.head, "lint", CIResult.PASSED),
        (history.head, "tests", CIResult.PASSED),
    )
    policy = RecoveryPolicy(
        ci_resolution=CIResolutionPolicy(commit_verdict=CommitVerdictPolicy(mode))
    )
    expected = run_git(history.remote, "diff", "-M", history.base, history.head)
    assert expected and expected != run_git(
        history.remote, "diff", "-M", history.source, history.head
    )
    samples = []
    for reverse in (False, True):
        _, store = postgres_store_factory()
        mirrors = MirrorManager(tmp_path / str(reverse))
        deliver(
            store, mirrors, [f for f in ontology_facts if not isinstance(f, CIOutcome)]
        )
        for i in reversed(range(len(changes))) if reverse else range(len(changes)):
            sha, name, result = changes[i]
            receipt = CUTOFF + timedelta(minutes=5 - i if reverse else i + 1)
            outcome = seed.model_copy(
                update={
                    "outcome_id": f"check-{i}",
                    "run_id": f"run-{i}",
                    "commit_sha": sha,
                    "workflow_id": name,
                    "workflow_name": name,
                    "result": result,
                    "occurred_at": START + timedelta(minutes=i),
                    "captured_at": receipt,
                }
            )
            assert store.store_ci_outcome_receipt(
                outcome, source=AttestationSource.FORGE
            ).stored
        early = derive_recovery_result(
            store, mirrors, "alpha", policy, as_of=CUTOFF + timedelta(minutes=3)
        )
        assert not early.pairs
        result = derive_recovery_result(store, mirrors, "alpha", policy)
        [pair] = result.pairs
        assert (pair.workflow_name, pair.failed_outcome_id, pair.fixed_outcome_id) == (
            "tests",
            "check-1",
            "check-4",
        )
        assert pair.recovery_diff == expected
        samples.append(pair)
    assert samples[0] == samples[1]
