# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared CLI argument parsing and store helpers for operator report commands."""

from __future__ import annotations

import argparse
import os

from sediment_core import one_shot_fact_store as one_shot_fact_store

_DEFAULT_MIRROR_PATH = "./mirrors"


def add_org_argument(parser: argparse.ArgumentParser) -> None:
    """Add ``--org`` defaulting from ``$SEDIMENT_ORG_ID``."""
    org = os.environ.get("SEDIMENT_ORG_ID")
    parser.add_argument(
        "--org",
        default=org,
        required=not org,
        help="org id (default: $SEDIMENT_ORG_ID)",
    )


def add_json_argument(
    parser: argparse.ArgumentParser,
    *,
    help_text: str = "emit JSON instead of a text report",
    required: bool = False,
) -> None:
    """Add the standard ``--json`` output flag."""
    parser.add_argument(
        "--json", action="store_true", required=required, help=help_text
    )


def add_storage_arguments(
    parser: argparse.ArgumentParser, *, include_mirror: bool = True
) -> None:
    """Add ``--database-url`` and, when needed, ``--mirror-path``."""
    parser.add_argument(
        "--database-url",
        default=os.environ.get("SEDIMENT_DATABASE_URL"),
        help="PostgreSQL URL (default: $SEDIMENT_DATABASE_URL)",
    )
    if include_mirror:
        parser.add_argument(
            "--mirror-path",
            default=os.environ.get("SEDIMENT_MIRROR_PATH", _DEFAULT_MIRROR_PATH),
            help="base dir for git mirrors (default: $SEDIMENT_MIRROR_PATH or "
            f"{_DEFAULT_MIRROR_PATH!r})",
        )
