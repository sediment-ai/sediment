# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bounded operational-report HTTP routes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from datetime import timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import AwareDatetime, BaseModel
from sediment_core import FactStore, ModelName, OperationalReportLimitExceeded
from sediment_derive import MirrorManager
from sediment_export.operational_scope import OperationalReportScope

from ..config import settings
from ..deps import verify_operator_token
from ..services import operational_reports
from . import validation_error

router = APIRouter(tags=["reports"])

_REPORT_ERRORS = {
    409: {
        "description": (
            "The cohort, supporting Fact population, or serialized response exceeds its "
            "fixed cap."
        )
    },
    503: {
        "description": (
            "The bounded read worker is busy, exceeds its deadline or result limit, or "
            "cannot access PostgreSQL."
        )
    },
    422: validation_error(
        "A bound is absent or invalid, or the half-open cohort exceeds 31 days."
    ),
}


_MAX_COHORT_DAYS = 31
_MAX_INFERENCE_CALLS = 50_000
_MAX_REPORT_RESPONSE_BYTES = 64 * 1024 * 1024


class ReportScopeResponse(BaseModel):
    """The explicit bounds applied to one operational report."""

    cohort_start: AwareDatetime
    cohort_end: AwareDatetime
    as_of: AwareDatetime
    max_inference_calls: Literal[50_000]


class ReportEnvelope(BaseModel):
    """Version 1 operational-report response."""

    schema_version: Literal[1] = 1
    scope: ReportScopeResponse
    report: dict[str, Any]


class ModelReportEnvelope(BaseModel):
    """Version 2 model-outcome response. Unavailable statistics are null."""

    schema_version: Literal[2] = 2
    scope: ReportScopeResponse
    report: dict[str, object]


def _report_response(envelope: ReportEnvelope | ModelReportEnvelope) -> Response:
    content = envelope.model_dump_json().encode()
    if len(content) > _MAX_REPORT_RESPONSE_BYTES:
        raise HTTPException(
            status_code=409,
            detail="report response exceeds the fixed limit",
        )
    return Response(content=content, media_type="application/json")


async def _run_report(
    request: Request,
    kind: str,
    scope: OperationalReportScope,
    build: Callable[[FactStore, MirrorManager], dict[str, object]],
    envelope: type[ReportEnvelope] | type[ModelReportEnvelope] = ReportEnvelope,
) -> Response:
    bounds = ReportScopeResponse(**asdict(scope))

    def work(store: FactStore) -> Response:
        mirrors = MirrorManager(settings.mirror_path)
        try:
            result = build(store, mirrors)
        except OperationalReportLimitExceeded:
            raise HTTPException(
                status_code=409, detail="report evidence exceeds the fixed limit"
            ) from None
        return _report_response(envelope(scope=bounds, report=result))

    return await request.app.state.workers.run(kind, work)


@router.get(
    "/model-outcomes",
    response_model=ModelReportEnvelope,
    summary="Bounded model-outcome evidence for operational decisions.",
    description=(
        "A version 2 envelope containing the explicit report scope and the "
        "canonical base model-outcome report. A rate or interval without trials "
        "is null, and a measured zero keeps its positive denominator. Pass "
        "`model_a` and `model_b` together to add `report.comparison`, which "
        "matches the `ModelComparison` schema and gives a reason for each "
        "unavailable test. The route uses the deployment org and doesn't persist "
        "Derivation output."
    ),
    responses=_REPORT_ERRORS
    | {
        422: validation_error(
            "A bound is absent or invalid, the half-open cohort exceeds 31 days, or "
            "`model_a` and `model_b` aren't two different names."
        )
    },
)
async def model_outcomes_report(
    cohort_start: AwareDatetime,
    cohort_end: AwareDatetime,
    as_of: AwareDatetime,
    request: Request,
    model_a: Annotated[ModelName | None, Query(min_length=1)] = None,
    model_b: Annotated[ModelName | None, Query(min_length=1)] = None,
    _: None = Depends(verify_operator_token),
) -> Response:

    scope = _build_scope(cohort_start, cohort_end, as_of)
    compare = None
    if model_a is not None or model_b is not None:
        if model_a is None or model_b is None:
            missing = "model_a" if model_a is None else "model_b"
            raise _invalid_query(missing, "Both model names are required")
        if model_a == model_b:
            raise _invalid_query(
                "model_b", "Comparison requires two different model names"
            )
        compare = (model_a, model_b)
    return await _run_report(
        request,
        "model-report",
        scope,
        lambda store, mirrors: operational_reports.model_report_payload(
            store, mirrors, settings.org_id, scope, compare=compare
        ),
        ModelReportEnvelope,
    )


def _invalid_query(field: str, message: str) -> RequestValidationError:
    return RequestValidationError(
        [{"type": "value_error", "loc": ("query", field), "msg": message}]
    )


def _build_scope(
    cohort_start: AwareDatetime,
    cohort_end: AwareDatetime,
    as_of: AwareDatetime,
) -> OperationalReportScope:
    if cohort_end - cohort_start > timedelta(days=_MAX_COHORT_DAYS):
        raise _invalid_query(
            "cohort_end", f"report cohort must not exceed {_MAX_COHORT_DAYS} days"
        )
    try:
        return OperationalReportScope(
            cohort_start=cohort_start,
            cohort_end=cohort_end,
            as_of=as_of,
            max_inference_calls=_MAX_INFERENCE_CALLS,
        )
    except ValueError as error:
        message = str(error)
        field = (
            "as_of"
            if "as_of" in message
            else "cohort_start"
            if "cohort_start" in message
            else "cohort_end"
        )
        raise _invalid_query(field, message) from error


@router.get(
    "/accepted-work-lifecycle",
    response_model=ReportEnvelope,
    summary="Bounded accepted-work lifecycle evidence for operational decisions.",
    description=(
        "A version 1 envelope containing the explicit report scope and the "
        "canonical accepted-work lifecycle report. The route uses the deployment "
        "org and doesn't persist Derivation output."
    ),
    responses=_REPORT_ERRORS,
)
async def accepted_work_lifecycle_report(
    cohort_start: AwareDatetime,
    cohort_end: AwareDatetime,
    as_of: AwareDatetime,
    request: Request,
    _: None = Depends(verify_operator_token),
) -> Response:

    scope = _build_scope(cohort_start, cohort_end, as_of)
    return await _run_report(
        request,
        "lifecycle-report",
        scope,
        lambda store, mirrors: operational_reports.generate_lifecycle_report(
            store,
            mirrors,
            operational_reports.LifecycleReportRequest(settings.org_id, scope),
        ).payload(),
    )
