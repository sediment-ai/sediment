# SPDX-License-Identifier: AGPL-3.0-or-later
"""Application-service checks for operational reports."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from sediment_api.services import operational_reports
from sediment_derive import MirrorManager, Provenance
from sediment_derive.ci_resolution import CIResolutionPolicy, CommitVerdictPolicy
from sediment_export.operational_scope import OperationalReportScope


@dataclass(frozen=True)
class _Report:
    org_id: str
    provenance: Provenance


def test_lifecycle_service_preserves_scope_report_and_provenance(
    monkeypatch, postgres_store, tmp_path
) -> None:
    store = postgres_store
    mirrors = MirrorManager(tmp_path / "mirrors")
    scope = OperationalReportScope(
        cohort_start=datetime(2026, 8, 1, tzinfo=UTC),
        cohort_end=datetime(2026, 9, 1, tzinfo=UTC),
        as_of=datetime(2026, 9, 2, tzinfo=UTC),
    )
    report = operational_reports.generate_accepted_work_lifecycle_report(
        store, mirrors, "acme", scope=scope
    )
    ci_policy = CIResolutionPolicy(
        commit_verdict=CommitVerdictPolicy("any_failed_fails")
    )
    invocations: list[tuple[object, ...]] = []

    def generate(store_arg, mirrors_arg, org_id, *, ci_policy, scope):
        invocations.append((store_arg, mirrors_arg, org_id, ci_policy, scope))
        return report

    monkeypatch.setattr(
        operational_reports, "generate_accepted_work_lifecycle_report", generate
    )

    request = operational_reports.LifecycleReportRequest("acme", scope, ci_policy)
    envelope = operational_reports.generate_lifecycle_report(store, mirrors, request)

    assert invocations == [(store, mirrors, "acme", ci_policy, scope)]
    assert envelope.scope is scope
    assert envelope.report is report
    assert json.loads(envelope.to_json()) == json.loads(json.dumps(asdict(report)))


def test_lifecycle_service_preserves_all_history_request(monkeypatch) -> None:
    report = _Report("acme", Provenance("lifecycle-v1", 0))
    invocations: list[tuple[object, object]] = []

    def generate(*args, ci_policy, scope):
        invocations.append((ci_policy, scope))
        return report

    monkeypatch.setattr(
        operational_reports, "generate_accepted_work_lifecycle_report", generate
    )

    request = operational_reports.LifecycleReportRequest("acme")
    envelope = operational_reports.generate_lifecycle_report(
        object(), object(), request
    )

    assert invocations == [(None, None)]
    assert envelope.scope is None
