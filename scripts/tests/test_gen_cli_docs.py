# SPDX-License-Identifier: AGPL-3.0-or-later
"""The generated CLI reference.

The page's whole promise is that a flag cannot ship undocumented, so the
checks are: every non-plumbing verb has a section, every flag on a verb
appears in it, and ``--check`` actually fails on a stale page.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).parents[2]
SCRIPT = REPO_ROOT / "scripts" / "gen_cli_docs.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("gen_cli_docs", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["gen_cli_docs"] = module
    spec.loader.exec_module(module)
    return module


mod = _load_module()


def _flags(parser: argparse.ArgumentParser) -> set[str]:
    return {
        option
        for action in parser._actions
        for option in action.option_strings
        if option.startswith("--") and option != "--help"
    }


def _command_section(page: str, path: tuple[str, ...]) -> str:
    heading = f"## sediment {' '.join(path)}\n"
    start = page.index(heading)
    end = page.find("\n## ", start + len(heading))
    return page[start:] if end == -1 else page[start:end]


def test_every_command_and_flag_is_on_the_page() -> None:
    page = mod.render()
    from sediment_cli import capture
    from sediment_cli import cli

    def walk(parser, path=()):
        if path:
            assert f"sediment {' '.join(path)}" in page, path
            section = _command_section(page, path)
            for flag in _flags(parser):
                assert flag in section, f"{path}: {flag} undocumented"
        action = mod._subparsers(parser)
        if action is None:
            return
        for name, child in action.choices.items():
            if name in mod._PLUMBING or (not path and name in mod._STUBS):
                continue
            walk(child, (*path, name))

    walk(cli.build_parser())
    # These carry their arguments only in the capture tree.
    capture_sub = mod._subparsers(capture.build_parser())
    for name in ("install", "uninstall", "doctor", "stamp"):
        walk(capture_sub.choices[name], (name,))
    # transcript, mirror-gc, delivery, and each report own their parser too.
    walk(mod._module_parser("sediment_cli.transcript"), ("transcript",))
    walk(mod._module_parser("sediment_api.mirror_gc"), ("mirror-gc",))
    walk(mod._module_parser("sediment_cli.delivery"), ("delivery",))
    for name, (module_path, _) in cli._REPORTS.items():
        walk(mod._module_parser(module_path), ("report", name))


def test_stubbed_verbs_render_their_real_flags() -> None:
    # The trap this guards: cli.py's `report`/`mirror-gc`/`install` entries
    # are flagless help stubs, so rendering those would produce a section
    # that looks complete and documents nothing.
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


def test_hand_run_capture_commands_describe_themselves() -> None:
    # The docs tell people to run these three, so each says what it does and
    # no argument ships without help text.
    from sediment_cli import capture
    from sediment_cli import transcript

    capture_sub = mod._subparsers(capture.build_parser()).choices
    for parser in (
        capture_sub["stamp"],
        transcript.build_parser(),
    ):
        assert parser.description, parser.prog
        assert all(action.help for action in parser._actions), parser.prog
    # `snapshot` is read only as the first argument; argparse's own usage
    # would print it after --agent.
    assert (
        "sediment transcript [-h] [snapshot] --agent {claude-code,codex,pi}"
        in _command_section(mod.render(), ("transcript",))
    )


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
    assert "`--help`" in index


def test_defaults_follow_parser_values_without_machine_paths() -> None:
    page = mod.render()
    server = _command_section(page, ("server",))
    assert "| `--port` | `8000` |" in server
    assert "| `--host` | `127.0.0.1` |" in server
    assert "| `--root` | `~/.sediment/server` |" in server
    assert str(Path.home()) not in page


def test_usage_preserves_exclusive_groups_and_expands_help() -> None:
    parser = argparse.ArgumentParser(prog="example")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--left", action="store_true")
    group.add_argument("--right", action="store_true")
    parser.add_argument(
        "--count", type=int, default=7, help="count (default: %(default)s)"
    )
    parser.add_argument("--format", help="a | b")
    section = "\n".join(mod._render(parser, ("example",)))
    assert "(--left | --right)" in section
    assert "count (default: 7)" in section
    assert "%(default)s" not in section
    assert "a &#124; b" in section
