# SPDX-License-Identifier: AGPL-3.0-or-later
"""Traefik TLS option shapes and the shared Compose/EC2 pin."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
PROXY_DOCKERFILE = ROOT / "docker/proxy/Dockerfile"
ROUTES = ROOT / "docker/proxy/routes.yml"
DEPLOY_EC2 = ROOT / "docs/operate/deploy-ec2.md"

# Classical-only CurveIDs Traefik accepts; listing only these strips hybrid KEX.
_CLASSICAL_CURVES = frozenset(
    {
        "CurveP256",
        "CurveP384",
        "CurveP521",
        "X25519",
        "secp256r1",
        "secp384r1",
        "secp521r1",
    }
)
_HYBRID_CURVES = frozenset(
    {
        "X25519MLKEM768",
        "SecP256r1MLKEM768",
        "SecP384r1MLKEM1024",
        "MLKEM1024",
    }
)

_PIN = re.compile(
    r"traefik:v3\.7\.16@sha256:1336e85aaed293bd63d005086e0dd013b04078b26aaeb1c18b26a2f928af7e65"
)


def _options() -> dict:
    data = yaml.safe_load(ROUTES.read_text())
    return data["tls"]["options"]


def test_proxy_dockerfile_pins_traefik_v3_7_16_digest():
    text = PROXY_DOCKERFILE.read_text()
    assert text.startswith(
        "FROM traefik:v3.7.16@sha256:1336e85aaed293bd63d005086e0dd013b04078b26aaeb1c18b26a2f928af7e65\n"
    )


def test_ec2_doc_uses_the_same_traefik_digest():
    text = DEPLOY_EC2.read_text()
    assert "traefik:v3.7.14" not in text
    assert _PIN.search(text), "EC2 compose example must pin the Compose Traefik digest"


def test_routes_default_requires_tls13_without_classical_only_curves():
    options = _options()
    default = options["default"]
    assert default["minVersion"] == "VersionTLS13"
    # Omitting curvePreferences keeps Go defaults (hybrid preferred + classical).
    assert "curvePreferences" not in default


def test_routes_hybrid_requires_x25519mlkem768_only():
    hybrid = _options()["hybrid"]
    assert hybrid["minVersion"] == "VersionTLS13"
    prefs = hybrid["curvePreferences"]
    assert prefs == ["X25519MLKEM768"]
    assert not (set(prefs) <= _CLASSICAL_CURVES)
    assert set(prefs) & _HYBRID_CURVES


def test_routes_compat_break_glass_matches_default_floor():
    options = _options()
    compat = options["compat"]
    assert compat["minVersion"] == "VersionTLS13"
    assert "curvePreferences" not in compat


def test_no_tls_option_is_classical_only():
    for name, option in _options().items():
        prefs = option.get("curvePreferences")
        if not prefs:
            continue
        assert not (set(prefs) <= _CLASSICAL_CURVES), (
            f"tls.options.{name} must not set classical-only curvePreferences"
        )


def test_ec2_routes_example_includes_tls_options():
    text = DEPLOY_EC2.read_text()
    assert "minVersion: VersionTLS13" in text
    assert "X25519MLKEM768" in text
    assert "curvePreferences:" in text
