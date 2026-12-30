# SPDX-License-Identifier: AGPL-3.0-or-later

from dataclasses import asdict
from datetime import UTC, datetime

import click
from sediment_core import INFERENCE_REPORT_ROW_LIMIT
from sediment_derive import MirrorManager
from sediment_export.outcome_report import (
    base_model_report_payload,
    generate_model_report_result,
)
from sediment_export.significance import compare_report_models, comparison_model_names

from .._commands import entrypoint
from ._common import Payload, Source, report, since_days


@since_days(
    help=f"Limit calls by capture time. Defaults to all history through report time, up to {INFERENCE_REPORT_ROW_LIMIT:,} calls",
)
@click.option(
    "--compare",
    nargs=2,
    metavar="MODEL_A MODEL_B",
    help="Compare CI pass and Attribution rates. Shared or repeated commits decline the independent test. Unavailable statistics are null with a reason.",
)
@report("model")
def command(
    source: Source,
    mirrors: MirrorManager,
    since_days: int | None,
    compare: tuple[str, str] | None,
) -> Payload:
    """Compare Attribution, CI and acceptance by model. Empty rows mean no models qualified for this scope."""
    if compare:
        try:
            compare = comparison_model_names(*compare)
        except ValueError as error:
            message = str(error).removeprefix("comparison ")
            raise ValueError(f"--compare {message}") from None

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
            payload["comparison"] = asdict(
                compare_report_models(result, *compare, since_days)
            )
        return payload


main = entrypoint(command)

if __name__ == "__main__":
    raise SystemExit(main())
