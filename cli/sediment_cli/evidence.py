# SPDX-License-Identifier: AGPL-3.0-or-later
"""Operator-selected evidence reads and private packet publication."""

from __future__ import annotations

import json
import os
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

import click
from pydantic import BaseModel, TypeAdapter
from sediment_core import (
    EVIDENCE_INVENTORY_LIMIT,
    EVIDENCE_REQUEST_BYTES_LIMIT,
    EvidenceInventory,
    EvidenceManifest,
    EvidenceRead,
    EvidenceReference,
    EvidenceSchemaVersion,
    NonEmptyId,
    validate_evidence_references,
)

from ._commands import OperatorGroup, path_option
from .client import ClientError, publish_private, read_evidence
from .delivery import strict_json

_NON_EMPTY_ID_ADAPTER: TypeAdapter[NonEmptyId] = TypeAdapter(NonEmptyId)


class _Selection(BaseModel, extra="forbid"):
    schema_version: EvidenceSchemaVersion
    references: tuple[EvidenceReference, ...]


_INVENTORY = TypeAdapter(EvidenceInventory)
_MANIFEST = TypeAdapter(EvidenceManifest)
_READ = TypeAdapter(EvidenceRead)


def _selection(path: Path) -> tuple[EvidenceReference, ...]:
    with path.open("rb") as source:
        content = source.read(EVIDENCE_REQUEST_BYTES_LIMIT + 1)
    if len(content) > EVIDENCE_REQUEST_BYTES_LIMIT:
        raise ClientError("evidence selection exceeds the 64 KiB limit")
    selection = _Selection.model_validate(strict_json(content.decode("utf-8")))
    return validate_evidence_references(selection.references)


def _unchanged(source: object, canonical: object) -> bool:
    """Reject default-filled or normalized wire data without another part schema."""
    if isinstance(canonical, datetime):
        return isinstance(source, str) and datetime.fromisoformat(source) == canonical
    if isinstance(canonical, dict):
        return (
            isinstance(source, dict)
            and source.keys() == canonical.keys()
            and all(_unchanged(source[key], value) for key, value in canonical.items())
        )
    if isinstance(canonical, (list, tuple)):
        return (
            isinstance(source, list)
            and len(source) == len(canonical)
            and all(_unchanged(a, b) for a, b in zip(source, canonical, strict=True))
        )
    return type(source) is type(canonical) and source == canonical


def _response[T: EvidenceInventory | EvidenceManifest | EvidenceRead](
    content: bytes, adapter: TypeAdapter[T], session_id: str
) -> T:
    source = strict_json(content.decode("utf-8"))
    result = adapter.validate_python(source)
    if result.session_id != session_id or not _unchanged(
        source, adapter.dump_python(result)
    ):
        raise ValueError("noncanonical evidence response")
    return result


def _inventory(result: EvidenceInventory) -> None:
    calls = result.calls
    if (
        result.visible_inference_calls != len(calls)
        or len(calls) > EVIDENCE_INVENTORY_LIMIT
        or len({call.inference_call_id for call in calls}) != len(calls)
        or (not result.found and (calls or result.quarantined_inference_calls))
        or tuple(sorted(calls, key=lambda c: (c.observed_at, c.inference_call_id)))
        != calls
    ):
        raise ValueError("inconsistent evidence inventory")


def _manifest(result: EvidenceManifest, inference_call_id: NonEmptyId) -> None:
    if result.call.inference_call_id != inference_call_id:
        raise ValueError("Inference call mismatch")
    indices = {"input": 0, "output": 0}
    for message in result.messages:
        if message.message_index != indices[message.side] or (
            message.side == "input" and indices["output"]
        ):
            raise ValueError("inconsistent message order")
        indices[message.side] += 1
        for index, part in enumerate(message.parts):
            if part.reference != EvidenceReference(
                inference_call_id, message.side, message.message_index, index
            ):
                raise ValueError("inconsistent part reference")


@contextmanager
def _session(session_id: str) -> Generator[NonEmptyId]:
    """Never expose evidence or server validation details in an error."""
    try:
        yield _NON_EMPTY_ID_ADAPTER.validate_python(session_id)
    except (OSError, ValueError, TypeError, RecursionError):
        raise ClientError("evidence input, response, or output is invalid") from None


@click.group(
    cls=OperatorGroup,
    help="Inspect a Session or fetch selected evidence",
    epilog="Example  sediment evidence inventory sediment-demo",
)
def evidence() -> None:
    pass


@evidence.command(
    "inventory", help="print a complete bounded Session inventory as JSON"
)
@click.argument("session_id", metavar="SESSION")
def inventory(session_id: str) -> None:
    with _session(session_id) as session:
        content = read_evidence("/query/evidence", params={"session_id": session})
        _inventory(_response(content, _INVENTORY, session))
        print(content.decode("ascii"))


@evidence.command("inspect", help="print one Inference call's part manifest as JSON")
@click.argument("session_id", metavar="SESSION")
@click.argument("inference_call_id", metavar="INFERENCE_CALL")
def inspect(session_id: str, inference_call_id: str) -> None:
    with _session(session_id) as session:
        call_id = _NON_EMPTY_ID_ADAPTER.validate_python(inference_call_id)
        params = {"session_id": session, "inference_call_id": call_id}
        content = read_evidence("/query/evidence/manifest", params=params)
        _manifest(_response(content, _MANIFEST, session), call_id)
        print(content.decode("ascii"))


@evidence.command("fetch", help="write exact selected parts to a private local packet")
@click.argument("session_id", metavar="SESSION")
@path_option(
    "--references",
    required=True,
    help="Selection JSON v1, up to 64 KiB and 1–32 references.",
)
@path_option("--output", required=True, help="New private packet file (0600).")
def fetch(session_id: str, references: Path, output: Path) -> None:
    with _session(session_id) as session:
        if os.path.lexists(output):
            raise ClientError("evidence output already exists")
        selected = _selection(references)
        body = json.dumps(
            {
                "schema_version": 1,
                "session_id": session,
                "references": list(map(asdict, selected)),
            },
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("ascii")
        content = read_evidence("/query/evidence/read", body=body)
        result = _response(content, _READ, session)
        if tuple(item.reference for item in result.items) != selected:
            raise ValueError("incomplete selection")
        publish_private(output, content, replace=False)
        print(f"{output}: {len(result.items)} items")
