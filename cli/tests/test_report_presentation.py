# SPDX-License-Identifier: AGPL-3.0-or-later
import json

from click import unstyle
from click.testing import CliRunner
from sediment_cli import ui
from sediment_cli.reports._common import report


def test_report_table_is_terminal_only(monkeypatch):
    payload = {
        "rows": [{"id": "0001", "n": 1200}, {"id": "test", "n": 3}],
        "skipped": {},
        "valid": True,
    }

    @report("sample", mirror=False)
    def sample(source):
        return payload

    runner = CliRunner()
    args = ["--org", "acme"]
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setattr(ui, "on", lambda stream=None: False)
    assert runner.invoke(sample, args).output == (
        "org: acme\nrows:\n  id    n\n  0001  1200\n  test  3\nskipped: {}\nvalid: True\n"
    )
    monkeypatch.setattr(ui, "on", lambda stream=None: True)
    assert unstyle(runner.invoke(sample, args).output) == (
        "  org: acme\n  rows:\n    id        n\n    0001  1,200\n    test      3\n"
        "  skipped: None\n  valid: True\n"
    )
    assert (
        runner.invoke(sample, [*args, "--json"]).output
        == json.dumps(payload, indent=2) + "\n"
    )
    monkeypatch.setenv("COLUMNS", "12")
    assert "n: 1,200" in runner.invoke(sample, args).output
