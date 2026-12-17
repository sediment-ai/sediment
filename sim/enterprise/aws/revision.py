# SPDX-License-Identifier: AGPL-3.0-or-later
"""One fixed root-owned image checkout. Ignore user and system Git configuration."""

import os
from pathlib import Path
import subprocess

ROOT = Path("/opt/sediment")


def revision():
    if os.geteuid() == 0 or Path.cwd() != ROOT:
        raise ValueError("wrong benchmark user or directory")
    for path in (ROOT.parent, ROOT, ROOT / ".git"):
        if (
            path.is_symlink()
            or not path.is_dir()
            or path.stat().st_uid != 0
            or path.stat().st_mode & 0o022
        ):
            raise ValueError("untrusted image checkout")
    return checked_head(ROOT)


def checked_head(root):
    env = dict(
        PATH="/usr/bin:/bin",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_TEST_ASSUME_DIFFERENT_OWNER="1",
        GIT_OPTIONAL_LOCKS="0",
    )
    command = [
        "git",
        "-c",
        "safe.directory=",
        "-c",
        f"safe.directory={root}",
        "-C",
        str(root),
    ]
    if subprocess.check_output(
        [*command, "status", "--porcelain", "--untracked-files=all"], env=env
    ):
        raise ValueError("dirty image")
    return subprocess.check_output(
        [*command, "rev-parse", "HEAD"], env=env, text=True
    ).strip()


if __name__ == "__main__":
    print(revision())
