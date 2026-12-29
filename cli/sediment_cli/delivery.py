# SPDX-License-Identifier: AGPL-3.0-or-later
"""Standalone prepared-body delivery and private WAL replay (ADR 0017)."""

import argparse
import base64
import errno
import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import signal
import socket
import sqlite3
import ssl
import stat
import sys
import threading
import time
import uuid
from collections.abc import Callable, Generator, Mapping
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from http.client import HTTPConnection, HTTPException, HTTPResponse
from pathlib import Path
from typing import Literal, Self, cast
from urllib.parse import SplitResult, unquote, urlsplit

FORMAT_VERSION = 2
DB_FILENAME = "delivery.sqlite3"
MAX_ACTIVE_BYTES = 256 * 1024 * 1024
MAX_ACTIVE_ENTRIES = 2048
MAX_TEXT_BYTES = 256 * 1024
MAX_CONTEXT_BYTES = 4 * 1024
MAX_ENTRY_BYTES = 8 * 1024 * 1024
_ENCODED = ((MAX_ENTRY_BYTES + 2) // 3) * 4
MAX_STDIN_BYTES = _ENCODED + 16384
REPLAY_WINDOW_SECONDS = 24 * 60 * 60
RECEIPT_RETENTION_SECONDS = 7 * 24 * 60 * 60
MAX_RECEIPTS = 2048
MAX_BATCH_ATTEMPTS = 32
HTTP_TIMEOUT_SECONDS = 5
MAX_BACKOFF_SECONDS = 60
MAX_RESPONSE_BYTES = 65536
BUSY_TIMEOUT_MS = 2000
_UUID_GLOB = "-".join("[0-9a-fA-F]" * size for size in (8, 4, 4, 4, 12))

Channel = Literal["gateway", "events"]
DispositionStatus = Literal[
    "queued", "pending", "blocked", "acknowledged", "skipped", "declined"
]
type Env = Mapping[str, str]
type DB = sqlite3.Connection
type Directory = str | Path
_Summary = dict[str, int | bool | str]
_Status = dict[str, int | float | bool | dict[str, int] | None]

_SCHEMA = f"""
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id TEXT PRIMARY KEY CHECK (delivery_id GLOB '{_UUID_GLOB}' AND length(delivery_id)=36),
    channel TEXT CHECK (channel IN ('gateway','events')),
    destination TEXT, body BLOB, sha256 TEXT, captured_at TEXT,
    enqueued_at REAL CHECK (enqueued_at>=0),
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts>=0),
    next_attempt REAL NOT NULL DEFAULT 0 CHECK (next_attempt>=0),
    reason TEXT NOT NULL, fact_id TEXT, stored INTEGER,
    completed_at REAL CHECK (completed_at>=0),
    CHECK (CASE WHEN completed_at IS NULL THEN
        status IN ('pending','blocked') AND channel IS NOT NULL AND body IS NOT NULL
        AND sha256 IS NOT NULL AND enqueued_at IS NOT NULL AND fact_id IS NULL AND stored IS NULL
    ELSE body IS NULL AND sha256 IS NULL AND CASE
        WHEN fact_id IS NULL AND stored IS NULL THEN
            (status='acknowledged' AND reason='events_delivered')
            OR (status='skipped' AND reason='no_session')
            OR (status='declined' AND reason IN ('buffer_full','expired','invalid_record'))
        ELSE status='acknowledged' AND coalesce(length(fact_id),0) BETWEEN 1 AND 1024
            AND ((reason='gateway_stored' AND stored IS 1)
              OR (reason='gateway_duplicate' AND stored IS 0))
    END END)
) STRICT;
CREATE INDEX IF NOT EXISTS idx_deliveries_due
ON deliveries(completed_at,next_attempt,enqueued_at,delivery_id);
PRAGMA user_version={FORMAT_VERSION};
COMMIT;
"""

logger = logging.getLogger("sediment.delivery")
# A timed-out OS resolver may finish later; only one resolver can remain alive.
_DNS_LOCK = threading.Lock()


class DeliveryError(ValueError):
    @property
    def reason(self) -> str:
        return self.args[0]


def _require[T](value: T | None, reason: str = "invalid_request") -> T:
    if not value:
        raise DeliveryError(reason)
    return value


@dataclass(frozen=True)
class Disposition:
    delivery_id: str
    status: DispositionStatus
    reason: str
    fact_id: str | None = None
    stored: bool | None = None
    fallback_reason: str | None = None

    def as_dict(self) -> dict[str, object]:
        fields = {k: v for k, v in vars(self).items() if v is not None}
        return dict(format_version=FORMAT_VERSION, **fields)

    def report(self) -> Self:
        message = "delivery_disposition delivery_id=%(delivery_id)s status=%(status)s reason=%(reason)s"
        logger.warning(message, vars(self))
        return self


@dataclass(frozen=True)
class DeliveryRequest:
    channel: Channel
    destination: str
    body: bytes
    captured_at: str
    delivery_id: str

    def as_dict(self) -> dict[str, str]:
        fields = vars(self).copy()
        fields["body_base64"] = base64.b64encode(fields.pop("body")).decode()
        return fields


def _uuid(val: object) -> str:
    if isinstance(val, str):
        with suppress(ValueError):
            return str(uuid.UUID(val))
    raise DeliveryError("invalid_request")


def is_loopback_host(host: str) -> bool:
    with suppress(ValueError):
        address = ipaddress.ip_address(host)
        return address.is_loopback and (address.version == 4 or str(address) == "::1")
    return host.lower() == "localhost"


_PATHS = {"events": "/v1/events", "gateway": "/ingest/gateway"}
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"


def _server(value: str, gateway: bool = False) -> SplitResult:
    p = urlsplit(value)
    host = _require(p.hostname)
    _require(p.scheme in ("http", "https") and not p.netloc.endswith(":"))
    _require(p.port != 0 and not re.search(r"[\x00-\x1f\x7f?#\\@]", value))
    _require(gateway or p.scheme == "https" or is_loopback_host(host))
    try:
        ipaddress.ip_address(host)
    except ValueError:
        name = host.removesuffix(".").encode("idna").decode().lower()
        _require(len(name) <= 253 and re.fullmatch(rf"{_LABEL}(?:\.{_LABEL})*", name))
        _require("." not in name or not re.fullmatch("[0-9.]+", name))
    return p


def normalized_server_url(url: str) -> str | None:
    with suppress(ValueError):
        _require(not re.search(r"[\x00-\x1f\x7f]", url))
        _require(_server(url.strip()).path in ("", "/"))
        return url.strip().rstrip("/")
    return None


def _destination(channel: str, value: str) -> str:
    _require(isinstance(channel, str) and channel in _PATHS)
    _require(isinstance(value, str) and len(value) <= 2048)
    value = value.strip().rstrip("/")
    _require(re.fullmatch("[!-~]+", value))
    p = _server(value, channel == "gateway")
    path = _PATHS[channel]
    _require(p.path in ("", path))
    host = _require(p.hostname)
    authority = f"[{host}]" if ":" in host else host
    port = f":{p.port}" if p.port else ""
    return f"{p.scheme}://{authority}{port}{path}"


def prepare_request(
    channel: str,
    destination: str,
    body: bytes,
    *,
    captured_at: str | None = None,
    delivery_id: str | None = None,
) -> DeliveryRequest:
    _require(isinstance(body, bytes))
    _require(len(body) <= MAX_ENTRY_BYTES, "entry_too_large")
    with suppress(ValueError, TypeError, OverflowError):
        endpoint = _destination(channel, destination)
        parse = datetime.fromisoformat
        dt = datetime.now(UTC) if captured_at is None else parse(captured_at)
        _require(dt.tzinfo)
        stamp = dt.astimezone(UTC).isoformat()
        did = str(uuid.uuid4()) if delivery_id is None else _uuid(delivery_id)
        return DeliveryRequest(cast(Channel, channel), endpoint, body, stamp, did)
    raise DeliveryError("invalid_request")


def _validated(req: DeliveryRequest) -> DeliveryRequest:
    _require(isinstance(req, DeliveryRequest))
    return prepare_request(**vars(req))


def request_from_dict(value: object) -> DeliveryRequest:
    if not isinstance(value, dict) or "body" in value or "body_base64" not in value:
        raise DeliveryError("invalid_request")
    fields = value.copy()
    raw = fields.pop("body_base64")
    _require(isinstance(raw, str) and len(raw) <= _ENCODED, "entry_too_large")
    try:
        body = base64.b64decode(raw, validate=True)
    except ValueError:
        raise DeliveryError("invalid_request") from None
    with suppress(TypeError):
        return prepare_request(body=body, **fields)
    raise DeliveryError("invalid_request")


# Basic redaction, restated from core's redaction.py because this module runs
# without it. test_client_redaction_matches_core pins the two together.
_MARKER = "[REDACTED_CREDENTIAL]"
_CREDENTIAL_KEY = re.compile(
    r"(?is)(?:proxy[-_])?authorization|(?:.*[-_])?api[-_]key|apikey"
)
_OPAQUE_VALUE = r"[A-Za-z0-9\-._~+/]{16,}=*"
_HEADER = re.compile(
    rf"(?i)(?P<prefix>\bAuthorization\s*[:=]\s*Bearer[ \t]+){_OPAQUE_VALUE}"
)
_QUOTED = re.compile(
    r"(?P<prefix>(?P<label>['\"])(?P<key>[^'\"]+)(?P=label)\s*:\s*)(?P<quote>['\"])"
    r"(?P<value>(?:\\[^\n]?|(?!(?P=quote))[^\\\n])++)(?:(?P<end>(?P=quote))|(?=\n)|\Z)"
)
_ASSIGNMENT = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(?P<prefix>(?P<label>['\"]?)"
    r"(?:[A-Za-z0-9_-]*[_-])?api[_ -]?key(?P=label)\s*[:=]\s*)"
    r"(?:(?P<quote>['\"])[^'\"\s]{8,}(?:(?P<end>(?P=quote))|\Z)"
    rf"|{_OPAQUE_VALUE})"
)
_BEARER = re.compile(rf"(?i)(?P<prefix>\bBearer[ \t]+)(?P<value>{_OPAQUE_VALUE})")
_PROVIDER_KEY = re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{16,}(?![A-Za-z0-9_-])")
_PLACEHOLDERS = frozenset(
    [
        "anything",
        "no-key-required",
        "not-needed",
        "not-required",
        "placeholder",
        "sk-no-key-required",
        "undefined",
        "your-api-key",
        "your_api_key",
    ]
)
# Exempt identities by wire location. Tool input and results can contain
# arbitrary properties named "id", "model" or "file_path".
_IDENTITY_FIELDS = {
    (): {"session_id", "user_id"},
    ("events",): {
        "session_id",
        "user_id",
        "source_event_id",
        "call_ref_id",
        "rejected_call_id",
        "accepted_call_id",
        "file_path",
        "repo",
    },
    ("capture",): {"id"},
    ("payload",): {"session_id", "user_id", "end_user", "model", "litellm_call_id"},
    ("payload", "response"): {"id", "model"},
}
for _metadata in (
    ("payload", "metadata"),
    ("payload", "metadata", "requester_metadata"),
):
    _IDENTITY_FIELDS[_metadata] = {"session_id", "user_id", "end_user"}
    _IDENTITY_FIELDS[(*_metadata, "requester_custom_headers")] = {
        "x-codex-turn-metadata",
        "x-sediment-session",
        "x-sediment-agent",
    }
for _message in (
    ("payload", "messages"),
    ("payload", "response", "choices", "message"),
    ("payload", "response", "output"),
    ("payload", "response"),
):
    _IDENTITY_FIELDS[(*_message, "tool_calls")] = {"id"}
    _IDENTITY_FIELDS[(*_message, "content", "tool_block")] = {"id", "tool_use_id"}
    _IDENTITY_FIELDS.setdefault(_message, set()).update(
        {"id", "tool_call_id", "call_id"}
    )


def _redact_text(text: str, known: set[str]) -> str:
    def assignment(match: re.Match[str]) -> str:
        quote, end = match["quote"] or "", match["end"] or ""
        return f"{match['prefix']}{quote}{_MARKER}{end}"

    def structured(match: re.Match[str]) -> str:
        named = _CREDENTIAL_KEY.fullmatch(match["key"])
        return assignment(match) if named else match[0]

    text = _HEADER.sub(rf"\g<prefix>{_MARKER}", text)
    text = _ASSIGNMENT.sub(assignment, _QUOTED.sub(structured, text))
    text = _BEARER.sub(rf"\g<prefix>{_MARKER}", text)
    text = _PROVIDER_KEY.sub(_MARKER, text)
    if known:
        text = "\n".join(_MARKER if x in known else x for x in text.split("\n"))
    return text


_ENCODED_CONTENT = frozenset({"arguments", "content", "output", "result"})


def _credentials(value: object, key: str = "") -> Generator[str]:
    """Yield each credential that also identifies a whole line elsewhere."""
    if isinstance(value, dict):
        for name, item in value.items():
            yield from _credentials(item, name)
    elif isinstance(value, list):
        for item in value:
            yield from _credentials(item)
    elif isinstance(value, str) and _CREDENTIAL_KEY.fullmatch(key):
        bearer = _BEARER.fullmatch(value)
        found = bearer["value"] if bearer else value
        named = len(found) >= 8 and "\n" not in found
        if named and found.casefold() not in _PLACEHOLDERS:
            yield found
    elif isinstance(value, str) and key in _ENCODED_CONTENT:
        with suppress(ValueError, RecursionError):
            yield from _credentials(_decode_members(value))


def _decode_members(value: str) -> object:
    """Decode JSON and keep every member, including repeated names."""
    return json.loads(value, object_pairs_hook=lambda pairs: [{k: v} for k, v in pairs])


def _redact_encoded(value: str, known: set[str]) -> str:
    """Redact JSON inside a string. Tool output is content, so it can't fail."""
    try:
        members = _decode_members(value)
        if _redact_json(members, known, ("decoded",)) == members:
            return value
        with suppress(DeliveryError):
            clean = _redact_json(strict_json(value), known, ("decoded",))
            return json.dumps(clean, ensure_ascii=value.isascii(), allow_nan=False)
        # Repeated names and non-finite numbers can't be encoded again without
        # changing them. Edit the text, unless an escape hides a credential.
        text = _redact_text(value, known)
        members = _decode_members(text)
        hidden = _redact_json(members, known, ("decoded",)) != members
        return _MARKER if hidden else text
    except json.JSONDecodeError:
        return _redact_text(value, known)
    except (ValueError, RecursionError):
        return _MARKER  # too deep or too large to check


def _redact_string(value: str, known: set[str], path: tuple[str, ...]) -> str:
    key = path[-1] if path else ""
    if key in _IDENTITY_FIELDS.get(path[:-1], set()):
        return value
    if _CREDENTIAL_KEY.fullmatch(key):
        if value in (_MARKER, f"Bearer {_MARKER}"):
            return value
        bearer = _BEARER.fullmatch(value)
        return (bearer["prefix"] if bearer else "") + _MARKER
    if key in _ENCODED_CONTENT and value.lstrip().startswith(("{", "[")):
        # Decode escapes before matching credential names. Malformed tool
        # arguments are ordinary text. Never rewrite clean argument bytes.
        return _redact_encoded(value, known)
    return _redact_text(value, known)


def _redact_json(value: object, known: set[str], path: tuple[str, ...] = ()) -> object:
    if isinstance(value, dict):
        # A tool result can be any JSON object. Only typed call blocks
        # have join keys inside message content.
        if path[-1:] == ("content",) and value.get("type") in (
            "tool_use",
            "tool_call",
            "tool_result",
        ):
            path = (*path, "tool_block")
        clean = {}
        for key, item in value.items():
            child = (*path, key)
            if key == "content" and value.get("role") == "tool":
                child = ("result",)
            clean[key] = _redact_json(item, known, child)
        if path == ("events",) and value.get("kind") in (
            "edit_observation",
            "rejected_edit",
        ):
            _bound_redacted_edit(clean, value)
        return clean
    if isinstance(value, list):
        return [_redact_json(item, known, path) for item in value]
    return _redact_string(value, known, path) if isinstance(value, str) else value


def _bound_redacted_edit(event: dict, original: dict) -> None:
    """A longer marker must not cause an otherwise valid edit to be rejected.

    Leave the two texts that retention compares. A marker in place of either one
    would score as a deletion, so the API skips that event as oversized instead.
    """
    for name in (
        "context_before",
        "context_after",
        "removed_text",
        "proposed",
    ):
        value = event.get(name)
        if not isinstance(value, str) or value == original.get(name):
            continue
        context = name.startswith("context_")
        limit = MAX_CONTEXT_BYTES if context else MAX_TEXT_BYTES
        if len(value.encode("utf-8", "replace")) <= limit:
            continue
        # The server audits the marker even when the original field was optional.
        event[name] = _MARKER
        if context:
            event["context_coverage"] = "partial"


def prepare_event(event: dict) -> dict:
    """Size transcript batches using the bytes that will reach the buffer.

    The standalone enqueue path still checks the whole request, including
    requests from clients that do not use the transcript packer.
    """
    if os.environ.get("SEDIMENT_DELIVERY_DIR", "").strip() and _redacts(os.environ):
        clean = _redact_json(event, set(_credentials(event)), ("events",))
        return cast(dict, clean)
    return event


def _redact_body(body: bytes) -> bytes:
    """Redact a JSON body, or keep its exact bytes when nothing matches."""
    try:
        data = strict_json(body)
        clean = _redact_json(data, set(_credentials(data)))
        if clean == data:
            return body
        text = json.dumps(clean, ensure_ascii=body.isascii(), allow_nan=False)
        # json.loads accepts the same encoding of an unpaired surrogate.
        return text.encode("utf-8", "surrogatepass")
    except (ValueError, RecursionError):
        # Never store what redaction couldn't read.
        raise DeliveryError("redaction_failed") from None


def _redacts(env: Env) -> bool:
    return env.get("SEDIMENT_DELIVERY_REDACT", "").strip() not in ("", "0")


def strict_json(data: bytes | str) -> object:
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result = dict(pairs)
        _require(len(result) == len(pairs))
        return result

    def finite(s: str) -> float:
        n = float(s)
        _require(math.isfinite(n))
        return n

    with suppress(ValueError, RecursionError):
        return json.loads(
            data, object_pairs_hook=unique, parse_constant=finite, parse_float=finite
        )
    raise DeliveryError("invalid_request")


def resource_user_id(env: Env = os.environ) -> str | None:
    attrs = env.get("OTEL_RESOURCE_ATTRIBUTES", "")
    match = re.search(r"(?:^|,)\s*user\.id\s*=\s*([^,\s][^,]*)", attrs)
    return match[1].strip() if match else None


_ENDPOINT = {"events": "SEDIMENT_EVENTS_ENDPOINT", "gateway": "SEDIMENT_INGEST_URL"}
_TOKEN = {"events": "SEDIMENT_INGEST_TOKEN", "gateway": "SEDIMENT_GATEWAY_INGEST_TOKEN"}


def configured_destination(channel: str, env: Env | None = None) -> str:
    env = os.environ if env is None else env
    key = _require(_ENDPOINT.get(channel), "configuration_invalid")
    value = _require(env.get(key), "configuration_missing")
    with suppress(ValueError):
        dest = _destination(channel, value)
        p = urlsplit(dest)
        if p.scheme == "http" and not is_loopback_host(p.hostname or ""):
            origin = env.get("SEDIMENT_GATEWAY_LOCAL_HTTP_ORIGIN", "")
            _require(
                re.fullmatch("[!-~]+", origin) and urlsplit(origin).path in ("", "/")
            )
            _require(_destination(channel, origin) == dest)
        return dest
    raise DeliveryError("configuration_invalid")


def _credential(channel: str, env: Env) -> str:
    token = env.get(_TOKEN[channel])
    if not token and channel == "events":
        headers = env.get("OTEL_EXPORTER_OTLP_HEADERS", "")
        values = re.findall(r"(?:^|,)\s*authorization\s*=([^,]*)", headers, re.I)
        decoded = (unquote(v).strip() for v in values)
        token = next((v[7:] for v in decoded if v.lower().startswith("bearer ")), None)
    token = _require(token, "credentials_missing")
    valid = isinstance(token, str) and re.fullmatch("[ -~]+", token)
    _require(valid, "credentials_invalid")
    return token


def _configuration(req: DeliveryRequest, env: Env) -> str:
    dest = configured_destination(req.channel, env)
    _require(dest == req.destination, "destination_changed")
    return _credential(req.channel, env)


def _connect(target: SplitResult, deadline: float) -> socket.socket:
    host = _require(target.hostname)
    secure = target.scheme == "https"
    port = target.port or (443 if secure else 80)
    addresses: list[tuple[int, int, int, str, tuple[object, ...]]] = []

    def remaining() -> float:
        return max(0, deadline - time.monotonic())

    def resolve() -> None:
        # Only DNS can outlive the caller. No request or credential enters this thread.
        try:
            with suppress(OSError, ValueError):
                _require(remaining())
                addresses.extend(
                    socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
                )
        finally:
            _DNS_LOCK.release()

    resolver = threading.Thread(target=resolve, daemon=True)
    _require(_DNS_LOCK.acquire(timeout=remaining()))
    try:
        resolver.start()
    except Exception:
        _DNS_LOCK.release()
        raise
    resolver.join(remaining())
    _require(not resolver.is_alive())
    for family, kind, proto, _, address in addresses:
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(_require(remaining()))
            sock.connect(address)
            if secure:
                ctx = ssl.create_default_context()
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                sock.settimeout(_require(remaining()))
                return ctx.wrap_socket(sock, server_hostname=host)
            return sock
        except (OSError, ValueError):
            sock.close()
    raise OSError


def _events_ack(did: str, data: dict[str, object]) -> Disposition:
    # A server that omits retryable_skips can't rule out a retry.
    retryable = data.get("retryable_skips", 1)
    _require(len(data) == 3 + ("retryable_skips" in data))
    skips = data["skipped"]
    _require("retryable_skips" not in data or isinstance(skips, dict))
    counts = list(skips.values()) if isinstance(skips, dict) else [skips]
    totals = [data["stored"], data["duplicates"], retryable, *counts]
    _require(all(type(n) is int and n >= 0 for n in totals))
    if data["stored"] or data["duplicates"] or not any(counts):
        return Disposition(did, "acknowledged", "events_delivered")
    if retryable:
        return Disposition(did, "pending", "events_skipped")
    names = sorted(
        n for n in cast(dict[str, int], skips) if re.fullmatch("[a-z_]{1,64}", n)
    )
    logger.warning("delivery_rejected delivery_id=%s skipped=%s", did, ",".join(names))
    return Disposition(did, "declined", "events_rejected")


def _ack(req: DeliveryRequest, response: HTTPResponse) -> Disposition:
    did, code = req.delivery_id, response.status
    if code in (408, 429) or 500 <= code < 600:
        return Disposition(did, "pending", "retryable_http")
    if 300 <= code < 500:
        reason = "redirect_rejected" if code < 400 else "client_rejected"
        if code in (401, 403):
            reason = "authentication_rejected"
        return Disposition(did, "blocked", reason)
    with suppress(ValueError):
        _require(code == 200)
        body = response.read(MAX_RESPONSE_BYTES + 1)
        _require(len(body) <= MAX_RESPONSE_BYTES)
        if response.length:
            raise OSError
        data = strict_json(body)
        match data:
            case {"stored": _, "duplicates": _, "skipped": _}:
                _require(req.channel == "events")
                return _events_ack(did, cast(dict[str, object], data))
            case {"skipped": True, "reason": "no_session"}:
                _require(req.channel == "gateway" and len(data) == 2)
                return Disposition(did, "skipped", "no_session")
            case {"fact_id": str(fid), "stored": bool(ok)}:
                _require(req.channel == "gateway" and len(data) == 2)
                valid = r"[^\x00-\x1f\ud800-\udfff]{1,1024}"
                _require(fid.strip(" \t\n\r") == fid and re.fullmatch(valid, fid))
                reason = "gateway_stored" if ok else "gateway_duplicate"
                return Disposition(did, "acknowledged", reason, fid, ok)
    return Disposition(did, "pending", "invalid_acknowledgment")


def _send_prepared(request: DeliveryRequest, token: str) -> Disposition:
    p = urlsplit(request.destination)
    deadline = time.monotonic() + HTTP_TIMEOUT_SECONDS
    with (
        suppress(OSError, HTTPException, ValueError, RuntimeError),
        closing(HTTPConnection(p.netloc, timeout=HTTP_TIMEOUT_SECONDS)) as conn,
        ExitStack() as stack,
    ):
        transport = conn.sock = _connect(p, deadline)

        def interrupt() -> None:
            with suppress(OSError):
                transport.shutdown(socket.SHUT_RDWR)

        timer = threading.Timer(deadline - time.monotonic(), interrupt)
        stack.callback(timer.cancel)
        timer.start()
        headers = {
            "Host": p.netloc,
            "Content-Type": "application/json",
            "User-Agent": "sediment-delivery/1",
            "Authorization": f"Bearer {token}",
        }
        if request.channel == "events":
            headers["Sediment-Events-Receipt"] = "2"
        _require(time.monotonic() < deadline)
        conn.request("POST", p.path, request.body, headers)
        with conn.getresponse() as response:
            result = _ack(request, response)
            _require(time.monotonic() < deadline)
            return result.report()
    return Disposition(request.delivery_id, "pending", "transport_failure").report()


def send_once(request: DeliveryRequest, *, env: Env | None = None) -> Disposition:
    try:
        result, _ = _attempt(request, os.environ if env is None else env)
        return result
    except DeliveryError as exc:
        return Disposition(str(uuid.uuid4()), "blocked", exc.reason).report()


def _attempt(req: DeliveryRequest, env: Env) -> tuple[Disposition, bool]:
    """Only a real HTTP attempt counts toward the batch limit."""
    req = _validated(req)
    try:
        token = _configuration(req, env)
    except DeliveryError as exc:
        return Disposition(req.delivery_id, "blocked", exc.reason).report(), False
    return _send_prepared(req, token), True


_ERRORS = (OSError, ValueError, sqlite3.Error)
_UNSAFE = "unsafe_storage"
_BUSY = "storage_busy"
_UNAVAILABLE = "storage_unavailable"


def _failure(exc: Exception) -> str:
    if isinstance(exc, DeliveryError):
        return exc.reason
    if isinstance(exc, sqlite3.OperationalError) and re.search(
        "locked|busy", str(exc), re.I
    ):
        return _BUSY
    if isinstance(exc, OSError) and exc.errno in (errno.ELOOP, errno.ENOTDIR):
        return _UNSAFE
    return _UNAVAILABLE


def _retry[T](operation: Callable[[], T], windows: int = 3) -> T:
    deadline = time.monotonic() + windows * BUSY_TIMEOUT_MS / 1000
    while True:
        try:
            return operation()
        except _ERRORS as exc:
            if _failure(exc) != _BUSY or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


@contextmanager
def _tx(db: DB) -> Generator[None]:
    with db:
        db.execute("BEGIN IMMEDIATE")
        yield


def _check_file(fd: int, name: str) -> None:
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    private = info.st_mode == stat.S_IFREG | 0o600 and info.st_nlink <= 1
    _require(private and info.st_uid == os.getuid(), _UNSAFE)


@contextmanager
def _private_dir(directory: Directory, create: bool) -> Generator[tuple[Path, int]]:
    path = Path(directory)
    _require(path.is_absolute() and ".." not in path.parts, _UNSAFE)
    parts = list(path.parts[1:])
    if sys.platform == "darwin" and parts and parts[0] in ("tmp", "var"):
        alias = Path("/") / parts[0]
        if alias.is_symlink() and alias.lstat().st_uid == 0:
            _require(os.readlink(alias) == f"private/{parts[0]}", _UNSAFE)
            parts.insert(0, "private")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    uid = os.getuid()
    fd = os.open("/", flags)
    try:
        for part in parts:
            parent = fd
            try:
                fd = os.open(part, flags, dir_fd=parent)
            except FileNotFoundError:
                if not create:
                    raise
                with suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=parent)
                    os.fsync(parent)
                fd = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            info = os.fstat(fd)
            sticky = info.st_uid == 0 and info.st_mode & stat.S_ISVTX
            safe = info.st_uid in (0, uid) and (sticky or not info.st_mode & 0o022)
            _require(safe, _UNSAFE)
        info = os.fstat(fd)
        _require(info.st_uid == uid and stat.S_IMODE(info.st_mode) == 0o700, _UNSAFE)
        for name in os.listdir(fd):
            with suppress(FileNotFoundError):
                _check_file(fd, name)
        if create:
            with suppress(FileExistsError):
                new = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW
                os.close(os.open(DB_FILENAME, new, 0o600, dir_fd=fd))
                os.fsync(fd)
            _check_file(fd, DB_FILENAME)
        yield Path("/", *parts, DB_FILENAME), fd
    finally:
        os.close(fd)


class _EmptyBuffer(FileNotFoundError):
    """The private directory exists, but no sender has initialized the database."""


@contextmanager
def _open_db(
    directory: Directory, *, create: bool, read_only: bool = False
) -> Generator[tuple[DB, int]]:
    with _private_dir(directory, create) as (target, fd), ExitStack() as resources:
        if not create:
            try:
                target.lstat()
            except FileNotFoundError:
                raise _EmptyBuffer from None
        uri = target.as_uri() + ("?mode=ro" if read_only else "?mode=rw")
        timeout = BUSY_TIMEOUT_MS / 1000
        db = sqlite3.connect(uri, uri=True, timeout=timeout, isolation_level=None)
        resources.callback(db.close)
        # One snapshot, even when two publishers race to initialize the file.
        query = """SELECT user_version,(SELECT sql FROM sqlite_master
                 WHERE type='table' AND name='deliveries') FROM pragma_user_version"""
        version, schema = db.execute(query).fetchone()
        fresh = version == 0 and schema is None
        valid = schema and _UUID_GLOB in schema and "'events'" in schema
        _require(fresh or (version == FORMAT_VERSION and valid), "invalid_record")
        if not read_only:
            mode = db.execute("PRAGMA journal_mode=WAL").fetchone()
            _require(mode == ("wal",), _BUSY)
            db.executescript("PRAGMA synchronous=FULL; PRAGMA secure_delete=ON;")
            if fresh:
                db.executescript(_SCHEMA)
        elif fresh:
            raise _EmptyBuffer
        yield db, fd


def _checkpoint(db: DB) -> None:
    _require(not db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], _BUSY)


def _scrub(db: DB) -> dict[str, str]:
    # Once committed, a scrub failure can never authorize direct fallback.
    try:
        db.execute("PRAGMA busy_timeout=0")
        try:
            _retry(partial(_checkpoint, db), 1)
        finally:
            db.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    except _ERRORS as exc:
        reason = _failure(exc)
        logger.warning("delivery_checkpoint reason=%s", reason)
        if reason != _BUSY:
            return {"error": reason}
    return {}


def _prune(db: DB, now: float) -> None:
    sql = """DELETE FROM deliveries WHERE completed_at<=? OR delivery_id IN (
           SELECT delivery_id FROM deliveries WHERE completed_at IS NOT NULL
           ORDER BY completed_at DESC,delivery_id DESC LIMIT -1 OFFSET ?)"""
    db.execute(sql, (now - RECEIPT_RETENTION_SECONDS, MAX_RECEIPTS))


def _expire_overdue(db: DB, now: float, delivery_id: str | None = None) -> bool:
    rows = db.execute(
        """UPDATE deliveries SET status='declined',reason='expired',
        completed_at=?,body=NULL,sha256=NULL WHERE completed_at IS NULL
        AND enqueued_at<=? AND delivery_id=coalesce(?,delivery_id) RETURNING delivery_id""",
        (now, now - REPLAY_WINDOW_SECONDS, delivery_id),
    ).fetchall()
    for (did,) in rows:
        Disposition(did, "declined", "expired").report()
    return bool(rows)


def _record_receipt(
    db: DB, result: Disposition, now: float, start: float | None = None
) -> bool:
    insert = """INSERT INTO deliveries(delivery_id,status,reason,completed_at)
              VALUES(:delivery_id,:status,:reason,:now)"""
    update = """UPDATE deliveries SET status=:status,reason=:reason,fact_id=:fact_id,
              stored=:stored,completed_at=:now,body=NULL,sha256=NULL
              WHERE delivery_id=:delivery_id AND enqueued_at=:start AND completed_at IS NULL"""
    sql = insert if start is None else update
    return db.execute(sql, dict(vars(result), now=now, start=start)).rowcount == 1


def _insert_entry(db: DB, req: DeliveryRequest, now: float) -> Disposition:
    did = req.delivery_id
    lookup = "SELECT channel,destination,body,captured_at FROM deliveries WHERE delivery_id=?"
    if row := db.execute(lookup, (did,)).fetchone():
        if row == (req.channel, req.destination, req.body, req.captured_at):
            return Disposition(did, "queued", "already_buffered")
        return Disposition(did, "declined", "identity_conflict")
    # count(body) materializes every payload while holding the writer lock.
    usage = (
        "SELECT count(*),total(length(body)) FROM deliveries WHERE completed_at IS NULL"
    )
    count, size = db.execute(usage).fetchone()
    if count >= MAX_ACTIVE_ENTRIES or size + len(req.body) > MAX_ACTIVE_BYTES:
        result = Disposition(did, "declined", "buffer_full")
        try:
            _record_receipt(db, result, now)
            _prune(db, now)
        except _ERRORS as exc:
            logger.warning("delivery_receipt_failed reason=%s", _failure(exc))
        return result
    sql = """INSERT INTO deliveries(delivery_id,channel,destination,body,sha256,
           captured_at,enqueued_at,status,reason) VALUES(:delivery_id,:channel,
           :destination,:body,:digest,:captured_at,:now,'pending','buffered')"""
    digest = hashlib.sha256(req.body).hexdigest()
    db.execute(sql, dict(vars(req), now=now, digest=digest))
    return Disposition(did, "queued", "buffered")


def enqueue(
    request: DeliveryRequest, directory: Directory, *, env: Env | None = None
) -> Disposition:
    def publish() -> Disposition:
        with _open_db(directory, create=True) as (db, _):
            with _tx(db):
                now = time.time()
                expired = _expire_overdue(db, now)
                _prune(db, now)
                result = _insert_entry(db, request, now)
            if expired:
                _scrub(db)
            return result

    did = str(uuid.uuid4())
    try:
        request = _validated(request)
        did = request.delivery_id
        if _redacts(os.environ if env is None else env):
            body = _redact_body(request.body)
            request = _validated(replace(request, body=body))
        return _retry(publish).report()
    except _ERRORS as exc:
        return Disposition(did, "declined", _failure(exc)).report()


def deliver(request: DeliveryRequest, *, env: Env | None = None) -> Disposition:
    env = os.environ if env is None else env
    reason = None
    if directory := env.get("SEDIMENT_DELIVERY_DIR", "").strip():
        result = enqueue(request, directory, env=env)
        if result.reason not in (_UNSAFE, _BUSY, _UNAVAILABLE):
            return result
        reason = result.reason
    logger.warning(
        "delivery_mode mode=best_effort reason=%s", reason or "buffer_disabled"
    )
    return replace(send_once(request, env=env), fallback_reason=reason)


def _worker_running(fd: int) -> bool:
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    fcntl.flock(fd, fcntl.LOCK_UN)
    return False


def _claim_worker(fd: int) -> bool:
    import fcntl

    with suppress(BlockingIOError):
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    # Only an exclusive owner blocks a shared probe. Retry a reader collision.
    if _worker_running(fd):
        return False
    raise DeliveryError(_BUSY)


def status(directory: Directory) -> _Status:
    out: _Status = dict(
        format_version=FORMAT_VERSION, worker_running=False, receipts={}
    )
    out.update(pending=0, pending_bytes=0, blocked=0, blocked_bytes=0)
    out.update(active_bytes=0, oldest_pending_age_seconds=None)
    receipts = "SELECT reason,count(*) FROM deliveries WHERE completed_at IS NOT NULL GROUP BY reason"
    # Grouping by status can put the entire BLOB into SQLite's sort records.
    usage = """SELECT count(*),coalesce(sum(length(body)),0),min(enqueued_at)
               FROM deliveries WHERE completed_at IS NULL AND status=?"""
    try:
        with _open_db(directory, create=False, read_only=True) as (db, fd):
            db.execute("BEGIN")
            out["receipts"] = dict(db.execute(receipts))
            active = 0
            for state in ("pending", "blocked"):
                n, size, oldest = db.execute(usage, (state,)).fetchone()
                active += size
                out[state], out[state + "_bytes"] = n, size
                if state == "pending" and oldest is not None:
                    out["oldest_pending_age_seconds"] = max(0.0, time.time() - oldest)
            out["active_bytes"] = active
            out["worker_running"] = _worker_running(fd)
    except FileNotFoundError:
        pass
    except sqlite3.Error as exc:
        raise DeliveryError(_failure(exc)) from None
    return out


_COUNTS = dict(attempted=0, acknowledged=0, skipped=0, declined=0, pending=0, blocked=0)
_EMPTY: _Summary = dict(_COUNTS, worker_busy=False, format_version=FORMAT_VERSION)


def _persist(db: DB, result: Disposition, start: float, attempts: int) -> bool:
    # Only the state change can be retried. A writer may have expired the row during HTTP.
    with _tx(db):
        now = time.time()
        if result.reason == "events_rejected":
            # Format 2 receipts can't name this reason. A new format would strand
            # queued payloads, so the log alone tells the two causes apart.
            result = replace(result, reason="invalid_record")
        if result.status not in ("pending", "blocked"):
            return _record_receipt(db, result, now, start)
        scale = min(MAX_BACKOFF_SECONDS, 2 ** min(attempts + 1, 6))
        due = now + scale * (1000 + secrets.randbelow(1001)) / 2000
        sql = """UPDATE deliveries SET status=?,reason=?,attempts=attempts+1,next_attempt=?
               WHERE delivery_id=? AND enqueued_at=? AND completed_at IS NULL"""
        values = result.status, result.reason, due, result.delivery_id, start
        return db.execute(sql, values).rowcount == 1


def _batch(db: DB, env: Env, blocked: set[str], stop: threading.Event) -> _Summary:
    counts = _COUNTS.copy()
    due = """SELECT delivery_id,status FROM deliveries
           WHERE completed_at IS NULL AND (status='blocked' OR next_attempt<=?)
           ORDER BY coalesce(nullif(next_attempt,0),enqueued_at),enqueued_at,delivery_id"""
    fetch = """SELECT channel,destination,body,sha256,captured_at,attempts,enqueued_at
             FROM deliveries WHERE delivery_id=? AND completed_at IS NULL"""
    with _tx(db):
        now = time.time()
        deleted = _expire_overdue(db, now)
        _prune(db, now)
        candidates = [
            did
            for did, state in db.execute(due, (now,))
            if state == "pending" or did in blocked
        ]
    for did in candidates:
        if counts["attempted"] >= MAX_BATCH_ATTEMPTS or stop.is_set():
            break
        blocked.discard(did)
        if not (row := db.execute(fetch, (did,)).fetchone()):
            continue
        channel, dest, body, digest, stamp, attempts, start = row
        if time.time() - start >= REPLAY_WINDOW_SECONDS:
            with _tx(db):
                deleted |= _expire_overdue(db, time.time(), did)
            continue
        try:
            _require(channel in _PATHS, "unsupported_channel")
            _require(
                isinstance(stamp, str) and hashlib.sha256(body).hexdigest() == digest
            )
            req = DeliveryRequest(channel, dest, body, stamp, did)
            result, sent = _attempt(req, env)
            counts["attempted"] += sent
        except DeliveryError as exc:
            if exc.reason == "unsupported_channel":
                result = Disposition(did, "blocked", exc.reason).report()
            else:
                result = Disposition(did, "declined", "invalid_record").report()

        if _retry(partial(_persist, db, result, start, attempts)):
            deleted |= result.status not in ("pending", "blocked")
            if result.status in counts:
                counts[result.status] += 1
    summary: _Summary = {**_EMPTY, **counts}
    if deleted:
        with _tx(db):
            _prune(db, time.time())
        summary.update(_scrub(db))
    return summary


def replay(
    directory: Directory, *, env: Env | None = None, retry_blocked: bool = False
) -> _Summary:
    return watch(directory, env=env, retry_blocked=retry_blocked, once=True)


def watch(
    directory: Directory,
    *,
    env: Env | None = None,
    stop_event: threading.Event | None = None,
    retry_blocked: bool = False,
    once: bool = False,
) -> _Summary:
    stop = stop_event or threading.Event()
    result = _EMPTY.copy()
    if stop.is_set():
        return result
    source = os.environ if env is None else env
    try:
        with _open_db(directory, create=not once) as (db, fd):
            if not _retry(partial(_claim_worker, fd), 1):
                return dict(result, worker_busy=True)
            query = "SELECT delivery_id FROM deliveries WHERE status='blocked'"
            # A deliberate retry only covers the initial blocked backlog.
            blocked = {did for (did,) in db.execute(query)} if retry_blocked else set()
            if once:
                return _batch(db, source, blocked, stop)
            while not stop.is_set():
                try:
                    result = _batch(db, source, blocked, stop)
                except _ERRORS as exc:
                    result = _worker_error(exc)
                stop.wait(1)
    except _EmptyBuffer:
        return result
    except _ERRORS as exc:
        if once:
            raise
        return _worker_error(exc)
    return result


def _worker_error(exc: Exception) -> _Summary:
    reason = _failure(exc)
    logger.warning("delivery_worker reason=%s", reason)
    return dict(_EMPTY, error=reason)


type Operation = (
    tuple[Literal["enqueue"], bool]
    | tuple[Literal["status"]]
    | tuple[Literal["replay"], bool, bool]
)


def run(
    directory: str | None,
    operation: Operation,
    *,
    notify: Callable[[Mapping[str, object]], None] | None = None,
) -> int:
    default = os.getenv("SEDIMENT_DELIVERY_DIR", "")
    path = (default if directory is None else directory).strip()

    fallback = operation == ("enqueue", True)
    output: dict[str, object] | _Summary | _Status
    try:
        _require(path or fallback, "buffer_disabled")
        if operation[0] == "enqueue":
            data = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
            _require(len(data) <= MAX_STDIN_BYTES, "entry_too_large")
            req = request_from_dict(strict_json(data))
            env = dict(os.environ, SEDIMENT_DELIVERY_DIR=path)
            result = deliver(req, env=env) if fallback else enqueue(req, path)
            output = result.as_dict()
        elif operation[0] == "status":
            output = status(path)
        elif operation[1]:
            stop = threading.Event()
            with ExitStack() as stack:
                for sig in (signal.SIGINT, signal.SIGTERM):
                    prior = signal.signal(sig, lambda *_: stop.set())
                    stack.callback(signal.signal, sig, prior)
                output = watch(path, stop_event=stop, retry_blocked=operation[2])
        else:
            output = replay(path, retry_blocked=operation[2])
    except _ERRORS as exc:
        result = Disposition(str(uuid.uuid4()), "declined", _failure(exc))
        output = result.report().as_dict()
    print(json.dumps(output, sort_keys=True), flush=True)
    if notify is not None:
        notify(output)
    failed = output.get("status") in ("blocked", "pending", "declined")
    return int("error" in output or failed)


def build_parser(*, prog: str | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser
    put = add("enqueue", help="durably enqueue a JSON request from stdin")
    show = add("status", help="inspect the private buffer and worker")
    drain = add("replay", help="retry a bounded batch of due payloads")
    for command in put, show, drain:
        command.add_argument(
            "--directory", help="private buffer (default: SEDIMENT_DELIVERY_DIR)"
        )
    put.add_argument(
        "--fallback-direct",
        action="store_true",
        help="try direct delivery if storage fails or is disabled",
    )
    drain.add_argument("--watch", action="store_true", help="replay until stopped")
    drain.add_argument(
        "--retry-blocked",
        action="store_true",
        help="retry blocked payloads once after stopping the worker",
    )
    return parser


def main(argv: list[str] | None = None, *, prog: str | None = None) -> int:
    args = build_parser(prog=prog).parse_args(argv)
    if args.command == "enqueue":
        return run(args.directory, ("enqueue", args.fallback_direct))
    if args.command == "replay":
        return run(args.directory, ("replay", args.watch, args.retry_blocked))
    return run(args.directory, ("status",))


if __name__ == "__main__":
    sys.exit(main())
