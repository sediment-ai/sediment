# SPDX-License-Identifier: AGPL-3.0-or-later
"""JSON-only accepted-work lifecycle report."""

from __future__ import annotations

import argparse
import json
import sys

from sediment_core import normalize_org_id
from sediment_derive import MirrorManager
from sediment_export import generate_accepted_work_lifecycle_report
from sediment_export.accepted_work_lifecycle import lifecycle_report_payload

from ._common import (
    add_json_argument,
    add_org_argument,
    add_storage_arguments,
    one_shot_fact_store,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lifecycle_report",
        description="Report accepted-work progression and operational evidence.",
    )
    add_org_argument(parser)
    add_json_argument(
        parser,
        help_text="emit the canonical JSON artifact (required)",
        required=True,
    )
    add_storage_arguments(parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        org_id = normalize_org_id(args.org)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        with one_shot_fact_store(
            args.database_url, operation="generate accepted-work lifecycle report"
        ) as store:
            report = generate_accepted_work_lifecycle_report(
                store,
                MirrorManager(args.mirror_path),
                org_id,
            )
    except Exception as exc:
        print(f"error: couldn't generate lifecycle report: {exc}", file=sys.stderr)
        return 1
    try:
        payload = lifecycle_report_payload(report)
    except (TypeError, ValueError):
        print("error: invalid lifecycle report", file=sys.stderr)
        return 1
    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
