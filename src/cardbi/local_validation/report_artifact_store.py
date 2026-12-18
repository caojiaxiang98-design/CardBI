"""Protected immutable report files; staging is never DB publication authority."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import stat
from threading import Lock
from typing import Any, BinaryIO

from cardbi.connector.smartbi.runner import _open_executable_lease
from cardbi.contracts.report_input import (
    SafeCode,
    SnapshotContractError,
    _canonical,
    _digest,
    _reject,
    _utc,
    _wire,
)
from cardbi.local_validation.report_artifacts import (
    MAX_ARTIFACT_BYTES,
    HeldLocalReportArtifact,
    LocalReportArtifactMetadata,
    LocalReportArtifactReader,
    LocalReportArtifactStore,
)
from cardbi.local_validation.settings import LocalReportReadSettings, LocalSettings
from cardbi.local_validation.storage import (
    AclReader,
    FreeBytesReader,
    LocalStorageError,
    _capacity,
    _free_bytes,
    _hold_directories,
    _metadata,
    _no_links,
    _require_acl,
    _storage_boundary,
    read_local_acl,
)

_VERSION = "cardbi.local-report-artifact.v1"
_COMPLETE_VERSION = "cardbi.local-report-artifact-complete.v1"
_META_LIMIT = 16384
_CHUNK_BYTES = 65536
_WRITE_LOCK = Lock()  # process-local only; coordinator fencing/one Worker remains required
_NAMES = frozenset({"payload.bin", "metadata.json", "complete.json"})


def _closed(failure: Exception, default: SafeCode) -> SnapshotContractError:
    if isinstance(failure, LocalStorageError):
        return SnapshotContractError(
            SafeCode.LIMIT_EXCEEDED
            if str(failure) == "LOCAL_STORAGE_LIMIT_EXCEEDED"
            else SafeCode.MISSING_EVIDENCE
        )
    return SnapshotContractError(default)


def _key(artifact_id: str) -> str:
    _digest(artifact_id)
    return "artifact-" + artifact_id


def _metadata_bytes(metadata: LocalReportArtifactMetadata) -> bytes:
    return _canonical({"version": _VERSION, "metadata": _wire(metadata)})


def _marker(metadata: LocalReportArtifactMetadata, encoded: bytes) -> bytes:
    return _canonical(
        {
            "version": _COMPLETE_VERSION,
            "metadata_sha256": hashlib.sha256(encoded).hexdigest(),
            "content_sha256": metadata.content_sha256,
            "size_bytes": metadata.size_bytes,
        }
    )


def _decode_metadata(data: bytes) -> LocalReportArtifactMetadata:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                _reject()
            result[key] = value
        return result

    try:
        value = json.loads(data, object_pairs_hook=unique)
        raw = value["metadata"]
        metadata = LocalReportArtifactMetadata(
            **{
                **raw,
                "created_at_utc": datetime.fromisoformat(raw["created_at_utc"]),
                "expires_at_utc": datetime.fromisoformat(raw["expires_at_utc"]),
            }
        )
        if _metadata_bytes(metadata) != data:
            _reject()
        return metadata
    except Exception:
        pass
    raise SnapshotContractError(SafeCode.INVALID_CONTRACT) from None


def _hash(stream: BinaryIO, limit: int) -> str:
    position = stream.tell()
    try:
        stream.seek(0)
        digest = hashlib.sha256()
        remaining = limit + 1
        while remaining and (chunk := stream.read(min(_CHUNK_BYTES, remaining))):
            remaining -= len(chunk)
            digest.update(chunk)
        if remaining == 0:
            _reject(SafeCode.LIMIT_EXCEEDED)
        return digest.hexdigest()
    finally:
        stream.seek(position)


@dataclass(frozen=True, slots=True, repr=False)
class _File:
    path: Path
    stream: BinaryIO
    details: tuple[int, ...]
    acl_sha256: str
    sha256: str
    limit: int

    def check(self, reader: AclReader) -> None:
        _no_links(self.path)
        opened = os.fstat(self.stream.fileno())
        if (
            _metadata(self.path) != self.details
            or (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)
            != self.details[:4]
            or opened.st_nlink != 1
            or _require_acl(self.path, reader).acl_sha256 != self.acl_sha256
            or _hash(self.stream, self.limit) != self.sha256
        ):
            _reject(SafeCode.DIGEST_MISMATCH)


def _open_file(path: Path, limit: int, reader: AclReader, stack: ExitStack) -> _File:
    _no_links(path)
    before = _metadata(path)
    if not stat.S_ISREG(before[5]) or before[6] != 1 or not 0 < before[2] <= limit:
        _reject(SafeCode.MISSING_EVIDENCE)
    acl = _require_acl(path, reader)
    stream = stack.enter_context(_open_executable_lease(path))
    result = _File(path, stream, before, acl.acl_sha256, _hash(stream, limit), limit)
    result.check(reader)
    return result


@dataclass(slots=True, repr=False)
class _Headroom:
    settings: LocalSettings
    reader: AclReader
    free: FreeBytesReader
    remaining: int

    def check(self) -> None:
        _, available = _capacity(self.settings, self.reader, self.free, reserve=self.remaining)
        if available < self.remaining:
            _reject(SafeCode.LIMIT_EXCEEDED)

    def before_write(self, size: int) -> None:
        if type(size) is not int or not 0 <= size <= self.remaining:
            _reject(SafeCode.LIMIT_EXCEEDED)
        self.check()
        self.remaining -= size


def _write(path: Path, content: bytes, reservation: _Headroom) -> None:
    reservation.before_write(0)
    with path.open("xb") as target:
        for offset in range(0, len(content), _CHUNK_BYTES):
            chunk = content[offset : offset + _CHUNK_BYTES]
            reservation.before_write(len(chunk))
            target.write(chunk)
            target.flush()  # next capacity scan must see all previously charged bytes
        os.fsync(target.fileno())


def _publish_marker(pending: Path, complete: Path) -> None:
    if complete.exists():
        _reject(SafeCode.CONFLICTING_VERSION)
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.MoveFileExW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
        kernel.MoveFileExW.restype = wintypes.BOOL
        # WRITE_THROUGH, deliberately NOT REPLACE_EXISTING. Pending was fsynced.
        if not kernel.MoveFileExW(str(pending), str(complete), 0x8):
            raise OSError("LOCAL_ARTIFACT_COMPLETION_FAILED")
    else:
        # Only the exclusive mkdir winner can reach this private directory.
        os.rename(pending, complete)
        for directory in (complete.parent, complete.parent.parent):
            descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)


@dataclass(slots=True, repr=False)
class _Held:
    _metadata: LocalReportArtifactMetadata
    _payload: BinaryIO
    _check: Callable[[], None]
    _active: bool = True

    @property
    def metadata(self) -> LocalReportArtifactMetadata:
        if not self._active:
            _reject(SafeCode.MISSING_EVIDENCE)
        return self._metadata

    def assert_identity(self) -> None:
        try:
            if not self._active:
                _reject(SafeCode.MISSING_EVIDENCE)
            self._check()
        except SnapshotContractError:
            raise
        except Exception as failure:
            raise _closed(failure, SafeCode.MISSING_EVIDENCE) from None

    def read_bytes(self, maximum_bytes: int) -> bytes:
        try:
            if type(maximum_bytes) is not int or maximum_bytes < self.metadata.size_bytes:
                _reject(SafeCode.LIMIT_EXCEEDED)
            self.assert_identity()
            self._payload.seek(0)
            content = self._payload.read(min(maximum_bytes, MAX_ARTIFACT_BYTES) + 1)
            if (
                len(content) != self.metadata.size_bytes
                or hashlib.sha256(content).hexdigest() != self.metadata.content_sha256
            ):
                _reject(SafeCode.DIGEST_MISMATCH)
            self.assert_identity()
            return content
        except SnapshotContractError:
            raise
        except Exception as failure:
            raise _closed(failure, SafeCode.MISSING_EVIDENCE) from None


class _ProtectedArtifactReadBoundary:
    """Single authentication implementation for both read-only and staging callers."""

    def __init__(
        self,
        read_settings: LocalReportReadSettings,
        *,
        acl_reader: AclReader | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        try:
            if type(read_settings) is not LocalReportReadSettings:
                _reject()
            read_settings.__post_init__()
        except Exception:
            raise SnapshotContractError(SafeCode.INVALID_CONTRACT) from None
        self._read_settings = read_settings
        self._reader = read_local_acl if acl_reader is None else acl_reader
        self._clock: Callable[[], datetime] = (
            (lambda: datetime.now(UTC)) if clock is None else clock
        )

    def _current(self, metadata: LocalReportArtifactMetadata) -> None:
        metadata.__post_init__()
        now = self._clock()
        _utc(now)
        if (
            metadata.object_key != _key(metadata.artifact_id)
            or metadata.expires_at_utc
            != metadata.created_at_utc
            + timedelta(days=self._read_settings.policy.data_retention_days)
            or PureWindowsPath(metadata.owner_ref).is_absolute()
            or metadata.owner_ref.startswith("/")
        ):
            _reject(SafeCode.INVALID_CONTRACT)
        if not metadata.created_at_utc <= now < metadata.expires_at_utc:
            _reject(SafeCode.NOT_PUBLISHED)

    @contextmanager
    def _hold_object(self, object_key: str) -> Iterator[_Held]:
        consumer_error: BaseException | None = None
        try:
            with ExitStack() as stack:
                root = self._read_settings.report_root
                path = root / object_key
                guards = _hold_directories((self._read_settings.storage_root, root, path), stack)
                acl_facts = {
                    item: _require_acl(item, self._reader, protected=(item == root)).acl_sha256
                    for item in (self._read_settings.storage_root, root, path)
                }
                meta_file = _open_file(path / "metadata.json", _META_LIMIT, self._reader, stack)
                encoded = meta_file.stream.read(_META_LIMIT + 1)
                metadata = _decode_metadata(encoded)
                self._current(metadata)
                if metadata.object_key != object_key:
                    _reject(SafeCode.INPUT_MISMATCH)
                payload = _open_file(path / "payload.bin", MAX_ARTIFACT_BYTES, self._reader, stack)
                marker = _open_file(path / "complete.json", _META_LIMIT, self._reader, stack)
                if (
                    payload.sha256 != metadata.content_sha256
                    or payload.details[2] != metadata.size_bytes
                    or marker.stream.read(_META_LIMIT + 1) != _marker(metadata, encoded)
                ):
                    _reject(SafeCode.DIGEST_MISMATCH)

                def check() -> None:
                    self._current(metadata)
                    for guard in guards:
                        guard.assert_identity()
                    for item, digest in acl_facts.items():
                        if (
                            _require_acl(item, self._reader, protected=(item == root)).acl_sha256
                            != digest
                        ):
                            _reject(SafeCode.MISSING_EVIDENCE)
                    with os.scandir(path) as entries:
                        names = set()
                        for entry in entries:
                            names.add(entry.name)
                            if len(names) > 3:
                                _reject(SafeCode.INVALID_CONTRACT)
                        if names != _NAMES:
                            _reject(SafeCode.MISSING_EVIDENCE)
                    for file_state in (meta_file, payload, marker):
                        file_state.check(self._reader)

                held = _Held(metadata, payload.stream, check)
                try:
                    held.assert_identity()
                    try:
                        yield held
                    except BaseException as failure:
                        consumer_error = failure
                        raise
                    held.assert_identity()
                finally:
                    held._active = False
        except Exception as failure:
            if consumer_error is not None:
                raise consumer_error from None
            if isinstance(failure, SnapshotContractError):
                raise
            raise _closed(failure, SafeCode.MISSING_EVIDENCE) from None

    @contextmanager
    def hold(self, metadata: LocalReportArtifactMetadata) -> Iterator[HeldLocalReportArtifact]:
        consumer_error: BaseException | None = None
        try:
            self._current(metadata)
            with self._hold_object(metadata.object_key) as held:
                if _canonical(_wire(held.metadata)) != _canonical(_wire(metadata)):
                    _reject(SafeCode.INPUT_MISMATCH)
                try:
                    yield held
                except BaseException as failure:
                    consumer_error = failure
                    raise
        except Exception as failure:
            if consumer_error is not None:
                raise consumer_error from None
            if isinstance(failure, SnapshotContractError):
                raise
            raise _closed(failure, SafeCode.MISSING_EVIDENCE) from None


class ProtectedLocalReportArtifactReader(_ProtectedArtifactReadBoundary, LocalReportArtifactReader):
    """Read-only aggregate holds with no Worker settings, capacity writer or stage API."""


class ProtectedLocalReportArtifactStore(_ProtectedArtifactReadBoundary, LocalReportArtifactStore):
    """Server-keyed protected files; no source, SQL, publication or ACL provisioning."""

    def __init__(
        self,
        settings: LocalSettings,
        *,
        acl_reader: AclReader | None = None,
        free_bytes: FreeBytesReader | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        try:
            settings.__post_init__()
            read_settings = LocalReportReadSettings(
                settings.storage_root, settings.report_root, settings.policy
            )
        except Exception:
            raise SnapshotContractError(SafeCode.INVALID_CONTRACT) from None
        super().__init__(read_settings, acl_reader=acl_reader, clock=clock)
        self.settings = settings
        self._free = _free_bytes if free_bytes is None else free_bytes

    @contextmanager
    def stage(
        self,
        *,
        artifact_id: str,
        kind: str,
        snapshot_id: str,
        owner_ref: str,
        content: bytes,
        created_at_utc: datetime,
    ) -> Iterator[HeldLocalReportArtifact]:
        consumer_error: BaseException | None = None
        try:
            if type(content) is not bytes or not 0 < len(content) <= MAX_ARTIFACT_BYTES:
                _reject(SafeCode.LIMIT_EXCEEDED)
            requested = LocalReportArtifactMetadata(
                artifact_id,
                kind,
                owner_ref,
                snapshot_id,
                _key(artifact_id),
                hashlib.sha256(content).hexdigest(),
                len(content),
                created_at_utc,
                created_at_utc + timedelta(days=self.settings.policy.data_retention_days),
            )
            self._current(requested)
            encoded = _metadata_bytes(requested)
            marker = _marker(requested, encoded)
            if len(encoded) > _META_LIMIT or len(marker) > _META_LIMIT:
                _reject(SafeCode.LIMIT_EXCEEDED)
            with ExitStack() as stack:
                if not _WRITE_LOCK.acquire(timeout=1.0):
                    _reject(SafeCode.PUBLICATION_CONFLICT)
                try:
                    _storage_boundary(self.settings, self._reader, stack)
                    _require_acl(self.settings.report_root, self._reader, protected=True)
                    path = self.settings.report_root / requested.object_key
                    if not path.exists():
                        reservation = _Headroom(
                            self.settings,
                            self._reader,
                            self._free,
                            len(content) + len(encoded) + len(marker),
                        )
                        reservation.check()  # before even creating the per-object directory
                        path.mkdir()
                        _hold_directories((path,), stack)
                        _require_acl(path, self._reader)
                        _write(path / "payload.bin", content, reservation)
                        _write(path / "metadata.json", encoded, reservation)
                        pending = path / "complete.pending"
                        _write(pending, marker, reservation)
                        _publish_marker(pending, path / "complete.json")
                        reservation.check()
                    held = stack.enter_context(self._hold_object(requested.object_key))
                    actual = held.metadata
                    if (
                        actual.artifact_id != artifact_id
                        or actual.kind != kind
                        or actual.snapshot_id != snapshot_id
                        or actual.owner_ref != owner_ref
                        or actual.size_bytes != len(content)
                        or actual.content_sha256 != requested.content_sha256
                    ):
                        _reject(SafeCode.CONFLICTING_VERSION)
                finally:
                    _WRITE_LOCK.release()
                # Release the writer lock BEFORE consumer work/nested receipt staging.
                try:
                    yield held
                except BaseException as failure:
                    consumer_error = failure
                    raise
                held.assert_identity()
        except Exception as failure:
            if consumer_error is not None:
                raise consumer_error from None
            if isinstance(failure, SnapshotContractError):
                raise
            raise _closed(failure, SafeCode.PUBLICATION_FAILED) from None
