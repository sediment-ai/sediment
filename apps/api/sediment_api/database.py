# SPDX-License-Identifier: AGPL-3.0-or-later
"""PostgreSQL composition helpers for one-shot operator processes."""

from __future__ import annotations

import argparse
import os

from sediment_core import one_shot_fact_store as one_shot_fact_store


_DEFAULT_MIRROR_PATH = "./mirrors"


def add_org_argument(parser: argparse.ArgumentParser) -> None:
    """Add the organization setting to an operator parser."""
    parser.add_argument(
        "--org",
        default=os.environ.get("SEDIMENT_ORG_ID"),
        required=not os.environ.get("SEDIMENT_ORG_ID"),
        help="org id (default: $SEDIMENT_ORG_ID)",
    )


def add_mirror_path_argument(parser: argparse.ArgumentParser) -> None:
    """Add the git mirror root setting to an operator parser."""
    parser.add_argument(
        "--mirror-path",
        default=os.environ.get("SEDIMENT_MIRROR_PATH", _DEFAULT_MIRROR_PATH),
        help="base dir for git mirrors (default: $SEDIMENT_MIRROR_PATH or "
        f"{_DEFAULT_MIRROR_PATH!r})",
    )


def add_database_url_argument(parser: argparse.ArgumentParser) -> None:
    """Add the direct-store PostgreSQL setting to an operator parser."""
    parser.add_argument(
        "--database-url",
        default=os.environ.get("SEDIMENT_DATABASE_URL"),
        help="PostgreSQL URL (default: $SEDIMENT_DATABASE_URL)",
    )
