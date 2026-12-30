# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bounded, read-only operational report HTTP service adapter."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from sediment_export.accepted_work_lifecycle import lifecycle_report_payload
from sediment_core import FactStore, OrgId
from sediment_derive import MirrorManager
from sediment_derive.ci_resolution import CIResolutionPolicy
from sediment_export import (
    AttributedCompletionPolicy,
    derive_model_report_attribution_share,
)
from sediment_export.accepted_work_lifecycle import (
    AcceptedWorkLifecycleReport,
    generate_accepted_work_lifecycle_report,
)
from sediment_export.operational_scope import OperationalReportScope
from sediment_export.outcome_report import (
    OperationalModelReport,
    OutcomeReportPolicy,
    base_model_report_payload,
    generate_operational_model_report as _generate_operational_model_report,
)
from sediment_export.operational_scope import SUPPORTING_FACT_LIMIT
from sediment_export.significance import compare_report_models

_SUPPORTING_FACT_LIMIT = SUPPORTING_FACT_LIMIT


@dataclass(frozen=True)
class LifecycleReportRequest:
    """Inputs for one accepted-work lifecycle report."""

    org_id: OrgId
    scope: OperationalReportScope | None = None
    ci_policy: CIResolutionPolicy | None = None


@dataclass(frozen=True)
class LifecycleReportEnvelope:
    """The request scope and its canonical lifecycle artifact."""

    scope: OperationalReportScope | None
    report: AcceptedWorkLifecycleReport

    def payload(self) -> dict[str, object]:
        return lifecycle_report_payload(self.report)

    def to_json(self) -> str:
        """Serialize the canonical report payload without delivery-side state."""

        return json.dumps(self.payload(), sort_keys=True)


def generate_lifecycle_report(
    store: FactStore,
    mirrors: MirrorManager,
    request: LifecycleReportRequest,
) -> LifecycleReportEnvelope:
    """Generate one lifecycle report without persistence or presentation."""

    report = generate_accepted_work_lifecycle_report(
        store,
        mirrors,
        request.org_id,
        ci_policy=request.ci_policy,
        scope=request.scope,
    )
    return LifecycleReportEnvelope(scope=request.scope, report=report)


def generate_operational_model_report(
    store: FactStore,
    mirrors: MirrorManager,
    org_id: str,
    scope: OperationalReportScope,
    *,
    assembly_policy: AttributedCompletionPolicy | None = None,
    report_policy: OutcomeReportPolicy | None = None,
) -> OperationalModelReport:
    """Build a scoped model report from one Fact and mirror snapshot."""

    return _generate_operational_model_report(
        store,
        mirrors,
        org_id,
        scope,
        assembly_policy=assembly_policy,
        report_policy=report_policy,
        supporting_fact_limit=_SUPPORTING_FACT_LIMIT,
        attribution_share_fn=derive_model_report_attribution_share,
    )


def model_report_payload(
    store: FactStore,
    mirrors: MirrorManager,
    org_id: str,
    scope: OperationalReportScope,
    *,
    assembly_policy: AttributedCompletionPolicy | None = None,
    report_policy: OutcomeReportPolicy | None = None,
    compare: tuple[str, str] | None = None,
) -> dict[str, object]:
    """Return the canonical JSON payload, with a comparison when requested."""

    result = _generate_operational_model_report(
        store,
        mirrors,
        org_id,
        scope,
        assembly_policy=assembly_policy,
        report_policy=report_policy,
        supporting_fact_limit=_SUPPORTING_FACT_LIMIT,
        attribution_share_fn=derive_model_report_attribution_share,
        hydrate_raw=False,
    ).result
    payload = base_model_report_payload(result)
    if compare is not None:
        payload["comparison"] = asdict(
            compare_report_models(result, *compare, scope.cohort_days)
        )
    return payload
