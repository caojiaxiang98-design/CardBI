"""Guarded conversion from immutable SmartBI source bytes to canonical UTF-8 CSV."""

import codecs
import csv
import ctypes
import hashlib
import io
import os
import secrets
import stat
import threading
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import BinaryIO, Callable, Final, Generator, Literal, Protocol

from cardbi.contracts.card_order2 import CARD_ORDER2_COLUMNS
from cardbi.contracts.batch import BatchIdentity
from cardbi.contracts.source_security import contains_prohibited_pan, parse_transaction_time
from cardbi.connector.smartbi.output import ReservedOutput, OutputIdentityError
from zoneinfo import ZoneInfo

_HASH_CHUNK_BYTES: Final = 64 * 1024
_CSV_LIMIT_LOCK: Final = threading.Lock()
SourceEncoding = Literal["utf-8", "utf-8-sig", "gb18030"]


class CsvConversionErrorCode(StrEnum):
    OUTPUT_IDENTITY_MISMATCH = "SMARTBI_OUTPUT_IDENTITY_MISMATCH"
    INVALID_LIMITS = "INVALID_LIMITS"
    INVALID_EXPECTED_ROWS = "INVALID_EXPECTED_ROWS"
    SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
    SOURCE_TOO_LARGE = "SOURCE_TOO_LARGE"
    SOURCE_CHANGED = "SOURCE_CHANGED"
    INVALID_ENCODING = "INVALID_ENCODING"
    INVALID_CSV = "INVALID_CSV"
    SCHEMA_MISMATCH = "SCHEMA_MISMATCH"
    ROW_WIDTH_MISMATCH = "ROW_WIDTH_MISMATCH"
    EMPTY_RECORD = "EMPTY_RECORD"
    ROW_COUNT_MISMATCH = "ROW_COUNT_MISMATCH"
    FIELD_TOO_LARGE = "FIELD_TOO_LARGE"
    RECORD_TOO_LARGE = "RECORD_TOO_LARGE"
    TOO_MANY_COLUMNS = "TOO_MANY_COLUMNS"
    UNSAFE_OUTPUT_PATH = "UNSAFE_OUTPUT_PATH"
    OUTPUT_COLLISION = "OUTPUT_COLLISION"
    OUTPUT_TOO_LARGE = "OUTPUT_TOO_LARGE"
    OUTPUT_FAILED = "OUTPUT_FAILED"
    PUBLICATION_INDETERMINATE = "PUBLICATION_INDETERMINATE"


class CsvConversionError(ValueError):
    def __init__(
        self, code: CsvConversionErrorCode, *, orphan: "StagingOrphanIdentity | None" = None
    ) -> None:
        self.code = code
        self.orphan = orphan
        super().__init__(code.value)

    def __repr__(self) -> str:
        return f"CsvConversionError(code={self.code.value!r})"


@dataclass(frozen=True, slots=True)
class CsvConversionLimits:
    max_source_bytes: int = 1024 * 1024 * 1024
    max_field_chars: int = 1024 * 1024
    max_record_chars: int = 8 * 1024 * 1024
    max_record_bytes: int = 32 * 1024 * 1024
    max_columns: int = 29
    max_canonical_bytes: int = 1024 * 1024 * 1024


class _SourceGuard:
    __slots__ = ("path", "stream", "initial_stat", "_closed", "_cleanup")

    def __init__(self, path: Path | None, stream: BinaryIO, *, cleanup: bool = False) -> None:
        self.path = path
        self.stream = stream
        self.initial_stat = os.fstat(stream.fileno())
        self._closed = False
        self._cleanup = cleanup

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self.stream.close()
            except OSError:
                pass
            if self._cleanup and self.path is not None:
                try:
                    os.chmod(self.path, stat.S_IWRITE)
                    self.path.unlink(missing_ok=True)
                    self.path.parent.rmdir()
                except OSError:
                    pass

    def __del__(self) -> None:
        self.close()


class _OutputParentGuard:
    __slots__ = ("path", "handle", "_closed")

    def __init__(self, path: Path, handle: int) -> None:
        self.path = path
        self.handle = handle
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if os.name == "nt":
                _close_windows_handle(self.handle)
            else:
                os.close(self.handle)
        except OSError:
            pass

    def __del__(self) -> None:
        self.close()


@dataclass(frozen=True, slots=True, repr=False)
class CanonicalCsvEvidence:
    source_file_size: int
    source_sha256: str
    canonical_file_size: int
    canonical_sha256: str
    columns: tuple[str, ...]
    parsed_rows: int
    source_encoding: SourceEncoding
    _source_guard: _SourceGuard | None = field(default=None, compare=False, repr=False)
    _canonical_guard: _SourceGuard | None = field(default=None, compare=False, repr=False)
    _effect_gate: Callable[[], None] | None = field(default=None, compare=False, repr=False)
    _max_field_chars: int = field(
        default=CsvConversionLimits().max_field_chars, compare=False, repr=False
    )

    def __post_init__(self) -> None:
        if self.source_encoding not in {"utf-8", "utf-8-sig", "gb18030"}:
            raise ValueError("invalid source encoding")

    def close(self) -> None:
        if self._source_guard is not None:
            self._source_guard.close()
        if self._canonical_guard is not None:
            self._canonical_guard.close()

    def copy_source_snapshot_to(
        self, destination: Path, *, before_write: Callable[[int], None] | None = None
    ) -> "CopiedSourceEvidence":
        if self._effect_gate is not None:
            self._effect_gate()
        guard = self._source_guard
        if guard is None or guard.closed:
            raise CsvConversionError(CsvConversionErrorCode.SOURCE_UNAVAILABLE)
        return _copy_retained_source(
            guard, destination, self.source_file_size, self.source_sha256, before_write=before_write
        )

    def copy_canonical_to(
        self, destination: Path, *, before_write: Callable[[int], None] | None = None
    ) -> "CopiedSourceEvidence":
        if self._effect_gate is not None:
            self._effect_gate()
        guard = self._canonical_guard
        if guard is None or guard.closed:
            raise CsvConversionError(CsvConversionErrorCode.SOURCE_UNAVAILABLE)
        return _copy_retained_source(
            guard,
            destination,
            self.canonical_file_size,
            self.canonical_sha256,
            before_write=before_write,
        )

    def assert_identity(self) -> None:
        """Read-only verification of both held snapshots, without pathname reopen."""
        if self._effect_gate is not None:
            self._effect_gate()
        for guard, size, digest in (
            (self._source_guard, self.source_file_size, self.source_sha256),
            (self._canonical_guard, self.canonical_file_size, self.canonical_sha256),
        ):
            if guard is None or guard.closed:
                raise CsvConversionError(CsvConversionErrorCode.SOURCE_UNAVAILABLE)
            position = guard.stream.tell()
            try:
                _assert_retained_stable(guard)
                if _hash_stream(guard.stream) != (size, digest):
                    raise CsvConversionError(CsvConversionErrorCode.SOURCE_CHANGED)
                _assert_retained_stable(guard)
            finally:
                guard.stream.seek(position)
        if self._effect_gate is not None:
            self._effect_gate()

    def with_effect_gate(self, gate: Callable[[], None]) -> "CanonicalCsvEvidence":
        if not callable(gate):
            raise TypeError("effect gate must be callable")
        return replace(self, _effect_gate=gate)

    def validate_source_unit(self, batch: BatchIdentity) -> None:
        """Stream held canonical bytes through privacy/coverage gates before effects."""
        guard = self._canonical_guard
        if guard is None or guard.closed:
            raise ValueError("SMARTBI_SOURCE_UNAVAILABLE")
        with _CSV_LIMIT_LOCK:
            previous_limit = csv.field_size_limit()
            csv.field_size_limit(self._max_field_chars)
            try:
                guard.stream.seek(0)
                text = io.TextIOWrapper(guard.stream, encoding="utf-8", newline="")
                try:
                    reader = csv.reader(text, strict=True)
                    if tuple(next(reader)) != CARD_ORDER2_COLUMNS:
                        raise ValueError("SMARTBI_SCHEMA_ERROR")
                    for row in reader:
                        if self._effect_gate is not None:
                            self._effect_gate()
                        if len(row) != len(CARD_ORDER2_COLUMNS):
                            raise ValueError("SMARTBI_SCHEMA_ERROR")
                        if contains_prohibited_pan(row[21]):
                            raise ValueError("SMARTBI_PROHIBITED_CARD_DATA")
                        if row[4] != batch.institution_id:
                            raise ValueError("SMARTBI_INSTITUTION_MISMATCH")
                        timestamp = parse_transaction_time(row[0])
                        if (
                            timestamp is None
                            or timestamp.astimezone(ZoneInfo("Asia/Shanghai")).date()
                            != batch.business_date
                        ):
                            raise ValueError("SMARTBI_BUSINESS_DATE_MISMATCH")
                finally:
                    text.detach()
                    guard.stream.seek(0)
            finally:
                csv.field_size_limit(previous_limit)

    def __enter__(self) -> "CanonicalCsvEvidence":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def __repr__(self) -> str:
        return (
            "CanonicalCsvEvidence("
            f"source_file_size={self.source_file_size}, "
            f"canonical_file_size={self.canonical_file_size}, "
            f"columns={len(self.columns)}, parsed_rows={self.parsed_rows})"
        )


@dataclass(frozen=True, slots=True)
class CopiedSourceEvidence:
    file_size: int
    sha256: str


@dataclass(frozen=True, slots=True, repr=False)
class StagingOrphanIdentity:
    staging_name: str
    volume_id: int
    object_id: int


class RetainedCopyReclaimDisposition(StrEnum):
    REPLACED = "replaced"
    INDETERMINATE = "indeterminate"


class RetainedCopyOrphanReclaimer(Protocol):
    def reclaim(
        self, identity: StagingOrphanIdentity, claim_token: str
    ) -> RetainedCopyReclaimDisposition: ...


class ManagedRetainedCopyOrphanReclaimer:
    """Bounded, fail-closed inspection for Task 5 retained-copy file orphans."""

    def __init__(self, staging_root: Path, *, max_scan_entries: int) -> None:
        if type(max_scan_entries) is not int or not 1 <= max_scan_entries <= 10_000:
            raise ValueError("bounded orphan scan quota required")
        if not staging_root.is_dir() or staging_root.is_symlink():
            raise ValueError("managed staging root required")
        self._staging_root = staging_root.resolve(strict=True)
        self._max_scan_entries = max_scan_entries

    def reclaim(
        self, identity: StagingOrphanIdentity, claim_token: str
    ) -> RetainedCopyReclaimDisposition:
        if not claim_token or len(claim_token) > 64 or not claim_token.isascii():
            raise ValueError("safe claim token required")
        inspected = 0
        replacement_seen = False
        for parent, _directories, files in os.walk(self._staging_root, followlinks=False):
            files.sort()
            for name in files:
                inspected += 1
                if inspected > self._max_scan_entries:
                    return RetainedCopyReclaimDisposition.INDETERMINATE
                if name != identity.staging_name:
                    continue
                candidate = Path(parent) / name
                try:
                    value = candidate.stat(follow_symlinks=False)
                except OSError:
                    return RetainedCopyReclaimDisposition.INDETERMINATE
                if (value.st_dev, value.st_ino) == (identity.volume_id, identity.object_id):
                    return RetainedCopyReclaimDisposition.INDETERMINATE
                replacement_seen = True
        return (
            RetainedCopyReclaimDisposition.REPLACED
            if replacement_seen
            else RetainedCopyReclaimDisposition.INDETERMINATE
        )


def _metadata(value: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _create_windows_handle(
    path: Path,
    *,
    directory: bool = False,
    share_delete: bool = False,
) -> int:
    from ctypes import wintypes

    create_file = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
    create_file.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create_file.restype = wintypes.HANDLE
    flags = 0x02000000 if directory else 0x00000080
    share_mode = 0x00000003 if directory else 0x00000001
    if share_delete:
        share_mode |= 0x00000006
    handle = create_file(str(path), 0x80000000, share_mode, None, 3, flags, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return int(handle)


def _close_windows_handle(handle: int) -> None:
    from ctypes import wintypes

    close_handle = ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL
    close_handle(handle)


def _open_guarded_source(path: Path) -> _SourceGuard:
    if os.name == "nt":
        import msvcrt

        handle = _create_windows_handle(path)
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _close_windows_handle(handle)
            raise
    else:
        no_follow = getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, os.O_RDONLY | no_follow | getattr(os, "O_CLOEXEC", 0))
    try:
        stream = os.fdopen(fd, "rb", closefd=True)
        guard = _SourceGuard(path, stream)
        path_stat = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(path_stat.st_mode) or (path_stat.st_dev, path_stat.st_ino) != (
            guard.initial_stat.st_dev,
            guard.initial_stat.st_ino,
        ):
            guard.close()
            raise OSError("source identity mismatch")
        return guard
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _acquire_source_snapshot(
    source: Path,
    managed_parent: _OutputParentGuard,
    max_source_bytes: int,
    reserved_output: ReservedOutput | None = None,
    *,
    before_write: Callable[[int], None] | None = None,
) -> tuple[_SourceGuard, int, str]:
    try:
        if reserved_output is None:
            original = _open_guarded_source(source)
        else:
            reserved_output.assert_identity()
            if reserved_output.path != source:
                raise OutputIdentityError()
            # Duplicate the original object, never reopen its untrusted pathname.
            original = _SourceGuard(source, os.fdopen(os.dup(reserved_output.descriptor), "rb"))
    except OutputIdentityError:
        raise CsvConversionError(CsvConversionErrorCode.OUTPUT_IDENTITY_MISMATCH) from None
    except OSError:
        raise CsvConversionError(CsvConversionErrorCode.SOURCE_UNAVAILABLE) from None
    snapshot_dir_name = f".cardbi-source-evidence-{secrets.token_hex(8)}"
    snapshot_dir = managed_parent.path / snapshot_dir_name
    snapshot_path: Path | None = None
    snapshot_stream: BinaryIO | None = None
    try:
        if reserved_output is not None:
            reserved_output.assert_identity()
        if original.initial_stat.st_size > max_source_bytes:
            raise CsvConversionError(CsvConversionErrorCode.SOURCE_TOO_LARGE)
        if os.name == "nt":
            snapshot_dir.mkdir(mode=0o700, parents=False, exist_ok=False)
        else:
            os.mkdir(snapshot_dir_name, mode=0o700, dir_fd=managed_parent.handle)
        snapshot_path = snapshot_dir / f"source-{secrets.token_hex(16)}.csv"
        if os.name == "nt":
            fd = os.open(snapshot_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        else:
            fd = os.open(
                f"{snapshot_dir_name}/{snapshot_path.name}",
                os.O_RDWR | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=managed_parent.handle,
            )
        snapshot_stream = os.fdopen(fd, "w+b", closefd=True)
        original.stream.seek(0)
        copied_size = 0
        copied_digest = hashlib.sha256()
        while chunk := original.stream.read(_HASH_CHUNK_BYTES):
            copied_size += len(chunk)
            if copied_size > max_source_bytes:
                raise CsvConversionError(CsvConversionErrorCode.SOURCE_TOO_LARGE)
            copied_digest.update(chunk)
            if before_write is not None:
                before_write(len(chunk))
            snapshot_stream.write(chunk)
        snapshot_stream.flush()
        os.fsync(snapshot_stream.fileno())
        post_size, post_digest = _hash_stream(original.stream)
        if reserved_output is not None:
            reserved_output.assert_identity()
        _assert_source_stable(original)
        digest = copied_digest.hexdigest()
        if post_size != copied_size or post_digest != digest:
            raise CsvConversionError(CsvConversionErrorCode.SOURCE_CHANGED)
        snapshot_stream.close()
        snapshot_stream = None
        if os.name == "nt":
            os.chmod(snapshot_path, stat.S_IREAD)
            snapshot = _open_guarded_source(snapshot_path)
        else:
            read_fd = os.open(
                f"{snapshot_dir_name}/{snapshot_path.name}",
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=managed_parent.handle,
            )
            snapshot = _SourceGuard(None, os.fdopen(read_fd, "rb", closefd=True))
        retained_size, retained_digest = _hash_stream(snapshot.stream)
        if retained_size != copied_size or retained_digest != digest:
            snapshot.close()
            raise CsvConversionError(CsvConversionErrorCode.SOURCE_CHANGED)
        if os.name == "nt":
            snapshot._cleanup = True
        else:
            os.unlink(f"{snapshot_dir_name}/{snapshot_path.name}", dir_fd=managed_parent.handle)
            os.rmdir(snapshot_dir_name, dir_fd=managed_parent.handle)
        if reserved_output is not None:
            try:
                reserved_output.assert_identity()
            except OutputIdentityError:
                snapshot.close()
                raise
        snapshot_path = None
        return snapshot, copied_size, digest
    except OutputIdentityError:
        raise CsvConversionError(CsvConversionErrorCode.OUTPUT_IDENTITY_MISMATCH) from None
    except CsvConversionError:
        raise
    except OSError:
        raise CsvConversionError(CsvConversionErrorCode.SOURCE_UNAVAILABLE) from None
    finally:
        original.close()
        if snapshot_stream is not None:
            snapshot_stream.close()
        if snapshot_path is not None:
            try:
                if os.name == "nt":
                    os.chmod(snapshot_path, stat.S_IWRITE)
                    snapshot_path.unlink(missing_ok=True)
                    snapshot_dir.rmdir()
                else:
                    os.unlink(
                        f"{snapshot_dir_name}/{snapshot_path.name}",
                        dir_fd=managed_parent.handle,
                    )
                    os.rmdir(snapshot_dir_name, dir_fd=managed_parent.handle)
            except OSError:
                pass


def _assert_source_stable(guard: _SourceGuard) -> None:
    if guard.path is None:
        raise CsvConversionError(CsvConversionErrorCode.SOURCE_CHANGED)
    try:
        handle_stat = os.fstat(guard.stream.fileno())
        path_stat = guard.path.stat(follow_symlinks=False)
    except OSError:
        raise CsvConversionError(CsvConversionErrorCode.SOURCE_CHANGED) from None
    if (
        not stat.S_ISREG(path_stat.st_mode)
        or (path_stat.st_dev, path_stat.st_ino) != (handle_stat.st_dev, handle_stat.st_ino)
        or _metadata(handle_stat) != _metadata(guard.initial_stat)
    ):
        raise CsvConversionError(CsvConversionErrorCode.SOURCE_CHANGED)


def _hash_stream(stream: BinaryIO) -> tuple[int, str]:
    stream.seek(0)
    size = 0
    digest = hashlib.sha256()
    while chunk := stream.read(_HASH_CHUNK_BYTES):
        size += len(chunk)
        digest.update(chunk)
    return size, digest.hexdigest()


def _assert_retained_stable(guard: _SourceGuard) -> None:
    if guard.path is not None:
        _assert_source_stable(guard)
    else:
        try:
            current = os.fstat(guard.stream.fileno())
            # Retained POSIX snapshots are deliberately unlinked after opening;
            # unlink changes ctime. Exact identity/mode/size/mtime and the full
            # digest still bind the object, without reopening a source path.
            if current.st_nlink != 0 or _metadata(current)[:5] != _metadata(guard.initial_stat)[:5]:
                raise CsvConversionError(CsvConversionErrorCode.SOURCE_CHANGED)
        except OSError:
            raise CsvConversionError(CsvConversionErrorCode.SOURCE_CHANGED) from None


def _validate_request(
    source_path: Path,
    columns: tuple[str, ...],
    expected_rows: int,
    limits: CsvConversionLimits,
    private_candidate_root: Path,
) -> tuple[Path, Path]:
    bounded_values = (
        limits.max_field_chars,
        limits.max_record_chars,
        limits.max_record_bytes,
        limits.max_columns,
        limits.max_canonical_bytes,
    )
    if any(value < 1 for value in bounded_values) or limits.max_source_bytes < 0:
        raise CsvConversionError(CsvConversionErrorCode.INVALID_LIMITS)
    if expected_rows < 0:
        raise CsvConversionError(CsvConversionErrorCode.INVALID_EXPECTED_ROWS)
    if type(columns) is not tuple or len(columns) > limits.max_columns:
        raise CsvConversionError(CsvConversionErrorCode.TOO_MANY_COLUMNS)
    if columns != CARD_ORDER2_COLUMNS:
        raise CsvConversionError(CsvConversionErrorCode.SCHEMA_MISMATCH)
    root = private_candidate_root.resolve(strict=False)
    source = source_path.resolve(strict=False)
    if source == root:
        raise CsvConversionError(CsvConversionErrorCode.UNSAFE_OUTPUT_PATH)
    return source, root


def _bounded_records(
    stream: BinaryIO, limits: CsvConversionLimits, source_encoding: SourceEncoding = "gb18030"
) -> Generator[str, None, None]:
    stream.seek(0)
    text = io.TextIOWrapper(stream, encoding=source_encoding, errors="strict", newline="")
    record_encoding = "utf-8" if source_encoding == "utf-8-sig" else source_encoding
    pending: str | None = None
    try:
        while True:
            buffer: list[str] = []
            record_chars = 0
            record_bytes = 0
            columns = 1
            field_chars = 0
            in_quotes = False
            after_quote = False
            at_field_start = True
            while True:
                char = pending if pending is not None else text.read(1)
                pending = None
                if char == "":
                    if not buffer:
                        return
                    if in_quotes and not after_quote:
                        raise CsvConversionError(CsvConversionErrorCode.INVALID_CSV)
                    yield "".join(buffer)
                    break
                if char == "\ufffd":
                    raise CsvConversionError(CsvConversionErrorCode.INVALID_ENCODING)
                buffer.append(char)
                record_chars += 1
                record_bytes += len(char.encode(record_encoding))
                if record_chars > limits.max_record_chars or record_bytes > limits.max_record_bytes:
                    raise CsvConversionError(CsvConversionErrorCode.RECORD_TOO_LARGE)
                if in_quotes:
                    if after_quote:
                        if char == '"':
                            field_chars += 1
                            after_quote = False
                        elif char == ",":
                            in_quotes = False
                            after_quote = False
                            at_field_start = True
                            field_chars = 0
                            columns += 1
                        elif char in "\r\n":
                            in_quotes = False
                            after_quote = False
                            if char == "\r":
                                following = text.read(1)
                                if following == "\n":
                                    buffer.append(following)
                                    record_chars += 1
                                    record_bytes += 1
                                    if (
                                        record_chars > limits.max_record_chars
                                        or record_bytes > limits.max_record_bytes
                                    ):
                                        raise CsvConversionError(
                                            CsvConversionErrorCode.RECORD_TOO_LARGE
                                        )
                                elif following:
                                    pending = following
                            yield "".join(buffer)
                            break
                        else:
                            raise CsvConversionError(CsvConversionErrorCode.INVALID_CSV)
                    elif char == '"':
                        after_quote = True
                    else:
                        field_chars += 1
                elif char == '"' and at_field_start:
                    in_quotes = True
                    at_field_start = False
                elif char == ",":
                    columns += 1
                    field_chars = 0
                    at_field_start = True
                elif char in "\r\n":
                    if char == "\r":
                        following = text.read(1)
                        if following == "\n":
                            buffer.append(following)
                            record_chars += 1
                            record_bytes += 1
                            if (
                                record_chars > limits.max_record_chars
                                or record_bytes > limits.max_record_bytes
                            ):
                                raise CsvConversionError(CsvConversionErrorCode.RECORD_TOO_LARGE)
                        elif following:
                            pending = following
                    yield "".join(buffer)
                    break
                else:
                    field_chars += 1
                    at_field_start = False
                if columns > limits.max_columns:
                    raise CsvConversionError(CsvConversionErrorCode.TOO_MANY_COLUMNS)
                if field_chars > limits.max_field_chars:
                    raise CsvConversionError(CsvConversionErrorCode.FIELD_TOO_LARGE)
    finally:
        text.detach()


def _parse_record(record: str) -> list[str]:
    rows = list(csv.reader([record], strict=True))
    if len(rows) != 1:
        raise CsvConversionError(CsvConversionErrorCode.INVALID_CSV)
    return rows[0]


def _check_row(row: list[str], columns: int) -> None:
    if not row or all(value == "" for value in row):
        raise CsvConversionError(CsvConversionErrorCode.EMPTY_RECORD)
    if len(row) != columns:
        raise CsvConversionError(CsvConversionErrorCode.ROW_WIDTH_MISMATCH)


def _detect_source_encoding(stream: BinaryIO, limits: CsvConversionLimits) -> SourceEncoding:
    """Match one bounded exact header, independent of CLI claims or locale."""
    stream.seek(0)
    prefix = stream.read(4)
    candidates: tuple[SourceEncoding, ...]
    if prefix.startswith(codecs.BOM_UTF8):
        candidates = ("utf-8-sig",)
    elif prefix.startswith(
        (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE, codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)
    ):
        raise CsvConversionError(CsvConversionErrorCode.INVALID_ENCODING)
    else:
        candidates = ("utf-8", "gb18030")
    matches: list[SourceEncoding] = []
    failures: list[CsvConversionErrorCode] = []
    with _CSV_LIMIT_LOCK:
        previous_limit = csv.field_size_limit()
        csv.field_size_limit(limits.max_field_chars)
        try:
            for candidate in candidates:
                records = _bounded_records(stream, limits, candidate)
                try:
                    if tuple(_parse_record(next(records))) == CARD_ORDER2_COLUMNS:
                        matches.append(candidate)
                    else:
                        failures.append(CsvConversionErrorCode.SCHEMA_MISMATCH)
                except StopIteration:
                    failures.append(CsvConversionErrorCode.SCHEMA_MISMATCH)
                except UnicodeError:
                    failures.append(CsvConversionErrorCode.INVALID_ENCODING)
                except csv.Error:
                    failures.append(CsvConversionErrorCode.INVALID_CSV)
                except CsvConversionError as error:
                    failures.append(error.code)
                finally:
                    records.close()
        finally:
            csv.field_size_limit(previous_limit)
    if len(matches) != 1:
        # Preserve actionable bounds/schema errors when no header matched. No
        # exception or rejected header text crosses the source boundary.
        code = (
            next(
                (code for code in failures if code is not CsvConversionErrorCode.INVALID_ENCODING),
                CsvConversionErrorCode.INVALID_ENCODING,
            )
            if not matches
            else CsvConversionErrorCode.INVALID_ENCODING
        )
        raise CsvConversionError(code)
    return matches[0]


class _BudgetedUtf8Writer:
    """CSV text sink charging encoded bytes before any binary stream effect."""

    def __init__(self, target: BinaryIO, before_write: Callable[[int], None]) -> None:
        self.target, self.before_write = target, before_write

    def write(self, text: str) -> int:
        data = text.encode("utf-8", errors="strict")
        self.before_write(len(data))
        self.target.write(data)
        return len(text)

    def flush(self) -> None:
        self.target.flush()

    def detach(self) -> BinaryIO:
        return self.target


def _convert_stream(
    source: BinaryIO,
    destination: BinaryIO,
    columns: tuple[str, ...],
    limits: CsvConversionLimits,
    source_encoding: SourceEncoding,
    *,
    legacy_bom: bool = False,
    before_write: Callable[[int], None] | None = None,
) -> int:
    text_destination = (
        io.TextIOWrapper(destination, encoding="utf-8", errors="strict", newline="")
        if before_write is None
        else _BudgetedUtf8Writer(destination, before_write)
    )
    records = _bounded_records(source, limits, source_encoding)
    try:
        with _CSV_LIMIT_LOCK:
            previous_limit = csv.field_size_limit()
            csv.field_size_limit(limits.max_field_chars)
            try:
                try:
                    header = _parse_record(next(records))
                except StopIteration:
                    raise CsvConversionError(CsvConversionErrorCode.SCHEMA_MISMATCH) from None
                if legacy_bom and header and header[0].startswith("\ufeff"):
                    header[0] = header[0][1:]
                if tuple(header) != columns:
                    raise CsvConversionError(CsvConversionErrorCode.SCHEMA_MISMATCH)
                writer = csv.writer(
                    text_destination, lineterminator="\n", quoting=csv.QUOTE_MINIMAL
                )
                writer.writerow(header)
                text_destination.flush()
                if destination.tell() > limits.max_canonical_bytes:
                    raise CsvConversionError(CsvConversionErrorCode.OUTPUT_TOO_LARGE)
                parsed_rows = 0
                for record in records:
                    row = _parse_record(record)
                    _check_row(row, len(columns))
                    writer.writerow(row)
                    text_destination.flush()
                    if destination.tell() > limits.max_canonical_bytes:
                        raise CsvConversionError(CsvConversionErrorCode.OUTPUT_TOO_LARGE)
                    parsed_rows += 1
                return parsed_rows
            finally:
                csv.field_size_limit(previous_limit)
    finally:
        records.close()
        text_destination.detach()


def _atomic_publish_no_replace(temp_path: Path, output: Path, parent: _OutputParentGuard) -> None:
    if os.name == "nt":
        from ctypes import wintypes

        move_file = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
        move_file.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
        move_file.restype = wintypes.BOOL
        if not move_file(str(temp_path), str(output), 0x00000008):
            error = ctypes.get_last_error()
            if error in {80, 183}:
                raise FileExistsError
            raise OSError(error, "atomic publication failed")
        return
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise OSError("atomic no-replace publication unavailable")
    renameat2.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    renameat2.restype = ctypes.c_int
    if (
        renameat2(
            parent.handle,
            os.fsencode(temp_path.name),
            parent.handle,
            os.fsencode(output.name),
            1,
        )
        != 0
    ):
        error = ctypes.get_errno()
        if error == 17:
            raise FileExistsError
        raise OSError(error, "atomic publication failed")


def _hold_output_parent(path: Path) -> _OutputParentGuard:
    if os.name == "nt":
        return _OutputParentGuard(path, _create_windows_handle(path, directory=True))
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    handle = os.open(path, flags)
    try:
        opened = os.fstat(handle)
        named = path.stat(follow_symlinks=False)
        if not stat.S_ISDIR(named.st_mode) or (opened.st_dev, opened.st_ino) != (
            named.st_dev,
            named.st_ino,
        ):
            raise OSError("output parent identity mismatch")
        return _OutputParentGuard(path, handle)
    except BaseException:
        os.close(handle)
        raise


def _create_private_output_chain(root: Path, parent: Path) -> None:
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(root, 0o700)
    current = root
    for part in parent.relative_to(root).parts:
        current /= part
        current.mkdir(mode=0o700, exist_ok=True)
        os.chmod(current, 0o700)


def _output_exists(parent: _OutputParentGuard, name: str) -> bool:
    if os.name == "nt":
        return (parent.path / name).exists()
    try:
        os.stat(name, dir_fd=parent.handle, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def _assert_output_parent_identity(parent: _OutputParentGuard) -> None:
    if os.name == "nt":
        return
    try:
        opened = os.fstat(parent.handle)
        named = parent.path.stat(follow_symlinks=False)
    except OSError:
        raise CsvConversionError(CsvConversionErrorCode.UNSAFE_OUTPUT_PATH) from None
    if not stat.S_ISDIR(named.st_mode) or (opened.st_dev, opened.st_ino) != (
        named.st_dev,
        named.st_ino,
    ):
        raise CsvConversionError(CsvConversionErrorCode.UNSAFE_OUTPUT_PATH)


def _create_output_temp(
    parent: _OutputParentGuard, *, prefix: str = ".cardbi-canonical-"
) -> tuple[int, Path]:
    if os.name == "nt":
        import msvcrt
        from ctypes import wintypes

        create = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
        create.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        )
        create.restype = wintypes.HANDLE
        for _ in range(16):
            path = parent.path / f"{prefix}{secrets.token_hex(16)}"
            handle = create(str(path), 0xC0000000, 0x00000007, None, 1, 0x00000080, None)
            if handle != wintypes.HANDLE(-1).value:
                try:
                    return msvcrt.open_osfhandle(int(handle), os.O_RDWR | os.O_BINARY), path
                except BaseException:
                    _close_windows_handle(int(handle))
                    raise
            if ctypes.get_last_error() not in {80, 183}:
                raise ctypes.WinError(ctypes.get_last_error())
        raise OSError("unable to allocate output temporary file")
    for _ in range(16):
        name = f"{prefix}{secrets.token_hex(16)}"
        try:
            fd = os.open(
                name,
                os.O_RDWR | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=parent.handle,
            )
            return fd, parent.path / name
        except FileExistsError:
            continue
    raise OSError("unable to allocate output temporary file")


def _copy_snapshot_bytes(
    source: BinaryIO, target: BinaryIO, *, before_write: Callable[[int], None] | None = None
) -> None:
    source.seek(0)
    while chunk := source.read(_HASH_CHUNK_BYTES):
        if before_write is not None:
            before_write(len(chunk))
        target.write(chunk)


def _flush_copy(target: BinaryIO) -> None:
    target.flush()


def _verify_copy(target: BinaryIO, expected_size: int, expected_digest: str) -> None:
    size, digest = _hash_stream(target)
    if size != expected_size or digest != expected_digest:
        raise CsvConversionError(CsvConversionErrorCode.SOURCE_CHANGED)


def _sync_directory(parent: _OutputParentGuard) -> None:
    if os.name != "nt":
        os.fsync(parent.handle)


def _retain_publication_identity(path: Path, staged_stream: BinaryIO) -> BinaryIO:
    if os.name != "nt":
        return staged_stream
    import msvcrt

    handle = _create_windows_handle(path, share_delete=True)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _close_windows_handle(handle)
        raise
    staged_stream.close()
    return os.fdopen(fd, "rb", closefd=True)


def _recover_exact_published_copy(
    destination: Path, expected_size: int, expected_digest: str
) -> CopiedSourceEvidence:
    """Confirm an existing immutable copy without replacing or deleting it."""
    try:
        published = _open_guarded_source(destination)
        try:
            actual_size, actual_digest = _hash_stream(published.stream)
            _assert_source_stable(published)
        finally:
            published.close()
    except OSError, CsvConversionError:
        raise CsvConversionError(CsvConversionErrorCode.OUTPUT_COLLISION) from None
    if actual_size != expected_size or actual_digest != expected_digest:
        raise CsvConversionError(CsvConversionErrorCode.OUTPUT_COLLISION)
    return CopiedSourceEvidence(expected_size, expected_digest)


def _copy_retained_source(
    guard: _SourceGuard,
    destination: Path,
    expected_size: int,
    expected_digest: str,
    *,
    before_write: Callable[[int], None] | None = None,
) -> CopiedSourceEvidence:
    temp_path: Path | None = None
    parent: _OutputParentGuard | None = None
    published_stream: BinaryIO | None = None
    orphan: StagingOrphanIdentity | None = None
    atomic_entered = False
    try:
        retained_size, retained_digest = _hash_stream(guard.stream)
        if retained_size != expected_size or retained_digest != expected_digest:
            raise CsvConversionError(CsvConversionErrorCode.SOURCE_CHANGED)
        parent = _hold_output_parent(destination.parent)
        if _output_exists(parent, destination.name):
            return _recover_exact_published_copy(destination, expected_size, expected_digest)
        fd, temp_path = _create_output_temp(parent, prefix=".cardbi-copy-")
        published_stream = os.fdopen(fd, "w+b")
        created = os.fstat(published_stream.fileno())
        orphan = StagingOrphanIdentity(temp_path.name, created.st_dev, created.st_ino)
        if before_write is None:
            _copy_snapshot_bytes(guard.stream, published_stream)
        else:
            _copy_snapshot_bytes(guard.stream, published_stream, before_write=before_write)
        _flush_copy(published_stream)
        os.fsync(published_stream.fileno())
        _verify_copy(published_stream, expected_size, expected_digest)
        _assert_output_parent_identity(parent)
        published_stream = _retain_publication_identity(temp_path, published_stream)
        try:
            atomic_entered = True
            _atomic_publish_no_replace(temp_path, destination, parent)
        except FileExistsError:
            return _recover_exact_published_copy(destination, expected_size, expected_digest)
        except OSError:
            raise CsvConversionError(
                CsvConversionErrorCode.PUBLICATION_INDETERMINATE, orphan=orphan
            ) from None
        temp_path = None
        try:
            _assert_output_parent_identity(parent)
            _sync_directory(parent)
        except OSError, CsvConversionError:
            raise CsvConversionError(
                CsvConversionErrorCode.PUBLICATION_INDETERMINATE, orphan=orphan
            ) from None
        return CopiedSourceEvidence(expected_size, expected_digest)
    except CsvConversionError as error:
        if orphan is not None and error.orphan is None:
            raise CsvConversionError(error.code, orphan=orphan) from None
        raise
    except OSError:
        raise CsvConversionError(
            CsvConversionErrorCode.PUBLICATION_INDETERMINATE
            if atomic_entered
            else CsvConversionErrorCode.OUTPUT_FAILED,
            orphan=orphan,
        ) from None
    finally:
        if parent is not None:
            parent.close()
        if published_stream is not None:
            published_stream.close()


def _create_canonical_candidate(
    parent: _OutputParentGuard,
) -> tuple[BinaryIO, Path, str]:
    directory_name = f".cardbi-canonical-evidence-{secrets.token_hex(8)}"
    directory = parent.path / directory_name
    if os.name == "nt":
        directory.mkdir(mode=0o700, parents=False, exist_ok=False)
    else:
        os.mkdir(directory_name, mode=0o700, dir_fd=parent.handle)
    path = directory / f"canonical-{secrets.token_hex(16)}.csv"
    relative_name = f"{directory_name}/{path.name}"
    try:
        if os.name == "nt":
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        else:
            fd = os.open(
                relative_name,
                os.O_RDWR | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=parent.handle,
            )
        return os.fdopen(fd, "w+b", closefd=True), path, directory_name
    except BaseException:
        if os.name == "nt":
            directory.rmdir()
        else:
            os.rmdir(directory_name, dir_fd=parent.handle)
        raise


def _retain_canonical_candidate(
    parent: _OutputParentGuard, path: Path, directory_name: str
) -> _SourceGuard:
    relative_name = f"{directory_name}/{path.name}"
    if os.name == "nt":
        os.chmod(path, stat.S_IREAD)
        retained = _open_guarded_source(path)
        retained._cleanup = True
        return retained
    read_fd = os.open(
        relative_name,
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
        dir_fd=parent.handle,
    )
    retained = _SourceGuard(None, os.fdopen(read_fd, "rb", closefd=True))
    try:
        os.unlink(relative_name, dir_fd=parent.handle)
        os.rmdir(directory_name, dir_fd=parent.handle)
    except BaseException:
        retained.close()
        raise
    return retained


def _remove_canonical_candidate(
    parent: _OutputParentGuard, path: Path, directory_name: str
) -> None:
    try:
        if os.name == "nt":
            os.chmod(path, stat.S_IWRITE)
            path.unlink(missing_ok=True)
            path.parent.rmdir()
        else:
            try:
                os.unlink(f"{directory_name}/{path.name}", dir_fd=parent.handle)
            except FileNotFoundError:
                pass
            os.rmdir(directory_name, dir_fd=parent.handle)
    except OSError:
        pass


def canonicalize_smartbi_csv(
    source_path: Path,
    columns: tuple[str, ...],
    expected_rows: int,
    *,
    limits: CsvConversionLimits = CsvConversionLimits(),
    private_candidate_root: Path,
    encoding_contract: str = "exact-card-order2-header-detect-v1",
    reserved_output: ReservedOutput | None = None,
    before_write: Callable[[int], None] | None = None,
) -> CanonicalCsvEvidence:
    """Detect one exact-header encoding and retain original/canonical snapshots."""
    if encoding_contract != "exact-card-order2-header-detect-v1":
        raise CsvConversionError(CsvConversionErrorCode.INVALID_ENCODING)
    return _canonicalize_csv(
        source_path,
        columns,
        expected_rows,
        limits=limits,
        private_candidate_root=private_candidate_root,
        reserved_output=reserved_output,
        before_write=before_write,
    )


def canonicalize_gb18030_csv(
    source_path: Path,
    columns: tuple[str, ...],
    expected_rows: int,
    *,
    limits: CsvConversionLimits = CsvConversionLimits(),
    private_candidate_root: Path,
) -> CanonicalCsvEvidence:
    """Historical V1 fixture/replay support; never used by managed acquisition.

    Preserve the old GB18030 semantics without relabelling historical evidence.
    Current acquisition always uses ``canonicalize_smartbi_csv``.
    """
    return _canonicalize_csv(
        source_path,
        columns,
        expected_rows,
        limits=limits,
        private_candidate_root=private_candidate_root,
        source_encoding="gb18030",
    )


def _canonicalize_csv(
    source_path: Path,
    columns: tuple[str, ...],
    expected_rows: int,
    *,
    limits: CsvConversionLimits,
    private_candidate_root: Path,
    source_encoding: SourceEncoding | None = None,
    reserved_output: ReservedOutput | None = None,
    before_write: Callable[[int], None] | None = None,
) -> CanonicalCsvEvidence:
    """Retain private source and UTF-8 candidates; callers publish via returned evidence."""
    source, root = _validate_request(
        source_path, columns, expected_rows, limits, private_candidate_root
    )
    guard: _SourceGuard | None = None
    canonical_guard: _SourceGuard | None = None
    parent_guard: _OutputParentGuard | None = None
    candidate_path: Path | None = None
    candidate_directory: str | None = None
    destination: BinaryIO | None = None
    try:
        _create_private_output_chain(root, root)
        parent_guard = _hold_output_parent(root)
        if reserved_output is None:
            guard, source_size, source_digest = _acquire_source_snapshot(
                source, parent_guard, limits.max_source_bytes, before_write=before_write
            )
        else:
            guard, source_size, source_digest = _acquire_source_snapshot(
                source,
                parent_guard,
                limits.max_source_bytes,
                reserved_output,
                before_write=before_write,
            )
        legacy_bom = source_encoding is not None
        detected_encoding = source_encoding or _detect_source_encoding(guard.stream, limits)
        destination, candidate_path, candidate_directory = _create_canonical_candidate(parent_guard)
        with destination:
            try:
                parsed_rows = _convert_stream(
                    guard.stream,
                    destination,
                    columns,
                    limits,
                    detected_encoding,
                    legacy_bom=legacy_bom,
                    before_write=before_write,
                )
            except UnicodeError:
                raise CsvConversionError(CsvConversionErrorCode.INVALID_ENCODING) from None
            except csv.Error:
                raise CsvConversionError(CsvConversionErrorCode.INVALID_CSV) from None
            if parsed_rows != expected_rows:
                raise CsvConversionError(CsvConversionErrorCode.ROW_COUNT_MISMATCH)
            destination.flush()
            os.fsync(destination.fileno())
            canonical_size, canonical_digest = _hash_stream(destination)
        destination = None
        canonical_guard = _retain_canonical_candidate(
            parent_guard, candidate_path, candidate_directory
        )
        candidate_path = None
        candidate_directory = None
        retained_canonical_size, retained_canonical_digest = _hash_stream(canonical_guard.stream)
        if (
            retained_canonical_size != canonical_size
            or retained_canonical_digest != canonical_digest
        ):
            raise CsvConversionError(CsvConversionErrorCode.SOURCE_CHANGED)
        post_size, post_digest = _hash_stream(guard.stream)
        if post_size != source_size or post_digest != source_digest:
            raise CsvConversionError(CsvConversionErrorCode.SOURCE_CHANGED)
        evidence = CanonicalCsvEvidence(
            source_file_size=source_size,
            source_sha256=source_digest,
            canonical_file_size=canonical_size,
            canonical_sha256=canonical_digest,
            columns=columns,
            parsed_rows=parsed_rows,
            source_encoding=detected_encoding,
            _max_field_chars=limits.max_field_chars,
            _source_guard=guard,
            _canonical_guard=canonical_guard,
        )
        _assert_output_parent_identity(parent_guard)
        guard = None
        canonical_guard = None
        return evidence
    except CsvConversionError:
        raise
    except OSError:
        raise CsvConversionError(CsvConversionErrorCode.OUTPUT_FAILED) from None
    finally:
        if guard is not None:
            guard.close()
        if canonical_guard is not None:
            canonical_guard.close()
        if destination is not None:
            destination.close()
        if (
            candidate_path is not None
            and candidate_directory is not None
            and parent_guard is not None
        ):
            _remove_canonical_candidate(parent_guard, candidate_path, candidate_directory)
        if parent_guard is not None:
            parent_guard.close()
