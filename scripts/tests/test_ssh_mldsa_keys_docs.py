# SPDX-License-Identifier: AGPL-3.0-or-later
"""SSH identity-key guidance stays in operate/capture docs (PQC slice A2)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPLOY_EC2 = ROOT / "docs/operate/deploy-ec2.md"
SECURITY = ROOT / "docs/operate/security.md"
MANAGED_CAPTURE = ROOT / "docs/capture/managed-capture.md"

_COMPOSITE_TYPE = "mldsa44-ed25519"
_WIRE_NAME = "ssh-mldsa44-ed25519@openssh.com"
_RSA_STOPGAP = "rsa -b 3072"
_EC2_SECTION = re.compile(r"^## Configure SSH identity keys\s*$", re.MULTILINE)
_SECURITY_SECTION = re.compile(r"^### SSH identity keys\s*$", re.MULTILINE)
_KEX_SECTION = re.compile(r"^## Configure SSH hybrid key exchange\s*$", re.MULTILINE)


def _section_after(text: str, heading: str) -> str:
    return text.split(heading, 1)[1].split("\n## ", 1)[0]


def test_ec2_doc_has_distinct_ssh_identity_keys_section():
    text = DEPLOY_EC2.read_text()
    assert _EC2_SECTION.search(text), (
        "deploy-ec2.md must have a distinct SSH identity-keys section"
    )
    assert _KEX_SECTION.search(text), (
        "deploy-ec2.md must keep the distinct SSH hybrid KEX section"
    )
    section = _section_after(text, "## Configure SSH identity keys")
    assert _COMPOSITE_TYPE in section
    assert _WIRE_NAME in section
    assert "10.4" in section
    assert _RSA_STOPGAP in section
    assert "Ed25519" in section
    assert "long-lived" in section
    # Keep Traefik TLS edits out of this slice's ownership surface.
    assert "curvePreferences" not in section
    assert "tls.options" not in section
    assert "KexAlgorithms" not in section


def test_ec2_doc_avoids_ed25519_only_for_long_lived_keys():
    text = DEPLOY_EC2.read_text()
    section = _section_after(text, "## Configure SSH identity keys")
    assert "Do not create long-lived" in section
    assert "Ed25519-only" in section
    assert "doesn't ship host image tooling" in section


def test_ec2_doc_rsa_stopgap_avoids_live_host_key_overwrite():
    text = DEPLOY_EC2.read_text()
    section = _section_after(text, "## Configure SSH identity keys")
    assert "ssh_host_rsa3072_key" in section
    assert "Do not overwrite `/etc/ssh/ssh_host_rsa_key`" in section
    assert "known_hosts" in section
    # Keep a non-RSA host key offered during RSA-3072 rollout.
    assert "ssh_host_ed25519_key" in section
    assert "ssh-ed25519" in section
    # Never document a silent overwrite of the packaged RSA host-key path.
    assert "-f /etc/ssh/ssh_host_rsa_key" not in section


def test_security_doc_documents_mldsa_preference_and_rsa_stopgap():
    text = SECURITY.read_text()
    assert _SECURITY_SECTION.search(text)
    assert _COMPOSITE_TYPE in text
    assert _WIRE_NAME in text
    assert "10.4 and later" in text
    assert "RSA-3072" in text
    assert "Ed25519-only" in text
    assert "deploy-ec2.md#configure-ssh-identity-keys" in text


def test_managed_capture_documents_deploy_key_algorithm_policy():
    text = MANAGED_CAPTURE.read_text()
    assert _COMPOSITE_TYPE in text
    assert _WIRE_NAME in text
    assert "RSA-3072" in text
    assert "Ed25519-only deploy key" in text
    assert "security.md#ssh-identity-keys" in text
    # KEX guidance remains; this slice adds identity-key policy beside it.
    assert "mlkem768x25519-sha256" in text
