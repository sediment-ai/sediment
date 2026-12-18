# SPDX-License-Identifier: AGPL-3.0-or-later

from dataclasses import asdict
from datetime import UTC, datetime

import click
from sediment_core import INFERENCE_REPORT_ROW_LIMIT
from sediment_derive import MirrorManager
from sediment_export.outcome_report import (
    base_model_report_payload,
    generate_model_report_result,
    row_for_model,
)
from sediment_export.significance import compare_models

from .._commands import entrypoint
from ._common import Payload, Source, report, since_days


@since_days(
    help=f"Limit calls by capture time. Defaults to all history through report time, up to {INFERENCE_REPORT_ROW_LIMIT:,} calls",
)
@click.option(
    "--compare",
    nargs=2,
    metavar="MODEL_A MODEL_B",
    help="Compare CI pass and Attribution rates with a two-proportion z-test. A missing model yields insufficient data.",
)
@report("model")
def command(
    source: Source,
    mirrors: MirrorManager,
    since_days: int | None,
    compare: tuple[str, str] | None,
) -> Payload:
    """Compare Attribution, CI and acceptance by model. Empty rows mean no models qualified for this scope."""
    if compare and compare[0] == compare[1]:
        raise ValueError("--compare requires two different model names")

    with source as (store, org):
        result = generate_model_report_result(
            store,
            mirrors,
            org,
            since_days=since_days,
            now=datetime.now(UTC),
        )

        payload = base_model_report_payload(result)
        if compare:
            a, b = (row_for_model(result.rows, model, since_days) for model in compare)
            payload["comparison"] = asdict(compare_models(a, b))
        return payload


main = entrypoint(command)

if __name__ == "__main__":
    raise SystemExit(main())
