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
    help=f"window inference calls (and their attributed completions) to the last N days by capture time; default: history through the report time, at most {INFERENCE_REPORT_ROW_LIMIT:,} calls",
)
@click.option(
    "--compare",
    nargs=2,
    metavar="MODEL_A MODEL_B",
    help="two-proportion z-test of MODEL_A vs MODEL_B on CI pass rate and attribution rate, over the same --org/--since-days window; a model with no data in this window compares as insufficient data, not an error",
)
@report("model")
def command(
    source: Source,
    mirrors: MirrorManager,
    since_days: int | None,
    compare: tuple[str, str] | None,
) -> Payload:
    """Per-model outcome report — attribution, CI, and acceptance by model."""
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
