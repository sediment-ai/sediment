# SPDX-License-Identifier: AGPL-3.0-or-later
"""The generated CLI reference.

The page's whole promise is that a flag cannot ship undocumented, so the
checks are: every non-plumbing verb has a section, every flag on a verb
appears in it, and ``--check`` actually fails on a stale page.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import click
from sediment_cli.cli import cli

REPO_ROOT = Path(__file__).parents[2]
SCRIPT = REPO_ROOT / "scripts" / "gen_cli_docs.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("gen_cli_docs", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["gen_cli_docs"] = module
    spec.loader.exec_module(module)
    return module


mod = _load_module()


def _command_section(page: str, path: tuple[str, ...]) -> str:
    heading = f"## sediment {' '.join(path)}\n"
    start = page.index(heading)
    end = page.find("\n## ", start + len(heading))
    return page[start:] if end == -1 else page[start:end]


def test_every_command_and_flag_is_on_the_page() -> None:
    page = mod.render()

    def walk(cmd, path=()):
        if path:
            section = _command_section(page, path)
            for param in cmd.params:
                if isinstance(param, click.Option):
                    for flag in param.opts:
                        assert f"`{flag}`" in section, (path, flag)
        if isinstance(cmd, click.Group):
            ctx = click.Context(cmd)
            for name in cmd.list_commands(ctx):
                child = cmd.get_command(ctx, name)
                if not child.hidden:
                    walk(child, (*path, name))

    walk(cli)


def test_lazy_commands_render_their_real_flags():
    page = mod.render()
    for flag in ("--retention-days", "--compare", "--target-margin", "--fleet"):
        assert flag in page, flag


def test_report_registry_uses_canonical_attribution_vocabulary() -> None:
    page = mod.render()

    assert "per-model attribution/CI/acceptance" in page
    assert "per-model survival/CI/acceptance" not in page


def test_env_defaults_do_not_leak_into_the_page(monkeypatch) -> None:
    # A generator run on a configured machine must produce the same page as
    # one on a bare shell — otherwise CI's --check flips on whoever ran it.
    bare = mod.render()
    monkeypatch.setenv("SEDIMENT_ORG_ID", "acme")
    monkeypatch.setenv(
        "SEDIMENT_DATABASE_URL", "postgresql://leaked:secret@localhost/leaked"
    )
    monkeypatch.setenv("SEDIMENT_MIRROR_PATH", "/tmp/mirrors")
    assert mod.render() == bare


def test_plumbing_verbs_stay_off_the_page() -> None:
    # Hooks invoke these; documenting them invites hand-running them.
    page = mod.render()
    for verb in (
        "mark",
        "cursor-hook",
        "union-squash-notes",
        "push-notes",
        "repair-notes",
    ):
        assert f"sediment {verb}" not in page


def test_capture_commands_describe_themselves():
    page = mod.render()
    assert "session_commit_observation" in _command_section(page, ("stamp",))
    section = _command_section(page, ("transcript",))
    assert "snapshot" in section and "claude-code" in section


def test_check_fails_on_a_stale_page(tmp_path, monkeypatch, capsys) -> None:
    stale = tmp_path / "cli.md"
    stale.write_text("# CLI reference\n")
    monkeypatch.setattr(mod, "OUT_PATH", stale)
    assert mod.main(["--check"]) == 1
    assert "stale" in capsys.readouterr().err
    assert mod.main([]) == 0  # regenerate
    assert mod.main(["--check"]) == 0


def test_committed_page_is_current() -> None:
    # The same assertion CI makes; fails here first, with the fix named.
    assert mod.main(["--check"]) == 0


def test_lookup_index_includes_nested_commands_and_global_options() -> None:
    page = mod.render()
    index = page.split("## sediment facts")[0]
    for command in ("evidence fetch", "export dpo", "report model"):
        assert f"[`sediment {command}`](#sediment-{command.replace(' ', '-')})" in index
    assert "`--version`" in index
    assert "`-h`, `--help`" in index


def test_defaults_follow_parser_values_without_machine_paths() -> None:
    page = mod.render()
    server = _command_section(page, ("server",))
    assert "| `-p`, `--port` | `8000` |" in server
    assert "| `--host` | `127.0.0.1` |" in server
    assert "| `--root` | `~/.sediment/server` |" in server
    assert str(Path.home()) not in page


def test_options_escape_pipes_and_describe_choices():
    param = click.Option(
        ["--format"], type=click.Choice(["left", "right"]), help="a | b"
    )
    section = "\n".join(mod._table("Options", [mod._row(param)]))
    assert "choices: `left`, `right`" in section
    assert "a &#124; b" in section
