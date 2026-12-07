# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pin the duplicate-function body checker."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

from check_duplicate_functions import (
    DEFAULT_BASELINE,
    MIN_BODY_LINES,
    FunctionLocation,
    body_hash,
    collect_functions,
    find_duplicate_groups,
    format_failure,
    load_baseline,
    main,
    unbaselined_groups,
)

REPO_ROOT = Path(__file__).parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check_duplicate_functions.py"

_LONG_BODY = """
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for key in sorted(value) for text in leaves(value[key])]
    if isinstance(value, list):
        return [text for item in value for text in leaves(item)]
    return []
"""


def test_renamed_locals_and_recursive_name_still_match() -> None:
    left = f"def leaves(value):\n{_LONG_BODY}"
    right = (
        "def string_leaves(payload):\n"
        "    if payload is None:\n"
        "        return []\n"
        "    if isinstance(payload, str):\n"
        "        return [payload]\n"
        "    if isinstance(payload, dict):\n"
        "        return [\n"
        "            text\n"
        "            for key in sorted(payload)\n"
        "            for text in string_leaves(payload[key])\n"
        "        ]\n"
        "    if isinstance(payload, list):\n"
        "        return [text for item in payload for text in string_leaves(item)]\n"
        "    return []\n"
    )
    left_fn = collect_functions(left, "a.py", min_body_lines=MIN_BODY_LINES)[0]
    right_fn = collect_functions(right, "b.py", min_body_lines=MIN_BODY_LINES)[0]
    assert left_fn[0] == right_fn[0]


def test_short_bodies_are_ignored() -> None:
    source = "def tiny(x):\n    return x + 1\n"
    assert collect_functions(source, "a.py", min_body_lines=MIN_BODY_LINES) == []


def test_baseline_suppresses_known_group_only() -> None:
    groups = [
        [
            FunctionLocation("a.py", "one", 1),
            FunctionLocation("b.py", "two", 1),
        ],
        [
            FunctionLocation("c.py", "three", 1),
            FunctionLocation("d.py", "four", 1),
        ],
    ]
    baseline = [frozenset({"a.py::one", "b.py::two"})]
    failures = unbaselined_groups(groups, baseline)
    assert len(failures) == 1
    assert {item.key for item in failures[0]} == {"c.py::three", "d.py::four"}


def test_failure_message_names_both_locations_and_import_guidance() -> None:
    message = format_failure(
        [
            FunctionLocation("pkg/a.py", "helper", 10),
            FunctionLocation("pkg/b.py", "helper_copy", 20),
        ]
    )
    assert "pkg/a.py:10::helper" in message
    assert "pkg/b.py:20::helper_copy" in message
    assert "import the existing helper" in message


def test_repository_passes_with_committed_baseline() -> None:
    assert DEFAULT_BASELINE.is_file()
    assert load_baseline(DEFAULT_BASELINE)
    assert main([]) == 0


def test_empty_baseline_flags_residual_sim_loaders() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--baseline", "/dev/null"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "_load_sibling" in result.stderr
    assert "import the existing helper" in result.stderr


def test_find_duplicate_groups_reports_copied_helpers(tmp_path: Path) -> None:
    first = (
        "def helper(items):\n"
        "    out = []\n"
        "    for item in items:\n"
        "        if item is None:\n"
        "            continue\n"
        "        if isinstance(item, str):\n"
        "            out.append(item.strip())\n"
        "            continue\n"
        "        out.append(str(item))\n"
        "    return out\n"
    )
    second = first.replace("helper", "other").replace("items", "values")
    groups = find_duplicate_groups(
        [("one.py", first), ("two.py", second)],
        min_body_lines=MIN_BODY_LINES,
    )
    assert len(groups) == 1
    assert {location.qualname for location in groups[0]} == {"helper", "other"}


def test_body_hash_stable_for_identical_ast() -> None:
    import ast

    source = f"def leaves(value):\n{_LONG_BODY}"
    fn = ast.parse(source).body[0]
    assert isinstance(fn, ast.FunctionDef)
    assert body_hash(fn, min_body_lines=MIN_BODY_LINES) == body_hash(
        fn, min_body_lines=MIN_BODY_LINES
    )


def test_exception_alias_rename_still_matches() -> None:
    left = (
        "def parse(text):\n"
        "    try:\n"
        "        return int(text)\n"
        "    except ValueError as err:\n"
        "        if str(err):\n"
        "            return 0\n"
        "        return -1\n"
        "    return 1\n"
    )
    right = left.replace("err", "exc").replace("parse", "read")
    left_hash, left_loc = collect_functions(left, "a.py", min_body_lines=7)[0]
    right_hash, right_loc = collect_functions(right, "b.py", min_body_lines=7)[0]
    assert left_hash == right_hash
    assert left_loc.qualname == "parse"
    assert right_loc.qualname == "read"


def test_nested_scope_binding_does_not_rename_outer_callee() -> None:
    left = (
        "def run(items):\n"
        "    def helper(item):\n"
        "        return item\n"
        "    out = []\n"
        "    for item in items:\n"
        "        if item is None:\n"
        "            continue\n"
        "        out.append(helper(item))\n"
        "        out.append(other(item))\n"
        "    if not out:\n"
        "        return []\n"
        "    return out\n"
    )
    right = (
        "def run(items):\n"
        "    def helper(item):\n"
        "        return item\n"
        "    out = []\n"
        "    for item in items:\n"
        "        if item is None:\n"
        "            continue\n"
        "        out.append(helper(item))\n"
        "        out.append(distinct(item))\n"
        "    if not out:\n"
        "        return []\n"
        "    return out\n"
    )
    left_hash = collect_functions(left, "a.py", min_body_lines=7)[0][0]
    right_hash = collect_functions(right, "b.py", min_body_lines=7)[0][0]
    assert left_hash != right_hash


def test_qualname_keeps_nested_class_and_function_scopes() -> None:
    source = (
        "class Outer:\n"
        "    class Inner:\n"
        "        def method(self, value):\n"
        "            def nested(item):\n"
        "                if item is None:\n"
        "                    return []\n"
        "                if isinstance(item, str):\n"
        "                    return [item]\n"
        "                if isinstance(item, list):\n"
        "                    return [part for part in item]\n"
        "                return [str(item)]\n"
        "            return nested(value)\n"
    )
    entries = collect_functions(source, "mod.py", min_body_lines=7)
    qualnames = {location.qualname for _, location in entries}
    assert "Outer.Inner.method.nested" in qualnames


def test_short_wrapper_with_long_nested_helper_is_not_hashed() -> None:
    source = (
        "def factory(value):\n"
        "    def helper(item):\n"
        "        if item is None:\n"
        "            return []\n"
        "        if isinstance(item, str):\n"
        "            return [item]\n"
        "        if isinstance(item, list):\n"
        "            return [part for part in item]\n"
        "        return [str(item)]\n"
        "    return helper(value)\n"
    )
    entries = collect_functions(source, "a.py", min_body_lines=MIN_BODY_LINES)
    assert {location.qualname for _, location in entries} == {"factory.helper"}


def test_lambda_parameter_rename_still_matches() -> None:
    left = (
        "def apply(items):\n"
        "    mapped = list(map(lambda item: item.strip(), items))\n"
        "    kept = [row for row in mapped if row]\n"
        "    if not kept:\n"
        "        return []\n"
        "    if len(kept) == 1:\n"
        "        return kept\n"
        "    return kept[:3]\n"
    )
    right = (
        "def apply(values):\n"
        "    mapped = list(map(lambda value: value.strip(), values))\n"
        "    kept = [row for row in mapped if row]\n"
        "    if not kept:\n"
        "        return []\n"
        "    if len(kept) == 1:\n"
        "        return kept\n"
        "    return kept[:3]\n"
    )
    left_hash = collect_functions(left, "a.py", min_body_lines=MIN_BODY_LINES)[0][0]
    right_hash = collect_functions(right, "b.py", min_body_lines=MIN_BODY_LINES)[0][0]
    assert left_hash == right_hash


def test_lambda_default_keeps_enclosing_scope_name() -> None:
    left = (
        "def apply(items):\n"
        "    mapped = [(lambda x=x: x)(item) for item in items]\n"
        "    kept = [row for row in mapped if row]\n"
        "    if not kept:\n"
        "        return []\n"
        "    if len(kept) == 1:\n"
        "        return kept\n"
        "    return kept[:3]\n"
    )
    right = (
        "def apply(items):\n"
        "    mapped = [(lambda y=y: y)(item) for item in items]\n"
        "    kept = [row for row in mapped if row]\n"
        "    if not kept:\n"
        "        return []\n"
        "    if len(kept) == 1:\n"
        "        return kept\n"
        "    return kept[:3]\n"
    )
    left_hash = collect_functions(left, "a.py", min_body_lines=MIN_BODY_LINES)[0][0]
    right_hash = collect_functions(right, "b.py", min_body_lines=MIN_BODY_LINES)[0][0]
    assert left_hash != right_hash
