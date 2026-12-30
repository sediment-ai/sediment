# SPDX-License-Identifier: AGPL-3.0-or-later
"""Best-effort Session-end and edit snapshot hooks for Claude Code, Codex and pi.

Only an explicit SEDIMENT_EVENTS_ENDPOINT enables extraction. Never fall back to
a generic telemetry collector. Send only authored edits, the text they removed,
bounded text around a located deletion, observations of those files, refused
proposals and retry metadata. Prompts, tool results, correction text and the
transcript itself stay local. Scoring belongs to Derivations.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import time
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TypeGuard
from uuid import uuid4

from . import delivery

EVENT_NAME = "edit_observation"
# The refused-edit record. Claude Code only: the pi session format
# reports isError without distinguishing a refusal from a tool failure, so
# the pi parser emits none rather than guessing.
REJECTED_EVENT_NAME = "rejected_edit"
RETRY_LINKAGE_EVENT_NAME = "retry_linkage"
# Single-field edit tools: the named input key holds the full AI-authored text.
_EDIT_TOOLS = {"Edit": "new_string", "Write": "content"}
# Snapshot + SessionEnd file tools. NotebookEdit pairs at cell granularity, so
# line counts for the whole .ipynb file wouldn't describe its pair.
_FILE_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit"})
_SNAPSHOT_TOOLS = _FILE_EDIT_TOOLS
_NOTEBOOK_EDIT_TOOL = "NotebookEdit"
_MULTI_EDIT_TOOL = "MultiEdit"
_CLAUDE_EDIT_TOOLS = _FILE_EDIT_TOOLS | {_NOTEBOOK_EDIT_TOOL}
# ponytail: fixed per-side cap keeps a pathological file from turning the
# hook into a multi-MB POST; raise if real source files exceed it.
MAX_TEXT_BYTES = delivery.MAX_TEXT_BYTES
MAX_EVENTS_PER_BATCH = 5000
_NO_FINAL_NEWLINE = "\\ No newline at end of file"
# The API's bound for each side of a deletion's context.
MAX_CONTEXT_BYTES = delivery.MAX_CONTEXT_BYTES


def _trail(msg: str) -> None:
    print(f"sediment-transcript: {msg}", file=sys.stderr)


def _iter_jsonl(path: Path) -> Iterator[dict]:
    """Yield parsed JSONL entries, tolerating junk lines."""
    try:
        # JSONL is LF-framed. Unicode separators inside JSON strings are content.
        lines = path.read_text(encoding="utf-8").split("\n")
    except (OSError, UnicodeError):
        _trail("transcript_unreadable; snapshots retained")
        # The hook's fail-soft handler must skip cache cleanup on extraction
        # failure. An unreadable source is not a readable session with no edits.
        raise RuntimeError("transcript_unreadable") from None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            yield entry


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _nanos(timestamp: object) -> int | None:
    if not isinstance(timestamp, str):
        return None
    if timestamp.endswith("Z"):
        timestamp = timestamp[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    delta = parsed.astimezone(UTC) - _EPOCH
    return (
        delta.days * 86_400 + delta.seconds
    ) * 1_000_000_000 + delta.microseconds * 1_000


def _ms_nanos(timestamp: object) -> int | None:
    """pi message timestamps are Unix milliseconds (numbers), not ISO."""
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
        return None
    if timestamp <= 0:
        return None
    return int(timestamp * 1_000_000)


# How a Claude Code transcript marks a call the developer refused, as
# opposed to one the tool failed on. Measured over ~150 real transcripts:
# the entry-level ``toolUseResult`` is exactly this string on every reject,
# and the model-visible ``content`` opens with the phrase below on the same
# 8/8 — the two never disagreed.
#
# Both are matched **exactly**, never as a substring. "rejected" appears in
# ordinary tool output (`git push` prints "! [rejected]", source files
# contain the word), and a substring test turned 8 real rejects into 23
# during the survey. The Edit/Write filter already excludes those, but the
# exactness is the part that must not rot.
_REJECT_RESULT = "User rejected tool use"
_REJECT_PHRASE = "The user doesn't want to proceed with this tool use."


def _result_text(block: dict) -> str:
    """The model-visible text of a tool_result block, however it is shaped."""
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    return ""


def _is_user_reject(entry: dict, block: dict) -> bool:
    """True when the developer refused this call, not when the tool failed.

    Two independent markers, either sufficient: ``toolUseResult`` is a Claude
    Code internal with no compatibility promise, while the result content is
    the model-facing shape. A genuine tool error ("String to replace not
    found", "File has not been read yet") matches neither.
    """
    if entry.get("toolUseResult") == _REJECT_RESULT:
        return True
    return _result_text(block).startswith(_REJECT_PHRASE)


def _notebook_cell_source_text(cell: dict) -> str:
    """Join a Jupyter cell's ``source`` field into one string."""
    source = cell.get("source", "")
    if isinstance(source, list):
        return "".join(part for part in source if isinstance(part, str))
    return source if isinstance(source, str) else ""


def _parse_notebook(text: str) -> dict | None:
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    cells = parsed.get("cells")
    if not isinstance(cells, list):
        return None
    return parsed


def _notebook_cell_by_id(notebook: dict, cell_id: str) -> dict | None:
    for cell in notebook.get("cells", []):
        if not isinstance(cell, dict):
            continue
        if cell.get("id") == cell_id:
            return cell
    return None


def _notebook_observed_cell_text(notebook_text: str | None, edit: dict) -> str | None:
    """Cell source at session end for one NotebookEdit, or None when unpairable.

    ``None`` is a capture gap (unreadable notebook, unresolvable insert).
    ``""`` is a real observation: the addressed cell is gone.
    """
    if notebook_text is None:
        return None
    if notebook_text == "":
        return ""
    notebook = _parse_notebook(notebook_text)
    if notebook is None:
        return None
    mode = edit.get("edit_mode") or "replace"
    cell_id = edit.get("cell_id")
    if mode == "insert":
        applied = edit["applied_text"]
        matches = [
            cell
            for cell in notebook.get("cells", [])
            if isinstance(cell, dict) and _notebook_cell_source_text(cell) == applied
        ]
        if len(matches) != 1:
            return None
        return _notebook_cell_source_text(matches[0])
    if not isinstance(cell_id, str) or not cell_id:
        return None
    cell = _notebook_cell_by_id(notebook, cell_id)
    if cell is None:
        return ""
    return _notebook_cell_source_text(cell)


def _over_cap(text: str) -> bool:
    return len(text.encode("utf-8", "replace")) > MAX_TEXT_BYTES


def _span_edit(new: str, old: object) -> dict[str, str]:
    """Describe one replaced span. Writing nothing in its place deletes it."""
    if not isinstance(old, str):
        return {"applied_text": new}
    operation = "delete" if old and not new else "replace"
    return {"applied_text": new, "removed_text": old, "operation": operation}


def _patch_side(hunk: list[str], sign: Literal["-", "+"]) -> str:
    """The old or new text of one hunk, with a line break after each line."""
    text = ""
    kept = False
    for line in hunk:
        if line.startswith("\\"):
            text = text.removesuffix("\n") if kept else text
        elif kept := line[:1] in ("", " ", sign):
            text += line[1:] + "\n"
    return text


def _deletion_evidence(hunks: list[list[str]], *spans: str) -> dict[str, str]:
    """Locate one deleted span in the patch that the harness recorded.

    A span counts only when removing it from the patch's old text gives exactly
    the new text. That proves the location without knowing how the tool works.
    Several hunks, repeated spans and other changes supply no context.
    """
    if len(hunks) != 1:
        return {}
    old, new = _patch_side(hunks[0], "-"), _patch_side(hunks[0], "+")
    for span in filter(None, spans):
        before, found, after = old.partition(span)
        if not found or old.find(span, len(before) + 1) != -1 or before + after != new:
            continue
        # A line patch without the file can't prove its final line break.
        after = after.removesuffix("\n")
        # Cutting inside a character drops that character.
        tail = before.encode("utf-8", "surrogatepass")[-MAX_CONTEXT_BYTES:]
        head = after.encode("utf-8", "surrogatepass")[:MAX_CONTEXT_BYTES]
        before, after = tail.decode("utf-8", "ignore"), head.decode("utf-8", "ignore")
        # A patch never says whether an empty side is the edge of the file.
        sides = {"context_before": before, "context_after": after}
        evidence = {name: text for name, text in sides.items() if text}
        coverage = {"context_coverage": "partial"} if evidence else {}
        # Local only: a located span can touch both edges and have no context.
        located = {"context_located": "yes"}
        return {"removed_text": span, **evidence, **coverage, **located}
    return {}


def _with_deletion_evidence(edit: dict, hunks: list[list[str]]) -> dict:
    """Add verified context to a deletion. Send no context with other edits."""
    if edit.get("operation") != "delete":
        return edit
    span = edit["removed_text"]
    # Claude Code can also remove the line break that follows the named text.
    return {**edit, **_deletion_evidence(hunks, f"{span}\n", span)}


def _patch_edit(hunks: list[list[str]]) -> dict[str, str]:
    """Read the text that a line patch adds and removes."""
    lines = [line for hunk in hunks for line in hunk]
    added = [line[1:] for line in lines if line.startswith("+")]
    removed = [line[1:] for line in lines if line.startswith("-")]
    edit = {"applied_text": "\n".join(added), "removed_text": "\n".join(removed)}
    if not removed or added:
        return {**edit, "operation": "replace"}
    span = "".join(f"{line}\n" for line in removed)
    return {**edit, "operation": "delete", **_deletion_evidence(hunks, span)}


def _undated() -> None:
    _trail("transcript_declined reason=event_time_unknown skipped_edits=1")


def _claude_edit_parts(
    name: str, tool_input: dict, tool_use_id: str, nanos: int | None
) -> list[dict]:
    path = tool_input.get(
        "notebook_path" if name == _NOTEBOOK_EDIT_TOOL else "file_path"
    )
    if name not in _CLAUDE_EDIT_TOOLS or not isinstance(path, str) or not path:
        return []
    if not nanos:
        _undated()
        return []
    base = {
        "tool_use_id": tool_use_id,
        "tool_name": name,
        "file_path": path,
        "time_unix_nano": nanos,
    }
    if name in _EDIT_TOOLS:
        text = tool_input.get(_EDIT_TOOLS[name])
        if not isinstance(text, str):
            return []
        return [{**base, **_span_edit(text, tool_input.get("old_string"))}]
    if name == _MULTI_EDIT_TOOL and isinstance(edits := tool_input.get("edits"), list):
        return [
            {
                **base,
                **_span_edit(part["new_string"], part.get("old_string")),
                "edit_part_index": index,
                "part_count": len(edits),
            }
            for index, part in enumerate(edits)
            if isinstance(part, dict) and isinstance(part.get("new_string"), str)
        ]
    if name != _NOTEBOOK_EDIT_TOOL:
        return []
    mode = tool_input.get("edit_mode") or "replace"
    cell = tool_input.get("cell_id")
    source = tool_input.get("new_source")
    if (
        mode not in ("insert", "replace", "delete")
        or (cell is not None and not isinstance(cell, str))
        or (mode != "insert" and not cell)
    ):
        return []
    if not isinstance(source, str):
        if mode != "delete":
            return []
        source = ""
    return [{**base, "applied_text": source, "cell_id": cell, "edit_mode": mode}]


type _Status = Literal["ok", "reject", "error"]
type _Result = tuple[int, _Status, dict[str, object]]


def _result_count(content: list) -> int:
    return sum(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


def _claude_status(entry: dict, block: dict) -> _Status:
    if not block.get("is_error"):
        return "ok"
    return "reject" if _is_user_reject(entry, block) else "error"


def _claude_result(entry: dict, results: int) -> dict[str, object]:
    """Keep what one tool result documents about its call.

    ``created`` and ``hunks`` describe an applied edit. ``source_event_id`` names
    the entry, so it identifies a refusal only when the entry has one result.
    """
    evidence: dict[str, object] = {}
    identity = entry.get("uuid")
    if results == 1 and isinstance(identity, str) and identity.strip():
        evidence["source_event_id"] = identity
    match entry.get("toolUseResult"):
        case {"type": "create"}:
            evidence["created"] = True
        case {"structuredPatch": [{"lines": list(lines)}]} if all(
            isinstance(line, str) for line in lines
        ):
            evidence["hunks"] = [lines]
    return evidence


def _applied_edit(call: dict, result: dict) -> dict:
    if call["tool_name"] == "Write" and result.get("created"):
        return {**call, "operation": "create"}
    return _with_deletion_evidence(call, result.get("hunks", []))


type _Attempt = tuple[str, dict, tuple[tuple[str, ...], int]]


def _record_result[K](
    results: dict[K, _Result],
    key: K,
    nanos: int | None,
    status: _Status,
    evidence: dict[str, object],
) -> None:
    # Undated results sorted last in the original transcript. Contradictory
    # results at the same time prove neither application nor a human refusal.
    stamp = nanos if nanos is not None else 2**63 - 1
    previous = results.get(key)
    if previous is None or stamp > previous[0]:
        results[key] = (stamp, status, evidence)
    elif stamp == previous[0] and (status, evidence) != previous[1:]:
        if previous[1] != "error":
            _trail("edit_result_declined reason=ambiguous_result")
        results[key] = (stamp, "error", {})


def _parse_claude_transcript(
    entries: Iterable[dict], session_id: str | None
) -> tuple[list[dict], list[dict], list[dict]]:
    """Read each entry once. Retain edit parts, outcomes and retry metadata only.

    Resumed sessions embed older history. Missing session stamps are allowed
    for observations, but every component of a retry needs an explicit stamp.
    """
    calls = []
    outcome: dict[str, _Result] = {}
    results: dict[tuple[str, str], _Result] = {}
    attempts: list[_Attempt] = []
    corrections: defaultdict[str, list[int]] = defaultdict(list)
    for entry in entries:
        line_sid = entry.get("sessionId")
        if (
            session_id is not None
            and isinstance(line_sid, str)
            and line_sid != session_id
        ):
            continue
        sid = line_sid if isinstance(line_sid, str) and line_sid.strip() else None
        nanos = _nanos(entry.get("timestamp"))
        if sid and nanos and _has_user_text(entry):
            corrections[sid].append(nanos)
        message = entry.get("message")
        if not isinstance(message, dict) or not isinstance(
            content := message.get("content"), list
        ):
            continue
        # Break ties between simultaneous messages while retaining block order.
        ids = tuple(
            item["id"]
            for item in content
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        )
        for position, block in enumerate(content):
            match entry.get("type"), block:
                case "assistant", {
                    "type": "tool_use",
                    "name": str(name),
                    "input": dict(inputs),
                    "id": str(key),
                } if key:
                    parts = _claude_edit_parts(name, inputs, key, nanos)
                    calls.extend(parts)
                    if sid and name in _EDIT_TOOLS and parts:
                        attempts.append((sid, parts[0], (ids, position)))
                case "user", {"type": "tool_result", "tool_use_id": str(key)}:
                    status = _claude_status(entry, block)
                    evidence = _claude_result(entry, _result_count(content))
                    _record_result(outcome, key, nanos, status, evidence)
                    if sid:
                        _record_result(results, (sid, key), nanos, status, evidence)
    edits = []
    refused = []
    for call in calls:
        key = call["tool_use_id"]
        _, status, evidence = outcome.get(key, (None, None, {}))
        if status == "ok" and call.get("edit_mode") != "delete":
            edits.append(_applied_edit(call, evidence))
        elif status == "reject":
            event = evidence.get("source_event_id")
            refused.append({**call, "source_event_id": event} if event else call)
    return edits, _refusals(refused), _retry_links(attempts, results, corrections)


def _refusals(refused: list[dict]) -> list[dict]:
    """One record for each refused part, so each keeps its own position."""
    rejected = []
    for part in refused:
        if _over_cap(part["applied_text"]):
            _trail(
                f"rejected edit over {MAX_TEXT_BYTES}B for {part['file_path']}; dropped"
            )
            continue
        rejected.append({**part, "proposed": part["applied_text"]})
    return rejected


def _has_user_text(entry: dict) -> bool:
    """Whether a user transcript entry carries a developer text turn."""
    if entry.get("type") != "user":
        return False
    message = entry.get("message")
    if not isinstance(message, dict):
        return False
    content = message.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if not isinstance(content, list):
        return False
    return any(
        isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
        and bool(block["text"].strip())
        for block in content
    )


def _retry_links(
    attempts: list[_Attempt],
    results: dict[tuple[str, str], _Result],
    corrections: defaultdict[str, list[int]],
) -> list[dict]:
    """Find the first accepted call strictly after a developer correction.

    Only timestamp and identifier indexes need ordering. A successful result
    can confirm a retry even when the result itself lacks a timestamp.
    """
    retries = defaultdict(list)
    rejected = []
    for sid, call, order in attempts:
        key = call["tool_use_id"]
        time, status, _ = results.get((sid, key), (None, None, {}))
        group = (sid, call["tool_name"], call["file_path"])
        if status == "reject" and time is not None:
            rejected.append((call["time_unix_nano"], order, key, time, group))
        elif status == "ok":
            retries[group].append((call["time_unix_nano"], order, key))
    for times in corrections.values():
        times.sort()
    for calls in retries.values():
        calls.sort()
    links = []
    for _, _, key, refusal, group in sorted(rejected):
        sid, tool, path = group
        times = corrections[sid]
        correction = bisect_right(times, refusal)
        if correction == len(times):
            continue
        calls = retries[group]
        index = bisect_right(calls, times[correction], key=lambda item: item[0])
        if index < len(calls):
            time, _, accepted = calls[index]
            links.append(
                {
                    "rejected_call_id": key,
                    "accepted_call_id": accepted,
                    "tool_name": tool,
                    "file_path": path,
                    "time_unix_nano": time,
                }
            )
    return links


def extract_edits(entries: Iterable[dict], session_id: str | None = None) -> list[dict]:
    return _parse_claude_transcript(entries, session_id)[0]


def extract_rejected_edits(
    entries: Iterable[dict], session_id: str | None = None
) -> list[dict]:
    return _parse_claude_transcript(entries, session_id)[1]


def extract_retry_linkages(
    entries: Iterable[dict], session_id: str | None = None
) -> list[dict]:
    return _parse_claude_transcript(entries, session_id)[2]


# pi session files are JSONL too, but entry-shaped: a {"type": "session"}
# header then {"type": "message"} entries whose message holds the content
# (the upstream pi session format). Edit tools are "edit" ({path, edits:
# [{oldText, newText}]}) and "write" ({path, content}); results are
# role="toolResult" messages keyed by toolCallId.
_PI_PARENT_MAX_BYTES = 64 * 1024 * 1024


def _pi_entry_index(entries: list[dict]) -> dict[str, str]:
    """Validate a complete native source before deciding fork ownership."""
    if not entries or entries[0].get("type") != "session":
        raise ValueError
    header = entries[0]
    if (
        header.get("version") != 3
        or not isinstance(header.get("id"), str)
        or not header["id"].strip()
    ):
        raise ValueError
    index = {}
    for entry in entries[1:]:
        identity = entry.get("id")
        if (
            entry.get("type") == "session"
            or not isinstance(entry.get("type"), str)
            or not isinstance(identity, str)
            or not identity.strip()
            or identity in index
            or (
                entry.get("type") == "message"
                and not isinstance(entry.get("message"), dict)
            )
        ):
            raise ValueError
        # pi re-chains parentId while copying the otherwise immutable entry.
        index[identity] = json.dumps(
            {k: v for k, v in entry.items() if k != "parentId"},
            sort_keys=True,
            allow_nan=False,
            separators=(",", ":"),
        )
    return index


def _pi_parent_entries(reference: object, source_path: Path | None) -> list[dict]:
    """Read one bounded regular parent leaf inside the child source directory."""
    if not isinstance(reference, str) or not reference or source_path is None:
        raise ValueError
    if "\0" in reference or any(p in {".", ".."} for p in reference.split("/")):
        raise ValueError
    source = source_path.resolve(strict=True)
    parent = Path(reference)
    if not parent.is_absolute():
        if parent.name != reference:
            raise ValueError
        parent = source.parent / parent
    if (
        parent.suffix != ".jsonl"
        or parent.parent.resolve(strict=True) != source.parent
        or parent.name == source.name
    ):
        raise ValueError
    directory_fd = os.open(source.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # NONBLOCK ensures an untrusted FIFO cannot block before the fstat gate.
        fd = os.open(
            parent.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory_fd,
        )
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_size > _PI_PARENT_MAX_BYTES
            ):
                raise ValueError
            content = stream.read(_PI_PARENT_MAX_BYTES + 1)
            after = os.fstat(stream.fileno())
            if (
                len(content) != before.st_size
                or after.st_size != before.st_size
                or after.st_mtime_ns != before.st_mtime_ns
            ):
                raise ValueError
    finally:
        os.close(directory_fd)
    # Unlike ordinary malformed siblings, a damaged parent makes ownership
    # unprovable. Never classify omitted parent entries as child-owned work.
    entries = [
        json.loads(line) for line in content.decode("utf-8").split("\n") if line.strip()
    ]
    if not all(isinstance(entry, dict) for entry in entries):
        raise ValueError
    return entries


def _pi_owned_entries(entries: list[dict], source_path: Path | None) -> list[dict]:
    headers = [entry for entry in entries if entry.get("type") == "session"]
    if not any("parentSession" in header for header in headers):
        return entries
    try:
        child = _pi_entry_index(entries)
        header = entries[0]
        parent_entries = _pi_parent_entries(header["parentSession"], source_path)
        parent = _pi_entry_index(parent_entries)
        if parent_entries[0]["id"] == header["id"]:
            raise ValueError
        if any(child[key] != parent[key] for key in child.keys() & parent.keys()):
            raise ValueError
    except (OSError, ValueError, RuntimeError):
        count = sum(entry.get("type") == "message" for entry in entries)
        _trail(
            f"pi_transcript_declined reason=parent_source_unverified skipped_entries={count}"
        )
        # Preserve snapshots on a source failure, just like an unreadable child.
        raise RuntimeError("parent_source_unverified") from None
    owned = [
        entry
        for entry in entries
        if entry.get("type") != "message" or entry.get("id") not in parent
    ]
    count = len(entries) - len(owned)
    if count:
        _trail(f"pi_transcript_skipped reason=inherited_entry skipped_entries={count}")
    return owned


def _absolute_directory(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and "\0" not in value and Path(value).is_absolute()


def _pi_edit_path(file_path: str, cwd: object) -> str | None:
    # These native expansion forms need their own source-path contract. The
    # ordinary filesystem-path contract never consults the extractor's HOME.
    if (
        "\0" in file_path
        or file_path.startswith(("~", "@", "file://"))
        or re.search(r"[\u00a0\u2000-\u200a\u202f\u205f\u3000]", file_path)
    ):
        _trail("pi_transcript_declined reason=unsupported_path skipped_edits=1")
        return None
    if Path(file_path).is_absolute():
        return os.path.normpath(file_path)
    if not _absolute_directory(cwd):
        _trail(
            "pi_transcript_declined reason=execution_directory_invalid skipped_edits=1"
        )
        return None
    return os.path.normpath(os.path.join(cwd, file_path))


def _pi_edit_parts(name: str, arguments: object) -> list[dict[str, object]]:
    match name, arguments:
        case "write", {"content": str(content)}:
            return [{"applied_text": content}]
        case "edit", {"edits": list(edits)}:
            parts: list[dict[str, object]] = [
                {
                    **_span_edit(new, edit.get("oldText")),
                    "edit_part_index": index,
                    "part_count": len(edits),
                }
                for index, edit in enumerate(edits)
                if isinstance(edit, dict)
                and isinstance(new := edit.get("newText"), str)
            ]
            if len(edits) == 1 and parts:
                del parts[0]["edit_part_index"], parts[0]["part_count"]
            return parts
    return []


def _pi_edits(
    content: list[object], cwd: object, nanos: int | None
) -> Iterator[dict[str, object]]:
    for block in content:
        match block:
            case {
                "type": "toolCall",
                "name": str(name),
                "id": str(key),
                "arguments": {"path": str(path)} as args,
            } if key and path:
                parts = _pi_edit_parts(name, args)
                if not parts:
                    continue
                if not nanos:
                    _undated()
                    continue
                if (resolved := _pi_edit_path(path, cwd)) is None:
                    continue
                base = {
                    "tool_use_id": key,
                    "tool_name": name,
                    "file_path": resolved,
                    "time_unix_nano": nanos,
                }
                yield from ({**base, **part} for part in parts)


def _pi_result_hunks(message: dict) -> list[list[str]]:
    match message.get("details"):
        case {"patch": str(patch)}:
            return _unified_hunks(patch) or []
    return []


def extract_edits_pi(
    entries: Iterable[dict],
    session_id: str | None = None,
    *,
    source_path: Path | None = None,
) -> list[dict]:
    """Applied edit/write tool calls from pi session-file entries.

    The header supplies execution cwd; fork ownership comes from an authorized
    immediate parent source. A contradicted Session never supplies observations.
    """
    entries = list(entries)
    for entry in entries:
        if entry.get("type") == "session" and (
            session_id is not None and entry.get("id") != session_id
        ):
            count = sum(item.get("type") == "message" for item in entries)
            _trail(
                f"pi_transcript_declined reason=session_mismatch skipped_entries={count}"
            )
            return []
    entries = _pi_owned_entries(entries, source_path)
    headers = [entry for entry in entries if entry.get("type") == "session"]
    cwd = headers[0].get("cwd") if len(headers) == 1 else None
    edits: list[dict] = []
    outcomes: dict[str, _Result] = {}
    for entry in entries:
        match entry:
            case {
                "type": "message",
                "message": {"role": "assistant", "content": list(content)} as message,
            }:
                nanos = _ms_nanos(message.get("timestamp"))
                edits.extend(_pi_edits(content, cwd, nanos))
            case {
                "type": "message",
                "message": {"role": "toolResult", "toolCallId": str(key)} as message,
            }:
                failed = message.get("isError")
                _record_result(
                    outcomes,
                    key,
                    _ms_nanos(message.get("timestamp")),
                    "error" if failed else "ok",
                    {"hunks": _pi_result_hunks(message)},
                )
    return [
        _applied_edit(edit, outcome[2])
        for edit in edits
        if (outcome := outcomes.get(edit["tool_use_id"])) and outcome[1] == "ok"
    ]


def _hunk_size(header: re.Match[str], limit: int) -> tuple[int, int] | None:
    """The declared old and new line counts, or None past the supplied diff.

    Bound the digits before parsing, so a malformed count can't sink siblings.
    """
    counts = [(header[side] or "1").lstrip("0") or "0" for side in (1, 2)]
    if any(len(count) > len(str(limit)) for count in counts):
        return None
    old, new = map(int, counts)
    return (old, new) if max(old, new) <= limit else None


def _complete_hunk(lines: list[str], size: tuple[int, int]) -> bool:
    tags = Counter(line[:1] for line in lines if line != _NO_FINAL_NEWLINE)
    return tags.keys() <= {" ", "-", "+"} and size == (
        tags[" "] + tags["-"],
        tags[" "] + tags["+"],
    )


def _unified_hunks(unified_diff: str) -> list[list[str]] | None:
    """Read the lines of each complete unified-diff hunk, or None if malformed."""
    hunks: list[list[str]] = []
    sizes: list[tuple[int, int]] = []
    lines = unified_diff.split("\n")
    if lines[-1:] == [""]:
        lines.pop()
    for line in lines:
        header = re.fullmatch(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@(?: .*)?", line)
        if header:
            if (size := _hunk_size(header, len(lines))) is None:
                return None
            sizes.append(size)
            hunks.append([])
        elif hunks:
            hunks[-1].append(line)
        elif not line.startswith(("diff --git ", "index ", "--- ", "+++ ")):
            return None
    complete = hunks and all(map(_complete_hunk, hunks, sizes))
    return hunks if complete else None


def _codex_shell_file_sections(
    patch: list[str],
) -> list[tuple[str, str, list[str]]] | None:
    """Split a V4A body into ``(kind, path, body_lines)`` per file marker."""
    sections: list[tuple[str, str, list[str]]] = []
    for line in patch[1:-1]:
        if header := re.fullmatch(r"\*\*\* (Add|Update|Delete) File: (.+)", line):
            sections.append((header[1], header[2], []))
        elif sections:
            sections[-1][2].append(line)
        else:
            return None
    return sections or None


# (identity path, path to read afterwards, authored and removed text)
type _CodexFile = tuple[str, str, dict[str, str]]


def _codex_file(path: str, read_path: str, edit: dict[str, str]) -> _CodexFile:
    if read_path != path:
        edit = {**edit, "operation": "rename"}
    return path, read_path, edit


def _codex_shell_file_text(kind: str, path: str, body: list[str]) -> _CodexFile | None:
    """Read one V4A section into its paths and edit.

    ``identity_path`` is the Add/Update marker path (what Developer decisions
    carry). ``read_path`` is where the file lands after the patch — the Move
    destination when present, otherwise the marker path.
    """
    if kind == "Delete":
        _trail("unsupported_patch_kind: deletion has no authored proposal")
        return None
    read_path = path
    if kind == "Update" and body and body[0].startswith("*** Move to: "):
        read_path = body.pop(0).removeprefix("*** Move to: ")
    if (kind == "Update" and not body) or not path or not read_path:
        _trail("malformed_patch: missing patch body or path")
        return None
    hunks: list[list[str]] = [[]]
    for index, line in enumerate(body):
        if line.startswith("+") or (
            kind == "Update" and (not line or line.startswith((" ", "-")))
        ):
            hunks[-1].append(line)
        elif kind == "Update" and (line == "@@" or line.startswith("@@ ")):
            hunks.append([])
        elif not (
            kind == "Update"
            and line == "*** End of File"
            and index == len(body) - 1
            and index > 0
        ):
            _trail("malformed_patch: unsupported patch body")
            return None
    edit = _patch_edit([hunk for hunk in hunks if hunk])
    if kind == "Add":
        edit = {"applied_text": edit["applied_text"], "operation": "create"}
    return _codex_file(path, read_path, edit)


def _codex_shell_patch(command: str) -> list[_CodexFile] | None:
    """Read one apply_patch heredoc into its authored files."""
    lines = command.lstrip().split("\n")
    while lines[-1:] == [""]:
        lines.pop()
    if not lines:
        return None
    header = re.fullmatch(
        r"apply_patch <<\s*(?:'([^']+)'|\"([^\"]+)\"|(\w+))", lines[0]
    )
    if header is None:
        if "apply_patch" in command:
            _trail("execution_directory_unknown: unsupported shell command")
        return None
    delimiter = next(value for value in header.groups() if value is not None)
    if lines[-1] != delimiter:
        _trail("execution_directory_unknown: command extends beyond patch heredoc")
        return None
    patch = lines[1:-1]
    if header[3] is not None and any(char in "\n".join(patch) for char in "$`\\"):
        _trail("malformed_patch: unquoted heredoc can change authored text")
        return None
    if len(patch) < 3 or patch[0] != "*** Begin Patch" or patch[-1] != "*** End Patch":
        _trail("malformed_patch: incomplete patch envelope")
        return None
    sections = _codex_shell_file_sections(patch)
    if sections is None:
        _trail("malformed_patch: missing file markers")
        return None
    files: list[_CodexFile] = []
    for kind, path, body in sections:
        parsed = _codex_shell_file_text(kind, path, list(body))
        if parsed is not None:
            files.append(parsed)
    return files


def _codex_status_reason(outputs: list[object]) -> str | None:
    """Accept status metadata before the output delimiter, never stdout text."""
    statuses = []
    unknown = not outputs
    for output in outputs:
        if not isinstance(output, str):
            unknown = True
            continue
        header, delimiter, _stdout = output.partition("\nOutput:")
        wall_times = 0
        codes = []
        for line in header.splitlines():
            status = re.fullmatch(
                r"(?:Exit code: |Process exited with code )(-?\d{1,10})", line
            )
            if status:
                codes.append(int(status[1]))
            elif re.fullmatch(r"Wall time: \d+(?:\.\d+)? seconds", line):
                wall_times += 1
            elif not re.fullmatch(r"(?:Chunk ID: \S+|Original token count: \d+)", line):
                unknown = True
        statuses.extend(codes)
        if not delimiter or wall_times != 1 or len(codes) != 1:
            unknown = True
    if len(set(statuses)) > 1:
        return "execution_status_conflict"
    if unknown or not statuses:
        return "execution_status_unknown"
    return "execution_failed" if statuses[0] != 0 else None


def _codex_edit_path(
    file_path: str, cwd: object, arguments: dict | None = None
) -> str | None:
    """Resolve an edit against its declared execution directory."""
    explicit = arguments is not None and "workdir" in arguments
    directory = arguments["workdir"] if explicit else cwd
    try:
        path = Path(file_path)
        if directory is None and not explicit:
            if path.is_absolute():
                return str(path)
            _trail("execution_directory_unknown: relative path has no directory")
            return None
        if not isinstance(directory, str) or not directory:
            raise ValueError("directory must be a nonempty path")
        base = Path(directory)
        if not base.is_absolute():
            if not explicit or not _absolute_directory(cwd):
                raise ValueError("directory cannot be resolved")
            base = Path(cwd) / base
        base = base.resolve(strict=True)
        if not base.is_dir():
            raise ValueError("directory is not a directory")
        if "\x00" in file_path:
            raise ValueError("invalid file path")
        return str(path if path.is_absolute() else base / path)
    except (OSError, ValueError, UnicodeError):
        _trail("execution_directory_invalid: unusable execution directory or path")
        return None


def _codex_native_change(file_path: str, change: dict) -> _CodexFile | str:
    """Read one native change, or name the reason that it supplies no edit."""
    match change:
        case {"type": "add", "content": str(content)}:
            edit = {"applied_text": content, "operation": "create"}
            return _codex_file(file_path, file_path, edit)
        case {"type": "update", "unified_diff": str(diff)}:
            move_path = change.get("move_path")
            if move_path is not None and not (isinstance(move_path, str) and move_path):
                return "malformed_patch"
            hunks = _unified_hunks(diff)
            if hunks is None:
                return "malformed_patch"
            return _codex_file(file_path, move_path or file_path, _patch_edit(hunks))
        case {"type": "add" | "update"}:
            return "malformed_patch"
    return "unsupported_patch_kind"


def _codex_native_file_edits(call_id: str, changes: dict) -> list[_CodexFile]:
    """Return the paths and edit of each authored change.

    The first path is the change-map key (the V4A Add/Update source path that
    Developer decisions carry). The second is the Move destination when
    present, otherwise the same key. It only locates Session-end content.
    A whole-file deletion has no authored proposal.
    """
    files: list[_CodexFile] = []
    for file_path, change in changes.items():
        parsed: _CodexFile | str = "malformed_patch"
        if isinstance(file_path, str) and file_path and isinstance(change, dict):
            parsed = _codex_native_change(file_path, change)
        if isinstance(parsed, str):
            _trail(f"{parsed}: patch {call_id}")
        else:
            files.append(parsed)
    return files


def _codex_session_header(
    material: list[dict], session_id: str | None
) -> tuple[bool, object, object]:
    """Return ``(ok, transcript_session, cwd)`` from the first session_meta."""
    for entry in material:
        if entry.get("type") != "session_meta":
            continue
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            continue
        transcript_session = payload.get("id") or payload.get("session_id")
        if (
            session_id is not None
            and isinstance(transcript_session, str)
            and transcript_session != session_id
        ):
            _trail(
                f"session file header id {transcript_session} != {session_id}; skipping session"
            )
            return False, None, None
        found = isinstance(transcript_session, str) and bool(transcript_session)
        if session_id is not None and not found:
            return False, None, None
        return True, transcript_session, payload.get("cwd")
    return session_id is None, None, None


def _codex_entry_edits(
    entry: dict,
    transcript_session: object,
    outputs: dict[str, list[object]],
) -> tuple[str, str, int, dict | None, list[_CodexFile]] | None:
    """Parse one Codex transcript entry into ``(call_id, tool_name, nanos, arguments, file_edits)``."""
    payload = entry.get("payload")
    if not isinstance(payload, dict):
        return None
    call_id = payload.get("call_id")
    nanos = _nanos(entry.get("timestamp"))
    item = payload.get("item")
    completed_change = (
        entry.get("type") == "event_msg"
        and payload.get("type") == "item_completed"
        and isinstance(item, dict)
        and item.get("type") == "FileChange"
    )
    if completed_change:
        thread_id = payload.get("thread_id")
        if (
            not isinstance(thread_id, str)
            or not thread_id.strip()
            or (transcript_session is not None and thread_id != transcript_session)
        ):
            _trail(
                "malformed_patch: FileChange Session identity is absent or mismatched"
            )
            return None
        # Codex 0.153.4 puts the real tool-call id and result inside item;
        # the enclosing turn or event id cannot join a Developer decision.
        payload = item
        call_id = payload.get("id")
        if not isinstance(call_id, str) or not call_id.strip() or not nanos:
            _trail("malformed_patch: FileChange call identity or timestamp is absent")
            return None
        status = payload.get("status")
        if status != "completed":
            reason = (
                "execution_failed"
                if status in ("failed", "declined")
                else "execution_status_unknown"
            )
            _trail(f"{reason}: patch {call_id}")
            return None
    if not isinstance(call_id, str) or not call_id or not nanos:
        return None
    if (
        entry.get("type") == "response_item"
        and payload.get("type") == "function_call"
        and payload.get("name") == "exec_command"
    ):
        try:
            arguments = (
                json.loads(payload["arguments"])
                if isinstance(payload.get("arguments"), str)
                else None
            )
        except ValueError:
            arguments = None
        command = arguments.get("cmd") if isinstance(arguments, dict) else None
        patch = _codex_shell_patch(command) if isinstance(command, str) else None
        if patch is None:
            return None
        reason = _codex_status_reason(outputs.get(call_id, []))
        if reason:
            _trail(f"{reason}: patch {call_id}")
            return None
        return call_id, "exec_command", nanos, arguments, patch
    if entry.get("type") == "event_msg" and (
        completed_change
        or (payload.get("type") == "patch_apply_end" and payload.get("success") is True)
    ):
        changes = payload.get("changes")
        if not isinstance(changes, dict) or not changes:
            _trail(f"malformed_patch: patch {call_id} changes are absent")
            return None
        return (
            call_id,
            "apply_patch",
            nanos,
            None,
            _codex_native_file_edits(call_id, changes),
        )
    return None


def extract_edits_codex(
    entries: Iterable[dict], session_id: str | None = None
) -> list[dict]:
    """Extract successful native changes and supported shell patches.

    One parent tool-call id can touch several files. Each authored file becomes
    its own edit row under that ``call_id``; ``file_path`` completes the
    EditObservation natural key so the pair joins its per-file Developer
    decision without inventing child call ids.
    """
    material = list(entries)
    ok, transcript_session, cwd = _codex_session_header(material, session_id)
    if not ok:
        return []
    outputs: dict[str, list[object]] = {}
    for entry in material:
        payload = entry.get("payload")
        if (
            entry.get("type") == "response_item"
            and isinstance(payload, dict)
            and payload.get("type") == "function_call_output"
            and isinstance(payload.get("call_id"), str)
        ):
            outputs.setdefault(payload["call_id"], []).append(payload.get("output"))
    edits = []
    for entry in material:
        parsed = _codex_entry_edits(entry, transcript_session, outputs)
        if parsed is None:
            continue
        call_id, tool_name, nanos, arguments, file_edits = parsed
        for identity_path, read_path, edit in file_edits:
            resolved = _codex_edit_path(read_path, cwd, arguments)
            if resolved is None:
                continue
            edits.append(
                {
                    "tool_use_id": call_id,
                    "tool_name": tool_name,
                    # Identity is the patch marker / change-map key as authored
                    # (stable across SessionEnd refires); read_path is the
                    # resolved session-end file location.
                    "file_path": identity_path,
                    "read_path": resolved,
                    "time_unix_nano": nanos,
                    **edit,
                }
            )
    return edits


# The harness seam: per-agent parsers, one shipper. A new harness
# plugs in as one parser + tests; pair-building, caps, the privacy contract,
# and the POST never change.
_PARSERS = {
    "claude-code": extract_edits,
    "codex": extract_edits_codex,
    "pi": extract_edits_pi,
}


# A low edit retention score is ambiguous: the agent revising its own edit and a
# human correcting it look identical. Telling them apart needs the file's
# state *between* two agent edits, and the transcript cannot supply it —
# Claude Code records ``toolUseResult.originalFile`` only for files under
# ~10 KiB (measured over 1,056 samples: none above 9,969 chars, null for
# every larger file). A transcript-only baseline would therefore exist for
# small files and vanish for large ones, and a gap that tracks file size
# biases every label derived from it.
#
# So two hooks (``sediment transcript snapshot``) read the file itself.
# PreToolUse stores its line hashes just before the edit, and PostToolUse
# stores them just after. The window between edit i and edit i+1 on one file is
# then ``post_i`` vs ``pre_{i+1}``: whatever changed in there, this agent did
# not do. The last edit's window closes against the Session-end content that the
# extractor already reads. A change that lands before the PostToolUse read, such
# as a formatter hook running beside this one, counts as part of the edit.
#
# Hashes, never lines: the cache is local-only and never shipped, and the
# wire carries counts alone. A window whose baseline is unobservable is
# omitted, never reported as zero (AGENTS.md, absent-never-guessed).


# Filename-safe, and never an all-dots name. The charset alone still admits
# "." and "..", which are not children of anything — and this id becomes a
# path that `_clear_cache` deletes, so a payload carrying ".." would walk out
# of the cache root and take a sibling session's snapshots with it.
_SAFE_ID = re.compile(r"^(?!\.+$)[A-Za-z0-9._-]{1,128}$")
# ponytail: a crashed session leaves its dir behind; SessionEnd sweeps
# siblings older than this. Raise it if sessions legitimately outlive it.
_CACHE_TTL_S = 7 * 24 * 3600


def _cache_root() -> Path | None:
    """The directory holding every session's snapshots, or None when no
    cache base is resolvable.

    The ``sediment/deltas`` segments are appended under *any* base, the
    override included, so this path is always one this hook created. That is
    what makes the stale-session sweep in :func:`_clear_cache` safe: it
    deletes children of this directory, and pointing the override at a home
    directory must never turn that into deleting the home directory's
    contents.

    A missing home (``HOME`` unset and no passwd entry — a minimal
    container) must not gate the emit: the cache no-ops and the session
    ships without deltas.
    """
    base = os.environ.get("SEDIMENT_DELTA_CACHE") or os.environ.get("XDG_CACHE_HOME")
    if not base:
        try:
            base = str(Path.home() / ".cache")
        except RuntimeError:
            return None
    return Path(base) / "sediment" / "deltas"


def _cache_dir(session_id: str) -> Path | None:
    """This session's snapshot dir, or None when there is nothing to cache.

    None when the id is not filename-safe, or when no cache base is
    resolvable — the cache is an optimization and never gates the emit.
    """
    if not _SAFE_ID.match(session_id):
        return None
    root = _cache_root()
    if root is None:
        return None
    return root / session_id


def _line_hashes(text: str) -> list[str]:
    """Per-line digests — enough to diff, never enough to reconstruct."""
    return [
        hashlib.blake2b(line.encode("utf-8", "replace"), digest_size=8).hexdigest()
        for line in text.splitlines()
    ]


def _file_digest(text: str) -> str:
    """Unlike line hashes, this comparison includes the final newline."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _file_hashes(file_path: str, *, created: bool) -> tuple[list[str], str] | None:
    """The file's current line hashes, or None when it can't be read."""
    try:
        text = Path(file_path).read_text(encoding="utf-8")
        return _line_hashes(text), _file_digest(text)
    except FileNotFoundError as exc:
        if created:
            return [], ""  # the call will create the file: no prior lines, not a gap
        error: Exception = exc
    except (OSError, ValueError) as exc:
        error = exc
    reason = type(error).__name__
    _trail(f"edit snapshot unreadable for {file_path} ({reason}); window skipped")
    return None


def _snapshot_target(hook: dict) -> tuple[Path, str, str] | None:
    """The cache record, call ID and file of one supported edit call."""
    match hook:
        case {
            "session_id": str(session_id),
            "tool_use_id": str(call_id),
            "tool_name": str(tool_name),
            "tool_input": {"file_path": str(file_path)},
        } if file_path and tool_name in _SNAPSHOT_TOOLS and _SAFE_ID.match(call_id):
            if directory := _cache_dir(session_id):
                return directory / f"{call_id}.json", call_id, file_path
    return None


def cmd_snapshot(hook: dict) -> None:
    """Record one edit call's line hashes, before or after the tool runs.

    One file per call rather than appends to a shared log: parallel edit calls
    would interleave a shared file, and a per-call name needs no lock. Each
    phase hashes what is on disk. Nothing predicts what a tool will write.
    """
    phase = hook.get("hook_event_name")
    target = _snapshot_target(hook)
    if target is None or phase not in ("PreToolUse", "PostToolUse"):
        return
    path, call_id, file_path = target
    now = time.time_ns()
    if phase == "PreToolUse":
        if (before := _file_hashes(file_path, created=True)) is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        # PreToolUse fires in edit order, so ``ts`` orders the windows.
        record: dict[str, object] = dict(call_id=call_id, file_path=file_path)
        record.update(version=2, ts=now, pre=before[0], pre_digest=before[1], post=None)
    else:
        found = _read_snapshot(path)
        if found is None or found["file_path"] != file_path:
            return  # without the state before the edit, this file has a gap
        record = found
        after = _file_hashes(file_path, created=False)
        if after is None:
            return
        record.update(post=after[0], post_digest=after[1], post_ts=time.time_ns())
    path.write_text(json.dumps(record), encoding="utf-8")


def _read_snapshot(path: Path) -> dict | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    match record:
        case {
            "version": 2,
            "call_id": str(),
            "file_path": str(),
            "ts": int(),
            "pre": list(),
            "post": list() | None,
        }:
            if record["post"] is None or isinstance(record.get("post_ts"), int):
                return record
    return None


def _load_snapshots(session_id: str) -> list[dict]:
    directory = _cache_dir(session_id)
    if directory is None:
        return []
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return []
    records = map(_read_snapshot, entries)
    return [record for record in records if record is not None]


def _clear_cache(session_id: str) -> None:
    """Drop this session's snapshots, and any left by a session that died.

    Only ever deletes children of :func:`_cache_root`, and only ones whose
    name is a session id this hook could have written — a stray file or
    directory sharing the cache root is left alone.
    """
    directory = _cache_dir(session_id)
    if directory is None:
        return
    shutil.rmtree(directory, ignore_errors=True)
    root = _cache_root()
    if root is None:
        return
    cutoff = time.time() - _CACHE_TTL_S
    try:
        siblings = list(root.iterdir())
    except OSError:
        return
    for sibling in siblings:
        if not (sibling.is_dir() and _SAFE_ID.match(sibling.name)):
            continue
        try:
            if sibling.stat().st_mtime < cutoff:
                shutil.rmtree(sibling, ignore_errors=True)
        except OSError:
            continue


def _line_delta(before: list[str], after: list[str]) -> tuple[int, int]:
    """(lines_added, lines_removed) between two line-hash sequences.

    ``autojunk=False``: the default heuristic treats any line recurring in
    more than 1% of a long file as junk, which would quietly distort counts
    on exactly the large files this path exists to cover.
    """
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    added = removed = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            removed += i2 - i1
        if tag in ("replace", "insert"):
            added += j2 - j1
    return added, removed


def _window_path(path: str) -> str:
    """Fold redundant separators and dot segments, keeping symlink-sensitive .. intact."""
    return str(Path(path))


def external_deltas(
    snapshots: list[dict],
    observed_file_states: dict[str, str | None],
    applied: set[str],
) -> dict[str, tuple[int, int]]:
    """Per applied edit call, the lines something other than this agent changed.

    Windows are delimited by **applied** edits only. A call the transcript
    shows as rejected or failed never touched the file, so it is transparent
    here: letting one close the preceding window would end that window early
    and strand everything after it on a call that ships no pair. The result
    would be a confident ``(0, 0)`` for the very pattern this measurement
    exists to catch — the agent edits, the developer rejects its next
    proposal, then fixes the file by hand.

    ``applied`` holds tool-use ids (MultiEdit parts share one parent id and
    one window). Only ``post`` opens a window, and only ``pre`` closes one, so
    an edit whose post state was never read still closes its predecessor's
    window. When the next edit started before this one's file was read, the
    two overlap and neither state separates them.
    """
    states = {_window_path(path): text for path, text in observed_file_states.items()}
    by_file: dict[str, list[dict]] = {}
    for snap in sorted(snapshots, key=lambda s: (s["ts"], s["call_id"])):
        if snap["call_id"] in applied:
            by_file.setdefault(_window_path(snap["file_path"]), []).append(snap)
    out: dict[str, tuple[int, int]] = {}
    for file_path, snaps in by_file.items():
        for index, snap in enumerate(snaps):
            opened = snap["post"]
            if opened is None:  # post state never read — no window to open
                continue
            if index + 1 < len(snaps):
                if snaps[index + 1]["ts"] < snap["post_ts"]:
                    continue
                closed = snaps[index + 1]["pre"]
            else:
                observed_file_text = states.get(file_path)
                if observed_file_text is None:  # unreadable — absent, not zero
                    continue
                closed = _line_hashes(observed_file_text)
            out[snap["call_id"]] = _line_delta(opened, closed)
    return out


def _edit_read_path(edit: dict) -> str:
    """Disk path for session-end content; falls back to the shipped identity."""
    read_path = edit.get("read_path")
    return read_path if isinstance(read_path, str) and read_path else edit["file_path"]


def _observed_file_states(edits: list[dict]) -> tuple[dict[str, str | None], set[str]]:
    """Read each edited file's session-end content from disk, once per path.

    A missing file reads as ``""`` (the edit fully discarded by deletion — a
    legitimate zero-survival observation). Any other failure reads as ``None``
    and drops that file's pairs: an unobservable session-end state is a capture
    gap, not a zero. Codex edits may carry a ``read_path`` (Move destination)
    distinct from the V4A identity ``file_path``.
    """
    missing: set[str] = set()
    observed_file_states: dict[str, str | None] = {}
    for path in {_edit_read_path(e) for e in edits}:
        try:
            observed_file_states[path] = Path(path).read_text(encoding="utf-8")
        except FileNotFoundError:
            target = Path(path)
            if target.is_symlink() or not target.parent.is_dir():
                _trail(
                    f"observation_unreadable: unresolved file path {path}; pairs dropped"
                )
                observed_file_states[path] = None
            else:
                missing.add(path)
                observed_file_states[path] = ""
        except (OSError, UnicodeError, ValueError) as exc:
            _trail(
                f"observation_unreadable: observed file state unreadable for {path} ({exc}); pairs dropped"
            )
            observed_file_states[path] = None
    return observed_file_states, missing


def _observed_text_for_edit(
    edit: dict, observed_file_states: dict[str, str | None], missing: set[str]
) -> str | None:
    """Resolve the paired observation text for one applied edit.

    File tools use the whole-file session-end state. NotebookEdit pairs the
    addressed cell's source; an unresolvable cell is a gap for that edit only.
    """
    path = _edit_read_path(edit)
    if (
        path in missing
        and not edit["applied_text"]
        and edit["tool_name"] in ("Write", "write")
    ):
        _trail("observation_unreadable reason=empty_write_file_missing skipped_edits=1")
        return None
    raw = observed_file_states[path]
    if edit["tool_name"] != _NOTEBOOK_EDIT_TOOL:
        return raw
    if raw is None:
        return None
    observed = _notebook_observed_cell_text(raw, edit)
    if observed is None:
        _trail(
            f"notebook cell unresolvable for {edit['file_path']} "
            f"({edit.get('edit_mode')}, cell_id={edit.get('cell_id')!r}); pair dropped"
        )
    return observed


def build_pairs(
    entries: Iterable[dict],
    session_id: str | None = None,
    *,
    agent: str,
    source_path: Path | None = None,
) -> list[dict]:
    """A missing observation window invalidates external counts for that file.

    Edit and Write windows must tile the whole timeline. MultiEdit contributes
    the same kind of window. NotebookEdit never participates.
    """
    edits = (
        extract_edits_pi(entries, session_id, source_path=source_path)
        if agent == "pi"
        else _PARSERS[agent](entries, session_id)
    )
    return _pair_edits(edits, session_id)


def _without_rendered_context(edit: dict, observed_file_text: str) -> dict:
    """Drop context that Claude Code may have rendered instead of copied.

    Its patches can show a leading tab as spaces, so in a file indented with
    tabs the context isn't the file's own text.
    """
    tabbed = observed_file_text.startswith("\t") or "\n\t" in observed_file_text
    if not tabbed or edit["tool_name"] not in _FILE_EDIT_TOOLS:
        return edit
    return {k: v for k, v in edit.items() if not k.startswith("context_")}


def _verified_context(edit: dict, snapshot: dict | None) -> dict:
    """Only real pre/post readings can prove a patch spans the whole file."""
    if (
        not snapshot
        or "context_located" not in edit
        or snapshot["file_path"] != edit["file_path"]
    ):
        return edit
    before, after = edit.get("context_before", ""), edit.get("context_after", "")
    removed = edit["removed_text"]
    # Hunk lines omit their terminator. Test both possible final newlines
    # against the file digests without extending either side beyond its cap.
    for suffix in (after, after + "\n"):
        if len(suffix.encode("utf-8")) > MAX_CONTEXT_BYTES:
            continue
        if _file_digest(before + removed + suffix) == snapshot.get(
            "pre_digest"
        ) and _file_digest(before + suffix) == snapshot.get("post_digest"):
            return {
                **edit,
                "context_before": before,
                "context_after": suffix,
                "context_coverage": "complete",
            }
    return edit


def _stamp_reading(
    pair: dict, readings: dict[tuple[str, str], str], missing: set[str]
) -> None:
    """Share one reading ID across all visible parts of a call on one file."""
    count = pair.pop("part_count", None)
    if count is None and not (
        pair["tool_name"] in ("Write", "write") and not pair["applied_text"]
    ):
        return
    key = pair["tool_use_id"], pair["file_path"]
    if key not in readings:
        state = "missing" if _edit_read_path(pair) in missing else "present"
        readings[key] = f"sediment:read:v1:{uuid4().hex}:{count or 1}:{state}"
    pair["source_event_id"] = readings[key]


def _pair_edits(edits: list[dict], session_id: str | None) -> list[dict]:
    # Taken before the first read. A later extraction is another observation.
    observed_at = datetime.now(UTC).isoformat()
    observed_file_states, missing = _observed_file_states(edits)
    file_edit_ids = {
        edit["tool_use_id"] for edit in edits if edit["tool_name"] in _FILE_EDIT_TOOLS
    }
    snapshots = _load_snapshots(session_id) if session_id else []
    by_call = {snap["call_id"]: snap for snap in snapshots}
    deltas = external_deltas(snapshots, observed_file_states, file_edit_ids)
    shippable, holed = [], set()
    for edit in edits:
        observed_file_text = _observed_text_for_edit(
            edit, observed_file_states, missing
        )
        if observed_file_text is None:
            if edit["tool_name"] in _FILE_EDIT_TOOLS:
                holed.add(_window_path(edit["file_path"]))
            continue
        if _over_cap(edit["applied_text"]) or _over_cap(observed_file_text):
            _trail(f"pair over {MAX_TEXT_BYTES}B for {edit['file_path']}; dropped")
            if edit["tool_name"] in _FILE_EDIT_TOOLS:
                holed.add(_window_path(edit["file_path"]))
            continue
        shippable.append((edit, observed_file_text))
    for edit in edits:
        if edit["tool_name"] not in _FILE_EDIT_TOOLS:
            continue
        if edit["tool_use_id"] not in deltas:
            holed.add(_window_path(edit["file_path"]))
    readings: dict[tuple[str, str], str] = {}
    pairs = []
    for edit, observed_file_text in shippable:
        pair = {
            **_verified_context(
                _without_rendered_context(edit, observed_file_text),
                by_call.get(edit["tool_use_id"]),
            ),
            "observed_file_text": observed_file_text,
            "observed_at": observed_at,
        }
        _stamp_reading(pair, readings, missing)
        pair.pop("read_path", None)
        if (
            edit["tool_name"] in _FILE_EDIT_TOOLS
            and _window_path(edit["file_path"]) not in holed
            and edit["tool_use_id"] in deltas
        ):
            pair["external_lines_added"], pair["external_lines_removed"] = deltas[
                edit["tool_use_id"]
            ]
        pairs.append(pair)
    return pairs


def _iso_from_ns(time_unix_nano: int) -> str:
    secs, nanos = divmod(time_unix_nano, 1_000_000_000)
    return (
        datetime.fromtimestamp(secs, tz=UTC)
        .replace(microsecond=nanos // 1000)
        .isoformat()
    )


def _operation(edit: dict) -> str:
    """The change that the transcript documents. A plain write is a replacement."""
    cell = {"insert": "create", "delete": "delete"}.get(edit.get("edit_mode", ""))
    return edit.get("operation") or cell or "replace"


def _edit_fields(edit: dict) -> dict[str, object]:
    """The wire fields that applied and refused parts share."""
    fields: dict[str, object] = {
        "file_path": edit["file_path"],
        "call_ref_kind": "tool_call",
        "call_ref_id": edit["tool_use_id"],
        "tool_name": edit["tool_name"],
        "operation": _operation(edit),
        "occurred_at": _iso_from_ns(edit["time_unix_nano"]),
    }
    optional = (
        "source_event_id",
        "edit_part_index",
        "removed_text",
        "context_before",
        "context_after",
        "context_coverage",
    )
    fields.update((name, edit[name]) for name in optional if name in edit)
    if _over_cap(edit.get("removed_text", "")):
        # The API would skip the whole event for an optional field.
        _trail(f"removed text over {MAX_TEXT_BYTES}B for {edit['file_path']}; omitted")
        del fields["removed_text"]
    return fields


def build_payload(
    session_id: str,
    pairs: list[dict],
    *,
    agent: str,
    rejected: list[dict] | None = None,
    linkages: list[dict] | None = None,
) -> dict:
    """The native ``POST /v1/events`` batch envelope for the session.

    Applied edits ship as ``edit_observation``; refused ones ship as
    ``rejected_edit``; correction retries ship as ``retry_linkage``.
    Publication packs these independent events into bounded requests.
    """
    user_id = delivery.resource_user_id()
    user_field = {"user_id": user_id} if user_id else {}

    events: list[dict] = [
        {
            "kind": EVENT_NAME,
            "session_id": session_id,
            **user_field,
            "agent_harness": agent,
            **_edit_fields(p),
            "applied_text": p["applied_text"],
            "observed_file_text": p["observed_file_text"],
            "observed_at": p["observed_at"],
            # Omitted, never zeroed, when no window covered the call.
            **{
                k: p[k]
                for k in ("external_lines_added", "external_lines_removed")
                if k in p
            },
        }
        for p in pairs
    ]
    events += [
        {
            "kind": REJECTED_EVENT_NAME,
            "session_id": session_id,
            **user_field,
            "agent_harness": agent,
            **_edit_fields(r),
            # A refused edit never reached the file, so there is no
            # observed file state to ship.
            "proposed": r["proposed"],
        }
        for r in rejected or []
    ]
    events += [
        {
            "kind": RETRY_LINKAGE_EVENT_NAME,
            "session_id": session_id,
            **user_field,
            "agent_harness": agent,
            "file_path": linkage["file_path"],
            "tool_name": linkage["tool_name"],
            "rejected_call_id": linkage["rejected_call_id"],
            "accepted_call_id": linkage["accepted_call_id"],
            "occurred_at": _iso_from_ns(linkage["time_unix_nano"]),
        }
        for linkage in linkages or []
    ]
    return {"schema_version": 1, "events": events}


def _validated_endpoint(configured: str | None) -> str | None:
    """Validate an explicit capture endpoint without including its value in errors."""
    if not configured:
        return None
    return delivery.configured_destination(
        "events", {"SEDIMENT_EVENTS_ENDPOINT": configured}
    )


def _endpoint() -> str | None:
    # Deliberately NOT OTEL_EXPORTER_OTLP_ENDPOINT: a generic collector must
    # never receive edit text because another tool enabled shared telemetry.
    try:
        return _validated_endpoint(os.environ.get("SEDIMENT_EVENTS_ENDPOINT"))
    except ValueError:
        _trail(
            "configured ingest endpoint rejected; remote endpoints require HTTPS "
            "and HTTP is limited to literal loopback hosts"
        )
        return None


def _prepare_requests(
    url: str, payload: dict
) -> tuple[list[tuple[delivery.DeliveryRequest, int]], int]:
    """Pack this client's independent events, encoding each event once.

    Preserve the same JSON encoding as Cursor, including envelope and separators.
    """
    prefix = b'{"schema_version": 1, "events": ['
    suffix = b"]}"
    capacity = delivery.MAX_ENTRY_BYTES - len(prefix) - len(suffix)
    prepared = []
    chunk = bytearray()
    count = oversized = 0

    def finish() -> None:
        body = prefix + chunk + suffix
        prepared.append((delivery.prepare_request("events", url, body), count))
        chunk.clear()

    for event in payload["events"]:
        ready = delivery.prepare_event(event)
        encoded = json.dumps(ready, allow_nan=False).encode("utf-8")
        texts = (ready.get("applied_text", ""), ready.get("observed_file_text", ""))
        # Redaction can lengthen a text past the bound that the API accepts.
        if len(encoded) > capacity or any(map(_over_cap, texts)):
            oversized += 1
            continue
        if count == MAX_EVENTS_PER_BATCH or (
            chunk and len(chunk) + 2 + len(encoded) > capacity
        ):
            finish()
            count = 0
        if chunk:
            chunk.extend(b", ")
        chunk.extend(encoded)
        count += 1
    if chunk:
        finish()
    return prepared, oversized


def _unknown_evidence(events: list[dict]) -> dict[str, int]:
    """Count absent evidence. An absent value never means zero or none."""
    observed = [event for event in events if event["kind"] == EVENT_NAME]
    deletions = [event for event in observed if event["operation"] == "delete"]
    return {
        "deletion_context": sum(
            e.get("context_coverage") != "complete" for e in deletions
        ),
        "external_lines": sum("external_lines_added" not in e for e in observed),
    }


def _publish(url: str, payload: dict) -> bool:
    """Attempt each prepared request once and report publication by unit."""
    candidates = Counter(event["kind"] for event in payload["events"])
    prepared, oversized = _prepare_requests(url, payload)
    attempts: Counter[str] = Counter()
    counts: Counter[str] = Counter()
    remaining = []
    for index, (request, records) in enumerate(prepared):
        try:
            result = delivery.deliver(request)
            status = result.status
            if status not in {
                "queued",
                "acknowledged",
                "pending",
                "blocked",
                "declined",
            }:
                status = "invalid_disposition"
        except Exception as exc:
            # Exception text can contain payloads or credentials. These reasons
            # describe the boundary only; the attempted request isn't a suffix.
            status = "io_error" if isinstance(exc, OSError) else "publication_error"
            remaining = prepared[index + 1 :]
        attempts[status] += 1
        counts[status] += records
        if remaining:
            break
    queued = attempts.pop("queued", 0)
    acknowledged = attempts.pop("acknowledged", 0)
    part_counts = Counter(
        e["source_event_id"]
        for e in payload["events"]
        if e["kind"] == EVENT_NAME and "edit_part_index" in e and "source_event_id" in e
    )
    missing_parts = sum(
        max(0, int(reading.split(":")[-2]) - count)
        for reading, count in part_counts.items()
        if reading.startswith("sediment:read:v1:")
    )
    complete = not (oversized or attempts or missing_parts)
    summary = {
        "candidate_records": {
            "edit_observations": candidates[EVENT_NAME],
            "rejected_edits": candidates[REJECTED_EVENT_NAME],
            "retry_linkages": candidates[RETRY_LINKAGE_EVENT_NAME],
        },
        "unknown_evidence": _unknown_evidence(payload["events"]),
        "prepared_requests": len(prepared),
        "prepared_records": sum(count for _, count in prepared),
        "queued_requests": queued,
        "queued_records": counts.pop("queued", 0),
        "acknowledged_requests": acknowledged,
        "acknowledged_records": counts.pop("acknowledged", 0),
        "unsuccessful_requests": attempts,
        "unsuccessful_records": counts,
        "record_too_large": oversized,
        "missing_edit_parts": missing_parts,
        "unsubmitted_requests": len(remaining),
        "unsubmitted_records": sum(count for _, count in remaining),
        "delivery_mode": "buffered"
        if os.environ.get("SEDIMENT_DELIVERY_DIR")
        else "best_effort",
        "outcome": "complete" if complete else "partial",
    }
    _trail("emission_summary " + json.dumps(summary, sort_keys=True))
    if not complete:
        _trail(
            "partial_publication; snapshots retained; queued requests remain replayable; "
            "observations not durably enqueued can be lost and snapshots cannot reconstruct them"
        )
    return complete


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        exit_on_error=False,
        allow_abbrev=False,
        prog="sediment transcript",
        usage="%(prog)s [-h] [snapshot] --agent {" + ",".join(_PARSERS) + "}",
        description="Read one hook event on stdin: a JSON object with "
        "session_id and transcript_path. Extract the Session's Edit "
        "observations from that agent transcript, and send them to "
        "SEDIMENT_EVENTS_ENDPOINT. For Claude Code, also send Rejected edits and "
        "Retry linkages. Agent session-end hooks run this command. Run it "
        "yourself to recover a Session that ended without its extractor. The "
        "command always exits 0 and reports problems on stderr. If "
        "SEDIMENT_EVENTS_ENDPOINT is unset, it does nothing.",
    )
    parser.add_argument(
        "snapshot",
        nargs="?",
        choices=("snapshot",),
        help="run as the PreToolUse and PostToolUse hook instead: record line "
        "hashes around one edit call in a local cache; must come before --agent",
    )
    parser.add_argument(
        "--agent",
        required=True,
        choices=tuple(_PARSERS),
        help="agent harness that wrote the transcript",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except argparse.ArgumentError as exc:
        _trail(f"{exc}; skipping")
        return 0
    except SystemExit:
        return 0
    return run(args.agent, args.snapshot)


def run(
    agent: Literal["claude-code", "codex", "pi"], snapshot: Literal["snapshot"] | None
) -> int:
    try:
        url = _endpoint()
        if url is None:
            return 0
        hook = json.loads(sys.stdin.read() or "{}")
        if not isinstance(hook, dict):
            return 0
        if snapshot:  # positional: the PreToolUse and PostToolUse hook
            cmd_snapshot(hook)
            return 0
        session_id = hook.get("session_id")
        transcript_path = hook.get("transcript_path")
        if not (
            isinstance(session_id, str)
            and session_id
            and isinstance(transcript_path, str)
            and transcript_path
        ):
            return 0

        path = Path(transcript_path)
        entries = _iter_jsonl(path)
        if agent == "claude-code":
            edits, rejected, linkages = _parse_claude_transcript(entries, session_id)
            pairs = _pair_edits(edits, session_id)
        else:
            rejected, linkages = [], []
            pairs = build_pairs(
                list(entries), session_id, agent=agent, source_path=path
            )
        if pairs or rejected or linkages:
            complete = _publish(
                url,
                build_payload(
                    session_id,
                    pairs,
                    agent=agent,
                    rejected=rejected,
                    linkages=linkages,
                ),
            )
            if not complete:
                return 0
        # Durable enqueue or acknowledged direct delivery owns the prepared
        # bytes. A decline preserves snapshots; replay never re-extracts them.
        _clear_cache(session_id)
    except Exception:
        _trail("emit failed; Edit observation coverage is incomplete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
