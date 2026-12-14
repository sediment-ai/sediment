# SPDX-License-Identifier: AGPL-3.0-or-later
"""Checkout entry point for ``sediment_cli.capture``."""

from __future__ import annotations

import sys
from pathlib import Path

_CLI_ROOT = str(Path(__file__).resolve().parents[1] / "cli")
if _CLI_ROOT not in sys.path:
    sys.path.insert(0, _CLI_ROOT)

if sys.argv[1:2] in (["mark"], ["stamp"], ["cursor-hook"]):
    from sediment_cli.attribution import main
else:
    from sediment_cli.capture import main

if __name__ == "__main__":
    sys.exit(main())
