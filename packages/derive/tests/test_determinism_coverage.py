# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every public ``derive_*_result`` entrypoint must ship a shuffle/determinism test.

AGENTS.md house rule: Derivations are pure functions of (Facts, policy) and
must not depend on ingest order. This meta-test fails when a new
``derive_*_result`` lands without a shuffled-input identity test under
``packages/derive/tests/``.
"""

from __future__ import annotations

import ast
from pathlib import Path

import sediment_derive

TESTS = Path(__file__).resolve().parent

# Filename stem → public derive_*_result that the file's shuffle/determinism
# tests cover. Update when adding an entrypoint or renaming its suite.
# derive_attribution_share_result is covered via the derive_attribution_share
# wrapper in test_attribution_share.py (same Result type).
COVERAGE: dict[str, frozenset[str]] = {
    "test_compute_timing.py": frozenset({"derive_compute_timing_result"}),
    "test_attribution_share.py": frozenset({"derive_attribution_share_result"}),
    "test_derive_attribution.py": frozenset({"derive_attribution_result"}),
    "test_ci_resolution.py": frozenset({"derive_ci_resolution_result"}),
    "test_survival.py": frozenset({"derive_fate_result"}),
    "test_merge_retention.py": frozenset({"derive_merge_retention_result"}),
    "test_recovery.py": frozenset({"derive_recovery_result"}),
    "test_rollout.py": frozenset({"derive_rollout_result"}),
}

_DETERMINISM_MARKERS = (
    "shuffl",
    "determin",
    "ingest_order",
    "insertion_order",
    "permutation",
)


def _public_derive_results() -> set[str]:
    return {
        name
        for name in sediment_derive.__all__
        if name.startswith("derive_") and name.endswith("_result")
    }


def _test_function_names(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("test_")
    ]


def test_every_public_derive_result_has_named_coverage() -> None:
    public = _public_derive_results()
    covered = set().union(*COVERAGE.values()) if COVERAGE else set()
    missing = sorted(public - covered)
    extra = sorted(covered - public)
    assert not missing, (
        "public derive_*_result without a COVERAGE mapping: " + ", ".join(missing)
    )
    assert not extra, "COVERAGE names entrypoints that are not public: " + ", ".join(
        extra
    )


def test_coverage_files_declare_shuffle_or_determinism_tests() -> None:
    for filename, entrypoints in sorted(COVERAGE.items()):
        path = TESTS / filename
        assert path.is_file(), f"missing coverage suite {filename}"
        names = _test_function_names(path)
        marked = [
            name
            for name in names
            if any(marker in name.lower() for marker in _DETERMINISM_MARKERS)
        ]
        assert marked, (
            f"{filename} covers {sorted(entrypoints)} but has no test_* name "
            f"containing {_DETERMINISM_MARKERS}"
        )
