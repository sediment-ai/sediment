# SPDX-License-Identifier: AGPL-3.0-or-later
"""Unit tests for the deterministic AI-lint and package-boundary gate."""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "check_ai_lint.py"
_SPEC = importlib.util.spec_from_file_location("check_ai_lint", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MODULE = importlib.util.module_from_spec(_SPEC)
sys.modules["check_ai_lint"] = _MODULE
_SPEC.loader.exec_module(_MODULE)


def _check(rel_path: str, source: str) -> list[str]:
    return _MODULE._check_ast_rules(rel_path, ast.parse(source, filename=rel_path))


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
    export_violations = _check(
        "packages/export/sediment_export/ok.py",
        "import boto3\n",
    )
    assert len(core_violations) == 1
    assert "cloud SDK" in core_violations[0]
    assert export_violations == []


def test_wall_clock_banned_in_pure_derive_only() -> None:
    bad = _check(
        "packages/derive/sediment_derive/attribution.py",
        "from datetime import datetime\ndef f():\n    return datetime.now()\n",
    )
    excluded = _check(
        "packages/derive/sediment_derive/gc.py",
        "import time\ndef f():\n    return time.time()\n",
    )
    assert len(bad) == 1
    assert "wall-clock" in bad[0]
    assert excluded == []


def test_uncached_inner_type_adapter_rejected_but_cached_allowed() -> None:
    bad = _check(
        "packages/core/sediment_core/bad.py",
        "from pydantic import TypeAdapter\ndef f(x):\n    return TypeAdapter(int).validate_python(x)\n",
    )
    cached = _check(
        "packages/core/sediment_core/ok.py",
        "from functools import lru_cache\nfrom pydantic import TypeAdapter\n@lru_cache(maxsize=8)\ndef f(t):\n    return TypeAdapter(t)\n",
    )
    hoisted = _check(
        "packages/core/sediment_core/ok.py",
        "from pydantic import TypeAdapter\n_A = TypeAdapter(int)\n",
    )
    assert len(bad) == 1
    assert "TypeAdapter" in bad[0]
    assert cached == []
    assert hoisted == []


def test_repo_passes_ai_lint_gate() -> None:
    assert _MODULE.main([]) == 0
