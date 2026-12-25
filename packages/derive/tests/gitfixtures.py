# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared real-git fixture helpers for the derive test suite (per AGENTS.md:
real fixtures, never mocked). One copy for test_mirror.py and
test_derive_attribution.py, so a fixture fix (e.g. a new git default, a CI-runner
identity quirk) can't land in one file and silently miss the other.

Every fixture repo sets a local user.name/user.email before committing: CI
runners have no global git identity, so a fixture that skips this fails
only in CI.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

FIB = (
    "def fibonacci(n: int) -> int:\n"
    "    if n <= 1:\n"
    "        return n\n"
    "    return fibonacci(n - 1) + fibonacci(n - 2)\n"
)
CART = (
    "class ShoppingCart:\n"
    "    def add_item(self, item, quantity):\n"
    "        self.items[item] = quantity\n"
    "        return self.items\n"
)


def run_git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


def commit_all(work: Path, message: str) -> str:
    run_git(work, "add", "-A")
    run_git(work, "commit", "-q", "-m", message)
    return run_git(work, "rev-parse", "HEAD").strip()


def make_work_repo(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    run_git(work, "init", "-q", "-b", "main")
    run_git(work, "config", "user.email", "dev@example.com")
    run_git(work, "config", "user.name", "Dev")
    return work


def make_remote(tmp_path: Path, work: Path) -> Path:
    """A bare remote holding branches and a synthetic PR head ref."""
    remote = tmp_path / "remote.git"
    run_git(tmp_path, "init", "-q", "--bare", str(remote))
    run_git(work, "push", "-q", str(remote), "refs/heads/*:refs/heads/*")
    head = run_git(work, "rev-parse", "HEAD").strip()
    run_git(remote, "update-ref", "refs/pull/1/head", head)
    return remote


FIB_TEST = "from fibonacci import fibonacci\n\nassert fibonacci(1) == 1\n"
ITERATIVE = (
    "def fib(count):\n"
    "    left, right = 0, 1\n"
    "    for _ in range(count):\n"
    "        left, right = right, left + right\n"
    "    return left\n"
)


@dataclass(frozen=True)
class OntologyHistory:
    remote: Path
    base: str
    source: str
    head: str


_AMBIENT_GIT_ENV_VARS = (
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
)


def make_ontology_history(tmp_path: Path, monkeypatch) -> OntologyHistory:
    """Keep Git object IDs stable across fresh checkouts."""
    with monkeypatch.context() as env:
        for variable in _AMBIENT_GIT_ENV_VARS:
            env.delenv(variable, raising=False)
        env.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
        env.setenv("GIT_CONFIG_NOSYSTEM", "1")
        work = make_work_repo(tmp_path)

        def commit(minute: int, message: str) -> str:
            stamp = f"2026-09-12T12:{minute:02d}:00Z"
            env.setenv("GIT_AUTHOR_DATE", stamp)
            env.setenv("GIT_COMMITTER_DATE", stamp)
            return commit_all(work, message)

        (work / "README.md").write_text("Fibonacci implementations\n")
        base = commit(0, "start project")
        (work / "fibonacci.py").write_text(FIB)
        (work / "test_fibonacci.py").write_text(FIB_TEST)
        source = commit(3, "add recursive implementation and test")
        (work / "iterative.py").write_text(ITERATIVE)
        head = commit(4, "add iterative alternative")
        return OntologyHistory(make_remote(tmp_path, work), base, source, head)
