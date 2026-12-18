# SPDX-License-Identifier: AGPL-3.0-or-later
"""Walk the Click tree and pin installed help with --update-goldens."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import click
import pytest
from sediment_cli.cli import cli, main

from scripts import check_cli

GOLDEN_DIR = Path(__file__).parent / "testdata" / "help"


def _paths(cmd, prefix=()):
    yield prefix
    if isinstance(cmd, click.Group):
        ctx = click.Context(cmd)
        for name in cmd.list_commands(ctx):
            child = cmd.get_command(ctx, name)
            if not child.hidden:
                yield from _paths(child, (*prefix, name))


def _golden_name(path) -> str:
    return "-".join(path) if path else "sediment"


def _installed_help(path) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [str(Path(sys.executable).with_name("sediment")), *path, "--help"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stderr == ""
    return result


def test_help_matches_goldens(request) -> None:
    update = request.config.getoption("--update-goldens")
    failures: list[str] = []
    seen: set[str] = set()

    for path in _paths(cli):
        name = _golden_name(path)
        assert name not in seen, f"duplicate golden name {name}"
        seen.add(name)
        actual = _installed_help(path).stdout
        assert " ".join(("sediment", *path)) in actual.splitlines()[0]
        golden = GOLDEN_DIR / f"{name}.txt"
        if update:
            golden.parent.mkdir(parents=True, exist_ok=True)
            golden.write_text(actual, encoding="utf-8")
            continue
        if not golden.exists():
            failures.append(f"{name}: golden missing — run pytest --update-goldens")
            continue
        expected = golden.read_text(encoding="utf-8")
        if actual != expected:
            failures.append(f"{name}: help drifted — run pytest --update-goldens")

    if failures:
        pytest.fail("\n".join(failures))


def _invoke(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        main(argv)
    captured = capsys.readouterr()
    return exc.value.code, captured


def test_hook_only_verbs_stay_out_of_help() -> None:
    # Hooks invoke these; listing them invites hand-running them. The docs
    # tell people to run the other three, so those are listed.
    commands = {path[0] for path in _paths(cli) if path}

    assert not commands & {
        "mark",
        "cursor-hook",
        "union-squash-notes",
        "push-notes",
        "repair-notes",
    }
    assert {"stamp", "transcript"} <= commands


@pytest.mark.parametrize(
    "argv", (["--help"], ["-h"], ["snapshot", "--agent", "pi", "--help"])
)
def test_transcript_help_returns_before_the_hook_reads_anything(
    argv, monkeypatch, capsys
) -> None:
    from sediment_cli import transcript

    touched: list[str] = []

    class _Stdin:
        def read(self):
            touched.append("stdin")
            return "{}"

    # A configured endpoint, so a regression into the hook path would go on
    # to read stdin; the hook's own fail-soft would hide a raised error.
    monkeypatch.setattr(
        transcript, "_endpoint", lambda: touched.append("config") or "http://127.0.0.1"
    )
    monkeypatch.setattr(sys, "stdin", _Stdin())

    assert main(["transcript", *argv]) == 0
    assert touched == []
    assert capsys.readouterr().out.startswith("Usage: sediment transcript ")


def test_report_registry_uses_attribution_vocabulary() -> None:
    captured = _installed_help(("report",))

    assert "per-model attribution/CI/acceptance" in captured.stdout
    assert "per-model survival/CI/acceptance" not in captured.stdout


def test_bare_invocation_prints_full_help_to_stderr(capsys) -> None:
    code, captured = _invoke([], capsys)
    assert code == 2
    assert captured.out == ""
    assert "Commands:" in captured.err


@pytest.mark.parametrize("prefix", [[], ["export"]])
def test_unknown_command_prints_listing_and_error(prefix, capsys):
    code, captured = _invoke([*prefix, "nope"], capsys)
    assert code == 2 and captured.out == ""
    assert "Commands:" in captured.err
    assert "No such command 'nope'" in captured.err


def test_bare_export_prints_formats_listing(capsys):
    code, captured = _invoke(["export"], capsys)
    assert code == 2
    assert "diff-sft" in captured.err and "rlvr" in captured.err


def test_help_on_stderr_is_plain_when_stderr_is_redirected(monkeypatch, capsys) -> None:
    """`sediment nope 2>err.log` from a terminal must not write escape codes
    into that file. The color pass gates on the destination stream, so a TTY
    stdout must not style what goes to a non-TTY stderr."""

    class _Tty:
        def isatty(self):
            return True

        def write(self, text):
            return len(text)

        def flush(self):
            return None

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(sys, "stdout", _Tty())
    with pytest.raises(SystemExit):
        main(["nope"])
    monkeypatch.undo()
    assert "\x1b[" not in capsys.readouterr().err


def test_export_bad_flag_keeps_terse_error(capsys) -> None:
    code, captured = _invoke(["export", "rlvr", "--nope"], capsys)
    assert code == 2
    assert "Commands:" not in captured.err
    assert "error:" in captured.err


def test_export_rlvr_requires_explicit_target_and_points_to_guide(capsys) -> None:
    code, captured = _invoke(["export", "rlvr", "--out", "/tmp/out"], capsys)
    assert code == 2
    assert "--target" in captured.err
    assert "sediment" in captured.err
    assert "swe-bench" in captured.err
    assert "nemo-gym" in captured.err
    assert "docs/exports/training-data.md#rlvr" in captured.err


def test_export_rlvr_with_target_only_requests_output(capsys) -> None:
    code, captured = _invoke(["export", "rlvr", "--target", "sediment"], capsys)
    assert code == 2
    assert "--out" in captured.err
    assert "--target" not in captured.err


def test_bare_export_rlvr_target_omission_points_to_guide(capsys) -> None:
    code, captured = _invoke(["export", "rlvr"], capsys)
    assert code == 2
    assert "--out" in captured.err
    assert "--target" in captured.err
    assert "sediment" in captured.err
    assert "swe-bench" in captured.err
    assert "nemo-gym" in captured.err
    assert "docs/exports/training-data.md#rlvr" in captured.err


def test_export_recipe_defaults_are_conservative_and_opt_ins_are_explicit() -> None:
    def recipe(name, *options):
        cmd = cli.get_command(click.Context(cli), "export").commands[name]
        return cmd.make_context(name, ["--out", "out", *options]).params["recipe"]

    assert recipe("dpo") == "dpo_human"
    assert recipe("dpo", "--recipe", "dpo_outcome") == "dpo_outcome"
    assert recipe("sft") == "sft_curated"
    assert recipe("diff-sft", "--recipe", "sft_verified") == "sft_verified"
    assert recipe("recovery") == "recovery_ci"


def test_group_help_keeps_lazy_commands_unloaded(monkeypatch, capsys):
    import importlib

    imported = []
    original = importlib.import_module

    def record(name, *args, **kwargs):
        if name.startswith("sediment_cli."):
            imported.append(name)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", record)
    assert main(["--help"]) == 0
    assert main(["report", "--help"]) == 0
    assert imported == []
    assert main(["report", "model", "--help"]) == 0
    assert "sediment_cli.reports.model_report" in imported
    assert "--compare" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    [
        ["quarantine-inference-calls", "--all", "--apply", "--reason", "--help"],
        ["release", "pushes", "fact", "--reason", "-h"],
        ["quarantine", "pushes", "fact", "--reason", "-x"],
        ["db", "upgrade", "--database-url", "--help"],
        ["report", "compute", "--org", "example", "--rows-out", "--json"],
        ["report", "model", "--org", "example", "--compare", "a", "--json"],
        ["export", "dpo", "--out", "--from"],
        ["mirror-gc", "--org", "--apply"],
        ["install", "--user-id", "--no-agents"],
        ["derive", "--out", "bundle", "--users", "--users", "Bob"],
    ],
)
def test_missing_option_value_fails_before_execution(argv, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("command invoked despite missing option value")

    cmd = cli
    remaining = list(argv)
    while isinstance(cmd, click.Group):
        cmd = cmd.get_command(click.Context(cmd), remaining.pop(0))
    monkeypatch.setattr(cmd, "callback", unexpected)
    with pytest.raises(SystemExit) as exit_info:
        main(argv)
    assert exit_info.value.code == 2


def test_explicit_option_like_value_is_preserved():
    cmd = cli.get_command(click.Context(cli), "quarantine-inference-calls")
    with cmd.make_context(cmd.name, ["--all", "--reason=--help"]) as ctx:
        assert ctx.params["reason"] == "--help"


@pytest.mark.parametrize(
    "args",
    [
        ["evidence", "inspect", "--session-id=one", "--session-id", "two", "call"],
        [
            "quarantine-inference-calls",
            "--session-id",
            "one",
            "--session-id=two",
            "--apply",
            "--reason",
            "review",
        ],
        ["mirror-gc", "--org", "one", "--org=two", "--apply"],
        ["export", "sft", "-oone", "--out", "two"],
    ],
)
def test_singleton_options_reject_repeated_targets_before_execution(
    args, monkeypatch, capsys
):
    cmd = cli
    remaining = list(args)
    while isinstance(cmd, click.Group):
        cmd = cmd.get_command(click.Context(cmd), remaining.pop(0))
    monkeypatch.setattr(cmd, "callback", lambda **kwargs: pytest.fail("executed"))
    code, captured = _invoke(args, capsys)
    assert code == 2 and "once" in captured.err
    assert captured.out == ""


@pytest.mark.parametrize(
    "values",
    [
        ["--users", "Alice", "Eve", "--users", "Bob", "Carol"],
        ["--users", "Alice", "--users", "Bob", "Carol", "--sample", "2"],
        ["--users=Alice", "--sample", "2", "--users", "Bob", "Carol"],
    ],
)
def test_last_users_group_selects_the_derive_cohort(values):
    cmd = cli.get_command(click.Context(cli), "derive")
    with cmd.make_context(cmd.name, ["--out", "bundle", *values]) as ctx:
        assert ctx.params["users"] == ("Bob", "Carol")


@pytest.mark.parametrize("command", check_cli.COMMANDS)
def test_startup_does_not_import_database_or_training_modules(command, tmp_path):
    probe = """
import sys
from sediment_cli import main

try:
    sys.exit(main())
finally:
    heavy = {"alembic", "sqlalchemy", "psycopg", "sediment_core", "sediment_export",
             "sediment_derive", "fastapi", "uvicorn"}
    print(sorted(heavy.intersection(sys.modules)))
"""
    output = check_cli.run_cli(command, check_cli.ROOT, tmp_path, probe)
    assert output.splitlines()[-1] == b"[]"


def test_typo_suggests_a_visible_command(capsys):
    code, captured = _invoke(["doctro"], capsys)
    assert code == 2 and captured.out == ""
    assert "Did you mean 'doctor'?" in captured.err
    assert main(["report", "modle"]) == 1
    assert "Did you mean 'model'?" in capsys.readouterr().err
    _, captured = _invoke(["cursor-hoook"], capsys)
    assert "Did you mean 'cursor-hook'?" not in captured.err


@pytest.mark.parametrize("columns", [60, 80, 120])
def test_public_help_is_ascii_and_examples_survive_wrapping(columns, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("TERM", "dumb")
    for path in _paths(cli):
        ctx = click.Context(
            cli, info_name="sediment", terminal_width=columns, **cli.context_settings
        )
        for name in path:
            child = ctx.command.get_command(ctx, name)
            ctx = click.Context(child, info_name=name, parent=ctx)
        help_text = ctx.get_help()
        assert help_text.isascii() and "\x1b" not in help_text
        assert max(map(len, help_text.splitlines())) <= columns, path
        if path:
            examples = help_text.split("Examples:\n")[1].replace(" \\\n    ", " ")
            assert [
                line.strip() for line in examples.splitlines()
            ] == ctx.command.epilog.splitlines()


def test_shell_completion_uses_public_names_without_resolving_lazy_commands(
    monkeypatch,
):
    import pkgutil
    from click.shell_completion import ZshComplete

    complete = ZshComplete(cli, {}, "sediment", "_SEDIMENT_COMPLETE")

    def names(args, prefix=""):
        return {item.value for item in complete.get_completions(args, prefix)}

    with monkeypatch.context() as isolated:
        isolated.setattr(pkgutil, "resolve_name", lambda name: pytest.fail(name))
        assert names([]) == set(cli.commands)
        assert names(["report"], "mo") == {"model"}
        assert "--tool" not in names(["mark"], "--")
    assert "--session-id" in names(["doctor"], "--se")
    assert {"--recipe", "--from", "-o", "--out"} <= names(["export", "sft"], "-")
    assert names(["quarantine"], "push") == {"pushes"}
    assert names(["quarantine", "--fact-id", "some-id"], "push") == {"pushes"}
    assert not names(["quarantine", "--table", "inference_calls"], "push")


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
def test_completion_only_prints_a_script(shell, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert main(["completion", shell]) == 0
    script = capsys.readouterr().out
    assert f"_SEDIMENT_COMPLETE={shell}_complete" in script
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "args",
    [
        ["login", "--server", "https://one.example", "https://two.example"],
        ["evidence", "inspect", "a", "b", "--session-id", "c"],
        ["quarantine", "pushes", "a", "--fact-id", "b", "--reason", "review"],
        ["release", "--table", "pushes", "--reason", "review"],
        ["export", "sft", "-o", "--from", "private"],
    ],
)
def test_missing_or_duplicate_inputs_point_to_scoped_help(args, capsys):
    code, captured = _invoke(args, capsys)
    assert code == 2 and not captured.out
    assert "--help" in captured.err and "Traceback" not in captured.err
