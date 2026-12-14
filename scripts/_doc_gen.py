# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared output-sync and Markdown formatting helpers for docs generators."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def display_path(path: Path, root: Path = REPO_ROOT) -> str:
    """Return a repo-relative path when inside ``root``, else the absolute path."""
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def markdown_table(
    columns: Sequence[str],
    rows: Sequence[tuple[str, ...]],
    *,
    title: str | None = None,
    escape_pipes: bool = False,
) -> list[str]:
    """Render a GitHub-flavored Markdown table with an optional heading line."""
    if title is not None and not rows:
        return []
    lines: list[str] = []
    if title is not None:
        lines.extend([f"{title}:", ""])
    lines.extend(
        [
            "| " + " | ".join(columns) + " |",
            "|" + "---|" * len(columns),
        ]
    )
    for row in rows:
        cells = (
            tuple(cell.replace("|", "&#124;") for cell in row) if escape_pipes else row
        )
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")
    return lines


def sync_generated_files(
    files: Mapping[Path, str],
    *,
    check: bool,
    command: str,
    current_message: str | None = None,
    root: Path = REPO_ROOT,
) -> int:
    """Check or write generated files, returning 0 on success or 1 if stale."""
    if check:
        stale = [
            path
            for path, generated in files.items()
            if not path.exists() or path.read_text(encoding="utf-8") != generated
        ]
        if stale:
            for path in stale:
                print(
                    f"error: {display_path(path, root)} is stale — run `{command}`",
                    file=sys.stderr,
                )
            return 1
        if current_message is not None:
            print(current_message)
        elif len(files) == 1:
            only_path = next(iter(files))
            print(f"{display_path(only_path, root)} is current")
        return 0
    for path, generated in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(generated, encoding="utf-8")
        print(f"wrote {display_path(path, root)}")
    return 0


def run_single_page_cli(
    *,
    description: str,
    out_path: Path,
    render: Callable[[], str],
    command: str,
    argv: list[str] | None = None,
    root: Path = REPO_ROOT,
) -> int:
    """Parse ``--check`` and verify or write a single generated reference page."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if the committed page differs from the generated one",
    )
    args = parser.parse_args(argv)
    return sync_generated_files(
        {out_path: render()},
        check=args.check,
        command=command,
        root=root,
    )
