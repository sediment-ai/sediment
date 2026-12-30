# SPDX-License-Identifier: AGPL-3.0-or-later
"""Reject assertion-light and storage-mocking pytest cases agents often emit."""

from __future__ import annotations

import argparse
import ast
import sys
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

TEST_ROOTS: tuple[str, ...] = (
    "packages",
    "apps",
    "cli",
    "scripts",
    "docker/tests",
    "sim",
    "litellm",
)

STORAGE_SEAMS: frozenset[str] = frozenset(
    {
        "FactStore",
        "create_postgres_engine",
        "upgrade_database",
        "postgres_store",
        "postgres_engine",
        "postgres_database_factory",
        "postgres_store_factory",
        "fresh_postgres_store",
        "module_postgres_database_factory",
        "postgres_database_url",
        "postgres_admin_url",
        "one_shot_fact_store",
    }
)

MOCK_CTORS: frozenset[str] = frozenset(
    {"Mock", "MagicMock", "AsyncMock", "NonCallableMock"}
)

MOCK_CALL_ASSERTIONS: frozenset[str] = frozenset(
    {
        "assert_called",
        "assert_called_once",
        "assert_called_with",
        "assert_called_once_with",
        "assert_any_call",
        "assert_has_calls",
        "assert_not_called",
        "assert_never_called",
    }
)

PYTEST_ASSERT_HELPERS: frozenset[str] = frozenset(
    {
        "raises",
        "warns",
        "fail",
        "approx",
        "deprecated_call",
        "raises_regexp",
    }
)

NAMED_ASSERT_HELPERS: frozenset[str] = frozenset(
    {
        "denied",
        "validate",
        "require",
    }
)


def _iter_test_files(paths: Iterable[Path] | None = None) -> list[Path]:
    if paths is None:
        files: list[Path] = []
        for root in TEST_ROOTS:
            base = ROOT / root
            if base.exists():
                files.extend(
                    path
                    for path in base.rglob("test_*.py")
                    if path.is_file() and ".venv" not in path.parts
                )
        return sorted(files)
    selected: list[Path] = []
    for path in paths:
        if path.is_dir():
            selected.extend(path.rglob("test_*.py"))
        elif path.name.startswith("test_") and path.suffix == ".py":
            selected.append(path)
    return sorted({path.resolve() for path in selected})


def _call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _is_assert_helper_name(name: str) -> bool:
    if name in PYTEST_ASSERT_HELPERS or name in NAMED_ASSERT_HELPERS:
        return True
    if name in MOCK_CALL_ASSERTIONS:
        return True
    return name.startswith(("assert_", "_assert_", "check_", "_check_", "expect_"))


def _keyword_true(call: ast.Call, name: str) -> bool:
    for keyword in call.keywords:
        if keyword.arg == name and isinstance(keyword.value, ast.Constant):
            return keyword.value.value is True
    return False


def _has_meaningful_assertion(fn: ast.AST) -> bool:
    for node in ast.walk(fn):
        if isinstance(node, ast.Assert):
            return True
        if isinstance(node, ast.Raise):
            if isinstance(node.exc, ast.Call):
                raised = _call_name(node.exc.func)
                if raised in {"AssertionError", "Failed"}:
                    return True
            elif isinstance(node.exc, ast.Name) and node.exc.id in {
                "AssertionError",
                "Failed",
            }:
                return True
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node.func)
        if name is not None and _is_assert_helper_name(name):
            return True
        # subprocess.run(..., check=True) fails the test when the child fails.
        if name == "run" and _keyword_true(node, "check"):
            return True
    return False


def _assert_is_mock_metric(node: ast.Assert) -> bool:
    test = node.test
    if isinstance(test, ast.Compare) and isinstance(test.left, ast.Attribute):
        return test.left.attr == "call_count"
    return False


def _assertions_are_mock_only(fn: ast.AST) -> bool:
    saw_mock = False
    for node in ast.walk(fn):
        if isinstance(node, ast.Assert):
            if _assert_is_mock_metric(node):
                saw_mock = True
                continue
            return False
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node.func)
        if name is None:
            continue
        if name in MOCK_CALL_ASSERTIONS:
            saw_mock = True
            continue
        if name in PYTEST_ASSERT_HELPERS or name.startswith(
            ("assert_", "_assert_", "check_", "_check_", "expect_")
        ):
            return False
        if name in NAMED_ASSERT_HELPERS:
            return False
        if name == "run" and _keyword_true(node, "check"):
            return False
    return saw_mock


def _expr_is_mock(node: ast.AST) -> bool:
    if isinstance(node, ast.Call):
        return _call_name(node.func) in MOCK_CTORS
    return False


def _storage_leaf(name: str) -> str:
    return name.rsplit(".", 1)[-1]


def _is_storage_seam(name: str) -> bool:
    return name in STORAGE_SEAMS or _storage_leaf(name) in STORAGE_SEAMS


def _mocks_storage(fn: ast.AST) -> list[str]:
    """Flag replacing a storage seam with unittest.mock, not fault injection."""
    hits: list[str] = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        func_name = _call_name(node.func)
        if isinstance(node.func, ast.Attribute):
            func_name = node.func.attr

        if func_name in {"patch", "patch_object"}:
            targets = []
            replacement = None
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    targets.append(arg.value)
                elif isinstance(arg, ast.Name):
                    targets.append(arg.id)
                elif isinstance(arg, ast.Attribute):
                    targets.append(arg.attr)
            for keyword in node.keywords:
                if keyword.arg in {"new", "new_callable"} and _expr_is_mock(
                    keyword.value
                ):
                    replacement = keyword.value
                if keyword.arg == "spec" and isinstance(keyword.value, ast.Name):
                    if _is_storage_seam(keyword.value.id) and _expr_is_mock(node):
                        hits.append(keyword.value.id)
            if len(node.args) >= 2 and _expr_is_mock(node.args[1]):
                replacement = node.args[1]
            if replacement is not None:
                for target in targets:
                    if _is_storage_seam(target):
                        hits.append(_storage_leaf(target))
            continue

        if func_name == "setattr":
            if len(node.args) < 3:
                continue
            attr = node.args[1]
            replacement = node.args[2]
            attr_name = None
            if isinstance(attr, ast.Constant) and isinstance(attr.value, str):
                attr_name = attr.value
            elif isinstance(attr, ast.Name):
                attr_name = attr.id
            if attr_name and _is_storage_seam(attr_name) and _expr_is_mock(replacement):
                hits.append(_storage_leaf(attr_name))
            continue

        if func_name in MOCK_CTORS:
            for keyword in node.keywords:
                if keyword.arg in {"spec", "spec_set"} and isinstance(
                    keyword.value, ast.Name
                ):
                    if _is_storage_seam(keyword.value.id):
                        hits.append(keyword.value.id)
    return hits


def _check_function(
    path: Path, fn: ast.FunctionDef | ast.AsyncFunctionDef
) -> list[str]:
    if not fn.name.startswith("test_"):
        return []
    rel = path.relative_to(ROOT).as_posix()
    loc = f"{rel}:{fn.lineno}:{fn.name}"
    findings: list[str] = []
    storage = _mocks_storage(fn)
    if storage:
        targets = ", ".join(sorted(set(storage)))
        findings.append(
            f"{loc}: replaces Sediment storage or database seam with a mock "
            f"({targets}); exercise the real PostgreSQL fixtures instead"
        )
    if not _has_meaningful_assertion(fn):
        findings.append(
            f"{loc}: test has no meaningful assertion "
            "(assert, pytest.raises/fail/warns, check_/assert_ helper, "
            "or subprocess.run(..., check=True))"
        )
    elif _assertions_are_mock_only(fn):
        findings.append(
            f"{loc}: test only asserts that a mock was called; "
            "assert on observable state or return values"
        )
    return findings


def check_file(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    findings: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            findings.extend(_check_function(path, node))
        elif isinstance(node, ast.ClassDef):
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    findings.extend(_check_function(path, child))
    return findings


def check_paths(paths: Iterable[Path] | None = None) -> list[str]:
    findings: list[str] = []
    for path in _iter_test_files(paths):
        findings.extend(check_file(path))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        help="Optional test files or directories (default: repository test roots)",
    )
    args = parser.parse_args(argv)
    selected: list[Path] | None
    if not args.paths:
        selected = None
    else:
        selected = []
        for path in args.paths:
            resolved = path if path.is_absolute() else ROOT / path
            selected.append(resolved)
    findings = check_paths(selected)
    for finding in findings:
        print(finding, file=sys.stderr)
    if findings:
        print(f"check_test_quality: {len(findings)} finding(s)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
