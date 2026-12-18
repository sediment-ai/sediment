# SPDX-License-Identifier: AGPL-3.0-or-later
"""The ui module's one contract: styled on a TTY, byte-identical plain text
everywhere else (pipes, NO_COLOR, TERM=dumb) — the property every existing
CLI assertion and golden relies on."""

from __future__ import annotations

import io
import re
import sys

import pytest

from sediment_cli import __version__, main, ui


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


def _clean_env(monkeypatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("COLORTERM", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")


def test_plain_stream_is_byte_identical(monkeypatch) -> None:
    _clean_env(monkeypatch)
    plain = io.StringIO()  # not a TTY
    assert ui.style("hello", "sandstone", "bold", stream=plain) == "hello"
    assert ui.glyph("✓", "phosphor", plain) == ""


def test_tty_gets_codes_and_reset(monkeypatch) -> None:
    _clean_env(monkeypatch)
    tty = _Tty()
    styled = ui.style("hello", "sandstone", stream=tty)
    assert styled.startswith("\x1b[38;5;") and styled.endswith("hello\x1b[0m")
    assert ui.glyph("✓", "phosphor", tty).startswith("\x1b[")


def test_truecolor_when_colorterm_says_so(monkeypatch) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setenv("COLORTERM", "truecolor")
    assert "\x1b[38;2;196;147;90m" in ui.style("x", "sandstone", stream=_Tty())


def test_line_helpers_and_help_are_plain_when_piped(monkeypatch) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setattr("sys.stderr", io.StringIO())  # not a TTY
    assert ui.error_line("boom") == "error: boom"
    assert ui.warn_line("careful") == "warning: careful"
    help_text = "USAGE:\n  sediment facts [-h]\n\nOPTIONS:\n  -h, --help  exit\n"
    assert ui.style_help(help_text) == help_text  # stdout not a TTY either


def test_style_help_colors_only_listing_cells(monkeypatch) -> None:
    _clean_env(monkeypatch)
    text = "USAGE:\n  sediment <command>\n\nCOMMANDS:\n  facts   counts\n"
    styled = ui.style_help(text, stream=_Tty())
    lines = styled.splitlines()
    assert lines[1] == "  sediment <command>"  # usage body untouched
    assert lines[4].startswith("  \x1b[")  # listing cell accented
    assert "USAGE:" in lines[0] and lines[0] != "USAGE:"  # heading styled


def test_no_color_and_dumb_term_beat_tty(monkeypatch) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setenv("NO_COLOR", "1")
    assert ui.style("x", "sandstone", stream=_Tty()) == "x"
    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("TERM", "dumb")
    assert ui.style("x", "sandstone", stream=_Tty()) == "x"


def _version_output(monkeypatch, *, tty=True, encoding="utf-8") -> str:
    class Output(io.TextIOWrapper):
        def isatty(self):
            return tty

    buffer = io.BytesIO()
    stream = Output(buffer, encoding=encoding)
    monkeypatch.setattr(sys, "stdout", stream)
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    stream.flush()
    return buffer.getvalue().decode(encoding)


@pytest.mark.parametrize("truecolor", [False, True])
def test_version_renders_compact_logo_and_installed_version(
    monkeypatch, capsys, truecolor
) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setenv("COLUMNS", "80")
    if truecolor:
        monkeypatch.setenv("COLORTERM", "truecolor")

    output = _version_output(monkeypatch)

    assert "\x1b[38;" not in output  # the knot takes the terminal's own ink
    assert f"\x1b[1m{__version__}" in output
    plain = re.sub(r"\x1b\[[0-9;]*m", "", output)
    lines = plain.splitlines()
    art = [line for line in lines if any(char in line for char in "█▀▄")]
    assert len(art) == 14
    assert max(map(len, art)) == 30  # 28-column mark plus left margin.
    assert art[0] == "    ▄████▄  ▄▄████▄  ▄▄████▄"
    assert art[-1] == "    ▀████▀▀  ▀████▀▀  ▀████▀"
    assert lines[-2:] == [f"  {__version__}", ""]
    assert "sediment" not in plain
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("mode", ["pipe", "no-color", "dumb", "ascii", "narrow"])
def test_version_preserves_plain_output(monkeypatch, capsys, mode) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setenv("COLUMNS", "29" if mode == "narrow" else "80")
    if mode == "no-color":
        monkeypatch.setenv("NO_COLOR", "")
    if mode == "dumb":
        monkeypatch.setenv("TERM", "dumb")

    output = _version_output(
        monkeypatch,
        tty=mode != "pipe",
        encoding="ascii" if mode == "ascii" else "utf-8",
    )

    assert output == f"  sediment {__version__}\n"
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("mode", ["normal", "dumb", "no-color", "ci", "redirect"])
def test_notes_use_only_interactive_stderr(mode, monkeypatch, capsys):
    _clean_env(monkeypatch)
    monkeypatch.delenv("CI", raising=False)
    if mode == "ci":
        monkeypatch.setenv("CI", "true")
    elif mode == "no-color":
        monkeypatch.setenv("NO_COLOR", "")
    elif mode == "dumb":
        monkeypatch.setenv("TERM", "dumb")
    stream = io.StringIO() if mode == "redirect" else _Tty()
    monkeypatch.setattr(sys, "stderr", stream)
    ui.note("Next\nstep")
    result = stream.getvalue()
    assert capsys.readouterr().out == ""
    if mode in {"ci", "redirect"}:
        assert result == ""
    else:
        assert "Nextstep" in result
        assert ("\x1b[" in result) == (mode == "normal")


def test_ascii_terminal_omits_unrepresentable_decorations(monkeypatch):
    _clean_env(monkeypatch)

    class AsciiTty(_Tty):
        encoding = "ascii"

    stream = AsciiTty()
    monkeypatch.setattr(sys, "stdout", stream)
    ui.banner("title", "text")
    assert stream.getvalue() == ui.glyph("✓", "phosphor") == ""


@pytest.mark.parametrize("missing", [True, False])
def test_notes_and_prompts_skip_unavailable_stderr(monkeypatch, missing):
    from sediment_cli import cli

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(sys, "stdin", _Tty())
    closed = io.StringIO()
    closed.close()
    monkeypatch.setattr(sys, "stderr", None if missing else closed)
    ui.note("Optional guidance")
    assert not cli._interactive()


def test_terminal_fact_totals_line_up_for_long_table_names(monkeypatch):
    from sediment_cli.cli import _print_facts
    from sediment_core import FactTable

    tty = _Tty()
    monkeypatch.setattr(sys, "stdout", tty)
    monkeypatch.setenv("NO_COLOR", "1")
    counts = {table.value: {"total": 1, "visible": 1} for table in FactTable}
    _print_facts({"tables": counts, "sessions": 1, "quarantine_revision": 0})
    rows = tty.getvalue().splitlines()[1:-1]
    assert len({line.index("1") for line in rows}) == 1


def test_fact_inventory_formats_only_complete_empty_results(monkeypatch):
    from click import unstyle
    from sediment_cli.cli import _print_facts
    from sediment_core import FactTable

    _clean_env(monkeypatch)
    stream = _Tty()
    monkeypatch.setattr(sys, "stdout", stream)
    tables = {table.value: {"total": 0, "visible": 0} for table in FactTable}
    inventory = {"tables": tables, "sessions": 0, "quarantine_revision": 0}
    _print_facts(inventory)
    assert "No Facts recorded" in stream.getvalue()
    assert "sediment demo" not in stream.getvalue()
    stream.seek(0)
    stream.truncate()
    tables.pop("pushes")
    tables["ci_outcomes"] = {"total": 12500, "visible": 12499}
    _print_facts(inventory)
    text = unstyle(stream.getvalue())
    assert "No Facts" not in text and "unavailable" in text
    assert "CI outcomes" in text and "12,500" in text and "12,499" in text


def test_quarantine_footer_on_ascii_terminal(monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import Mock
    from sediment_cli import store

    _clean_env(monkeypatch)
    db = Mock()
    db.read_quarantine_log.return_value = []
    db.quarantine_revision.return_value = 0
    monkeypatch.setattr(store, "_store", lambda _: nullcontext((db, "acme", None)))
    output = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    monkeypatch.setattr(output, "isatty", lambda: True)
    monkeypatch.setattr(sys, "stdout", output)
    assert main(["quarantine-log", "--all"]) == 0
    output.flush()
    assert b"No Quarantine history" in output.buffer.getvalue()
