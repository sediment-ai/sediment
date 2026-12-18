# SPDX-License-Identifier: AGPL-3.0-or-later
"""Authenticated operator requests and local login configuration."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Annotated, Literal, NotRequired, TypedDict

import httpx
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from . import __version__, ui, version_skew_advice
from .delivery import is_loopback_host as is_loopback_host
from .delivery import normalized_server_url, strict_json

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
    ) -> None:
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


def read_config(*, for_update: bool = False) -> dict[str, object]:
    """Allow read-only overrides, but never overwrite a config we cannot read."""
    try:
        cfg = strict_json(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(cfg, dict):
            return cfg
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        pass
    if for_update:
        raise ClientError(
            "cannot read ~/.sediment/config.json — check permissions and JSON"
        )
    return {}


def saved_servers(config: dict[str, object]) -> dict[str, dict[str, object]]:
    servers = config.get("servers", {})
    if not isinstance(servers, dict) or not all(
        isinstance(v, dict) for v in servers.values()
    ):
        raise ClientError("invalid servers in ~/.sediment/config.json")
    return servers


def publish_private(path: Path, content: bytes, *, replace: bool) -> None:
    """Publish complete 0600 files. A hard link keeps evidence create-only."""
    fd, name = tempfile.mkstemp(prefix=".sediment-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as output:
            os.fchmod(output.fileno(), 0o600)
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_private_config(path: Path, content: str) -> None:
    if path.is_symlink():
        raise ValueError(
            "refusing to replace a symbolic link with private configuration"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    publish_private(path, content.encode("utf-8"), replace=True)


def write_config(cfg: dict[str, object]) -> None:
    write_private_config(CONFIG_PATH, json.dumps(cfg, indent=2) + "\n")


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
        "not logged in — run sediment login <url>",
        diagnostic="not logged in; run sediment login",
    )


_AUTH_ERRORS = {
    401: "not logged in / token rejected — run sediment login <url>",
    403: "operator authority required — run sediment login with an operator token",
}


def _request(
    path: str,
    *,
    login: tuple[str, str] | None = None,
    content: bytes | None = None,
    params: dict[str, str] | None = None,
    limit: int | None = None,
    evidence: bool = False,
) -> httpx.Response:
    """Login probes supplied credentials. Other calls use operator credentials."""
    base, token = login or resolve_credentials()
    url = f"{validate_server_url(base)}/{path.lstrip('/')}"

    if any(ord(c) < 32 or ord(c) == 127 for c in token):
        raise ClientError("invalid credential")
    headers = {"Authorization": f"Bearer {token}"}
    if limit is not None:
        headers["Accept-Encoding"] = "identity"
    if content is not None or evidence:
        headers["Content-Type"] = "application/json"
    elif limit:
        headers["User-Agent"] = "sediment-doctor/1"
    timeout = httpx.Timeout(_TIMEOUT_SECONDS, read=40 if evidence else _TIMEOUT_SECONDS)
    method = "GET" if content is None else "POST"
    try:
        with (
            _http() as http,
            http.stream(
                method,
                url,
                headers=headers,
                params=params,
                content=content,
                timeout=timeout,
            ) as response,
        ):
            status = response.status_code
            if not login and status in _AUTH_ERRORS:
                raise ClientError(_AUTH_ERRORS[status], status=status)
            if evidence and status != 200:
                raise ClientError(f"evidence server error ({status})")
            result = _read(response, limit)
            if status >= 300:
                detail = (
                    "that's not a valid token"
                    if status == 401
                    else _error_detail(result)
                )
                raise ClientError(detail, status=status)
            return result

    except (httpx.HTTPError, httpx.InvalidURL, UnicodeError):
        raise ClientError(
            "is the server running? sediment server or docker compose up",
            diagnostic="unreachable",
        ) from None


def _read(response: httpx.Response, limit: int | None) -> httpx.Response:
    if limit is None:
        response.read()
        return response
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise ClientError("unexpected response encoding")
    data = bytearray()
    for chunk in response.iter_bytes():
        if len(data) + len(chunk) > limit:
            raise ClientError("server response too large")
        data.extend(chunk)
    return httpx.Response(response.status_code, content=bytes(data))


_REPOSITORY_ERRORS = {
    "repository_selector_ambiguous": "provide repository provider, host, and ID",
    "repository_evidence_limit": "complete repository evidence exceeds the read limit",
}


def _error_detail(resp: httpx.Response) -> str:
    try:
        match resp.json():
            case {"detail": str(detail)}:
                return ui.printable_text(detail)
            case {"detail": {"reason": str(reason)}} if reason in _REPOSITORY_ERRORS:
                return f"{reason}: {_REPOSITORY_ERRORS[reason]}"
    except (ValueError, RecursionError):
        pass
    return f"server error ({resp.status_code})"


class Identity(TypedDict):
    authority: Literal["operator", "ingest", "retrieval"]
    client_id: Annotated[str, Field(min_length=1)]
    org_id: Annotated[str, Field(min_length=1)]
    version: NotRequired[object]


_IDENTITY = TypeAdapter(Identity)


def probe_me(base_url: str, token: str) -> Identity:
    resp = _request("/v1/me", login=(base_url, token), limit=8192)

    try:
        return _IDENTITY.validate_python(resp.json(), strict=True)
    except (ValueError, TypeError, RecursionError):
        raise ClientError(
            "server did not confirm credential authority; upgrade the API before login"
        ) from None


def _decode(response: httpx.Response) -> object:
    try:
        return response.json()
    except (ValueError, RecursionError):
        raise ClientError("invalid JSON response from server") from None


def get_json(path: str, *, limit: int | None = None) -> object:
    return _decode(_request(path, limit=limit))


def post_json(path: str, body: object) -> object:
    data = json.dumps(
        body, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()
    return _decode(_request(path, content=data))


def read_evidence(
    path: str, *, params: dict[str, str] | None = None, body: bytes | None = None
) -> bytes:
    """Read one complete bounded evidence response with operator credentials."""
    from sediment_core import (
        EVIDENCE_REQUEST_BYTES_LIMIT,
        EVIDENCE_RESPONSE_BYTES_LIMIT,
    )

    if body is not None and len(body) > EVIDENCE_REQUEST_BYTES_LIMIT:
        raise ClientError("evidence request exceeds the 64 KiB limit")
    return _request(
        path,
        params=params,
        content=body,
        limit=EVIDENCE_RESPONSE_BYTES_LIMIT,
        evidence=True,
    ).content


def current_url() -> str:
    return resolve_credentials()[0]


_version_checked = False


def maybe_warn_version_skew() -> None:
    global _version_checked
    if _version_checked:
        return
    _version_checked = True
    try:
        me = get_json("/v1/me")
    except (ClientError, ValueError):
        return
    advice = (
        version_skew_advice(me.get("version"), __version__)
        if isinstance(me, dict)
        else None
    )
    if advice:
        print(ui.warn_line(advice), file=sys.stderr)


def validate_response[T: BaseModel](schema: type[T], data: object) -> T:
    try:
        return schema.model_validate(data, strict=True)
    except ValidationError:
        raise ClientError(
            "Invalid response from the server. Check the server version."
        ) from None
