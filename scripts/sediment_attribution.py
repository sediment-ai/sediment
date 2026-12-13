# SPDX-License-Identifier: AGPL-3.0-or-later
"""Checkout entry point for ``sediment_cli.attribution``."""

from __future__ import annotations

import sys
from pathlib import Path

_CLI_ROOT = str(Path(__file__).resolve().parents[1] / "cli")
if _CLI_ROOT not in sys.path:
    sys.path.insert(0, _CLI_ROOT)

from sediment_cli.attribution import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
