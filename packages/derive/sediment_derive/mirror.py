# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Git-protocol diff extraction via a local bare mirror per (org, repo).

One bare repository per pushed repo lives under a base directory, created on
first sight and refreshed with ``git fetch`` on every push. Diffs are
extracted locally with ``git diff-tree``, so the diff path speaks plain git
protocol — any forge, no REST rate limits — and the mirror carries
``refs/pull/*/head`` for pull-request inspection and derivation.

Auth is deployment config, not code: an SSH deploy key or a git credential
helper for the mirror's remote. Subprocess ``git`` only — no cloud SDKs
outside ``packages/export``.

Upgrade paths deliberately not built yet:
  - Partial clone (``--filter=blob:none``) if first-clone cost on very large
    repos hurts.
  - The per-repo lock is a same-host file lock — single-node posture by
    design, matching the fact-store contract.
"""

from __future__ import annotations

import fcntl
import ipaddress
import logging
import math
import os
import selectors
import shutil
import signal
import socket
import subprocess
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from typing import Literal
from enum import StrEnum
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from sediment_core import (
    CommitSha,
    FactTable,
    ForgeProvider,
    Push,
    normalize_org_id,
    normalize_commit_sha,
)

from sediment_core.models import PushCommitCoverage
from sediment_core.store import PushSummary

from .diff import DiffParseResult, parse_raw_diff
from .repository_identity import (
    RepositoryContext,
    RepositoryIdentity,
    RepositoryKey,
    repository_identity_of,
    repository_sort_key,
)

logger = logging.getLogger("sediment.derive.mirror")

FETCH_REFSPECS = (
    "+refs/heads/*:refs/heads/*",
    "+refs/pull/*/head:refs/pull/*/head",
)

_GIT_TIMEOUT_SECONDS = 600  # bounds a hung remote; local ops finish instantly
_IDENTIFIED_MIRROR_NAMESPACE = "repositories-v1"

# ponytail: fixed cross-host bound; promote it to policy only if real repositories
# need a different ceiling. The command-line value overrides ambient
# diff.renameLimit so the same mirror produces the same rename result everywhere.
_RENAME_DETECTION_LIMIT = 1_000

# Restrict git's transports to ordinary ones. Blocks the ``ext::`` transport
# (arbitrary command execution) and other exotic schemes: ``clone_url`` is
# webhook-controlled, so a valid-signature payload must not be able to pick a
# transport that runs a command. ``file`` stays enabled for local/bare remotes
# and the test fixtures. Non-network git ops (init/config/rev-list) ignore it.
_ALLOWED_GIT_PROTOCOLS = "file:git:http:https:ssh"

# Schemes a webhook-supplied clone_url may use when MirrorPolicy enforces.
# ``file`` is deliberately absent — it reads a server-local repo into the
# sender's org. Scheme-less values (bare paths, scp-style ``host:path``) are
# also refused: the forge webhooks this URL comes from always carry a real URL.
_ENFORCED_CLONE_SCHEMES = frozenset({"http", "https", "git", "ssh"})


def _ip_is_internal(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    # is_private covers the classic SSRF targets (127/8, ::1, 169.254/16,
    # 10/8, 172.16/12, 192.168/16) plus the rest of the IANA special
    # registries; the extra flags are belt-and-suspenders for
    # loopback/link-local/reserved/0.0.0.0.
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_unspecified
    )


def _is_internal_host(host: str) -> bool:
    """Loopback / link-local / private-range hosts — the SSRF targets.

    Resolves the host the way git's transport will (``getaddrinfo``), so it
    catches not just canonical IP literals but the non-canonical encodings
    ``ipaddress.ip_address`` rejects yet the resolver accepts — decimal
    (``http://2130706433/``), hex (``0x7f000001``), octal, short-form
    (``127.1``) — plus a DNS name that resolves to an internal address. DNS
    rebinding (a name that resolves differently for us than for git) stays
    uncaught; the allowlist and deployment-level egress policy are the
    controls there.
    """
    if host == "localhost" or host.endswith(".localhost"):
        return True
    # Canonical IP literal → classify directly, no lookup.
    try:
        return _ip_is_internal(ipaddress.ip_address(host))
    except ValueError:
        pass
    # Non-canonical literal or DNS name: resolve as git will, reject if ANY
    # returned address is internal. Unresolvable → git can't connect either, so
    # no SSRF; let the (real) fetch failure be the mirror's own concern.
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        try:
            if _ip_is_internal(ipaddress.ip_address(info[4][0])):
                return True
        except ValueError:
            continue
    return False


@dataclass(frozen=True)
class MirrorPolicy:
    """Confinement for the webhook-supplied ``clone_url``.

    The default (``enforce=False``) is the dev/test posture: anything git can
    fetch, including the ``file://`` bare-remote fixtures. The API layer
    injects ``enforce=not dev_mode`` and the operator's host allowlist — this
    package never imports API settings.
    """

    enforce: bool = False
    allowed_hosts: frozenset[str] = field(default_factory=frozenset)

    def rejection_reason(self, clone_url: str) -> str | None:
        """Why this clone_url must not be fetched, or None if acceptable."""
        if not self.enforce:
            return None
        parsed = urlparse(clone_url)
        if parsed.scheme not in _ENFORCED_CLONE_SCHEMES:
            return f"scheme {parsed.scheme or '(none)'!r} is not allowed"
        host = parsed.hostname  # already lowercased, port/userinfo stripped
        if not host:
            return "clone_url has no host"
        if self.allowed_hosts:
            if any(host == allowed.lower() for allowed in self.allowed_hosts):
                return None
            return "host is not in the clone-host allowlist"
        if _is_internal_host(host):
            return "loopback/link-local/private host"
        return None


class MirrorError(RuntimeError):
    """A git subprocess failed, timed out, or the process could not start."""

    def __init__(
        self,
        message: str = "",
        *,
        kind: str = "git_failed",
        returncode: int | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.returncode = returncode


class MirrorPolicyError(MirrorError):
    """The webhook-supplied clone_url was refused by the confinement policy.
    A subclass so callers can tell a *deterministic* rejection from a
    *transient* git failure: retrying a rejected URL never succeeds, so the
    webhook should skip cleanly rather than 500 and be redelivered forever."""

    def __init__(
        self,
        message: str = "",
        *,
        kind: str = "policy",
        returncode: int | None = None,
    ) -> None:
        super().__init__(message, kind=kind, returncode=returncode)


class FileReadStatus(StrEnum):
    """Closed outcomes for a bounded commit-file read."""

    READABLE = "readable"
    ABSENT = "absent"
    BINARY = "binary"
    OVERSIZED = "oversized"


@dataclass(frozen=True)
class ReadableFile:
    text: str
    status: Literal[FileReadStatus.READABLE] = FileReadStatus.READABLE


@dataclass(frozen=True)
class AbsentFile:
    status: Literal[FileReadStatus.ABSENT] = FileReadStatus.ABSENT


@dataclass(frozen=True)
class BinaryFile:
    status: Literal[FileReadStatus.BINARY] = FileReadStatus.BINARY


@dataclass(frozen=True)
class OversizedFile:
    status: Literal[FileReadStatus.OVERSIZED] = FileReadStatus.OVERSIZED


FileRead = ReadableFile | AbsentFile | BinaryFile | OversizedFile


_GIT_DEADLINE = threading.local()
_GIT_EXCLUDED_ENV_KEYS = frozenset(
    {"DATABASE_URL", "PGPASSWORD", "PGPASSFILE", "PGSERVICEFILE"}
)
_ACTIVE_GIT_LOCK = threading.Lock()
_ACTIVE_GIT: dict[subprocess.Popen[str], threading.Event | None] = {}


def _git_env() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("SEDIMENT_") and key not in _GIT_EXCLUDED_ENV_KEYS
    }
    env["GIT_ALLOW_PROTOCOL"] = _ALLOWED_GIT_PROTOCOLS
    return env


@contextmanager
def git_timeout_budget(
    seconds: float, *, stopping: threading.Event | None = None
) -> Iterator[None]:
    """Nested calls can shorten a worker's budget but cannot escape shutdown."""
    previous = getattr(_GIT_DEADLINE, "value", None)
    owner = getattr(_GIT_DEADLINE, "stopping", None)
    deadline = time.monotonic() + seconds
    _GIT_DEADLINE.value = deadline if previous is None else min(previous, deadline)
    _GIT_DEADLINE.stopping = owner or stopping
    try:
        yield
    finally:
        _GIT_DEADLINE.value = previous
        _GIT_DEADLINE.stopping = owner


def _effective_git_timeout(command: str) -> float:
    stopping = getattr(_GIT_DEADLINE, "stopping", None)
    if stopping is not None and stopping.is_set():
        raise MirrorError(f"git {command} cancelled", kind="git_cancelled")
    deadline: float | None = getattr(_GIT_DEADLINE, "value", None)
    if deadline is None:
        return float(_GIT_TIMEOUT_SECONDS)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise MirrorError(f"git {command} timed out", kind="git_timeout")
    return min(float(_GIT_TIMEOUT_SECONDS), remaining)


def _signal_git_group(process: subprocess.Popen[str], sig: signal.Signals) -> None:
    """Deliver ``sig`` to the Git session; never wait or drain pipes."""
    try:
        os.killpg(process.pid, sig)
    except (ProcessLookupError, PermissionError):
        with suppress(ProcessLookupError, PermissionError):
            process.send_signal(sig)


def _kill_git_group(process: subprocess.Popen[str]) -> None:
    """Owning-thread kill: signal the group, then reap pipes on this Popen."""
    _signal_git_group(process, signal.SIGKILL)
    try:
        process.communicate()
    except OSError:
        process.wait()


def cancel_active_git_processes(stopping: threading.Event | None = None) -> None:
    """Signal registered Git groups, optionally limited to one supervisor.

    Another thread may already be blocked in ``Popen.communicate``; a second
    ``communicate``/``wait`` here is not thread-safe and can stall shutdown.
    The owning worker reaps after the signals unblock it.
    """
    with _ACTIVE_GIT_LOCK:
        processes = tuple(
            process
            for process, owner in _ACTIVE_GIT.items()
            if stopping is None or owner is stopping
        )
    for process in processes:
        _signal_git_group(process, signal.SIGTERM)
    for process in processes:
        _signal_git_group(process, signal.SIGKILL)


_MAX_DIFF_BYTES = 16 * 1024 * 1024


def _bounded_diff(process: subprocess.Popen[str], timeout: float) -> tuple[str, str]:
    """Read both pipes without newline translation or unbounded buffering."""
    end = time.monotonic() + timeout
    stdout, stderr = bytearray(), bytearray()
    if process.stdout is None or process.stderr is None:
        raise MirrorError("missing Git output pipes")
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ, stdout)
        selector.register(process.stderr, selectors.EVENT_READ, stderr)
        while selector.get_map():
            ready = selector.select(max(0, end - time.monotonic()))
            if not ready or time.monotonic() >= end:
                raise subprocess.TimeoutExpired(process.args, timeout)
            for key, _ in ready:
                block = os.read(key.fd, 65536)
                if not block:
                    selector.unregister(key.fd)
                elif len(stdout) + len(stderr) + len(block) > _MAX_DIFF_BYTES:
                    raise MirrorError(
                        "Git diff exceeds byte budget", kind="git_output_limit"
                    )
                else:
                    key.data.extend(block)
    process.wait(timeout=max(0, end - time.monotonic()))
    return stdout.decode("utf-8", "surrogateescape"), stderr.decode("utf-8", "replace")


def _run_git(
    cwd: Path | None,
    *args: str,
    fetch_url: str | None = None,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run git and return the completed process — exit code NOT checked, for
    the callers whose answer *is* the exit code (``is_ancestor``).

    ``TimeoutExpired`` and ``OSError`` (git missing/unexecutable, fork
    failure) are not ``MirrorError`` subclasses, so a caller's
    ``except MirrorError`` would miss them and they would surface as an
    uncaught 500 — map them in. Fail-soft paths (the notes reader) then
    degrade to the token_similarity fallback, while paths with no handler still
    surface the failure, just as a ``MirrorError``.
    """
    _effective_git_timeout(args[0])
    env = _git_env()
    if fetch_url is None and args[0] not in {"clone", "fetch"}:
        env.update(
            GIT_NO_LAZY_FETCH="1",
            GIT_ALLOW_PROTOCOL="",
            GIT_NO_REPLACE_OBJECTS="1",
            LC_ALL="C",
        )
    command = ["git"]
    if fetch_url is not None:
        env["SEDIMENT_FETCH_URL"] = fetch_url
        command.append("--config-env=remote.origin.url=SEDIMENT_FETCH_URL")
    command.extend(args)
    try:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            # Git output is bytes; repos legally hold non-UTF-8 content (a
            # latin-1 source file in a diff, an arbitrary note blob). The
            # default strict decode would raise UnicodeDecodeError — which no
            # caller's ``except MirrorError`` catches — killing an entire
            # derivation on one legacy-encoded object. Replace: the bad bytes
            # degrade to U+FFFD (never a similarity token, never valid JSON)
            # and every fail-soft path keeps its contract.
            text=True,
            errors="replace",
            start_new_session=True,
            env=env,
        )
    except OSError as exc:
        raise MirrorError(
            f"git {args[0]} could not run: {exc}", kind="git_spawn_failed"
        ) from exc
    with _ACTIVE_GIT_LOCK:
        _ACTIVE_GIT[process] = getattr(_GIT_DEADLINE, "stopping", None)
    try:
        # Shutdown may have taken its snapshot while Popen was starting.
        try:
            timeout = _effective_git_timeout(args[0])
        except MirrorError:
            _kill_git_group(process)
            raise
        try:
            if "--raw" in args and "-z" in args:
                stdout, stderr = _bounded_diff(process, timeout)
            else:
                stdout, stderr = process.communicate(input=stdin_text, timeout=timeout)
        except MirrorError:
            _kill_git_group(process)
            raise
        except subprocess.TimeoutExpired:
            _kill_git_group(process)
            raise MirrorError(
                f"git {args[0]} timed out after {timeout:.1f}s",
                kind="git_timeout",
            ) from None
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    finally:
        with _ACTIVE_GIT_LOCK:
            del _ACTIVE_GIT[process]


def _git(cwd: Path | None, *args: str, stdin_text: str | None = None) -> str:
    result = (
        _run_git(cwd, *args)
        if stdin_text is None
        else _run_git(cwd, *args, stdin_text=stdin_text)
    )
    if result.returncode != 0:
        raise MirrorError(
            f"git {args[0]} failed: {result.stderr.strip()}",
            kind="git_failed",
            returncode=result.returncode,
        )
    return result.stdout


@contextmanager
def _locked(lock_path: Path) -> Iterator[None]:
    with open(lock_path, "w") as handle:
        if getattr(_GIT_DEADLINE, "value", None) is None:
            fcntl.flock(handle, fcntl.LOCK_EX)
        else:
            while True:
                remaining = _effective_git_timeout("lock")
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(min(remaining, 0.05))
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@dataclass(frozen=True)
class PushRange:
    commits: tuple[str, ...]
    unknown: bool = False


def indexed_range(push: Push | PushSummary, limit: int) -> PushRange | None:
    """Only a complete receipt can exclude an unlisted non-head commit."""
    if push.forced or push.before_sha in (None, push.after_sha):
        return PushRange((push.after_sha,))
    if (
        push.commit_coverage != PushCommitCoverage.COMPLETE
        or len(push.commit_shas) >= 2048
    ):
        return None
    commits = tuple(
        sha for sha in dict.fromkeys(push.commit_shas) if sha != push.after_sha
    ) + (push.after_sha,)
    return PushRange(commits[-limit:], len(commits) > limit)


@dataclass
class RepoMirror:
    """A local bare mirror, ready for read-only git queries. The diff source
    the attribution derivation reads from."""

    path: Path

    def _regular_blob(self, commit_sha: str, file_path: str) -> str | None:
        row = _git(
            self.path,
            "ls-tree",
            "--full-tree",
            "-z",
            "--end-of-options",
            commit_sha,
            "--",
            file_path,
        )
        if not row:
            return None
        metadata, separator, resolved_path = row.rstrip("\0").partition("\t")
        parts = metadata.split()
        if separator != "\t" or len(parts) != 3 or resolved_path != file_path:
            return None
        mode, object_type, object_id = parts
        if not mode.startswith("100") or object_type != "blob":
            return None
        return object_id

    def read_file(self, commit_sha: str, file_path: str, *, max_bytes: int) -> FileRead:
        """Read a regular file at a commit without exceeding ``max_bytes``."""
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer")
        object_id = self._regular_blob(commit_sha, file_path)
        if object_id is None:
            return AbsentFile()
        size_text = _git(
            self.path, "cat-file", "-s", "--end-of-options", object_id
        ).strip()
        try:
            size = int(size_text)
        except ValueError as exc:  # pragma: no cover - git contract guard
            raise MirrorError(
                "git cat-file returned a non-integer size",
                kind="git_output_invalid",
            ) from exc
        if size > max_bytes:
            return OversizedFile()
        text = _git(self.path, "cat-file", "blob", "--end-of-options", object_id)
        if "\0" in text:
            return BinaryFile()
        return ReadableFile(text)

    def resolve_path(
        self, source_sha: str, boundary_sha: str, source_path: str
    ) -> str | None:
        """Resolve a same path or one unambiguous rename at ``boundary_sha``."""
        if self._regular_blob(boundary_sha, source_path) is not None:
            return source_path
        output = _git(
            self.path,
            "-c",
            "core.quotePath=false",
            "diff",
            "--name-status",
            "-z",
            "-M",
            f"-l{_RENAME_DETECTION_LIMIT}",
            "--end-of-options",
            source_sha,
            boundary_sha,
            "--",
        )
        fields = output.split("\0")
        if fields and fields[-1] == "":
            fields.pop()
        destinations: list[str] = []
        index = 0
        while index < len(fields):
            status = fields[index]
            index += 1
            if status.startswith(("R", "C")):
                if index + 1 >= len(fields):
                    break
                old_path, new_path = fields[index : index + 2]
                index += 2
                if status.startswith("R") and old_path == source_path:
                    destinations.append(new_path)
            elif index < len(fields):
                index += 1
        if len(destinations) != 1:
            return None
        destination = destinations[0]
        if self._regular_blob(boundary_sha, destination) is None:
            return None
        return destination

    def refs(self) -> dict[str, str]:
        """Return the sorted ref-to-object snapshot used by a derivation."""

        rows = _git(
            self.path,
            "for-each-ref",
            "--format=%(refname)%00%(objectname)",
        ).splitlines()
        return dict(sorted(row.split("\0", 1) for row in rows if "\0" in row))

    def commit_changes(self, commit_sha: str) -> DiffParseResult:
        """Read exact raw paths and first-parent hunks from one Git diff."""
        commit_sha = normalize_commit_sha(commit_sha)
        shallow = self.path / "shallow"
        if shallow.exists() and commit_sha in shallow.read_text().splitlines():
            raise MirrorError("shallow commit has no reliable parent")
        parent = self.parent_commit(commit_sha)
        revisions = (parent, commit_sha) if parent else ("--root", commit_sha)
        raw = _git(
            self.path,
            "diff-tree",
            "--raw",
            "-z",
            "-r",
            "-p",
            "-M",
            f"-l{_RENAME_DETECTION_LIMIT}",
            "--no-commit-id",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--no-abbrev",
            *revisions,
            "--",
        )
        return parse_raw_diff(raw)

    def fetch_commit_diff(self, repo: str, commit_sha: str) -> str:
        """Unified diff for one commit, matching GitHub's ``.diff`` semantics:
        against the first parent (merges included), the empty tree for a root
        commit, with rename detection."""
        parent = self.parent_commit(commit_sha)
        # Keep non-ASCII names readable in exported patch text. Git still
        # C-quotes controls, quotes, and backslashes; the shared parser handles
        # both quoted and unquoted paths.
        base = (
            "-c",
            "core.quotePath=false",
            "diff-tree",
            "-p",
            "-M",
            f"-l{_RENAME_DETECTION_LIMIT}",
            "--no-commit-id",
        )
        if parent is not None:
            return _git(self.path, *base, "--end-of-options", parent, commit_sha)
        return _git(self.path, *base, "--root", "--end-of-options", commit_sha)

    def push_range(self, push: Push | PushSummary, max_commits: int) -> PushRange:
        """Keep the newest commits and distinguish truncation from absence."""
        limit = max(1, max_commits)
        indexed = indexed_range(push, limit)
        if indexed is not None:
            return indexed
        if (self.path / "shallow").exists():
            return PushRange((push.after_sha,), True)
        try:
            revs = _git(
                self.path,
                "rev-list",
                f"--max-count={limit + 1}",
                "--end-of-options",
                f"{push.before_sha}..{push.after_sha}",
            ).split()
        except MirrorError:
            logger.warning("push_range_unenumerable")
            return PushRange((push.after_sha,), True)
        return PushRange(
            tuple(reversed(revs[:limit])) or (push.after_sha,), len(revs) > limit
        )

    def list_push_commits(self, push: Push, max_commits: int) -> list[str]:
        """Return known members for callers that do not assign ownership."""
        return list(self.push_range(push, max_commits).commits)

    def heads_precede_commit(
        self, commit_sha: CommitSha, heads: Iterable[CommitSha]
    ) -> bool:
        """Prove every head in a caller-bounded batch strictly precedes a commit.

        Unknown ancestry returns False so callers retain exact range checks.
        """
        heads = tuple(dict.fromkeys(heads))
        if not heads:
            return True
        if (self.path / "shallow").exists():
            return False
        try:
            remaining = _git(
                self.path,
                "rev-list",
                "--max-count=1",
                "--end-of-options",
                *heads,
                # Exclude all target parents and their ancestors, not the target.
                # Any output disproves the batch proof; empty output proves it.
                f"^{commit_sha}^@",
            )
        except MirrorError:
            logger.warning(
                "commit_owner_prefilter_unavailable",
                extra={"commit_sha": commit_sha, "head_count": len(heads)},
            )
            return False
        return not remaining.strip()

    def commit_exists(self, commit_sha: str) -> bool:
        """Whether ``commit_sha`` resolves to a commit object in this mirror.

        Read-only, never fetches. The gold-patch projection uses this to
        keep only a session's commits that live in the reward repo's mirror, so
        a cross-repo session degrades to the repo it can actually diff rather
        than emitting a nonsense range. ``--end-of-options``: ``commit_sha`` is
        webhook-derived, so it must be read as a revision, never a git option.
        The ``^{commit}`` peel makes a tag or tree name (which ``--verify``
        alone would accept) fail — only a real commit counts."""
        try:
            _git(
                self.path,
                "rev-parse",
                "--verify",
                "--quiet",
                "--end-of-options",
                f"{commit_sha}^{{commit}}",
            )
        except MirrorError:
            return False
        return True

    def parent_commit(self, commit_sha: str) -> str | None:
        """The first parent of ``commit_sha`` (``sha^``), or None for a root
        commit (no parent). Raises ``MirrorError`` when the commit is absent.

        Read-only, never fetches. The task projection uses this for
        ``base_commit`` — the checkout point the gold patch applies onto.
        ``--end-of-options``: ``commit_sha`` is webhook-derived, so it must be
        read as a revision, never a git option."""
        parents = _git(
            self.path,
            "rev-list",
            "--parents",
            "-n",
            "1",
            "--end-of-options",
            commit_sha,
        ).split()[1:]
        return parents[0] if parents else None

    def commit_parents(self, commits: Iterable[str]) -> dict[str, tuple[str, ...]]:
        """Every commit reachable from ``commits``, parents first, with its parents.

        Read-only, never fetches. A requested commit that the mirror lacks is
        absent from the result. The mirror holds complete histories, so such
        a commit cannot be an ancestor of one that is present."""
        # Feed only full object IDs. One walk visits shared history once and
        # avoids platform argument size limits even for very long histories.
        revisions = sorted({normalize_commit_sha(sha) for sha in commits})
        if not revisions:
            return {}
        listing = _git(
            self.path,
            "rev-list",
            "--topo-order",
            "--reverse",
            "--parents",
            "--ignore-missing",
            "--stdin",
            stdin_text="\n".join(revisions) + "\n",
        )
        history = {}
        for line in listing.splitlines():
            commit, *parents = line.split()
            history[commit] = tuple(parents)
        return history

    def is_ancestor(self, ancestor_sha: str, descendant_sha: str) -> bool:
        """Whether ``ancestor_sha`` is an ancestor of — or equal to —
        ``descendant_sha``. Read-only, never fetches.

        The task projection uses this to reject a degenerate
        ``base..last`` range before emitting a nonsense gold patch: a session's
        attributed commits are ordered by committer time with an sha tie-break,
        so two commits sharing a timestamp can land child-before-parent, which
        would otherwise diff a commit against its own descendant. Runs through
        ``_run_git`` rather than ``_git`` because the answer is the *exit
        code* — 0 is ancestor, 1 is not, anything else is a real failure — and
        ``_git`` collapses 1 into ``MirrorError``. ``--end-of-options``: both
        revisions are webhook-derived."""
        result = _run_git(
            self.path,
            "merge-base",
            "--is-ancestor",
            "--end-of-options",
            ancestor_sha,
            descendant_sha,
        )
        if result.returncode == 0:
            return True
        if result.returncode == 1:
            return False
        raise MirrorError(
            f"git merge-base --is-ancestor failed: {result.stderr.strip()}",
            kind="git_failed",
            returncode=result.returncode,
        )

    def diff_range(self, base_sha: str, head_sha: str) -> str:
        """Unified diff ``base_sha..head_sha`` — the gold patch — matching
        the mirror's single-commit diff semantics: rename detection on, path
        quoting off so accented/CJK filenames stay parseable.

        Read-only, never fetches. Both revisions are webhook-derived, so
        ``--end-of-options`` fences them off from git's option parser; ``--``
        after them keeps a ref that happens to look like a path from being
        read as one.

        Unlike ``fetch_commit_diff`` (plumbing ``diff-tree``, config-immune),
        this is porcelain ``git diff`` — a developer's global config
        (``diff.noprefix``, ``diff.external``, ``diff.srcPrefix``/
        ``dstPrefix``) would otherwise reshape or replace the diff body. Pin
        every knob that matters and disable external diff drivers so the
        output shape is identical on every machine."""
        return _git(
            self.path,
            "-c",
            "core.quotePath=false",
            "-c",
            "diff.noprefix=false",
            "-c",
            "diff.srcPrefix=a/",
            "-c",
            "diff.dstPrefix=b/",
            "diff",
            "--no-ext-diff",
            "-M",
            f"-l{_RENAME_DETECTION_LIMIT}",
            "--end-of-options",
            base_sha,
            head_sha,
            "--",
        )


class MirrorManager:
    """Creates and refreshes the bare mirrors under one base directory."""

    def __init__(
        self, base_path: str | Path | None, policy: MirrorPolicy | None = None
    ) -> None:
        if base_path is None or (isinstance(base_path, str) and not base_path.strip()):
            self.base: Path | None = None
        else:
            self.base = Path(base_path)
        self.policy = policy or MirrorPolicy()
        self._read_snapshot_state = threading.local()

    def _require_base(self) -> Path:
        if self.base is None:
            raise MirrorError("mirror path is not configured")
        return self.base

    def _lock_file(self, mirror_dir_name: str) -> Path:
        locks = self._require_base() / ".locks"
        path = locks / mirror_dir_name
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def _repository_path(self, key: RepositoryKey) -> Path:
        if not isinstance(key, RepositoryKey):
            raise ValueError("mirror requires a validated repository key")
        identity = key.identity
        # Validated components each fit one filesystem leaf. Combining them
        # would exceed NAME_MAX for a valid 253-character forge hostname.
        return (self._require_base() / _IDENTIFIED_MIRROR_NAMESPACE).joinpath(
            *(
                quote(part, safe="")
                for part in (
                    key.org_id,
                    identity.provider,
                    identity.host,
                    identity.repository_id,
                )
            )
        )

    def _refresh_target(
        self,
        push: Push,
        repository_context: RepositoryContext | None,
        fetch_repo: str | None,
        fetch_clone_url: str | None,
    ) -> tuple[RepositoryKey, str, str]:
        repo = push.repo if fetch_repo is None else fetch_repo
        clone_url = push.clone_url if fetch_clone_url is None else fetch_clone_url
        if repository_context is None:
            if repo is None:
                raise MirrorPolicyError("repository_identity_absent")
            if repo != push.repo:
                raise MirrorPolicyError("repository_mirror_identity_unresolved")
            key = RepositoryKey(push.org_id, repository_identity_of(push))
        else:
            source = repository_context.resolve_fact(push)
            if source.key is None:
                raise MirrorPolicyError(
                    source.reason or "repository_identity_unresolved"
                )
            target = repository_context.mirror_refresh_resolution(
                FactTable.PUSHES, push.push_id, repo=repo
            )
            if target.key is None:
                raise MirrorPolicyError(
                    target.reason or "repository_identity_unresolved"
                )
            key = target.key
        self._validate_clone_url(repo, clone_url)
        return key, repo, clone_url

    def _validate_clone_url(self, repo: str, clone_url: str) -> None:
        reason = self.policy.rejection_reason(clone_url)
        if reason is None:
            return
        parsed = urlparse(clone_url)
        # Log scheme+host only: clone URLs can embed userinfo credentials.
        logger.warning(
            "clone_url_rejected",
            extra={
                "repo": repo,
                "scheme": parsed.scheme,
                "clone_host": parsed.hostname,
                "reason": reason,
            },
        )
        raise MirrorPolicyError(f"clone_url rejected: {reason}")

    @contextmanager
    def read_repository_snapshot(
        self, keys: Iterable[RepositoryKey]
    ) -> Iterator[MirrorManager]:
        """Hold stable repository locks without reading or changing origin."""
        if self.base is None:
            yield self
            return
        names = sorted(
            {str(self._repository_path(key).relative_to(self.base)) for key in keys}
        )
        held = getattr(self._read_snapshot_state, "held", None)
        if held is not None and held[0] == os.getpid():
            if not set(names).issubset(held[1]):
                raise ValueError("nested mirror snapshot cannot add repository locks")
            yield self
            return
        # A read never creates the base directory. Without one no mirror
        # exists to hold stable, so the snapshot takes no locks and reports
        # every mirror absent until it ends — a first clone that starts
        # mid-read is never seen half-built.
        base_present = self.base.is_dir()
        with ExitStack() as stack:
            if base_present:
                for name in names:
                    stack.enter_context(_locked(self._lock_file(name)))
            self._read_snapshot_state.held = (
                os.getpid(),
                frozenset(names),
                base_present,
            )
            try:
                yield self
            finally:
                del self._read_snapshot_state.held

    def snapshot_covers(self, keys: Iterable[RepositoryKey]) -> bool:
        """Check whether this thread already holds all requested repository locks."""
        held = getattr(self._read_snapshot_state, "held", None)
        return bool(
            held
            and held[0] == os.getpid()
            and self.base is not None
            and all(
                str(self._repository_path(key).relative_to(self.base)) in held[1]
                for key in keys
            )
        )

    def _snapshot_lacks_base(self) -> bool:
        held = getattr(self._read_snapshot_state, "held", None)
        return held is not None and held[0] == os.getpid() and not held[2]

    def open_repository(self, key: RepositoryKey) -> RepoMirror | None:
        """Open one exact repository lifetime without fetching or inferring it."""
        if self.base is None:
            return None
        path = self._repository_path(key)
        if self._snapshot_lacks_base() or not (path / "HEAD").exists():
            return None
        return RepoMirror(path)

    def ensure(
        self,
        push: Push,
        *,
        repository_context: RepositoryContext | None = None,
        fetch_repo: str | None = None,
        fetch_clone_url: str | None = None,
    ) -> RepoMirror:
        """Create the mirror on first sight, then fetch. Returns the
        refreshed mirror, ready for diff extraction."""
        with self.refresh_snapshot(
            push,
            repository_context=repository_context,
            fetch_repo=fetch_repo,
            fetch_clone_url=fetch_clone_url,
        ) as mirror:
            return mirror

    @contextmanager
    def refresh_snapshot(
        self,
        push: Push,
        *,
        repository_context: RepositoryContext | None = None,
        fetch_repo: str | None = None,
        fetch_clone_url: str | None = None,
    ) -> Iterator[RepoMirror]:
        """Refresh one mirror and hold it stable while the caller observes it."""
        # Confine the webhook-controlled clone_url BEFORE any git op or
        # directory creation — a rejected URL must leave no trace and never
        # reach `git fetch`.
        key, repo, clone_url = self._refresh_target(
            push, repository_context, fetch_repo, fetch_clone_url
        )
        base = self._require_base()
        path = self._repository_path(key)
        name = str(path.relative_to(base))
        with _locked(self._lock_file(name)):
            if not (path / "HEAD").exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                _git(None, "init", "--bare", "--quiet", str(path))
                logger.info(
                    "mirror_created",
                    extra={"repo": repo, "path": str(path)},
                )
            # Git accepts multiple origin URLs. Clear any previous local values
            # before supplying this delivery's URL to the fetch process alone.
            cleared = _run_git(
                path, "config", "--local", "--unset-all", "remote.origin.url"
            )
            if cleared.returncode not in (0, 5):  # 5 means no matching key.
                raise MirrorError(
                    "could not clear mirror origin", returncode=cleared.returncode
                )
            first, *rest = FETCH_REFSPECS
            _git(path, "config", "--replace-all", "remote.origin.fetch", first)
            for refspec in rest:
                _git(path, "config", "--add", "remote.origin.fetch", refspec)
            # --prune: drop mirror refs the remote deleted (closed PRs, merged
            # branches) so refs/pull/* and refs/heads/* stay a faithful mirror
            # — stale refs would mislead squash aliasing.
            # -c http.followRedirects=false: the clone_url host is confined by
            # MirrorPolicy, but git's default (follow the initial redirect)
            # would let an allowed public host 302 the info/refs request to an
            # internal address (169.254.169.254, …) — SSRF past the host check.
            # Deny redirects so the confined host is the only host contacted.
            fetch_timeout = max(1, math.ceil(_effective_git_timeout("fetch")))
            result = _run_git(
                path,
                "-c",
                "http.followRedirects=false",
                "-c",
                "http.lowSpeedLimit=1",
                "-c",
                f"http.lowSpeedTime={fetch_timeout}",
                "fetch",
                "--no-write-fetch-head",
                "--prune",
                "--quiet",
                "origin",
                fetch_url=clone_url,
            )
            if result.returncode:
                # Remote diagnostics can echo the URL or its credentials.
                raise MirrorError("git fetch failed", returncode=result.returncode)
            yield RepoMirror(path)

    def list_mirrored_repositories(self, org_id: str) -> list[RepositoryKey]:
        """Enumerate mirrored repository keys under the canonical namespace."""
        org_id = normalize_org_id(org_id)
        if self.base is None:
            return []
        keys: set[RepositoryKey] = set()
        org_root = self.base / _IDENTIFIED_MIRROR_NAMESPACE / quote(org_id, safe="")
        if org_root.exists():
            for entry in org_root.glob("*/*/*"):
                if not (entry / "HEAD").exists():
                    continue
                try:
                    provider, host, repository_id = (
                        unquote(part) for part in entry.relative_to(org_root).parts
                    )
                    key = RepositoryKey(
                        org_id,
                        RepositoryIdentity(
                            ForgeProvider(provider), host, repository_id
                        ),
                    )
                    if self._repository_path(key) != entry:
                        raise ValueError("noncanonical mirror path")
                except ValueError:
                    logger.warning("mirror_directory_invalid", extra={"org_id": org_id})
                    continue
                keys.add(key)
        return sorted(keys, key=repository_sort_key)

    def remove_repository(self, key: RepositoryKey) -> bool:
        """Remove one exact mirror under its stable lock."""
        base = self._require_base()
        path = self._repository_path(key)
        name = str(path.relative_to(base))
        with _locked(self._lock_file(name)):
            if not path.exists():
                return False
            shutil.rmtree(path)
        return True
