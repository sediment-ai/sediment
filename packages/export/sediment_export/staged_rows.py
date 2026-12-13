# SPDX-License-Identifier: AGPL-3.0-or-later
"""Repeatable private ExportRow staging under a shared byte quota."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from ._record_storage import RecordStore, StagedRecords
from .derived_bundle import (
    BundleCapacityError,
    BundleLimits,
    BundleValidationError,
    parse_strict_json,
)
from .jsonl import ExportRow

_EXPORT_ROW_ADAPTER: TypeAdapter[ExportRow] = TypeAdapter(ExportRow)


def _encode_export_row(row: ExportRow) -> bytes:
    return (
        json.dumps(
            {"split": row.split, "body": row.body},
            ensure_ascii=False,
            allow_nan=True,
            separators=(",", ":"),
        ).encode("utf-8", "surrogatepass")
        + b"\n"
    )


def _decode_export_row(data: bytes, name: str) -> ExportRow:
    raw = parse_strict_json(data.decode("utf-8", "surrogatepass"), name, extended=True)
    if not isinstance(raw, dict) or not isinstance(raw.get("body"), dict):
        raise BundleValidationError(f"{name} body must be an object")
    try:
        return _EXPORT_ROW_ADAPTER.validate_python(raw, extra="forbid")
    except ValidationError as exc:
        raise BundleValidationError(f"{name} is invalid: {exc}") from exc


class ExportRowStore(RecordStore):
    """Stage independent trainer populations under one private byte quota."""

    def __init__(
        self,
        *,
        limits: BundleLimits | None = None,
        temporary_parent: Path | None = None,
    ) -> None:
        super().__init__(
            limits=limits or BundleLimits(),
            capacity_error=BundleCapacityError,
            validation_error=BundleValidationError,
            temporary_parent=temporary_parent,
            _prefix=".sediment-training-",
        )

    def records(self, name: str) -> StagedRecords[ExportRow]:
        return super().records(
            name, encode=_encode_export_row, decode=_decode_export_row
        )
