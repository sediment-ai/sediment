# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pin the dead module-level symbol checker."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

from check_dead_symbols import (
    ROOT,
    collect_definitions,
    collect_doc_symbols,
    collect_references,
    find_dead_symbols,
    main,
)

REPO_ROOT = Path(__file__).parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check_dead_symbols.py"


def test_collect_definitions_finds_upper_and_private_functions():
    source = (
        "USED = 1\n"
        "DEAD_CONST = 2\n"
        "_DEAD_PRIVATE = 3\n"
        "def _dead_helper():\n"
        "    return USED\n"
        "def public_ok():\n"
        "    return DEAD_CONST\n"
    )
    names = {(item.name, item.kind) for item in collect_definitions("mod.py", source)}
    assert ("USED", "constant") in names
    assert ("DEAD_CONST", "constant") in names
    assert ("_DEAD_PRIVATE", "constant") in names
    assert ("_dead_helper", "function") in names
    assert ("public_ok", "function") not in names


def test_collect_references_reads_loads_attrs_imports_and_all():
    source = (
        "from pkg import IMPORTED\n"
        "value = IMPORTED\n"
        "other.ATTR\n"
        "__all__ = ['EXPORTED']\n"
    )
    refs = collect_references(source)
    assert "IMPORTED" in refs
    assert "ATTR" in refs
    assert "EXPORTED" in refs


def test_find_dead_symbols_flags_unused_and_keeps_docs_and_tests(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "tests").mkdir()
    (root / "docs").mkdir()
    (root / ".git").mkdir()

    (root / "pkg" / "mod.py").write_text(
        "LIVE = 1\n"
        "DOCUMENTED = 2\n"
        "TEST_PINNED = 3\n"
        "DEAD_CONST = 4\n"
        "_DEAD_UPPER = 5\n"
        "def _dead_helper():\n"
        "    return None\n"
        "def _used_helper():\n"
        "    return LIVE\n"
        "def caller():\n"
        "    return _used_helper()\n",
        encoding="utf-8",
    )
    (root / "pkg" / "tests" / "test_mod.py").write_text(
        "from pkg.mod import TEST_PINNED, _dead_helper\n"
        "assert TEST_PINNED\n"
        "assert _dead_helper\n",
        encoding="utf-8",
    )
    (root / "docs" / "note.md").write_text(
        "See `mod.py::DOCUMENTED`.\n",
        encoding="utf-8",
    )

    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "add", "pkg/mod.py", "pkg/tests/test_mod.py", "docs/note.md"],
        cwd=root,
        check=True,
        capture_output=True,
    )

    monkeypatch.setattr("check_dead_symbols.ROOT", root)
    dead = {
        item.name
        for item in find_dead_symbols(
            [
                root / "pkg" / "mod.py",
                root / "pkg" / "tests" / "test_mod.py",
            ],
            root=root,
        )
    }
    assert "DEAD_CONST" in dead
    assert "_DEAD_UPPER" in dead
    assert "_dead_helper" in dead
    assert "LIVE" not in dead
    assert "DOCUMENTED" not in dead
    assert "TEST_PINNED" not in dead
    assert "_used_helper" not in dead
    assert collect_doc_symbols(root) == {"DOCUMENTED"}


def test_repository_passes():
    assert main([]) == 0


def test_script_entrypoint_matches_main():
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "OK:" in result.stdout
    assert SCRIPT.relative_to(ROOT).as_posix() == "scripts/check_dead_symbols.py"
