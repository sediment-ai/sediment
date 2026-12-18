# SPDX-License-Identifier: AGPL-3.0-or-later
"""Compare CLI maintenance costs and fresh-process startup with a Git revision."""

import argparse
import ast
import io
import json
import os
import re
import subprocess
import sys
import tarfile
from collections import Counter
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from scripts.check_ai_lint import PROD_ROOTS, ROOT, iter_python_files

CLI = "cli/sediment_cli"
LIMIT = 10
COMMANDS = ("--help", "report --help", "--version", "mark --tool codex")


def names(tree, prefix=""):
    for node in ast.iter_child_nodes(tree):
        scope = prefix
        if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            scope += node.name + "."
            if not isinstance(node, ast.ClassDef):
                yield node.lineno, scope[:-1]
        yield from names(node, scope)


def measure(root: Path):
    files = [
        path
        for path in iter_python_files((CLI,), root)
        if "generated" not in path.relative_to(root).parts
        and not path.name.endswith("_generated.py")
    ]
    if not files:
        raise SystemExit(f"No production Python found in {CLI}")
    # Ask the locked Ruff for every score, including suppressed legacy functions.
    result = subprocess.check_output(
        [
            "ruff",
            "check",
            "--isolated",
            "--ignore-noqa",
            "--exit-zero",
            "--select=C901,PLR0912",
            "--output-format=json",
            "--config=lint.mccabe.max-complexity=0",
            "--config=lint.pylint.max-branches=0",
            *files,
        ],
        stderr=subprocess.PIPE,
    )
    scores = {}
    branches = Counter()
    for item in json.loads(result):
        path = Path(item["filename"])
        row = item["location"]["row"]
        match = re.search(r"\((\d+) > 0\)", item["message"])
        if not match or item["code"] not in {"C901", "PLR0912"}:
            raise SystemExit(
                f"Unexpected Ruff diagnostic {item['code']} at {path.name!r}:{row}"
            )
        value = int(match[1])
        if item["code"] == "C901":
            scores[path, row] = value
        else:
            branches[path] += value

    functions = {}
    lines = 0
    for path in files:
        source = path.read_text()
        size = len(source.splitlines())
        lines += size
        rel = path.relative_to(root)
        print(f"  {str(rel)!r} lines={size} branches={branches[path]}")
        occurrences = Counter()
        for row, name in names(ast.parse(source)):
            occurrences[name] += 1
            if occurrences[name] > 1:
                name += f"#{occurrences[name]}"
            score = scores[path, row]
            functions[rel, name] = row, score
            print(f"    {row} {name} C901={score}")
    print(
        f"package lines={lines} branches={branches.total()} functions={len(functions)}"
    )
    return functions


def regressions(base, head):
    # Match in place first. A move can spend a removed allowance only once.
    missing = base.keys() - head.keys()
    removed = Counter(name for _, name in missing)
    added = Counter(name for _, name in head.keys() - base.keys())
    moves = {
        name: base[path, name]
        for path, name in missing
        if removed[name] == added[name] == 1
    }
    for (path, name), (row, score) in head.items():
        if score <= LIMIT:
            continue
        previous = base.get((path, name), moves.get(name))
        old = previous[1] if previous else LIMIT
        if score > old:
            label = "base" if previous else "new function limit"
            yield (
                f"{str(path)!r}:{row} {name} C901 "
                f"{label} {old} -> {score} (+{score - old})"
            )


def run_cli(command: str, root: Path, home: Path, entry: str) -> bytes:
    paths = os.pathsep.join(str(root / Path(p).parent) for p in PROD_ROOTS)
    tree = "working tree" if root == ROOT else "base"
    try:
        result = subprocess.run(
            [sys.executable, "-c", entry, *command.split()],
            cwd=home,
            env={
                "HOME": str(home),
                "PATH": os.environ["PATH"],
                "PYTHONPATH": paths,
                "GIT_CEILING_DIRECTORIES": str(home.parent),
            },
            input=b'{"session_id":"probe"}',
            capture_output=True,
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        raise SystemExit(f"{tree}: sediment {command} timed out after 10s") from None
    if result.returncode:
        raise SystemExit(f"{tree}: sediment {command} exited {result.returncode}")
    return result.stdout


def sample(command: str, root: Path, home: Path) -> int:
    start = perf_counter()
    run_cli(
        command, root, home, "from sediment_cli import main; raise SystemExit(main())"
    )
    return round((perf_counter() - start) * 1000)


def startup(base: Path, home: Path):
    # The archive starts without bytecode caches.
    for root in (base, ROOT):
        sample("--help", root, home)
    for command in COMMANDS:
        before, after = [], []
        for _ in range(3):
            before.append(sample(command, base, home))
            after.append(sample(command, ROOT, home))
        delta = median(after) - median(before)
        print(
            f"{command} ms base={before} head={after} median delta={delta:+} (informational)"
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    args = parser.parse_args()
    with TemporaryDirectory() as directory:
        base = Path(directory).resolve()
        archive = subprocess.check_output(
            ["git", "archive", args.base, *PROD_ROOTS], cwd=ROOT
        )
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(base, filter="data")
        if ci := os.getenv("GITHUB_ACTIONS"):
            print("::group::CLI metrics by file and function")
        print(f"Base {args.base!r}")
        before = measure(base)
        print("Working tree")
        after = measure(ROOT)
        if ci:
            print("::endgroup::")
        failures = list(regressions(before, after))
        if failures:
            print(*failures, sep="\n")
            return 1
        with TemporaryDirectory() as home:
            startup(base, Path(home))
    return 0


if __name__ == "__main__":
    sys.exit(main())
