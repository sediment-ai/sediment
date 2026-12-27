# SPDX-License-Identifier: AGPL-3.0-or-later
"""PostgreSQL enforces the source, natural and keyless identities of ADR 0003."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from itertools import count
from threading import Barrier

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.exc import IntegrityError

from sediment_core import (
    AgentHarness,
    AttestationSource,
    CallRef,
    DeveloperDecision,
    EditObservation,
    FactStore,
    FactTable,
    InferenceCall,
    InferenceMessage,
    RejectedEdit,
    SourceEventConflict,
    ToolCallPart,
    VendorRetentionObservation,
)
from sediment_core.postgres_schema import SESSION_FACT_KEYS, metadata

T0 = datetime(2026, 12, 26, tzinfo=UTC)
CLIENT = AttestationSource.CLIENT
_SCOPE = dict(org_id="acme", session_id="session", captured_at=T0)
_IDS = count()


def decision(**changes):
    return DeveloperDecision(
        **{
            **_SCOPE,
            "agent_harness": "pi",
            "verdict_kind": "explicit_accept",
            "interaction_mode": "agent",
            **changes,
        }
    )


def _edit(**changes):
    return {
        **_SCOPE,
        "agent_harness": "pi",
        "call_ref_kind": "tool_call",
        "call_ref_id": "tool",
        "operation": "replace",
        "file_path": "app.py",
        "occurred_at": T0,
        **changes,
    }


def observation(**changes):
    return EditObservation(
        **_edit(**{"applied_text": "a", "observed_file_text": "a", **changes})
    )


def rejection(**changes):
    return RejectedEdit(**_edit(**{"proposed": "a", **changes}))


def retention(**changes):
    values = _edit(**{"metric_kind": "four_gram_symmetric", "score": 0.5, **changes})
    values.pop("operation")
    return VendorRetentionObservation(**values)


def receipts(store, *facts):
    return store.store_session_facts(list(facts), source=CLIENT)


def stored(store, *facts):
    return [receipt.stored for receipt in receipts(store, *facts)]


BUILDERS = [decision, observation, rejection, retention]


def test_live_keys_name_no_harness_and_no_sentinel(postgres_engine):
    with postgres_engine.connect() as connection:
        indexes = connection.scalars(
            text("SELECT indexdef FROM pg_indexes WHERE schemaname = 'public'")
        ).all()
        columns = connection.execute(
            text(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = 'public'"
            )
        ).all()
    unique = [sql for sql in indexes if "UNIQUE" in sql]
    assert len(unique) > 20
    assert not [sql for sql in indexes if "claude-code" in sql]
    assert not [sql for sql in unique if "coalesce" in sql.lower()]
    assert "call_alias_count" not in {column for _, column in columns}
    assert ("developer_decisions", "edit_retention_score") not in columns


def test_absence_is_equal_only_where_the_key_says_so():
    """NULLS NOT DISTINCT follows the declared optional components."""
    for name, keys in SESSION_FACT_KEYS.items():
        indexes = {index.name: index for index in metadata.tables[name].indexes}
        for key in keys:
            options = indexes[key.name].dialect_options["postgresql"]
            assert options["nulls_not_distinct"] == bool(key.optional), key.name
            assert key.optional <= set(key.columns), key.name


# ── Source keys ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("build", BUILDERS)
def test_a_retried_source_event_returns_the_retained_fact(postgres_store, build):
    first = build(source_event_id="event", raw={"attempt": 1})
    # Receipt time and the raw payload can change between attempts.
    retry = build(
        source_event_id="event", raw={"attempt": 2}, captured_at=T0 + timedelta(1)
    )
    [original] = receipts(postgres_store, first)
    [repeated] = receipts(postgres_store, retry)
    assert original.stored
    assert (repeated.stored, repeated.conflict) == (False, False)
    assert repeated.fact_id == original.fact_id


@pytest.mark.parametrize(
    ("build", "changed"),
    [
        (decision, {"verdict_kind": "explicit_reject"}),
        (observation, {"applied_text": "b"}),
        (rejection, {"proposed": "b"}),
        (retention, {"score": 0.75}),
    ],
)
def test_a_reused_source_event_is_a_conflict(postgres_store, caplog, build, changed):
    [original] = receipts(postgres_store, build(source_event_id="event"))
    other = build(source_event_id="event", **changed)
    sibling = build(source_event_id="sibling")
    conflict, stored_sibling = receipts(postgres_store, other, sibling)
    assert (conflict.stored, conflict.conflict) == (False, True)
    assert conflict.fact_id == original.fact_id
    # One contradictory event never costs a valid sibling.
    assert stored_sibling.stored
    assert "source_event_conflict" in caplog.text
    with pytest.raises(SourceEventConflict):
        postgres_store._store_or_raise([other])


@pytest.mark.parametrize("build", BUILDERS)
def test_a_source_event_id_is_scoped(postgres_store, build):
    """Another tenant, harness or Session can use the same ID."""
    assert (
        stored(
            postgres_store,
            build(source_event_id="event"),
            build(source_event_id="event", org_id="other"),
            build(source_event_id="event", agent_harness="codex"),
            build(source_event_id="event", session_id="other"),
        )
        == [True] * 4
    )


def test_one_event_can_emit_several_parts(postgres_store):
    parts = [
        dict(source_event_id="event", file_path=path, edit_part_index=index)
        for path, index in (("a.py", 0), ("a.py", 1), ("b.py", 0), ("c.py", None))
    ]
    for build in (observation, rejection):
        facts = [build(**part) for part in parts]
        assert stored(postgres_store, *facts) == [True] * 4
        assert stored(postgres_store, *(build(**part) for part in parts)) == [False] * 4
    files = [
        decision(source_event_id="patch", file_path=path)
        for path in ("a.py", "b.py", None)
    ]
    assert stored(postgres_store, *files) == [True] * 3


def test_different_event_ids_outrank_an_equal_natural_key(postgres_store):
    assert (
        stored(
            postgres_store,
            observation(source_event_id="one"),
            observation(source_event_id="two"),
            observation(),
        )
        == [True] * 3
    )


# ── Natural keys ───────────────────────────────────────────────────────────


def test_a_dated_decision_on_a_named_target_collapses(postgres_store):
    for target in (
        dict(call_ref_kind="tool_call", call_ref_id="tool"),
        dict(file_path="app.py"),
        dict(call_ref_kind="tool_call", call_ref_id="tool", file_path="app.py"),
    ):
        assert stored(
            postgres_store,
            decision(occurred_at=T0, **target),
            decision(occurred_at=T0, **target),
            decision(occurred_at=T0 + timedelta(microseconds=1), **target),
        ) == [True, False, True]


def test_an_undated_apply_of_one_tool_call_collapses(postgres_store):
    write = dict(
        verdict_kind="implicit_apply",
        call_ref_kind="tool_call",
        call_ref_id="tool",
        tool_name="Write",
    )
    assert stored(
        postgres_store,
        decision(**write),
        decision(**write),
        decision(**write, file_path="app.py"),
        decision(**{**write, "call_ref_id": "other"}),
    ) == [True, False, True, True]


def test_the_natural_keys_do_not_depend_on_the_harness(postgres_store):
    for harness in AgentHarness:
        fact = dict(agent_harness=harness, file_path="app.py", occurred_at=T0)
        assert stored(postgres_store, decision(**fact), decision(**fact)) == [
            True,
            False,
        ]


def test_an_edit_keeps_each_dated_snapshot(postgres_store):
    later = T0 + timedelta(minutes=5)
    assert stored(
        postgres_store,
        observation(observed_at=T0, observed_file_text="a"),
        observation(observed_at=T0, observed_file_text="a"),
        observation(observed_at=later, observed_file_text=""),
        # A producer that sends no time claims one observation of each part.
        observation(),
        observation(),
    ) == [True, False, True, True, False]
    assert [
        row.observed_at for row in postgres_store.read_edit_observations("acme")
    ].count(None) == 1


def test_a_refused_call_keeps_each_part(postgres_store):
    parts = [
        rejection(file_path=path, edit_part_index=index, proposed=f"{path}{index}")
        for path, index in (("a.py", 0), ("a.py", 1), ("b.py", None))
    ]
    assert stored(postgres_store, *parts) == [True] * 3
    assert stored(postgres_store, *parts) == [False] * 3
    assert {row.proposed for row in postgres_store.read_rejected_edits("acme")} == {
        "a.py0",
        "a.py1",
        "b.pyNone",
    }


@pytest.mark.parametrize(
    "changed",
    [
        {"metric_kind": "no_revert"},
        {"observation_delay_ms": 30_000},
        {"observation_delay_ms": None},
        {"file_path": "other.py"},
        {"call_ref_kind": "model_call"},
        {"occurred_at": T0 + timedelta(seconds=1)},
    ],
)
def test_each_vendor_measurement_is_its_own_fact(postgres_store, changed):
    base = dict(observation_delay_ms=0)
    assert stored(
        postgres_store,
        retention(**base),
        retention(**base),
        retention(**{**base, **changed}),
    ) == [True, False, True]


def test_concurrent_redelivery_keeps_one_fact(postgres_engine):
    barrier = Barrier(4)

    def deliver(_):
        facts = [
            decision(source_event_id="event"),
            decision(file_path="app.py", occurred_at=T0),
        ]
        barrier.wait(timeout=10)
        return receipts(FactStore(postgres_engine), *facts)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(deliver, range(4)))
    rows = FactStore(postgres_engine).read_decisions("acme")
    assert len(rows) == 2
    for position in range(2):
        column = [result[position] for result in results]
        assert sum(receipt.stored for receipt in column) == 1
        assert len({receipt.fact_id for receipt in column}) == 1
        assert not any(receipt.conflict for receipt in column)


# ── Keyless ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "fact",
    [
        # No ID and no time.
        decision,
        # A time alone names neither a call nor a file.
        lambda: decision(occurred_at=T0),
        # A person can answer the same prompt twice.
        lambda: decision(call_ref_kind="tool_call", call_ref_id="tool"),
        lambda: decision(file_path="app.py", verdict_kind="implicit_apply"),
        # One request can contain two edits of one file.
        lambda: retention(occurred_at=None, observation_delay_ms=0),
    ],
)
def test_unproved_occurrences_all_survive(postgres_store, fact):
    assert stored(postgres_store, fact(), fact()) == [True, True]
    assert stored(postgres_store, fact()) == [True]


# ── Constraints that the models also enforce ───────────────────────────────


@pytest.mark.parametrize(
    ("fact", "changed"),
    [
        (decision, {"call_ref_kind": "tool_call"}),
        (decision, {"call_ref_id": "tool"}),
        (decision, {"call_ref_kind": "request", "call_ref_id": "tool"}),
        (decision, {"file_path": ""}),
        (decision, {"tool_name": ""}),
        (decision, {"verdict_kind": "accepted"}),
        (observation, {"call_ref_kind": None}),
        (observation, {"operation": "patch"}),
        (observation, {"context_coverage": "complete"}),
        (observation, {"context_before": ""}),
        (rejection, {"edit_part_index": -1}),
        (retention, {"score": 1.5}),
        (retention, {"score": float("nan")}),
        (retention, {"call_ref_id": None}),
    ],
)
def test_the_database_refuses_an_invalid_row(postgres_engine, fact, changed):
    table = {
        decision: "developer_decisions",
        observation: "edit_observations",
        rejection: "rejected_edits",
        retention: "vendor_retention_observations",
    }[fact]
    row = {**fact().model_dump(mode="python"), **changed}
    with pytest.raises(IntegrityError), postgres_engine.begin() as connection:
        connection.execute(insert(metadata.tables[table]).values(**row))


# ── Typed alias index ──────────────────────────────────────────────────────


def call(model_call_id, *tool_ids, session="session"):
    return InferenceCall(
        inference_call_id=f"call-{next(_IDS)}",
        org_id="acme",
        session_id=session,
        gateway_provider="litellm",
        model_call_id=model_call_id,
        input_messages=[],
        output_messages=[
            InferenceMessage(
                role="assistant",
                parts=[ToolCallPart(id=item, name="edit") for item in tool_ids],
            )
        ],
        observed_at=T0,
        captured_at=T0,
    )


def test_tool_ids_come_from_the_index_when_a_model_call_id_exists(
    postgres_store, postgres_engine
):
    fact = call("same-text", "same-text", "tool")
    postgres_store.store_inference_call(fact)
    with postgres_engine.begin() as connection:
        # The reader can't fall back to content that no longer agrees.
        connection.exec_driver_sql("UPDATE inference_calls SET output_messages = '[]'")
    [evidence] = postgres_store.read_compatibility_inference_evidence("acme", "session")
    assert evidence.tool_call_ids == ("same-text", "tool")
    [owner] = postgres_store.read_inference_call_identity_witnesses(
        "acme",
        call_refs={CallRef("session", "tool_call", "tool")},
        captured_through=T0,
    )
    assert owner.inference_call_id == fact.inference_call_id


def test_the_alias_index_holds_full_width_identifiers(postgres_store, postgres_engine):
    """A 2,704-byte B-tree entry can't hold these, and neither may be cut."""
    wide = [chr(0x1F600 + index % 64) * 3_000 for index in range(2)]
    session = chr(0x1F680) * 3_000
    facts = [call(None, item, session=session) for item in wide]
    for fact in facts:
        assert postgres_store.store_inference_call(fact)
    for item, fact in zip(wide, facts, strict=True):
        [owner] = postgres_store.read_inference_call_identity_witnesses(
            "acme",
            call_refs={CallRef(session, "tool_call", item)},
            captured_through=T0,
        )
        assert owner.inference_call_id == fact.inference_call_id
        assert owner.tool_call_ids == (item,)
    # A shared prefix isn't a match.
    assert not postgres_store.read_inference_call_identity_witnesses(
        "acme",
        call_refs={CallRef(session, "tool_call", wide[0][:-1])},
        captured_through=T0,
    )
    with postgres_engine.connect() as connection:
        definition = connection.scalar(
            text(
                "SELECT indexdef FROM pg_indexes "
                "WHERE indexname = 'ix_inference_call_aliases_lookup'"
            )
        )
    assert "USING hash" in definition


def test_a_duplicate_call_writes_no_alias(postgres_store, postgres_engine):
    first = call("model", "tool")
    assert postgres_store.store_inference_call(first)
    assert not postgres_store.store_inference_call(call("model", "changed"))
    aliases = metadata.tables["inference_call_aliases"]
    with postgres_engine.connect() as connection:
        rows = connection.execute(
            select(aliases.c.session_id, aliases.c.alias_kind, aliases.c.call_ref_id)
        ).all()
    assert sorted(rows) == [
        ("session", "model_call", "model"),
        ("session", "tool_call", "tool"),
    ]


# ── Vendor retention as a Session Fact ─────────────────────────────────────


def test_vendor_retention_supplies_session_metadata_and_quarantine(postgres_store):
    fact = retention(user_id="dev", raw={"authorization": "Bearer synthetic-value-1"})
    [receipt] = receipts(postgres_store, fact)
    [session] = postgres_store.read_sessions("acme")
    assert (session.session_id, session.user_id) == ("session", "dev")
    [row] = postgres_store.read_vendor_retention_observations(
        "acme", captured_through=T0, session_ids={"session"}, limit=1
    )
    assert row.raw == {"authorization": "Bearer [REDACTED_CREDENTIAL]"}
    [change] = row.ingest_transformations
    assert change.location == "/raw"
    dossier = postgres_store.read_session_dossier("acme", "session")
    [event] = dossier.timeline
    assert (event.event_type, event.score) == ("vendor_retention_observation", 0.5)

    kind = FactTable.VENDOR_RETENTION_OBSERVATIONS
    postgres_store.quarantine_fact("acme", kind, receipt.fact_id, reason="review")
    assert not postgres_store.read_vendor_retention_observations("acme")
    assert not postgres_store.read_sessions("acme")
    inventory = postgres_store.count_fact_inventory("acme")["tables"][kind.value]
    assert inventory == {"total": 1, "visible": 0}
    postgres_store.release_fact("acme", kind, receipt.fact_id, reason="reviewed")
    assert len(postgres_store.read_vendor_retention_observations("acme")) == 1


def test_undated_events_follow_dated_ones_in_the_timeline(postgres_store):
    receipts(postgres_store, decision(), decision(file_path="a.py", occurred_at=T0))
    dossier = postgres_store.read_session_dossier("acme", "session")
    assert [event.occurred_at for event in dossier.timeline] == [T0, None]


def test_source_conflicts_return_only_compact_receipts(postgres_engine):
    from sqlalchemy import event

    store = FactStore(postgres_engine)
    original = observation(
        source_event_id="stable", observed_file_text="x" * (256 * 1024)
    )
    [first] = receipts(store, original)
    projections = []

    def capture_columns(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT") and "incoming" in statement:
            projections.append(tuple(column.name for column in cursor.description))

    event.listen(postgres_engine, "after_cursor_execute", capture_columns)
    try:
        repeated = [observation(source_event_id="stable") for _ in range(64)]
        results = receipts(
            store, *repeated, original.model_copy(update={"observation_id": "other"})
        )
    finally:
        event.remove(postgres_engine, "after_cursor_execute", capture_columns)
    assert all(not row.stored and row.fact_id == first.fact_id for row in results)
    assert [row.conflict for row in results] == [True] * 64 + [False]
    assert projections
    assert all(
        set(names) <= {"position", "retained_id", "conflict"} for names in projections
    )


def test_mixed_session_fact_receipts_follow_input_order(postgres_store):
    score = retention(source_event_id="metric")
    choice = decision(source_event_id="choice")
    changed = retention(source_event_id="metric", score=0.25)
    results = receipts(postgres_store, score, choice, changed, choice)
    assert [(row.fact_id, row.stored, row.conflict) for row in results] == [
        (score.retention_observation_id, True, False),
        (choice.decision_id, True, False),
        (score.retention_observation_id, False, True),
        (choice.decision_id, False, False),
    ]


def test_primary_key_collision_requires_matching_tenant(postgres_store):
    original = decision(decision_id="fixed-id", verdict_kind="explicit_accept")
    [first] = receipts(postgres_store, original)
    assert first.stored
    # Same-tenant primary-key retry resolves to the retained Fact.
    [same] = receipts(postgres_store, original)
    assert (same.fact_id, same.stored, same.conflict) == ("fixed-id", False, False)
    # Cross-tenant primary-key collisions must raise instead of returning a foreign receipt.
    with pytest.raises(ValueError, match="conflicts with a retained Fact"):
        receipts(
            postgres_store,
            decision(decision_id="fixed-id", org_id="other"),
        )


def test_vendor_retention_score_rejects_bool_and_string_coercion():
    from pydantic import ValidationError

    for bad in (True, False, "0.5"):
        with pytest.raises(ValidationError):
            retention(score=bad)
