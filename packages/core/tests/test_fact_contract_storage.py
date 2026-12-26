# SPDX-License-Identifier: AGPL-3.0-or-later
"""PostgreSQL enforces the clocks, attestation, JSON and Push contracts (ADR 0032)."""

import json
from datetime import UTC, datetime, timedelta
from itertools import permutations

import pytest
from pydantic import ValidationError
from sqlalchemy import insert, select, text, update
from sqlalchemy.exc import IntegrityError

from sediment_core import (
    AttestationSource,
    CIOutcome,
    CIProvider,
    ComputeAllocation,
    FactTable,
    InferenceCall,
    InferenceMessage,
    Push,
    RepositoryIdentityConflict,
    RepositoryReadAmbiguous,
    SessionCommitObservation,
    TextPart,
    ToolCallPart,
)
from sediment_core.evidence import ContextCommitAnchor, EvidenceReference
from sediment_core.postgres_schema import (
    ci_outcomes,
    fact_quarantine,
    inference_calls,
    push_commits,
    pushes,
)

T0 = datetime(2026, 9, 20, tzinfo=UTC)
ORG = "acme"
HEAD, OTHER = "a" * 40, "b" * 40
IDENTITY = dict(
    repo="acme/project",
    repository_provider="github",
    repository_host="github.com",
    repository_id="101",
)
CI, FORGE = AttestationSource.CI, AttestationSource.FORGE


def ci(identifier="ci", **overrides):
    return CIOutcome(
        **dict(
            outcome_id=identifier,
            org_id=ORG,
            provider="github_actions",
            run_id="run",
            run_attempt=1,
            commit_sha=HEAD,
            branch="main",
            result="passed",
            captured_at=T0,
            **IDENTITY,
        )
        | overrides
    )


def push(identifier="push", **overrides):
    return Push(
        **dict(
            push_id=identifier,
            org_id=ORG,
            provider="github",
            clone_url="https://github.com/acme/project.git",
            ref="refs/heads/main",
            before_sha=OTHER,
            after_sha=HEAD,
            captured_at=T0,
            **IDENTITY,
        )
        | overrides
    )


def observation(identifier="edge", **overrides):
    return SessionCommitObservation(
        **dict(
            observation_id=identifier,
            org_id=ORG,
            session_id="session",
            commit_sha=HEAD,
            captured_at=T0,
            **IDENTITY,
        )
        | overrides
    )


def call(identifier="call", **overrides):
    return InferenceCall(
        **dict(
            inference_call_id=identifier,
            org_id=ORG,
            session_id="session",
            gateway_provider="litellm",
            input_messages=[],
            output_messages=[],
            observed_at=T0,
            captured_at=T0,
        )
        | overrides
    )


def test_every_restored_check_binds_the_live_database(postgres_store, postgres_engine):
    postgres_store.store_ci_outcome(ci())
    postgres_store.quarantine_fact(ORG, FactTable.CI_OUTCOMES, "ci", reason="review")
    refused = [
        *(
            (f"ck_ci_outcomes_{column}", update(ci_outcomes).values({column: value}))
            for column in (
                "run_url",
                "provider_result",
                "error_type",
                "source_event_type",
                "source_spec_version",
            )
            for value in ("", " padded", "padded\n")
        ),
        ("ck_ci_outcomes_reason", update(ci_outcomes).values(reason="x" * 4097)),
        ("ck_quarantine_reason", update(fact_quarantine).values(reason=" \t\n")),
    ]
    assert len({name for name, _ in refused}) == 7
    for name, statement in refused:
        with (
            pytest.raises(IntegrityError) as error,
            postgres_engine.begin() as connection,
        ):
            connection.execute(statement)
        assert error.value.orig.diag.constraint_name == name


def test_json_keeps_key_order_and_number_spelling(postgres_store, postgres_engine):
    arguments = {"z": 1.0, "a": {"y": 1, "b": 100.0, "c": 2**100}, "m": [1, 1.0]}
    fact = call(
        raw={"z": 1, "a": 1.0},
        output_messages=[
            InferenceMessage(
                role="assistant",
                parts=[ToolCallPart(id="t", name="Edit", arguments=arguments)],
            )
        ],
    )
    postgres_store.store_inference_call(fact)
    [stored] = postgres_store.read_inference_calls(ORG)
    [part] = stored.output_messages[0].parts
    assert json.dumps(part.arguments) == json.dumps(arguments)
    assert json.dumps(stored.raw) == '{"z": 1, "a": 1.0}'
    with postgres_engine.begin() as connection:
        # A direct writer can spell a number that Python would print differently.
        connection.exec_driver_sql("UPDATE inference_calls SET raw = '{\"n\": 1e2}'")
        assert connection.scalar(text("SELECT raw::text FROM inference_calls")) == (
            '{"n": 1e2}'
        )
        assert connection.scalar(select(inference_calls.c.raw_bytes)) == 10


def test_part_extraction_returns_only_the_selected_part(postgres_store):
    parts = [TextPart(content="first"), TextPart(content="second λ")]
    postgres_store.store_inference_call(
        call(output_messages=[InferenceMessage(role="assistant", parts=parts)])
    )
    reference = EvidenceReference("call", "output", 0, 1)
    [item] = postgres_store.read_evidence_parts(ORG, "session", [reference]).items
    assert (item.role, item.part) == ("assistant", parts[1])


def test_transformations_name_the_change_without_the_original(postgres_store):
    secret = "sk-proj-" + "abcdefghijklmnopqrstuvwxyz"
    fact = call(
        input_messages=[
            InferenceMessage(role="user", parts=[TextPart(content=f"use {secret}")])
        ],
        output_messages=[
            InferenceMessage(
                role="assistant",
                parts=[
                    TextPart(content="nul\x00 lone\ud800"),
                    ToolCallPart(
                        id="t",
                        name="run",
                        arguments={"bad": float("nan"), "big": 10**5000, "ok": 1.5},
                    ),
                ],
            )
        ],
        raw={"a\x00": 1, "a\ufffd": 2, "b": 3},
    )
    assert postgres_store.store_inference_call(fact)
    [stored] = postgres_store.read_inference_calls(ORG)
    text_part, tool = stored.output_messages[0].parts
    assert text_part.content == "nul\ufffd lone\ufffd"
    assert tool.arguments == {"bad": None, "big": None, "ok": 1.5}
    # Two keys can't collapse into one, so no captured sibling disappears.
    assert sorted(stored.raw.values()) == [1, 2, 3]
    audit = {
        (item.location, item.operation.value, item.reason.value)
        for item in stored.ingest_transformations
    }
    output = "/output_messages/0/parts"
    assert {
        ("/input_messages/0/parts/0/content", "redacted", "provider_key"),
        (f"{output}/0/content", "replaced", "nul_code_point"),
        (f"{output}/0/content", "replaced", "unpaired_surrogate"),
        (f"{output}/1/arguments", "nulled", "non_finite_number"),
        (f"{output}/1/arguments", "nulled", "number_out_of_range"),
        ("/raw", "replaced", "nul_code_point"),
    } <= audit
    assert secret not in stored.model_dump_json()


@pytest.mark.parametrize("bad", ["\x00", "\ud800"])
@pytest.mark.parametrize("field", ["session_id", "org_id", "model_call_id"])
def test_identities_reject_what_descriptive_content_replaces(field, bad):
    with pytest.raises(ValidationError):
        call(**{field: f"id{bad}"})


def test_normalization_never_merges_distinct_identities():
    # KELVIN SIGN lowercases to an ASCII k; NBSP is not ASCII padding.
    with pytest.raises(ValidationError):
        push(repo="acme/\u212anob")
    with pytest.raises(ValidationError):
        push(repository_host="\u212anob.example")
    assert call(session_id="\u00a0session").session_id == "\u00a0session"
    assert call(session_id=" \t\r\nsession\n").session_id == "session"


def test_push_commits_keep_order_and_follow_only_a_retained_push(
    postgres_store, postgres_engine
):
    first = push(
        commit_shas=["c" * 40, HEAD], commit_coverage="partial", declared_commit_count=9
    )
    assert postgres_store.store_push(first)
    assert not postgres_store.store_push(first)
    # Same delivery under a fresh Fact ID: the first row and its list win.
    assert not postgres_store.store_push(first.model_copy(update={"push_id": "retry"}))
    assert postgres_store.read_pushes(ORG) == [first]
    with postgres_engine.connect() as connection:
        rows = connection.execute(
            select(
                push_commits.c.push_id,
                push_commits.c.ordinal,
                push_commits.c.commit_sha,
            ).order_by(push_commits.c.ordinal)
        ).all()
    assert rows == [("push", 0, "c" * 40), ("push", 1, HEAD)]
    with pytest.raises(RepositoryIdentityConflict):
        postgres_store.store_push(
            first.model_copy(update={"push_id": "changed", "commit_shas": [HEAD]})
        )


def test_push_commits_reject_another_tenant_or_repository(
    postgres_store, postgres_engine
):
    postgres_store.store_push(push())
    postgres_store.store_push(push("elsewhere", repository_id="202"))
    postgres_store.store_push(push("foreign", org_id="other"))
    with postgres_engine.connect() as connection:
        keys = {
            row.push_id: row
            for row in connection.execute(
                select(pushes.c.push_id, pushes.c.org_id, pushes.c.repository_pk)
            )
        }
    own = keys["push"]
    for values in (
        dict(org_id="other", repository_pk=own.repository_pk),
        dict(org_id=ORG, repository_pk=keys["elsewhere"].repository_pk),
        dict(org_id="other", repository_pk=keys["foreign"].repository_pk),
        dict(org_id=ORG, repository_pk=own.repository_pk, push_id="absent"),
    ):
        with (
            pytest.raises(IntegrityError) as error,
            postgres_engine.begin() as connection,
        ):
            connection.execute(
                insert(push_commits).values(
                    {"push_id": "push", "ordinal": 0, "commit_sha": HEAD} | values
                )
            )
        assert error.value.orig.diag.constraint_name == "fk_push_commits_push"


def test_failed_commit_list_rolls_back_its_push(postgres_store, postgres_engine):
    with postgres_engine.begin() as connection:
        connection.exec_driver_sql(
            "ALTER TABLE push_commits ADD CONSTRAINT refuse CHECK (ordinal < 1)"
        )
    try:
        with pytest.raises(IntegrityError):
            postgres_store.store_push(push(commit_shas=[OTHER, HEAD]))
    finally:
        # Later tests on this worker share the database.
        with postgres_engine.begin() as connection:
            connection.exec_driver_sql(
                "ALTER TABLE push_commits DROP CONSTRAINT refuse"
            )
    assert postgres_store.read_pushes(ORG) == []


def test_branch_creation_has_no_before_sha_and_one_natural_key(postgres_store):
    created = push(before_sha=None)
    assert postgres_store.store_push(created)
    assert not postgres_store.store_push(created.model_copy(update={"push_id": "x"}))
    assert postgres_store.read_pushes(ORG)[0].before_sha is None
    with pytest.raises(ValidationError):
        push(before_sha="0" * 40)


@pytest.mark.parametrize(
    "values",
    [
        dict(commit_shas=[HEAD], commit_coverage="complete", declared_commit_count=2),
        dict(commit_shas=[HEAD], commit_coverage="partial", declared_commit_count=1),
        dict(commit_shas=[OTHER, HEAD], declared_commit_count=1),
    ],
)
def test_push_coverage_cannot_contradict_its_count(values):
    with pytest.raises(ValidationError):
        push(**values)


@pytest.mark.parametrize("attempt", [1, None])
@pytest.mark.parametrize("instance", ["ci.example", None])
@pytest.mark.parametrize("order", list(permutations((CI, FORGE))))
def test_ci_sources_stay_distinct_and_retries_collapse(
    postgres_store, attempt, instance, order
):
    base = ci(run_attempt=attempt, ci_instance_host=instance)
    for source in order:
        fact = base.model_copy(update={"outcome_id": source.value})
        receive = postgres_store.store_ci_outcome_receipt
        assert receive(fact, source=source).stored
        retry = receive(
            fact.model_copy(update={"outcome_id": f"{source.value}-retry"}),
            source=source,
        )
        assert (retry.stored, retry.fact_id) == (False, source.value)
    assert {
        (item.outcome_id, item.attestation)
        for item in postgres_store.read_ci_outcomes(ORG)
    } == {(source.value, source) for source in order}
    lookup = postgres_store.read_ci_outcome_by_run(
        ORG, CIProvider.GITHUB_ACTIONS, "run", run_attempt=attempt
    )
    assert lookup.attestation is FORGE


@pytest.mark.parametrize(
    "order", list(permutations(((CI, "failed"), (FORGE, "passed"))))
)
def test_contradictory_sources_are_kept_and_named(postgres_store, order):
    for source, result in order:
        postgres_store.store_ci_outcome_receipt(
            ci(source.value, result=result), source=source
        )
    assert len(postgres_store.read_ci_outcomes(ORG)) == 2
    with pytest.raises(RepositoryReadAmbiguous, match="contradictory_ci_receipts"):
        postgres_store.read_ci_outcome_by_run(
            ORG, CIProvider.GITHUB_ACTIONS, "run", run_attempt=1
        )


def test_missing_workflow_metadata_does_not_contradict_a_known_value(postgres_store):
    signed = ci("signed", workflow_id="42", workflow_path="ci.yml", workflow_name="CI")
    postgres_store.store_ci_outcome_receipt(signed, source=FORGE)
    postgres_store.store_ci_outcome_receipt(ci("other"), source=CI)
    found = postgres_store.read_ci_outcome_by_run(
        ORG, CIProvider.GITHUB_ACTIONS, "run", run_attempt=1
    )
    assert found.outcome_id == signed.outcome_id


def test_one_source_cannot_change_its_own_receipt(postgres_store):
    receive = postgres_store.store_ci_outcome_receipt
    receive(ci(), source=CI)
    with pytest.raises(RepositoryIdentityConflict):
        receive(ci("changed", result="failed"), source=CI)
    with pytest.raises(RepositoryIdentityConflict):
        receive(ci("numbers", pr_numbers=[4]), source=CI)
    assert [item.outcome_id for item in postgres_store.read_ci_outcomes(ORG)] == ["ci"]


@pytest.mark.parametrize("offline", [False, True])
def test_the_verified_source_replaces_every_claimed_one(postgres_store, offline):
    claimed = dict(attestation=FORGE)
    postgres_store.store_ci_outcome_receipt(
        ci(**claimed), source=None if offline else CI
    )
    postgres_store.store_session_commit_observation(
        observation(**claimed), source=None if offline else AttestationSource.CLIENT
    )
    postgres_store.store_compute_allocation_receipt(
        ComputeAllocation(
            org_id=ORG,
            session_id="session",
            allocation_source="default",
            cpu_millicores=1000,
            occurred_at=T0,
            **claimed,
        ),
        source=None if offline else AttestationSource.PLATFORM,
    )
    expected = [CI, AttestationSource.CLIENT, AttestationSource.PLATFORM]
    assert [
        fact.attestation
        for fact in (
            *postgres_store.read_ci_outcomes(ORG),
            *postgres_store.read_session_commit_observations(ORG),
            *postgres_store.read_compute_allocations(ORG),
        )
    ] == ([AttestationSource.CLIENT] * 3 if offline else expected)


def test_pull_request_numbers_are_canonical_and_positive(
    postgres_store, postgres_engine
):
    postgres_store.store_ci_outcome(ci(pr_numbers=[9, 4, 9]))
    assert postgres_store.read_ci_outcomes(ORG)[0].pr_numbers == [4, 9]
    with pytest.raises(ValidationError):
        ci(pr_numbers=[0])
    for numbers in ([0], [4, -1], [None]):
        with (
            pytest.raises(IntegrityError) as error,
            postgres_engine.begin() as connection,
        ):
            connection.execute(update(ci_outcomes).values(pr_numbers=numbers))
        assert error.value.orig.diag.constraint_name == "ck_ci_outcomes_pr_numbers"


def test_commit_match_needs_a_visible_granted_observation_and_no_push(postgres_store):
    postgres_store.store_inference_call(call())
    postgres_store.store_inference_call(call("hidden", session_id="ungranted"))
    postgres_store.store_session_commit_observation(observation())
    postgres_store.store_session_commit_observation(
        observation("ungranted", session_id="ungranted")
    )
    postgres_store.store_session_commit_observation(
        observation("foreign", org_id="other")
    )
    anchor = ContextCommitAnchor("github", "github.com", "101", HEAD)

    def matches(commit=anchor):
        with (
            postgres_store.read_snapshot() as snapshot,
            snapshot.stream_context_discovery_source(ORG, ["session"], commit) as (
                meta,
                items,
            ),
        ):
            assert {session for session, _ in items} <= {"session"}
            return {
                item.session_id: item.commit_match.observation_id
                for item in meta.sessions
                if item.commit_match
            }

    assert postgres_store.read_pushes(ORG) == []
    assert matches() == {"session": "edge"}
    assert matches(ContextCommitAnchor("github", "github.com", "202", HEAD)) == {}
    assert matches(ContextCommitAnchor("github", "github.com", "101", OTHER)) == {}
    postgres_store.quarantine_fact(
        ORG, FactTable.SESSION_COMMIT_OBSERVATIONS, "edge", reason="review"
    )
    assert matches() == {}


def test_as_of_uses_receipt_time_and_never_the_event_clock(postgres_store):
    cutoff = T0 + timedelta(hours=1)
    late = cutoff + timedelta(microseconds=1)
    # Every event time precedes the cutoff; only the receipt time decides.
    postgres_store.store_inference_call(call("early", captured_at=cutoff))
    postgres_store.store_inference_call(call("late", captured_at=late))
    postgres_store.store_ci_outcome(ci("early", occurred_at=T0, captured_at=cutoff))
    postgres_store.store_ci_outcome(
        ci("late", run_id="late", occurred_at=T0, captured_at=late)
    )
    postgres_store.store_push(push("early", occurred_at=T0, captured_at=cutoff))
    postgres_store.store_push(
        push("late", ref="refs/heads/late", occurred_at=T0, captured_at=late)
    )
    postgres_store.store_session_commit_observation(
        observation("early", occurred_at=T0, captured_at=cutoff)
    )
    postgres_store.store_session_commit_observation(
        observation("late", commit_sha=OTHER, occurred_at=T0, captured_at=late)
    )
    for read, key in (
        (postgres_store.read_inference_call_summaries, "inference_call_id"),
        (postgres_store.read_ci_outcomes, "outcome_id"),
        (postgres_store.read_pushes, "push_id"),
    ):
        assert [getattr(f, key) for f in read(ORG, captured_through=cutoff)] == [
            "early"
        ]
    assert [
        item.observation_id
        for item in postgres_store.read_session_commit_observations(ORG, as_of=cutoff)
    ] == ["early"]
    assert [
        item.inference_call_id
        for item in postgres_store.read_inference_calls(ORG, since=late)
    ] == ["late"]


def test_allocation_sequence_separates_resizes_at_one_instant(
    postgres_store, postgres_engine
):
    def allocation(identifier, seq, cpu):
        return ComputeAllocation(
            allocation_id=identifier,
            org_id=ORG,
            session_id="session",
            allocation_source="default",
            cpu_millicores=cpu,
            occurred_at=T0,
            captured_at=T0,
            allocation_seq=seq,
        )

    store = postgres_store.store_compute_allocation
    assert store(allocation("one", 1, 1000)) and store(allocation("two", 2, 1000))
    assert not store(allocation("again", 2, 1000))
    assert store(allocation("unsequenced", None, 1000))
    assert not store(allocation("unsequenced-again", None, 1000))
    with (
        pytest.raises(IntegrityError) as error,
        postgres_engine.begin() as connection,
    ):
        connection.exec_driver_sql("UPDATE compute_allocations SET allocation_seq = -1")
    assert (
        error.value.orig.diag.constraint_name == "ck_compute_allocations_allocation_seq"
    )
