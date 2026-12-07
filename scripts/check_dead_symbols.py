# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fail on unreferenced module-level UPPER_CASE names and ``_private`` functions.

A definition counts as dead when nothing else loads it. References are
identifier uses in first-party Python and ``path::symbol`` citations under
``docs/``. Decision: test files count for public UPPER_CASE names (closed
vocabularies pinned by tests) and do not count for ``_``-prefixed names
(test-only private helpers are still weeds).

Usage:
    uv run python scripts/check_dead_symbols.py
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SKIP_DIR_NAMES = {
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    "security",
}

_SYMBOL_CITE = re.compile(r"([A-Za-z0-9_./-]+\.py)::([A-Za-z_][A-Za-z0-9_.]*)")


@dataclass(frozen=True)
class SymbolDef:
    rel: str
    name: str
    kind: str
    lineno: int


def _relative_parts(path: Path) -> tuple[str, ...]:
    try:
        return path.resolve().relative_to(ROOT.resolve()).parts
    except ValueError:
        return path.parts


def _should_skip(path: Path) -> bool:
    return any(part in SKIP_DIR_NAMES for part in _relative_parts(path))


def _is_test_path(rel: str) -> bool:
    parts = Path(rel).parts
    if "tests" in parts or "test" in parts:
        return True
    return Path(rel).name.startswith("test_")


def _is_upper_name(name: str) -> bool:
    return bool(name) and name.isupper() and any(ch.isalpha() for ch in name)


def _assignment_names(target: ast.expr) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for elt in target.elts:
            names.extend(_assignment_names(elt))
        return names
    return []


def _tests_count(name: str) -> bool:
    return not name.startswith("_")


def iter_python_files(paths: list[Path] | None = None) -> list[Path]:
    """Return tracked ``.py`` files, or an explicit override list."""
    if paths is not None:
        files = [path for path in paths if path.is_file() and path.suffix == ".py"]
        return sorted({path.resolve() for path in files if not _should_skip(path)})

    result = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-z", "*.py"],
        check=True,
        capture_output=True,
    )
    files: list[Path] = []
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        path = ROOT / raw.decode()
        if not path.is_file() or _should_skip(path):
            continue
        files.append(path)
    return sorted(files)


def collect_references(source: str) -> set[str]:
    """Return identifier names loaded, attributed, imported, or listed in ``__all__``."""
    refs: set[str] = set()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return refs

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Load, ast.Del)):
            refs.add(node.id)
        elif isinstance(node, ast.Attribute):
            refs.add(node.attr)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                refs.add(alias.name)
                if alias.asname is not None:
                    refs.add(alias.asname)
        elif isinstance(node, ast.Global):
            refs.update(node.names)

    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name) or target.id != "__all__":
                continue
            if not isinstance(node.value, (ast.List, ast.Tuple)):
                continue
            for elt in node.value.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    refs.add(elt.value)
    return refs


def collect_definitions(rel: str, source: str) -> list[SymbolDef]:
    """Return module-level UPPER_CASE names and ``_private`` functions."""
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise SystemExit(f"FAIL {rel}: syntax error: {exc}") from exc

    found: list[SymbolDef] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("_") and not node.name.startswith("__"):
                found.append(SymbolDef(rel, node.name, "function", node.lineno))
            continue
        if isinstance(node, ast.Assign):
            for target in node.targets:
                for name in _assignment_names(target):
                    if _is_upper_name(name):
                        found.append(SymbolDef(rel, name, "constant", node.lineno))
            continue
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name = node.target.id
            if _is_upper_name(name):
                found.append(SymbolDef(rel, name, "constant", node.lineno))
    return found


def collect_doc_symbols(root: Path | None = None) -> set[str]:
    """Return symbol leaves cited as ``path::symbol`` under ``docs/``."""
    base = ROOT if root is None else root
    result = subprocess.run(
        ["git", "-C", str(base), "ls-files", "-z", "docs/**/*.md", "docs/*.md"],
        check=True,
        capture_output=True,
    )
    symbols: set[str] = set()
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        path = base / raw.decode()
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for _file_part, symbol in _SYMBOL_CITE.findall(text):
            symbols.add(symbol.split(".")[-1])
    return symbols


def find_dead_symbols(
    files: list[Path] | None = None,
    *,
    root: Path | None = None,
) -> list[SymbolDef]:
    """Return unreferenced module-level UPPER_CASE names and ``_private`` functions."""
    base = ROOT if root is None else root
    paths = files if files is not None else iter_python_files()
    sources: dict[str, str] = {}
    refs_by_file: dict[str, set[str]] = {}
    test_refs: set[str] = set()

    for path in paths:
        rel = (
            path.relative_to(base).as_posix()
            if path.is_relative_to(base)
            else path.as_posix()
        )
        source = path.read_text(encoding="utf-8", errors="replace")
        sources[rel] = source
        refs = collect_references(source)
        refs_by_file[rel] = refs
        if _is_test_path(rel):
            test_refs.update(refs)

    doc_symbols = collect_doc_symbols(base)
    dead: list[SymbolDef] = []
    for rel, source in sources.items():
        if _is_test_path(rel):
            continue
        for symbol in collect_definitions(rel, source):
            same_file = symbol.name in refs_by_file[rel]
            other_non_test = any(
                symbol.name in refs
                for other, refs in refs_by_file.items()
                if other != rel and not _is_test_path(other)
            )
            in_non_test = same_file or other_non_test
            in_docs = symbol.name in doc_symbols
            in_tests = symbol.name in test_refs
            if _tests_count(symbol.name):
                alive = in_non_test or in_docs or in_tests
            else:
                alive = in_non_test or in_docs
            if not alive:
                dead.append(symbol)
    return sorted(dead, key=lambda item: (item.rel, item.lineno, item.name))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--paths",
        nargs="*",
        default=None,
        help="optional explicit files (skips git ls-files)",
    )
    args = parser.parse_args(argv)

    path_list: list[Path] | None = None
    if args.paths is not None:
        path_list = [
            (ROOT / p).resolve() if not Path(p).is_absolute() else Path(p)
            for p in args.paths
        ]

    dead = find_dead_symbols(path_list)
    for symbol in dead:
        print(
            f"FAIL {symbol.rel}:{symbol.lineno}: unreferenced module-level "
            f"{symbol.kind} {symbol.name!r}; delete it or use it",
            file=sys.stderr,
        )
    if dead:
        print(
            f"{len(dead)} unreferenced module-level symbol(s)",
            file=sys.stderr,
        )
        return 1
    print("OK: no unreferenced module-level UPPER_CASE names or _private functions")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
