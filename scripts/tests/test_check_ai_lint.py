# SPDX-License-Identifier: AGPL-3.0-or-later
"""Unit tests for the deterministic AI-lint and package-boundary gate."""

from __future__ import annotations

import ast

import pytest

from scripts import check_ai_lint, check_cli


def _check(rel_path: str, source: str) -> list[str]:
    return check_ai_lint._check_ast_rules(
        rel_path, ast.parse(source, filename=rel_path)
    )


def _any_count(source: str) -> int:
    return check_ai_lint.count_any_refs(ast.parse(source))


def test_boundary_violation_rejected() -> None:
    violations = _check(
        "packages/core/sediment_core/bad.py",
        "import sediment_export\n",
    )
    assert len(violations) == 1
    assert "boundary violation" in violations[0]


def test_cloud_sdk_restricted_to_export() -> None:
    core_violations = _check(
        "packages/core/sediment_core/bad.py",
        "import boto3\n",
    )
    cli_violations = _check(
        "cli/sediment_cli/bad.py",
        "import boto3\n",
    )
    api_violations = _check(
        "apps/api/sediment_api/bad.py",
        "import boto3\n",
    )
    export_violations = _check(
        "packages/export/sediment_export/ok.py",
        "import boto3\n",
    )
    assert len(core_violations) == 1
    assert "cloud SDK" in core_violations[0]
    assert len(cli_violations) == 1 and "cloud SDK" in cli_violations[0]
    assert len(api_violations) == 1 and "cloud SDK" in api_violations[0]
    assert export_violations == []


def test_dynamic_import_bypasses_rejected() -> None:
    direct = _check(
        "packages/core/sediment_core/bad.py",
        'import importlib\nimportlib.import_module("boto3")\n',
    )
    aliased = _check(
        "packages/core/sediment_core/bad.py",
        'from importlib import import_module as im\nim("boto3.session")\n',
    )
    builtin = _check(
        "packages/core/sediment_core/bad.py",
        '__import__("sediment_export")\n',
    )
    assert len(direct) == 1 and "cloud SDK" in direct[0]
    assert len(aliased) == 1 and "cloud SDK" in aliased[0]
    assert len(builtin) == 1 and "boundary violation" in builtin[0]


def test_dotted_importlib_import_module_is_a_cloud_sdk_import() -> None:
    violations = _check(
        "packages/core/sediment_core/bad.py",
        'import importlib.util\nimportlib.import_module("boto3")\n',
    )
    assert len(violations) == 1 and "cloud SDK" in violations[0]


def test_later_submodule_import_does_not_hide_importlib() -> None:
    violations = _check(
        "packages/core/sediment_core/bad.py",
        'import importlib\nimport importlib.util\nimportlib.import_module("boto3")\n',
    )
    assert len(violations) == 1 and "cloud SDK" in violations[0]


def test_importlib_dunder_import_is_a_cloud_sdk_import() -> None:
    violations = _check(
        "packages/core/sediment_core/bad.py",
        'import importlib.util\nimportlib.__import__("boto3")\n',
    )
    assert len(violations) == 1 and "cloud SDK" in violations[0]


def test_submodule_alias_is_not_the_package_root() -> None:
    violations = _check(
        "packages/core/sediment_core/bad.py",
        'import importlib.util as util\nutil.import_module("boto3")\n',
    )
    assert violations == []


@pytest.mark.parametrize(
    ("module", "symbol", "suffix"),
    [
        ("datetime", "date", ".today"),
        ("datetime", "datetime", ".today"),
        ("datetime", "datetime", ".now"),
        ("datetime", "datetime", ".utcnow"),
        ("time", "time", ""),
        ("time", "time_ns", ""),
        ("time", "monotonic", ""),
        ("time", "monotonic_ns", ""),
    ],
)
@pytest.mark.parametrize(
    ("statement", "target"),
    [
        ("import {module}", "{module}.{symbol}"),
        ("import {module} as mod", "mod.{symbol}"),
        ("from {module} import {symbol}", "{symbol}"),
        ("from {module} import {symbol} as alias", "alias"),
    ],
)
def test_wall_clock_diagnostic(
    module: str, symbol: str, suffix: str, statement: str, target: str
) -> None:
    path = "packages/derive/sediment_derive/attribution.py"
    statement = statement.format(module=module, symbol=symbol)
    target = target.format(module=module, symbol=symbol)
    source = f"{statement}\ndef f():\n    return {target}{suffix}()\n"
    assert _check(path, source) == [
        f"FAIL {path}:3: wall-clock call in pure derivation module"
    ]


@pytest.mark.parametrize(
    "path",
    [
        "packages/derive/sediment_derive/mirror.py",
        "packages/derive/sediment_derive/gc.py",
        "packages/capture/sediment_capture/otlp.py",
    ],
)
def test_wall_clock_allowed_outside_pure_derivations(path: str) -> None:
    found = _check(
        path,
        "import datetime as dt, time\n"
        "dt.date.today(), dt.datetime.today(), time.time(), time.time_ns(), time.monotonic_ns()\n",
    )
    assert found == []


def test_unrelated_clock_methods_allowed_in_pure_derivations() -> None:
    found = _check(
        "packages/derive/sediment_derive/attribution.py",
        "import calendar as cal\n"
        "from other import date, datetime, time, time_ns, monotonic_ns\n"
        "date.today(), datetime.today(), cal.date.today(), cal.datetime.today()\n"
        "time.time_ns(), time.monotonic_ns(), time_ns(), monotonic_ns()\n"
        "def f(obj):\n"
        "    return obj.today(), obj.time_ns(), obj.monotonic_ns()\n",
    )
    assert found == []


@pytest.mark.parametrize(
    ("clock_import", "other_import", "call"),
    [
        ("import time as t", "import other as t", "t.time_ns()"),
        ("from time import monotonic_ns as tick", "from other import tick", "tick()"),
        ("from datetime import date as D", "from other import D", "D.today()"),
    ],
)
def test_clock_aliases_are_local_to_each_function(
    clock_import: str, other_import: str, call: str
) -> None:
    path = "packages/derive/sediment_derive/attribution.py"
    for first, second, line in [
        (clock_import, other_import, 3),
        (other_import, clock_import, 6),
    ]:
        source = (
            f"def f():\n    {first}\n    return {call}\n"
            f"def g():\n    {second}\n    return {call}\n"
        )
        assert _check(path, source) == [
            f"FAIL {path}:{line}: wall-clock call in pure derivation module"
        ]


def test_parameters_shadow_clocks_only_in_their_body() -> None:
    path = "packages/derive/sediment_derive/attribution.py"
    source = (
        "from datetime import date\n"
        "from time import time_ns as tick\n"
        "import time as t\n"
        "def render(date=date.today()):\n"
        "    return date.today()\n"
        "async def read(*, t):\n"
        "    return t.monotonic_ns()\n"
        "callback = lambda tick: tick()\n"
        "def real():\n"
        "    return date.today(), tick(), t.monotonic_ns()\n"
    )
    assert _check(path, source) == [
        f"FAIL {path}:{line}: wall-clock call in pure derivation module"
        for line in (4, 10, 10, 10)
    ]


def test_nested_function_inherits_enclosing_clock_import() -> None:
    path = "packages/derive/sediment_derive/attribution.py"
    source = (
        "def outer():\n"
        "    import time as t\n"
        "    def inner(): return t.time_ns()\n"
        "    def unrelated(t): return t.time_ns()\n"
        "    return inner, unrelated\n"
    )
    assert _check(path, source) == [
        f"FAIL {path}:3: wall-clock call in pure derivation module"
    ]


def test_class_imports_do_not_leak_into_methods() -> None:
    path = "packages/derive/sediment_derive/attribution.py"
    source = (
        "class Example:\n"
        "    import other as t\n"
        "    value = t.time_ns()\n"
        "    def read(self): return t.time_ns()\n"
        "import time as t\n"
    )
    assert _check(path, source) == [
        f"FAIL {path}:4: wall-clock call in pure derivation module"
    ]


def test_clock_reimport_does_not_hide_earlier_calls() -> None:
    path = "packages/derive/sediment_derive/attribution.py"
    source = "import time as t\nt.time_ns()\nfrom other import t\nt.time_ns()\n"
    assert _check(path, source) == [
        f"FAIL {path}:2: wall-clock call in pure derivation module"
    ]


def test_any_counting_catches_aliases_and_attribute_access() -> None:
    assert (
        _any_count("from typing import Any as X\ndef f(v: X) -> X:\n    return v\n")
        == 2
    )
    assert _any_count("from typing import Any as X\n") == 1
    assert _any_count("import typing\ndef f(v: typing.Any) -> None:\n    pass\n") == 1
    assert _any_count("import typing as t\ndef f(v: t.Any) -> None:\n    pass\n") == 1
    assert (
        _any_count("import typing.io\ndef f(v: typing.Any) -> None:\n    pass\n") == 1
    )
    assert (
        _any_count(
            "import typing\nimport typing.io\ndef f(v: typing.Any) -> None:\n    pass\n"
        )
        == 1
    )


def test_inner_type_adapter_rejected_including_lru_cache_and_aliases() -> None:
    bad = _check(
        "packages/core/sediment_core/bad.py",
        "from pydantic import TypeAdapter\ndef f(x):\n    return TypeAdapter(int).validate_python(x)\n",
    )
    lru_bypass = _check(
        "packages/core/sediment_core/bad.py",
        "from functools import lru_cache\nfrom pydantic import TypeAdapter\n@lru_cache(maxsize=8)\ndef f(t):\n    return TypeAdapter(t)\n",
    )
    aliased = _check(
        "packages/core/sediment_core/bad.py",
        "from pydantic import TypeAdapter as TA\ndef f(x):\n    return TA(int).validate_python(x)\n",
    )
    attr = _check(
        "packages/core/sediment_core/bad.py",
        "import pydantic as p\ndef f(x):\n    return p.TypeAdapter(int).validate_python(x)\n",
    )
    allowlisted = _check(
        "packages/core/sediment_core/evidence.py",
        "from pydantic import TypeAdapter\ndef _adapter_for(contract):\n    return TypeAdapter(contract)\n",
    )
    hoisted = _check(
        "packages/core/sediment_core/ok.py",
        "from pydantic import TypeAdapter\n_A = TypeAdapter(int)\n",
    )
    dotted = _check(
        "packages/core/sediment_core/bad.py",
        "import pydantic.dataclasses\n"
        "def f(x):\n"
        "    return pydantic.TypeAdapter(int).validate_python(x)\n",
    )
    module_lambda = _check(
        "packages/core/sediment_core/bad.py",
        "from pydantic import TypeAdapter\n"
        "_load = lambda value: TypeAdapter(int).validate_python(value)\n",
    )
    submodule_alias = _check(
        "packages/core/sediment_core/ok.py",
        "import pydantic.dataclasses as dc\n"
        "def f(x):\n"
        "    return dc.TypeAdapter(int).validate_python(x)\n",
    )
    for found in (bad, lru_bypass, aliased, attr, dotted, module_lambda):
        assert len(found) == 1 and "TypeAdapter" in found[0]
    assert "lambda" in module_lambda[0]
    assert allowlisted == []
    assert hoisted == []
    assert submodule_alias == []


def test_repo_passes_ai_lint_gate() -> None:
    assert check_ai_lint.main([]) == 0


def test_cli_complexity_follows_moves_without_granting_copies_a_budget(tmp_path):
    # Checkout ancestors must not count as excluded source directories.
    root = tmp_path / "tests" / "repo"
    package = root / check_cli.CLI
    package.mkdir(parents=True)
    original = package / "original.py"
    moved = package / "moved.py"
    branch = "    if x: return x\n"
    source = "def decide(x):\n" + branch * 11
    original.write_text(source)
    base = check_cli.measure(root)

    def failures():
        return list(check_cli.regressions(base, check_cli.measure(root)))

    original.rename(moved)
    assert failures() == []
    moved.write_text(source + branch)
    assert failures() == [
        "'cli/sediment_cli/moved.py':1 decide C901 base 12 -> 13 (+1)"
    ]
    moved.write_text(source.removesuffix(branch))
    assert failures() == []
    original.write_text(source)
    assert "new function limit 10 -> 11" in failures()[0]


def test_cli_ambiguous_moves_cannot_inherit_complexity_by_definition_order(tmp_path):
    package = tmp_path / check_cli.CLI
    package.mkdir(parents=True)
    original = package / "original.py"
    definition = "    def decide(x):\n" + "        if x: return x\n" * 11
    original.write_text(f"if flag:\n{definition}else:\n{definition}")
    base = check_cli.measure(tmp_path)
    assert not list(check_cli.regressions(base, base))

    original.rename(package / "moved.py")
    failures = list(check_cli.regressions(base, check_cli.measure(tmp_path)))
    assert len(failures) == 2
    assert all("new function limit 10 -> 12 (+2)" in failure for failure in failures)
