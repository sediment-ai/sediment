# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fail when a non-trivial function body is copied into another location.

Compares normalized AST bodies (docstrings stripped, locals and the
function's own name renamed) for Python functions whose body spans at
least ``MIN_BODY_LINES`` source lines. Test trees are skipped so the
committed baseline stays limited to production clones.

A committed baseline lists known residual groups. Only a new clone, or a
new member of an existing group, fails.

Usage:
    uv run python scripts/check_duplicate_functions.py
    uv run python scripts/check_duplicate_functions.py --git-ref b0897b0 --baseline /dev/null
"""

from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASELINE = (
    Path(__file__).resolve().with_name("duplicate_functions_baseline.txt")
)
MIN_BODY_LINES = 7

SKIP_DIR_NAMES = {
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    "security",
    "docs",
    ".skills",
}


@dataclass(frozen=True, order=True)
class FunctionLocation:
    path: str
    qualname: str
    lineno: int

    @property
    def key(self) -> str:
        return f"{self.path}::{self.qualname}"

    def label(self) -> str:
        return f"{self.path}:{self.lineno}::{self.qualname}"


class _RenameLocals(ast.NodeTransformer):
    def __init__(self, mapping: dict[str, str]) -> None:
        self._mapping = mapping

    def visit_Name(self, node: ast.Name) -> ast.AST:
        self.generic_visit(node)
        if node.id in self._mapping:
            return ast.Name(id=self._mapping[node.id], ctx=node.ctx)
        return node


def _strip_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


def _body_line_count(body: list[ast.stmt]) -> int:
    if not body:
        return 0
    start = body[0].lineno
    end = body[-1].end_lineno or body[-1].lineno
    return end - start + 1


def _is_test_path(rel: str) -> bool:
    parts = Path(rel).parts
    if "tests" in parts:
        return True
    name = Path(rel).name
    return name.startswith("test_") or name.endswith("_test.py")


def _should_skip(rel: str) -> bool:
    return any(part in SKIP_DIR_NAMES for part in Path(rel).parts)


def _param_names(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    names = [a.arg for a in fn.args.posonlyargs]
    names.extend(a.arg for a in fn.args.args)
    if fn.args.vararg is not None:
        names.append(fn.args.vararg.arg)
    names.extend(a.arg for a in fn.args.kwonlyargs)
    if fn.args.kwarg is not None:
        names.append(fn.args.kwarg.arg)
    return names


def _local_names(
    fn: ast.FunctionDef | ast.AsyncFunctionDef, body: list[ast.stmt]
) -> list[str]:
    local = {fn.name, *_param_names(fn)}
    for stmt in body:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                local.add(node.id)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                local.add(node.name)
            elif isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                local.add(node.name)
            elif isinstance(node, ast.arg):
                local.add(node.arg)

    order: list[str] = []

    def add(name: str) -> None:
        if name in local and name not in order:
            order.append(name)

    add(fn.name)
    for name in _param_names(fn):
        add(name)
    for stmt in body:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Name) and node.id in local:
                add(node.id)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                add(node.name)
            elif isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                add(node.name)
    return order


def body_hash(
    fn: ast.FunctionDef | ast.AsyncFunctionDef, *, min_body_lines: int
) -> str | None:
    body = _strip_docstring(list(fn.body))
    if _body_line_count(body) < min_body_lines:
        return None
    mapping = {name: f"v{index}" for index, name in enumerate(_local_names(fn, body))}
    renamer = _RenameLocals(mapping)
    normalized = [renamer.visit(copy.deepcopy(stmt)) for stmt in body]
    dumped = ast.dump(
        ast.Module(body=normalized, type_ignores=[]),
        annotate_fields=True,
        include_attributes=False,
    )
    return hashlib.sha256(dumped.encode()).hexdigest()


def _qualname(class_stack: list[str], fn_stack: list[str], name: str) -> str:
    if fn_stack:
        return ".".join((*fn_stack, name))
    if class_stack:
        return f"{class_stack[-1]}.{name}"
    return name


def collect_functions(
    source: str, rel: str, *, min_body_lines: int
) -> list[tuple[str, FunctionLocation]]:
    tree = ast.parse(source, filename=rel)
    found: list[tuple[str, FunctionLocation]] = []

    def visit(node: ast.AST, class_stack: list[str], fn_stack: list[str]) -> None:
        if isinstance(node, ast.ClassDef):
            nested_classes = [*class_stack, node.name]
            for child in node.body:
                visit(child, nested_classes, fn_stack)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            digest = body_hash(node, min_body_lines=min_body_lines)
            qualname = _qualname(class_stack, fn_stack, node.name)
            if digest is not None:
                found.append(
                    (
                        digest,
                        FunctionLocation(
                            path=rel, qualname=qualname, lineno=node.lineno
                        ),
                    )
                )
            nested_fns = [*fn_stack, qualname]
            for child in node.body:
                visit(child, class_stack, nested_fns)
            return
        for child in ast.iter_child_nodes(node):
            visit(child, class_stack, fn_stack)

    visit(tree, [], [])
    return found


def iter_python_sources(git_ref: str | None) -> list[tuple[str, str]]:
    if git_ref is None:
        listed = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "-z", "*.py"],
            check=True,
            capture_output=True,
        ).stdout.split(b"\0")
        sources: list[tuple[str, str]] = []
        for raw in listed:
            if not raw:
                continue
            rel = raw.decode()
            if _should_skip(rel) or _is_test_path(rel):
                continue
            path = ROOT / rel
            if not path.is_file():
                continue
            sources.append((rel, path.read_text(encoding="utf-8")))
        return sources

    listed = subprocess.run(
        ["git", "-C", str(ROOT), "ls-tree", "-r", "--name-only", "-z", git_ref],
        check=True,
        capture_output=True,
    ).stdout.split(b"\0")
    sources = []
    for raw in listed:
        if not raw:
            continue
        rel = raw.decode()
        if not rel.endswith(".py") or _should_skip(rel) or _is_test_path(rel):
            continue
        blob = subprocess.run(
            ["git", "-C", str(ROOT), "show", f"{git_ref}:{rel}"],
            check=True,
            capture_output=True,
        ).stdout
        sources.append((rel, blob.decode("utf-8")))
    return sources


def find_duplicate_groups(
    sources: list[tuple[str, str]], *, min_body_lines: int
) -> list[list[FunctionLocation]]:
    by_hash: dict[str, list[FunctionLocation]] = defaultdict(list)
    for rel, source in sources:
        try:
            entries = collect_functions(source, rel, min_body_lines=min_body_lines)
        except SyntaxError:
            continue
        for digest, location in entries:
            by_hash[digest].append(location)
    groups = [locs for locs in by_hash.values() if len(locs) > 1]
    for group in groups:
        group.sort()
    groups.sort(key=lambda group: (group[0].path, group[0].lineno, group[0].qualname))
    return groups


def load_baseline(path: Path) -> list[frozenset[str]]:
    if not path.is_file():
        raise FileNotFoundError(f"baseline not found: {path}")
    text = path.read_text(encoding="utf-8")
    groups: list[frozenset[str]] = []
    current: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            if current:
                groups.append(frozenset(current))
                current = []
            continue
        if "::" not in line:
            raise ValueError(f"baseline entry must be path::qualname: {raw_line!r}")
        current.append(line)
    if current:
        groups.append(frozenset(current))
    return groups


def unbaselined_groups(
    groups: list[list[FunctionLocation]], baseline: list[frozenset[str]]
) -> list[list[FunctionLocation]]:
    allowed = set(baseline)
    failures: list[list[FunctionLocation]] = []
    for group in groups:
        keys = frozenset(location.key for location in group)
        if keys in allowed:
            continue
        failures.append(group)
    return failures


def format_failure(group: list[FunctionLocation]) -> str:
    labels = " and ".join(location.label() for location in group)
    return (
        f"FAIL duplicate function body: {labels}\n"
        "  import the existing helper instead of copying it"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--baseline",
        type=Path,
        default=DEFAULT_BASELINE,
        help=f"allowed residual groups (default {DEFAULT_BASELINE.name})",
    )
    parser.add_argument(
        "--min-body-lines",
        type=int,
        default=MIN_BODY_LINES,
        help=f"minimum body lines after docstring strip (default {MIN_BODY_LINES})",
    )
    parser.add_argument(
        "--git-ref",
        default=None,
        help="scan Python blobs at this git ref instead of the worktree",
    )
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="rewrite the baseline from groups found in this scan and exit 0",
    )
    args = parser.parse_args(argv)

    sources = iter_python_sources(args.git_ref)
    groups = find_duplicate_groups(sources, min_body_lines=args.min_body_lines)

    if args.write_baseline:
        lines = [
            "# Allowed duplicate-function groups for scripts/check_duplicate_functions.py.",
            "# Blank line separates groups. Each entry is path::qualname.",
            "",
        ]
        for group in groups:
            for location in group:
                lines.append(location.key)
            lines.append("")
        args.baseline.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
        print(f"OK: wrote {len(groups)} baseline group(s) to {args.baseline}")
        return 0

    baseline_path = args.baseline
    if str(baseline_path) in {"/dev/null", "NUL"}:
        baseline: list[frozenset[str]] = []
    else:
        baseline = load_baseline(baseline_path)

    failures = unbaselined_groups(groups, baseline)
    for group in failures:
        print(format_failure(group), file=sys.stderr)
    if failures:
        print(
            f"{len(failures)} duplicate-function group(s); "
            f"scanned {len(sources)} files, {len(groups)} clone group(s) total",
            file=sys.stderr,
        )
        return 1
    print(f"OK: {len(groups)} baselined clone group(s) across {len(sources)} files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
