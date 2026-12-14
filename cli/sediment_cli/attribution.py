# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fail-soft Git and coding-agent hooks for local Session attribution."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from uuid import UUID, uuid4

from . import delivery

_MARK_TOOLS = ("claude-code", "codex", "cursor", "pi")
MARKER_FILENAME = "sediment-sessions"
MARKER_LOCK_FILENAME = "sediment-sessions.lock"
HOOK_BLOCK_BEGIN = "# >>> sediment-attribution >>>"
# Cursor's native hooks use a flat command list, not the nested Claude Code
# and Codex hook blocks. A matcher is valid on the Agent tool events only.
_CURSOR_HOOKS: dict[str, str | None] = {
    "postToolUse": "Write",
    "postToolUseFailure": "Write",
    "afterTabFileEdit": None,
}


def _git(args: list[str], cwd: str | Path | None = None) -> str | None:
    """Run git, returning stripped stdout or None on any failure."""
    try:
        out = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception:
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip()


def _git_dir(cwd: str | Path) -> Path | None:
    """The repo's absolute git dir for ``cwd``, or None outside a work tree."""
    # --absolute-git-dir also succeeds in bare repos; require a work tree so
    # hooks running in odd contexts (bare mirrors) no-op.
    inside = _git(["rev-parse", "--is-inside-work-tree"], cwd)
    if inside != "true":
        return None
    git_dir = _git(["rev-parse", "--absolute-git-dir"], cwd)
    return Path(git_dir) if git_dir else None


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# ── attribution log ───────────────────────────────────────────────────────
#
# Local, greppable record of both the chain's healthy path (`mark`,
# `observation-delivered`) and the misses that are otherwise invisible: a
# best-effort hook prints at most one stderr line, buried in git output — an
# unhooked repo an agent is editing, an observation POST that could not land.
# A `mark` with no following `observation-delivered` for the same
# git_dir/session_id is a broken chain; doctor's `_DOCTOR_LOG_EVENTS` still
# names only the misses, so the breadcrumbs stay invisible to its summary and
# are meant to be grepped directly. Local file only; never shipped.

ATTRIBUTION_LOG_ENV = "SEDIMENT_ATTRIBUTION_LOG"
ATTRIBUTION_LOG_CAP_BYTES = 256 * 1024


def _log_path() -> Path:
    override = os.environ.get(ATTRIBUTION_LOG_ENV)
    if override:
        return Path(override)
    return Path.home() / ".sediment" / "attribution.log"


def _log_event(event: str, **fields: str) -> None:
    """Append one greppable JSON line to the local attribution log."""
    path = _log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.stat().st_size > ATTRIBUTION_LOG_CAP_BYTES:
            path.replace(path.with_name(path.name + ".1"))
    except OSError:
        pass
    line = json.dumps({"at": _now_iso(), "event": event, **fields})
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _post_commit_installed(hooks_dir: Path | None) -> bool:
    """True when the repo's effective post-commit hook carries our block."""
    if hooks_dir is None:
        return True
    try:
        text = (hooks_dir / "post-commit").read_text(encoding="utf-8")
    except OSError:
        return False
    return HOOK_BLOCK_BEGIN in text


def _normalize_repo_slug(value: str) -> str | None:
    """Validate and normalize an ``owner/repo`` slug, or return None."""
    slug = value.strip().lower()
    if not slug or any(ord(char) < 33 or ord(char) == 127 for char in slug):
        return None
    owner, sep, name = slug.partition("/")
    if not sep or not owner or not name or "/" in name:
        return None
    return slug


def _scp_remote_path(raw: str) -> str | None:
    """Path of an ``[user@]host:path`` remote, or None.

    ``host`` is a dotted name or an SSH config alias. A slash before the
    colon is a local path. A single-letter host without ``user@`` is a
    Windows drive letter.
    """
    host, sep, path = raw.partition(":")
    if not sep or "/" in host:
        return None
    user, at, hostname = host.rpartition("@")
    if (
        (at and not user)
        or (not at and len(hostname) == 1 and hostname.isalpha())
        or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", hostname)
    ):
        return None
    return path


def _repo_slug_from_remote(url: str) -> str | None:
    """Extract an ``owner/repo`` slug from a Git remote URL, or return None."""
    raw = url.strip()
    if not raw or any(ord(char) < 32 or ord(char) == 127 for char in raw):
        return None
    if "://" in raw:
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme.lower() not in {"http", "https", "ssh", "git"}:
            return None
        path = parsed.path
    else:
        path = _scp_remote_path(raw)
        if path is None:
            return None
    trimmed = path.strip("/")
    if trimmed.lower().endswith(".git"):
        trimmed = trimmed[:-4]
    return _normalize_repo_slug(trimmed)


_FORGE_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)
_PROVIDER_REPOSITORY_ID_RE = re.compile(r"^[1-9][0-9]{0,19}$")


def _resolve_repo_slug(cwd: str | Path) -> str | None:
    """Resolve ``owner/repo`` from explicit git config or the ``origin`` remote."""
    configured = _git(["config", "--get", "sediment.repo"], cwd)
    if configured:
        return _normalize_repo_slug(configured)
    origin = _git(["remote", "get-url", "origin"], cwd)
    return _repo_slug_from_remote(origin) if origin else None


def _resolve_repository_identity(
    cwd: str | Path, env: dict[str, str]
) -> tuple[str, str, str] | None:
    """Resolve canonical ``(provider, host, id)`` from explicit git config or env."""
    provider = (
        (
            _git(["config", "--get", "sediment.repositoryProvider"], cwd)
            or env.get("SEDIMENT_REPOSITORY_PROVIDER")
            or ""
        )
        .strip()
        .lower()
    )
    host = (
        (
            _git(["config", "--get", "sediment.repositoryHost"], cwd)
            or env.get("SEDIMENT_REPOSITORY_HOST")
            or ""
        )
        .strip()
        .lower()
    )
    repository_id = (
        _git(["config", "--get", "sediment.repositoryId"], cwd)
        or env.get("SEDIMENT_REPOSITORY_ID")
        or ""
    ).strip()
    if provider != "github":
        return None
    if not host or len(host) > 253 or not _FORGE_HOST_RE.fullmatch(host):
        return None
    if not _PROVIDER_REPOSITORY_ID_RE.fullmatch(repository_id):
        return None
    return provider, host, repository_id


def _record_marker(tool: str, session_id: str, cwd: str) -> None:
    """Record one validated Session marker when ``cwd`` is a git worktree."""
    git_dir = _git_dir(cwd)
    if git_dir is None:
        return
    marker_path = git_dir / MARKER_FILENAME
    try:
        with _file_lock(git_dir / MARKER_LOCK_FILENAME, "marker_busy", timeout=1):
            entries = _marker_entries(marker_path)
            key = (tool, session_id)
            fresh = key not in entries
            if fresh:
                entries[key] = {
                    "tool": tool,
                    "session_id": session_id,
                    "stamped_at": _now_iso(),
                }
            entries[key]["generation"] = str(uuid4())
            _write_markers(marker_path, list(entries.values()))
    except _CaptureFailure as exc:
        _capture_failure(exc.reason, git_dir)
        return
    except OSError:
        _capture_failure("marker_write_failed", git_dir)
        return
    if not fresh:
        return
    _log_event("mark", git_dir=str(git_dir), tool=tool, session_id=session_id)
    hooks_dir = _hooks_dir(Path(cwd))
    if not _post_commit_installed(hooks_dir):
        _log_event(
            "unhooked-repo",
            git_dir=str(git_dir),
            tool=tool,
            session_id=session_id,
        )


def cmd_mark(tool: str) -> int:
    """Record {tool, session_id} for the repo the agent is editing.

    Reads the agent's hook payload (JSON) on stdin. Claude Code and Codex both
    carry ``session_id`` and ``cwd`` (Codex may use ``thread_id``).
    Exits 0 on every path; a marker miss
    only means notes attribution degrades to the jaccard fallback for that
    commit.
    """
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if not isinstance(payload, dict):
            return 0
        session_id = payload.get("session_id") or payload.get("thread_id")
        if not isinstance(session_id, str) or not session_id:
            return 0
        cwd = payload.get("cwd")
        if not isinstance(cwd, str) or not cwd:
            cwd = os.getcwd()
        _record_marker(tool, session_id, cwd)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(
            f"sediment-attribution: mark failed ({type(exc).__name__})",
            file=sys.stderr,
        )
    return 0


def _cursor_trail(message: str) -> None:
    """Write one bounded local Cursor capture diagnostic."""
    print(f"sediment-cursor-hook: {message}", file=sys.stderr)


def _cursor_repository_directory(payload: dict, event: str) -> str | None:
    """Resolve observed paths without using the hook process's working directory."""
    try:
        inputs = (
            payload if event == "afterTabFileEdit" else payload.get("tool_input", {})
        )
        key = "file_path" if event == "afterTabFileEdit" else "path"
        if not isinstance(inputs, dict):
            raise ValueError
        edited = None
        if key in inputs:
            value = inputs[key]
            if not isinstance(value, str) or not value or "\0" in value:
                raise ValueError
            edited = Path(value)

        if edited is not None and edited.is_absolute():
            # The edit identifies a nested repository even when cwd names its parent.
            paths = [edited.resolve()]
        else:
            cwd = payload.get("cwd")
            roots = (
                [cwd] if cwd not in (None, "") else payload.get("workspace_roots", [])
            )
            if not isinstance(roots, list):
                raise ValueError
            if not roots:
                _cursor_trail("no repository directory; Attribution mark skipped")
                return None
            paths = []
            for root in roots:
                if not isinstance(root, str) or not root or "\0" in root:
                    raise ValueError
                directory = Path(root)
                if not directory.is_absolute() or not directory.is_dir():
                    raise ValueError
                paths.append((directory / edited if edited else directory).resolve())

        repositories: dict[Path, str] = {}
        for path in sorted(set(paths)):
            if edited is not None and path.is_dir():
                raise ValueError
            directory = path.parent if edited is not None else path
            git_dir = _git_dir(directory)
            if git_dir is None:
                raise ValueError
            repositories[git_dir] = str(directory)
        if len(repositories) != 1:
            _cursor_trail("ambiguous repository directory; Attribution mark skipped")
            return None
        return next(iter(repositories.values()))
    except (OSError, RuntimeError, TypeError, ValueError):
        _cursor_trail("invalid repository directory; Attribution mark skipped")
        return None


def _cursor_decision_payload(
    session_id: str, call_id: str, occurred_at: str, user_id: str | None
) -> dict[str, object]:
    event: dict[str, object] = {
        "kind": "developer_decision",
        "session_id": session_id,
        "agent_harness": "cursor",
        "file_path": "",
        "accepted": True,
        "explicit": False,
        "interaction_mode": "agent",
        "call_id": call_id,
        "tool_name": "Write",
        "occurred_at": occurred_at,
    }
    if user_id:
        event["user_id"] = user_id
    return {"schema_version": 1, "events": [event]}


_CURSOR_CAPTURE_ENV = (
    "SEDIMENT_OTLP_ENDPOINT",
    "SEDIMENT_INGEST_TOKEN",
    "OTEL_RESOURCE_ATTRIBUTES",
)
_STAMP_CAPTURE_ENV = (
    "SEDIMENT_OTLP_ENDPOINT",
    "SEDIMENT_INGEST_TOKEN",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "SEDIMENT_DELIVERY_DIR",
)


def _read_env_file(path: Path, allowed_keys: tuple[str, ...]) -> dict[str, str]:
    """Read generated exports as literal data, never execute a shell profile."""
    fields = shlex.split(path.read_text(encoding="utf-8"), comments=True)
    values: dict[str, str] = {}
    if len(fields) % 2:
        raise ValueError("invalid capture environment")
    for keyword, assignment in zip(fields[::2], fields[1::2], strict=True):
        key, separator, value = assignment.partition("=")
        if keyword != "export" or not separator:
            raise ValueError("invalid capture environment")
        if key in allowed_keys:
            if key in values:
                raise ValueError("duplicate capture setting")
            values[key] = value
    return values


def _read_cursor_env(path: Path) -> dict[str, str]:
    return _read_env_file(path, _CURSOR_CAPTURE_ENV)


def cmd_cursor_hook(env_file: str | None = None) -> int:
    """Translate one native Cursor hook payload without blocking Cursor."""
    occurred_at = datetime.now(UTC).isoformat()
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except (OSError, ValueError):
        _cursor_trail("invalid JSON; skipping")
        return 0
    if not isinstance(payload, dict):
        _cursor_trail("input is not a JSON object; skipping")
        return 0

    session_id = payload.get("conversation_id")
    if not isinstance(session_id, str) or not session_id:
        _cursor_trail("missing conversation_id; skipping")
        return 0
    event = payload.get("hook_event_name")
    if not isinstance(event, str) or event not in _CURSOR_HOOKS:
        _cursor_trail("unsupported hook_event_name; skipping")
        return 0
    if event != "afterTabFileEdit" and payload.get("tool_name") != "Write":
        _cursor_trail("non-Write tool event; skipping")
        return 0

    cwd = _cursor_repository_directory(payload, event)
    if cwd is not None:
        try:
            _record_marker("cursor", session_id, cwd)
        except Exception:
            _cursor_trail("Attribution marking failed; decision capture continues")

    if event != "postToolUse":
        return 0
    call_id = payload.get("tool_use_id")
    if not isinstance(call_id, str) or not call_id:
        _cursor_trail("missing tool_use_id; decision skipped")
        return 0

    if env_file is not None:
        try:
            environment = _read_cursor_env(Path(env_file))
        except (OSError, UnicodeError, ValueError):
            _cursor_trail(
                "capture environment is missing, unreadable, or invalid; "
                "run sediment login --capture, then sediment install; "
                "decision skipped"
            )
            return 0
        # The enrolled endpoint and token are one configuration. Never borrow
        # a stale credential (including the generic header fallback) from Cursor.
        for key in (*_CURSOR_CAPTURE_ENV, "OTEL_EXPORTER_OTLP_HEADERS"):
            os.environ.pop(key, None)
        os.environ.update(environment)

    try:
        endpoint = delivery.configured_destination("events")
    except delivery.DeliveryError:
        _cursor_trail("SEDIMENT_OTLP_ENDPOINT is missing or invalid; decision skipped")
        return 0
    try:
        decision = _cursor_decision_payload(
            session_id,
            call_id,
            occurred_at,
            delivery.resource_user_id(),
        )
        request = delivery.prepare_request(
            "events", endpoint, json.dumps(decision, allow_nan=False).encode()
        )
        if delivery.send_once(request).status != "acknowledged":
            _cursor_trail("decision delivery failed; skipping")
    except Exception:
        _cursor_trail("decision delivery failed; skipping")
    return 0


class _CaptureFailure(Exception):
    """A content-free local capture outcome; never include exception text."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


_CAPTURE_FAILURE_REASONS = (
    "marker_busy",
    "marker_read_failed",
    "marker_write_failed",
    "marker_durability_unconfirmed",
    "stamp_target_failed",
    "stamp_repo_unresolved",
    "stamp_repository_identity_unresolved",
    "stamp_endpoint_unconfigured",
    "stamp_endpoint_invalid",
    "stamp_delivery_failed",
    "stamp_log_failed",
    "stamp_cleanup_failed",
    "stamp_cleanup_unconfirmed",
)


def _capture_failure(reason: str, git_dir: Path | None, sha: str = "") -> None:
    try:
        _log_event(reason, git_dir=str(git_dir or ""), sha=sha)
    except OSError:
        pass
    target = f" sha={sha}" if sha else ""
    print(f"sediment-attribution: {reason}{target}", file=sys.stderr)


@contextmanager
def _file_lock(path: Path, busy: str, *, timeout: float = 0) -> Iterator[None]:
    """Lock a stable inode with a bounded wait."""
    try:
        import fcntl
    except ImportError:
        raise OSError("capture requires POSIX file locks") from None

    with path.open("a+b") as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _CaptureFailure(busy) from None
                time.sleep(min(0.01, remaining))
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_markers(marker_path: Path, entries: list[dict]) -> None:
    """Publish one complete population while the caller holds its marker lock."""
    # Bounded cleanup of interrupted writers' private files, under the same lock.
    for path in islice(marker_path.parent.iterdir(), 128):
        if re.fullmatch(r"\.sediment-sessions\.[0-9a-f]{32}\.tmp", path.name):
            path.unlink(missing_ok=True)
    if not entries:
        marker_path.unlink(missing_ok=True)
    else:
        temporary = marker_path.with_name(f".sediment-sessions.{uuid4().hex}.tmp")
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                for entry in entries:
                    handle.write(json.dumps(entry) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, marker_path)
        finally:
            temporary.unlink(missing_ok=True)
    try:
        _sync_directory(marker_path.parent)
    except OSError:
        raise _CaptureFailure("marker_durability_unconfirmed") from None


def _read_markers(marker_path: Path, *, strict: bool = False) -> list[dict]:
    """The rows that parse. A malformed row (a legacy append interrupted
    mid-write) is skipped and counted, never a reason to refuse the file: the
    next writer replaces the whole population under the lock and heals it.
    ``strict`` refuses only an unreadable file, where a rewrite would drop rows
    the reader never saw."""
    markers: list[dict] = []
    try:
        raw = marker_path.read_bytes()
    except FileNotFoundError:
        return markers
    except OSError:
        if strict:
            raise _CaptureFailure("marker_read_failed") from None
        return markers
    skipped = 0
    for row in raw.splitlines():
        try:
            # Replacement decoding would invent tool or Session identities.
            line = row.decode("utf-8").strip()
            if not line:
                continue
            entry = json.loads(line)
        except ValueError:
            skipped += 1
            continue
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("tool"), str)
            and isinstance(entry.get("session_id"), str)
        ):
            markers.append(entry)
        else:
            skipped += 1
    if skipped and strict:
        try:
            _log_event(
                "marker_rows_skipped",
                git_dir=str(marker_path.parent),
                count=str(skipped),
            )
        except OSError:
            pass
    return markers


def _marker_entries(marker_path: Path) -> dict[tuple[str, str], dict]:
    """Normalize legacy rows under the marker lock; preserve first timestamps."""
    entries: dict[tuple[str, str], dict] = {}
    for marker in _read_markers(marker_path, strict=True):
        key = (marker["tool"], marker["session_id"])
        if key in entries:
            continue
        entry = {
            name: marker[name]
            for name in ("tool", "session_id", "stamped_at")
            if name in marker
        }
        generation = marker.get("generation")
        try:
            UUID(generation)
        except (ValueError, TypeError, AttributeError):
            generation = str(uuid4())
        entry["generation"] = generation
        entries[key] = entry
    return entries


def _stamp_env() -> dict[str, str]:
    """Resolve capture settings from process env, filling gaps from ``env.sh``.

    An explicit process value wins. Keys in ``_STAMP_CAPTURE_ENV`` that the
    process left unset, including ``SEDIMENT_DELIVERY_DIR``, come from
    ``~/.sediment/env.sh`` when that file is readable.
    """
    env = dict(os.environ)
    missing = [key for key in _STAMP_CAPTURE_ENV if not env.get(key)]
    if not missing:
        return env
    try:
        enrolled = _read_env_file(_sh_env_file(), _STAMP_CAPTURE_ENV)
    except (OSError, UnicodeError, ValueError):
        return env
    for key in missing:
        value = enrolled.get(key)
        if value:
            env[key] = value
    return env


def _commit_observation_payload(
    repo: str,
    commit_sha: str,
    session_ids: list[str],
    repository_identity: tuple[str, str, str],
) -> bytes:
    provider, host, repository_id = repository_identity
    events = [
        {
            "kind": "session_commit_observation",
            "session_id": session_id,
            "repo": repo,
            "repository_provider": provider,
            "repository_host": host,
            "repository_id": repository_id,
            "commit_sha": commit_sha,
            "source_push_id": f"local-post-commit:{commit_sha}",
        }
        for session_id in session_ids
    ]
    return json.dumps({"schema_version": 1, "events": events}, allow_nan=False).encode(
        "utf-8"
    )


def cmd_stamp() -> int:
    """post-commit: submit pending Session markers for HEAD to POST /v1/events.

    Keep delivery I/O outside the short marker lock. Confirmed enqueue in the
    delivery buffer, or an acknowledgment that stored or deduplicated at least
    one event, consumes only the snapshot marker generations. A batch the
    server skipped entirely leaves those markers for the next commit.
    Concurrent edits survive either way.
    """
    git_dir = None
    sha = ""
    stage = "stamp_target_failed"
    try:
        cwd = os.getcwd()
        git_dir = _git_dir(cwd)
        if git_dir is None:
            return 0
        marker_path = git_dir / MARKER_FILENAME
        if not marker_path.exists():
            return 0
        sha = (_git(["rev-parse", "--verify", "HEAD^{commit}"], cwd) or "").lower()
        if len(sha) not in (40, 64) or any(c not in "0123456789abcdef" for c in sha):
            raise _CaptureFailure("stamp_target_failed")
        repo = _resolve_repo_slug(cwd)
        if repo is None:
            raise _CaptureFailure("stamp_repo_unresolved")
        stage = "marker_write_failed"
        with _file_lock(git_dir / MARKER_LOCK_FILENAME, "marker_busy", timeout=1):
            snapshot = _marker_entries(marker_path)
            if not snapshot:
                return 0
            normalized = list(snapshot.values())
            if normalized != _read_markers(marker_path, strict=True):
                _write_markers(marker_path, normalized)
        session_ids = sorted({key[1] for key in snapshot})
        env = _stamp_env()
        repository_identity = _resolve_repository_identity(cwd, env)
        if repository_identity is None:
            raise _CaptureFailure("stamp_repository_identity_unresolved")
        try:
            destination = delivery.configured_destination("events", env)
        except delivery.DeliveryError as exc:
            reason = (
                "stamp_endpoint_unconfigured"
                if exc.reason == "configuration_missing"
                else "stamp_endpoint_invalid"
            )
            raise _CaptureFailure(reason) from None
        stage = "stamp_log_failed"
        _log_event(
            "stamp-started",
            git_dir=str(git_dir),
            sha=sha,
            session_ids=",".join(session_ids),
        )
        stage = "stamp_delivery_failed"
        request = delivery.prepare_request(
            "events",
            destination,
            _commit_observation_payload(repo, sha, session_ids, repository_identity),
        )
        result = delivery.deliver(request, env=env)
        if result.status == "pending" and result.reason == "events_skipped":
            _log_event(
                "observation-skipped",
                git_dir=str(git_dir),
                sha=sha,
                repo=repo,
                session_ids=",".join(session_ids),
                delivery_status=result.status,
                delivery_id=result.delivery_id,
            )
            print(
                f"sediment-attribution: observation-skipped sha={sha}",
                file=sys.stderr,
            )
            return 0
        if result.status not in {"queued", "acknowledged"}:
            raise _CaptureFailure("stamp_delivery_failed")
        stage = "stamp_log_failed"
        _log_event(
            "observation-delivered",
            git_dir=str(git_dir),
            sha=sha,
            repo=repo,
            session_ids=",".join(session_ids),
            delivery_status=result.status,
            delivery_id=result.delivery_id,
        )
        stage = "stamp_cleanup_failed"
        try:
            with _file_lock(git_dir / MARKER_LOCK_FILENAME, "marker_busy", timeout=1):
                live = _marker_entries(marker_path)
                remaining = [
                    entry
                    for key, entry in live.items()
                    if key not in snapshot
                    or entry["generation"] != snapshot[key]["generation"]
                ]
                _write_markers(marker_path, remaining)
        except _CaptureFailure as exc:
            reason = (
                "stamp_cleanup_unconfirmed"
                if exc.reason == "marker_durability_unconfirmed"
                else "stamp_cleanup_failed"
            )
            raise _CaptureFailure(reason) from None
    except _CaptureFailure as exc:
        _capture_failure(exc.reason, git_dir, sha)
    except Exception:
        _capture_failure(stage, git_dir, sha)
    return 0


def _hooks_dir(repo: Path) -> Path | None:
    """The hooks dir git will actually execute from, or None if unresolvable.

    ``--git-path hooks`` is authoritative: it applies core.hooksPath (including
    tilde expansion, which a naive config read misses) and resolves the COMMON
    git dir in linked worktrees — where ``--absolute-git-dir`` points at the
    per-worktree dir whose hooks/ git never runs.
    """
    out = _git(["rev-parse", "--path-format=absolute", "--git-path", "hooks"], repo)
    return Path(out) if out else None


def _sh_env_file() -> Path:
    return Path.home() / ".sediment" / "env.sh"


def add_hooks(sub: argparse._SubParsersAction) -> None:
    p_cursor = sub.add_parser(
        "cursor-hook", help="translate one native Cursor hook event"
    )
    p_cursor.add_argument(
        "--env-file",
        help="read capture settings from the generated environment file as literal data",
    )

    p_mark = sub.add_parser("mark", help="record a session marker (agent hook)")
    # Stdlib-only script: keep choices local. scripts/tests pin them to
    # AgentHarness minus COPILOT.
    p_mark.add_argument("--tool", required=True, choices=list(_MARK_TOOLS))

    sub.add_parser(
        "stamp",
        help="send pending Session markers for HEAD as commit observations (post-commit)",
        description="Send this repository's pending Session markers for HEAD as "
        "session_commit_observation events to POST /v1/events through the "
        "delivery buffer, then clear the markers that it submitted. The "
        "post-commit hook runs this command after each commit. Run it yourself "
        "only to recover pending markers while HEAD is still the commit that "
        "the markers belong to. The command always exits 0, prints each failure "
        "on stderr, and logs it to ~/.sediment/attribution.log.",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sediment", description=__doc__)
    add_hooks(parser.add_subparsers(dest="command", required=True))
    return run_hook(parser.parse_args(argv))


def run_hook(args: argparse.Namespace) -> int:
    if args.command == "cursor-hook":
        return cmd_cursor_hook(args.env_file)
    if args.command == "mark":
        return cmd_mark(args.tool)
    return cmd_stamp()
