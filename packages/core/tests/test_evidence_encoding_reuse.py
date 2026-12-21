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
def test_ascii_chunks_preserve_escape_bytes_and_limit_precedence(length):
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


def test_fast_json_path_matches_chunked_encoder_for_bounded_payloads():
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


def test_large_collection_of_small_unicode_strings_stays_memory_bounded():
    import tracemalloc

    # Each string is <= 1024 chars individually, but 1024 * 1024 supplementary
    # plane chars expand to ~12 MiB of ASCII JSON (\ud83d\ude00).
    payload = {"items": ["😀" * 1024] * 1024}
    max_bytes = 1024 * 1024
    tracemalloc.start()
    try:
        with pytest.raises(evidence.EvidenceReadError) as caught:
            evidence.encode_evidence_json(payload, dict, max_bytes=max_bytes)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert caught.value.detail["reason"] == "evidence_response_limit"
    # Must stay near the 1 MiB response buffer rather than materializing ~24 MiB.
    assert peak < 2 * 1024 * 1024


def test_large_collection_of_small_ascii_strings_stays_memory_bounded_and_preserves_nan():
    import tracemalloc

    payload = {"items": ["a" * 64] * 40_000}
    max_bytes = 256 * 1024
    tracemalloc.start()
    try:
        with pytest.raises(evidence.EvidenceReadError) as caught:
            evidence.encode_evidence_json(payload, dict, max_bytes=max_bytes)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert caught.value.detail["reason"] == "evidence_response_limit"
    assert peak < 1024 * 1024

    # Non-finite number after aggregate budget overflow still takes precedence.
    payload["tail"] = [float("nan")]
    with pytest.raises(evidence.EvidenceReadError) as caught:
        evidence.encode_evidence_json(payload, dict, max_bytes=max_bytes)
    assert caught.value.detail["reason"] == "non_finite_number"


def test_worst_case_unicode_expansion_falls_back_cleanly_on_exact_boundary():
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
