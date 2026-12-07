# SPDX-License-Identifier: AGPL-3.0-or-later
"""Deterministic AI linting, complexity ratchet, and package-boundary gate."""

from __future__ import annotations

import argparse
import ast
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PROD_ROOTS: tuple[str, ...] = (
    "packages/core/sediment_core",
    "packages/capture/sediment_capture",
    "packages/derive/sediment_derive",
    "packages/export/sediment_export",
    "apps/api/sediment_api",
    "cli/sediment_cli",
)

# Ratchet budgets: shrink as each simplification phase lands.
PROD_LOC_BUDGET = 62_100
PROD_BRANCH_BUDGET = 7_720
SCRIPTS_LOC_BUDGET = 19_600
ANY_REF_BUDGET = 25
MAX_FUNCTION_CC_BUDGET = 65

FORBIDDEN_IMPORTS: dict[str, frozenset[str]] = {
    "sediment_core": frozenset(
        {
            "sediment_capture",
            "sediment_derive",
            "sediment_export",
            "sediment_api",
            "sediment_cli",
        }
    ),
    "sediment_capture": frozenset(
        {"sediment_derive", "sediment_export", "sediment_api", "sediment_cli"}
    ),
    "sediment_derive": frozenset(
        {"sediment_capture", "sediment_export", "sediment_api", "sediment_cli"}
    ),
    "sediment_export": frozenset({"sediment_capture", "sediment_api", "sediment_cli"}),
    "sediment_api": frozenset({"sediment_cli"}),
}

CLOUD_SDK_ROOTS: frozenset[str] = frozenset({"boto3", "botocore", "google", "azure"})

DERIVE_WALL_CLOCK_EXCLUDED: frozenset[str] = frozenset({"mirror.py", "gc.py"})


@dataclass(frozen=True)
class FileMetrics:
    rel_path: str
    loc: int
    branches: int
    any_refs: int
    max_cc: int
    max_cc_fn: str
    violations: tuple[str, ...]


def count_branches(node: ast.AST) -> int:
    branches = 0
    for child in ast.walk(node):
        if isinstance(
            child,
            (
                ast.If,
                ast.For,
                ast.AsyncFor,
                ast.While,
                ast.ExceptHandler,
                ast.IfExp,
                ast.match_case,
            ),
        ):
            branches += 1
        elif isinstance(child, ast.BoolOp):
            branches += len(child.values) - 1
        elif isinstance(child, ast.comprehension):
            branches += 1 + len(child.ifs)
    return branches


def _imported_roots(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name.split(".")[0]))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append((node.lineno, node.module.split(".")[0]))
    return found


def _owner_package(rel_path: str) -> str | None:
    parts = Path(rel_path).parts
    for candidate in FORBIDDEN_IMPORTS:
        if candidate in parts:
            return candidate
    return None


def _check_ast_rules(rel_path: str, tree: ast.AST) -> list[str]:
    violations: list[str] = []
    owner = _owner_package(rel_path)
    if owner is not None:
        forbidden = FORBIDDEN_IMPORTS[owner]
        for lineno, root in _imported_roots(tree):
            if root in forbidden:
                violations.append(
                    f"FAIL {rel_path}:{lineno}: boundary violation: {owner} cannot import {root}"
                )
            if owner != "sediment_export" and root in CLOUD_SDK_ROOTS:
                violations.append(
                    f"FAIL {rel_path}:{lineno}: cloud SDK {root!r} restricted to packages/export"
                )

    is_derive = rel_path.startswith("packages/derive/sediment_derive/") and (
        Path(rel_path).name not in DERIVE_WALL_CLOCK_EXCLUDED
    )
    for node in ast.walk(tree):
        if (
            is_derive
            and isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and (
                (
                    isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "datetime"
                    and node.func.attr in {"now", "utcnow"}
                )
                or (
                    isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "time"
                    and node.func.attr in {"time", "monotonic"}
                )
            )
        ):
            violations.append(
                f"FAIL {rel_path}:{node.lineno}: wall-clock call in pure derivation module"
            )
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            is_cached = any(
                (isinstance(d, ast.Name) and d.id in {"cache", "lru_cache"})
                or (
                    isinstance(d, ast.Call)
                    and isinstance(d.func, ast.Name)
                    and d.func.id in {"cache", "lru_cache"}
                )
                for d in node.decorator_list
            )
            if is_cached:
                continue
            for child in ast.walk(node):
                if (
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Name)
                    and child.func.id == "TypeAdapter"
                ):
                    violations.append(
                        f"FAIL {rel_path}:{child.lineno}: TypeAdapter instantiated inside function {node.name!r}; hoist to module scope"
                    )
    return violations


def analyze_file(path: Path) -> FileMetrics:
    rel_path = path.relative_to(ROOT).as_posix()
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text, filename=rel_path)
    branches = count_branches(tree)
    any_refs = sum(
        1 for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id == "Any"
    )
    max_cc = 0
    max_cc_fn = ""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            cc = 1 + count_branches(node)
            if cc > max_cc:
                max_cc = cc
                max_cc_fn = node.name
    violations = tuple(_check_ast_rules(rel_path, tree))
    return FileMetrics(
        rel_path=rel_path,
        loc=len(text.splitlines()),
        branches=branches,
        any_refs=any_refs,
        max_cc=max_cc,
        max_cc_fn=max_cc_fn,
        violations=violations,
    )


def _iter_python_files(roots: tuple[str, ...]) -> list[Path]:
    files: list[Path] = []
    for root in roots:
        base = ROOT / root
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.py")):
            if any(part in {"tests", "alembic", "fixtures"} for part in path.parts):
                continue
            files.append(path)
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", action="store_true", help="print summary metrics")
    args = parser.parse_args(argv)

    prod_metrics = [analyze_file(path) for path in _iter_python_files(PROD_ROOTS)]
    script_metrics = [analyze_file(path) for path in _iter_python_files(("scripts",))]

    prod_loc = sum(item.loc for item in prod_metrics)
    prod_branches = sum(item.branches for item in prod_metrics)
    prod_any = sum(item.any_refs for item in prod_metrics)
    scripts_loc = sum(item.loc for item in script_metrics)
    worst_cc = max(prod_metrics, key=lambda item: item.max_cc)

    failures: list[str] = []
    for item in prod_metrics:
        failures.extend(item.violations)

    if prod_loc > PROD_LOC_BUDGET:
        failures.append(f"FAIL prod LOC budget: {prod_loc} exceeds {PROD_LOC_BUDGET}")
    if prod_branches > PROD_BRANCH_BUDGET:
        failures.append(
            f"FAIL prod branch budget: {prod_branches} exceeds {PROD_BRANCH_BUDGET}"
        )
    if prod_any > ANY_REF_BUDGET:
        failures.append(f"FAIL prod Any budget: {prod_any} exceeds {ANY_REF_BUDGET}")
    if scripts_loc > SCRIPTS_LOC_BUDGET:
        failures.append(
            f"FAIL scripts LOC budget: {scripts_loc} exceeds {SCRIPTS_LOC_BUDGET}"
        )
    if worst_cc.max_cc > MAX_FUNCTION_CC_BUDGET:
        failures.append(
            f"FAIL max function CC budget: {worst_cc.max_cc} ({worst_cc.rel_path}:{worst_cc.max_cc_fn}) "
            f"exceeds {MAX_FUNCTION_CC_BUDGET}"
        )

    if args.report or failures:
        print(
            f"metrics: prod_loc={prod_loc}/{PROD_LOC_BUDGET} "
            f"prod_branches={prod_branches}/{PROD_BRANCH_BUDGET} "
            f"prod_any={prod_any}/{ANY_REF_BUDGET} "
            f"max_cc={worst_cc.max_cc}/{MAX_FUNCTION_CC_BUDGET} "
            f"scripts_loc={scripts_loc}/{SCRIPTS_LOC_BUDGET}"
        )

    for line in failures:
        print(line, file=sys.stderr)
    if failures:
        print(f"{len(failures)} AI-lint failure(s)", file=sys.stderr)
        return 1
    print("OK: AI lint, boundary, determinism, and complexity budgets passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
