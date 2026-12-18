# SPDX-License-Identifier: AGPL-3.0-or-later

import io
import re
import sys

from sediment_cli import client, main


def test_only_local_hints_become_commands(monkeypatch):
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("SEDIMENT_DATABASE_URL", raising=False)
    monkeypatch.delenv("SEDIMENT_URL", raising=False)
    monkeypatch.setattr(client, "current_server", lambda: None)
    assert main(["facts"]) == 1
    assert (
        stderr.getvalue()
        == "error: not logged in. Run sediment login <url> with an operator token.\n"
    )

    monkeypatch.setattr(stderr, "isatty", lambda: True)
    assert main(["facts"]) == 1
    assert re.sub(r"\x1b\[[\d;]*m", "", stderr.getvalue()).endswith(
        "\n  → sediment login --help\n"
    )

    def rejected():
        raise client.ClientError("declined — run sediment login malicious", status=403)

    monkeypatch.setattr(client, "current_server", rejected)
    assert main(["facts"]) == 1
    assert stderr.getvalue().count("→") == 1
