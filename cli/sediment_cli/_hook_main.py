# SPDX-License-Identifier: AGPL-3.0-or-later
"""Entry point for the ``sediment-hooks.pyz`` zipapp bundle."""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["delivery"]:
        from .delivery import main as delivery_main

        return delivery_main(args[1:], prog="sediment delivery")
    if args[:1] == ["transcript"]:
        from .transcript import main as transcript_main

        return transcript_main(args[1:])
    from .attribution import main as attribution_main

    return attribution_main(args)
