# SPDX-License-Identifier: AGPL-3.0-or-later
"""Compose Traefik routes.yml ships the hybrid TLS options posture (PQC K1 follow-up)."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
ROUTES = ROOT / "docker/proxy/routes.yml"
SECURITY = ROOT / "docs/operate/security.md"
DEPLOY_EC2 = ROOT / "docs/operate/deploy-ec2.md"

_HYBRID_GROUP = "X25519MLKEM768"
_CLASSICAL_ONLY = frozenset(
    {"CurveP256", "CurveP384", "CurveP521", "X25519", "Curve25519"}
)


def _tls_options(path: Path) -> dict:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    options = document.get("tls", {}).get("options")
    assert isinstance(options, dict), f"{path} must define tls.options"
    return options


def test_compose_routes_ship_tls13_floor_and_hybrid_profile():
    options = _tls_options(ROUTES)
    for name in ("default", "hybrid", "compat"):
        assert name in options, f"missing tls.options.{name}"
        assert options[name].get("minVersion") == "VersionTLS13"
    assert "curvePreferences" not in options["default"]
    assert "curvePreferences" not in options["compat"]
    assert options["hybrid"].get("curvePreferences") == [_HYBRID_GROUP]


def test_compose_tls_options_never_classical_only():
    options = _tls_options(ROUTES)
    for name, option in options.items():
        curves = option.get("curvePreferences")
        if not curves:
            continue
        assert set(curves) - _CLASSICAL_ONLY, (
            f"tls.options.{name} lists only classical curves: {curves}"
        )


def test_security_doc_names_compose_routes_with_tls_options():
    text = SECURITY.read_text(encoding="utf-8")
    assert "### Inbound Traefik TLS" in text
    assert "docker/proxy/routes.yml" in text
    assert "does not yet include that block" not in text
    assert _HYBRID_GROUP in text


def test_ec2_example_matches_compose_tls_option_shapes():
    """EC2 operate example and Compose routes share the same option names and floors."""
    compose = _tls_options(ROUTES)
    text = DEPLOY_EC2.read_text(encoding="utf-8")
    # Indented fences: match ```yaml … ``` and load the block that defines tls.options.
    example_options = None
    for body in re.findall(r"```yaml\n(.*?)```", text, flags=re.DOTALL):
        if "options:" not in body or "minVersion:" not in body:
            continue
        document = yaml.safe_load(body)
        if isinstance(document, dict) and "tls" in document:
            example_options = document["tls"]["options"]
            break
    assert example_options is not None, "deploy-ec2.md must embed tls.options"
    assert set(example_options) == set(compose)
    for name in compose:
        assert example_options[name].get("minVersion") == compose[name].get(
            "minVersion"
        )
        assert example_options[name].get("curvePreferences") == compose[name].get(
            "curvePreferences"
        )
