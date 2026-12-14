# SPDX-License-Identifier: AGPL-3.0-or-later
"""
HTTP client seam for the remote CLI verbs.

Client verbs speak HTTP through this module; only ``server`` and explicit
local mode open the fact store.  Credentials resolve from environment
overrides (``SEDIMENT_URL``, ``SEDIMENT_SESSION_TOKEN``) else the current
entry in ``~/.sediment/config.json``.  The two failure modes an operator
actually hits map to clean one-line errors: a rejected token (401) and an
unreachable server (connection refused) — never a traceback.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import httpx
from sediment_core import EVIDENCE_REQUEST_BYTES_LIMIT, EVIDENCE_RESPONSE_BYTES_LIMIT

from . import __version__, ui, version_skew_advice
from .delivery import is_loopback_host as is_loopback_host
from .delivery import normalized_server_url

CONFIG_PATH = Path.home() / ".sediment" / "config.json"
_TIMEOUT_SECONDS = 10.0

# Tests inject an in-process transport so login/facts/commit exercise the
# real app without opening a socket.
_transport: httpx.BaseTransport | None = None


class ClientError(Exception):
    """A remote verb failed for a reason the operator can act on."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        diagnostic: str = "unreadable response",
    ):
        super().__init__(message)
        self.status = status
        self.diagnostic = f"HTTP {status}" if status else diagnostic


def _http() -> httpx.Client:
    return httpx.Client(
        transport=_transport,
        timeout=_TIMEOUT_SECONDS,
        follow_redirects=False,
    )


def norm_url(url: str) -> str:
    """One spelling of a server URL: trailing slash stripped, so ``login``
    and a later ``SEDIMENT_URL`` override resolve to the same config key."""
    return url.strip().rstrip("/")


_URL_ERROR = (
    "server URL must use HTTPS, or loopback HTTP with localhost, "
    "127.0.0.0/8, or [::1]; omit credentials, query, fragment, and base path"
)


def validate_server_url(url: str) -> str:
    """Validate and normalize a deployment base URL before token use."""
    normalized = normalized_server_url(url)
    if normalized is None:
        raise ClientError(_URL_ERROR)
    return normalized


def read_config() -> dict[str, object]:
    """The config file as a dict; ``{}`` when absent or unparseable.

    Unknown keys are preserved by callers so hand-authored settings survive.
    """
    try:
        raw = CONFIG_PATH.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        cfg = json.loads(raw)
    except ValueError:
        return {}
    return cfg if isinstance(cfg, dict) else {}


def write_config(cfg: dict[str, object]) -> None:
    """Write the config at 0600 — it holds a bearer token.  Created with
    ``O_CREAT`` + mode so it never exists for a moment at the default umask
    (0644)."""
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(cfg, indent=2) + "\n"
    fd = os.open(CONFIG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    # O_CREAT's mode applies only at creation: a pre-existing file (the
    # stamper's hand-authored auto_install_remotes config) keeps its old
    # mode, so re-assert 0600 now that a token is landing in it.
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(data)


def current_server() -> tuple[str, object] | None:
    """Resolve the selected deployment and its saved credential entry."""
    config = read_config()
    selected = os.environ.get("SEDIMENT_URL", config.get("current"))
    if not isinstance(selected, str) or not selected:
        return None
    url = validate_server_url(selected)
    servers = config.get("servers")
    return url, servers.get(url) if isinstance(servers, dict) else None


def resolve_credentials() -> tuple[str, str]:
    """Resolve operator credentials, honoring the URL and session token overrides."""
    server = current_server()
    if server:
        url, entry = server
        token = os.environ.get("SEDIMENT_SESSION_TOKEN")
        if token is None and isinstance(entry, dict):
            token = entry.get("token")
        if isinstance(token, str) and token:
            return url, token
    raise ClientError(
        "not logged in — run sediment login",
        diagnostic="not logged in; run sediment login",
    )


def _url(base_url: str, path: str) -> str:
    return f"{base_url}/{path.lstrip('/')}"


def _request(
    method: str,
    base_url: str,
    token: str,
    path: str,
    *,
    body: object = None,
    limit: int | None = None,
) -> httpx.Response:
    base_url = validate_server_url(base_url)
    if any(ord(c) < 32 or ord(c) == 127 for c in token):
        raise ClientError("invalid credential")
    headers = {"Authorization": f"Bearer {token}"}
    if limit is not None:
        headers.update(
            {"User-Agent": "sediment-doctor/1", "Accept-Encoding": "identity"}
        )
    try:
        with (
            _http() as http,
            http.stream(
                method,
                _url(base_url, path),
                headers=headers,
                json=body,
                follow_redirects=False,
            ) as resp,
        ):
            if limit is None:
                resp.read()
                return resp
            if resp.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise ClientError("unexpected response encoding")
            data = bytearray()
            for chunk in resp.iter_bytes():
                if len(data) + len(chunk) > limit:
                    raise ClientError("server response too large")
                data.extend(chunk)
            return httpx.Response(resp.status_code, content=bytes(data))
    except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
        raise ClientError(
            "is the server running? sediment server or docker compose up",
            diagnostic="unreachable",
        ) from exc


def _error_detail(resp: httpx.Response) -> str:
    # A non-2xx body is whatever the far end sent: valid JSON that is a list
    # or a scalar has no ``.get``, and the module promises never a traceback.
    try:
        body = resp.json()
    except (ValueError, RecursionError):
        body = None
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict):
        reason = detail.get("reason")
        messages = {
            "repository_selector_ambiguous": "repository_selector_ambiguous: provide repository provider, host, and ID",
            "repository_evidence_limit": "repository_evidence_limit: complete repository evidence exceeds the read limit",
        }
        if isinstance(reason, str) and reason in messages:
            return messages[reason]
    return (
        ui.printable_text(detail)
        if isinstance(detail, str)
        else f"server error ({resp.status_code})"
    )


def probe_me(base_url: str, token: str) -> dict[str, object]:
    """GET /v1/me with explicit credentials — the ``sediment login``
    validation call.  A 401 here is a wrong token ("that's not a valid
    token"), distinct from the verb path's rejected-token message."""
    resp = _request("GET", base_url, token, "/v1/me", limit=8192)
    if resp.status_code == 401:
        raise ClientError("that's not a valid token", status=401)
    if resp.status_code >= 300:
        raise ClientError(_error_detail(resp), status=resp.status_code)
    try:
        identity = resp.json()
        if (
            not isinstance(identity, dict)
            or identity.get("authority") not in {"operator", "ingest", "retrieval"}
            or not isinstance(identity.get("client_id"), str)
            or not identity["client_id"]
            or not isinstance(identity.get("org_id"), str)
            or not identity["org_id"]
        ):
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        raise ClientError(
            "server did not confirm credential authority; upgrade the API before login"
        ) from None
    return identity


def _request_json(
    method: str, path: str, *, body: object = None, limit: int | None = None
) -> object:
    base_url, token = resolve_credentials()
    resp = _request(method, base_url, token, path, body=body, limit=limit)
    if resp.status_code == 401:
        raise ClientError(
            "not logged in / token rejected — run sediment login", status=401
        )
    if resp.status_code == 403:
        raise ClientError(
            "operator authority required — run sediment login with an operator token",
            status=403,
        )
    if resp.status_code >= 300:
        raise ClientError(_error_detail(resp), status=resp.status_code)
    try:
        return resp.json()
    except (ValueError, RecursionError):
        raise ClientError("invalid JSON response from server") from None


def get_json(path: str, *, limit: int | None = None) -> object:
    """GET ``path`` with resolved credentials; returns the parsed JSON body.
    Raises ``ClientError`` with the actionable message on the two operator
    failure modes (401, connection refused) and any other non-2xx."""
    return _request_json("GET", path, limit=limit)


def post_json(path: str, body: object) -> object:
    """POST ``body`` to ``path`` with resolved credentials; returns the parsed
    JSON body.  Same failure mapping as :func:`get_json` — the ingest doors
    answer 200 with a skip reason rather than an error, so a non-2xx here is
    a real problem."""
    return _request_json("POST", path, body=body)


def read_evidence(
    path: str, *, params: dict[str, str] | None = None, body: bytes | None = None
) -> bytes:
    """Read one complete bounded evidence response with operator credentials."""
    if body is not None and len(body) > EVIDENCE_REQUEST_BYTES_LIMIT:
        raise ClientError("evidence request exceeds the 64 KiB limit")
    base_url, token = resolve_credentials()
    try:
        with (
            _http() as http,
            http.stream(
                "GET" if body is None else "POST",
                _url(base_url, path),
                params=params,
                content=body,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "Accept-Encoding": "identity",
                },
                timeout=httpx.Timeout(_TIMEOUT_SECONDS, read=40.0),
            ) as response,
        ):
            if response.status_code == 401:
                raise ClientError(
                    "not logged in / token rejected — run sediment login", status=401
                )
            if response.status_code == 403:
                raise ClientError(
                    "operator authority required — run sediment login with an operator token"
                )
            if response.status_code != 200:
                raise ClientError(f"evidence server error ({response.status_code})")
            if (
                response.headers.get("Content-Encoding", "identity").lower()
                != "identity"
            ):
                raise ClientError("evidence response must use identity encoding")
            content = bytearray()
            for chunk in response.iter_bytes():
                if len(content) + len(chunk) > EVIDENCE_RESPONSE_BYTES_LIMIT:
                    raise ClientError("evidence response exceeds the 1 MiB limit")
                content.extend(chunk)
            return bytes(content)
    except httpx.HTTPError:
        raise ClientError(
            "evidence request failed; check the server connection"
        ) from None


def current_url() -> str:
    """The resolved server URL, for a verb that has to reason about *which*
    server it is about to write to."""
    base_url, _ = resolve_credentials()
    return base_url


_version_checked = False


def maybe_warn_version_skew() -> None:
    """Warn once per process when the server's version differs from this
    client's, printing the exact command that installs the server's version.
    A failed or unreadable probe is silent — the verb's own request will
    surface the real error."""
    global _version_checked
    if _version_checked:
        return
    _version_checked = True
    try:
        me = get_json("/v1/me")
    except (ClientError, ValueError):
        return
    if not isinstance(me, dict):
        return
    advice = version_skew_advice(me.get("version"), __version__)
    if advice:
        print(ui.warn_line(advice), file=sys.stderr)
