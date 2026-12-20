# SPDX-License-Identifier: AGPL-3.0-or-later
"""Locate the generated perf seed catalog.

The catalog is rebuilt from a fixed seed on every clean run and written to a
gitignored results path. It is not a tracked fixture.
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def catalog_path() -> Path:
    """Return the generated catalog path for this process."""
    explicit = os.environ.get("PERF_CATALOG_PATH", "").strip()
    if explicit:
        return Path(explicit)
    results = os.environ.get("PERF_RESULTS_DIR", "").strip()
    if results:
        return Path(results) / "seed_catalog.json"
    return ROOT / "results" / "seed_catalog.json"
