# SPDX-License-Identifier: AGPL-3.0-or-later
"""SSH hybrid KEX guidance stays in operate/capture docs (PQC slice K4)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPLOY_EC2 = ROOT / "docs/operate/deploy-ec2.md"
SECURITY = ROOT / "docs/operate/security.md"
MANAGED_CAPTURE = ROOT / "docs/capture/managed-capture.md"

_HYBRID_KEX = "mlkem768x25519-sha256"
_SSH_SECTION = re.compile(r"^## Configure SSH hybrid key exchange\s*$", re.MULTILINE)
_SECURITY_SECTION = re.compile(r"^### SSH key exchange\s*$", re.MULTILINE)


def test_ec2_doc_has_distinct_ssh_hybrid_kex_section():
    text = DEPLOY_EC2.read_text()
    assert _SSH_SECTION.search(text), (
        "deploy-ec2.md must have a distinct SSH hybrid KEX section"
    )
    # Keep Traefik TLS edits out of this slice's ownership surface.
    section = text.split("## Configure SSH hybrid key exchange", 1)[1].split("## ", 1)[
        0
    ]
    assert _HYBRID_KEX in section
    assert "curvePreferences" not in section
    assert "tls.options" not in section


def test_ec2_doc_names_openssh_floors_and_classical_break_glass():
    text = DEPLOY_EC2.read_text()
    assert "9.9" in text
    assert "10.0" in text
    assert "classical" in text.lower()
    assert "KexAlgorithms" in text


def test_security_doc_documents_hybrid_kex_and_version_table():
    text = SECURITY.read_text()
    assert _SECURITY_SECTION.search(text)
    assert _HYBRID_KEX in text
    assert "9.9 and later" in text
    assert "10.0 and later" in text
    assert "ML-DSA" in text


def test_managed_capture_documents_ssh_mirror_hybrid_kex():
    text = MANAGED_CAPTURE.read_text()
    assert _HYBRID_KEX in text
    assert "deploy key" in text.lower()
    assert "security.md#ssh-key-exchange" in text
