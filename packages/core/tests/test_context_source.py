# SPDX-License-Identifier: AGPL-3.0-or-later
"""Strict evidence encoding preserves canonical content within a byte budget."""

from datetime import UTC, datetime
from dataclasses import asdict
import json

import pytest
from pydantic import TypeAdapter

from sediment_core import (
    EvidenceReadItem,
    EvidenceReference,
    ToolCallResponsePart,
)
from sediment_core import evidence

T0 = datetime(2026, 9, 21, tzinfo=UTC)


def test_encoder_matches_previous_json_representation_and_exact_bounds():
    value = EvidenceReadItem(
        EvidenceReference("a", "input", 0, 0),
        T0,
        "u\x00\ud800😀",
        None,
        ToolCallResponsePart(id="a", result={"n": 2**100, "f": -0.0}),
    )
    adapter = TypeAdapter(EvidenceReadItem)
    payload = adapter.dump_python(adapter.validate_python(asdict(value)), mode="python")
    expected = json.dumps(
        payload,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        default=lambda item: TypeAdapter(datetime).dump_python(item, mode="json"),
    ).encode("ascii")
    assert evidence.encode_evidence_json(value, EvidenceReadItem) == expected
    assert (
        evidence.encode_evidence_json(value, EvidenceReadItem, max_bytes=len(expected))
        == expected
    )
    with pytest.raises(evidence.EvidenceReadError) as error:
        evidence.encode_evidence_json(
            value, EvidenceReadItem, max_bytes=len(expected) - 1
        )
    assert error.value.detail == {
        "reason": "evidence_response_limit",
        "limit": len(expected) - 1,
    }
    exceptional = {
        "value": [1, 0.25, "é" * 1025 + "\ud800", None, True],
        3: "number key",
        None: "null key",
    }
    expected = json.dumps(
        exceptional, ensure_ascii=True, separators=(",", ":"), allow_nan=False
    ).encode("ascii")
    assert evidence.encode_evidence_json(exceptional, dict) == expected


def test_bounded_encoder_does_not_escape_whole_large_scalar(monkeypatch):
    original = json.dumps
    escaped_lengths = []

    def observe(value, *args, **kwargs):
        if isinstance(value, str):
            escaped_lengths.append(len(value))
        return original(value, *args, **kwargs)

    monkeypatch.setattr(evidence.json, "dumps", observe)
    with pytest.raises(evidence.EvidenceReadError, match="evidence_response_limit"):
        evidence.encode_evidence_json(
            {"value": "\ud800" * 1_000_000}, dict, max_bytes=4096
        )
    assert max(escaped_lengths) <= 1024


@pytest.mark.parametrize(
    "value", [float("nan"), {"nested": [float("inf")]}, {float("inf"): 1}]
)
def test_shared_encoder_refuses_nonfinite_with_content_free_error(value):
    with pytest.raises(evidence.EvidenceReadError) as error:
        evidence.encode_evidence_json(value, object)
    assert error.value.detail == {"reason": "non_finite_number"}


def test_encoder_validates_frozen_dataclass_fields():
    item = EvidenceReadItem(
        EvidenceReference("a", "input", 0, 0),
        T0.replace(tzinfo=None),
        "user",
        None,
        ToolCallResponsePart(id="a", result=None),
    )
    with pytest.raises(ValueError, match="timezone"):
        evidence.encode_evidence_json(item, EvidenceReadItem)


@pytest.mark.parametrize("invalid", [float("inf"), {float("nan"): 1}])
def test_nonfinite_precedes_overflow_in_either_order(invalid):
    large = "x" * 4096
    for value in ([large, invalid], [invalid, large]):
        with pytest.raises(evidence.EvidenceReadError, match="non_finite_number"):
            evidence.encode_evidence_json(value, list, max_bytes=32)
