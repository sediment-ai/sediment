# SPDX-License-Identifier: AGPL-3.0-or-later
"""Architectural boundary, determinism, TypeAdapter-hoisting, and Any-budget gate."""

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

# Keeps explicit Any references bounded until a static type checker runs in CI.
ANY_REF_BUDGET = 21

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

_CLOCK_CALLS = frozenset(
    {
        "time.time",
        "time.time_ns",
        "time.monotonic",
        "time.monotonic_ns",
        "datetime.date.today",
        "datetime.datetime.today",
        "datetime.datetime.now",
        "datetime.datetime.utcnow",
    }
)

TYPE_ADAPTER_ALLOWLIST: frozenset[tuple[str, str]] = frozenset(
    {
        ("packages/core/sediment_core/evidence.py", "_class_adapter"),
        ("packages/core/sediment_core/evidence.py", "_adapter_for"),
    }
)


@dataclass(frozen=True)
class FileMetrics:
    rel_path: str
    any_refs: int
    violations: tuple[str, ...]


@dataclass(frozen=True)
class _ImportAliases:
    modules: dict[str, str]
    symbols: dict[str, tuple[str, str]]
    aliased_any_names: frozenset[str]


def _alias_module(alias: ast.alias) -> tuple[str, str]:
    """Return the bound name and the module that name refers to.

    ``import pkg.sub`` binds ``pkg`` to the package. ``import pkg.sub as leaf``
    binds ``leaf`` to the submodule, which is not that package.
    """
    root = alias.name.split(".")[0]
    local = alias.asname or root
    if alias.asname and "." in alias.name:
        return local, alias.name
    return local, root


def _collect_aliases(tree: ast.AST) -> _ImportAliases:
    modules: dict[str, str] = {}
    symbols: dict[str, tuple[str, str]] = {}
    aliased_any: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local, module = _alias_module(alias)
                modules[local] = module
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
    target = node.args[0].value
    func = node.func
    if isinstance(func, ast.Name):
        if func.id == "__import__":
            return target
        if aliases.symbols.get(func.id) == ("importlib", "import_module"):
            return target
        return None
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and aliases.modules.get(func.value.id) == "importlib"
        and func.attr in {"import_module", "__import__"}
    ):
        return target
    return None


def _is_wall_clock_call(node: ast.Call, bindings: dict[str, str | None]) -> bool:
    target = node.func
    attrs = []
    while isinstance(target, ast.Attribute):
        attrs.append(target.attr)
        target = target.value
    if not isinstance(target, ast.Name):
        return False
    if target.id not in bindings:
        # Preserve the original bare-name checks for unresolved references.
        return ".".join([target.id, *reversed(attrs)]) in {
            "datetime.now",
            "datetime.utcnow",
            "time.time",
            "time.monotonic",
        }
    binding = bindings[target.id]
    return binding is not None and ".".join([binding, *reversed(attrs)]) in _CLOCK_CALLS


class _ClockVisitor(ast.NodeVisitor):
    """Resolve clock imports within a single lexical scope."""

    def __init__(self, bindings: dict[str, str | None]) -> None:
        self.bindings = bindings.copy()
        self.lines: list[int] = []
        self.functions: list[ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda] = []

    def scan(self, body: list[ast.stmt] | ast.expr) -> list[int]:
        if isinstance(body, ast.expr):
            self.visit(body)
        else:
            for statement in body:
                self.visit(statement)
        # Functions can reference imports later in the enclosing body.
        for function in self.functions:
            child = _ClockVisitor(self.bindings)
            for arg in ast.iter_child_nodes(function.args):
                if isinstance(arg, ast.arg):
                    child.bindings[arg.arg] = None
            self.lines.extend(child.scan(function.body))
        return self.lines

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            local, module = _alias_module(alias)
            self.bindings[local] = module

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            self.bindings[alias.asname or alias.name] = (
                f"{node.module}.{alias.name}" if not node.level else None
            )

    def visit_FunctionDef(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda
    ) -> None:
        # Defaults, annotations and decorators execute in the enclosing scope.
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, ast.stmt) and child is not node.body:
                self.visit(child)
        self.functions.append(node)

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_Lambda = visit_FunctionDef

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        # Methods close over the enclosing function or module, not the class.
        outer = self.bindings
        self.bindings = outer.copy()
        self.generic_visit(node)
        self.bindings = outer

    def visit_Call(self, node: ast.Call) -> None:
        if _is_wall_clock_call(node, self.bindings):
            self.lines.append(node.lineno)
        self.generic_visit(node)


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


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _enclosing_callable(
    node: ast.AST, parents: dict[ast.AST, ast.AST]
) -> ast.AST | None:
    current = parents.get(node)
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            return current
        current = parents.get(current)
    return None


def _type_adapter_violations(
    rel_path: str, tree: ast.AST, aliases: _ImportAliases
) -> list[str]:
    parents = _parents(tree)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_type_adapter_call(node, aliases):
            continue
        owner = _enclosing_callable(node, parents)
        if isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if (rel_path, owner.name) in TYPE_ADAPTER_ALLOWLIST:
                continue
            where = f"function {owner.name!r}"
        elif isinstance(owner, ast.Lambda):
            where = "lambda"
        else:
            continue
        violations.append(
            f"FAIL {rel_path}:{node.lineno}: TypeAdapter instantiated inside "
            f"{where}; hoist to module scope"
        )
    return violations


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
    forbidden = FORBIDDEN_IMPORTS[owner] if owner is not None else frozenset()
    allows_cloud_sdk = "sediment_export" in Path(rel_path).parts
    for lineno, root in _imported_roots(tree, resolved):
        if root in forbidden:
            violations.append(
                f"FAIL {rel_path}:{lineno}: boundary violation: {owner} cannot import {root}"
            )
        if root in CLOUD_SDK_ROOTS and not allows_cloud_sdk:
            violations.append(
                f"FAIL {rel_path}:{lineno}: cloud SDK {root!r} restricted to packages/export"
            )

    is_derive = rel_path.startswith("packages/derive/sediment_derive/") and (
        Path(rel_path).name not in DERIVE_WALL_CLOCK_EXCLUDED
    )
    if is_derive and isinstance(tree, ast.Module):
        for line in sorted(_ClockVisitor({}).scan(tree.body)):
            violations.append(
                f"FAIL {rel_path}:{line}: wall-clock call in pure derivation module"
            )
    violations.extend(_type_adapter_violations(rel_path, tree, resolved))
    return violations


def analyze_file(path: Path) -> FileMetrics:
    rel_path = path.relative_to(ROOT).as_posix()
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text, filename=rel_path)
    aliases = _collect_aliases(tree)
    return FileMetrics(
        rel_path=rel_path,
        any_refs=count_any_refs(tree, aliases),
        violations=tuple(_check_ast_rules(rel_path, tree, aliases)),
    )


def iter_python_files(roots: tuple[str, ...], checkout: Path = ROOT) -> list[Path]:
    files: list[Path] = []
    for root in roots:
        base = checkout / root
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.py")):
            if {"tests", "alembic", "fixtures"}.intersection(
                path.relative_to(checkout).parts
            ):
                continue
            files.append(path)
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", action="store_true", help="print summary metrics")
    args = parser.parse_args(argv)

    prod_metrics = [analyze_file(path) for path in iter_python_files(PROD_ROOTS)]
    prod_any = sum(item.any_refs for item in prod_metrics)

    failures: list[str] = []
    for item in prod_metrics:
        failures.extend(item.violations)
    if prod_any > ANY_REF_BUDGET:
        failures.append(f"FAIL prod Any budget: {prod_any} exceeds {ANY_REF_BUDGET}")

    if args.report or failures:
        print(f"metrics: prod_any={prod_any}/{ANY_REF_BUDGET}")

    for line in failures:
        print(line, file=sys.stderr)
    if failures:
        print(f"{len(failures)} architectural-lint failure(s)", file=sys.stderr)
        return 1
    print("OK: package boundary, determinism, TypeAdapter, and Any checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
