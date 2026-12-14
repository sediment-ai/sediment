# SPDX-License-Identifier: AGPL-3.0-or-later
"""Install, inspect, and remove local and fleet capture settings."""

from __future__ import annotations

import argparse
import importlib.resources
import json
import os
import re
import shlex
import sys
import tempfile
import tomllib
import urllib.parse
import zipapp
import zipfile
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, Field, StrictBool, StrictInt

from . import __version__ as _CLI_VERSION
from . import attribution, client, delivery, ui, version_skew_advice
from .attribution import (
    _CAPTURE_FAILURE_REASONS,
    _CURSOR_HOOKS,
    HOOK_BLOCK_BEGIN,
    MARKER_FILENAME,
    _git,
    _git_dir,
    _hooks_dir,
    _log_path,
    _normalize_repo_slug,
    _read_cursor_env,
    _read_env_file,
    _read_markers,
    _resolve_repo_slug,
    _sh_env_file,
)

HOOK_BUNDLE_FILENAME = "sediment-hooks.pyz"
_HOOK_BUNDLE_MODULES = (
    "attribution.py",
    "delivery.py",
)
HOOK_BLOCK_END = "# <<< sediment-attribution <<<"
_HOOK_BLOCK_RE = re.compile(
    re.escape(HOOK_BLOCK_BEGIN) + r"(.*?)" + re.escape(HOOK_BLOCK_END) + r"\n?",
    re.DOTALL,
)
_REPO_HOOKS = (("post-commit", "stamp"),)
_LEGACY_REPO_HOOKS = ("post-commit", "prepare-commit-msg", "pre-push")
_SEDIMENT_EXE_RE = re.compile(
    r'^"[^"]*/sediment(?:\.exe)?" (?:cursor-hook|mark|transcript)(?:\s|$)',
    re.IGNORECASE,
)


def _is_sediment_command(command: str) -> bool:
    normalized = command.replace("\\", "/")
    return (
        HOOK_BUNDLE_FILENAME in normalized
        or bool(_SEDIMENT_EXE_RE.match(normalized))
        or " -m sediment_cli.transcript " in normalized
    )


def _package_source_bytes(filename: str) -> bytes:
    return importlib.resources.files("sediment_cli").joinpath(filename).read_bytes()


def build_hooks_zipapp(target: Path) -> Path:
    """Build a standalone stdlib-only ``.pyz`` hook archive from ``sediment_cli``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".sediment-hooks-") as staging:
        pkg_dir = Path(staging) / "sediment_cli"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "__init__.py").write_text(
            "# SPDX-License-Identifier: AGPL-3.0-or-later\n"
            f"__version__ = {json.dumps(_CLI_VERSION)}\n",
            encoding="utf-8",
        )
        for name in _HOOK_BUNDLE_MODULES:
            (pkg_dir / name).write_bytes(_package_source_bytes(name))
        temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
        try:
            zipapp.create_archive(
                staging,
                temporary,
                interpreter="/usr/bin/env python3",
                main="sediment_cli.attribution:main",
                compressed=True,
            )
            temporary.chmod(0o755)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    return target


def _local_hook_bundle() -> Path:
    """Return the user-local ``.pyz`` hook bundle, refreshing it from source."""
    return build_hooks_zipapp(Path.home() / ".sediment" / HOOK_BUNDLE_FILENAME)


# Claude Code tools whose use means "this session touched the repo" (edits and
# shell — shell covers agent-run `git commit`). MultiEdit is gone in 2.x
# clients but 1.x dispatches matchers by exact token, so keep it for them.
CLAUDE_MATCHER = "Edit|MultiEdit|Write|NotebookEdit|Bash"


def _error(message: str) -> None:
    print(ui.error_line(message), file=sys.stderr)


def _warn(message: str) -> None:
    print(ui.warn_line(message), file=sys.stderr)


def _skipped(message: str) -> str:
    """Report a step skipped because what it wires is absent, and return the
    installer's status word."""
    print(ui.style(message, "dim", stream=sys.stderr), file=sys.stderr)
    return "skipped"


def _install_repo_hooks(hooks_dir: Path) -> list[str]:
    """Install the post-commit hook block and clean legacy Git-notes hook blocks."""
    installed = [
        name
        for name, sub in _REPO_HOOKS
        if _install_hook_block(hooks_dir / name, _script_invocation(sub))
    ]
    for legacy in ("prepare-commit-msg", "pre-push"):
        _remove_hook_block(hooks_dir / legacy)
    return installed


DOCTOR_FAIL = "FAIL"
DOCTOR_OK = "ok"
DOCTOR_INFO = "info"

_SCRIPT_PATH_RE = re.compile(r'"([^"]*(?:sediment-hooks\.pyz|/sediment(?:\.exe)?))"')
_DOCTOR_LOG_EVENTS = (
    "unhooked-repo",
    *_CAPTURE_FAILURE_REASONS,
)

Finding = tuple[str, str, str]


def _hook_block_body(hook_file: Path) -> str | None:
    """Our marked block's contents in ``hook_file``, or None when absent.

    A missing file, a binary one, and a file whose block was deleted by hand
    all read the same: absent. Callers pass the path under the hooks dir git
    will actually execute (``_hooks_dir``), never a guessed one.
    """
    try:
        content = hook_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    match = _HOOK_BLOCK_RE.search(content)
    return match.group(1) if match else None


def _referenced_script(block: str) -> Path | None:
    """The stamper path a hook block or agent hook command invokes.

    Both invocation builders quote it (``_script_invocation`` uses
    ``sys.executable``, ``_fleet_invocation`` a PATH ``python3``), so one
    quoted-path match covers per-repo and fleet installs alike.
    """
    match = _SCRIPT_PATH_RE.search(block)
    return Path(match.group(1)) if match else None


def _iter_hooks(blocks: list) -> Iterator[dict]:
    """Every hook entry inside an agent config's event list. Shapes that are
    not ours to read are skipped rather than raised on — a hand-edited config
    must never crash install, uninstall, or doctor."""
    for block in blocks:
        if isinstance(block, dict) and isinstance(block.get("hooks"), list):
            for hook in block["hooks"]:
                if isinstance(hook, dict):
                    yield hook


def _agent_hook_commands(path: Path, event: str) -> list[str] | None:
    """Our ``mark`` commands under ``event`` in an agent config.

    ``[]`` means the file parsed and holds none of ours; None means the file
    exists but cannot be trusted (unreadable, invalid JSON, wrong shape) —
    a different finding than absent, and the same refusal ``install`` makes.
    """
    if not path.exists():
        return []
    config = _load_json(path)
    if config is None:
        return None
    try:
        blocks = _entries(_hooks(config), event)
    except ValueError:
        return None
    return [
        hook["command"]
        for hook in _iter_hooks(blocks)
        if isinstance(hook.get("command"), str)
        and _is_sediment_command(hook["command"])
    ]


def _transcript_source_available(command: str) -> bool:
    # Never execute an interpreter or shell command read from agent settings.
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    if (
        len(words) < 6
        or not words[0].startswith("PYTHONPATH=")
        or words[2:6] != ["-P", "-S", "-m", "sediment_cli.transcript"]
    ):
        return False
    package = Path(words[0].removeprefix("PYTHONPATH=")) / "sediment_cli"
    python = Path(words[1])
    return (
        python.is_absolute()
        and python.is_file()
        and os.access(python, os.X_OK)
        and package.is_absolute()
        and all(
            (package / name).is_file()
            for name in ("__init__.py", "transcript.py", "delivery.py")
        )
    )


def _doctor_agent_hook(
    check: str,
    paths: list[Path],
    subcommand: str,
    *,
    event: str = "PostToolUse",
    required: bool = True,
) -> Finding:
    """One finding for an agent hook entry that may live in several files.

    Claude Code reads an MDM-managed file *and* the per-user one; either
    carrying the entry means the agent marks. A file that does not parse is
    reported as its own failure rather than counted as absent — that is the
    state where ``install`` refuses to write and says nothing else.

    An agent this machine does not have reports info, never FAIL —
    ``install`` skips it on the same presence gate, and a doctor that goes
    red for a Codex-less machine gets ignored (``_doctor_pi_extension``
    already carries this rule).
    """
    if not any(path.parent.exists() for path in paths):
        return (
            DOCTOR_INFO,
            check,
            f"not detected ({paths[-1].parent} does not exist)",
        )
    searched = []
    for path in paths:
        commands = _agent_hook_commands(path, event)
        if commands is None:
            return (
                DOCTOR_FAIL,
                check,
                f"{path} is not valid JSON — install refuses it",
            )
        matching = [
            c
            for c in commands
            if subcommand in c.replace(" -m sediment_cli.transcript ", " transcript ")
        ]
        if matching:
            command = matching[0]
            if (
                " -m sediment_cli.transcript " in command
                and not _transcript_source_available(command)
            ):
                return (
                    DOCTOR_FAIL,
                    check,
                    f"{path} has an unavailable transcript interpreter or package — re-run install --transcripts",
                )
            script = _referenced_script(command)
            if script is not None and not script.exists():
                return (
                    DOCTOR_FAIL,
                    check,
                    f"{path} invokes {script}, which does not exist — "
                    "re-run install to repoint it",
                )
            return (DOCTOR_OK, check, f"present in {path}")
        searched.append(str(path))
    if required:
        return (
            DOCTOR_FAIL,
            check,
            f"no '{subcommand}' entry in {' or '.join(searched)} — "
            "sessions are never marked; run install",
        )
    return (
        DOCTOR_INFO,
        check,
        f"not installed in {' or '.join(searched)} (opt in with --transcripts)",
    )


def _doctor_fleet(findings: list[Finding]) -> None:
    """Check ``init.templateDir`` — the fleet's only stamping mechanism.

    Reads the *effective* value rather than the system scope alone: a global
    or repo-level override is what git will really use when cloning, and a
    fleet check that misses the override reports a template that is not
    actually in play.
    """
    template_dir = _git(["config", "--get", "init.templateDir"])
    if not template_dir:
        findings.append(
            (
                DOCTOR_INFO,
                "fleet template",
                "init.templateDir unset — not a fleet machine",
            )
        )
        return
    if not _is_our_template_dir(template_dir):
        findings.append(
            (
                DOCTOR_FAIL,
                "fleet template",
                f"init.templateDir is {template_dir}, whose post-commit is not "
                "sediment's — new clones will not stamp",
            )
        )
        return
    block = _hook_block_body(Path(template_dir) / "hooks" / "post-commit")
    script = _referenced_script(block or "")
    if script is None:
        findings.append(
            (
                DOCTOR_FAIL,
                "fleet template",
                f"{template_dir} post-commit names no stamper script — "
                "re-run install --fleet",
            )
        )
        return
    if not script.exists():
        findings.append(
            (
                DOCTOR_FAIL,
                "fleet template",
                f"{template_dir} invokes {script}, which does not exist — "
                "every clone stamps nothing",
            )
        )
        return
    try:
        with zipfile.ZipFile(script) as archive:
            differs = any(
                archive.read(f"sediment_cli/{name}") != _package_source_bytes(name)
                for name in _HOOK_BUNDLE_MODULES
            )
    except (OSError, KeyError, zipfile.BadZipFile) as exc:
        findings.append(
            (
                DOCTOR_INFO,
                "fleet template",
                f"could not read {script} to compare revisions: {exc}",
            )
        )
        return
    if differs:
        findings.append(
            (
                DOCTOR_INFO,
                "fleet template",
                f"{script} differs from the running package — "
                "confirm which revision the fleet should be on",
            )
        )
        return
    findings.append((DOCTOR_OK, "fleet template", f"{template_dir} invokes {script}"))


def _doctor_log(findings: list[Finding]) -> None:
    """Summarize the attribution log's misses, and name the repos to re-run in.

    Informational on purpose. These are historical events, and the live
    checks above and below decide the exit code: failing on the log would
    keep doctor red long after the cause was fixed, until someone deleted a
    file. The value here is the pointer — an unhooked repo nobody passed to
    doctor is otherwise invisible, which is exactly how it stayed hidden for
    months.
    """
    path = _log_path()
    counts: dict[str, int] = {}
    repos: list[str] = []
    stamps: list[datetime] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        findings.append((DOCTOR_INFO, "attribution log", f"{path}: no events recorded"))
        return
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        event = entry.get("event")
        if event not in _DOCTOR_LOG_EVENTS:
            continue
        counts[event] = counts.get(event, 0) + 1
        # Parsed, not string-compared: the log is append-only UTC today, but
        # a string max would silently mis-order the moment it is not.
        try:
            instant = datetime.fromisoformat(str(entry.get("at", "")))
            if instant.tzinfo is not None:
                stamps.append(instant)
        except ValueError:
            pass
        git_dir = entry.get("git_dir")
        if (
            event == "unhooked-repo"
            and isinstance(git_dir, str)
            and git_dir not in repos
        ):
            repos.append(git_dir)
    if not counts:
        findings.append((DOCTOR_INFO, "attribution log", f"{path}: no misses recorded"))
        return
    summary = ", ".join(f"{count} {event}" for event, count in sorted(counts.items()))
    latest = max(stamps, default=None)
    detail = summary
    if latest is not None:
        detail += f" (most recent {latest.isoformat(timespec='seconds')})"
    if repos:
        detail += f"; unhooked: {', '.join(repos)} — pass these to doctor or install"
    findings.append((DOCTOR_INFO, "attribution log", detail))


def _doctor_hooks(findings: list[Finding], label: str, repo: Path) -> None:
    """Check that the repository's post-commit hook carries a runnable block."""
    hooks_dir = _hooks_dir(repo)
    if hooks_dir is None:
        findings.append(
            (
                DOCTOR_FAIL,
                f"hooks[{label}]",
                "cannot resolve the hooks dir git would run",
            )
        )
        return
    broken = []
    for name, invocation in _REPO_HOOKS:
        subcommand = invocation.split()[0]
        block = _hook_block_body(hooks_dir / name)
        if block is None:
            broken.append(f"{name} missing")
            continue
        if subcommand not in block:
            broken.append(f"{name} does not invoke {subcommand}")
            continue
        script = _referenced_script(block)
        if script is None:
            broken.append(f"{name} names no hook bundle or executable")
        elif not script.exists():
            broken.append(f"{name} invokes {script}, which does not exist")
    if broken:
        findings.append(
            (
                DOCTOR_FAIL,
                f"hooks[{label}]",
                f"{'; '.join(broken)} (in {hooks_dir}) — run install {repo}",
            )
        )
        return
    findings.append(
        (DOCTOR_OK, f"hooks[{label}]", f"post-commit current in {hooks_dir}")
    )


def _doctor_markers(findings: list[Finding], label: str, repo: Path) -> None:
    """Inspect pending generations without writing or guessing consumption."""
    check = f"markers[{label}]"
    git_dir = _git_dir(repo)
    if git_dir is None:
        return
    markers = _read_markers(git_dir / MARKER_FILENAME)
    if not markers:
        findings.append((DOCTOR_OK, check, "no unconsumed markers"))
        return
    findings.append(
        (
            DOCTOR_INFO,
            check,
            f"{len(markers)} pending generation(s) — inspect the attribution log or delivery status before retrying; "
            "marker timestamps do not establish consumption",
        )
    )


def _doctor_pi_extension() -> Finding:
    """The pi shim's registration finding.

    pi is an opt-in second harness: a machine without it reports info, never
    FAIL (a doctor that goes red for normal states gets ignored). pi present
    but the shim unregistered is FAIL — those sessions are never marked.

    Installed CLIs carry the same MIT extension as source checkouts.
    """
    path = _pi_settings_path()
    if not path.parent.exists():
        return (DOCTOR_INFO, "pi extension", "pi not detected (no ~/.pi/agent)")
    config = _load_json(path)
    if config is None:
        return (
            DOCTOR_FAIL,
            "pi extension",
            f"{path} is not valid JSON — install refuses it",
        )
    shim = _pi_extension_dir()
    if shim is None:
        return (
            DOCTOR_FAIL,
            "pi extension",
            "extension files missing — reinstall sediment-cli, then run install",
        )
    extensions = config.get("extensions")
    if isinstance(extensions, list) and str(shim) in extensions:
        return (DOCTOR_OK, "pi extension", f"registered in {path}")
    return (
        DOCTOR_FAIL,
        "pi extension",
        f"not registered in {path} — pi sessions are never marked; run install",
    )


def _doctor_cursor_hooks(*, capture: bool = True) -> Finding:
    path = _cursor_hooks_path()
    if not path.parent.exists():
        return (DOCTOR_INFO, "cursor hooks", "Cursor not detected (no ~/.cursor)")
    config = _load_json(path)
    if config is None:
        return (
            DOCTOR_FAIL,
            "cursor hooks",
            f"{path} is not valid JSON — install refuses it",
        )
    try:
        hooks = _cursor_hooks(config)
    except ValueError as exc:
        return (DOCTOR_FAIL, "cursor hooks", f"{path} {exc}")
    for event, matcher in _CURSOR_HOOKS.items():
        entries = hooks.get(event, [])
        ours = [entry for entry in entries if _is_cursor_hook(entry)]
        if len(ours) != 1:
            return (
                DOCTOR_FAIL,
                "cursor hooks",
                f"{event} has {len(ours)} Sediment entries; run install",
            )
        script = _referenced_script(ours[0]["command"])
        if script is not None and not script.exists():
            return (
                DOCTOR_FAIL,
                "cursor hooks",
                f"{path} invokes {script}, which does not exist — re-run install",
            )
        command = ours[0]["command"]
        if command not in {
            _cursor_hook_command(env=True),
            _cursor_hook_command(env=False),
        }:
            return (
                DOCTOR_FAIL,
                "cursor hooks",
                f"{event} has a stale command; run install",
            )
        if ours[0] != _cursor_hook_entry(command, matcher):
            return (
                DOCTOR_FAIL,
                "cursor hooks",
                f"{event} has a stale matcher or shape; run install",
            )
    # `--agent cursor` reports this in its own capture endpoint row.
    status, _, detail = (
        _doctor_capture_endpoint(cursor=True) if capture else (DOCTOR_OK, "", "")
    )
    if status == DOCTOR_FAIL:
        return (status, "cursor hooks", detail)
    return (DOCTOR_OK, "cursor hooks", f"present in {path}")


def cmd_doctor(
    repos: list[str],
    agent: str | None = None,
    session_id: str | None = None,
    transcripts: bool = False,
    inference_calls: bool = False,
) -> int:
    """One-shot client-side health check. Exits 1 when any check FAILs.

    Exit codes: 0 every check passed (``info`` findings do not count), 1 at
    least one FAIL, 2 bad arguments (argparse). Suitable for an
    MDM-scheduled script: one line per finding on stdout, verdict in the
    exit code.
    """
    findings: list[Finding] = []
    for harness, paths in (
        ("claude-code", _claude_settings_candidates()),
        ("codex", [_codex_hooks_path()]),
    ):
        if agent is not None and agent != harness:
            continue
        findings.append(
            _doctor_agent_hook(f"{harness} hook", paths, f"mark --tool {harness}")
        )
        findings.append(
            _doctor_agent_hook(
                f"{harness} transcript hook",
                paths,
                f" transcript --agent {harness}",
                event="SessionEnd",
                required=transcripts,
            )
        )
        if harness == "claude-code":
            findings.append(
                _doctor_agent_hook(
                    "claude-code snapshot hook",
                    paths,
                    " transcript snapshot --agent claude-code",
                    event="PreToolUse",
                    required=False,
                )
            )
    if agent in (None, "cursor"):
        findings.append(_doctor_cursor_hooks(capture=agent is None))
    if agent in (None, "pi"):
        findings.append(_doctor_pi_extension())
    if agent is not None:
        required_checks = {f"{agent} hook", "cursor hooks", "pi extension"}
        if transcripts:
            required_checks.add(f"{agent} transcript hook")
        findings = [
            (
                DOCTOR_FAIL
                if status == DOCTOR_INFO and check in required_checks
                else status,
                check,
                detail,
            )
            for status, check, detail in findings
        ]
        if agent == "pi" and transcripts:
            enabled = os.environ.get("SEDIMENT_PI_TRANSCRIPTS") == "1"
            findings.append(
                (
                    DOCTOR_OK if enabled else DOCTOR_FAIL,
                    "pi transcript opt-in",
                    "enabled"
                    if enabled
                    else "set SEDIMENT_PI_TRANSCRIPTS=1 in the pi environment",
                )
            )
    _doctor_fleet(findings)
    _doctor_log(findings)
    if agent is None:
        _doctor_server(findings)
    findings.append(
        _doctor_capture_endpoint(
            required=agent in ("cursor", "pi") or transcripts,
            cursor=agent == "cursor",
        )
    )
    findings.append(_doctor_delivery(os.environ.get("SEDIMENT_DELIVERY_DIR")))
    for repo in repos:
        path = Path(repo).resolve()
        label = str(path)
        if _git_dir(path) is None:
            findings.append((DOCTOR_FAIL, f"repo[{label}]", "not a git work tree"))
            continue
        _doctor_hooks(findings, label, path)
        _doctor_markers(findings, label, path)
        if agent is not None and session_id is not None:
            _doctor_session_evidence(
                findings, path, agent, session_id, transcripts, inference_calls
            )
    width = max(len(status) for status, _, _ in findings)
    for status, check, detail in findings:
        # info stays neutral — phosphor is for passing checks only.
        color = {DOCTOR_FAIL: "iron-oxide", DOCTOR_OK: "phosphor"}.get(status, "dim")
        print(f"{ui.style(f'{status:<{width}}', color)}  {check}: {detail}")
    failures = sum(1 for status, _, _ in findings if status == DOCTOR_FAIL)
    if failures:
        # Flush first: the two streams are separately buffered, so without
        # this the verdict lands above the findings it summarizes whenever
        # stdout is a pipe (the MDM-script case).
        sys.stdout.flush()
        verdict = ui.style(
            f"{failures} check(s) failed.", "iron-oxide", stream=sys.stderr
        )
        print(f"\n{verdict}", file=sys.stderr)
    return 1 if failures else 0


def _venv_root_for(executable: Path) -> Path | None:
    """Return the virtualenv root that owns ``executable``, if any."""
    for root in (executable.parent.parent, executable.parent):
        if (root / "pyvenv.cfg").is_file():
            return root
    return None


def _sediment_executable() -> str | None:
    """The selected ``sediment`` command, or None on a bare checkout.

    Resolved at INSTALL time and embedded absolute: hook runtime PATH (a
    Dock-launched agent, a bare git env) cannot be trusted to contain the
    user's tool bin dir. Honor an explicitly invoked CLI, including a retained
    source checkout. Bare scripts skip virtualenv shims that are not the
    active interpreter's environment.
    """
    invoked = Path(sys.argv[0]).absolute()
    if invoked.name == "sediment" and invoked.is_file() and os.access(invoked, os.X_OK):
        return str(invoked)
    try:
        active_prefix = Path(sys.prefix).resolve()
    except OSError:
        active_prefix = Path(sys.prefix)
    for d in os.get_exec_path():
        cand = Path(d) / "sediment"
        if not (cand.is_file() and os.access(cand, os.X_OK)):
            continue
        try:
            resolved = cand.resolve()
        except OSError:
            resolved = cand
        owned = _venv_root_for(resolved)
        if owned is not None:
            try:
                if owned.resolve() != active_prefix:
                    continue
            except OSError:
                continue
        return str(cand.absolute())
    return None


def _repo_root_file(*relpath: str) -> Path | None:
    """Resolve a checkout file by walking up from this module. Returns None
    when installed from a wheel, where checkout-only assets are absent."""
    here = Path(__file__).resolve()
    for parent in here.parents[:5]:
        cand = parent.joinpath(*relpath)
        if cand.exists():
            return cand
    return None


def _script_invocation(subcommand: str) -> str:
    exe = _sediment_executable()
    if exe:
        return f'"{exe}" {subcommand} || true'
    bundle = _local_hook_bundle()
    return f'"{sys.executable}" "{bundle}" {subcommand} || true'


# Interpreters whose scripts can safely receive an appended sh block. A
# substring test would wrongly admit fish/pwsh (both contain "sh"), whose
# syntax our block would break.
_POSIX_SHELLS = frozenset({"sh", "bash", "dash", "ash", "ksh", "zsh"})


def _sh_compatible(content: str) -> bool:
    """True if a hook script can safely receive an appended sh block."""
    first = content.splitlines()[0] if content else ""
    if not first.startswith("#!"):
        return True  # git runs shebang-less hooks through sh
    parts = first[2:].strip().split()
    if not parts:
        return False
    interpreter = Path(parts[0]).name
    if interpreter == "env":
        rest = [p for p in parts[1:] if not p.startswith("-")]  # skip env flags
        interpreter = Path(rest[0]).name if rest else ""
    return interpreter in _POSIX_SHELLS


def _install_hook_block(hook_file: Path, command: str) -> bool:
    """Insert/replace our marked block in a hook script, preserving the rest.

    Refuses (returns False) when the existing hook is not an sh script —
    appending sh to a python/binary hook would break every commit/push, the
    one thing the stamper must never do.

    The block saves the status it found and restores it after ``command``.
    ``command`` ends in ``|| true``, so a Sediment failure cannot fail the
    commit or push. The restore runs in a subshell: later hook commands still
    run, and ``set -e`` doesn't treat the restored status as a block failure.
    """
    # The subshell restores the previous command's status without exiting the
    # hook or leaking `__sediment_status`. `&& :` keeps that restored status
    # from tripping `set -e` before later commands.
    block = (
        f"{HOOK_BLOCK_BEGIN}\n"
        "(\n"
        "    __sediment_status=$?\n"
        f"    {command}\n"
        '    exit "$__sediment_status"\n'
        ") && :\n"
        f"{HOOK_BLOCK_END}\n"
    )
    if hook_file.exists():
        try:
            content = hook_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            _warn(
                f"{hook_file} is not a text hook script; "
                "not modified — install this hook manually"
            )
            return False
        if not _sh_compatible(content):
            _warn(
                f"{hook_file} is not an sh script; "
                "not modified — install this hook manually"
            )
            return False
        if _HOOK_BLOCK_RE.search(content):
            # Replace via a function, not the string form: `block` embeds an
            # absolute script path, so a literal `\` or a `\g`/`\1` sequence in
            # it would be parsed as a replacement escape and raise re.error
            # (breaks the re-install path on Windows paths like C:\…).
            content = _HOOK_BLOCK_RE.sub(lambda _m: block, content)
        else:
            if content and not content.endswith("\n"):
                content += "\n"
            content += block
    else:
        content = f"#!/bin/sh\n{block}"
    hook_file.parent.mkdir(parents=True, exist_ok=True)
    hook_file.write_text(content, encoding="utf-8")
    hook_file.chmod(hook_file.stat().st_mode | 0o755)
    return True


def _remove_hook_block(hook_file: Path) -> None:
    if not hook_file.exists():
        return
    try:
        content = hook_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return  # not a text hook we ever wrote to
    hook_file.write_text(_HOOK_BLOCK_RE.sub("", content), encoding="utf-8")


def _claude_settings_path() -> Path:
    return Path.home() / ".claude" / "settings.json"


def _codex_hooks_path() -> Path:
    home = os.environ.get("CODEX_HOME")
    return (Path(home) if home else Path.home() / ".codex") / "hooks.json"


def _cursor_hooks_path() -> Path:
    return Path.home() / ".cursor" / "hooks.json"


def _pi_settings_path() -> Path:
    return Path.home() / ".pi" / "agent" / "settings.json"


def _pi_extension_dir() -> Path | None:
    """Resolve the packaged MIT extension, or the editable checkout's shim."""
    packaged = Path(__file__).resolve().parent / "_pi"
    if (packaged / "index.ts").is_file():
        return packaged
    return _repo_root_file("shims", "pi")


def _load_json(path: Path) -> dict | None:
    """Load an agent config: {} for a missing file, None for one we must not
    touch (unreadable, invalid JSON, or non-object top level).

    The None path is load-bearing: writing back a default over a file that
    merely failed to parse would destroy the user's settings.
    """
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json_atomic(path: Path, data: dict) -> None:
    """Write via temp file + rename so a crash can't truncate the config."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".sediment-tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _is_our_hook(hook: dict) -> bool:
    """True if this hook entry is one we installed (stamper or transcript
    extractor). Tolerates a non-string ``command`` (a malformed-but-parseable
    config): ``in`` against a non-str would raise TypeError and crash
    install/uninstall — the best-effort installer must never do that."""
    command = hook.get("command", "")
    return isinstance(command, str) and _is_sediment_command(command)


def _is_cursor_hook(hook: object) -> bool:
    if not isinstance(hook, dict):
        return False
    command = hook.get("command")
    return (
        isinstance(command, str)
        and "cursor-hook" in command
        and _is_sediment_command(command)
    )


def _edit_config(
    path: Path, label: str, edit: Callable[[dict], str], *, remove: bool = False
) -> str:
    """Validate and edit in memory. Publish only a complete change."""
    action = "removed" if remove else "installed"
    try:
        config = _load_json(path)
        if config is None:
            raise ValueError("is not valid JSON")
        result = edit(config)
        if result in {"added", "updated", "removed"}:
            _write_json_atomic(path, config)
        return result
    except (ValueError, OSError) as exc:
        reason = type(exc).__name__ if isinstance(exc, OSError) else str(exc)
        _warn(f"{path} {reason}; {label} NOT {action} — fix the file and re-run")
        return "skipped"


def _entries(config: dict, key: str) -> list:
    entries = config.setdefault(key, [])
    if not isinstance(entries, list):
        raise ValueError(f"has a non-list {key}")
    return entries


def _hooks(config: dict) -> dict:
    hooks = config.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("has a non-object 'hooks' key")
    return hooks


def _install_agent_entry(
    path: Path, block: dict, label: str, event: str = "PostToolUse"
) -> str:
    def upsert(config: dict) -> str:
        blocks = _entries(_hooks(config), event)
        ours = [hook for hook in _iter_hooks(blocks) if _is_our_hook(hook)]
        if not ours:
            blocks.append(block)
            return "added"
        desired = block["hooks"][0]["command"]
        if all(hook["command"] == desired for hook in ours):
            return "already present"
        for hook in ours:
            hook["command"] = desired
        return "updated"

    return _edit_config(path, f"{label} hook", upsert)


def _claude_hook_block(command: str) -> dict:
    """The Claude Code PostToolUse entry — the one place CLAUDE_MATCHER is
    wired into a fragment (per-user install and the fleet bundle both build
    from here, so the doc'd MDM fragment can never drift from the installer)."""
    return {
        "matcher": CLAUDE_MATCHER,
        "hooks": [{"type": "command", "command": command}],
    }


def _codex_hook_block(command: str) -> dict:
    return {"hooks": [{"type": "command", "command": command}]}


def _install_claude_hook() -> str:
    if not _claude_settings_path().parent.exists():
        return _skipped(
            "claude-code hook: skipped (Claude Code not detected — "
            f"{_claude_settings_path().parent} does not exist)"
        )
    return _install_agent_entry(
        _claude_settings_path(),
        _claude_hook_block(_script_invocation("mark --tool claude-code")),
        "claude-code",
    )


def _install_codex_hook() -> str:
    if not _codex_hooks_path().parent.exists():
        return _skipped(
            "codex hook: skipped (Codex not detected — "
            f"{_codex_hooks_path().parent} does not exist)"
        )
    return _install_agent_entry(
        _codex_hooks_path(),
        _codex_hook_block(_script_invocation("mark --tool codex")),
        "codex",
    )


def _cursor_hook_entry(command: str, matcher: str | None) -> dict:
    entry = {"command": command}
    if matcher is not None:
        entry["matcher"] = matcher
    return entry


def _cursor_hooks(config: dict) -> dict:
    version = config.get("version", 1)
    if type(version) is not int or version != 1:
        raise ValueError("has unsupported Cursor hook version")
    hooks = _hooks(config)
    for event in _CURSOR_HOOKS:
        if event not in hooks:
            continue
        for index, entry in enumerate(_entries(hooks, event)):
            prefix = f"has invalid {event} entry: entry {index}"
            if not isinstance(entry, dict):
                raise ValueError(f"{prefix} is not an object")
            if not isinstance(entry.get("command"), str):
                raise ValueError(f"{prefix} has a non-string command")
            if "matcher" in entry and not isinstance(entry["matcher"], str):
                raise ValueError(f"{prefix} has a non-string matcher")
    return hooks


def _cursor_hook_command(*, env: bool) -> str:
    subcommand = "cursor-hook"
    if env:
        subcommand += f" --env-file {shlex.quote(str(_sh_env_file()))}"
    return _script_invocation(subcommand)


def _install_cursor_hooks(*, env: bool = True) -> str:
    path = _cursor_hooks_path()
    if not path.parent.exists():
        return _skipped(
            "cursor hooks: skipped (Cursor not detected — ~/.cursor does not exist)"
        )
    return _edit_cursor(_cursor_hook_command(env=env))


def _remove_cursor_entries() -> bool:
    return _edit_cursor(None) == "removed"


def _edit_cursor(command: str | None) -> str:
    def edit(config: dict) -> str:
        hooks = _cursor_hooks(config)
        changed = command is not None and "version" not in config
        found = False
        for event, matcher in _CURSOR_HOOKS.items():
            entries = hooks.get(event, [])
            ours = [entry for entry in entries if _is_cursor_hook(entry)]
            found |= bool(ours)
            desired = [] if command is None else [_cursor_hook_entry(command, matcher)]
            if ours != desired:
                hooks[event] = [
                    entry for entry in entries if not _is_cursor_hook(entry)
                ] + desired
                changed = True
        if not changed:
            return "already present"
        if command is None:
            return "removed"
        config["version"] = 1
        return "updated" if found else "added"

    return _edit_config(
        _cursor_hooks_path(),
        "cursor hook entries" if command is None else "cursor hooks",
        edit,
        remove=command is None,
    )


def _install_pi_extension() -> str:
    if not _pi_settings_path().parent.exists():
        return _skipped(
            "pi extension: skipped (pi not detected — ~/.pi/agent does not exist)"
        )
    return _edit_pi(remove=False)


def _remove_pi_extension() -> bool:
    return _edit_pi(remove=True) == "removed"


def _edit_pi(*, remove: bool) -> str:
    shim = _pi_extension_dir()
    if shim is None:
        return _skipped(
            "pi extension: skipped (extension files missing — reinstall sediment-cli, then run install)"
        )
    entry = str(shim)

    def edit(config: dict) -> str:
        extensions = _entries(config, "extensions")
        if remove and entry in extensions:
            extensions.remove(entry)
            return "removed"
        if not remove and entry not in extensions:
            extensions.append(entry)
            return "added"
        return "unchanged" if remove else "already present"

    return _edit_config(_pi_settings_path(), "pi extension", edit, remove=remove)


def _transcript_invocation(subcommand: str = "", *, agent: str = "claude-code") -> str:
    argument = f" {subcommand}" if subcommand else ""
    executable = _sediment_executable()
    if executable is not None:
        return f'"{executable}" transcript{argument} --agent {agent} || true'
    # A bare checkout may only be on the installer's sys.path. Keep the
    # edited repository and its site customizations out of the hook imports.
    root = shlex.quote(str(Path(__file__).resolve().parents[1]))
    python = shlex.quote(sys.executable)
    return (
        f"PYTHONPATH={root} {python} -P -S -m sediment_cli.transcript"
        f"{argument} --agent {agent} || true"
    )


def _install_transcript_hook() -> str:
    """Opt-in (ADR 0007): the SessionEnd extractor ships edit text pairs,
    so it is never installed implicitly with the stamper's own hooks."""
    invocation = _transcript_invocation()
    return _install_agent_entry(
        _claude_settings_path(),
        {"hooks": [{"type": "command", "command": invocation}]},
        "claude-code transcript",
        event="SessionEnd",
    )


def _install_codex_transcript_hook() -> str:
    """Opt-in Codex SessionEnd extractor for structured patch events."""
    path = _codex_hooks_path()
    if not path.parent.exists():
        return _skipped(
            "codex SessionEnd hook: skipped (Codex not detected — "
            f"{path.parent} does not exist)"
        )
    invocation = _transcript_invocation(agent="codex")
    return _install_agent_entry(
        path,
        {"hooks": [{"type": "command", "command": invocation}]},
        "codex transcript",
        event="SessionEnd",
    )


# Only the edit tools: the snapshot hook reads the file each call is about to
# write, so Bash and the read-only tools have nothing for it to do.
CLAUDE_EDIT_MATCHER = "Edit|Write|MultiEdit"


def _install_snapshot_hook() -> str:
    """The external-delta snapshots, same ``--transcripts`` opt-in.

    Bundled with the SessionEnd extractor rather than flagged separately:
    the counts are only ever shipped by that extractor, so installing one
    without the other either produces a cache nothing reads or a session-end
    pass with no windows to report.
    """
    invocation = _transcript_invocation("snapshot")
    return _install_agent_entry(
        _claude_settings_path(),
        {
            "matcher": CLAUDE_EDIT_MATCHER,
            "hooks": [{"type": "command", "command": invocation}],
        },
        "claude-code snapshot",
        event="PreToolUse",
    )


def _remove_agent_entries(path: Path) -> bool:
    def remove(config: dict) -> str:
        changed = False
        for blocks in _hooks(config).values():
            if not isinstance(blocks, list):
                continue
            for block in blocks.copy():
                if not any(_is_our_hook(hook) for hook in _iter_hooks([block])):
                    continue
                changed = True
                block["hooks"] = [
                    hook
                    for hook in block["hooks"]
                    if not (isinstance(hook, dict) and _is_our_hook(hook))
                ]
                if not block["hooks"]:
                    blocks.remove(block)
        return "removed" if changed else "unchanged"

    return _edit_config(path, "agent hooks", remove, remove=True) == "removed"


ENV_BLOCK_BEGIN = "# >>> sediment env >>>"
ENV_BLOCK_END = "# <<< sediment env <<<"
_PROFILE_NAMES = (".zprofile", ".bashrc", ".profile")


_CAPTURE_LOGIN = (
    "run sediment login <url> --capture --with-token to enroll an ingest credential"
)


def _capture_credentials(*, verify_override: bool = True) -> tuple[str, str] | None:
    try:
        server = client.current_server()
    except client.ClientError:
        return None
    if server is None:
        return None
    url, entry = server
    override = os.environ.get("SEDIMENT_INGEST_TOKEN")
    if override:
        if not verify_override:
            return url, override
        try:
            if client.probe_me(url, override)["authority"] == "ingest":
                return url, override
        except client.ClientError:
            pass
        raise ValueError("capture override must have verified ingest authority")
    if entry is None:
        return None
    if (
        not isinstance(entry, dict)
        or entry.get("capture_authority") != "ingest"
        or not isinstance(entry.get("capture_client_id"), str)
        or not entry["capture_client_id"]
    ):
        raise ValueError(_CAPTURE_LOGIN)
    token = entry.get("capture_token")
    if (
        not isinstance(token, str)
        or not token
        or token == entry.get("token")
        or any(ord(c) < 32 or ord(c) == 127 for c in token)
    ):
        raise ValueError(_CAPTURE_LOGIN)
    return url, token


def _fish_env_file() -> Path:
    return Path.home() / ".config" / "fish" / "conf.d" / "sediment.fish"


def _env_pairs(
    url: str,
    token: str,
    user_id: str | None,
) -> list[tuple[str, str]]:
    """The §5.1 block, generated. The exporter appends /v1/logs itself, so
    the endpoint is the bare server URL."""
    pairs = [
        ("CLAUDE_CODE_ENABLE_TELEMETRY", "1"),
        ("OTEL_LOGS_EXPORTER", "otlp"),
        ("OTEL_EXPORTER_OTLP_PROTOCOL", "http/json"),
        ("OTEL_EXPORTER_OTLP_ENDPOINT", url),
        ("OTEL_EXPORTER_OTLP_HEADERS", f"Authorization=Bearer {token}"),
        ("OTEL_LOG_TOOL_DETAILS", "1"),
        ("SEDIMENT_INGEST_TOKEN", token),
    ]
    try:
        delivery.configured_destination("events", {"SEDIMENT_OTLP_ENDPOINT": url})
        pairs.append(("SEDIMENT_OTLP_ENDPOINT", url))
    except ValueError:
        _warn(f"capture endpoint rejected; {_CAPTURE_ENDPOINT_FORMS}")
    if user_id:
        pairs.append(("OTEL_RESOURCE_ATTRIBUTES", f"user.id={user_id}"))
    return pairs


def _write_0600(path: Path, content: str) -> None:
    """Publish a complete private file without truncating the previous version."""
    if path.is_symlink():
        raise ValueError(
            "refusing to replace a symbolic link with private configuration"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_env_files(pairs: list[tuple[str, str]]) -> None:
    header = "# Written by `sediment install` — rewritten on re-run.\n"
    sh = header + "".join(f"export {k}={shlex.quote(v)}\n" for k, v in pairs)
    # fish accepts the same single-quote escaping shlex emits.
    fish = header + "".join(f"set -gx {k} {shlex.quote(v)}\n" for k, v in pairs)
    _write_0600(_sh_env_file(), sh)
    _write_0600(_fish_env_file(), fish)


def _wire_profiles() -> list[Path]:
    """Append the guarded source block to profiles that exist (idempotent);
    when none exist, create .zprofile + .profile so both login-shell
    families pick it up. fish needs nothing — conf.d auto-loads."""
    block = (
        f"\n{ENV_BLOCK_BEGIN}\n"
        '[ -f "$HOME/.sediment/env.sh" ] && . "$HOME/.sediment/env.sh"\n'
        f"{ENV_BLOCK_END}\n"
    )
    targets = [Path.home() / n for n in _PROFILE_NAMES if (Path.home() / n).exists()]
    if not targets:
        targets = [Path.home() / ".zprofile", Path.home() / ".profile"]
    wired: list[Path] = []
    for target in targets:
        content = target.read_text(encoding="utf-8") if target.exists() else ""
        if ENV_BLOCK_BEGIN not in content:
            target.write_text(content + block, encoding="utf-8")
        wired.append(target)
    return wired


def _unwire_env() -> list[str]:
    """Uninstall's inverse: remove the env files and strip the guarded
    blocks. Returns human-readable descriptions of what was removed."""
    removed: list[str] = []
    for path in (_sh_env_file(), _fish_env_file()):
        try:
            path.unlink()
            removed.append(str(path))
        except OSError:
            pass
    # Also eat the blank line _wire_profiles prepends, so wire/unwire cycles
    # leave the profile byte-identical.
    pattern = re.compile(
        r"\n?"
        + re.escape(ENV_BLOCK_BEGIN)
        + r".*?"
        + re.escape(ENV_BLOCK_END)
        + r"\n?",
        re.DOTALL,
    )
    for name in _PROFILE_NAMES:
        profile = Path.home() / name
        try:
            content = profile.read_text(encoding="utf-8")
        except OSError:
            continue
        stripped = pattern.sub("", content)
        if stripped != content:
            profile.write_text(stripped, encoding="utf-8")
            removed.append(f"{profile} (env block)")
    return removed


def cmd_install_env(user_id: str | None, transcripts: bool = False) -> str:
    """Wire the agent telemetry env from the login config; the install
    summary string says what happened."""
    cfg = _capture_credentials()
    if cfg is None:
        return f"skipped (capture credential is absent; {_CAPTURE_LOGIN})"
    url, token = cfg
    pairs = _env_pairs(url, token, user_id)
    previous = _saved_enrollment()
    if transcripts or previous.get("SEDIMENT_PI_TRANSCRIPTS") == "1":
        pairs.append(("SEDIMENT_PI_TRANSCRIPTS", "1"))
    directory = _delivery_directory(previous)
    if directory:
        pairs.append(("SEDIMENT_DELIVERY_DIR", directory))
    _write_env_files(pairs)
    wired = _wire_profiles()
    profiles = ", ".join(p.name for p in wired)
    return (
        f"wrote {_sh_env_file()} and {_fish_env_file()} (0600), sourced from "
        f"{profiles}; restart running agent sessions to pick it up"
    )


def _saved_enrollment() -> dict[str, str]:
    try:
        return _read_env_file(
            _sh_env_file(), ("SEDIMENT_DELIVERY_DIR", "SEDIMENT_PI_TRANSCRIPTS")
        )
    except FileNotFoundError:
        return {}


def _delivery_directory(previous: dict[str, str] | None = None) -> str | None:
    value = os.environ.get("SEDIMENT_DELIVERY_DIR")
    if value is None:
        value = (_saved_enrollment() if previous is None else previous).get(
            "SEDIMENT_DELIVERY_DIR", ""
        )
    value = value.strip()
    if any(character in value for character in "\0\r\n"):
        raise ValueError("delivery enrollment is invalid")
    return value or None


def _doctor_delivery(directory: str | None) -> Finding:
    directory = (directory or "").strip()
    if not directory:
        return (DOCTOR_INFO, "delivery", "best_effort; buffering is disabled")
    try:
        state = delivery.status(directory)
    except (OSError, ValueError, RuntimeError):
        return (
            DOCTOR_FAIL,
            "delivery",
            "private storage is unsafe or unreadable; worker enrollment is incomplete",
        )
    if (
        not isinstance(state, dict)
        or state.get("format_version") != delivery.FORMAT_VERSION
        or type(state.get("worker_running")) is not bool
    ):
        return (
            DOCTOR_FAIL,
            "delivery",
            "helper status is incompatible; install the matching helper before starting a worker",
        )
    path = Path(directory)
    if not path.is_dir():
        return (
            DOCTOR_FAIL,
            "delivery",
            "private storage is missing; start a supervised delivery worker",
        )
    if not os.access(path, os.R_OK | os.W_OK | os.X_OK):
        return (
            DOCTOR_FAIL,
            "delivery",
            "private storage is not writable; worker enrollment is incomplete",
        )
    if not state["worker_running"]:
        return (
            DOCTOR_FAIL,
            "delivery",
            "helper available, private writable storage; worker is not running; start delivery replay --watch under a process supervisor",
        )
    return (
        DOCTOR_OK,
        "delivery",
        "buffered; helper available, private writable storage, worker running",
    )


_CAPTURE_ENDPOINT_FORMS = (
    "use HTTPS for remote hosts or HTTP for literal loopback; "
    "use the origin, /v1/events, or /v1/logs path without credentials, query, or fragment"
)


def _doctor_capture_endpoint(
    required: bool = False, *, cursor: bool = False
) -> Finding:
    environment = os.environ
    managed = False
    if cursor:
        config = _load_json(_cursor_hooks_path()) or {}
        hooks = config.get("hooks", {})
        entries = hooks.get("postToolUse", []) if isinstance(hooks, dict) else []
        managed = isinstance(entries, list) and any(
            isinstance(entry, dict)
            and entry.get("command") == _cursor_hook_command(env=True)
            for entry in entries
        )
        if managed:
            try:
                environment = _read_cursor_env(_sh_env_file())
            except (OSError, UnicodeError, ValueError):
                return (
                    DOCTOR_FAIL,
                    "capture endpoint",
                    "Cursor capture environment is missing, unreadable, or "
                    f"invalid; {_CAPTURE_LOGIN}, then run sediment install",
                )
    configured = environment.get("SEDIMENT_OTLP_ENDPOINT")
    if not configured:
        return (
            DOCTOR_FAIL if required or managed else DOCTOR_INFO,
            "capture endpoint",
            "SEDIMENT_OTLP_ENDPOINT is unset; dedicated hook delivery is disabled",
        )
    try:
        delivery.configured_destination("events", environment)
    except ValueError:
        return (DOCTOR_FAIL, "capture endpoint", f"rejected; {_CAPTURE_ENDPOINT_FORMS}")
    if managed and not environment.get("SEDIMENT_INGEST_TOKEN"):
        return (
            DOCTOR_FAIL,
            "capture endpoint",
            "Cursor capture environment lacks SEDIMENT_INGEST_TOKEN; run sediment install",
        )
    if managed:
        return (
            DOCTOR_OK,
            "capture endpoint",
            "Cursor managed endpoint is accepted; ingest token is configured",
        )
    return (DOCTOR_OK, "capture endpoint", "SEDIMENT_OTLP_ENDPOINT is accepted")


_CODEX_OTEL_BEGIN = "# BEGIN SEDIMENT CODEX TELEMETRY"
_CODEX_OTEL_END = "# END SEDIMENT CODEX TELEMETRY"
_CODEX_OTEL_BLOCK = re.compile(
    rf"^{_CODEX_OTEL_BEGIN}\n.*?^{_CODEX_OTEL_END}\n?", re.MULTILINE | re.DOTALL
)


def _without_codex_telemetry(original: str) -> str:
    """Verify that removing the marked table preserves every unmanaged setting."""
    try:
        parsed = tomllib.loads(original)
        managed = _CODEX_OTEL_BLOCK.findall(original)
        if (
            original.count(_CODEX_OTEL_BEGIN) != len(managed)
            or original.count(_CODEX_OTEL_END) != len(managed)
            or len(managed) > 1
            or (managed and "otel" not in parsed)
        ):
            raise ValueError
        remaining = _CODEX_OTEL_BLOCK.sub("", original)
        unmanaged = tomllib.loads(remaining)
        if "otel" in unmanaged or unmanaged != {
            key: value for key, value in parsed.items() if key != "otel"
        }:
            raise ValueError
    except (tomllib.TOMLDecodeError, ValueError):
        raise ValueError(
            "Codex profile contains malformed content or an unmanaged [otel] table; choose another profile"
        ) from None
    return remaining


def _install_codex_profile(name: str) -> Path:
    """Resolve login credentials into one managed table, preserving other settings."""
    cfg = _capture_credentials()
    if cfg is None:
        raise ValueError(_CAPTURE_LOGIN)
    url, token = cfg
    endpoint = f"{url}/v1/logs"
    path = _codex_hooks_path().with_name(f"{name}.config.toml")
    if path.is_symlink():
        raise ValueError(
            "Codex profile is a symbolic link; choose a regular profile file"
        )
    original = path.read_text(encoding="utf-8") if path.exists() else ""
    remaining = _without_codex_telemetry(original)
    prefix = remaining + ("\n" if remaining and not remaining.endswith("\n") else "")
    block = (
        f'{_CODEX_OTEL_BEGIN}\n[otel]\nenvironment = "sediment"\n'
        "exporter = { otlp-http = { endpoint = "
        + json.dumps(endpoint)
        + ', protocol = "json", headers = { "Authorization" = '
        + json.dumps(f"Bearer {token}")
        + " } } }\nlog_user_prompt = false\n"
        + f"{_CODEX_OTEL_END}\n"
    )
    tomllib.loads(prefix + block)
    _write_0600(path, prefix + block)
    return path


def _uninstall_codex_profiles() -> bool:
    """Remove verified managed telemetry, reporting profiles that need attention."""
    directory = _codex_hooks_path().parent
    try:
        profiles = sorted(
            path for path in directory.iterdir() if path.name.endswith(".config.toml")
        )
    except FileNotFoundError:
        return True
    except OSError:
        _warn(f"Codex telemetry cleanup skipped: cannot read {directory}")
        return False
    complete = True
    for path in profiles:
        try:
            if not path.is_file():
                raise ValueError
            original = path.read_text(encoding="utf-8")
            if _CODEX_OTEL_BEGIN not in original and _CODEX_OTEL_END not in original:
                continue
            if path.is_symlink():
                raise ValueError
            remaining = _without_codex_telemetry(original)
            if remaining.strip():
                _write_0600(path, remaining)
            else:
                path.unlink()
        except (OSError, UnicodeError, ValueError):
            _warn(
                f"Codex telemetry cleanup skipped {path}: "
                "malformed, unreadable, or not a regular file; inspect it manually"
            )
            complete = False
            continue
        print(f"{ui.glyph('✓', 'phosphor')}removed managed Codex telemetry from {path}")
    return complete


class _Event(BaseModel):
    fact_id: str = Field(min_length=1)
    occurred_at: AwareDatetime
    event_type: Literal[
        "inference_call",
        "developer_decision",
        "edit_observation",
        "rejected_edit",
        "retry_linkage",
    ]
    agent_harness: str | None = None


class _Commit(BaseModel):
    repo: str | None = None
    commit_sha: str
    session_commit_observation_ids: list[str] = Field(default_factory=list)


class _Session(BaseModel):
    found: StrictBool
    session_id: str | None = None
    omitted_events: StrictInt | None = None
    timeline: list[_Event] | None = None
    attributed_commits: list[_Commit] = Field(default_factory=list)


def _doctor_session_evidence(
    findings: list[Finding],
    repo: Path,
    agent: str,
    session_id: str,
    transcripts: bool,
    inference_calls: bool,
) -> None:
    """Require visible Session evidence and a stored Session-to-commit Fact for HEAD."""
    head_sha = (_git(["rev-parse", "--verify", "HEAD^{commit}"], repo) or "").lower()
    required = [("developer_decision", "Developer decision")]
    for requested, kind, check in (
        (transcripts, "edit_observation", "Edit observation"),
        (inference_calls, "inference_call", "Session Inference call"),
    ):
        if requested:
            if agent == "cursor":
                findings.append((DOCTOR_FAIL, check, "unsupported for Cursor"))
            else:
                required.append((kind, check))
    try:
        path = "/query/session/" + urllib.parse.quote(session_id, safe="")
        body = _Session.model_validate(client.get_json(path, limit=8 * 1024 * 1024))
        if not body.found:
            findings.append((DOCTOR_FAIL, "Session evidence", "Session is missing"))
            return
        if (
            body.session_id != session_id
            or body.omitted_events is None
            or body.timeline is None
        ):
            raise ValueError
        if body.omitted_events:
            findings.append(
                (DOCTOR_FAIL, "Session evidence", "incomplete; some events are omitted")
            )
            return
    except client.ClientError as exc:
        findings.append(
            (DOCTOR_FAIL, "Session evidence", f"{exc.diagnostic}; verification failed")
        )
        return
    except (ValueError, TypeError, UnicodeError):
        findings.append(
            (
                DOCTOR_FAIL,
                "Session evidence",
                "unreadable response; verification failed",
            )
        )
        return
    repo_slug = _resolve_repo_slug(repo)
    commit_observed = bool(head_sha) and any(
        entry.commit_sha.lower() == head_sha
        and bool(entry.session_commit_observation_ids)
        and (repo_slug is None or _normalize_repo_slug(entry.repo or "") == repo_slug)
        for entry in body.attributed_commits
    )
    findings.append(
        (
            DOCTOR_OK if commit_observed else DOCTOR_FAIL,
            "commit Session observation",
            "observed for HEAD"
            if commit_observed
            else "missing for HEAD in this Session",
        )
    )
    for kind, check in required:
        observed = any(
            entry.event_type == kind
            and (kind == "inference_call" or entry.agent_harness == agent)
            for entry in body.timeline
        )
        findings.append(
            (
                DOCTOR_OK if observed else DOCTOR_FAIL,
                check,
                "observed in this Session" if observed else "missing from this Session",
            )
        )


def _doctor_server(findings: list[Finding]) -> None:
    try:
        cfg = client.resolve_credentials()
    except client.ClientError:
        cfg = None
    authority = "operator"
    login = "sediment login"
    if cfg is None:
        authority = "ingest"
        login = "sediment login <url> --capture"
        try:
            cfg = _capture_credentials(verify_override=False)
        except ValueError:
            findings.append((DOCTOR_FAIL, "server", _CAPTURE_LOGIN))
            return
    if cfg is None:
        findings.append(
            (
                DOCTOR_INFO,
                "server",
                "no credential enrolled; run sediment login <url> --capture "
                "for capture or sediment login <url> for operator reads",
            )
        )
        return
    url, token = cfg
    check = f"server[{url}]"
    try:
        body = client.probe_me(url, token)
    except client.ClientError as exc:
        detail = (
            f"token rejected (401) — re-run {login}"
            if exc.status == 401
            else exc.diagnostic
        )
        findings.append((DOCTOR_FAIL, check, detail))
        return
    if body["authority"] != authority:
        findings.append(
            (
                DOCTOR_FAIL,
                check,
                f"{authority} authority required; run {login} with an {authority} token",
            )
        )
        return
    org_id = ui.printable_text(body.get("org_id"))
    detail = f"reachable, {authority} token valid (org {org_id})"
    advice = version_skew_advice(body.get("version"), _CLI_VERSION)
    if advice:
        findings.append((DOCTOR_INFO, check, f"{detail}; {advice}"))
    else:
        findings.append((DOCTOR_OK, check, detail))


def cmd_install(
    repo: str,
    agents: bool,
    transcripts: bool = False,
    env: bool = True,
    user_id: str | None = None,
    codex_profile: str | None = None,
) -> int:
    repo_path = Path(repo).resolve()
    if _git_dir(repo_path) is None:
        _error(f"{repo_path} is not a git work tree")
        return 1
    hooks_dir = _hooks_dir(repo_path)
    if hooks_dir is None:
        _error(f"could not resolve the hooks dir for {repo_path}")
        return 1
    if codex_profile is not None:
        try:
            profile = _install_codex_profile(codex_profile)
        except (OSError, UnicodeError, ValueError) as exc:
            _error(
                str(exc)
                if isinstance(exc, ValueError)
                else "Codex profile could not be written"
            )
            return 1
        print(
            f"Codex telemetry profile: wrote {profile} (0600); start codex --profile {codex_profile}"
        )
    installed = _install_repo_hooks(hooks_dir)
    ok = ui.glyph("✓", "phosphor")
    print(f"{ok}installed git hooks ({', '.join(installed) or 'none'}) in {hooks_dir}")
    if agents:
        claude_status = _install_claude_hook()
        codex_status = _install_codex_hook()
        cursor_status = _install_cursor_hooks(env=env)
        pi_status = _install_pi_extension()
        print(
            f"{ok}agent hooks: "
            f"claude-code {claude_status}, codex {codex_status}, "
            f"cursor {cursor_status}, pi extension {pi_status}"
        )
        if codex_status != "skipped":
            print(
                "Codex skips hooks until you trust them. In Codex, run /hooks "
                "and trust the Sediment hook."
            )
        # Env wiring is user-level like the agent hooks, so it rides the
        # same flag pair: --no-agents implies no env wiring.
        if env:
            try:
                detail = cmd_install_env(user_id, transcripts)
            except ValueError as exc:
                _error(str(exc))
                return 1
            except (OSError, UnicodeError, RuntimeError, ImportError):
                _error(
                    "agent environment could not be written; enrollment is incomplete"
                )
                return 1
            print(f"{ok}agent env: {detail}")
    if transcripts:
        verdict, _, detail = _doctor_capture_endpoint()
        if verdict == DOCTOR_FAIL:
            _warn(f"capture endpoint {detail}")
        if not env or not agents:
            print(
                "For hook delivery, set SEDIMENT_OTLP_ENDPOINT and SEDIMENT_INGEST_TOKEN in the agent environment. For pi Edit observations, also set SEDIMENT_PI_TRANSCRIPTS=1."
            )
        print(f"{ok}transcript hook (SessionEnd): {_install_transcript_hook()}")
        print(
            f"{ok}codex transcript hook (SessionEnd): "
            f"{_install_codex_transcript_hook()}"
        )
        print(f"{ok}snapshot hook (PreToolUse): {_install_snapshot_hook()}")
    try:
        directory = (
            _delivery_directory()
            if agents and env
            else os.environ.get("SEDIMENT_DELIVERY_DIR")
        )
    except (OSError, UnicodeError, ValueError):
        _error("delivery enrollment could not be read")
        return 1
    verdict, check, detail = _doctor_delivery(directory)
    print(f"{verdict}  {check}: {detail}")
    return 1 if verdict == DOCTOR_FAIL else 0


def cmd_uninstall(repo: str, agents: bool) -> int:
    repo_path = Path(repo).resolve()
    if _git_dir(repo_path) is not None:
        hooks_dir = _hooks_dir(repo_path)
        if hooks_dir is not None:
            for name in _LEGACY_REPO_HOOKS:
                _remove_hook_block(hooks_dir / name)
            print(f"{ui.glyph('✓', 'phosphor')}removed git hooks from {hooks_dir}")
    if agents:
        ok = ui.glyph("✓", "phosphor")
        for path in (_claude_settings_path(), _codex_hooks_path()):
            if _remove_agent_entries(path):
                print(f"{ok}removed agent hook entries from {path}")
        if _remove_cursor_entries():
            print(f"{ok}removed cursor hook entries from {_cursor_hooks_path()}")
        if _remove_pi_extension():
            print(f"{ok}removed pi extension from {_pi_settings_path()}")
        for removed in _unwire_env():
            print(f"{ok}removed {removed}")
        if not _uninstall_codex_profiles():
            return 1
    return 0


def _fleet_invocation(prefix: str, subcommand: str) -> str:
    return f'python3 "{prefix}/{HOOK_BUNDLE_FILENAME}" {subcommand} || true'


def _managed_claude_settings_path() -> Path:
    """Claude Code's managed-settings.json location (POSIX only)."""
    if sys.platform == "darwin":
        return Path("/Library/Application Support/ClaudeCode/managed-settings.json")
    return Path("/etc/claude-code/managed-settings.json")


def _claude_settings_candidates() -> list[Path]:
    """Every file a Claude Code hook entry can legitimately live in."""
    return [_managed_claude_settings_path(), _claude_settings_path()]


def _emit_fleet_bundle(out: Path, prefix: str) -> bool:
    """Write the MDM bundle into ``out``; hooks invoke ``sediment-hooks.pyz``."""
    hooks_dir = out / "git-template" / "hooks"
    ok = all(
        tuple(
            _install_hook_block(hooks_dir / name, _fleet_invocation(prefix, sub))
            for name, sub in _REPO_HOOKS
        )
    )
    build_hooks_zipapp(out / HOOK_BUNDLE_FILENAME)
    (out / "gitconfig").write_text(
        f"[init]\n\ttemplateDir = {prefix}/git-template\n",
        encoding="utf-8",
    )
    fragments = {
        "claude-managed-settings.json": _claude_hook_block(
            _fleet_invocation(prefix, "mark --tool claude-code")
        ),
        "codex-hooks.json": _codex_hook_block(
            _fleet_invocation(prefix, "mark --tool codex")
        ),
    }
    for name, block in fragments.items():
        _write_json_atomic(out / name, {"hooks": {"PostToolUse": [block]}})
    return ok


def _is_our_template_dir(template_dir: str) -> bool:
    """True when an existing init.templateDir is a sediment-managed template
    (its post-commit carries our marker block) — safe to repoint on a prefix
    migration. Anything else, including a deleted dir, is treated as foreign.
    """
    try:
        hook = Path(template_dir) / "hooks" / "post-commit"
        return HOOK_BLOCK_BEGIN in hook.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False


def _system_config(*args: str) -> bool:
    if _git(["config", "--system", *args]) is not None:
        return True
    _error("could not write the system gitconfig (re-run with privileges?)")
    return False


def cmd_install_fleet(out: str | None, apply: bool, prefix: str | None) -> int:
    """Emit the fleet bundle (default), or ``--apply`` it to this machine:
    bundle into ``prefix`` + system gitconfig keys + Claude managed settings.

    Unlike the hook subcommands this is admin-facing, so failures are loud
    (non-zero exit) — but nothing it doesn't own is ever overwritten: a
    foreign ``init.templateDir`` or a managed-settings file that doesn't
    parse is left untouched with a warning.
    """
    prefix = (prefix or "/opt/sediment").rstrip("/")
    # The prefix lands inside sh double quotes and a gitconfig value on every
    # fleet machine: relative paths silently break stamping fleet-wide (hooks
    # are best-effort), and `"`/`\`/`$`/backtick corrupt the quoting or the
    # gitconfig escape syntax. POSIX-absolute only.
    if not prefix.startswith("/") or any(c in prefix for c in '"\\$`\n'):
        _error(
            '--prefix must be an absolute POSIX path without ", \\, $, '
            "backticks, or newlines"
        )
        return 2
    out_dir = Path(prefix) if apply else Path(out or "sediment-fleet")
    try:
        ok = _emit_fleet_bundle(out_dir, prefix)
    except (OSError, RuntimeError) as exc:
        hint = " (re-run with privileges?)" if apply else ""
        _error(f"could not write the fleet bundle to {out_dir}: {exc}{hint}")
        return 1
    print(f"{ui.glyph('✓', 'phosphor')}fleet bundle written to {out_dir}")
    if not ok:
        # Don't hand out an incomplete bundle — and never wire system config
        # at a template dir whose hooks we were refused from installing into
        # (that would activate the foreign hook on every future clone).
        _error("bundle incomplete — fix the hook files warned about above and re-run")
        return 1
    if not apply:
        print(
            "distribute the bundle via MDM, or re-run with --apply on a "
            "machine to provision it directly"
        )
        return 0

    gitconfig_ok = True
    template_dir = f"{prefix}/git-template"
    existing = _git(["config", "--system", "--get", "init.templateDir"])
    if existing is not None and existing != template_dir:
        if _is_our_template_dir(existing):
            # Prefix migration: the old value is our own template — repoint.
            gitconfig_ok = _system_config("init.templateDir", template_dir)
        else:
            _warn(
                f"system init.templateDir is already set to "
                f"{existing!r}; not overwritten — merge {out_dir}/gitconfig "
                "into it manually"
            )
            gitconfig_ok = False
    elif existing is None:
        gitconfig_ok = _system_config("init.templateDir", template_dir)
    managed = _managed_claude_settings_path()
    block = _claude_hook_block(_fleet_invocation(prefix, "mark --tool claude-code"))
    try:
        status = _install_agent_entry(managed, block, "claude-code managed")
    except OSError as exc:
        _error(f"could not write {managed}: {exc} (re-run with privileges?)")
        status = "failed"
    print(
        f"system gitconfig {'applied' if gitconfig_ok else 'FAILED (see above)'}; "
        f"claude-code managed settings {status}; codex has no system-level hooks "
        f"file — distribute {out_dir}/codex-hooks.json into each user's "
        "~/.codex/hooks.json"
    )
    return 0 if gitconfig_ok and status not in ("skipped", "failed") else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sediment", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    attribution.add_hooks(sub)
    p_doctor = sub.add_parser(
        "doctor",
        help="check capture configuration or verify one captured Session",
    )
    p_doctor.add_argument(
        "repos",
        nargs="*",
        metavar="REPO",
        help="also run the per-repo checks on each REPO (default: agent and "
        "machine-level checks only)",
    )
    p_doctor.add_argument(
        "--agent",
        choices=("cursor", "codex", "pi"),
        help="verify this harness's installation and captured Session evidence",
    )
    p_doctor.add_argument(
        "--session-id", help="verify this exact Session with --agent and one REPO"
    )
    p_doctor.add_argument(
        "--transcripts",
        action="store_true",
        help="also require this harness's Edit observation and transcript opt-in",
    )
    p_doctor.add_argument(
        "--inference-calls",
        action="store_true",
        help="also require an Inference call in the selected Session",
    )

    p_install = sub.add_parser("install", help="install hooks for a repo")
    p_install.add_argument("repo", nargs="?", default=None)
    p_install.add_argument(
        "--no-agents",
        action="store_true",
        help="skip user-level hooks for Claude Code, Codex, Cursor, and pi",
    )
    p_install.add_argument(
        "--transcripts",
        action="store_true",
        help="opt in to the SessionEnd transcript extractor: ships "
        "applied edit text and observed file text to the ingest endpoint, "
        "plus the PreToolUse snapshot hook whose line hashes let it report "
        "how many lines something other than the agent changed; also enable "
        "pi Edit observations in the generated environment",
    )
    p_install.add_argument(
        "--no-env",
        action="store_true",
        help="skip writing the agent telemetry env files and let Cursor hooks "
        "inherit capture settings from their process; by default "
        "install generates them from the `sediment login` config",
    )
    p_install.add_argument(
        "--user-id",
        default=None,
        help="stamp OTEL_RESOURCE_ATTRIBUTES=user.id=<value> into the env "
        "files (per-developer attribution)",
    )
    p_install.add_argument(
        "--codex-profile",
        metavar="NAME",
        help="write a Codex telemetry profile with resolved login credentials (0600); preserve its model and unrelated settings",
    )
    p_install.add_argument(
        "--fleet",
        action="store_true",
        help="emit the machine-wide MDM bundle instead of a per-repo install",
    )
    fleet_target = p_install.add_mutually_exclusive_group()
    fleet_target.add_argument(
        "--out",
        metavar="DIR",
        default=None,
        help="fleet: emit the bundle to DIR (default: ./sediment-fleet)",
    )
    fleet_target.add_argument(
        "--apply",
        action="store_true",
        help="fleet: provision this machine directly — bundle into --prefix, "
        "system gitconfig, Claude Code managed settings (needs privileges)",
    )
    p_install.add_argument(
        "--prefix",
        default=None,
        help="fleet: absolute POSIX path where MDM installs the bundle; hooks "
        "reference the stamper there (default: /opt/sediment)",
    )

    p_uninstall = sub.add_parser("uninstall", help="remove hooks from a repo")
    p_uninstall.add_argument(
        "repo",
        nargs="?",
        default=".",
        help="repository to remove the git hooks from (default: current directory)",
    )
    p_uninstall.add_argument(
        "--agents",
        action="store_true",
        help="also remove user-level agent hooks, generated env, and managed Codex telemetry",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "doctor":
        verification = (
            args.agent is not None
            or args.session_id is not None
            or args.transcripts
            or args.inference_calls
        )
        if verification and (
            args.agent is None
            or not args.session_id
            or not args.session_id.strip()
            or any(ord(char) < 32 for char in args.session_id)
            or len(args.repos) != 1
        ):
            _error(
                "verification requires one REPO, --agent, and a nonempty --session-id"
            )
            return 2
        return cmd_doctor(
            args.repos,
            args.agent,
            args.session_id,
            args.transcripts,
            args.inference_calls,
        )
    if args.command == "install":
        # Reject flag mixes that would otherwise be silently ignored — an
        # admin who typos the mode must not get a different install with
        # exit 0.
        per_user_flags = (
            args.repo is not None
            or args.no_agents
            or args.transcripts
            or args.no_env
            or args.user_id is not None
            or args.codex_profile is not None
        )
        if args.fleet:
            if per_user_flags:
                _error(
                    "REPO, --no-agents, --transcripts, --codex-profile, and the env "
                    "flags (--no-env/--user-id) do not apply "
                    "to --fleet"
                )
                return 2
            return cmd_install_fleet(args.out, args.apply, args.prefix)
        if args.out is not None or args.apply or args.prefix is not None:
            _error("--out/--apply/--prefix require --fleet")
            return 2
        if args.codex_profile is not None and not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", args.codex_profile
        ):
            _error(
                "profile name must use 1–64 letters, digits, underscores, or hyphens and start with a letter or digit"
            )
            return 2
        return cmd_install(
            args.repo or ".",
            agents=not args.no_agents,
            transcripts=args.transcripts,
            env=not args.no_env,
            user_id=args.user_id,
            codex_profile=args.codex_profile,
        )
    if args.command == "uninstall":
        return cmd_uninstall(args.repo, agents=args.agents)
    return attribution.run_hook(args)


if __name__ == "__main__":
    sys.exit(main())
