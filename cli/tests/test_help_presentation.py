# SPDX-License-Identifier: AGPL-3.0-or-later
"""Click styles installed groups and leaves on the destination stream."""

import io
import sys

import pytest

from sediment_cli import main


@pytest.mark.parametrize(
    "command, example", [("login", "login http"), ("export", "export sft")]
)
def test_terminal_help(monkeypatch, command, example):
    out = io.StringIO()
    monkeypatch.setattr(out, "isatty", lambda: True)
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    assert main([command, "--help"]) == 0
    assert "\x1b[1mOptions:" in out.getvalue()
    assert "→" in out.getvalue() and f"sediment {example}" in out.getvalue()
