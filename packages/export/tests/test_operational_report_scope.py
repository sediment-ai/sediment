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
    from sim.report_capacity import GROWTH, grow, populate, reports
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
    for family in GROWTH:
        if family != "repos":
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
