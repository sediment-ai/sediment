# SPDX-License-Identifier: AGPL-3.0-or-later
"""Traefik ACME leaf keyType stays EC384 (PQC slice A1 / audit F3)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "docker-compose.yml"
DEPLOY_EC2 = ROOT / "docs/operate/deploy-ec2.md"
SECURITY = ROOT / "docs/operate/security.md"

# Split so a naive "EC384" self-search in this file cannot satisfy the assert.
_KEYTYPE = "EC" + "384"
_ACME_KEYTYPE_ENV = "TRAEFIK_CERTIFICATESRESOLVERS_LETSENCRYPT_ACME_KEYTYPE"
_KEYTYPE_LINE = re.compile(
    rf"^\s*{re.escape(_ACME_KEYTYPE_ENV)}:\s*{re.escape(_KEYTYPE)}\s*$",
    re.MULTILINE,
)
_SECURITY_SECTION = re.compile(r"^### ACME leaf certificates\s*$", re.MULTILINE)


def test_compose_sets_acme_keytype_ec384():
    text = COMPOSE.read_text()
    assert _KEYTYPE_LINE.search(text), (
        f"docker-compose.yml must set {_ACME_KEYTYPE_ENV} to {_KEYTYPE}"
    )


def test_ec2_deploy_example_sets_acme_keytype_ec384():
    text = DEPLOY_EC2.read_text()
    assert _KEYTYPE_LINE.search(text), (
        f"deploy-ec2.md Traefik env must set {_ACME_KEYTYPE_ENV} to {_KEYTYPE}"
    )
    assert "security.md#acme-leaf-certificates" in text


def test_security_doc_documents_ec384_stopgap_and_mldsa_ca_wait():
    text = SECURITY.read_text()
    assert _SECURITY_SECTION.search(text)
    section = text.split("### ACME leaf certificates", 1)[1].split("### ", 1)[0]
    assert _ACME_KEYTYPE_ENV in section
    assert _KEYTYPE in section
    assert "P-384" in section
    assert "ML-DSA" in section
    assert "certificate authorities" in section.lower()
    assert "RSA4096" in section  # Traefik default being replaced
    assert "hand-roll" in section.lower()
