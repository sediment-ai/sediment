# SPDX-License-Identifier: AGPL-3.0-or-later
"""Private JSONL execution staging shared by canonical and trainer rows."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, NamedTuple, TypeVar, cast

import zstandard as zstd

try:
    import fcntl
except ImportError:  # no POSIX locks: stages still work, abandoned ones are kept
    fcntl = None

logger = logging.getLogger("sediment.export.record_storage")
_STAGE_LOCK_SUFFIX = ".sediment-stage-lock"
_T = TypeVar("_T")


class RecordStore:
    """Own private disposable JSONL records in a 0700 temp dir under one byte quota."""

    def __init__(
        self,
        *,
        limits: object,
        capacity_error: type[Exception],
        validation_error: type[Exception],
        temporary_parent: Path | None = None,
        compress: bool = False,
        _prefix: str = ".sediment-bundle-",
    ) -> None:
        self.limits = limits
        self.compress = compress
        self._capacity_error = capacity_error
        self._validation_error = validation_error
        claims = _prefix.startswith(".sediment-")
        if claims:
            _remove_abandoned_stages(Path(temporary_parent or tempfile.gettempdir()))
        self._temporary = tempfile.TemporaryDirectory(
            prefix=_prefix, dir=temporary_parent
        )
        self.directory = Path(self._temporary.name)
        os.chmod(self.directory, 0o700)
        self._lock = _claim_stage(self.directory) if claims else None
        self._records: dict[str, StagedRecords[object]] = {}
        self._bytes = 0
        self.closed = False
        self._failed = False

    def __enter__(self) -> RecordStore:
        return self

    def __exit__(self, *exception: object) -> None:
        self.close()

    def close(self) -> None:
        self.closed = True
        try:
            self._temporary.cleanup()
        finally:
            self._bytes = 0
            if self._lock is not None:
                _stage_lock(self.directory).unlink(missing_ok=True)
                os.close(self._lock)
                self._lock = None

    def records(
        self,
        name: str,
        *,
        encode: Callable[[_T], bytes],
        decode: Callable[[bytes, str], _T],
    ) -> StagedRecords[_T]:
        self._check_open()
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            raise ValueError("invalid private record name")
        existing = self._records.get(name)
        if existing is None:
            created: StagedRecords[_T] = StagedRecords(self, name, encode, decode)
            self._records[name] = cast(StagedRecords[object], created)
            return created
        return cast(StagedRecords[_T], existing)

    def _check_open(self) -> None:
        if self.closed:
            raise ValueError("bundle record store is closed")
        if self._failed:
            raise ValueError("bundle record store is unusable after failed rollback")

    def _reserve(self, size: int) -> None:
        self._check_open()
        if self._bytes + size > self.limits.max_staging_bytes:
            raise self._capacity_error("bundle staging exceeds byte budget")
        self._bytes += size


def packed_record(data: bytes) -> bytes:
    """Use the same independent frame for offline preflight and staging."""
    if len(data) >= 4096:
        packed = zstd.ZstdCompressor(level=1).compress(data)
        if len(packed) < len(data):
            return packed
    return data


@contextmanager
def _append_handle(path: Path) -> Iterator[BinaryIO]:
    """Keep a write failure primary if flushing during close also fails."""
    handle = path.open("ab")
    try:
        yield handle
    except BaseException as error:
        try:
            handle.close()
        except BaseException:
            error.add_note("Closing the private record file also failed.")
        raise
    else:
        handle.close()


class _Span(NamedTuple):
    offset: int
    stored: int
    encoded: int
    digest: bytes


class StagedRecords(Sequence[_T]):
    """Repeatable private JSONL sequence enforcing per-record and total byte limits."""

    def __init__(
        self,
        owner: RecordStore,
        name: str,
        encode: Callable[[_T], bytes],
        decode: Callable[[bytes, str], _T],
    ) -> None:
        self._owner, self.name = owner, name
        self._encode, self._decode = encode, decode
        self.path = owner.directory / f"{name}.jsonl"
        self._spans: list[_Span] = []
        self._stored = 0
        self._bytes = 0
        self._sealed = False
        self._order: list[int] | None = None
        _write_private(self.path, b"")

    def __len__(self) -> int:
        self._owner._check_open()
        return len(self._spans)

    def _read_span(self, seq: int, handle: BinaryIO) -> _T:
        self._owner._check_open()
        span = self._spans[seq]
        handle.seek(span.offset)
        data = handle.read(span.stored)
        if len(data) != span.stored:
            raise self._owner._validation_error("private bundle record is truncated")
        if hashlib.sha256(data).digest() != span.digest:
            raise self._owner._validation_error("private bundle record is corrupt")
        if span.stored != span.encoded:
            # Only decompress bytes authenticated against our in-memory index.
            if zstd.frame_content_size(data) != span.encoded:
                raise self._owner._validation_error("invalid private record size")
            data = zstd.ZstdDecompressor().decompress(data)
        return self._decode(data, f"{self.name} row {seq + 1}")

    def __getitem__(self, index: int | slice) -> _T | tuple[_T, ...]:
        self._owner._check_open()
        if not self._sealed:
            raise ValueError("bundle records must be sealed before reading")
        if isinstance(index, slice):
            return tuple(
                cast(_T, self[item]) for item in range(*index.indices(len(self)))
            )
        seq = self._order[index] if self._order is not None else index
        with self.path.open("rb") as handle:
            return self._read_span(seq, handle)

    def __iter__(self) -> Iterator[_T]:
        self._owner._check_open()
        if not self._sealed:
            raise ValueError("bundle records must be sealed before reading")
        order = self._order if self._order is not None else range(len(self))
        with self.path.open("rb") as handle:
            for seq in order:
                yield self._read_span(seq, handle)
            # The consumer may have invalidated a sibling after the last yield.
            self._owner._check_open()

    def record_bytes(self, index: int) -> int:
        self._owner._check_open()
        seq = self._order[index] if self._order is not None else index
        return self._spans[seq].encoded

    @property
    def encoded_bytes(self) -> int:
        self._owner._check_open()
        return self._bytes

    def append(self, row: _T) -> None:
        self._owner._check_open()
        if self._sealed:
            raise ValueError("bundle records are sealed")
        self._append_bytes(self._encode(row), compress=self._owner.compress)

    def _append_bytes(self, data: bytes, *, compress: bool) -> None:
        size = len(data)
        if size > self._owner.limits.max_record_bytes:
            raise self._owner._capacity_error("bundle record exceeds byte budget")
        if compress:
            data = packed_record(data)
        span = _Span(self._stored, len(data), size, hashlib.sha256(data).digest())
        reserved = False
        try:
            with _append_handle(self.path) as handle:
                self._owner._reserve(span.stored)
                reserved = True
                if handle.write(data) != span.stored:
                    raise OSError("incomplete private record write")
        except BaseException as error:
            if not reserved:
                raise
            rolled_back = False
            try:
                with self.path.open("r+b") as handle:
                    handle.truncate(span.offset)
                    rolled_back = True
            except BaseException:
                if rolled_back:
                    # Truncate restored the file; a close error must not discard it.
                    self._owner._bytes -= span.stored
                    error.add_note("Closing the private rollback handle also failed.")
                else:
                    # Unindexed bytes may remain. Keep the charge until disposal.
                    self._owner._failed = True
                    error.add_note("Private record rollback failed. Discard the stage.")
            else:
                self._owner._bytes -= span.stored
            raise
        self._spans.append(span)
        self._stored += span.stored
        self._bytes += size

    def extend(self, rows: Iterable[_T]) -> None:
        for row in rows:
            self.append(row)

    def seal(self, *, order: list[int] | None = None) -> StagedRecords[_T]:
        self._owner._check_open()
        self._order = order
        self._sealed = True
        return self

    def capture_jsonl(self, source: Path, metadata: object) -> StagedRecords[_T]:
        """Stream, verify, and snapshot a JSONL member in one bounded pass."""
        self._owner._check_open()
        if source.is_symlink() or not source.is_file():
            raise self._owner._validation_error(f"{source.name} is not a regular file")
        if source.stat().st_size != metadata.bytes:
            raise self._owner._validation_error(
                f"{source.name} byte count does not match"
            )
        digest = hashlib.sha256()
        max_line = self._owner.limits.max_record_bytes
        with source.open("rb") as original:
            while line := original.readline(max_line + 1):
                if len(line) < len(b'{"record_json":"{}"}'):
                    raise self._owner._validation_error(
                        f"{source.name} envelope is invalid"
                    )
                if len(self._spans) >= metadata.rows:
                    raise self._owner._validation_error(
                        f"{source.name} row count does not match"
                    )
                digest.update(line)
                self._append_bytes(line, compress=True)
                del line
        if self._bytes != metadata.bytes:
            raise self._owner._validation_error(
                f"{source.name} byte count does not match"
            )
        if digest.hexdigest() != metadata.sha256:
            raise self._owner._validation_error(f"{source.name} SHA-256 does not match")
        if len(self._spans) != metadata.rows:
            raise self._owner._validation_error(
                f"{source.name} row count does not match"
            )
        return self.seal()


def _stage_lock(directory: Path) -> Path:
    return directory.with_name(directory.name + _STAGE_LOCK_SUFFIX)


def _claim_stage(directory: Path) -> int | None:
    if fcntl is None:
        return None
    lock = _stage_lock(directory)
    pending = lock.with_name(lock.name + ".pending")
    descriptor = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        os.write(descriptor, str(directory.stat().st_ino).encode())
        os.rename(pending, lock)
    except BaseException:
        os.close(descriptor)
        pending.unlink(missing_ok=True)
        raise
    return descriptor


def _remove_abandoned_stages(parent: Path) -> None:
    if fcntl is None:
        return
    try:
        names = [n for n in os.listdir(parent) if n.endswith(_STAGE_LOCK_SUFFIX)]
    except OSError:
        return
    for name in names:
        if not name.startswith((".sediment-training-", ".sediment-bundle-")):
            continue
        lock = parent / name
        try:
            descriptor = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            status = os.fstat(descriptor)
            if not stat.S_ISREG(status.st_mode) or status.st_uid != os.getuid():
                continue
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stage = parent / name.removesuffix(_STAGE_LOCK_SUFFIX)
            # The parent can contain unrelated exports and stale lock names.
            info = stage.lstat()
            if (
                stat.S_ISDIR(info.st_mode)
                and info.st_uid == os.getuid()
                and info.st_dev == status.st_dev
                and os.read(descriptor, 64) == str(info.st_ino).encode()
            ):
                shutil.rmtree(stage)
                logger.warning(
                    "abandoned_private_stage_removed", extra={"path": str(stage)}
                )
                lock.unlink(missing_ok=True)
        except OSError:
            continue
        finally:
            os.close(descriptor)


def _write_private(path: Path, data: bytes) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
