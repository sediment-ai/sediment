# SPDX-License-Identifier: AGPL-3.0-or-later
"""Repository closeout contract for the sole PostgreSQL fact store."""

from __future__ import annotations

from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).parents[2]
ACTIVE_ROOTS = (
    "apps",
    "cli",
    "docs",
    "packages",
    "scripts",
    "sim",
    ".github",
)
ACTIVE_ROOT_FILES = (
    "AGENTS.md",
    "CONTEXT.md",
    "CONTRIBUTING.md",
    "Dockerfile",
    "README.md",
    "docker-compose.yml",
    "pyproject.toml",
)
TEXT_SUFFIXES = {".md", ".py", ".svg", ".toml", ".yaml", ".yml"}
MIGRATION_REFERENCES = {
    "docs/adr/0012-postgresql-fact-store.md",
}
ADR_0017_DELIVERY_BUFFER_FILES = {
    "cli/sediment_cli/delivery.py",
    "cli/tests/test_delivery_transport.py",
    "docs/adr/0017-sender-transport-replay.md",
    "scripts/release_rehearsal.py",
    "scripts/tests/test_pilot_enrollment.py",
    "scripts/tests/test_transcript.py",
}
EMBEDDED_DB_TOKEN = "sql" + "ite"
DOCUMENTED_TRANSPORT_REFERENCES = {
    "docs/capture/local-capture.md": (
        "outages can lose direct sends. with participant approval, set "
        "`sediment_delivery_dir` to the same absolute persistent path for sender and "
        "worker. let the sender create a private `0700` directory. "
        f"the {EMBEDDED_DB_TOKEN} buffer (`delivery.{EMBEDDED_DB_TOKEN}3`) uses "
        "write-ahead logging (wal). protect the whole directory on encrypted storage. "
        "prepared bodies can contain unredacted prompts, code, and credentials."
    ),
    "docs/explanation/architecture.md": (
        "first-party zipapp hooks can queue prepared http bodies in a private "
        f"[{EMBEDDED_DB_TOKEN} delivery buffer]"
        "(../capture/local-capture.md#preserve-prepared-payloads-through-outages). "
        "the buffer holds transport data only."
    ),
}
FORBIDDEN_FACT_STORE_TOKENS = (
    "db" + "_path",
    "sediment" + "_db" + "_path",
    "--db" + "-path",
)


def _active_files() -> list[Path]:
    files = [REPOSITORY_ROOT / name for name in ACTIVE_ROOT_FILES]
    for root_name in ACTIVE_ROOTS:
        root = REPOSITORY_ROOT / root_name
        files.extend(
            path
            for path in root.rglob("*")
            if path.is_file()
            and path.suffix in TEXT_SUFFIXES
            and "__pycache__" not in path.parts
            and path.relative_to(REPOSITORY_ROOT).as_posix() not in MIGRATION_REFERENCES
        )
    return sorted(files)


def test_active_repository_has_no_retired_fact_store_assumptions() -> None:
    violations: list[str] = []
    for path in _active_files():
        relative = path.relative_to(REPOSITORY_ROOT)
        allow_transport_buffer = relative.as_posix() in ADR_0017_DELIVERY_BUFFER_FILES
        tokens = (
            FORBIDDEN_FACT_STORE_TOKENS
            if allow_transport_buffer
            else (EMBEDDED_DB_TOKEN, *FORBIDDEN_FACT_STORE_TOKENS)
        )
        for line_number, line in enumerate(path.read_text().splitlines(), start=1):
            lowered = line.lower()
            transport_reference = DOCUMENTED_TRANSPORT_REFERENCES.get(
                relative.as_posix()
            )
            if lowered == transport_reference:
                lowered = lowered.replace(EMBEDDED_DB_TOKEN, "")
            if any(token in lowered for token in tokens):
                violations.append(f"{relative}:{line_number}: {line.strip()}")

    assert violations == []


@pytest.mark.parametrize(
    ("name", "extra", "allowed"),
    [
        ("docs/capture/local-capture.md", "", True),
        ("docs/explanation/architecture.md", "", True),
        ("docs/capture/local-capture.md", f" {EMBEDDED_DB_TOKEN}", False),
        ("docs/capture/local-capture.md", " is the fact store", False),
        ("docs/explanation/architecture.md", " db" + "_path", False),
    ],
)
def test_documented_transport_exceptions_remain_narrow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    extra: str,
    allowed: bool,
) -> None:
    path = tmp_path / name
    path.parent.mkdir(parents=True)
    path.write_text(DOCUMENTED_TRANSPORT_REFERENCES[name] + extra)
    monkeypatch.setitem(globals(), "REPOSITORY_ROOT", tmp_path)
    monkeypatch.setitem(globals(), "_active_files", lambda: [path])
    if allowed:
        test_active_repository_has_no_retired_fact_store_assumptions()
    else:
        with pytest.raises(AssertionError):
            test_active_repository_has_no_retired_fact_store_assumptions()
