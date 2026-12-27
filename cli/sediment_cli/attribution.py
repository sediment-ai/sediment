# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fail-soft Git and coding-agent hooks for local Session attribution."""

import argparse
import json
import os
import re
import shlex
import sys
import time
from contextlib import ExitStack, suppress
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from subprocess import DEVNULL, SubprocessError, check_output
from urllib.parse import urlsplit
from uuid import uuid4

from . import delivery

_MARK_TOOLS = ("claude-code", "codex", "cursor", "pi")
_CURSOR_HOOKS = dict(
    postToolUse="Write", postToolUseFailure="Write", afterTabFileEdit=None
)
MARKER_FILENAME = "sediment-sessions"
HOOK_BLOCK_BEGIN = "# >>> sediment-attribution >>>"
ATTRIBUTION_LOG_CAP_BYTES = 256 * 1024
_LOG = Path("~/.sediment/attribution.log")
ENV_FILE = Path("~/.sediment/env.sh")
_MISSES = re.compile(
    r"unhooked-repo|marker_(?:busy|read_failed|write_failed|durability_unconfirmed)"
    r"|stamp_(?:target_failed|repo_unresolved|repository_identity_unresolved|"
    r"endpoint_unconfigured|endpoint_invalid|delivery_failed|log_failed|cleanup_failed|cleanup_unconfirmed)"
)
_CREDENTIALS = ("SEDIMENT_EVENTS_ENDPOINT", "SEDIMENT_INGEST_TOKEN")
_TRANSPORT = (*_CREDENTIALS, "SEDIMENT_DELIVERY_DIR", "SEDIMENT_DELIVERY_REDACT")
_CURSOR = (*_TRANSPORT, "OTEL_RESOURCE_ATTRIBUTES")
_STAMP = (*_TRANSPORT, "OTEL_EXPORTER_OTLP_HEADERS")
_HOST = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_SCP = re.compile(r"(?ai)(?:[^/:]+@|(?![a-z]:))[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?:(.*)")
# The hook archive is standard library only, so it restates trim_identity.
_IDENTITY_TRIM = " \t\n\r"
# Core's ForgeProvider closes this set. The API declines a provider it lacks,
# and doctor names one before the first commit.
_PROVIDER = r"[a-z][a-z0-9_-]{0,31}"
type Row = dict[str, str]
type Event = dict[str, object]
type Key = tuple[str, str]
type Snapshot = dict[Key, str]


class _Miss(Exception):
    """Only fixed diagnostics may cross the hook boundary."""


def _require[T](value: T | None, reason: str) -> T:
    if not value:
        raise _Miss(reason)
    return value


def _git(args: list[str], cwd: str | Path | None = None) -> str | None:
    with suppress(OSError, ValueError, SubprocessError):
        out = check_output(["git", *args], cwd=cwd, stderr=DEVNULL, timeout=30)
        return out.decode().strip()
    return None


def _git_dir(cwd: str | Path) -> Path | None:
    result = _git(["rev-parse", "--is-inside-work-tree", "--absolute-git-dir"], cwd)
    inside, _, path = (result or "").partition("\n")
    return Path(path) if inside == "true" and path else None


def _hooks_dir(repo: Path) -> Path | None:
    path = _git(["rev-parse", "--path-format=absolute", "--git-path", "hooks"], repo)
    return Path(path) if path else None


def _post_commit_installed(hooks: Path | None) -> bool:
    with suppress(OSError):
        block = HOOK_BLOCK_BEGIN.encode()
        return not hooks or block in (hooks / "post-commit").read_bytes()
    return False


def _normalize_repo_slug(value: str) -> str | None:
    slug = value.strip(_IDENTITY_TRIM)
    if not slug.isascii():
        return None
    slug = slug.lower()
    part = r"[^/\x00-\x20\x7f]+"
    return slug if re.fullmatch(f"{part}/{part}", slug) else None


def _resolve_repo_slug(cwd: Path) -> str | None:
    if slug := _git(["config", "--get", "sediment.repo"], cwd):
        return _normalize_repo_slug(slug)
    raw = (_git(["remote", "get-url", "origin"], cwd) or "").strip()
    if re.search(r"[\x00-\x1f\x7f]", raw):
        return None
    if re.match(r"(?i)(?:https?|git|ssh)://", raw):
        path = urlsplit(raw).path
    elif "://" not in raw and (match := _SCP.fullmatch(raw)):
        path = match[1]
    else:
        return None
    return _normalize_repo_slug(re.sub(r"(?i)\.git$", "", path.strip("/")))


def _stamp_settings(cwd: Path) -> tuple[Row, Row]:
    def setting(key: str) -> str:
        local = _git(["config", "--get", f"sediment.repository{key}"], cwd)
        return (
            (local or env.get(f"SEDIMENT_REPOSITORY_{key}", ""))
            .strip(_IDENTITY_TRIM)
            .lower()
        )

    env = dict(os.environ)
    with suppress(OSError, ValueError):
        saved = _read_env_file(ENV_FILE.expanduser(), _STAMP)
        env.update((k, v) for k, v in saved.items() if v and not env.get(k))
    forge, host, rid = map(setting, ("PROVIDER", "HOST", "ID"))
    valid = len(host) <= 253 and re.fullmatch(rf"{_HOST}(?:\.{_HOST})*", host)
    valid = valid and re.fullmatch(_PROVIDER, forge)
    valid = valid and re.fullmatch("[1-9][0-9]{0,19}", rid)
    _require(valid, "stamp_repository_identity_unresolved")
    return env, dict(repository_provider=forge, repository_host=host, repository_id=rid)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _log_path() -> Path:
    return Path(os.getenv("SEDIMENT_ATTRIBUTION_LOG") or _LOG.expanduser())


def _log_event(event: str, **fields: str) -> None:
    path = _log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        if path.stat().st_size > ATTRIBUTION_LOG_CAP_BYTES:
            path.replace(path.with_name(path.name + ".1"))
    with path.open("a", encoding="utf-8") as log:
        print(json.dumps(dict(at=_now_iso(), event=event, **fields)), file=log)


def _read_markers(path: Path, *, strict: bool = False) -> list[Row]:
    rows: list[Row] = []
    try:
        raw = path.read_bytes()
    except OSError as exc:
        _require(not strict or isinstance(exc, FileNotFoundError), "marker_read_failed")
        return rows
    lines = [line for line in raw.splitlines() if line.strip()]
    for line in lines:
        with suppress(ValueError):
            match json.loads(line.decode("utf-8")):
                case {"tool": str(), "session_id": str()} as row:
                    rows.append(row)
    if strict and len(rows) != len(lines):
        with suppress(OSError):
            lost = str(len(lines) - len(rows))
            _log_event("marker_rows_skipped", git_dir=str(path.parent), count=lost)
    return rows


def _publish(path: Path, rows: list[Row]) -> None:
    for old in islice(path.parent.iterdir(), 128):
        if re.fullmatch(r"\.sediment-sessions\.[0-9a-f]{32}\.tmp", old.name):
            old.unlink(missing_ok=True)
    with ExitStack() as resources:
        if not rows:
            path.unlink(missing_ok=True)
        else:
            temp = path.with_name(f".sediment-sessions.{uuid4().hex}.tmp")
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            resources.callback(temp.unlink, missing_ok=True)
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.writelines(json.dumps(r) + "\n" for r in rows)
                out.flush()
                os.fsync(fd)
            os.replace(temp, path)
        try:
            fd = os.open(path.parent, os.O_RDONLY)
            resources.callback(os.close, fd)
            os.fsync(fd)
        except OSError:
            raise _Miss("marker_durability_unconfirmed") from None


def _markers(directory: Path, change: Key | Snapshot | None = None) -> Snapshot:
    import fcntl

    path = directory / MARKER_FILENAME
    with (directory / "sediment-sessions.lock").open("a+b") as lock:
        deadline = time.monotonic() + 1
        while True:
            with suppress(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            _require(time.monotonic() < deadline, "marker_busy")
            time.sleep(0.01)
        raw = _read_markers(path, strict=True)
        entries: dict[Key, Row] = {}
        for row in raw:
            key = row["tool"], row["session_id"]
            if key in entries:
                continue
            names = ("tool", "session_id", "stamped_at")
            clean = {k: row[k] for k in names if k in row}
            try:
                clean["generation"] = delivery._uuid(row.get("generation"))
            except ValueError:
                clean["generation"] = str(uuid4())
            entries[key] = clean
        before = {k: v["generation"] for k, v in entries.items()}
        if isinstance(change, tuple):
            tool, sid = change
            fresh = dict(tool=tool, session_id=sid, stamped_at=_now_iso())
            entries[change] = dict(entries.get(change, fresh), generation=str(uuid4()))
        elif change:
            entries = {k: v for k, v in entries.items() if change.get(k) != before[k]}
        if raw != (rows := list(entries.values())):
            _publish(path, rows)
        return before


def _failure(reason: str, git_dir: Path | None, sha: str = "") -> None:
    with suppress(OSError):
        _log_event(reason, git_dir=str(git_dir or ""), sha=sha)
    print(f"sediment-attribution: {reason}" + (sha and f" sha={sha}"), file=sys.stderr)


def _read_env_file(path: Path, allowed_keys: tuple[str, ...] = _CURSOR) -> Row:
    fields = iter(shlex.split(path.read_text(encoding="utf-8"), comments=True))
    values: Row = {}
    for keyword, assignment in zip(fields, fields, strict=True):
        key, sep, value = assignment.partition("=")
        if keyword != "export" or not sep or key in values:
            raise ValueError("invalid capture environment")
        if key in allowed_keys:
            values[key] = value
    return values


def _request(endpoint: str, events: list[Event]) -> delivery.DeliveryRequest:
    body = json.dumps(dict(schema_version=1, events=events), allow_nan=False).encode()
    return delivery.prepare_request("events", endpoint, body)


def _cursor_repo(data: Event) -> tuple[Path, Path]:
    inline = data["hook_event_name"] == "afterTabFileEdit"
    inputs = data if inline else data.get("tool_input", {})
    key = "file_path" if inline else "path"
    if not isinstance(inputs, dict):
        raise ValueError
    edit = Path(_require(inputs[key], "invalid")) if key in inputs else None
    cwd = data.get("cwd")
    roots = [cwd] if cwd not in ("", None) else data.get("workspace_roots", [])
    if edit and edit.is_absolute():
        roots = [edit.parent]
    seen: set[Path] = set()
    repos: dict[Path, Path] = {}
    for root in _require(roots if isinstance(roots, list) else None, "no"):
        path = Path(root)
        _require(path.is_absolute() and path.is_dir(), "invalid")
        if edit:
            target = (path / edit).resolve()
            _require(not target.is_dir(), "invalid")
            path = target.parent
        else:
            path = path.resolve()
        if path not in seen:
            seen.add(path)
            repos[_require(_git_dir(path), "invalid")] = path
    _require(len(repos) == 1, "ambiguous")
    return repos.popitem()


def cmd_mark(tool: str, cursor: Event | None = None) -> int:
    directory = None
    try:
        data = (
            cursor
            if cursor is not None
            else json.loads(sys.stdin.read().encode() or b"{}")
        )
        sid = (
            data["conversation_id"]
            if cursor
            else data.get("session_id") or data.get("thread_id")
        )
        if not isinstance(sid, str) or not sid:
            return 0
        if cursor:
            directory, path = _cursor_repo(cursor)
        else:
            cwd = data.get("cwd")
            path = Path(cwd) if isinstance(cwd, str) and cwd else Path.cwd()
            directory = _git_dir(path)
        if not directory:
            return 0
        key = tool, sid
        if key not in _markers(directory, key):
            fields = dict(git_dir=str(directory), tool=tool, session_id=sid)
            _log_event("mark", **fields)
            if not _post_commit_installed(_hooks_dir(path)):
                _log_event("unhooked-repo", **fields)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, _Miss) else ""
        if directory:
            _failure(reason or "marker_write_failed", directory)
        elif cursor:
            detail = f"{reason or 'bad'} repository directory; Attribution mark skipped"
            print(f"sediment-cursor-hook: {detail}", file=sys.stderr)
        elif isinstance(exc, (OSError, ValueError, RecursionError)):
            print("sediment-attribution: mark failed (invalid input)", file=sys.stderr)
    return 0


def cmd_cursor_hook(env_file: str | None = None) -> int:
    stage = "invalid JSON; skipping"
    try:
        data = json.load(sys.stdin)
        session = data.get("conversation_id")
        event = data.get("hook_event_name")
        _require(isinstance(session, str) and session, "missing conversation_id")
        _require(isinstance(event, str) and event in _CURSOR_HOOKS, "unsupported event")
        tool = _CURSOR_HOOKS[event]
        _require(not tool or data.get("tool_name") == tool, "non-Write tool event")
        cmd_mark("cursor", data)
        if event != "postToolUse":
            return 0
        call = data.get("tool_use_id")
        _require(isinstance(call, str) and call, "missing tool_use_id")
        stage = "invalid capture environment; run sediment login --capture, then sediment install"
        env = _read_env_file(Path(env_file)) if env_file is not None else os.environ
        stage = "SEDIMENT_EVENTS_ENDPOINT is missing or invalid; decision skipped"
        endpoint = delivery.configured_destination("events", env)
        stage = "decision delivery failed; skipping"
        decision: Event = dict(
            kind="developer_decision",
            session_id=session,
            agent_harness="cursor",
            # Cursor supplies no path and no event time, so send neither.
            verdict_kind="implicit_apply",
            interaction_mode="agent",
            call_ref_kind="tool_call",
            call_ref_id=call,
            tool_name="Write",
        )
        if user := delivery.resource_user_id(env):
            decision["user_id"] = user
        result = delivery.deliver(_request(endpoint, [decision]), env=env)
        _require(result.status in ("queued", "acknowledged"), stage)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, _Miss) else stage
        print(f"sediment-cursor-hook: {reason}", file=sys.stderr)
    return 0


def cmd_stamp() -> int:
    cwd = Path(".")
    directory = _git_dir(cwd)
    sha = ""
    stage = "stamp_target_failed"
    try:
        if not directory or not (directory / MARKER_FILENAME).exists():
            return 0
        sha = (_git(["rev-parse", "--verify", "HEAD^{commit}"], cwd) or "").lower()
        _require(re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", sha), stage)
        repo = _require(_resolve_repo_slug(cwd), "stamp_repo_unresolved")
        stage = "marker_write_failed"
        if not (snapshot := _markers(directory)):
            return 0
        sessions = sorted({sid for _, sid in snapshot})
        env, identity = _stamp_settings(cwd)
        _require(env.get("SEDIMENT_EVENTS_ENDPOINT"), "stamp_endpoint_unconfigured")
        stage = "stamp_endpoint_invalid"
        endpoint = delivery.configured_destination("events", env)
        fields = dict(git_dir=str(directory), sha=sha, session_ids=",".join(sessions))
        stage = "stamp_log_failed"
        _log_event("stamp-started", **fields)
        stage = "stamp_delivery_failed"
        identity.update(kind="session_commit_observation", repo=repo, commit_sha=sha)
        events: list[Event] = [dict(identity, session_id=sid) for sid in sessions]
        result = delivery.deliver(_request(endpoint, events), env=env)
        skipped = result.reason in ("events_skipped", "events_rejected")
        _require(skipped or result.status in ("queued", "acknowledged"), stage)
        stage = "stamp_log_failed"
        outcome = "observation-skipped" if skipped else "observation-delivered"
        fields.update(delivery_status=result.status, delivery_id=result.delivery_id)
        _log_event(outcome, repo=repo, **fields)
        if skipped:
            print(f"sediment-attribution: {outcome} sha={sha}", file=sys.stderr)
            return 0
        stage = "stamp_cleanup_failed"
        _markers(directory, snapshot)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, _Miss) else stage
        if stage == "stamp_cleanup_failed":
            unconfirmed = reason == "marker_durability_unconfirmed"
            reason = "stamp_cleanup_unconfirmed" if unconfirmed else stage
        _failure(reason, directory, sha)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sediment", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    cursor = commands.add_parser("cursor-hook", help="translate a Cursor event")
    cursor.add_argument("--env-file", help="read capture settings as literal data")
    mark = commands.add_parser("mark", help="record a session marker (agent hook)")
    mark.add_argument("--tool", required=True, choices=_MARK_TOOLS)
    commands.add_parser("stamp", help="send pending Session markers for HEAD")
    options = vars(parser.parse_args(argv))
    actions = {"mark": cmd_mark, "cursor-hook": cmd_cursor_hook, "stamp": cmd_stamp}
    return actions[options.pop("command")](**options)
