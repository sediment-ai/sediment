# SPDX-License-Identifier: AGPL-3.0-or-later
"""Canonical bounds for synchronous operational reports."""

from datetime import UTC, datetime, timedelta

import pytest

from sediment_export.operational_scope import OperationalReportScope


def test_operational_scope_resolves_trailing_days_to_explicit_bounds() -> None:
    as_of = datetime(2026, 9, 6, 12, tzinfo=UTC)

    scope = OperationalReportScope.trailing_days(30, as_of=as_of)

    assert scope.cohort_start == as_of - timedelta(days=30)
    assert scope.cohort_end == as_of
    assert scope.as_of == as_of
    assert scope.max_inference_calls == 50_000


@pytest.mark.parametrize(
    ("start", "end", "as_of", "message"),
    [
        (
            datetime(2026, 8, 1),
            datetime(2026, 9, 1, tzinfo=UTC),
            datetime(2026, 9, 7, tzinfo=UTC),
            "timezone-aware",
        ),
        (
            datetime(2026, 9, 1, tzinfo=UTC),
            datetime(2026, 9, 1, tzinfo=UTC),
            datetime(2026, 9, 7, tzinfo=UTC),
            "cohort_start must precede cohort_end",
        ),
        (
            datetime(2026, 8, 1, tzinfo=UTC),
            datetime(2026, 9, 1, tzinfo=UTC),
            datetime(2026, 8, 31, tzinfo=UTC),
            "cohort_end must not follow as_of",
        ),
    ],
)
def test_operational_scope_rejects_invalid_boundaries(
    start: datetime, end: datetime, as_of: datetime, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        OperationalReportScope(start, end, as_of)


def test_operational_scope_rejects_non_positive_cohort_cap() -> None:
    with pytest.raises(ValueError, match="max_inference_calls must be positive"):
        OperationalReportScope(
            datetime(2026, 8, 1, tzinfo=UTC),
            datetime(2026, 9, 1, tzinfo=UTC),
            datetime(2026, 9, 7, tzinfo=UTC),
            max_inference_calls=0,
        )


def test_scoped_reports_ignore_unrelated_facts(
    postgres_store, postgres_engine, tmp_path
):
    from sim.report_capacity import grow, populate, reports
    from sim.capacity_capture import ORG
    from sim.capacity_workload import START

    populate(postgres_store, tmp_path, collision=True)
    run = reports(postgres_store, tmp_path)
    reference = {name: report() for name, report in run.items()}
    with postgres_engine.begin() as conn:
        conn.exec_driver_sql(
            """
        INSERT INTO inference_calls(schema_version,inference_call_id,org_id,session_id,gateway_provider,
        input_messages,output_messages,call_alias_count,observed_at,raw)
        SELECT 1,'old-'||i,%s,'prior-0','litellm','[]','[]',0,%s,'{}'
        FROM generate_series(1,50001) i
        """,
            (ORG, START - timedelta(days=60)),
        )
    for family in ("ci", "push", "notes", "decisions", "edits"):
        grow(postgres_engine, family, 50001)
    assert {name: report() for name, report in run.items()} == reference


def test_ci_diagnostics_match_complete_population(postgres_store):
    from sediment_core import CIOutcome, FactTable
    from sediment_derive import read_repository_context, derive_ci_resolution_result
    from sim.capacity_storage import ci_history
    from sim.capacity_capture import ORG
    from sim.capacity_workload import START

    seed = next(ci_history(1))
    for index, changes in enumerate(
        [
            {},
            dict(run_id="other", result="failed"),
            dict(run_id="other", run_attempt=2, result="cancelled"),
            dict(run_id="split", workflow_name="one"),
            dict(run_id="split", workflow_name="two", run_attempt=2),
            dict(run_id="missing", repo=""),
            dict(run_id="missing", run_attempt=2, branch="release"),
            dict(run_id="same", workflow_name=""),
            dict(run_id="same", run_attempt=3, workflow_name="build"),
            dict(run_id="future", captured_at=START + timedelta(days=1), repo=""),
            dict(org_id="other", repo=""),
        ]
    ):
        postgres_store.store_ci_outcome(
            CIOutcome.model_validate(
                {**seed.model_dump(), **changes, "outcome_id": f"check-{index}"}
            )
        )
    for action in (None, postgres_store.quarantine_fact, postgres_store.release_fact):
        if action:
            action(ORG, FactTable.CI_OUTCOMES, "check-4", reason="review")
        with postgres_store.read_snapshot() as snapshot:
            context = read_repository_context(snapshot, ORG, as_of=START)
            expected = derive_ci_resolution_result(
                snapshot.read_ci_outcomes(ORG), repository_context=context
            )
            assert snapshot.report_ci_counts(ORG, START) == expected.skipped
            assert snapshot.report_ci_counts(ORG, START, sources_only=True) == {
                "repository_identity_absent": 1
            }


@pytest.mark.parametrize(
    ("family", "lag"),
    [
        ("distinct_repos", 1),
        ("late_push", 60),
        ("same_commit", 1),
        ("forks", 1),
        ("inactive_baseline", 1),
        ("candidate_forks", 1),
    ],
)
def test_scoped_report_dependencies(
    postgres_store, postgres_engine, tmp_path, monkeypatch, family, lag
):
    from sim.report_capacity import MirrorManager, grow, populate, reports

    populate(postgres_store, tmp_path)
    run = reports(postgres_store, tmp_path, lag_days=lag)
    reference = {name: report() for name, report in run.items()}
    work = reference["lifecycle"]["accepted_work"]
    assert work["ci_linked"]["count"] == work["ci_passed"] == 1
    assert work["pull_request_membership"]["count"] == 1
    assert (
        reference["lifecycle"]["merge_durability"]["unique_pull_request_membership"]
        == 2
    )
    allowed = {"520", "123"} if family == "candidate_forks" else {"520"}
    original = MirrorManager.read_repository_snapshot

    def checked(self, keys):
        keys = set(keys)
        assert {k.identity.repository_id for k in keys} <= allowed
        return original(self, keys)

    monkeypatch.setattr(MirrorManager, "read_repository_snapshot", checked)
    grow(postgres_engine, family, 300 if family == "candidate_forks" else 50001)
    assert {name: report() for name, report in run.items()} == reference


@pytest.mark.parametrize("historical", [False, True])
def test_reused_report_context_observes_retries_and_quarantine(
    postgres_store, tmp_path, historical
):
    from sim.report_capacity import (
        MirrorManager,
        ORG,
        START,
        populate,
        generate_operational_model_report,
        generate_accepted_work_lifecycle_report,
    )
    from sediment_core import FactTable

    populate(postgres_store, tmp_path)
    args = postgres_store, MirrorManager(str(tmp_path / "mirrors")), ORG
    end = START + timedelta(days=1)
    scope = (
        None
        if historical
        else OperationalReportScope(START, START + timedelta(hours=1), end)
    )
    empty = OperationalReportScope(
        START + timedelta(hours=6), START + timedelta(hours=7), end
    )
    context = generate_operational_model_report(*args, empty).repository_context
    for action, passed in [
        (None, 1),
        (postgres_store.quarantine_fact, 0),
        (postgres_store.release_fact, 1),
    ]:
        if action:
            action(ORG, FactTable.CI_OUTCOMES, "selected-2", reason="test")
        model = generate_operational_model_report(
            *args, scope, now=end, repository_context=context
        )
        assert (
            model.result
            == generate_operational_model_report(*args, scope, now=end).result
        )
        (row,) = model.result.rows
        assert (row.ci_linked, row.ci_passed) == (1, passed)
        work = generate_accepted_work_lifecycle_report(
            *args, scope=scope, as_of=end, repository_context=context
        ).accepted_work
        assert (work.ci_linked.count, work.ci_passed) == (1, passed)
        context = model.repository_context


def test_historical_name_claims_and_missing_pushes(postgres_store, tmp_path):
    from sediment_core import RepositoryReadAmbiguous
    from sim.report_capacity import (
        MirrorManager,
        ORG,
        START,
        populate,
        generate_operational_model_report,
        generate_accepted_work_lifecycle_report,
    )

    populate(postgres_store, tmp_path)
    (push,) = postgres_store.read_pushes(ORG)
    for index, (repository_id, slug) in enumerate(
        [
            ("520", "synthetic/old"),
            ("900", "synthetic/old"),
            ("901", ""),
        ]
    ):
        postgres_store.store_push(
            push.model_copy(
                update={
                    "push_id": f"later-{index}",
                    "repository_id": repository_id,
                    "repo": slug,
                    "captured_at": START + timedelta(days=15),
                    "after_sha": str(index + 1) * 40,
                }
            )
        )
    args = postgres_store, MirrorManager(str(tmp_path / "mirrors")), ORG
    scope = OperationalReportScope(
        START, START + timedelta(hours=1), START + timedelta(days=60)
    )
    model = generate_operational_model_report(*args, scope)
    with pytest.raises(RepositoryReadAmbiguous):
        model.repository_context.select_repository(ORG, repo="synthetic/old")
    missing = {"repository_identity_absent": 1}
    assert model.result.repository_skipped["push_sources"] == missing
    lifecycle = generate_accepted_work_lifecycle_report(*args, scope=scope)
    assert lifecycle.repository_skipped["attribution_sources"] == missing


def test_overlapping_windows_do_not_expand_visible_calls(
    postgres_store, postgres_engine, tmp_path
):
    from sim.report_capacity import note_probes, populate

    populate(postgres_store, tmp_path)
    probes = dict(note_probes(postgres_engine, postgres_store, 50001))
    assert set(probes) == {1, 100, 1000}
    for metrics, _ in probes.values():
        assert metrics["notes"] == 0
        # Allow several full scans, but never 1,000 scans of 2,010 calls.
        assert metrics["examined"] < 10 * (50001 + 2010)


def test_capacity_rejects_dropped_retry_even_when_control_matches():
    from sim.report_capacity import valid_report

    metrics = dict(sha256="same", linked=1, passed=1, accepted=1)
    assert valid_report("model", metrics, False, "same")
    assert not valid_report("model", dict(metrics, passed=0), False, "same")
    assert not valid_report("model", metrics, False, "different")
    assert not valid_report("model", metrics, True, "same")
    assert valid_report("model", dict(metrics, accepted=0), True, "same")
    assert valid_report("lifecycle", dict(metrics, linked=0, passed=0), True, "same")
