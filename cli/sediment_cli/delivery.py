# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bounded, opt-in SQLite WAL transport of immutable prepared HTTP bodies (ADR 0017).

Python 3.12 stdlib-only so a standalone copy is also a supported gateway/fleet
implementation. Transport receipts do not establish Fact counts.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import errno
import hashlib
import http.client
import ipaddress
import json
import logging
import os
import secrets
import signal
import socket
import sqlite3
import ssl
import stat
import sys
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import FrameType
from typing import Literal, assert_never, cast

FORMAT_VERSION = 2
DB_FILENAME = "delivery.sqlite3"
MAX_ACTIVE_BYTES = 256 * 1024 * 1024
MAX_ACTIVE_ENTRIES = 2048
MAX_ENTRY_BYTES = 8 * 1024 * 1024
MAX_STDIN_BYTES = ((MAX_ENTRY_BYTES + 2) // 3) * 4 + 16384
REPLAY_WINDOW_SECONDS = 24 * 60 * 60
RECEIPT_RETENTION_SECONDS = 7 * 24 * 60 * 60
MAX_RECEIPTS = 2048
MAX_BATCH_ATTEMPTS = 32
HTTP_TIMEOUT_SECONDS = 5
MAX_BACKOFF_SECONDS = 60
MAX_RESPONSE_BYTES = 65536
BUSY_TIMEOUT_MS = 2000
_UUID_GLOB = (
    "[0-9a-fA-F]" * 8
    + "-"
    + "[0-9a-fA-F]" * 4
    + "-"
    + "[0-9a-fA-F]" * 4
    + "-"
    + "[0-9a-fA-F]" * 4
    + "-"
    + "[0-9a-fA-F]" * 12
)

Channel = Literal["gateway", "events"]
DispositionStatus = Literal[
    "queued", "pending", "blocked", "acknowledged", "skipped", "declined"
]
_Sig = Callable[[int, FrameType | None], object] | int | signal.Handlers | None
_Summary = dict[str, int | bool | str]
_Status = dict[str, int | float | bool | dict[str, int] | None]

_SCHEMA = (
    f"""CREATE TABLE IF NOT EXISTS deliveries (
        delivery_id TEXT PRIMARY KEY CHECK (
            length(delivery_id) = 36
            AND delivery_id GLOB '{_UUID_GLOB}'
        ),
        channel TEXT CHECK (channel IS NULL OR channel IN ('gateway', 'events')),
        destination TEXT,
        body BLOB,
        sha256 TEXT,
        captured_at TEXT,
        enqueued_at REAL CHECK (enqueued_at IS NULL OR enqueued_at >= 0),
        status TEXT NOT NULL CHECK (
            status IN ('pending', 'blocked', 'acknowledged', 'skipped', 'declined')
        ),
        attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
        next_attempt REAL NOT NULL DEFAULT 0 CHECK (next_attempt >= 0),
        reason TEXT NOT NULL,
        fact_id TEXT,
        stored INTEGER CHECK (stored IS NULL OR stored IN (0, 1)),
        completed_at REAL CHECK (completed_at IS NULL OR completed_at >= 0),
        CHECK (
            (completed_at IS NULL AND status IN ('pending', 'blocked')
             AND channel IS NOT NULL AND body IS NOT NULL AND sha256 IS NOT NULL
             AND enqueued_at IS NOT NULL AND fact_id IS NULL AND stored IS NULL)
            OR (completed_at IS NOT NULL AND body IS NULL AND sha256 IS NULL AND (
                (status = 'acknowledged' AND reason = 'gateway_stored'
                 AND stored = 1 AND length(fact_id) BETWEEN 1 AND 1024)
                OR (status = 'acknowledged' AND reason = 'gateway_duplicate'
                    AND stored = 0 AND length(fact_id) BETWEEN 1 AND 1024)
                OR (fact_id IS NULL AND stored IS NULL AND (
                    (status = 'acknowledged' AND reason = 'events_delivered')
                    OR (status = 'skipped' AND reason = 'no_session')
                    OR (status = 'declined'
                        AND reason IN ('buffer_full', 'expired', 'invalid_record'))
                ))
            ))
        )
    ) STRICT""",
    "CREATE INDEX IF NOT EXISTS idx_deliveries_due "
    "ON deliveries (completed_at, next_attempt, enqueued_at, delivery_id)",
)
logger = logging.getLogger("sediment.delivery")
# A timed-out OS resolver may finish later; only one resolver can remain alive.
_DNS_LOCK = threading.Lock()


class DeliveryError(ValueError):
    """A closed, content-free transport failure."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Disposition:
    delivery_id: str
    status: DispositionStatus
    reason: str
    fact_id: str | None = None
    stored: bool | None = None
    fallback_reason: str | None = None

    def as_dict(self) -> dict[str, str | int | bool | None]:
        out: dict[str, str | int | bool | None] = {
            "format_version": FORMAT_VERSION,
            "delivery_id": self.delivery_id,
            "status": self.status,
            "reason": self.reason,
        }
        if self.fact_id is not None:
            out.update(fact_id=self.fact_id, stored=self.stored)
        if self.fallback_reason is not None:
            out["fallback_reason"] = self.fallback_reason
        return out


@dataclass(frozen=True)
class DeliveryRequest:
    channel: Channel
    destination: str
    body: bytes
    captured_at: str
    delivery_id: str

    def as_dict(self) -> dict[str, str]:
        return {
            "channel": self.channel,
            "destination": self.destination,
            "body_base64": base64.b64encode(self.body).decode("ascii"),
            "captured_at": self.captured_at,
            "delivery_id": self.delivery_id,
        }


def _uuid(val: object) -> str:
    try:
        if not isinstance(val, str):
            raise ValueError
        return str(uuid.UUID(val))
    except ValueError:
        raise DeliveryError("invalid_request") from None


def _instant(val: object) -> str:
    try:
        if not isinstance(val, str):
            raise ValueError
        dt = datetime.fromisoformat(val)
        if dt.tzinfo is None or dt.utcoffset() is None:
            raise ValueError
        return dt.astimezone(UTC).isoformat()
    except (ValueError, OverflowError):
        raise DeliveryError("invalid_request") from None


def _valid_server_host(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        candidate = host[:-1] if host.endswith(".") else host
        try:
            candidate = candidate.encode("idna").decode("ascii")
        except UnicodeError:
            return False
        if "." in candidate and all(
            character.isdigit() or character == "." for character in candidate
        ):
            return False
        labels = candidate.split(".")
        return (
            bool(candidate)
            and len(candidate) <= 253
            and all(
                label
                and len(label) <= 63
                and label[0].isalnum()
                and label[-1].isalnum()
                and all(character.isalnum() or character == "-" for character in label)
                for label in labels
            )
        )
    return True


def is_loopback_host(host: str) -> bool:
    """Whether *host* is localhost or a literal loopback IP address."""
    if host.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback and (
        isinstance(address, ipaddress.IPv4Address)
        or address == ipaddress.IPv6Address("::1")
    )


def _server_parts(value: str, *, gateway: bool = False) -> urllib.parse.SplitResult:
    parsed = urllib.parse.urlsplit(value)
    host = parsed.hostname
    if (
        parsed.scheme not in {"http", "https"}
        or not host
        or not _valid_server_host(host)
        or parsed.username is not None
        or parsed.password is not None
        or any(ch in value for ch in "?#\\")
        or parsed.netloc.endswith(":")
        or parsed.port == 0
        or (not gateway and parsed.scheme == "http" and not is_loopback_host(host))
    ):
        raise ValueError
    return parsed


def normalized_server_url(url: str) -> str | None:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return None
    value = url.strip()
    try:
        parsed = _server_parts(value)
    except ValueError:
        return None
    return value.rstrip("/") if parsed.path in {"", "/"} else None


def _destination(channel: object, value: object) -> str:
    if (
        not isinstance(channel, str)
        or channel not in {"gateway", "events"}
        or not isinstance(value, str)
        or len(value) > 2048
    ):
        raise DeliveryError("invalid_request")
    value = value.strip().rstrip("/")
    if not value or any(ord(c) < 33 or ord(c) == 127 for c in value):
        raise DeliveryError("invalid_request")
    try:
        p = _server_parts(value, gateway=channel == "gateway")
        host, port = p.hostname or "", p.port
        path = "/ingest/gateway" if channel == "gateway" else "/v1/events"
        if p.path not in {"", path} and not (
            channel == "events" and p.path == "/v1/logs"
        ):
            raise ValueError
        host.encode("ascii")
        auth = f"[{host}]" if ":" in host else host
        if port is not None:
            auth = f"{auth}:{port}"
        return urllib.parse.urlunsplit((p.scheme, auth, path, "", ""))
    except (ValueError, UnicodeError):
        raise DeliveryError("invalid_request") from None


def prepare_request(
    channel: str,
    destination: str,
    body: bytes,
    *,
    captured_at: str | None = None,
    delivery_id: str | None = None,
) -> DeliveryRequest:
    if not isinstance(body, bytes):
        raise DeliveryError("invalid_request")
    if len(body) > MAX_ENTRY_BYTES:
        raise DeliveryError("entry_too_large")
    ts = datetime.now(UTC).isoformat() if captured_at is None else captured_at
    did = str(uuid.uuid4()) if delivery_id is None else _uuid(delivery_id)
    endpoint = _destination(channel, destination)
    return DeliveryRequest(cast(Channel, channel), endpoint, body, _instant(ts), did)


def _validated(req: DeliveryRequest) -> DeliveryRequest:
    if not isinstance(req, DeliveryRequest):
        raise DeliveryError("invalid_request")
    return prepare_request(
        req.channel,
        req.destination,
        req.body,
        captured_at=req.captured_at,
        delivery_id=req.delivery_id,
    )


def _report(disp: Disposition) -> Disposition:
    logger.warning(
        "delivery_disposition delivery_id=%s status=%s reason=%s",
        disp.delivery_id,
        disp.status,
        disp.reason,
    )
    return disp


def _json(data: bytes | str) -> object:
    def no_dupes(pairs: list[tuple[str, object]]) -> dict[str, object]:
        out = dict(pairs)
        if len(out) != len(pairs):
            raise ValueError
        return out

    def reject(_v: str) -> object:
        raise ValueError

    try:
        return json.loads(data, object_pairs_hook=no_dupes, parse_constant=reject)
    except RecursionError:
        raise ValueError from None


def resource_user_id() -> str | None:
    for part in os.environ.get("OTEL_RESOURCE_ATTRIBUTES", "").split(","):
        key, sep, value = part.partition("=")
        if sep and key.strip() == "user.id" and value.strip():
            return value.strip()
    return None


def configured_destination(channel: str, env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    key = "SEDIMENT_INGEST_URL" if channel == "gateway" else "SEDIMENT_OTLP_ENDPOINT"
    val = env.get(key)
    if not val:
        raise DeliveryError("configuration_missing")
    try:
        dest = _destination(channel, val)
        p = urllib.parse.urlsplit(dest)
        host = p.hostname or ""
        if channel == "gateway" and p.scheme == "http" and not is_loopback_host(host):
            origin = env.get("SEDIMENT_GATEWAY_LOCAL_HTTP_ORIGIN", "")
            if any(ord(c) < 33 or ord(c) == 127 for c in origin):
                raise DeliveryError("configuration_invalid")
            ok = urllib.parse.urlsplit(_destination("gateway", origin))
            same = (p.scheme, host, p.port) == (ok.scheme, ok.hostname, ok.port)
            if (
                urllib.parse.urlsplit(origin).path not in {"", "/"}
                or ok.scheme != "http"
                or not same
            ):
                raise DeliveryError("configuration_invalid")
        return dest
    except DeliveryError:
        raise DeliveryError("configuration_invalid") from None


def _credential(channel: str, env: Mapping[str, str]) -> str:
    key = (
        "SEDIMENT_API_BEARER_TOKEN" if channel == "gateway" else "SEDIMENT_INGEST_TOKEN"
    )
    tok = env.get(key, "")
    if not tok and channel == "events":
        for field in env.get("OTEL_EXPORTER_OTLP_HEADERS", "").split(","):
            k, sep, v = field.partition("=")
            if sep and k.strip().lower() == "authorization":
                v = urllib.parse.unquote(v).strip()
                if v.lower().startswith("bearer "):
                    tok = v[7:]
                    break
    if not tok:
        raise DeliveryError("credentials_missing")
    if not isinstance(tok, str) or any(ord(c) < 32 or ord(c) > 126 for c in tok):
        raise DeliveryError("credentials_invalid")
    return tok


def _configuration(req: DeliveryRequest, env: Mapping[str, str]) -> str:
    if configured_destination(req.channel, env) != req.destination:
        raise DeliveryError("destination_changed")
    return _credential(req.channel, env)


def _events_skip_total(value: object) -> int | None:
    """Nonnegative skip count from an events receipt, or None when malformed."""
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, dict) and all(
        isinstance(key, str) and type(count) is int and count >= 0
        for key, count in value.items()
    ):
        return sum(value.values())
    return None


def _acknowledgment(req: DeliveryRequest, body: bytes) -> Disposition:
    invalid = Disposition(req.delivery_id, "pending", "invalid_acknowledgment")
    try:
        res = _json(body)
    except (ValueError, UnicodeError):
        return invalid
    if not isinstance(res, dict):
        return invalid
    if req.channel == "events":
        skipped = _events_skip_total(res.get("skipped"))
        if (
            set(res) == {"stored", "duplicates", "skipped"}
            and type(res["stored"]) is int
            and res["stored"] >= 0
            and type(res["duplicates"]) is int
            and res["duplicates"] >= 0
            and skipped is not None
        ):
            if res["stored"] == 0 and res["duplicates"] == 0 and skipped > 0:
                return Disposition(req.delivery_id, "pending", "events_skipped")
            return Disposition(req.delivery_id, "acknowledged", "events_delivered")
        return invalid
    if set(res) == {"fact_id", "stored"}:
        fid, stored = res["fact_id"], res["stored"]
        valid_fid = (
            isinstance(fid, str)
            and 0 < len(fid) <= 1024
            and fid.strip() == fid
            and not any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in fid)
        )
        if valid_fid and type(stored) is bool and isinstance(fid, str):
            rsn = "gateway_stored" if stored else "gateway_duplicate"
            return Disposition(req.delivery_id, "acknowledged", rsn, fid, stored)
    if (
        set(res) == {"skipped", "reason"}
        and res["skipped"] is True
        and res["reason"] == "no_session"
    ):
        return Disposition(req.delivery_id, "skipped", "no_session")
    return invalid


def _left(deadline: float) -> float:
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise TimeoutError
    return rem


def _connect(host: str, port: int, *, secure: bool, deadline: float) -> socket.socket:
    # socket's timeout excludes DNS. Bound wait and live OS resolvers.
    if not _DNS_LOCK.acquire(timeout=_left(deadline)):
        raise TimeoutError
    done = threading.Event()
    addrs: list[tuple[int, int, int, str, tuple[object, ...]]] = []
    errs: list[OSError] = []

    def resolve() -> None:
        try:
            addrs.extend(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except OSError as exc:
            errs.append(exc)
        finally:
            _DNS_LOCK.release()
            done.set()

    try:
        threading.Thread(target=resolve, daemon=True).start()
    except RuntimeError:
        _DNS_LOCK.release()
        raise OSError from None
    if not done.wait(_left(deadline)):
        raise TimeoutError
    if errs:
        raise errs[0]
    for family, kind, proto, _, addr in addrs:
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(_left(deadline))
            sock.connect(addr)
            if secure:
                ctx = ssl.create_default_context()
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                sock.settimeout(_left(deadline))
                sock = ctx.wrap_socket(sock, server_hostname=host)
            return sock
        except OSError:
            sock.close()
    raise OSError


def send_once(
    request: DeliveryRequest, *, env: Mapping[str, str] | None = None
) -> Disposition:
    """One bounded HTTP attempt; no redirects, retries, or stored credentials."""
    env = os.environ if env is None else env
    did = str(uuid.uuid4())
    try:
        request = _validated(request)
        did, token = request.delivery_id, _configuration(request, env)
    except DeliveryError as exc:
        return _report(Disposition(did, "blocked", exc.reason))

    return _send_prepared(request, token)


def _send_prepared(request: DeliveryRequest, token: str) -> Disposition:
    did = request.delivery_id
    p = urllib.parse.urlsplit(request.destination)
    host, secure = p.hostname or "", p.scheme == "https"
    cls = http.client.HTTPSConnection if secure else http.client.HTTPConnection
    conn = cls(host, p.port, timeout=HTTP_TIMEOUT_SECONDS)
    timer: threading.Timer | None = None
    try:
        deadline = time.monotonic() + HTTP_TIMEOUT_SECONDS
        port = p.port or (443 if secure else 80)
        transport = _connect(host, port, secure=secure, deadline=deadline)
        conn.sock = transport

        def interrupt() -> None:
            with suppress(OSError):
                transport.shutdown(socket.SHUT_RDWR)

        # An inactivity timeout alone permits an endless slow response/header.
        timer = threading.Timer(_left(deadline), interrupt)
        timer.daemon = True
        timer.start()
        hdrs = {
            "Content-Type": "application/json",
            "User-Agent": "sediment-delivery/1",
            "Authorization": f"Bearer {token}",
        }
        conn.request("POST", p.path, body=request.body, headers=hdrs)
        resp = conn.getresponse()
        code = resp.status
        if code in {408, 429} or 500 <= code <= 599:
            result = Disposition(did, "pending", "retryable_http")
        elif code in {401, 403}:
            result = Disposition(did, "blocked", "authentication_rejected")
        elif 300 <= code <= 499:
            rsn = "redirect_rejected" if code < 400 else "client_rejected"
            result = Disposition(did, "blocked", rsn)
        elif code != 200:
            result = Disposition(did, "pending", "invalid_acknowledgment")
        else:
            body = bytearray()
            while len(body) <= MAX_RESPONSE_BYTES:
                if conn.sock is not None:
                    conn.sock.settimeout(_left(deadline))
                part = resp.read1(min(8192, MAX_RESPONSE_BYTES + 1 - len(body)))
                if not part:
                    break
                body.extend(part)
            _left(deadline)
            if resp.length not in {None, 0} and len(body) <= MAX_RESPONSE_BYTES:
                raise http.client.IncompleteRead(bytes(body))
            result = (
                _acknowledgment(request, bytes(body))
                if len(body) <= MAX_RESPONSE_BYTES
                else Disposition(did, "pending", "invalid_acknowledgment")
            )
    except (OSError, http.client.HTTPException, ValueError):
        result = Disposition(did, "pending", "transport_failure")
    finally:
        if timer is not None:
            timer.cancel()
        conn.close()
    return _report(result)


def _check_stat(info: os.stat_result, *, directory: bool = False) -> None:
    ok = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    # Reject hard links (st_nlink > 1); tolerate st_nlink == 0 during concurrent WAL unlink.
    if (
        not ok
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)
        or (not directory and info.st_nlink > 1)
    ):
        raise DeliveryError("unsafe_storage")


def _open_private_dir(path: str | Path, *, create: bool) -> tuple[int, Path]:
    target = Path(path)
    parts = list(target.parts[1:])
    if not target.is_absolute() or ".." in parts:
        raise DeliveryError("unsafe_storage")
    # macOS exposes root-owned /tmp and /var aliases; all other links fail closed.
    if sys.platform == "darwin" and parts and parts[0] in {"tmp", "var"}:
        alias = Path("/") / parts[0]
        info = alias.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            and info.st_uid == 0
            and os.readlink(alias) == f"private/{parts[0]}"
        ):
            parts.insert(0, "private")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    dir_fd = os.open("/", flags)
    try:
        for i, part in enumerate(parts):
            try:
                child = os.open(part, flags, dir_fd=dir_fd)
            except FileNotFoundError:
                if not create:
                    raise
                with suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=dir_fd)
                    os.fsync(dir_fd)
                child = os.open(part, flags, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = child
            info = os.fstat(dir_fd)
            sticky = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
            if i != len(parts) - 1 and (
                info.st_uid not in {0, os.getuid()}
                or (bool(stat.S_IMODE(info.st_mode) & 0o022) and not sticky)
            ):
                raise DeliveryError("unsafe_storage")
        _check_stat(os.fstat(dir_fd), directory=True)
        for name in os.listdir(dir_fd):
            with suppress(FileNotFoundError):
                _check_stat(os.stat(name, dir_fd=dir_fd, follow_symlinks=False))
        return dir_fd, Path("/", *parts)
    except Exception:
        os.close(dir_fd)
        raise


def _failure(exc: Exception) -> str:
    if isinstance(exc, DeliveryError):
        return exc.reason
    if isinstance(exc, sqlite3.OperationalError):
        msg = str(exc).lower()
        return (
            "storage_busy"
            if "locked" in msg or "busy" in msg
            else "storage_unavailable"
        )
    if isinstance(exc, OSError) and exc.errno in {errno.ELOOP, errno.ENOTDIR}:
        return "unsafe_storage"
    return "storage_unavailable"


@contextmanager
def _tx(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        if conn.in_transaction:
            conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _retry_busy[T](operation: Callable[[], T], *, windows: int = 1) -> T:
    deadline = time.monotonic() + windows * BUSY_TIMEOUT_MS / 1000
    while True:
        try:
            return operation()
        except (sqlite3.OperationalError, DeliveryError) as exc:
            if _failure(exc) != "storage_busy" or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def _buffer_version(conn: sqlite3.Connection) -> int:
    # Read both in one snapshot so a concurrent first publisher cannot appear
    # to have installed a table without its format version.
    version, schema = conn.execute(
        "SELECT user_version, (SELECT sql FROM sqlite_master WHERE type='table' AND name='deliveries') "
        "FROM pragma_user_version"
    ).fetchone()
    if version == 0 and schema is None:
        return 0
    if (
        version != FORMAT_VERSION
        or not schema
        or _UUID_GLOB not in schema
        or "'events'" not in schema
    ):
        raise DeliveryError("invalid_record")
    return version


@contextmanager
def _open_db(
    directory: str | Path, *, create: bool, read_only: bool = False
) -> Iterator[tuple[sqlite3.Connection | None, int]]:
    dir_fd, canonical = _open_private_dir(directory, create=create)
    try:
        if create:
            with suppress(FileExistsError):
                fl = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                os.close(os.open(DB_FILENAME, fl, 0o600, dir_fd=dir_fd))
                os.fsync(dir_fd)
        try:
            _check_stat(os.stat(DB_FILENAME, dir_fd=dir_fd, follow_symlinks=False))
        except FileNotFoundError:
            if create:
                raise
            yield None, dir_fd
            return
        store = canonical / DB_FILENAME
        target = (
            f"file:{urllib.parse.quote(str(store))}?mode=ro"
            if read_only
            else str(store)
        )
        timeout = BUSY_TIMEOUT_MS / 1000
        with closing(
            sqlite3.connect(
                target, uri=read_only, timeout=timeout, isolation_level=None
            )
        ) as conn:
            current = _buffer_version(conn)
            if read_only:
                conn.execute("PRAGMA query_only=ON")
                yield conn if current else None, dir_fd
                return

            def enable_wal() -> None:
                mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()
                if not mode or mode[0] != "wal":
                    raise DeliveryError("storage_busy")

            _retry_busy(enable_wal)
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA secure_delete=ON")
            if current == 0:
                with _tx(conn):
                    if _buffer_version(conn) == 0:
                        for statement in _SCHEMA:
                            conn.execute(statement)
                        conn.execute(f"PRAGMA user_version = {FORMAT_VERSION}")
            yield conn, dir_fd
    finally:
        os.close(dir_fd)


def _checkpoint(conn: sqlite3.Connection) -> None:
    def truncate() -> None:
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if not row or row[0]:
            raise DeliveryError("storage_busy")

    conn.execute("PRAGMA busy_timeout=0")
    try:
        _retry_busy(truncate)
    except (sqlite3.OperationalError, DeliveryError) as exc:
        if _failure(exc) != "storage_busy":
            raise
        logger.warning("delivery_checkpoint reason=storage_busy")
    finally:
        conn.execute(f"PRAGMA busy_timeout={int(BUSY_TIMEOUT_MS)}")


def _record_receipt(
    conn: sqlite3.Connection,
    disp: Disposition,
    now: float,
    enqueued_at: float | None = None,
) -> bool:
    stored = None if disp.stored is None else int(disp.stored)
    values = (disp.status, disp.reason, disp.fact_id, stored, now, disp.delivery_id)
    if enqueued_at is None:
        conn.execute(
            "INSERT INTO deliveries (status, reason, fact_id, stored, completed_at, delivery_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            values,
        )
        return True
    # Enqueue maintenance can expire and prune the row while HTTP is in flight.
    return (
        conn.execute(
            "UPDATE deliveries SET status=?, reason=?, fact_id=?, stored=?, completed_at=?, "
            "body=NULL, sha256=NULL WHERE delivery_id=? AND enqueued_at=? AND completed_at IS NULL",
            (*values, enqueued_at),
        ).rowcount
        == 1
    )


def _insert_entry(conn: sqlite3.Connection, req: DeliveryRequest, now: float) -> None:
    sql = (
        "INSERT INTO deliveries (delivery_id, channel, destination, body, sha256, "
        "captured_at, enqueued_at, status, attempts, next_attempt, reason) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, 0, 'buffered')"
    )
    digest = hashlib.sha256(req.body).hexdigest()
    conn.execute(
        sql,
        (
            req.delivery_id,
            req.channel,
            req.destination,
            req.body,
            digest,
            req.captured_at,
            now,
        ),
    )


def _prune_receipts(conn: sqlite3.Connection, now: float) -> None:
    sql = (
        "DELETE FROM deliveries WHERE completed_at IS NOT NULL AND ("
        "? - completed_at >= ? OR delivery_id IN ("
        "SELECT delivery_id FROM deliveries WHERE completed_at IS NOT NULL "
        "ORDER BY completed_at DESC, delivery_id DESC LIMIT -1 OFFSET ?))"
    )
    conn.execute(sql, (now, RECEIPT_RETENTION_SECONDS, MAX_RECEIPTS))


def _expire_overdue(
    conn: sqlite3.Connection, now: float, delivery_id: str | None = None
) -> bool:
    rows = conn.execute(
        "UPDATE deliveries SET status='declined', reason='expired', fact_id=NULL, "
        "stored=NULL, completed_at=?, body=NULL, sha256=NULL "
        "WHERE completed_at IS NULL AND ? - enqueued_at >= ? "
        "AND (? IS NULL OR delivery_id = ?) RETURNING delivery_id",
        (now, now, REPLAY_WINDOW_SECONDS, delivery_id, delivery_id),
    ).fetchall()
    for (did,) in rows:
        _report(Disposition(str(did), "declined", "expired"))
    return bool(rows)


def _maintenance(conn: sqlite3.Connection, now: float) -> bool:
    expired = _expire_overdue(conn, now)
    _prune_receipts(conn, now)
    return expired


_worker_owner = False


@contextmanager
def _worker_lock(dir_fd: int) -> Iterator[None]:
    import fcntl

    global _worker_owner
    try:
        fcntl.flock(dir_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise DeliveryError("worker_busy") from None
    _worker_owner = True
    try:
        yield
    finally:
        _worker_owner = False
        fcntl.flock(dir_fd, fcntl.LOCK_UN)


def _worker_running(dir_fd: int) -> bool:
    # BSD flock is per process. Unlocking a second descriptor in this process
    # would drop the worker lock status() is trying to observe.
    if _worker_owner:
        return True
    import fcntl

    try:
        fcntl.flock(dir_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    fcntl.flock(dir_fd, fcntl.LOCK_UN)
    return False


def _enqueue_tx(
    conn: sqlite3.Connection, req: DeliveryRequest, now: float
) -> Disposition:
    did = req.delivery_id
    existing = conn.execute(
        "SELECT completed_at IS NULL AND channel IS ? AND destination IS ? "
        "AND body IS ? AND captured_at IS ? "
        "FROM deliveries WHERE delivery_id = ?",
        (req.channel, req.destination, req.body, req.captured_at, did),
    ).fetchone()
    if existing is not None:
        return (
            Disposition(did, "queued", "already_buffered")
            if existing[0]
            else Disposition(did, "declined", "identity_conflict")
        )
    cnt, used = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(LENGTH(body)), 0) FROM deliveries WHERE completed_at IS NULL"
    ).fetchone()
    if int(cnt) >= MAX_ACTIVE_ENTRIES or int(used) + len(req.body) > MAX_ACTIVE_BYTES:
        result = Disposition(did, "declined", "buffer_full")
        conn.execute("SAVEPOINT bf")
        try:
            _record_receipt(conn, result, now)
            _prune_receipts(conn, now)
        except (OSError, ValueError, sqlite3.Error) as exc:
            conn.execute("ROLLBACK TO SAVEPOINT bf")
            logger.warning(
                "delivery_receipt_failed delivery_id=%s reason=%s disposition=%s",
                did,
                _failure(exc),
                result.reason,
            )
        conn.execute("RELEASE SAVEPOINT bf")
        return result
    _insert_entry(conn, req, now)
    return Disposition(did, "queued", "buffered")


def enqueue(request: DeliveryRequest, directory: str | Path) -> Disposition:
    """Persist exact bytes in WAL mode before returning queued; never perform HTTP."""
    did = str(uuid.uuid4())
    try:
        request = _validated(request)
        did = request.delivery_id

        def publish() -> Disposition:
            with _open_db(directory, create=True) as (conn, _):
                if conn is None:
                    raise DeliveryError("storage_unavailable")
                with _tx(conn):
                    now = time.time()
                    deleted = _maintenance(conn, now)
                    result = _enqueue_tx(conn, request, now)
                if deleted:
                    # Publication is durable. A later scrub failure cannot undo
                    # it or authorize a duplicate direct delivery.
                    try:
                        _checkpoint(conn)
                    except (OSError, sqlite3.Error, DeliveryError) as exc:
                        logger.warning("delivery_checkpoint reason=%s", _failure(exc))
            return _report(result)

        return _retry_busy(publish, windows=3)
    except (OSError, ValueError, sqlite3.Error) as exc:
        return _report(Disposition(did, "declined", _failure(exc)))


def deliver(
    request: DeliveryRequest, *, env: Mapping[str, str] | None = None
) -> Disposition:
    """Enqueue when enabled; storage faults degrade to one best-effort attempt."""
    env = os.environ if env is None else env
    directory = env.get("SEDIMENT_DELIVERY_DIR", "").strip()
    if not directory:
        logger.warning("delivery_mode best_effort reason=buffer_disabled")
        return send_once(request, env=env)
    result = enqueue(request, directory)
    if result.status != "declined" or result.reason not in {
        "unsafe_storage",
        "storage_unavailable",
        "storage_busy",
    }:
        return result
    logger.warning(
        "delivery_mode delivery_id=%s mode=best_effort reason=%s",
        result.delivery_id,
        result.reason,
    )
    return replace(send_once(request, env=env), fallback_reason=result.reason)


def _summary(**extra: int | bool | str) -> _Summary:
    return {
        "format_version": FORMAT_VERSION,
        "attempted": 0,
        "acknowledged": 0,
        "skipped": 0,
        "pending": 0,
        "blocked": 0,
        "worker_busy": False,
        **extra,
    }


def _store_result(
    conn: sqlite3.Connection, result: Disposition, attempts: int, enqueued_at: float
) -> bool:
    with _tx(conn):
        now = time.time()
        match result.status:
            case "acknowledged" | "skipped" | "declined":
                return _record_receipt(conn, result, now, enqueued_at)
            case "pending" | "blocked":
                nxt = attempts + 1
                ceil = min(MAX_BACKOFF_SECONDS, 2 ** min(nxt, 6))
                delay = ceil / 2 + secrets.randbelow(1001) / 1000 * ceil / 2
                cursor = conn.execute(
                    "UPDATE deliveries SET status=?, attempts=?, next_attempt=?, reason=? "
                    "WHERE delivery_id=? AND enqueued_at=? AND completed_at IS NULL",
                    (
                        result.status,
                        nxt,
                        now + delay,
                        result.reason,
                        result.delivery_id,
                        enqueued_at,
                    ),
                )
                return cursor.rowcount == 1
            case "queued":
                raise DeliveryError("invalid_record")
            case _ as unreachable:
                assert_never(unreachable)


def _blocked_ids(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute(
            "SELECT delivery_id FROM deliveries WHERE status='blocked'"
        )
    }


def _batch(
    conn: sqlite3.Connection,
    env: Mapping[str, str],
    *,
    retry_blocked: set[str],
    stop_event: threading.Event | None = None,
) -> _Summary:
    summary = _summary()
    if conn.execute("SELECT 1 FROM deliveries LIMIT 1").fetchone() is None:
        return summary
    with _tx(conn):
        now = time.time()
        deleted = _maintenance(conn, now)
        due_sql = (
            "SELECT delivery_id, status FROM deliveries WHERE completed_at IS NULL "
            "AND (? OR status = 'pending') AND (status = 'blocked' OR next_attempt <= ?) "
            "ORDER BY CASE WHEN next_attempt > 0 THEN next_attempt ELSE enqueued_at END, "
            "enqueued_at, delivery_id"
        )
        candidates = [
            did
            for did, status in conn.execute(due_sql, (bool(retry_blocked), now))
            if status == "pending" or did in retry_blocked
        ]
    for did in candidates:
        if int(summary["attempted"]) >= MAX_BATCH_ATTEMPTS or (
            stop_event and stop_event.is_set()
        ):
            break
        retry_blocked.discard(did)
        row = conn.execute(
            "SELECT channel, destination, body, sha256, captured_at, attempts, enqueued_at "
            "FROM deliveries WHERE delivery_id = ? AND completed_at IS NULL",
            (did,),
        ).fetchone()
        if row is None:
            continue

        chan, dest, body, digest, cap_at, attempts, enqueued_at = row
        if time.time() - enqueued_at >= REPLAY_WINDOW_SECONDS:
            with _tx(conn):
                deleted |= _expire_overdue(conn, time.time(), did)
            continue
        try:
            if (
                not isinstance(body, bytes)
                or not isinstance(cap_at, str)
                or hashlib.sha256(body).hexdigest() != digest
            ):
                raise DeliveryError("invalid_record")
            req = prepare_request(chan, dest, body, captured_at=cap_at, delivery_id=did)
        except DeliveryError:
            # Preserve unsupported requests from older version-2 buffers until expiry.
            result = _report(
                Disposition(did, "blocked", "unsupported_channel")
                if chan not in {"gateway", "events"}
                else Disposition(did, "declined", "invalid_record")
            )
        else:
            try:
                token = _configuration(req, env)
            except DeliveryError as exc:
                result = _report(Disposition(did, "blocked", exc.reason))
            else:
                result = _send_prepared(req, token)
                summary["attempted"] = int(summary["attempted"]) + 1
        # A contending writer must never cause the retry loop to repeat HTTP.
        persist = partial(_store_result, conn, result, attempts, enqueued_at)
        if _retry_busy(persist, windows=3):
            deleted |= result.status in {"acknowledged", "skipped", "declined"}
            if result.status != "declined":
                summary[result.status] = int(summary[result.status]) + 1
    if deleted:
        with _tx(conn):
            _prune_receipts(conn, time.time())
        _checkpoint(conn)
    return summary


def replay(
    directory: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    retry_blocked: bool = False,
) -> _Summary:
    """Drain up to 32 due entries once each; a failed entry never monopolizes work."""
    env = os.environ if env is None else env
    with _open_db(directory, create=False) as (conn, dir_fd):
        if conn is None:
            return _summary()
        try:
            with _worker_lock(dir_fd):
                return _batch(
                    conn,
                    env,
                    retry_blocked=_blocked_ids(conn) if retry_blocked else set(),
                )
        except DeliveryError as exc:
            if exc.reason != "worker_busy":
                raise
            return _summary(worker_busy=True)


def watch(
    directory: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    stop_event: threading.Event | None = None,
    retry_blocked: bool = False,
) -> _Summary:
    """Own one worker until stopped, finishing at most its in-flight HTTP attempt."""
    env = os.environ if env is None else env
    stopped = threading.Event() if stop_event is None else stop_event
    result = _summary()
    if stopped.is_set():
        return result
    try:
        with _open_db(directory, create=True) as (conn, dir_fd):
            if conn is None:
                raise DeliveryError("storage_unavailable")
            with _worker_lock(dir_fd):
                # A deliberate retry covers the initial backlog across batches,
                # never rows that become blocked again in this worker.
                blocked = _blocked_ids(conn) if retry_blocked else set()
                while not stopped.is_set():
                    try:
                        result = _batch(
                            conn, env, retry_blocked=blocked, stop_event=stopped
                        )
                    except (OSError, ValueError, sqlite3.Error) as exc:
                        logger.warning("delivery_worker reason=%s", _failure(exc))
                        result = _summary(error=_failure(exc))
                    stopped.wait(1)
    except (OSError, ValueError, sqlite3.Error) as exc:
        if isinstance(exc, DeliveryError) and exc.reason == "worker_busy":
            return {**result, "worker_busy": True}
        logger.warning("delivery_worker reason=%s", _failure(exc))
        return {**result, "error": _failure(exc)}
    return result


def _status_snapshot(conn: sqlite3.Connection, dir_fd: int, out: _Status) -> _Status:
    now = time.time()
    agg = (
        "SELECT status, COUNT(*), COALESCE(SUM(LENGTH(body)), 0), MAX(? - enqueued_at) "
        "FROM deliveries WHERE completed_at IS NULL GROUP BY status"
    )
    active_bytes = 0
    for st, cnt, nbytes, max_age in conn.execute(agg, (now,)):
        active_bytes += int(nbytes)
        out[str(st)], out[f"{st}_bytes"] = int(cnt), int(nbytes)
        if st == "pending" and max_age is not None:
            out["oldest_pending_age_seconds"] = max(0.0, float(max_age))
    out["active_bytes"] = active_bytes
    out["receipts"] = dict(
        conn.execute(
            "SELECT reason, COUNT(*) FROM deliveries "
            "WHERE completed_at IS NOT NULL GROUP BY reason ORDER BY reason"
        )
    )
    out["worker_running"] = _worker_running(dir_fd)
    return out


def status(directory: str | Path) -> _Status:
    """Inspect the current format without creating or upgrading storage."""
    out: _Status = {
        "format_version": FORMAT_VERSION,
        "pending": 0,
        "pending_bytes": 0,
        "oldest_pending_age_seconds": None,
        "blocked": 0,
        "blocked_bytes": 0,
        "active_bytes": 0,
        "receipts": {},
        "worker_running": False,
    }
    try:
        with _open_db(directory, create=False, read_only=True) as (conn, dir_fd):
            if conn is None:
                return out
            conn.execute("BEGIN")
            return _status_snapshot(conn, dir_fd, out)
    except FileNotFoundError:
        return out
    except sqlite3.Error as exc:
        raise DeliveryError(_failure(exc)) from None


def build_parser(*, prog: str | None = None) -> argparse.ArgumentParser:
    desc = "Deliver prepared gateway and events requests."
    parser = argparse.ArgumentParser(prog=prog, description=desc)
    sub = parser.add_subparsers(dest="command", required=True)
    for command, help_text in (
        ("enqueue", "durably enqueue a bounded JSON request from stdin"),
        ("status", "inspect private buffer and worker state"),
        ("replay", "replay a bounded batch of due payloads"),
    ):
        child = sub.add_parser(command, help=help_text)
        child.add_argument(
            "--directory",
            default=None,
            help="private buffer (default: SEDIMENT_DELIVERY_DIR)",
        )
        if command == "enqueue":
            child.add_argument(
                "--fallback-direct",
                action="store_true",
                help="allow one best-effort send when buffering is disabled or storage fails",
            )
        if command == "replay":
            child.add_argument(
                "--watch", action="store_true", help="supervise replay until stopped"
            )
            child.add_argument(
                "--retry-blocked",
                action="store_true",
                help="retry blocked payloads once; stop the existing worker first",
            )
    return parser


def request_from_dict(value: object) -> DeliveryRequest:
    allowed = {"channel", "destination", "body_base64", "captured_at", "delivery_id"}
    if (
        not isinstance(value, dict)
        or not {"channel", "destination", "body_base64"} <= set(value)
        or set(value) - allowed
    ):
        raise DeliveryError("invalid_request")
    raw = value["body_base64"]
    if not isinstance(raw, str) or len(raw) > ((MAX_ENTRY_BYTES + 2) // 3) * 4:
        raise DeliveryError("entry_too_large")
    try:
        body = base64.b64decode(raw, validate=True)
    except (ValueError, binascii.Error):
        raise DeliveryError("invalid_request") from None
    chan, dest = value["channel"], value["destination"]
    cap, did = value.get("captured_at"), value.get("delivery_id")
    if not (
        isinstance(chan, str)
        and isinstance(dest, str)
        and (cap is None or isinstance(cap, str))
        and (did is None or isinstance(did, str))
    ):
        raise DeliveryError("invalid_request")
    return prepare_request(chan, dest, body, captured_at=cap, delivery_id=did)


def main(argv: list[str] | None = None, *, prog: str | None = None) -> int:
    return run(build_parser(prog=prog).parse_args(argv))


def run(args: argparse.Namespace) -> int:
    directory = (
        args.directory
        if args.directory is not None
        else os.environ.get("SEDIMENT_DELIVERY_DIR", "")
    ).strip()
    fallback = args.command == "enqueue" and args.fallback_direct
    try:
        if not directory and not fallback:
            raise DeliveryError("buffer_disabled")
        if args.command == "enqueue":
            data = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
            if len(data) > MAX_STDIN_BYTES:
                raise DeliveryError("entry_too_large")
            try:
                request = request_from_dict(_json(data))
            except (ValueError, TypeError, RecursionError) as exc:
                rsn = (
                    exc.reason if isinstance(exc, DeliveryError) else "invalid_request"
                )
                raise DeliveryError(rsn) from None
            result = (
                deliver(request, env={**os.environ, "SEDIMENT_DELIVERY_DIR": directory})
                if fallback
                else enqueue(request, directory)
            )
            print(json.dumps(result.as_dict(), sort_keys=True))
            ok = result.status == "queued" or (
                fallback and result.status in {"acknowledged", "skipped"}
            )
            return 0 if ok else 1
        if args.command == "status":
            print(json.dumps(status(directory), sort_keys=True))
            return 0
        stopped = threading.Event()
        prior: dict[int, _Sig] = {}
        if args.watch:
            for signum in (signal.SIGINT, signal.SIGTERM):
                prior[signum] = signal.signal(signum, lambda *_: stopped.set())
        try:
            summary = (
                watch(directory, stop_event=stopped, retry_blocked=args.retry_blocked)
                if args.watch
                else replay(directory, retry_blocked=args.retry_blocked)
            )
            print(json.dumps(summary, sort_keys=True), flush=True)
            return 1 if "error" in summary else 0
        finally:
            for signum, handler in prior.items():
                signal.signal(signum, handler)
    except (OSError, ValueError, sqlite3.Error) as exc:
        declined = _report(Disposition(str(uuid.uuid4()), "declined", _failure(exc)))
        print(json.dumps(declined.as_dict(), sort_keys=True))
        return 1


if __name__ == "__main__":
    sys.exit(main())
