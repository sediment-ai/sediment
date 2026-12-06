# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pin the minimal-comments checker (CONTRIBUTING.md ground rules)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

from check_comments import (  # noqa: E402
    COMMENTS_BUDGET,
    ROOT,
    _should_skip,
    is_excuse,
    iter_code_files,
    main,
)

REPO_ROOT = Path(__file__).parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check_comments.py"


def test_excuse_patterns():
    assert is_excuse("# TODO: wire this up")
    assert is_excuse("# FIXME later")
    assert is_excuse("# workaround for flaky CI")
    assert is_excuse("# for now just skip")
    assert is_excuse("# best-effort: swallow and continue")
    assert is_excuse("# ponytail: skip until we invent pairing")
    assert is_excuse("# ponytail: workaround for flaky CI")
    assert is_excuse("# ponytail: TODO wire the fallback")
    assert not is_excuse("# SPDX-License-Identifier: AGPL-3.0-or-later")
    assert not is_excuse(
        "# ponytail: fixed rename limit; promote to policy if repos need it"
    )
    assert not is_excuse("# noqa: E402")


def test_skip_dirs_are_relative_to_repo_root(tmp_path, monkeypatch):
    # An absolute ancestor named "docs" must not disable the whole scan.
    fake_root = tmp_path / "docs" / "sediment"
    fake_root.mkdir(parents=True)
    (fake_root / "pkg").mkdir()
    target = fake_root / "pkg" / "mod.py"
    target.write_text("# hello\n", encoding="utf-8")
    monkeypatch.setattr("check_comments.ROOT", fake_root)
    assert not _should_skip(target)
    assert _should_skip(fake_root / "docs" / "page.py")


def test_repository_passes_at_budget():
    assert main([]) == 0


def test_budget_constant_matches_checker_default():
    assert COMMENTS_BUDGET > 0
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--budget", "0"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "comment density" in result.stderr


def test_iter_code_files_stays_inside_git_tracked_set():
    tracked = {path.relative_to(ROOT).as_posix() for path in iter_code_files()}
    assert "scripts/check_comments.py" in tracked
    assert not any(path.startswith("docs/") for path in tracked)
