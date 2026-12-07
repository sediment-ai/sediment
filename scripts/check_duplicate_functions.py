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
    """Rewrite this scope's locals in Name loads/stores and binding fields."""

    def __init__(self, mapping: dict[str, str]) -> None:
        self._mapping = mapping

    def _map(self, name: str | None) -> str | None:
        if name is None:
            return None
        return self._mapping.get(name, name)

    def visit_Name(self, node: ast.Name) -> ast.AST:
        self.generic_visit(node)
        node.id = self._map(node.id) or node.id
        return node

    def visit_arg(self, node: ast.arg) -> ast.AST:
        self.generic_visit(node)
        node.arg = self._map(node.arg) or node.arg
        return node

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> ast.AST:
        self.generic_visit(node)
        node.name = self._map(node.name)
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        self.generic_visit(node)
        node.name = self._map(node.name) or node.name
        return node

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST:
        self.generic_visit(node)
        node.name = self._map(node.name) or node.name
        return node

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        self.generic_visit(node)
        node.name = self._map(node.name) or node.name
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


def _nested_scope_line_span(node: ast.AST) -> int:
    total = 0
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            total += (child.end_lineno or child.lineno) - child.lineno + 1
        else:
            total += _nested_scope_line_span(child)
    return total


def _significant_body_line_count(body: list[ast.stmt]) -> int:
    """Line count for the outer body only (nested defs/classes are hashed alone)."""
    total = 0
    for stmt in body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        span = (stmt.end_lineno or stmt.lineno) - stmt.lineno + 1
        total += max(0, span - _nested_scope_line_span(stmt))
    return total


def _is_test_path(rel: str) -> bool:
    parts = Path(rel).parts
    if "tests" in parts:
        return True
    name = Path(rel).name
    return name.startswith("test_") or name.endswith("_test.py")


def _should_skip(rel: str) -> bool:
    return any(part in SKIP_DIR_NAMES for part in Path(rel).parts)


def _param_names(fn: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> list[str]:
    names = [a.arg for a in fn.args.posonlyargs]
    names.extend(a.arg for a in fn.args.args)
    if fn.args.vararg is not None:
        names.append(fn.args.vararg.arg)
    names.extend(a.arg for a in fn.args.kwonlyargs)
    if fn.args.kwarg is not None:
        names.append(fn.args.kwarg.arg)
    return names


def _collect_scope_bindings(node: ast.AST, into: set[str]) -> None:
    """Add names bound directly in ``node``; do not enter nested scopes."""
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
        into.add(node.id)
        return
    if isinstance(node, ast.ExceptHandler):
        if node.name:
            into.add(node.name)
        if node.type is not None:
            _collect_scope_bindings(node.type, into)
        for child in node.body:
            _collect_scope_bindings(child, into)
        return
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        into.add(node.name)
        return
    if isinstance(node, ast.Lambda):
        return
    for child in ast.iter_child_nodes(node):
        _collect_scope_bindings(child, into)


def _local_names(
    fn: ast.FunctionDef | ast.AsyncFunctionDef, body: list[ast.stmt]
) -> list[str]:
    local = {fn.name, *_param_names(fn)}
    for stmt in body:
        _collect_scope_bindings(stmt, local)

    order: list[str] = []

    def add(name: str) -> None:
        if name in local and name not in order:
            order.append(name)

    add(fn.name)
    for name in _param_names(fn):
        add(name)

    def visit_order(node: ast.AST) -> None:
        if isinstance(node, ast.Name) and node.id in local:
            add(node.id)
        if isinstance(node, ast.ExceptHandler) and node.name:
            add(node.name)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            add(node.name)
            return
        if isinstance(node, ast.Lambda):
            return
        for child in ast.iter_child_nodes(node):
            visit_order(child)

    for stmt in body:
        visit_order(stmt)
    return order


def _empty_arguments() -> ast.arguments:
    return ast.arguments(
        posonlyargs=[],
        args=[],
        vararg=None,
        kwonlyargs=[],
        kw_defaults=[],
        kwarg=None,
        defaults=[],
    )


def _blank_nested_scopes(node: ast.AST) -> None:
    """Nested defs/classes are hashed on their own; blank them in the parent."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        node.args = _empty_arguments()
        node.body = [ast.Pass()]
        node.decorator_list = []
        node.returns = None
        return
    if isinstance(node, ast.ClassDef):
        node.bases = []
        node.keywords = []
        node.body = [ast.Pass()]
        node.decorator_list = []
        return
    for child in ast.iter_child_nodes(node):
        _blank_nested_scopes(child)


class _NormalizeLambdas(ast.NodeTransformer):
    """Canonicalize lambda parameter names inside an already outer-renamed body.

    Default expressions stay in the enclosing scope: parameter renaming
    applies only to the parameter bindings and the lambda body.
    """

    def __init__(self) -> None:
        self._index = 0

    def visit_Lambda(self, node: ast.Lambda) -> ast.AST:
        args = node.args
        defaults = [self.visit(default) for default in args.defaults]
        kw_defaults = [
            self.visit(default) if default is not None else None
            for default in args.kw_defaults
        ]
        body = self.visit(node.body)

        params = _param_names(node)
        if not params:
            return ast.Lambda(
                args=ast.arguments(
                    posonlyargs=args.posonlyargs,
                    args=args.args,
                    vararg=args.vararg,
                    kwonlyargs=args.kwonlyargs,
                    kw_defaults=kw_defaults,
                    kwarg=args.kwarg,
                    defaults=defaults,
                ),
                body=body,
            )

        mapping: dict[str, str] = {}
        for name in params:
            mapping[name] = f"l{self._index}"
            self._index += 1
        renamer = _RenameLocals(mapping)
        return ast.Lambda(
            args=ast.arguments(
                posonlyargs=[
                    renamer.visit(copy.deepcopy(arg)) for arg in args.posonlyargs
                ],
                args=[renamer.visit(copy.deepcopy(arg)) for arg in args.args],
                vararg=(
                    renamer.visit(copy.deepcopy(args.vararg))
                    if args.vararg is not None
                    else None
                ),
                kwonlyargs=[
                    renamer.visit(copy.deepcopy(arg)) for arg in args.kwonlyargs
                ],
                kw_defaults=kw_defaults,
                kwarg=(
                    renamer.visit(copy.deepcopy(args.kwarg))
                    if args.kwarg is not None
                    else None
                ),
                defaults=defaults,
            ),
            body=renamer.visit(body),
        )


def body_hash(
    fn: ast.FunctionDef | ast.AsyncFunctionDef, *, min_body_lines: int
) -> str | None:
    body = _strip_docstring(list(fn.body))
    if _significant_body_line_count(body) < min_body_lines:
        return None
    mapping = {name: f"v{index}" for index, name in enumerate(_local_names(fn, body))}
    renamer = _RenameLocals(mapping)
    lambda_norm = _NormalizeLambdas()
    normalized: list[ast.stmt] = []
    for stmt in body:
        cloned = lambda_norm.visit(renamer.visit(copy.deepcopy(stmt)))
        _blank_nested_scopes(cloned)
        normalized.append(cloned)
    dumped = ast.dump(
        ast.Module(body=normalized, type_ignores=[]),
        annotate_fields=True,
        include_attributes=False,
    )
    return hashlib.sha256(dumped.encode()).hexdigest()


def _qualname(class_stack: list[str], fn_stack: list[str], name: str) -> str:
    return ".".join((*class_stack, *fn_stack, name))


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
            nested_fns = [*fn_stack, node.name]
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
