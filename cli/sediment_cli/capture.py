# SPDX-License-Identifier: AGPL-3.0-or-later
"""Install, inspect and remove capture."""

import json
import os
import re
import shlex
import shutil
import sys
import textwrap
import tomllib
import urllib.parse
import zipfile
from collections import Counter
from collections.abc import Iterator
from contextlib import suppress
from tempfile import TemporaryDirectory
from pathlib import Path
from copy import deepcopy
from dataclasses import dataclass
from typing import Annotated, Literal, TypeGuard, TypedDict, NotRequired

import click
from pydantic import AwareDatetime, BaseModel, Field, StrictInt, TypeAdapter, ConfigDict

from . import __version__, attribution as git, client, delivery, ui, version_skew_advice
from ._commands import entrypoint, flag, operator_command
from .cli import cli

DOCTOR_FAIL, DOCTOR_INFO, DOCTOR_OK = "FAIL", "info", "ok"
type Finding = tuple[Literal["FAIL", "info", "ok"], str, str]
type Config = dict[str, object]


class _Command(TypedDict):
    command: str
    matcher: NotRequired[str]


_CURSOR_LIST = TypeAdapter(list[_Command])
_PACKAGE = Path(__file__).resolve().parent
HOOK_BUNDLE_FILENAME = "sediment-hooks.pyz"
HOOK_BLOCK_BEGIN = git.HOOK_BLOCK_BEGIN
_MODULES = ("attribution.py", "delivery.py")
_BLOCK = re.compile(rf"{HOOK_BLOCK_BEGIN}(.*?)# <<< sediment-attribution <<<\n?", re.S)
_SHELL = re.compile(
    r"^#!\s*(?:\S*/)?(?:env\s+(?:-\S+\s+)*(?:\S*/)?)?(?:ba|da|a|k|z)?sh(?:\s|$)"
)

CLAUDE_MATCHER = "Edit|MultiEdit|Write|NotebookEdit|Bash"
_SNAPSHOT_MATCHER = "Edit|Write|MultiEdit"
_MODULE = " -m sediment_cli.transcript "
_STRICT = ConfigDict(strict=True, hide_input_in_errors=True)
_OBJECT = TypeAdapter(dict[str, object], config=_STRICT)
_LIST = TypeAdapter(list[object], config=_STRICT)
_CLAUDE_DIR = "/Library/Application Support/ClaudeCode"
_MANAGED = Path(_CLAUDE_DIR if sys.platform == "darwin" else "/etc/claude-code")
_MANAGED /= "managed-settings.json"
_PI_PATHS = (_PACKAGE / "_pi", _PACKAGE.parents[1] / "shims/pi")
type Event = Literal[
    "PostToolUse", "SessionEnd", "PreToolUse", "PostSnapshot", "cursor", "pi"
]
type Edit = Literal["install", "remove"]
type Action = Edit | Literal["check"]
_EVENTS = {
    "PostToolUse": ("hook", "mark --tool "),
    "SessionEnd": ("transcript hook", "transcript --agent "),
    "PreToolUse": ("snapshot hook", "transcript snapshot --agent "),
    # A second PostToolUse hook, beside the marker.
    "PostSnapshot": ("post-edit snapshot hook", "transcript snapshot --agent "),
    "cursor": ("hooks", ""),
    "pi": ("extension", ""),
}
_LOGIN = "run sediment login <url> --capture --with-token"
_DELIVERY = "SEDIMENT_DELIVERY_DIR"
_REDACT = "SEDIMENT_DELIVERY_REDACT"
_PI = "SEDIMENT_PI_TRANSCRIPTS"
_ENDPOINT = "SEDIMENT_EVENTS_ENDPOINT"
_INGEST = "SEDIMENT_INGEST_TOKEN"
ENV_BLOCK_BEGIN = "# >>> sediment env >>>"
_ENV_BLOCK = f"""{ENV_BLOCK_BEGIN}
[ -f "$HOME/.sediment/env.sh" ] && . "$HOME/.sediment/env.sh"
# <<< sediment env <<<
"""
_PROFILES = (".zprofile", ".profile", ".bashrc")
_CODEX_OTEL_BEGIN = "# BEGIN SEDIMENT CODEX TELEMETRY"
_CODEX_OTEL_END = "# END SEDIMENT CODEX TELEMETRY"
_TABLE = re.compile(rf"^{_CODEX_OTEL_BEGIN}\n.*?^{_CODEX_OTEL_END}\n?", re.M | re.S)
_TIME = TypeAdapter(AwareDatetime)
_OWNED = re.compile(
    r'sediment-hooks\.pyz| -m sediment_cli\.transcript |(?i:^"[^"]*/sediment(?:\.exe)?" (?:cursor-hook|mark|transcript)(?:\s|$))'
)


def _warn(message: str) -> None:
    click.echo(ui.warn_line(message), err=True)


def _require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _read(path: Path, default: str = "") -> str:
    with suppress(FileNotFoundError):
        return path.read_text(encoding="utf-8")
    return default


def build_hooks_zipapp(target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    main = "from sediment_cli.attribution import main\nraise SystemExit(main())\n"
    with TemporaryDirectory(dir=target.parent) as tmp:
        path = Path(tmp) / target.name
        path.write_bytes(b"#!/usr/bin/env python3\n")
        with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as app:
            app.writestr("__main__.py", main)
            app.writestr("sediment_cli/__init__.py", f"__version__ = {__version__!r}\n")
            for name in _MODULES:
                app.write(_PACKAGE / name, f"sediment_cli/{name}")
        path.chmod(0o755)
        path.replace(target)
    return target


def _script_invocation(command: str, prefix: str | None = None) -> str:
    if prefix:
        return f'python3 "{prefix}/{HOOK_BUNDLE_FILENAME}" {command} || true'
    invoked = Path(sys.argv[0]).absolute()
    candidates = (Path(p) / "sediment" for p in os.get_exec_path())
    paths = (p for p in (invoked, *candidates) if p.name == "sediment" and p.is_file())
    for exe in (p for p in paths if os.access(p, os.X_OK)):
        folder = exe.resolve().parent
        owners = (p for p in (folder.parent, folder) if (p / "pyvenv.cfg").is_file())
        if exe == invoked or next(owners, None) in (None, Path(sys.prefix).resolve()):
            return f'"{exe.absolute()}" {command} || true'
    if command.startswith("transcript "):
        root = shlex.quote(str(_PACKAGE.parent))
        args = command.removeprefix("transcript ")
        return f"PYTHONPATH={root} {shlex.quote(sys.executable)} -P -S -m sediment_cli.transcript {args} || true"
    bundle = Path.home() / ".sediment" / HOOK_BUNDLE_FILENAME
    if command == "stamp":
        build_hooks_zipapp(bundle)
    return f'"{sys.executable}" "{bundle}" {command} || true'


def _install_hook_block(path: Path, command: str) -> bool:
    text = None
    with suppress(OSError, UnicodeError):
        text = _read(path, "#!/bin/sh\n")
    if text is None or (text.startswith("#!") and not _SHELL.match(text)):
        _warn(f"{path} is not an sh script; install manually")
        return False
    block = f"""{HOOK_BLOCK_BEGIN}
(
    __sediment_status=$?
    {command}
    exit "$__sediment_status"
) && :
# <<< sediment-attribution <<<
"""
    result, n = _BLOCK.subn(lambda _: block, text)
    path.parent.mkdir(parents=True, exist_ok=True)
    separator = "\n" if text and not text.endswith("\n") else ""
    path.write_text(result if n else text + separator + block, encoding="utf-8")
    path.chmod(path.stat().st_mode | 0o755)
    return True


def _remove_hook_block(path: Path, pattern: re.Pattern[str] = _BLOCK) -> bool:
    text = ""
    with suppress(OSError, UnicodeError):
        text = _read(path)
    rest, n = pattern.subn("", text)
    if n:
        path.write_text(rest, encoding="utf-8")
    return bool(n)


def _referenced_script(block: str) -> Path | None:
    match = re.findall(r'"([^"]*(?:sediment-hooks\.pyz|/sediment(?:\.exe)?))"', block)
    return next(map(Path, match), None)


def _doctor_hooks(name: str, hooks: Path | None, fleet: bool = False) -> Finding:
    body = ""
    with suppress(OSError, UnicodeError):
        if hooks and (match := _BLOCK.search(_read(hooks / "post-commit"))):
            body = match[1]
    script = _referenced_script(body)
    if fleet and not hooks:
        return "info", name, "init.templateDir unset"
    if not script or "stamp" not in body:
        return "FAIL", name, "post-commit missing or not sediment's; run install"
    if not script.exists():
        return "FAIL", name, f"{script} does not exist — run install"
    if fleet:
        try:
            with zipfile.ZipFile(script) as z:
                sources = {n: z.read(f"sediment_cli/{n}") for n in _MODULES}
            if sources != {n: (_PACKAGE / n).read_bytes() for n in _MODULES}:
                return "info", name, f"{script} differs from the running package"
        except (OSError, KeyError, zipfile.BadZipFile):
            return "info", name, f"could not read {script} to compare revisions"
    return "ok", name, f"post-commit invokes {script}"


def _codex() -> Path:
    return Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")


def _write_json_atomic(path: Path, data: Config) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as tmp:
        new = Path(tmp) / path.name
        new.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        new.replace(path)


def _check_script(command: str) -> bool:
    script = _referenced_script(command)
    _require(not script or script.exists(), f"{script} does not exist")
    if _MODULE in command:
        words = shlex.split(command)
        flags = ["-P", "-S", "-m", "sediment_cli.transcript"]
        valid = words[2:6] == flags and words[0].startswith("PYTHONPATH=")
        _require(valid, "invalid transcript command")
        package = Path(words[0].removeprefix("PYTHONPATH=")) / "sediment_cli"
        exe = Path(words[1])
        files = ("__init__.py", "transcript.py", "delivery.py")
        runtime = exe.is_absolute() and exe.is_file() and os.access(exe, os.X_OK)
        source = package.is_absolute() and all((package / n).is_file() for n in files)
        _require(runtime and source, "unavailable source; run install --transcripts")
    return True


def _is_our_hook(h: object) -> TypeGuard[_Command]:
    cmd = isinstance(h, dict) and h.get("command")
    return isinstance(cmd, str) and bool(_OWNED.search(cmd.replace("\\", "/")))


def _marks(command: str) -> bool:
    return "mark --tool " in command


@dataclass
class Agent:
    name: Literal["claude-code", "codex", "cursor", "pi"]
    path: Path
    event: Event = "PostToolUse"
    matcher: str = ""
    managed: tuple[Path, ...] = ()
    prefix: str = ""
    endpoint: Finding | None = None

    @property
    def label(self) -> str:
        return f"{self.name} {_EVENTS[self.event][0]}"

    @property
    def hook(self) -> str:
        """The settings key that holds this entry."""
        return "PostToolUse" if self.event == "PostSnapshot" else self.event

    def apply(self, data: Config, action: Action, env: bool = True) -> bool:
        if self.name == "pi":
            shim = next((str(p) for p in _PI_PATHS if (p / "index.ts").is_file()), None)
            _require(shim, "extension missing; reinstall sediment-cli")
            items = _LIST.validate_python(data.get("extensions", []))
            if action == "install" and shim not in items:
                data["extensions"] = [*items, shim]
            elif action == "remove" and shim in items:
                data["extensions"] = [i for i in items if i != shim]
            return shim in items
        hooks = data["hooks"] = _OBJECT.validate_python(data.get("hooks", {}))
        if self.name == "cursor":
            version = data.setdefault("version", 1)
            _require(type(version) is int and version == 1, "invalid Cursor version")
            return self.cursor(hooks, action, env)
        if action == "remove":
            for blocks in (v for v in hooks.values() if isinstance(v, list)):
                blocks[:] = filter(_keep, blocks)
            return bool(hooks)
        blocks = _LIST.validate_python(hooks.get(self.hook, []))
        groups = (b.get("hooks") for b in blocks if isinstance(b, dict))
        owned = [h for g in groups if isinstance(g, list) for h in g if _is_our_hook(h)]
        args = _EVENTS[self.event][1] + self.name
        # The marker and the snapshot share PostToolUse. Neither replaces the other.
        ours = [h for h in owned if _marks(h["command"]) == _marks(args)]
        if action == "check":
            cmds = (h["command"] for h in ours)
            target = " " + args
            valid = (c for c in cmds if target in c.replace(_MODULE, " transcript "))
            return any(map(_check_script, valid))
        command = _script_invocation(args, self.prefix)
        if not ours:
            entry = dict(type="command", command=command)
            match = {"matcher": self.matcher} if self.matcher else {}
            hooks[self.hook] = [*blocks, {**match, "hooks": [entry]}]
        for h in ours:
            h["command"] = command
        return bool(ours)

    def check(self, selected: bool = False, transcripts: bool = False) -> Finding:
        label = self.label
        paths = (*self.managed, self.path)
        opt_in = ("PreToolUse", "PostSnapshot", "SessionEnd")
        optional = self.event in opt_in and not transcripts
        try:
            if not any(p.parent.exists() for p in paths):
                _require(optional or not selected, "not detected")
                return "info", label, "not detected"
            matches = (p for p in paths if self.apply(_config(p), "check", selected))
            if path := next(matches, None):
                return "ok", label, f"present in {path}"
            args = _EVENTS[self.event][1] + self.name
            _require(optional, f"missing {args} in {self.path}")
            return "info", label, "opt in with --transcripts"
        except ValueError as exc:
            return "FAIL", label, f"{exc}; run install"

    def edit(self, action: Edit = "install", env: bool = True) -> str:
        path = self.path
        create = self.prefix or (self.managed and self.event != "PostToolUse")
        try:
            _require(create or path.parent.exists(), "skipped (not detected)")
            data = _config(path)
            original = deepcopy(data)
            found = self.apply(data, action, env)
            if original == data or (action == "remove" and not found):
                return "unchanged"
            _write_json_atomic(path, data)
            return {"remove": "removed"}.get(action, "updated" if found else "added")
        except (ValueError, OSError) as exc:
            reason = type(exc).__name__ if isinstance(exc, OSError) else str(exc)
            failures = {"remove": f"{self.name} hook entries NOT removed"}
            failure = failures.get(action, f"{self.label} NOT installed")
            _warn(f"{path} {reason}; {failure}")
            return "skipped"

    def cursor(self, hooks: Config, action: Action, env: bool) -> bool:
        plain = _script_invocation("cursor-hook")
        path = shlex.quote(str(git.ENV_FILE.expanduser()))
        managed = _script_invocation(f"cursor-hook --env-file {path}")
        cmd = managed if env else plain
        found = False
        for key, matcher in git._CURSOR_HOOKS.items():
            try:
                items = _LIST.validate_python(hooks.get(key, []))
                _CURSOR_LIST.validate_python(items, strict=True)
            except ValueError:
                raise ValueError(f"invalid {key} entry") from None
            owned = filter(_is_our_hook, items)
            ours = [h for h in owned if "cursor-hook" in h["command"]]
            found |= bool(ours)
            match = {"matcher": matcher} if matcher else {}
            if action == "check":
                _require(len(ours) == 1, f"{key} has {len(ours)} Sediment entries")
                actual = ours[0]["command"]
                _check_script(actual)
                _require(actual in (plain, managed), f"{key} has a stale command")
                expected = dict(command=actual, **match)
                _require(ours[0] == expected, f"stale {key} matcher")
                if key == "postToolUse":
                    self.endpoint = _doctor_capture_endpoint(actual == managed, env)
                    status, _, detail = self.endpoint
                    _require(env or status != "FAIL", detail)
            else:
                desired = [] if action == "remove" else [dict(command=cmd, **match)]
                if ours != desired:
                    hooks[key] = [h for h in items if h not in ours] + desired
        return found


def _config(path: Path) -> Config:
    with suppress(OSError, ValueError):
        return _OBJECT.validate_python(json.loads(_read(path, "{}")))
    raise ValueError(f"{path} is not valid JSON")


def _keep(block: object) -> bool:
    if isinstance(block, dict) and isinstance(g := block.get("hooks"), list) and g:
        g[:] = [h for h in g if not _is_our_hook(h)]
        return bool(g)
    return True


def _agents() -> tuple[Agent, ...]:
    home = Path.home()
    managed = (_MANAGED,)
    claude = home / ".claude/settings.json"
    codex = _codex() / "hooks.json"
    return (
        Agent("claude-code", claude, matcher=CLAUDE_MATCHER, managed=managed),
        Agent("codex", codex),
        Agent("cursor", home / ".cursor/hooks.json", "cursor"),
        Agent("pi", home / ".pi/agent/settings.json", "pi"),
        Agent("claude-code", claude, "SessionEnd", managed=managed),
        Agent("codex", codex, "SessionEnd"),
        Agent("claude-code", claude, "PreToolUse", _SNAPSHOT_MATCHER, managed),
        Agent("claude-code", claude, "PostSnapshot", _SNAPSHOT_MATCHER, managed),
    )


class _Enrollment(BaseModel):
    capture_client_id: str = Field(min_length=1)
    capture_authority: Literal["ingest:client"]
    capture_token: str = Field(pattern=r"^[^\x00-\x1f\x7f]+$")
    token: object = None


def _capture_credentials(verify: bool = True) -> tuple[str, str] | None:
    server = None
    with suppress(client.ClientError):
        server = client.current_server()
    url, entry = server or ("", None)
    if url and (override := os.getenv(_INGEST)):
        error = "capture override requires verified ingest:client authority"
        with suppress(client.ClientError):
            role = verify and client.probe_me(url, override)["authority"]
            _require(not verify or role == "ingest:client", error)
            return url, override
        raise ValueError(error)
    if entry is None:
        return None
    with suppress(ValueError):
        proof = _Enrollment.model_validate(entry)
        _require(proof.capture_token != proof.token, _LOGIN)
        return url, proof.capture_token
    raise ValueError(_LOGIN)


def _env_files() -> dict[Path, str]:
    fish = Path.home() / ".config/fish/conf.d/sediment.fish"
    return {git.ENV_FILE.expanduser(): "export {}={}\n", fish: "set -gx {} {}\n"}


def cmd_install_env(user_id: str | None, transcripts: bool = False) -> str:
    saved: dict[str, str] = {}
    with suppress(FileNotFoundError):
        keys = (_DELIVERY, _REDACT, _PI)
        saved = git._read_env_file(git.ENV_FILE.expanduser(), keys)
    directory = os.getenv(_DELIVERY, saved.get(_DELIVERY, "")).strip()
    _require(not re.search(r"[\0\r\n]", directory), "delivery enrollment is invalid")
    if not (cfg := _capture_credentials()):
        print(f"agent env skipped (capture credential is absent; {_LOGIN})")
        return directory
    url, token = cfg
    env = dict(
        CLAUDE_CODE_ENABLE_TELEMETRY="1",
        OTEL_LOGS_EXPORTER="otlp",
        OTEL_EXPORTER_OTLP_PROTOCOL="http/json",
        OTEL_EXPORTER_OTLP_ENDPOINT=url,
        OTEL_EXPORTER_OTLP_HEADERS=f"Authorization=Bearer {token}",
        OTEL_LOG_TOOL_DETAILS="1",
        SEDIMENT_INGEST_TOKEN=token,
        OTEL_RESOURCE_ATTRIBUTES=user_id and f"user.id={user_id}",
        SEDIMENT_PI_TRANSCRIPTS="1" if transcripts or saved.get(_PI) == "1" else None,
        SEDIMENT_DELIVERY_DIR=directory,
        SEDIMENT_DELIVERY_REDACT=os.getenv(_REDACT, saved.get(_REDACT, "")),
    )
    try:
        delivery.configured_destination("events", {_ENDPOINT: url})
        env[_ENDPOINT] = url
    except ValueError:
        _warn("capture endpoint rejected — use HTTPS or literal loopback HTTP")

    for path, fmt in _env_files().items():
        content = "".join(fmt.format(k, shlex.quote(v)) for k, v in env.items() if v)
        client.write_private_config(path, "# Written by sediment install\n" + content)
    home = Path.home()
    profiles = [n for n in _PROFILES if (home / n).exists()] or _PROFILES[:2]
    for name in profiles:
        text = _read(home / name)
        if ENV_BLOCK_BEGIN not in text:
            (home / name).write_text(text + "\n" + _ENV_BLOCK, encoding="utf-8")
    print(f"Updated {', '.join(profiles)}. Please restart running agent sessions.")
    ui.note(
        "Private capture settings written to ~/.sediment/env.sh and ~/.config/fish/conf.d/sediment.fish."
    )
    return directory


def _profile(path: Path, block: str = "") -> None:
    _require(not block or not path.is_symlink(), "Codex profile is a symbolic link")
    text = _read(path)
    begin, end = text.count(_CODEX_OTEL_BEGIN), text.count(_CODEX_OTEL_END)
    if not (block or begin or end):
        return
    _require(not path.is_symlink(), "Codex profile is a symbolic link")
    rest, n = _TABLE.subn("", text)
    parsed = tomllib.loads(text)
    _require(begin == end == n == int("otel" in parsed), "unmanaged Codex telemetry")
    parsed.pop("otel", None)
    _require(tomllib.loads(rest) == parsed, "cannot safely remove Codex telemetry")
    result = rest + ("\n" if block and rest and not rest.endswith("\n") else "") + block
    tomllib.loads(result)
    if result.strip():
        client.write_private_config(path, result)
    else:
        path.unlink()
    if not block:
        print(f"removed managed Codex telemetry from {path}")


def _install_codex_profile(name: str) -> Path:
    url, token = _capture_credentials() or ("", "")
    _require(token, _LOGIN)
    path = _codex() / f"{name}.config.toml"
    block = f"""{_CODEX_OTEL_BEGIN}
[otel]
environment = "sediment"
exporter = {{ otlp-http = {{ endpoint = {json.dumps(url + "/v1/logs")}, protocol = "json", headers = {{ "Authorization" = {json.dumps("Bearer " + token)} }} }} }}
log_user_prompt = false
{_CODEX_OTEL_END}
"""
    _profile(path, block)
    return path


def _uninstall_codex_profiles() -> bool:
    directory = _codex()
    if directory.exists() and not os.access(directory, os.R_OK | os.X_OK):
        _warn(f"Codex telemetry cleanup skipped: cannot read {directory}")
        return False
    complete = True
    for path in sorted(directory.glob("*.config.toml")):
        try:
            _require(path.is_file(), "not a file")
            _profile(path)
        except (OSError, ValueError):
            _warn(f"Codex telemetry cleanup skipped {path}; inspect manually")
            complete = False
    return complete


def _doctor_log() -> Finding:
    counts: Counter[str] = Counter()
    repos: dict[str, None] = {}
    stamps = []
    with suppress(OSError, UnicodeError):
        for line in _read(git._log_path()).splitlines():
            with suppress(ValueError):
                entry = _OBJECT.validate_json(line)
                event = entry.get("event")
                if not isinstance(event, str) or not git._MISSES.fullmatch(event):
                    continue
                counts[event] += 1
                repo = entry.get("git_dir")
                if event == "unhooked-repo" and isinstance(repo, str):
                    repos[repo] = None
                stamps.append(_TIME.validate_python(entry.get("at")))
    summary = ", ".join(f"{n} {e}" for e, n in sorted(counts.items()))
    if stamps:
        summary += f" (most recent {max(stamps).isoformat(timespec='seconds')})"
    if repos:
        summary += f"; unhooked: {', '.join(repos)} — run install"
    return "info", "attribution log", summary or "no misses recorded"


def _doctor_repository(path: Path) -> Finding:
    """Check the same inputs as stamp without logging the origin or credentials."""
    name = f"repository[{path}]"
    try:
        if git._resolve_repo_slug(path):
            _, identity = git._stamp_settings(path)
            # Deferred: core imports the database driver.
            from sediment_core import ForgeProvider

            if (provider := identity["repository_provider"]) not in ForgeProvider:
                supported = ", ".join(ForgeProvider)
                detail = f"provider {provider} is unsupported. Use {supported}."
                return "info", name, detail
            return "ok", name, "name and identity configured for commit observations"
    except git._Miss:
        return (
            "info",
            name,
            (
                "Commit observations need sediment.repositoryProvider, "
                "sediment.repositoryHost and sediment.repositoryId. Check the Git config."
            ),
        )
    except ValueError:
        pass
    return (
        "info",
        name,
        "Commit observations need a recognizable origin or sediment.repo set to owner/repo.",
    )


def _doctor_markers(label: str, git_dir: Path) -> Finding:
    n = len(git._read_markers(git_dir / git.MARKER_FILENAME))
    name = f"markers[{label}]"
    if n:
        return "info", name, f"{n} pending generation(s) — check delivery status"
    return "ok", name, "no unconsumed markers"


class _Event(BaseModel):
    fact_id: str = Field(min_length=1)
    # The server omits it when the source documents no event time.
    occurred_at: AwareDatetime | None = None
    event_type: str = Field(min_length=1)
    agent_harness: str | None = None


class _Commit(BaseModel):
    repo: str | None = None
    commit_sha: str
    session_commit_observation_ids: list[str] = Field(default_factory=list)


class _Missing(BaseModel):
    found: Literal[False]


class _Session(BaseModel):
    found: Literal[True]
    session_id: str
    omitted_events: StrictInt = Field(le=0, ge=0)
    timeline: list[_Event]
    attributed_commits: list[_Commit] = Field(default_factory=list)


_SESSION = TypeAdapter(Annotated[_Session | _Missing, Field(discriminator="found")])


def _test(name: str, passed: bool, success: str, failure: str) -> Finding:
    return ("ok", name, success) if passed else ("FAIL", name, failure)


def _doctor_session_evidence(
    repo: Path, agent: str, session_id: str, transcripts: bool, inference_calls: bool
) -> Iterator[Finding]:
    options = {
        "edit_observation": (transcripts, "Edit observation"),
        "inference_call": (inference_calls, "Session Inference call"),
    }
    extra = {k: v for k, (on, v) in options.items() if on}
    if agent == "cursor":
        yield from (("FAIL", v, "unsupported for Cursor") for v in extra.values())
        extra.clear()
    needed = {"developer_decision": "Developer decision", **extra}
    name = "Session evidence"
    try:
        path = "/query/session/" + urllib.parse.quote(session_id, safe="")
        raw = client.get_json(path, limit=8 * 1024 * 1024)
        _require(isinstance(raw, dict) and type(raw.get("found")) is bool, "bad tag")
        body = _SESSION.validate_python(raw)
        if not body.found:
            yield (
                "FAIL",
                name,
                "Session is missing. Check the Session ID, server and delivery status.",
            )
            return
        _require(body.session_id == session_id, "wrong session")
    except (client.ClientError, TypeError, ValueError) as exc:
        detail = getattr(exc, "diagnostic", "unreadable or incomplete")
        if isinstance(exc, client.ClientError) and exc.status in (401, 403):
            detail += ". Ask an operator to verify the Session."
        yield "FAIL", name, detail
        return
    head = (git._git(["rev-parse", "--verify", "HEAD^{commit}"], repo) or "").lower()
    slug = git._resolve_repo_slug(repo)
    observed = bool(head) and any(
        c.commit_sha.lower() == head
        and c.session_commit_observation_ids
        and (not slug or git._normalize_repo_slug(c.repo or "") == slug)
        for c in body.attributed_commits
    )
    name = "commit Session observation"
    yield _test(name, observed, "observed for HEAD", "missing for HEAD in this Session")
    events = {
        e.event_type
        for e in body.timeline
        if e.event_type == "inference_call" or e.agent_harness == agent
    }
    yield from (_test(v, k in events, "observed", "missing") for k, v in needed.items())


def _doctor_server() -> Finding:
    try:
        url, token = client.resolve_credentials()
        role, login = "operator", "sediment login"
    except client.ClientError:
        role, login = "ingest:client", _LOGIN
        try:
            cfg = _capture_credentials(verify=False)
        except ValueError:
            return "FAIL", "server", login
        if not cfg:
            return "info", "server", f"No credentials. {login} or sediment login <url>"
        url, token = cfg
    name = f"server[{url}]"
    try:
        body = client.probe_me(url, token)
    except client.ClientError as exc:
        rejected = f"token rejected (401) — {login}"
        return "FAIL", name, rejected if exc.status == 401 else exc.diagnostic
    if body["authority"] != role:
        return "FAIL", name, f"{role} authority required; {login}"
    org = ui.printable_text(body["org_id"])
    detail = f"reachable, {role} token valid (org {org})"
    if advice := version_skew_advice(body.get("version"), __version__):
        return "info", name, f"{detail}; {advice}"
    return "ok", name, detail


def _doctor_delivery(directory: str | None) -> Finding:
    directory = (directory or "").strip()
    if not directory:
        return "info", "delivery", "best_effort; buffering is disabled"
    try:
        state = delivery.status(directory)
    except (OSError, ValueError, RuntimeError):
        return "FAIL", "delivery", "private storage is unsafe or unreadable"
    try:
        worker = state.get("worker_running")
        compatible = state.get("format_version") == delivery.FORMAT_VERSION
        _require(compatible and type(worker) is bool, "incompatible worker")
        _require(Path(directory).is_dir(), "start a supervised delivery worker")
        writable = os.access(directory, os.R_OK | os.W_OK | os.X_OK)
        _require(writable, "storage is not writable")
        blocked = state.get("blocked")
        if blocked:
            status = "info" if worker else "FAIL"
            state_label = "worker running" if worker else "worker is not running"
            return (
                status,
                "delivery",
                f"{blocked} blocked, {state_label}. Check sediment delivery status and fix the sender before retrying.",
            )
        _require(
            worker, "worker is not running; supervise sediment delivery replay --watch"
        )
        return (
            "ok",
            "delivery",
            f"buffered; private writable storage, worker running, {state.get('pending')} pending",
        )
    except ValueError as exc:
        return "FAIL", "delivery", str(exc)


def _doctor_capture_endpoint(managed: bool = False, required: bool = False) -> Finding:
    name = "capture endpoint"
    problem = f"invalid Cursor environment; {_LOGIN}, then install"
    try:
        env = git._read_env_file(git.ENV_FILE.expanduser()) if managed else os.environ
        if not env.get(_ENDPOINT):
            status = "FAIL" if required or managed else "info"
            return status, name, f"{_ENDPOINT} is unset; hook delivery is disabled"
        problem = "rejected; use HTTPS or loopback HTTP (origin or /v1/events)"
        delivery.configured_destination("events", env)
        problem = f"Cursor environment lacks {_INGEST}; run sediment install"
        _require(not managed or env.get(_INGEST), problem)
    except (OSError, ValueError):
        return "FAIL", name, problem
    return "ok", name, f"{_ENDPOINT} is accepted"


def _finding(
    status: str, check: str, detail: str, plain: str, section: str = ""
) -> str:
    if not ui.on():
        return plain
    marks = {
        DOCTOR_OK: ("✓", "phosphor"),
        DOCTOR_FAIL: ("✗", "iron-oxide"),
        DOCTOR_INFO: ("·", "dim"),
    }
    name, _, context = ui.printable_text(check).partition("[")
    label = (name[:1].upper() + name[1:]).replace("Claude-code", "Claude Code")
    if section == "Delivery":
        label = "Mode"
    width = shutil.get_terminal_size().columns
    column = 30 if width >= 72 else 0
    indent = " " * (column + 4)
    gap = " " * (column - len(label)) if column > len(label) else "\n" + indent
    hint = ""
    if detail.endswith("; run install") and name.partition(" ")[2] in (
        "hook",
        "hooks",
        "extension",
    ):
        detail = detail.removesuffix("; run install")
        hint = "\n" + indent + ui.next_step("sediment install")
    if name == "delivery" and detail.endswith(
        "; supervise sediment delivery replay --watch"
    ):
        detail = "Worker is not running. Supervise this command."
        hint = "\n" + indent + ui.next_step("sediment delivery replay --watch")
    # Keep identifiers and the version-pinned upgrade command copyable.
    body = " ".join(ui.path(word) for word in ui.printable_text(detail).split(" "))
    if name != "server" and "sediment " not in body:
        body = textwrap.fill(
            body,
            width=max(5, width),
            initial_indent=indent,
            subsequent_indent=indent,
            break_long_words=False,
            break_on_hyphens=False,
        ).removeprefix(indent)
    if context:
        location = ui.path(context[:-1])
        body = f"{ui.style(location, 'dim')}\n{indent}{body}"
    title = f"\n  {ui.heading(section)}\n" if section else ""
    mark = ui.glyph(*marks[status]) or f"{status} "
    return f"{title}  {mark}{label}{gap}{body}{hint}"


@operator_command(
    "doctor",
    help="Check this machine and any listed Git repositories. Setup checks do not prove that Facts arrived.\n\nTo verify stored evidence, an operator supplies one repository, --agent and --session-id while the commit is HEAD.",
    epilog="sediment doctor .\nsediment doctor . --agent codex --session-id ID",
)
@click.argument("repos", nargs=-1, metavar="[REPO]...")
@click.option(
    "--agent",
    type=click.Choice(("claude-code", "codex", "cursor", "pi")),
    help="Agent that captured the Session.",
)
@click.option("--session-id", help="Session to verify with --agent and one REPO.")
@flag("--transcripts", help="Require Edit observations and transcript opt-in.")
@flag("--inference-calls", help="Require a captured Inference call.")
def doctor(
    repos: tuple[str, ...],
    agent: Literal["claude-code", "codex", "cursor", "pi"] | None,
    session_id: str | None,
    transcripts: bool,
    inference_calls: bool,
) -> int:
    verify = agent or session_id is not None or transcripts or inference_calls
    sid = session_id or ""
    valid = sid.strip() and not re.search(r"[\x00-\x1f]", sid)
    if verify and not (agent and valid and len(repos) == 1):
        return ui.fail(
            "provide one REPO, --agent and --session-id. See sediment doctor --help.",
            code=2,
        )
    selected = [a for a in _agents() if not agent or a.name == agent]
    checks = [a.check(bool(agent), transcripts) for a in selected]
    if agent == "pi" and transcripts:
        enabled = os.getenv(_PI) == "1"
        checks.append(_test("pi transcript opt-in", enabled, "enabled", f"set {_PI}=1"))
    template = git._git(["config", "--get", "init.templateDir"])
    hooks = Path(template) / "hooks" if template else None
    checks.extend((_doctor_hooks("fleet template", hooks, True), _doctor_log()))
    sections = {0: "Capture", len(checks): "Connection"}
    if not agent:
        checks.append(_doctor_server())
    required = agent in ("cursor", "pi") or transcripts
    cursor = agent == "cursor" and selected[0].endpoint
    checks.append(cursor or _doctor_capture_endpoint(required=required))
    sections[len(checks)] = "Delivery"
    checks.append(_doctor_delivery(os.getenv(_DELIVERY)))
    sections[len(checks)] = "Repositories"
    for repo in repos:
        path = Path(repo).resolve()
        if not (directory := git._git_dir(path)):
            checks.append(("FAIL", f"repo[{path}]", "not a git work tree"))
            continue
        checks.append(_doctor_hooks(f"hooks[{path}]", git._hooks_dir(path)))
        checks.append(_doctor_repository(path))
        checks.append(_doctor_markers(str(path), directory))
        if agent and session_id:
            args = (path, agent, session_id, transcripts, inference_calls)
            checks.extend(_doctor_session_evidence(*args))
    for i, (status, check, detail) in enumerate(checks):
        plain = f"{status:<4}  " + ui.printable_text(f"{check}: {detail}")
        click.echo(_finding(status, check, detail, plain, sections.get(i, "")))
    failures = sum(s == "FAIL" for s, _, _ in checks)
    if failures:
        summary = (
            f"  Failed checks  {failures}"
            if ui.on(sys.stderr)
            else f"{failures} check(s) failed."
        )
        click.echo(f"\n{summary}", err=True)
    elif verify:
        ui.note("Verified the requested Session evidence for HEAD.")
    else:
        ui.note(
            "Setup checks finished. Ask an operator to verify stored Session evidence."
        )
    return int(bool(failures))


@operator_command(
    "uninstall",
    help="Remove Sediment Git hooks from REPO (default current directory). --agents also changes user settings across repositories. Stored Facts and login credentials remain.",
    epilog="sediment uninstall .",
)
@click.argument("repo", required=False, default=".")
@flag("--agents", help="Remove agent hooks, environment files and Codex telemetry.")
def uninstall(repo: str, agents: bool) -> int:
    path = Path(repo).resolve()
    if git._git_dir(path) and (hooks := git._hooks_dir(path)):
        if _remove_hook_block(hooks / "post-commit"):
            print(ui.success(f"removed git hooks from {ui.path(hooks)}"))
        else:
            print("No Sediment Git hooks to remove.")
    else:
        print("No repository hooks removed. Check the Git work tree and hooks path.")
    if not agents:
        ui.note(
            "User-wide agent settings are unchanged. See sediment uninstall --help."
        )
        return 0
    for spec in (a for a in _agents()[:4] if a.path.exists()):
        print(f"{spec.label} {spec.edit('remove')}")
    for path in _env_files():
        with suppress(OSError):
            path.unlink()
            print(ui.success(f"removed {ui.path(path)}"))
    pattern = re.compile(r"\n?# >>> sediment env >>>.*?# <<< sediment env <<<\n?", re.S)
    profiles = (Path.home() / n for n in _PROFILES)
    for path in (p for p in profiles if _remove_hook_block(p, pattern)):
        print(ui.success(f"removed env block from {ui.path(path)}"))
    return int(not _uninstall_codex_profiles())


def _fleet(out: str | None, apply: bool, prefix: str) -> int:
    if not prefix.startswith("/") or re.search(r'["\\$`\n]', prefix):
        return ui.fail("--prefix must be a shell-safe absolute POSIX path", code=2)
    dest = Path(prefix if apply else out or "sediment-fleet")
    template = f"{prefix}/git-template"
    hook = dest / "git-template/hooks/post-commit"
    installed = _install_hook_block(hook, _script_invocation("stamp", prefix))
    _require(installed, "bundle incomplete — fix the hook and re-run")
    build_hooks_zipapp(dest / HOOK_BUNDLE_FILENAME)
    config_text = f"[init]\n\ttemplateDir = {template}\n"
    (dest / "gitconfig").write_text(config_text, encoding="utf-8")
    files = ("claude-managed-settings.json", "codex-hooks.json")
    claude, codex = _agents()[:2]
    claude.path = _MANAGED
    for spec, file in zip((claude, codex), files, strict=True):
        spec.prefix = prefix
        data: Config = {}
        spec.apply(data, "install")
        _write_json_atomic(dest / file, data)
    print(ui.success(f"fleet bundle written to {ui.path(dest)}"))
    if not apply:
        print("distribute via MDM or re-run with --apply")
        return 0
    config = ["config", "--system"]
    existing = git._git([*config, "--get", "init.templateDir"])
    owned = existing is None or git._post_commit_installed(Path(existing) / "hooks")
    update = [*config, "init.templateDir", template]
    ok = existing == template or (owned and git._git(update) is not None)
    if not ok:
        _warn(f"init.templateDir not overwritten; merge {dest}/gitconfig manually")
    status = claude.edit()
    print(
        f"system gitconfig {'applied' if ok else 'FAILED'}; claude-code managed settings {status}; distribute {dest}/codex-hooks.json to each user's ~/.codex/hooks.json"
    )
    return int(not ok or status == "skipped")


def _enroll(agents: bool, env: bool, user: str | None, transcripts: bool) -> str | None:
    specs = _agents()
    managed = agents and env
    for spec in specs[:4] if agents else ():
        result = spec.edit(env=managed)
        status = "info" if result.startswith("skipped") else "ok"
        print(_finding(status, spec.label, result, f"{spec.label} {result}"))
        if spec.name == "codex" and result != "skipped":
            print("In Codex, run /hooks and trust the Sediment hook.")
    directory = cmd_install_env(user, transcripts) if managed else os.getenv(_DELIVERY)
    if transcripts:
        status, name, detail = _doctor_capture_endpoint()
        if status == "FAIL":
            _warn(f"{name} {detail}")
        if not managed:
            print(f"Set {_ENDPOINT} and {_INGEST}. For pi, set {_PI}=1.")
        for spec in specs[4:]:
            print(f"{spec.label} ({spec.hook}): {spec.edit()}")
    return directory


cursor_hook = operator_command("cursor-hook", hidden=True)(
    click.option("--env-file")(git.cmd_cursor_hook)
)
mark = operator_command("mark", hidden=True)(
    click.option("--tool", required=True, type=click.Choice(git._MARK_TOOLS))(
        git.cmd_mark
    )
)
stamp = operator_command(
    "stamp",
    epilog="sediment stamp",
    help="Send session_commit_observation for pending Session markers only while HEAD is the original commit. This hook always exits 0. Check stderr and ~/.sediment/attribution.log for failures.",
)(git.cmd_stamp)


@operator_command(
    "install",
    help="Install a Git hook in REPO (default current directory). By default, also update detected agents, private environment files and shell profiles across repositories.\n\nUse login --capture for team enrollment. Configure the repository provider, host and ID before committing. Telemetry can include tool arguments and patch text even without --transcripts.",
    epilog="sediment install .\nsediment doctor .",
)
@click.argument("repo", required=False)
@flag(
    "--no-agents",
    help="Skip standard setup for Claude Code, Codex, Cursor, and pi. Explicit transcript and Codex profile options still apply.",
)
@flag(
    "--transcripts",
    help="Opt in to edits, observed file text and supported rejected edits.",
)
@flag("--no-env", help="Skip environment files. Cursor inherits its settings.")
@click.option("--user-id", help="Set user.id in OTEL_RESOURCE_ATTRIBUTES.")
@click.option(
    "--codex-profile",
    metavar="NAME",
    help="Save Codex telemetry and a private token in the named profile.",
)
@flag("--fleet", help="Prepare a machine-wide MDM bundle.")
@click.option(
    "--out", "-o", metavar="DIR", help="Fleet output (default ./sediment-fleet)."
)
@flag("--apply", help="Provision Git and Claude settings system-wide (privileged).")
@click.option("--prefix", help="Absolute fleet install path (default /opt/sediment).")
def install(
    repo: str | None,
    no_agents: bool,
    transcripts: bool,
    no_env: bool,
    user_id: str | None,
    codex_profile: str | None,
    fleet: bool,
    out: str | None,
    apply: bool,
    prefix: str | None,
) -> int:
    if apply and out is not None:
        raise click.UsageError("--apply and --out are mutually exclusive")
    local = any(x is not None for x in (repo, user_id, codex_profile))
    if fleet and (local or no_agents or transcripts or no_env):
        return ui.fail("--fleet excludes local options and --transcripts", code=2)
    if not fleet and (apply or out is not None or prefix is not None):
        return ui.fail("--out/--apply/--prefix require --fleet", code=2)
    pattern = r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}"
    if codex_profile is not None and not re.fullmatch(pattern, codex_profile):
        return ui.fail("invalid profile name (try --codex-profile pilot)", code=2)
    try:
        if fleet:
            return _fleet(out, apply, (prefix or "/opt/sediment").rstrip("/"))
        path = Path(repo or ".").resolve()
        if not git._git_dir(path) or not (hooks := git._hooks_dir(path)):
            return ui.fail(f"{path} is not a git work tree with resolvable hooks")
        if codex_profile is not None:
            profile = _install_codex_profile(codex_profile)
            message = (
                f"Wrote {ui.path(profile)} (0600). Run codex --profile {codex_profile}"
            )
            print(ui.success(message))
        if _install_hook_block(hooks / "post-commit", _script_invocation("stamp")):
            print(ui.success(f"installed post-commit in {ui.path(hooks)}"))
        directory = _enroll(not no_agents, not no_env, user_id, transcripts)
    except (tomllib.TOMLDecodeError, UnicodeError, OSError, RuntimeError, ImportError):
        return ui.fail("check file permissions and Codex TOML")
    except ValueError as exc:
        return ui.fail(str(exc))
    status, check, detail = _doctor_delivery(directory)
    print(_finding(status, check, detail, f"{status}  {check}: {detail}"))
    if status != "FAIL":
        ui.note(f"Check setup with sediment doctor {shlex.quote(repo or '.')}")
        ui.note("To remove the repository hook, see sediment uninstall --help.")
    return int(status == "FAIL")


main = entrypoint(cli, "sediment")
if __name__ == "__main__":
    sys.exit(main())
