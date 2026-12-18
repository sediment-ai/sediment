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

from . import ui
from ._commands import OperatorGroup, named_pair, named_value, path_option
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
    except OSError:
        raise ClientError(
            "could not access the evidence file. Check the directory and file permissions."
        ) from None
    except (ValueError, TypeError, RecursionError):
        raise ClientError(
            "evidence input or response is invalid. Check the IDs and CLI/server versions."
        ) from None


@click.group(
    cls=OperatorGroup,
    help="Use an operator login to list Inference calls, inspect part references and fetch selected content. Inventory and inspect print JSON. Fetch creates a private file.",
    epilog="sediment evidence inventory sediment-demo\nsediment evidence inspect --help",
)
def evidence() -> None:
    pass


_session_option = click.option("--session-id", help="Session ID in place of SESSION.")


@evidence.command(
    "inventory",
    short_help="List visible Inference calls as JSON",
    help="List visible Inference calls as JSON with an operator login. Check found to distinguish a missing Session from an empty one.",
    epilog="sediment evidence inventory --session-id sediment-demo",
)
@click.argument("session", required=False, metavar="[SESSION]")
@_session_option
def inventory(session: str | None, session_id: str | None) -> None:
    with _session(named_value(session, session_id, "--session-id")) as session:
        content = read_evidence("/query/evidence", params={"session_id": session})
        result = _response(content, _INVENTORY, session)
        _inventory(result)
        if not result.found:
            ui.note("Session not found. Check the ID and selected server.")
        elif not result.calls:
            ui.note("No visible Inference calls. Check gateway capture and Quarantine.")
        else:
            ui.note("For the next step, run sediment evidence inspect --help.")
        print(content.decode("ascii"))


@evidence.command(
    "inspect",
    short_help="List part references for one call as JSON",
    help="Read one Inference call's part manifest as JSON with an operator login. Copy references into the selection file for fetch.",
    epilog="sediment evidence inspect --session-id ID --inference-call-id CALL",
)
@click.argument("session", required=False, metavar="[SESSION]")
@_session_option
@click.argument("call", required=False, metavar="[INFERENCE_CALL]")
@click.option(
    "--inference-call-id", help="Call ID from the inventory in place of INFERENCE_CALL."
)
def inspect(
    session: str | None,
    session_id: str | None,
    call: str | None,
    inference_call_id: str | None,
) -> None:
    session_id, inference_call_id = named_pair(
        (session, call),
        ("--session-id", session_id),
        ("--inference-call-id", inference_call_id),
    )
    with _session(session_id) as session:
        call_id = _NON_EMPTY_ID_ADAPTER.validate_python(inference_call_id)
        params = {"session_id": session, "inference_call_id": call_id}
        content = read_evidence("/query/evidence/manifest", params=params)
        _manifest(_response(content, _MANIFEST, session), call_id)
        print(content.decode("ascii"))


@evidence.command(
    "fetch",
    short_help="Save selected parts to a new private packet",
    help="Use an operator login to save selected parts to a new private packet. Treat the contents as sensitive.",
    epilog="sediment evidence fetch --session-id ID --references parts.json --output packet.json",
)
@click.argument("session", required=False, metavar="[SESSION]")
@_session_option
@path_option(
    "--references",
    required=True,
    help="Selection JSON v1, up to 64 KiB and 1 to 32 references.",
)
@path_option("--output", "-o", required=True, help="New private packet file (0600).")
def fetch(
    session: str | None, session_id: str | None, references: Path, output: Path
) -> None:
    with _session(named_value(session, session_id, "--session-id")) as session:
        if os.path.lexists(output):
            raise ClientError(
                "evidence output already exists. Choose a new --output path."
            )
        try:
            selected = _selection(references)
        except (ValueError, TypeError, RecursionError):
            raise ClientError(
                "invalid --references file. Use version 1 JSON with 1 to 32 distinct part references."
            ) from None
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
        print(ui.success(f"{ui.path(output)}: {len(result.items)} items"))
