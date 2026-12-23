#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Record and read a Sediment pytest run as compact text for a coding agent.

This is a trial prototype. It wraps VizTracer (not a project dependency) and
turns its timeline JSON into a searchable call tree. Install VizTracer only for
the run, for example:

  uv run --with viztracer==1.1.1 python scripts/sediment_trace.py --help

Traces hold whatever the test handled (secrets included). Default output is a
temporary directory; do not commit traces.

Inspired by Pinpoint (https://github.com/multipletwigs/pinpoint): show → find →
call. Generators appear as one VizTracer event per resume/yield. When VizTracer's
circular buffer fills, every reading command prints that the trace is incomplete.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Sequence

# Pinned version used in verification. Keep the --with pin in sync with this.
VIZTRACER_VERSION = "1.1.1"

# Preview limits (overview vs call detail). Values are already stringified by
# VizTracer (repr); we only shorten and annotate size.
OVERVIEW_MAX_CHARS = 72
DETAIL_MAX_CHARS = 4000
TREE_ARG_CHARS = 40

DEFAULT_TRACER_ENTRIES = 1_000_000

_REPO_MARKERS = ("packages/core", "packages/capture", "pyproject.toml")
# Path prefixes passed to VizTracer include_files (startswith match). Root
# conftest.py is listed so postgres_store and other session fixtures are kept;
# packages/ covers every workspace package and its tests.
_INCLUDE_PREFIXES = (
    "packages",
    "apps",
    "cli",
    "sim",
    "conftest.py",
)


# ---------------------------------------------------------------------------
# Repo / trace paths
# ---------------------------------------------------------------------------


def find_repo_root(start: Path | None = None) -> Path:
    """Walk upward until Sediment layout markers appear."""
    cur = (start or Path.cwd()).resolve()
    for candidate in (cur, *cur.parents):
        if all((candidate / marker).exists() for marker in _REPO_MARKERS):
            return candidate
    raise SystemExit(
        "Could not find the Sediment repository root (expected packages/core, "
        "packages/capture, and pyproject.toml). Run from inside the checkout."
    )


def sediment_include_dirs(repo: Path) -> list[str]:
    """Absolute path prefixes VizTracer should keep (Sediment code only)."""
    paths: list[str] = []
    for rel in _INCLUDE_PREFIXES:
        candidate = (repo / rel).resolve()
        if candidate.exists():
            paths.append(str(candidate))
    if not paths:
        raise SystemExit(f"No Sediment package directories found under {repo}")
    return paths


def is_sediment_path(path: str, include_prefixes: Sequence[str]) -> bool:
    if not path:
        return False
    resolved = str(Path(path).resolve()) if path.startswith("/") else path
    return any(resolved.startswith(prefix) for prefix in include_prefixes)


def default_trace_dir() -> Path:
    base = Path(os.environ.get("SEDIMENT_TRACE_DIR", tempfile.gettempdir())) / "sediment-traces"
    base.mkdir(parents=True, exist_ok=True)
    return base


def last_pointer_path(trace_dir: Path) -> Path:
    return trace_dir / "last.json"


def write_last_pointer(trace_dir: Path, trace_path: Path, meta: dict[str, Any]) -> None:
    payload = {"trace": str(trace_path.resolve()), **meta}
    last_pointer_path(trace_dir).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def resolve_trace_path(trace_dir: Path, trace_arg: str | None) -> Path:
    if trace_arg:
        path = Path(trace_arg).expanduser()
        if not path.is_absolute():
            candidate = trace_dir / path
            path = candidate if candidate.exists() else Path(trace_arg)
        path = path.resolve()
        if not path.is_file():
            raise SystemExit(f"Trace not found: {path}")
        return path
    pointer = last_pointer_path(trace_dir)
    if not pointer.is_file():
        raise SystemExit(
            f"No last trace. Pass a path, or record one first (looked in {pointer})."
        )
    data = json.loads(pointer.read_text(encoding="utf-8"))
    path = Path(data["trace"])
    if not path.is_file():
        raise SystemExit(f"Last trace missing on disk: {path}")
    return path


# ---------------------------------------------------------------------------
# Value previews
# ---------------------------------------------------------------------------

_EXCEPTION_RE = re.compile(
    r"^(?:exceptions\.)?([A-Za-z_][\w.]*)\((.*)\)$",
    re.DOTALL,
)
_LIST_RE = re.compile(r"^\[(.*)\]$", re.DOTALL)
_TUPLE_RE = re.compile(r"^\((.*)\)$", re.DOTALL)
_SET_RE = re.compile(r"^(?:set\(|\{)(.*)(?:\)|\})$", re.DOTALL)
_DICT_RE = re.compile(r"^\{(.*)\}$", re.DOTALL)


def _count_top_level_items(inner: str) -> int | None:
    """Count comma-separated top-level items inside a collection repr."""
    if not inner.strip():
        return 0
    depth = 0
    in_str: str | None = None
    escape = False
    count = 1
    for ch in inner:
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ("'", '"'):
            in_str = ch
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            count += 1
    return count if depth == 0 else None


def collection_hint(text: str) -> str | None:
    """Return a short size annotation for empty or collection-like reprs."""
    s = text.strip()
    if s in ("None", "True", "False", "..."):
        return None
    if s in ("[]", "()", "set()", "frozenset()"):
        return "0 items"
    if s == "{}":
        return "0 items"
    for kind, regex in (
        ("list", _LIST_RE),
        ("tuple", _TUPLE_RE),
        ("set", _SET_RE),
        ("dict", _DICT_RE),
    ):
        match = regex.match(s)
        if not match:
            continue
        inner = match.group(1)
        # Distinguish empty dict from empty set: "{}" already handled.
        if kind == "set" and s.startswith("{") and ":" in s:
            continue
        if kind == "dict" and s.startswith("{") and ":" not in s and s != "{}":
            # Likely a set written with braces.
            n = _count_top_level_items(inner)
            return None if n is None else f"{n} items"
        n = _count_top_level_items(inner)
        if n is None:
            return None
        if kind == "dict":
            return f"{n} keys"
        return f"{n} items"
    if (s.startswith("'") and s.endswith("'")) or (s.startswith('"') and s.endswith('"')):
        # Approximate string length from the repr body.
        body = s[1:-1]
        return f"{len(body)} chars"
    return None


def shorten(text: str | None, max_chars: int) -> str:
    if text is None:
        return "∅"
    s = text if isinstance(text, str) else repr(text)
    hint = collection_hint(s)
    if len(s) <= max_chars:
        return f"{s}  ({hint})" if hint and hint.startswith("0 ") else s
    head = max_chars // 2
    tail = max_chars - head - 1
    truncated = f"{s[:head]}…{s[-tail:]}"
    parts = [truncated, f"{len(s)} chars"]
    if hint:
        parts.append(hint)
    return f"{truncated}  ({', '.join(parts[1:])})"


def looks_like_exception(text: str | None) -> bool:
    """True when a VizTracer return_value looks like a raised exception object."""
    if not text:
        return False
    match = _EXCEPTION_RE.match(text.strip())
    if not match:
        return False
    # Avoid treating ordinary constructor reprs (Fact(...), Path(...)) as throws.
    leaf = match.group(1).rsplit(".", 1)[-1]
    return leaf.endswith(("Error", "Exception", "Warning", "Exit", "Interrupt"))


# ---------------------------------------------------------------------------
# Trace model
# ---------------------------------------------------------------------------


@dataclass
class Call:
    index: int  # 1-based, stable for show/find/call
    name: str
    file: str
    line: int
    ts: float
    dur: float
    func_args: dict[str, str]
    return_value: str | None
    threw: bool
    exception: str | None
    children: list[Call] = field(default_factory=list)
    # Generator resumes share a name/file/line; VizTracer emits one event each.
    generator_resume: bool = False

    @property
    def qualname(self) -> str:
        base = self.name.split(" (", 1)[0]
        return base

    @property
    def location(self) -> str:
        if self.file:
            short = self.file
            return f"{short}:{self.line}" if self.line else short
        return "?"


@dataclass
class Trace:
    path: Path
    overflow: bool
    viztracer_version: str | None
    calls: list[Call]  # roots
    flat: list[Call]  # depth-first, index order
    exception_events: list[dict[str, Any]]
    raw_event_count: int


def _parse_name(raw: str) -> tuple[str, str, int]:
    """Split 'fn (path:line)' into name, file, line."""
    match = re.match(r"^(.*) \((.+):(\d+)\)$", raw)
    if not match:
        return raw, "", 0
    return match.group(1), match.group(2), int(match.group(3))


def _build_tree(events: list[dict[str, Any]], exceptions: list[dict[str, Any]], generator_keys: set[tuple[str, str, int]]) -> list[Call]:
    """Nest complete events by time containment (per thread)."""
    by_tid: dict[Any, list[dict[str, Any]]] = {}
    for ev in events:
        by_tid.setdefault(ev.get("tid"), []).append(ev)

    roots: list[Call] = []
    counter = 0

    def exc_for(ts: float, dur: float) -> str | None:
        end = ts + dur
        for ex in exceptions:
            ets = float(ex.get("ts", -1))
            if ts <= ets <= end:
                return str(ex.get("name") or "Exception")
        return None

    def nest(sorted_evs: list[dict[str, Any]]) -> list[Call]:
        nonlocal counter
        result: list[Call] = []
        i = 0
        n = len(sorted_evs)
        while i < n:
            ev = sorted_evs[i]
            ts = float(ev.get("ts", 0.0))
            dur = float(ev.get("dur", 0.0))
            end = ts + dur
            contained: list[dict[str, Any]] = []
            j = i + 1
            while j < n:
                other = sorted_evs[j]
                ots = float(other.get("ts", 0.0))
                odur = float(other.get("dur", 0.0))
                if ots >= end:
                    break
                if ots + odur <= end + 1e-6:
                    contained.append(other)
                    j += 1
                else:
                    # Starts inside but ends outside — still treat as child attempt
                    # by taking it as sibling to avoid infinite confusion.
                    break
            counter += 1
            name, file, line = _parse_name(str(ev.get("name", "?")))
            args = ev.get("args") or {}
            func_args = args.get("func_args") or {}
            if not isinstance(func_args, dict):
                func_args = {"_": str(func_args)}
            func_args = {str(k): str(v) for k, v in func_args.items()}
            ret = args.get("return_value")
            ret_s = None if ret is None else str(ret)
            ex_event = exc_for(ts, dur)
            # Parents that catch still contain the instant exception event; only
            # mark frames whose return_value is the exception object itself.
            threw = bool(ret_s and looks_like_exception(ret_s))
            ex = (ret_s if threw else None) or (ex_event if threw else None)
            children = nest(contained)
            call = Call(
                index=counter,
                name=name,
                file=file,
                line=line,
                ts=ts,
                dur=dur,
                func_args=func_args,
                return_value=ret_s,
                threw=threw,
                exception=ex if threw else None,
                children=children,
            )
            result.append(call)
            i = j
        # Mark resumes only for functions whose source contains `yield`.
        occurred: dict[tuple[str, str, int], int] = {}
        for call in result:
            key = (call.name, call.file, call.line)
            if key in generator_keys:
                occurred[key] = occurred.get(key, 0) + 1
                if occurred[key] > 1:
                    call.generator_resume = True
        return result

    for tid_events in by_tid.values():
        complete = [
            e
            for e in tid_events
            if e.get("ph") == "X"
            and str(e.get("cat") or "").lower() in ("", "fee", "python")
        ]
        complete.sort(key=lambda e: (float(e.get("ts", 0.0)), -float(e.get("dur", 0.0))))
        roots.extend(nest(complete))
    return roots


def _flatten(roots: Sequence[Call]) -> list[Call]:
    out: list[Call] = []

    def walk(nodes: Sequence[Call]) -> None:
        for node in nodes:
            out.append(node)
            walk(node.children)

    walk(roots)
    # Re-number in depth-first order so show/find/call share indices.
    for i, call in enumerate(out, start=1):
        call.index = i
    return out


def _generator_function_keys(data: dict[str, Any]) -> set[tuple[str, str, int]]:
    """Keys (qualname, file, line) for functions whose source contains yield."""
    file_info = data.get("file_info") or {}
    files = file_info.get("files") or {}
    functions = file_info.get("functions") or {}
    keys: set[tuple[str, str, int]] = set()
    for raw_name, loc in functions.items():
        if not isinstance(loc, (list, tuple)) or len(loc) < 2:
            continue
        file_path, line = str(loc[0]), int(loc[1])
        raw_source = files.get(file_path) or files.get(str(Path(file_path).resolve()))
        if not raw_source:
            for candidate, payload in files.items():
                if Path(candidate).name == Path(file_path).name:
                    raw_source = payload
                    break
        if not raw_source:
            continue
        # VizTracer stores [full_text, line_count] (not a line list).
        if isinstance(raw_source, list) and raw_source and isinstance(raw_source[0], str):
            text = raw_source[0]
        elif isinstance(raw_source, str):
            text = raw_source
        else:
            continue
        source_lines = text.splitlines()
        start = max(0, line - 1)
        # Only the body of this function: stop at the next def at the same indent.
        def_line = source_lines[start] if start < len(source_lines) else ""
        indent = len(def_line) - len(def_line.lstrip(" \t"))
        end = start + 1
        while end < len(source_lines):
            raw = source_lines[end]
            stripped = raw.lstrip(" \t")
            if stripped and not stripped.startswith("#"):
                cur_indent = len(raw) - len(stripped)
                if cur_indent <= indent and (
                    stripped.startswith("def ")
                    or stripped.startswith("async def ")
                    or stripped.startswith("class ")
                ):
                    break
            end += 1
            if end - start > 400:
                break
        blob = "\n".join(source_lines[start:end])
        if "yield " in blob or "yield(" in blob:
            qualname, file, lineno = _parse_name(str(raw_name))
            keys.add((qualname, file or file_path, lineno or line))
            keys.add((qualname, file_path, line))
    return keys


def _event_file(name: str) -> str:
    _, file, _ = _parse_name(str(name))
    return file


def filter_sediment_events(
    events: list[dict[str, Any]], include_prefixes: Sequence[str]
) -> list[dict[str, Any]]:
    """Keep metadata/instant events plus complete events under Sediment paths."""
    kept: list[dict[str, Any]] = []
    for ev in events:
        ph = ev.get("ph")
        if ph != "X":
            kept.append(ev)
            continue
        file = _event_file(str(ev.get("name", "")))
        if is_sediment_path(file, include_prefixes):
            kept.append(ev)
    return kept


def load_trace(path: Path, *, all_frames: bool = False) -> Trace:
    with path.open(encoding="utf-8") as fh:
        data = json.load(fh)
    meta = data.get("viztracer_metadata") or {}
    overflow = bool(meta.get("overflow"))
    version = meta.get("version")
    events = data.get("traceEvents") or []
    raw_count = len(events)
    include_prefixes: list[str] = []
    if not all_frames:
        try:
            include_prefixes = sediment_include_dirs(find_repo_root())
        except SystemExit:
            # Trace read outside a checkout: fall back to path heuristics.
            include_prefixes = []
        if include_prefixes:
            events = filter_sediment_events(events, include_prefixes)
        else:
            # Keep frames whose path mentions sediment packages/tests.
            events = [
                e
                for e in events
                if e.get("ph") != "X"
                or "/packages/" in str(e.get("name", ""))
                or "/apps/" in str(e.get("name", ""))
                or "/cli/" in str(e.get("name", ""))
                or "conftest.py" in str(e.get("name", ""))
            ]
    exceptions = [
        e
        for e in events
        if e.get("ph") == "i" and str(e.get("name", "")).startswith("Exception")
    ]
    generator_keys = _generator_function_keys(data)
    roots = _build_tree(events, exceptions, generator_keys)
    flat = _flatten(roots)
    return Trace(
        path=path,
        overflow=overflow,
        viztracer_version=str(version) if version else None,
        calls=roots,
        flat=flat,
        exception_events=exceptions,
        raw_event_count=raw_count,
    )


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def print_incomplete_banner(trace: Trace) -> None:
    if not trace.overflow:
        return
    print(
        "INCOMPLETE TRACE: VizTracer's circular buffer filled and dropped early "
        "calls (viztracer_metadata.overflow=true). Later calls remain; do not "
        "treat missing early frames as evidence they never ran. Re-record with "
        "`record --entries` set higher, or narrow the test.",
        file=sys.stderr,
    )
    print(
        "INCOMPLETE TRACE: buffer overflow — early calls were dropped.",
    )


def format_duration(dur_us: float) -> str:
    """VizTracer durations are microseconds."""
    if dur_us < 1000:
        return f"{dur_us:.0f}µs" if dur_us >= 1 else ""
    ms = dur_us / 1000.0
    if ms < 1000:
        return f"{ms:.1f}ms"
    return f"{ms / 1000.0:.2f}s"


def format_args_overview(func_args: dict[str, str]) -> str:
    if not func_args:
        return "()"
    parts = []
    for key, value in func_args.items():
        parts.append(f"{key}={shorten(value, TREE_ARG_CHARS)}")
    text = ", ".join(parts)
    if len(text) > OVERVIEW_MAX_CHARS:
        return "(" + shorten(text, OVERVIEW_MAX_CHARS) + ")"
    return f"({text})"


def format_return_overview(call: Call) -> str:
    if call.threw:
        msg = call.exception or call.return_value or "Exception"
        return f"✗ {shorten(msg, OVERVIEW_MAX_CHARS)}"
    if call.return_value is None:
        return ""
    return f"→ {shorten(call.return_value, OVERVIEW_MAX_CHARS)}"


def iter_tree_lines(
    nodes: Sequence[Call],
    *,
    prefix: str = "",
    under: int | None = None,
    fn_filter: set[str] | None = None,
) -> Iterator[str]:
    if under is not None:
        target = next((c for c in _flatten(nodes) if c.index == under), None)
        if target is None:
            raise SystemExit(f"No call #{under} in this trace")
        nodes = [target]
        prefix = ""

    def allowed(call: Call) -> bool:
        if not fn_filter:
            return True
        if call.qualname in fn_filter or call.name in fn_filter:
            return True
        return any(allowed(ch) for ch in call.children)

    def emit(call: Call, pad: str, is_last: bool) -> Iterator[str]:
        if fn_filter and not allowed(call):
            return
        branch = "└─" if is_last else "├─"
        resume = " [resume]" if call.generator_resume else ""
        dur = format_duration(call.dur)
        dur_s = f"  {dur}" if dur else ""
        ret = format_return_overview(call)
        ret_s = f"  {ret}" if ret else ""
        loc = Path(call.file).name if call.file else "?"
        line = (
            f"{pad}{branch} #{call.index} {call.qualname}{resume}  "
            f"{loc}:{call.line}{dur_s}  {format_args_overview(call.func_args)}{ret_s}"
        )
        yield line
        child_pad = pad + ("  " if is_last else "│ ")
        visible_children = [c for c in call.children if not fn_filter or allowed(c)]
        for i, child in enumerate(visible_children):
            yield from emit(child, child_pad, i == len(visible_children) - 1)

    visible = [c for c in nodes if not fn_filter or allowed(c)]
    for i, call in enumerate(visible):
        yield from emit(call, prefix, i == len(visible) - 1)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _pytest_worker(nodeid: str) -> int:
    """Child process: run one pytest node with VizTracer around the protocol.

    VizTracer's --include_files ignores an entire call subtree when the parent
    frame is outside the include list. Starting the tracer only for the test
    protocol (via a pytest plugin) avoids wrapping pytest's own import stack,
    so Sediment frames under include_files are kept.
    """
    try:
        from viztracer import VizTracer
    except ImportError:
        print(
            f"VizTracer missing in worker. Use "
            f"`uv run --with viztracer=={VIZTRACER_VERSION}`.",
            file=sys.stderr,
        )
        return 2

    outfile = Path(os.environ["SEDIMENT_TRACE_OUT"])
    entries = int(os.environ.get("SEDIMENT_TRACE_ENTRIES", str(DEFAULT_TRACER_ENTRIES)))
    extra = [a for a in os.environ.get("SEDIMENT_TRACE_PYTEST_ARGS", "").split("\n") if a]

    # Do not pass include_files here: VizTracer ignores an entire subtree when
    # any ancestor frame is outside the include list, and pytest always sits
    # above the test. Scope to Sediment paths when reading the trace instead.
    tracer = VizTracer(
        output_file=str(outfile),
        tracer_entries=entries,
        log_func_args=True,
        log_func_retval=True,
        ignore_c_function=True,
        ignore_frozen=True,
        verbose=0,
    )

    import pytest

    class _SedimentTracePlugin:
        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_protocol(self, item, nextitem):  # noqa: ANN001
            tracer.start()
            try:
                yield
            finally:
                tracer.stop()
                tracer.save(output_file=str(outfile))

    return int(
        pytest.main(
            ["-q", "--tb=short", *extra, nodeid],
            plugins=[_SedimentTracePlugin()],
        )
    )


def cmd_record(args: argparse.Namespace) -> int:
    repo = find_repo_root()
    trace_dir = Path(args.out).expanduser() if args.out else default_trace_dir()
    trace_dir.mkdir(parents=True, exist_ok=True)

    try:
        import viztracer as _vt  # noqa: F401
    except ImportError:
        print(
            f"VizTracer is not installed. Run with:\n"
            f"  uv run --with viztracer=={VIZTRACER_VERSION} "
            f"python scripts/sediment_trace.py record ...",
            file=sys.stderr,
        )
        return 2

    import viztracer

    installed = getattr(viztracer, "__version__", "?")
    if installed != VIZTRACER_VERSION:
        print(
            f"Note: VizTracer {installed} is loaded; this script was verified "
            f"with {VIZTRACER_VERSION}.",
            file=sys.stderr,
        )

    nodeid = args.test
    safe = re.sub(r"[^\w.=+-]+", "_", nodeid)[:120] or "test"
    stamp = time.strftime("%Y%m%dT%H%M%S")
    outfile = trace_dir / f"{stamp}_{safe}.json"

    include = sediment_include_dirs(repo)
    env = os.environ.copy()
    env["SEDIMENT_TRACE_OUT"] = str(outfile)
    env["SEDIMENT_TRACE_ENTRIES"] = str(args.entries)
    env["SEDIMENT_TRACE_PYTEST_ARGS"] = "\n".join(args.pytest_arg or [])

    worker_cmd = [sys.executable, str(Path(__file__).resolve()), "_pytest_worker", nodeid]
    print(f"repo:     {repo}")
    print(f"filter:   {len(include)} Sediment prefixes (applied when reading)")
    print(f"entries:  {args.entries}")
    print(f"output:   {outfile}")
    print(f"running:  {' '.join(worker_cmd)}")

    t0 = time.perf_counter()
    proc = subprocess.run(worker_cmd, cwd=str(repo), env=env)
    elapsed = time.perf_counter() - t0

    if not outfile.is_file():
        print(
            f"VizTracer did not write {outfile} (pytest exit {proc.returncode}).",
            file=sys.stderr,
        )
        return proc.returncode or 1

    size = outfile.stat().st_size
    trace = load_trace(outfile)
    write_last_pointer(
        trace_dir,
        outfile,
        {
            "test": nodeid,
            "seconds": round(elapsed, 3),
            "bytes": size,
            "calls": len(trace.flat),
            "overflow": trace.overflow,
            "viztracer": installed,
            "pytest_exit": proc.returncode,
        },
    )

    print()
    print(f"pytest exit: {proc.returncode}")
    print(f"wall time:   {elapsed:.2f}s (includes VizTracer overhead)")
    print(f"trace size:  {size} bytes")
    print(f"calls kept:  {len(trace.flat)} (of {trace.raw_event_count} raw events)")
    if trace.overflow:
        print(
            "INCOMPLETE TRACE: circular buffer overflow; early calls were dropped."
        )
    print(f"last:        {last_pointer_path(trace_dir)}")
    print()
    print("Next:")
    print("  python scripts/sediment_trace.py show")
    print("  python scripts/sediment_trace.py find <function>")
    print("  python scripts/sediment_trace.py call <n>")
    return proc.returncode


def cmd_show(args: argparse.Namespace) -> int:
    trace_dir = Path(args.out).expanduser() if args.out else default_trace_dir()
    path = resolve_trace_path(trace_dir, args.trace)
    trace = load_trace(path, all_frames=bool(args.all))
    print_incomplete_banner(trace)
    print(f"trace: {path}")
    print(
        f"calls: {len(trace.flat)}  raw_events: {trace.raw_event_count}  "
        f"overflow: {trace.overflow}  viztracer: {trace.viztracer_version or '?'}"
    )
    fn_filter = None
    if args.fn:
        fn_filter = {part.strip() for part in args.fn.split(",") if part.strip()}
    lines = list(
        iter_tree_lines(trace.calls, under=args.under, fn_filter=fn_filter)
    )
    if args.limit and len(lines) > args.limit:
        for line in lines[: args.limit]:
            print(line)
        print(f"… {len(lines) - args.limit} more lines (raise --limit or use --under / --fn)")
    else:
        for line in lines:
            print(line)
    if not lines:
        print("(no matching calls)")
    return 0


def cmd_find(args: argparse.Namespace) -> int:
    trace_dir = Path(args.out).expanduser() if args.out else default_trace_dir()
    path = resolve_trace_path(trace_dir, args.trace)
    trace = load_trace(path, all_frames=bool(args.all))
    print_incomplete_banner(trace)
    needle = args.function
    needle_re = re.compile(needle, re.IGNORECASE) if args.regex else None
    hits: list[Call] = []
    for call in trace.flat:
        haystacks = [call.qualname, call.name, call.file]
        haystacks.extend(call.func_args.values())
        if call.return_value:
            haystacks.append(call.return_value)
        if call.exception:
            haystacks.append(call.exception)
        matched = False
        if needle_re:
            matched = any(needle_re.search(h or "") for h in haystacks)
        else:
            matched = any(needle in (h or "") for h in haystacks)
        if matched:
            hits.append(call)

    print(f"trace: {path}")
    print(f"find: {needle!r}  hits: {len(hits)}")
    limit = args.limit
    for call in hits[:limit]:
        ret = format_return_overview(call)
        resume = " [resume]" if call.generator_resume else ""
        print(
            f"  #{call.index} {call.qualname}{resume}  {call.location}  "
            f"{format_args_overview(call.func_args)}  {ret}"
        )
    if len(hits) > limit:
        print(f"… {len(hits) - limit} more (raise --limit)")
    if hits:
        print(f"Open one: python scripts/sediment_trace.py call {hits[0].index}")
    return 0


def cmd_call(args: argparse.Namespace) -> int:
    trace_dir = Path(args.out).expanduser() if args.out else default_trace_dir()
    path = resolve_trace_path(trace_dir, args.trace)
    trace = load_trace(path, all_frames=bool(args.all))
    print_incomplete_banner(trace)
    try:
        n = int(args.n)
    except ValueError:
        raise SystemExit(f"call number must be an integer, got {args.n!r}") from None
    call = next((c for c in trace.flat if c.index == n), None)
    if call is None:
        raise SystemExit(f"No call #{n}; trace has {len(trace.flat)} calls")

    max_chars = args.max_chars
    print(f"trace: {path}")
    print(f"call #{call.index}  {call.qualname}")
    print(f"file:  {call.file}:{call.line}")
    print(f"time:  ts={call.ts:.3f}µs  dur={format_duration(call.dur) or f'{call.dur:.3f}µs'}")
    if call.generator_resume:
        print("note:  likely generator resume (VizTracer emits one event per yield/next)")
    print("args:")
    if not call.func_args:
        print("  (none)")
    else:
        for key, value in call.func_args.items():
            shown = shorten(value, max_chars)
            print(f"  {key}: {shown}")
            hint = collection_hint(value)
            # Repeat the size only when shorten() did not already embed it.
            if hint and hint not in shown and (
                hint.startswith("0 ") or len(value) > max_chars
            ):
                print(f"       [{hint}]")
    if call.threw:
        print(f"threw: {shorten(call.exception or call.return_value, max_chars)}")
    else:
        shown = shorten(call.return_value, max_chars)
        print(f"return: {shown}")
        if call.return_value:
            hint = collection_hint(call.return_value)
            if hint and hint not in shown and (
                hint.startswith("0 ") or len(call.return_value) > max_chars
            ):
                print(f"        [{hint}]")
    if call.children:
        print(f"children: {len(call.children)}  (show with: show --under {call.index})")
    return 0


def cmd_info(args: argparse.Namespace) -> int:
    trace_dir = Path(args.out).expanduser() if args.out else default_trace_dir()
    pointer = last_pointer_path(trace_dir)
    print(f"trace_dir: {trace_dir}")
    print(f"viztracer_pin: {VIZTRACER_VERSION}")
    if pointer.is_file():
        print(f"last_pointer: {pointer}")
        print(pointer.read_text(encoding="utf-8"))
    else:
        print("last_pointer: (none)")
    if args.trace or pointer.is_file():
        path = resolve_trace_path(trace_dir, args.trace)
        trace = load_trace(path)
        print_incomplete_banner(trace)
        print(f"trace: {path}")
        print(f"bytes: {path.stat().st_size}")
        print(f"overflow: {trace.overflow}")
        print(f"calls: {len(trace.flat)}")
        print(f"raw_events: {trace.raw_event_count}")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    epilog = f"""
What to do first
  1. Record one pytest node (use a full node id from `pytest --collect-only`):
       uv run --with viztracer=={VIZTRACER_VERSION} \\
         python scripts/sediment_trace.py record \\
         packages/core/tests/test_org.py::test_accept[acme-acme]
  2. Read the call tree:
       uv run --with viztracer=={VIZTRACER_VERSION} \\
         python scripts/sediment_trace.py show
  3. Find a function, then open one call:
       ... find store_decision
       ... call 42

Notation in `show`
  #n            call handle for `call` / `show --under`
  file:line     source location inside Sediment packages
  (a=…)         arguments (shortened; empty collections keep a 0-item hint)
  → value       return value (shortened)
  ✗             the call raised (exception text follows)
  [resume]      likely generator resume (one VizTracer event per yield/next)

Incomplete traces
  If VizTracer's circular buffer fills, every command prints INCOMPLETE TRACE
  and `viztracer_metadata.overflow` is true. Raise `record --entries` or narrow
  the test. Missing early frames are not proof those calls never ran.

Scope
  Recording wraps the pytest runtest protocol (fixtures + test body). Reading
  commands keep frames under Sediment packages/apps/cli/sim and root
  conftest.py by default; pass --all to include pytest/stdlib frames captured
  during the test. Arguments and return values are VizTracer's repr strings.
  Default output directory: $TMPDIR/sediment-traces (override with --out or
  SEDIMENT_TRACE_DIR). Do not commit traces.

Verified with VizTracer {VIZTRACER_VERSION}.
""".strip()

    parser = argparse.ArgumentParser(
        prog="sediment_trace.py",
        description=(
            "Record one Sediment pytest under VizTracer and read the call tree "
            "as compact text for a coding agent. Standard library + VizTracer only; "
            "does not import Sediment."
        ),
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--out",
        help="Directory for traces and the last.json pointer (default: temp/sediment-traces)",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_rec = sub.add_parser(
        "record",
        help="Run one pytest node under VizTracer (args + return values).",
        description=(
            "Run a single pytest node with VizTracer, logging function arguments "
            "and return values, limited to Sediment package paths. Writes JSON "
            "under --out and updates last.json."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_rec.add_argument("test", help="Pytest node id, e.g. packages/core/tests/test_org.py::test_accept[acme-acme]")
    p_rec.add_argument(
        "--entries",
        type=int,
        default=DEFAULT_TRACER_ENTRIES,
        help=f"VizTracer circular buffer size (default {DEFAULT_TRACER_ENTRIES})",
    )
    p_rec.add_argument(
        "--pytest-arg",
        action="append",
        default=[],
        help="Extra argument passed to pytest (repeatable), inserted before the node id",
    )
    p_rec.set_defaults(func=cmd_record)

    p_show = sub.add_parser(
        "show",
        help="Print the call tree (file:line, short args/returns).",
        description="Print the call tree for the last trace, or TRACE.",
    )
    p_show.add_argument("trace", nargs="?", help="Trace JSON path (default: last)")
    p_show.add_argument("--under", type=int, help="Only call #N and its descendants")
    p_show.add_argument("--fn", help="Comma-separated function names to keep (plus ancestors)")
    p_show.add_argument("--limit", type=int, default=500, help="Max lines to print (default 500)")
    p_show.add_argument(
        "--all",
        action="store_true",
        help="Include non-Sediment frames (pytest/stdlib) recorded during the test",
    )
    p_show.set_defaults(func=cmd_show)

    p_find = sub.add_parser(
        "find",
        help="List calls whose name, args, or return contain TEXT.",
        description="Search call names, file paths, argument reprs, and return reprs.",
    )
    p_find.add_argument("function", help="Substring to find (or regex with --regex)")
    p_find.add_argument("trace", nargs="?", help="Trace JSON path (default: last)")
    p_find.add_argument("--regex", action="store_true", help="Treat the query as a regex")
    p_find.add_argument("--limit", type=int, default=50, help="Max hits (default 50)")
    p_find.add_argument(
        "--all",
        action="store_true",
        help="Search non-Sediment frames too",
    )
    p_find.set_defaults(func=cmd_find)

    p_call = sub.add_parser(
        "call",
        help="Show full arguments and return/exception for call #N.",
        description="Open one call by the #N handle from show/find.",
    )
    p_call.add_argument("n", help="Call number from show/find")
    p_call.add_argument("trace", nargs="?", help="Trace JSON path (default: last)")
    p_call.add_argument(
        "--max-chars",
        type=int,
        default=DETAIL_MAX_CHARS,
        help=f"Max characters per value (default {DETAIL_MAX_CHARS})",
    )
    p_call.add_argument(
        "--all",
        action="store_true",
        help="Number calls including non-Sediment frames (must match show --all)",
    )
    p_call.set_defaults(func=cmd_call)

    p_info = sub.add_parser("info", help="Show last-trace pointer and overflow flag.")
    p_info.add_argument("trace", nargs="?", help="Trace JSON path (default: last)")
    p_info.set_defaults(func=cmd_info)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    argv_list = list(sys.argv[1:] if argv is None else argv)
    # Internal worker entry (spawned by `record`); not part of the public CLI.
    if argv_list and argv_list[0] == "_pytest_worker":
        if len(argv_list) < 2:
            raise SystemExit("_pytest_worker requires a pytest node id")
        return _pytest_worker(argv_list[1])

    parser = build_parser()
    args = parser.parse_args(argv_list)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
