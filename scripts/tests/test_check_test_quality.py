# SPDX-License-Identifier: AGPL-3.0-or-later
"""Unit tests for the pytest quality gate agents must satisfy."""

from __future__ import annotations

from pathlib import Path

from scripts import check_test_quality as quality

_SAMPLE = Path(__file__).resolve().parent / "test_quality_sample_tmp.py"


def _findings(source: str) -> list[str]:
    _SAMPLE.write_text(source)
    try:
        return quality.check_file(_SAMPLE)
    finally:
        _SAMPLE.unlink(missing_ok=True)


def test_rejects_test_without_assertion() -> None:
    findings = _findings("def test_empty():\n    value = 1 + 1\n")
    assert len(findings) == 1
    assert "no meaningful assertion" in findings[0]


def test_accepts_assert_and_pytest_raises() -> None:
    assert _findings("def test_ok():\n    assert 1 == 1\n") == []
    assert (
        _findings(
            "import pytest\n"
            "def test_raises():\n"
            "    with pytest.raises(ValueError):\n"
            "        raise ValueError('x')\n"
        )
        == []
    )


def test_accepts_assert_helper_prefix() -> None:
    assert (
        _findings(
            "def _assert_shape(value):\n"
            "    assert value\n"
            "def test_helper():\n"
            "    _assert_shape(True)\n"
        )
        == []
    )


def test_rejects_mock_only_assertions() -> None:
    findings = _findings(
        "from unittest.mock import Mock\n"
        "def test_mock_only():\n"
        "    worker = Mock()\n"
        "    worker()\n"
        "    worker.assert_called_once()\n"
    )
    assert len(findings) == 1
    assert "only asserts that a mock was called" in findings[0]


def test_accepts_mock_call_plus_state_assertion() -> None:
    assert (
        _findings(
            "from unittest.mock import Mock\n"
            "def test_mock_and_state():\n"
            "    worker = Mock(return_value=2)\n"
            "    assert worker() == 2\n"
            "    worker.assert_called_once()\n"
        )
        == []
    )


def test_rejects_mocking_fact_store() -> None:
    findings = _findings(
        "from unittest.mock import Mock, patch\n"
        "def test_mocked_store():\n"
        "    with patch('sediment_core.FactStore', Mock()) as store:\n"
        "        assert store is not None\n"
    )
    assert len(findings) == 1
    assert "FactStore" in findings[0]


def test_rejects_magicmock_spec_fact_store() -> None:
    findings = _findings(
        "from unittest.mock import MagicMock\n"
        "from sediment_core import FactStore\n"
        "def test_spec_store():\n"
        "    store = MagicMock(spec=FactStore)\n"
        "    assert store.store_push\n"
    )
    assert len(findings) == 1
    assert "FactStore" in findings[0]


def test_allows_fault_injection_on_store_method() -> None:
    assert (
        _findings(
            "from unittest.mock import patch\n"
            "from sediment_core import FactStore\n"
            "def test_fault():\n"
            "    with patch.object(FactStore, 'store_push', side_effect=RuntimeError):\n"
            "        try:\n"
            "            raise RuntimeError\n"
            "        except RuntimeError:\n"
            "            assert True\n"
        )
        == []
    )


def test_repository_passes() -> None:
    assert quality.check_paths() == []
