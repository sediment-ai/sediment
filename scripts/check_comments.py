# SPDX-License-Identifier: AGPL-3.0-or-later
"""Enforce the minimal-comments policy.

Fails when:

- a non-docstring comment matches an excuse pattern (deferred work,
  workaround language, or a skip/swallow alibi);
- the repository's non-docstring comment count exceeds ``COMMENTS_BUDGET``.

Ruff FIX/TD/ERA/PGH cover Python TODO/FIXME/HACK, commented-out code, and
blanket suppressions. This script covers every code-like file and the
phrases agents use when they annotate a problem instead of solving it.

Allowed comments still count toward the budget: SPDX headers, ``# ponytail:``
ceilings that name an upgrade path, precise ``# noqa: CODE`` / ``# type:
ignore[code]`` / ``# pragma: no cover`` markers, and comments that carry
information the code cannot (upstream bug links, external constraints).

Usage:
    uv run python scripts/check_comments.py
    uv run python scripts/check_comments.py --budget 5800
    uv run python scripts/check_comments.py --paths file1.py file2.py
"""

from __future__ import annotations

import argparse
import io
import re
import subprocess
import sys
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Frozen after the audit cleanup. Raise only when a change that earns a
# comment (external constraint, measured ceiling) also deletes enough
# restating comments to stay under the budget — or when the audit's
# remaining inventory is intentionally reduced and the budget follows.
COMMENTS_BUDGET = 5835

SKIP_DIR_NAMES = {
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    "security",
    "docs",
    ".skills",
}

CODE_SUFFIXES = {".py", ".sh", ".yml", ".yaml", ".toml", ".ts", ".js"}

# Phrases that mark deferred or excused work. ``ponytail:`` is the one
# sanctioned simplification marker and is checked separately.
EXCUSE_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:TODO|FIXME|HACK|XXX)\b|"
    r"\bworkaround\b|"
    r"\bfor now\b|"
    r"\bknown limitation\b|"
    r"\bnot supported yet\b|"
    r"\bwhen someone (?:hits|needs)\b|"
    r"\badd it when\b|"
    r"\bskip(?:ping)? (?:them |it )?(?:for now|until)\b|"
    # No trailing \b after the colon — colon is not a word char, so a
    # trailing boundary never matched the inline alibi form.
    r"\bbest[- ]effort:"
    r")"
)

# A ponytail that only defers work without naming a ceiling / upgrade path.
PONYTAIL_DEFER_RE = re.compile(
    r"(?i)ponytail:.*(?:\buntil\b|\bwhen someone\b|\bfor now\b|\badd it when\b)"
)

SPDX_RE = re.compile(r"SPDX-License-Identifier:")
HASH_COMMENT_RE = re.compile(r"(?:^|\s)(#.*)$")


def _is_code_file(path: Path) -> bool:
    if path.name.startswith("Dockerfile") or path.name == "install.sh":
        return True
    if path.name == "openapi.yaml":
        return False
    return path.suffix in CODE_SUFFIXES


def _relative_parts(path: Path) -> tuple[str, ...]:
    """Return path parts under ROOT only (ignore absolute ancestors)."""
    try:
        return path.resolve().relative_to(ROOT.resolve()).parts
    except ValueError:
        return path.parts


def _should_skip(path: Path) -> bool:
    return any(part in SKIP_DIR_NAMES for part in _relative_parts(path))


def iter_code_files(paths: list[Path] | None = None) -> list[Path]:
    """Return code files to scan.

    Default: tracked files only (`git ls-files`), so gitignored trees such as
    ``dist/`` cannot inflate the budget. ``paths`` overrides that list for
    staged-blob checks in the pre-commit hook.
    """
    if paths is not None:
        files = [path for path in paths if path.is_file() and _is_code_file(path)]
        return sorted({path.resolve() for path in files if not _should_skip(path)})

    result = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-z"],
        check=True,
        capture_output=True,
    )
    files: list[Path] = []
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        path = ROOT / raw.decode()
        if not path.is_file() or _should_skip(path) or not _is_code_file(path):
            continue
        files.append(path)
    return sorted(files)


def _python_comments(path: Path, source: str | None = None) -> list[tuple[int, str]]:
    text = (
        path.read_text(encoding="utf-8", errors="replace") if source is None else source
    )
    comments: list[tuple[int, str]] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.COMMENT:
                comments.append((tok.start[0], tok.string))
    except tokenize.TokenError as exc:
        label = (
            path.relative_to(ROOT).as_posix()
            if path.is_relative_to(ROOT)
            else path.name
        )
        raise SystemExit(f"FAIL {label}: tokenize error: {exc}") from exc
    return comments


def _hash_line_comments(path: Path, source: str | None = None) -> list[tuple[int, str]]:
    text = (
        path.read_text(encoding="utf-8", errors="replace") if source is None else source
    )
    comments: list[tuple[int, str]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith("#!"):
            continue
        if path.suffix in {".ts", ".js"}:
            if "//" not in line:
                continue
            # Strings with // are rare in this repo's TypeScript; accept the
            # crude split — false positives still have to look like excuses.
            comment = line[line.index("//") :].rstrip()
        else:
            match = HASH_COMMENT_RE.search(line)
            if match is None:
                continue
            comment = match.group(1).rstrip()
        comments.append((lineno, comment))
    return comments


def collect_comments(path: Path, source: str | None = None) -> list[tuple[int, str]]:
    if path.suffix == ".py":
        return _python_comments(path, source)
    return _hash_line_comments(path, source)


def is_excuse(text: str) -> bool:
    body = text.lstrip("#/ \t")
    if SPDX_RE.search(body):
        return False
    if PONYTAIL_DEFER_RE.search(body):
        return True
    # Ponytail is the sanctioned ceiling marker, but it must not launder
    # ordinary deferred-work or alibi phrases covered by EXCUSE_RE.
    if EXCUSE_RE.search(body):
        return True
    if body.lower().startswith("ponytail:"):
        return False
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--budget",
        type=int,
        default=COMMENTS_BUDGET,
        help=f"max non-docstring comments (default {COMMENTS_BUDGET})",
    )
    parser.add_argument(
        "--paths",
        nargs="*",
        default=None,
        help="optional explicit files (skips git ls-files); used by pre-commit",
    )
    parser.add_argument(
        "--check-staged",
        action="store_true",
        help="scan only staged index blobs for excuse comments (no budget)",
    )
    parser.add_argument(
        "--excuses-only",
        action="store_true",
        help="skip the density budget (used with --check-staged)",
    )
    args = parser.parse_args(argv)

    failures: list[str] = []
    total = 0

    if args.check_staged:
        staged = subprocess.run(
            [
                "git",
                "-C",
                str(ROOT),
                "diff",
                "--cached",
                "--name-only",
                "--diff-filter=ACMR",
                "-z",
            ],
            check=True,
            capture_output=True,
        ).stdout.split(b"\0")
        for raw in staged:
            if not raw:
                continue
            rel = raw.decode()
            path = Path(rel)
            if not _is_code_file(path) or _should_skip(ROOT / path):
                continue
            blob = subprocess.run(
                ["git", "-C", str(ROOT), "show", f":{rel}"],
                check=True,
                capture_output=True,
            ).stdout.decode("utf-8", errors="replace")
            for lineno, text in collect_comments(ROOT / path, blob):
                total += 1
                if is_excuse(text):
                    failures.append(
                        f"FAIL {rel}:{lineno}: excuse comment: {text.strip()}"
                    )
        # Staged checks never enforce budget — CI owns density on a clean tree.
    else:
        path_list = [Path(p) for p in args.paths] if args.paths is not None else None
        if path_list is not None:
            path_list = [
                (ROOT / p).resolve() if not Path(p).is_absolute() else Path(p)
                for p in path_list
            ]
        for path in iter_code_files(path_list):
            rel = (
                path.relative_to(ROOT).as_posix()
                if path.is_relative_to(ROOT)
                else path.as_posix()
            )
            for lineno, text in collect_comments(path):
                total += 1
                if is_excuse(text):
                    failures.append(
                        f"FAIL {rel}:{lineno}: excuse comment: {text.strip()}"
                    )

        if not args.excuses_only and total > args.budget:
            failures.append(
                f"FAIL comment density: {total} non-docstring comments exceed "
                f"budget {args.budget}; delete restating comments or raise the "
                "budget in scripts/check_comments.py only when a real constraint "
                "earns the room"
            )

    for line in failures:
        print(line, file=sys.stderr)
    if failures:
        print(
            f"{len(failures)} comment-policy failure(s); scanned {total} comments",
            file=sys.stderr,
        )
        return 1
    print(f"OK: {total} comments within budget {args.budget}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
