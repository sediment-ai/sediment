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

# Ratchet budgets with headroom for bugfixes; shrink as simplification PRs land.
PROD_LOC_BUDGET = 63_200
PROD_BRANCH_BUDGET = 7_900
SCRIPTS_LOC_BUDGET = 21_000
ANY_REF_BUDGET = 30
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

TYPE_ADAPTER_ALLOWLIST: frozenset[tuple[str, str]] = frozenset(
    {
        ("packages/core/sediment_core/evidence.py", "_class_adapter"),
        ("packages/core/sediment_core/evidence.py", "_adapter_for"),
    }
)


@dataclass(frozen=True)
class FileMetrics:
    rel_path: str
    loc: int
    branches: int
    any_refs: int
    max_cc: int
    max_cc_fn: str
    violations: tuple[str, ...]


@dataclass(frozen=True)
class _ImportAliases:
    modules: dict[str, str]
    symbols: dict[str, tuple[str, str]]
    aliased_any_names: frozenset[str]


def _collect_aliases(tree: ast.AST) -> _ImportAliases:
    modules: dict[str, str] = {}
    symbols: dict[str, tuple[str, str]] = {}
    aliased_any: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                modules[local] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                symbols[local] = (node.module, alias.name)
                if node.module == "typing" and alias.name == "Any" and alias.asname:
                    aliased_any.add(local)
    return _ImportAliases(
        modules=modules,
        symbols=symbols,
        aliased_any_names=frozenset(aliased_any),
    )


def count_any_refs(tree: ast.AST, aliases: _ImportAliases | None = None) -> int:
    """Count direct, aliased, and attribute-qualified ``typing.Any`` references."""
    resolved = aliases or _collect_aliases(tree)
    count = 0
    seen_aliased: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            if node.id == "Any":
                count += 1
            elif resolved.symbols.get(node.id) == ("typing", "Any"):
                count += 1
                seen_aliased.add(node.id)
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "Any"
            and isinstance(node.value, ast.Name)
            and resolved.modules.get(node.value.id) == "typing"
        ):
            count += 1
    count += len(resolved.aliased_any_names - seen_aliased)
    return count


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


def _imported_roots(tree: ast.AST, aliases: _ImportAliases) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name.split(".")[0]))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append((node.lineno, node.module.split(".")[0]))
        elif isinstance(node, ast.Call):
            dynamic = _dynamic_import_target(node, aliases)
            if dynamic is not None:
                found.append((node.lineno, dynamic.split(".")[0]))
    return found


def _dynamic_import_target(node: ast.Call, aliases: _ImportAliases) -> str | None:
    if not node.args or not isinstance(node.args[0], ast.Constant):
        return None
    if not isinstance(node.args[0].value, str):
        return None
    func = node.func
    if isinstance(func, ast.Name):
        if func.id == "__import__":
            return node.args[0].value
        if aliases.symbols.get(func.id) == ("importlib", "import_module"):
            return node.args[0].value
    elif (
        isinstance(func, ast.Attribute)
        and func.attr == "import_module"
        and isinstance(func.value, ast.Name)
        and aliases.modules.get(func.value.id) == "importlib"
    ):
        return node.args[0].value
    return None


def _is_wall_clock_call(node: ast.Call, aliases: _ImportAliases) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return aliases.symbols.get(func.id) in {
            ("time", "time"),
            ("time", "monotonic"),
        }
    if not isinstance(func, ast.Attribute):
        return False
    if func.attr in {"now", "utcnow"}:
        if isinstance(func.value, ast.Name):
            return func.value.id == "datetime" or aliases.symbols.get(
                func.value.id
            ) == ("datetime", "datetime")
        if (
            isinstance(func.value, ast.Attribute)
            and func.value.attr == "datetime"
            and isinstance(func.value.value, ast.Name)
        ):
            return aliases.modules.get(func.value.value.id) == "datetime"
    if func.attr in {"time", "monotonic"} and isinstance(func.value, ast.Name):
        return func.value.id == "time" or aliases.modules.get(func.value.id) == "time"
    return False


def _is_type_adapter_call(node: ast.Call, aliases: _ImportAliases) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "TypeAdapter" or aliases.symbols.get(func.id) == (
            "pydantic",
            "TypeAdapter",
        )
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "TypeAdapter"
        and isinstance(func.value, ast.Name)
        and aliases.modules.get(func.value.id) == "pydantic"
    )


def _owner_package(rel_path: str) -> str | None:
    parts = Path(rel_path).parts
    for candidate in FORBIDDEN_IMPORTS:
        if candidate in parts:
            return candidate
    return None


def _check_ast_rules(
    rel_path: str, tree: ast.AST, aliases: _ImportAliases | None = None
) -> list[str]:
    resolved = aliases or _collect_aliases(tree)
    violations: list[str] = []
    owner = _owner_package(rel_path)
    if owner is not None:
        forbidden = FORBIDDEN_IMPORTS[owner]
        for lineno, root in _imported_roots(tree, resolved):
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
            and _is_wall_clock_call(node, resolved)
        ):
            violations.append(
                f"FAIL {rel_path}:{node.lineno}: wall-clock call in pure derivation module"
            )
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if (rel_path, node.name) in TYPE_ADAPTER_ALLOWLIST:
                continue
            for child in ast.walk(node):
                if isinstance(child, ast.Call) and _is_type_adapter_call(
                    child, resolved
                ):
                    violations.append(
                        f"FAIL {rel_path}:{child.lineno}: TypeAdapter instantiated inside function {node.name!r}; hoist to module scope"
                    )
    return violations


def analyze_file(path: Path) -> FileMetrics:
    rel_path = path.relative_to(ROOT).as_posix()
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text, filename=rel_path)
    aliases = _collect_aliases(tree)
    branches = count_branches(tree)
    any_refs = count_any_refs(tree, aliases)
    max_cc = 0
    max_cc_fn = ""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            cc = 1 + count_branches(node)
            if cc > max_cc:
                max_cc = cc
                max_cc_fn = node.name
    violations = tuple(_check_ast_rules(rel_path, tree, aliases))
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
