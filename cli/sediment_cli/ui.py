# SPDX-License-Identifier: AGPL-3.0-or-later
"""TTY-only styling for the operator CLI."""

from __future__ import annotations

import os
import shutil
import sys
from typing import TextIO

# name -> (truecolor RGB, 256-color fallback), from the brand kit.
_PALETTE = {
    "sandstone": ((196, 147, 90), 173),  # --sds-sandstone · primary accent
    "phosphor": ((95, 216, 149), 78),  # positive / success
    "iron-oxide": ((184, 73, 43), 130),  # negative / errors
    "bleached": ((240, 237, 232), 255),  # --sds-bleached · headings
    "ochre": ((139, 115, 85), 95),  # --sds-ochre · muted
}
_ATTRS = {"bold": "\x1b[1m", "dim": "\x1b[2m"}
_RESET = "\x1b[0m"

# Approved 28-column by 14-row conversion of the Sediment knot mark.
# Keep this text in step with sediment-site's terminal response.
_LOGO = "\n".join(
    f"  {line}"
    for line in (
        "  ▄████▄  ▄▄████▄  ▄▄████▄",
        "▄███▀▀▀ ▄███▀▀▀▀ ▄███▀▀▀███▄",
        "███   ▄█████▄  ▄█████▄   ███",
        "▀██▄▄███▀▀▀██████▀▀▀███▄ ▀██",
        " ▀█████      ▀▀▀     ████▄",
        " ▄ ▀███▄            ▄██████",
        "███  ▀███          ▄██▀  ███",
        "███  ▄███          ▀██▄  ███",
        " ██████▀            ▀███▄ ▀▀",
        "  ▀████      ▄▄      █████▄",
        "▄█▄ ▀███▄▄▄██████▄▄▄███▀▀██▄",
        "███   ▀█████▀  ▀█████▀   ███",
        "▀███▄▄▄███▀ ▄▄▄▄███▀ ▄▄▄███▀",
        "  ▀████▀▀  ▀████▀▀  ▀████▀",
    )
)


def printable_text(value: object) -> str:
    """Keep printable text without server-supplied terminal or line controls."""
    return "".join(char for char in str(value) if char.isprintable())


def is_terminal(stream: TextIO | None) -> bool:
    """A process can start with a standard descriptor closed."""
    return (
        stream is not None
        and not getattr(stream, "closed", False)
        and hasattr(stream, "isatty")
        and stream.isatty()
    )


def interactive_stderr() -> bool:
    return is_terminal(sys.stderr) and not os.getenv("CI")


def note(message: str) -> None:
    """Human guidance goes to a terminal, never to redirected diagnostics."""
    if interactive_stderr():
        print(
            style(printable_text(message), "sandstone", stream=sys.stderr),
            file=sys.stderr,
            flush=True,
        )


def _encodable(text: str, stream: TextIO) -> bool:
    try:
        text.encode(getattr(stream, "encoding", None) or "utf-8")
    except (LookupError, UnicodeEncodeError):
        return False
    return True


def on(stream: TextIO | None = None) -> bool:
    """Whether *stream* (default stdout) gets styled output."""
    stream = stream or sys.stdout
    return (
        "NO_COLOR" not in os.environ
        and os.getenv("TERM") != "dumb"
        and is_terminal(stream)
    )


def _fg(name: str) -> str:
    rgb, fallback = _PALETTE[name]
    if os.environ.get("COLORTERM") in ("truecolor", "24bit"):
        r, g, b = rgb
        return f"\x1b[38;2;{r};{g};{b}m"
    return f"\x1b[38;5;{fallback}m"


def style(text: str, *names: str, stream: TextIO | None = None) -> str:
    """*text* wrapped in the named palette colors / attrs, unchanged when the
    stream is not a styled TTY. Pad before styling — ANSI codes break
    ``str.format`` field widths."""
    if not on(stream):
        return text
    codes = "".join(_ATTRS.get(n) or _fg(n) for n in names)
    return f"{codes}{text}{_RESET}"


def version_banner(version: str) -> str | None:
    """Render the knot and version when stdout supports the complete banner."""
    if not on() or shutil.get_terminal_size().columns < 30:
        return None
    if not _encodable(_LOGO, sys.stdout):
        return None
    return f"\n{_LOGO}\n\n  {style(version, 'bold')}\n\n"


def glyph(char: str, name: str, stream: TextIO | None = None) -> str:
    """A styled ``✓ ``-style prefix on a styled TTY, ``""`` otherwise, so
    plain output keeps its exact historical bytes."""
    if not on(stream) or not _encodable(char, stream or sys.stdout):
        return ""
    return f"{style(char, name, stream=stream)} "


def heading(text: str) -> str:
    return style(text, "bold")


def number(value: int) -> str:
    return f"{value:,}" if on() else str(value)


def path(value: object) -> str:
    text = str(value)
    home = os.path.expanduser("~/")
    if home != "/" and text.startswith(home) and on():
        return "~/" + text[len(home) :]
    return text


def success(message: str) -> str:
    return glyph("  ✓", "phosphor") + message


def next_step(command: str, stream: TextIO | None = None) -> str:
    return glyph("  →", "sandstone", stream) + style(
        command, "sandstone", stream=stream
    )


def error_line(msg: str) -> str:
    return _diagnostic("✗", "error:", "iron-oxide", msg)


def fail(message: str, code: int = 1, *, hint: str = "") -> int:
    print(error_line(message), file=sys.stderr)
    if hint and on(sys.stderr):
        print(next_step(hint, sys.stderr), file=sys.stderr)
    return code


def warn_line(msg: str) -> str:
    return _diagnostic("⚠", "warning:", "sandstone", msg)


def _diagnostic(mark: str, label: str, color: str, msg: str) -> str:
    prefix = glyph(mark, color, sys.stderr) + style(label, color, stream=sys.stderr)
    if on(sys.stderr):
        msg = msg.replace("\n", "\n    ")
    return f"{prefix} {msg}"


def style_help(text: str, stream: TextIO | None = None) -> str:
    """Style Click headings and listing cells only on the destination TTY."""
    if not on(stream):
        return text
    lines = text.split("\n")
    listing = False
    for i, line in enumerate(lines):
        if (
            line
            and not line.startswith(" ")
            and (line.endswith(":") or line.startswith("Usage:"))
        ):
            listing = not line.lower().startswith("usage:")
            lines[i] = style(line, "bold", stream=stream)
        elif line.startswith("    sediment ") or (
            listing and line.startswith("  sediment ")
        ):
            lines[i] = next_step(line.strip(), stream)
        elif listing and line.startswith("  ") and line[2:3].strip():
            cell, gap, rest = line[2:].partition("  ")
            lines[i] = "  " + style(cell, "sandstone", stream=stream) + gap + rest
    return "\n".join(lines)


def banner(title: str, subtitle: str) -> None:
    """The strata mark: wordmark over three flat bands, light to dark.
    TTY-only — a piped invocation prints no banner at all."""
    if not on() or not _encodable("▬", sys.stdout):
        return
    bands = "".join(
        style("▬" * 10, color) for color in ("bleached", "sandstone", "ochre")
    )
    print()
    print(f"  {heading(title)}  {style(subtitle, 'dim')}")
    print(f"  {bands}")
    print()


def styled_revision(quarantine_revision: object) -> str:
    """Render revision 0 quietly and later quarantine revisions prominently."""
    revision = str(quarantine_revision)
    return (
        style(revision, "dim")
        if revision == "0"
        else style(revision, "sandstone", "bold")
    )
