# SPDX-License-Identifier: AGPL-3.0-or-later
"""Compiled contract reuse never reuses a caller's evidence values."""

from dataclasses import dataclass
from typing import Annotated

import pytest
from pydantic import ConfigDict, Field, ValidationError

from sediment_core import evidence


@dataclass(frozen=True)
class CountPacket:
    __pydantic_config__ = ConfigDict(extra="forbid")
    count: Annotated[int, Field(strict=True)]


def test_encoder_builds_class_contract_once_but_validates_every_value(monkeypatch):
    original = evidence.TypeAdapter
    built = []

    def record(contract):
        built.append(contract)
        return original(contract)

    monkeypatch.setattr(evidence, "TypeAdapter", record)
    assert evidence.encode_evidence_json(CountPacket(1), CountPacket) == b'{"count":1}'
    assert evidence.encode_evidence_json(CountPacket(2), CountPacket) == b'{"count":2}'
    with pytest.raises(ValidationError):
        evidence.encode_evidence_json({"count": "3"}, CountPacket)
    with pytest.raises(ValidationError):
        evidence.encode_evidence_json({"count": 3, "extra": True}, CountPacket)
    assert built.count(CountPacket) == 1


def test_encoder_retains_nonclass_contracts_with_unhashable_metadata():
    contract = Annotated[int, {"description": "nonclass contract"}]
    assert evidence.encode_evidence_json(7, contract) == b"7"
    with pytest.raises(ValidationError):
        evidence.encode_evidence_json("invalid", contract)


@pytest.mark.parametrize("length", [0, 1, 1023, 1024, 1025, 4096])
def test_encoder_preserves_escape_bytes_and_limit_precedence(length):
    import json

    payload = {"\ud800": ["😀" * length, '"\\\n\x00', True, None, -0.0, 2**65]}
    expected = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode(
        "ascii"
    )
    assert (
        evidence.encode_evidence_json(payload, dict, max_bytes=len(expected))
        == expected
    )
    with pytest.raises(evidence.EvidenceReadError) as caught:
        evidence.encode_evidence_json(payload, dict, max_bytes=len(expected) - 1)
    assert caught.value.detail["reason"] == "evidence_response_limit"
    payload["later"] = [float("nan")]
    with pytest.raises(evidence.EvidenceReadError) as caught:
        evidence.encode_evidence_json(payload, dict, max_bytes=1)
    assert caught.value.detail["reason"] == "non_finite_number"


def test_encoder_formats_timestamps_and_scalar_keys():
    from datetime import UTC, datetime
    import json

    when = datetime(2026, 9, 21, 12, 30, tzinfo=UTC)
    payload = {
        "text": "ok-\ud800-😀",
        "when": when,
        3: [1, -0.0, True, None],
        None: "null-key",
    }
    expected = json.dumps(
        {**payload, "when": "2026-09-21T12:30:00Z"},
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("ascii")
    assert evidence.encode_evidence_json(payload, dict) == expected
    assert (
        evidence.encode_evidence_json(payload, dict, max_bytes=len(expected))
        == expected
    )
    with pytest.raises(evidence.EvidenceReadError) as caught:
        evidence.encode_evidence_json(payload, dict, max_bytes=len(expected) - 1)
    assert caught.value.detail["reason"] == "evidence_response_limit"


def test_response_limit_is_exact_for_expanded_unicode():
    import json

    # Supplementary-plane characters expand 12x in ASCII JSON; exact limit still succeeds.
    payload = {"emoji": ["😀" * 500] * 100}
    expected = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode(
        "ascii"
    )
    assert (
        evidence.encode_evidence_json(payload, dict, max_bytes=len(expected))
        == expected
    )
    with pytest.raises(evidence.EvidenceReadError) as caught:
        evidence.encode_evidence_json(payload, dict, max_bytes=len(expected) - 1)
    assert caught.value.detail["reason"] == "evidence_response_limit"
