# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bounded, opt-in SQLite WAL transport of immutable prepared HTTP bodies (ADR 0017).

Python 3.12 stdlib-only so a standalone copy is also a supported gateway/fleet
implementation. Transport receipts never establish OTLP Fact counts.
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
import math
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
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import Literal, assert_never

FORMAT_VERSION = 1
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
_LEASE_SECONDS = 30.0
_LEASE_RENEW_BEFORE = 10.0

Channel = Literal["gateway", "otlp"]
DispositionStatus = Literal[
    "queued", "pending", "blocked", "acknowledged", "skipped", "declined"
]
_SigHandler = Callable[[int, FrameType | None], object] | int | signal.Handlers | None
_SummaryDict = dict[str, int | bool | str]
_StatusDict = dict[str, int | float | bool | dict[str, int] | None]

_FALLBACK_REASONS = frozenset({"unsafe_storage", "storage_unavailable", "storage_busy"})
_DECLINED_REASONS = frozenset({"buffer_full", "expired", "invalid_record"})
_ACTIVE_REASONS = frozenset(
    {
        "buffered",
        "invalid_acknowledgment",
        "transport_failure",
        "retryable_http",
        "authentication_rejected",
        "client_rejected",
        "redirect_rejected",
        "configuration_missing",
        "configuration_invalid",
        "destination_changed",
        "credentials_missing",
        "credentials_invalid",
    }
)
_ROW_SQL = (
    "SELECT delivery_id, channel, destination, body, sha256, captured_at, "
    "enqueued_at, status, attempts, next_attempt, reason, fact_id, stored, "
    "completed_at FROM deliveries"
)
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS deliveries ("
    "delivery_id TEXT PRIMARY KEY, channel TEXT, destination TEXT, body BLOB, "
    "sha256 TEXT, captured_at TEXT, enqueued_at REAL, status TEXT NOT NULL, "
    "attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0, "
    "reason TEXT NOT NULL, fact_id TEXT, stored INTEGER, completed_at REAL)",
    "CREATE INDEX IF NOT EXISTS idx_deliveries_due "
    "ON deliveries (completed_at, next_attempt, enqueued_at, delivery_id)",
    "CREATE TABLE IF NOT EXISTS worker_lease ("
    "singleton INTEGER PRIMARY KEY CHECK (singleton = 1), "
    "owner_id TEXT NOT NULL, pid INTEGER NOT NULL, expires_at REAL NOT NULL)",
)
logger = logging.getLogger("sediment.delivery")
# A timed-out OS resolver may finish later; only one resolver can remain alive.
_DNS_LOCK = threading.Lock()
_ACTIVE_WORKERS: set[str] = set()
_ACTIVE_WORKERS_LOCK = threading.Lock()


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


@dataclass(frozen=True)
class _ActiveRow:
    request: DeliveryRequest
    enqueued_at: float
    status: Literal["pending", "blocked"]
    attempts: int
    next_attempt: float


@dataclass(frozen=True)
class _ReceiptRow:
    delivery_id: str
    reason: str


_StoredRow = _ActiveRow | _ReceiptRow


def _uuid(value: object) -> str:
    try:
        if not isinstance(value, str):
            raise ValueError
        return str(uuid.UUID(value))
    except ValueError:
        raise DeliveryError("invalid_request") from None


def _instant(value: object) -> str:
    try:
        if not isinstance(value, str):
            raise ValueError
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None or dt.utcoffset() is None:
            raise ValueError
        return dt.astimezone(UTC).isoformat()
    except (ValueError, OverflowError):
        raise DeliveryError("invalid_request") from None


def _channel(value: object) -> Channel:
    if value == "gateway":
        return "gateway"
    if value == "otlp":
        return "otlp"
    raise DeliveryError("invalid_request")


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _destination(channel: object, value: object) -> str:
    chan = _channel(channel)
    if not isinstance(value, str) or len(value) > 2048:
        raise DeliveryError("invalid_request")
    value = value.strip().rstrip("/")
    if not value or any(ord(c) < 33 or ord(c) == 127 for c in value):
        raise DeliveryError("invalid_request")
    try:
        parsed = urllib.parse.urlsplit(value)
        host, port = parsed.hostname, parsed.port
        path = "/ingest/gateway" if chan == "gateway" else "/v1/logs"
        if (
            parsed.scheme not in {"http", "https"}
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or any(ch in value for ch in "?#\\")
            or parsed.netloc.endswith(":")
            or port == 0
            or parsed.path not in {"", "/", path}
            or (chan == "otlp" and parsed.scheme == "http" and not _is_loopback(host))
        ):
            raise ValueError
        host.encode("ascii")
        auth = f"[{host}]" if ":" in host else host
        if port is not None:
            auth += f":{port}"
        return urllib.parse.urlunsplit((parsed.scheme, auth, path, "", ""))
    except (ValueError, UnicodeError):
        raise DeliveryError("invalid_request") from None


def _number(value: object) -> bool:
    try:
        return type(value) in {int, float} and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _valid_fact_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value.strip() == value
        and len(value) <= 1024
        and not any(ord(c) < 32 for c in value)
    )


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
    chan = _channel(channel)
    return DeliveryRequest(
        channel=chan,
        destination=_destination(chan, destination),
        body=body,
        captured_at=_instant(
            captured_at if captured_at is not None else datetime.now(UTC).isoformat()
        ),
        delivery_id=_uuid(delivery_id)
        if delivery_id is not None
        else str(uuid.uuid4()),
    )


def _validated(request: object) -> DeliveryRequest:
    if not isinstance(request, DeliveryRequest):
        raise DeliveryError("invalid_request")
    return prepare_request(
        request.channel,
        request.destination,
        request.body,
        captured_at=request.captured_at,
        delivery_id=request.delivery_id,
    )


def _report(disposition: Disposition) -> Disposition:
    logger.warning(
        "delivery_disposition delivery_id=%s status=%s reason=%s",
        disposition.delivery_id,
        disposition.status,
        disposition.reason,
    )
    return disposition


def _json(data: bytes | str) -> object:
    def no_dupes(pairs: list[tuple[str, object]]) -> dict[str, object]:
        out: dict[str, object] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError
            out[k] = v
        return out

    def no_const(_v: str) -> object:
        raise ValueError

    try:
        return json.loads(data, object_pairs_hook=no_dupes, parse_constant=no_const)
    except RecursionError:
        raise ValueError from None


def configured_destination(channel: str, env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    value = env.get(
        "SEDIMENT_INGEST_URL" if channel == "gateway" else "SEDIMENT_OTLP_ENDPOINT"
    )
    if not value:
        raise DeliveryError("configuration_missing")
    try:
        dest = _destination(channel, value)
        parsed = urllib.parse.urlsplit(dest)
        host = parsed.hostname or ""
        if channel == "gateway" and parsed.scheme == "http" and not _is_loopback(host):
            origin = env.get("SEDIMENT_GATEWAY_LOCAL_HTTP_ORIGIN", "")
            if any(ord(c) < 33 or ord(c) == 127 for c in origin):
                raise DeliveryError("configuration_invalid")
            allowed = urllib.parse.urlsplit(_destination("gateway", origin))
            if (
                urllib.parse.urlsplit(origin).path not in {"", "/"}
                or allowed.scheme != "http"
                or (parsed.scheme, host, parsed.port)
                != (allowed.scheme, allowed.hostname, allowed.port)
            ):
                raise DeliveryError("configuration_invalid")
        return dest
    except DeliveryError:
        raise DeliveryError("configuration_invalid") from None


def _credential(channel: str, env: Mapping[str, str]) -> str:
    token = env.get(
        "SEDIMENT_API_BEARER_TOKEN"
        if channel == "gateway"
        else "SEDIMENT_INGEST_TOKEN",
        "",
    )
    if not token and channel == "otlp":
        for field in env.get("OTEL_EXPORTER_OTLP_HEADERS", "").split(","):
            key, sep, val = field.partition("=")
            if sep and key.strip().lower() == "authorization":
                val = urllib.parse.unquote(val).strip()
                if val.lower().startswith("bearer "):
                    token = val[7:]
                    break
    if not token:
        raise DeliveryError("credentials_missing")
    if not isinstance(token, str) or any(ord(c) < 32 or ord(c) > 126 for c in token):
        raise DeliveryError("credentials_invalid")
    return token


def _configuration(request: DeliveryRequest, env: Mapping[str, str]) -> str:
    if configured_destination(request.channel, env) != request.destination:
        raise DeliveryError("destination_changed")
    return _credential(request.channel, env)


def _acknowledgment(request: DeliveryRequest, body: bytes) -> Disposition:
    invalid = Disposition(request.delivery_id, "pending", "invalid_acknowledgment")
    try:
        res = _json(body)
    except (ValueError, UnicodeError):
        return invalid
    if not isinstance(res, dict):
        return invalid
    if request.channel == "otlp":
        return (
            Disposition(request.delivery_id, "acknowledged", "otlp_delivered")
            if res == {}
            else invalid
        )
    if set(res) == {"fact_id", "stored"}:
        fid, stored = res["fact_id"], res["stored"]
        if _valid_fact_id(fid) and type(stored) is bool and isinstance(fid, str):
            reason = "gateway_stored" if stored else "gateway_duplicate"
            return Disposition(request.delivery_id, "acknowledged", reason, fid, stored)
    if (
        set(res) == {"skipped", "reason"}
        and res["skipped"] is True
        and res["reason"] == "no_session"
    ):
        return Disposition(request.delivery_id, "skipped", "no_session")
    return invalid


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _connect(host: str, port: int, *, secure: bool, deadline: float) -> socket.socket:
    # socket's timeout excludes DNS. Bound wait and live OS resolvers.
    if not _DNS_LOCK.acquire(timeout=_remaining(deadline)):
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
    if not done.wait(_remaining(deadline)):
        raise TimeoutError
    if errs:
        raise errs[0]
    for family, kind, proto, _, addr in addrs:
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(_remaining(deadline))
            sock.connect(addr)
            if secure:
                sock.settimeout(_remaining(deadline))
                sock = ssl.create_default_context().wrap_socket(
                    sock, server_hostname=host
                )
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
        did = request.delivery_id
        token = _configuration(request, env)
    except DeliveryError as exc:
        return _report(Disposition(did, "blocked", exc.reason))
    parsed = urllib.parse.urlsplit(request.destination)
    host, secure = parsed.hostname or "", parsed.scheme == "https"
    conn = (http.client.HTTPSConnection if secure else http.client.HTTPConnection)(
        host, parsed.port, timeout=HTTP_TIMEOUT_SECONDS
    )
    timer: threading.Timer | None = None
    try:
        deadline = time.monotonic() + HTTP_TIMEOUT_SECONDS
        transport = _connect(
            host,
            parsed.port or (443 if secure else 80),
            secure=secure,
            deadline=deadline,
        )
        conn.sock = transport

        def interrupt() -> None:
            try:
                transport.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        # An inactivity timeout alone permits an endless slow response/header.
        timer = threading.Timer(_remaining(deadline), interrupt)
        timer.daemon = True
        timer.start()
        conn.request(
            "POST",
            parsed.path,
            body=request.body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "sediment-delivery/1",
                "Authorization": f"Bearer {token}",
            },
        )
        resp = conn.getresponse()
        code = resp.status
        if code in {408, 429} or 500 <= code <= 599:
            result = Disposition(did, "pending", "retryable_http")
        elif code in {401, 403}:
            result = Disposition(did, "blocked", "authentication_rejected")
        elif 300 <= code <= 399:
            result = Disposition(did, "blocked", "redirect_rejected")
        elif 400 <= code <= 499:
            result = Disposition(did, "blocked", "client_rejected")
        elif code != 200:
            result = Disposition(did, "pending", "invalid_acknowledgment")
        else:
            body = bytearray()
            while len(body) <= MAX_RESPONSE_BYTES:
                if conn.sock is not None:
                    conn.sock.settimeout(_remaining(deadline))
                part = resp.read1(min(8192, MAX_RESPONSE_BYTES + 1 - len(body)))
                if not part:
                    break
                body.extend(part)
            _remaining(deadline)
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
            and os.readlink(alias) == "private/" + parts[0]
        ):
            parts.insert(0, "private")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    dir_fd = os.open("/", flags)
    try:
        for index, part in enumerate(parts):
            try:
                child = os.open(part, flags, dir_fd=dir_fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o700, dir_fd=dir_fd)
                    os.fsync(dir_fd)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = child
            info = os.fstat(dir_fd)
            if index != len(parts) - 1 and (
                info.st_uid not in {0, os.getuid()}
                or (
                    stat.S_IMODE(info.st_mode) & 0o022
                    and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX)
                )
            ):
                raise DeliveryError("unsafe_storage")
        _check_stat(os.fstat(dir_fd), directory=True)
        for name in os.listdir(dir_fd):
            try:
                _check_stat(os.stat(name, dir_fd=dir_fd, follow_symlinks=False))
            except FileNotFoundError:
                pass
        return dir_fd, Path("/", *parts)
    except Exception:
        os.close(dir_fd)
        raise


def _is_busy(exc: sqlite3.OperationalError) -> bool:
    return any(word in str(exc).lower() for word in ("locked", "busy"))


def _failure(exc: Exception) -> str:
    if isinstance(exc, DeliveryError):
        return exc.reason
    if isinstance(exc, sqlite3.OperationalError):
        return "storage_busy" if _is_busy(exc) else "storage_unavailable"
    if isinstance(exc, OSError) and exc.errno in {errno.ELOOP, errno.ENOTDIR}:
        return "unsafe_storage"
    return "storage_unavailable"


@contextmanager
def _tx(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    if conn.in_transaction:
        conn.execute("COMMIT")


@contextmanager
def _open_db(
    directory: str | Path, *, create: bool, read_only: bool = False
) -> Iterator[sqlite3.Connection | None]:
    dir_fd, canonical = _open_private_dir(directory, create=create)
    try:
        if create:
            try:
                fd = os.open(
                    DB_FILENAME,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=dir_fd,
                )
            except FileExistsError:
                pass
            else:
                os.close(fd)
                os.fsync(dir_fd)
        try:
            _check_stat(os.stat(DB_FILENAME, dir_fd=dir_fd, follow_symlinks=False))
        except FileNotFoundError:
            if create:
                raise
            yield None
            return
        db_path = canonical / DB_FILENAME
        target = (
            f"file:{urllib.parse.quote(str(db_path))}?mode=ro"
            if read_only
            else str(db_path)
        )
        conn = sqlite3.connect(
            target, uri=read_only, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None
        )
        try:
            if read_only:
                conn.execute("PRAGMA query_only=ON")
            else:
                deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
                while True:
                    try:
                        mode = conn.execute("PRAGMA journal_mode").fetchone()
                        if not mode or str(mode[0]).lower() != "wal":
                            conn.execute("PRAGMA journal_mode=WAL")
                        break
                    except sqlite3.OperationalError as exc:
                        if not _is_busy(exc) or time.monotonic() >= deadline:
                            raise
                        time.sleep(0.01)
                conn.execute("PRAGMA synchronous=FULL")
                conn.execute("PRAGMA secure_delete=ON")
                ver = conn.execute("PRAGMA user_version").fetchone()
                if not ver or ver[0] != FORMAT_VERSION:
                    with _tx(conn):
                        for sql in _SCHEMA:
                            conn.execute(sql)
                        conn.execute(f"PRAGMA user_version={FORMAT_VERSION}")
            yield conn
        finally:
            conn.close()
    finally:
        os.close(dir_fd)


def _checkpoint(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.OperationalError as exc:
        if not _is_busy(exc):
            raise


def _parse_row(row: tuple[object, ...]) -> _StoredRow:
    did, chan, dest, body, digest, cap_at, enq_at = row[:7]
    st, attempts, nxt, rsn, fid, stored, done_at = row[7:]
    try:
        if not isinstance(did, str) or _uuid(did) != did:
            raise ValueError
        if done_at is not None:
            if body is not None or not _number(done_at) or not isinstance(rsn, str):
                raise ValueError
            if st == "acknowledged" and rsn in {"gateway_stored", "gateway_duplicate"}:
                if (
                    not _valid_fact_id(fid)
                    or stored not in {0, 1}
                    or bool(stored) != (rsn == "gateway_stored")
                ):
                    raise ValueError
            elif (
                fid is not None
                or stored is not None
                or not (
                    (st == "acknowledged" and rsn == "otlp_delivered")
                    or (st == "skipped" and rsn == "no_session")
                    or (st == "declined" and rsn in _DECLINED_REASONS)
                )
            ):
                raise ValueError
            return _ReceiptRow(did, rsn)
        if (
            not isinstance(body, bytes)
            or len(body) > MAX_ENTRY_BYTES
            or digest != hashlib.sha256(body).hexdigest()
            or not _number(enq_at)
            or st not in {"pending", "blocked"}
            or rsn not in _ACTIVE_REASONS
            or type(attempts) is not int
            or attempts < 0
            or not _number(nxt)
        ):
            raise ValueError
        req = prepare_request(
            _channel(chan), str(dest), body, captured_at=str(cap_at), delivery_id=did
        )
        if req.destination != dest or req.captured_at != cap_at:
            raise ValueError
        return _ActiveRow(
            req,
            float(enq_at),
            "blocked" if st == "blocked" else "pending",
            attempts,
            float(nxt),
        )
    except (ValueError, TypeError):
        raise DeliveryError("invalid_record") from None


def _record_receipt(conn: sqlite3.Connection, disp: Disposition, now: float) -> None:
    stored = None if disp.stored is None else int(disp.stored)
    conn.execute(
        "INSERT INTO deliveries (delivery_id, status, reason, fact_id, stored, "
        "completed_at, body, sha256) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL) "
        "ON CONFLICT(delivery_id) DO UPDATE SET status=excluded.status, "
        "reason=excluded.reason, fact_id=excluded.fact_id, stored=excluded.stored, "
        "completed_at=excluded.completed_at, body=NULL, sha256=NULL",
        (disp.delivery_id, disp.status, disp.reason, disp.fact_id, stored, now),
    )


def _decline(conn: sqlite3.Connection, did: str, reason: str, now: float) -> None:
    _record_receipt(conn, _report(Disposition(did, "declined", reason)), now)


def _insert_entry(conn: sqlite3.Connection, req: DeliveryRequest, now: float) -> None:
    conn.execute(
        "INSERT INTO deliveries (delivery_id, channel, destination, body, sha256, "
        "captured_at, enqueued_at, status, attempts, next_attempt, reason) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, 0, 'buffered')",
        (
            req.delivery_id,
            req.channel,
            req.destination,
            req.body,
            hashlib.sha256(req.body).hexdigest(),
            req.captured_at,
            now,
        ),
    )


def _prune_receipts(conn: sqlite3.Connection, now: float) -> None:
    conn.execute(
        "DELETE FROM deliveries WHERE completed_at IS NOT NULL AND ? - completed_at >= ?",
        (now, RECEIPT_RETENTION_SECONDS),
    )
    row = conn.execute(
        "SELECT COUNT(*) FROM deliveries WHERE completed_at IS NOT NULL"
    ).fetchone()
    excess = int(row[0]) - MAX_RECEIPTS
    if excess > 0:
        conn.execute(
            "DELETE FROM deliveries WHERE delivery_id IN ("
            "SELECT delivery_id FROM deliveries WHERE completed_at IS NOT NULL "
            "ORDER BY completed_at ASC, delivery_id ASC LIMIT ?)",
            (excess,),
        )


def _maintenance(conn: sqlite3.Connection, now: float) -> bool:
    for row in conn.execute(f"{_ROW_SQL} WHERE completed_at IS NOT NULL").fetchall():
        _parse_row(row)
    expired = conn.execute(
        "SELECT delivery_id FROM deliveries "
        "WHERE completed_at IS NULL AND enqueued_at IS NOT NULL AND ? - enqueued_at >= ?",
        (now, REPLAY_WINDOW_SECONDS),
    ).fetchall()
    for (did,) in expired:
        _decline(conn, str(did), "expired", now)
    _prune_receipts(conn, now)
    return bool(expired)


def _lease_running(conn: sqlite3.Connection, now: float) -> bool:
    row = conn.execute(
        "SELECT owner_id, pid, expires_at FROM worker_lease WHERE singleton = 1"
    ).fetchone()
    if row is None or float(row[2]) <= now:
        return False
    owner_id, pid = str(row[0]), int(row[1])
    if pid == os.getpid():
        with _ACTIVE_WORKERS_LOCK:
            return owner_id in _ACTIVE_WORKERS
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@contextmanager
def _worker_lease(conn: sqlite3.Connection) -> Iterator[list[float]]:
    owner_id, now = str(uuid.uuid4()), time.time()
    expires = [now + _LEASE_SECONDS]
    with _tx(conn):
        if _lease_running(conn, now):
            raise DeliveryError("worker_busy")
        conn.execute(
            "INSERT OR REPLACE INTO worker_lease (singleton, owner_id, pid, expires_at) "
            "VALUES (1, ?, ?, ?)",
            (owner_id, os.getpid(), expires[0]),
        )
    with _ACTIVE_WORKERS_LOCK:
        _ACTIVE_WORKERS.add(owner_id)
    try:
        yield expires
    finally:
        with _ACTIVE_WORKERS_LOCK:
            _ACTIVE_WORKERS.discard(owner_id)
        try:
            with _tx(conn):
                conn.execute(
                    "DELETE FROM worker_lease WHERE singleton = 1 AND owner_id = ?",
                    (owner_id,),
                )
        except sqlite3.Error:
            logger.warning("delivery_worker reason=storage_unavailable")


def enqueue(request: DeliveryRequest, directory: str | Path) -> Disposition:
    """Persist exact bytes in WAL mode before returning queued; never perform HTTP."""
    did = str(uuid.uuid4())
    try:
        request = _validated(request)
        did = request.delivery_id
        with _open_db(directory, create=True) as conn:
            if conn is None:
                raise DeliveryError("storage_unavailable")
            with _tx(conn):
                now = time.time()
                deleted = _maintenance(conn, now)
                existing = conn.execute(
                    f"{_ROW_SQL} WHERE delivery_id = ?", (did,)
                ).fetchone()
                if existing is not None:
                    match _parse_row(existing):
                        case _ActiveRow(request=orig) if orig == request:
                            return _report(
                                Disposition(did, "queued", "already_buffered")
                            )
                        case _ActiveRow() | _ReceiptRow():
                            return _report(
                                Disposition(did, "declined", "identity_conflict")
                            )
                        case _ as unreachable:
                            assert_never(unreachable)
                count, used = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(LENGTH(body)), 0) FROM deliveries "
                    "WHERE completed_at IS NULL"
                ).fetchone()
                if (
                    int(count) >= MAX_ACTIVE_ENTRIES
                    or int(used) + len(request.body) > MAX_ACTIVE_BYTES
                ):
                    result = Disposition(did, "declined", "buffer_full")
                    conn.execute("SAVEPOINT buffer_full_receipt")
                    try:
                        _record_receipt(conn, result, now)
                        _prune_receipts(conn, now)
                    except (OSError, ValueError, sqlite3.Error) as exc:
                        conn.execute("ROLLBACK TO SAVEPOINT buffer_full_receipt")
                        logger.warning(
                            "delivery_receipt_failed delivery_id=%s reason=%s disposition=%s",
                            did,
                            _failure(exc),
                            result.reason,
                        )
                    conn.execute("RELEASE SAVEPOINT buffer_full_receipt")
                    return _report(result)
                _insert_entry(conn, request, now)
            if deleted:
                _checkpoint(conn)
        return _report(Disposition(did, "queued", "buffered"))
    except (OSError, ValueError, sqlite3.Error) as exc:
        return _report(Disposition(did, "declined", _failure(exc)))


def deliver(
    request: DeliveryRequest, *, env: Mapping[str, str] | None = None
) -> Disposition:
    """Enqueue when enabled; storage faults degrade to one best-effort attempt."""
    env = os.environ if env is None else env
    directory = env.get("SEDIMENT_DELIVERY_DIR", "").strip()
    if directory:
        result = enqueue(request, directory)
        if result.status != "declined" or result.reason not in _FALLBACK_REASONS:
            return result
        logger.warning(
            "delivery_mode delivery_id=%s mode=best_effort reason=%s",
            result.delivery_id,
            result.reason,
        )
        return replace(send_once(request, env=env), fallback_reason=result.reason)
    logger.warning("delivery_mode best_effort reason=buffer_disabled")
    return send_once(request, env=env)


def _summary() -> _SummaryDict:
    return {
        "format_version": FORMAT_VERSION,
        "attempted": 0,
        "acknowledged": 0,
        "skipped": 0,
        "pending": 0,
        "blocked": 0,
        "worker_busy": False,
    }


def _batch(
    conn: sqlite3.Connection,
    env: Mapping[str, str],
    *,
    retry_blocked: bool,
    stop_event: threading.Event | None = None,
) -> _SummaryDict:
    summary = _summary()
    if conn.execute("SELECT EXISTS(SELECT 1 FROM deliveries)").fetchone()[0] == 0:
        return summary
    deleted = False
    with _tx(conn):
        deleted = _maintenance(conn, time.time()) or deleted
        candidates = [
            str(r[0])
            for r in conn.execute(
                "SELECT delivery_id FROM deliveries WHERE completed_at IS NULL "
                "ORDER BY CASE WHEN next_attempt > 0 THEN next_attempt ELSE enqueued_at END, "
                "enqueued_at, delivery_id"
            ).fetchall()
        ]
    for did in candidates:
        if int(summary["attempted"]) >= MAX_BATCH_ATTEMPTS or (
            stop_event is not None and stop_event.is_set()
        ):
            break
        with _tx(conn):
            row = conn.execute(
                f"{_ROW_SQL} WHERE delivery_id = ? AND completed_at IS NULL", (did,)
            ).fetchone()
            if row is None:
                continue
            now = time.time()
            try:
                entry = _parse_row(row)
                if not isinstance(entry, _ActiveRow):
                    raise DeliveryError("invalid_record")
            except DeliveryError as exc:
                if exc.reason != "invalid_record":
                    raise
                _decline(conn, did, "invalid_record", now)
                deleted = True
                continue
            if now - entry.enqueued_at >= REPLAY_WINDOW_SECONDS:
                _decline(conn, did, "expired", now)
                deleted = True
                continue
            if (entry.status == "blocked" and not retry_blocked) or (
                entry.status != "blocked" and entry.next_attempt > now
            ):
                continue
        try:
            _configuration(entry.request, env)
        except DeliveryError as exc:
            result = _report(Disposition(did, "blocked", exc.reason))
        else:
            result = send_once(entry.request, env=env)
            summary["attempted"] = int(summary["attempted"]) + 1
        with _tx(conn):
            now = time.time()
            if (
                conn.execute(
                    "SELECT 1 FROM deliveries WHERE delivery_id = ? AND completed_at IS NULL",
                    (did,),
                ).fetchone()
                is None
            ):
                continue
            match result.status:
                case "acknowledged" | "skipped":
                    _record_receipt(conn, result, now)
                    deleted = True
                    summary[result.status] = int(summary[result.status]) + 1
                case "declined":
                    _record_receipt(conn, result, now)
                    deleted = True
                case "pending" | "blocked":
                    next_attempts = entry.attempts + 1
                    ceiling = min(MAX_BACKOFF_SECONDS, 2 ** min(next_attempts, 6))
                    delay = ceiling / 2 + secrets.randbelow(1001) / 1000 * ceiling / 2
                    conn.execute(
                        "UPDATE deliveries SET status=?, attempts=?, next_attempt=?, reason=? "
                        "WHERE delivery_id=?",
                        (result.status, next_attempts, now + delay, result.reason, did),
                    )
                    summary[result.status] = int(summary[result.status]) + 1
                case "queued":
                    raise DeliveryError("invalid_record")
                case _ as unreachable:
                    assert_never(unreachable)
    with _tx(conn):
        deleted = _maintenance(conn, time.time()) or deleted
    if deleted:
        _checkpoint(conn)
    return summary


def replay(
    directory: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    retry_blocked: bool = False,
) -> _SummaryDict:
    """Drain up to 32 due entries once each; a failed entry never monopolizes work."""
    env = os.environ if env is None else env
    with _open_db(directory, create=False) as conn:
        if conn is None:
            return _summary()
        try:
            with _worker_lease(conn):
                return _batch(conn, env, retry_blocked=retry_blocked)
        except DeliveryError as exc:
            if exc.reason != "worker_busy":
                raise
            return {**_summary(), "worker_busy": True}


def watch(
    directory: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    stop_event: threading.Event | None = None,
    retry_blocked: bool = False,
) -> _SummaryDict:
    """Own one worker until stopped, finishing at most its in-flight HTTP attempt."""
    env = os.environ if env is None else env
    stopped = threading.Event() if stop_event is None else stop_event
    result = _summary()
    while not stopped.is_set():
        try:
            with _open_db(directory, create=True) as conn:
                if conn is None:
                    raise DeliveryError("storage_unavailable")
                with _worker_lease(conn) as expires:
                    while not stopped.is_set():
                        try:
                            now = time.time()
                            if now >= expires[0] - _LEASE_RENEW_BEFORE:
                                expires[0] = now + _LEASE_SECONDS
                                with _tx(conn):
                                    conn.execute(
                                        "UPDATE worker_lease SET expires_at=? "
                                        "WHERE singleton=1 AND pid=?",
                                        (expires[0], os.getpid()),
                                    )
                            result = _batch(
                                conn,
                                env,
                                retry_blocked=retry_blocked,
                                stop_event=stopped,
                            )
                            retry_blocked = False
                        except (OSError, ValueError, sqlite3.Error) as exc:
                            logger.warning("delivery_worker reason=%s", _failure(exc))
                            result = {**_summary(), "error": _failure(exc)}
                        stopped.wait(1)
        except (OSError, ValueError, sqlite3.Error) as exc:
            if isinstance(exc, DeliveryError) and exc.reason == "worker_busy":
                return {**result, "worker_busy": True}
            logger.warning("delivery_worker reason=%s", _failure(exc))
            return {**result, "error": _failure(exc)}
    return result


def status(directory: str | Path) -> _StatusDict:
    """Inspect without creating directories, records, or worker enrollment."""
    pending: list[_ActiveRow] = []
    blocked: list[_ActiveRow] = []
    counts: Counter[str] = Counter()
    worker_running = False
    now = time.time()
    try:
        with _open_db(directory, create=False, read_only=True) as conn:
            if conn is not None:
                ver = conn.execute("PRAGMA user_version").fetchone()
                if ver and ver[0] != 0:
                    if ver[0] != FORMAT_VERSION:
                        raise DeliveryError("invalid_record")
                    worker_running = _lease_running(conn, now)
                    for row in conn.execute(_ROW_SQL).fetchall():
                        match _parse_row(row):
                            case _ReceiptRow(reason=reason):
                                counts[reason] += 1
                            case _ActiveRow(status="blocked") as entry:
                                blocked.append(entry)
                            case _ActiveRow(status="pending") as entry:
                                pending.append(entry)
                            case _ as unreachable:
                                assert_never(unreachable)
    except FileNotFoundError:
        pass
    except sqlite3.Error as exc:
        raise DeliveryError(_failure(exc)) from None
    pending_bytes = sum(len(e.request.body) for e in pending)
    blocked_bytes = sum(len(e.request.body) for e in blocked)
    return {
        "format_version": FORMAT_VERSION,
        "pending": len(pending),
        "pending_bytes": pending_bytes,
        "oldest_pending_age_seconds": max(
            (max(0.0, now - e.enqueued_at) for e in pending), default=None
        ),
        "blocked": len(blocked),
        "blocked_bytes": blocked_bytes,
        "active_bytes": pending_bytes + blocked_bytes,
        "receipts": dict(sorted(counts.items())),
        "worker_running": worker_running,
    }


def build_parser(*, prog: str | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Deliver prepared capture payloads; OTLP acknowledgment is not a Fact count.",
    )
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
    if (
        not isinstance(value, dict)
        or not {"channel", "destination", "body_base64"} <= set(value)
        or set(value)
        - {"channel", "destination", "body_base64", "captured_at", "delivery_id"}
    ):
        raise DeliveryError("invalid_request")
    raw = value["body_base64"]
    if not isinstance(raw, str) or len(raw) > ((MAX_ENTRY_BYTES + 2) // 3) * 4:
        raise DeliveryError("entry_too_large")
    try:
        body = base64.b64decode(raw, validate=True)
    except (ValueError, binascii.Error):
        raise DeliveryError("invalid_request") from None
    dest, cap, did = (
        value["destination"],
        value.get("captured_at"),
        value.get("delivery_id"),
    )
    if (
        not isinstance(dest, str)
        or (cap is not None and not isinstance(cap, str))
        or (did is not None and not isinstance(did, str))
    ):
        raise DeliveryError("invalid_request")
    return prepare_request(
        _channel(value["channel"]), dest, body, captured_at=cap, delivery_id=did
    )


def main(argv: list[str] | None = None, *, prog: str | None = None) -> int:
    args = build_parser(prog=prog).parse_args(argv)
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
                raise DeliveryError(
                    exc.reason if isinstance(exc, DeliveryError) else "invalid_request"
                ) from None
            result = (
                deliver(request, env={**os.environ, "SEDIMENT_DELIVERY_DIR": directory})
                if fallback
                else enqueue(request, directory)
            )
            print(json.dumps(result.as_dict(), sort_keys=True))
            return (
                0
                if result.status == "queued"
                or (fallback and result.status in {"acknowledged", "skipped"})
                else 1
            )
        if args.command == "status":
            print(json.dumps(status(directory), sort_keys=True))
            return 0
        stopped = threading.Event()
        prior: dict[int, _SigHandler] = {}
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
