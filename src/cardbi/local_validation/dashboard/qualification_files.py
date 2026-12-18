"""Private fixed-name qualification transport; never a report/download artifact."""

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
from hashlib import sha256
import os
from pathlib import Path
import stat
from threading import get_ident
from typing import Protocol
from uuid import uuid4

from cardbi.connector.smartbi.runner import _open_executable_lease
from cardbi.local_validation.storage import (
    AclReader,
    _hold_directories,
    _metadata,
    _no_links,
    _require_acl,
)

LIMIT = 16384


class QualificationUnavailable(ValueError):
    def __init__(self) -> None:
        super().__init__("LOCAL_QUALIFICATION_UNAVAILABLE")


class WriterMutex(Protocol):
    def acquire(self) -> bool: ...
    def release(self) -> None: ...


class NativeQualificationMutex:
    """Distinct native namespace; bounded wait, ownership stays on this thread."""

    def __init__(self, root: Path) -> None:
        key = sha256(str(root).casefold().encode("utf8")).hexdigest()
        self._name = "Global\\CardBI.DashboardQualification." + key
        self._kernel: ctypes.WinDLL | None = None
        self._handle: int | None = None
        self._thread: int | None = None

    def acquire(self) -> bool:
        if os.name != "nt" or self._handle is not None:
            return False
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel.CreateMutexW.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
        kernel.ReleaseMutex.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle: int | None = None
        retained = False
        try:
            handle = kernel.CreateMutexW(None, False, self._name)
            if not handle:
                return False
            status = kernel.WaitForSingleObject(handle, 250)
            if status != 0:
                if status == 0x80:
                    kernel.ReleaseMutex(handle)
                return False
            self._kernel, self._handle, self._thread = kernel, handle, get_ident()
            retained = True
            return True
        except Exception:
            return False
        finally:
            if handle and not retained:
                kernel.CloseHandle(handle)

    def release(self) -> None:
        if self._handle is None:
            return
        if self._thread != get_ident() or self._kernel is None:
            raise QualificationUnavailable()
        kernel, handle = self._kernel, self._handle
        self._kernel, self._handle, self._thread = None, None, None
        released = kernel.ReleaseMutex(handle)
        closed = kernel.CloseHandle(handle)
        if not released or not closed:
            raise QualificationUnavailable()


def _replace(source: Path, target: Path) -> None:
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.MoveFileExW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
        kernel.MoveFileExW.restype = wintypes.BOOL
        if not kernel.MoveFileExW(str(source), str(target), 0x1 | 0x8):
            raise QualificationUnavailable()
    else:
        os.replace(source, target)
        descriptor = os.open(target.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


class QualificationFiles:
    """Inert until used; namespace must already be provisioned and protected."""

    def __init__(self, root: Path, reader: AclReader) -> None:
        self.root, self.child, self.reader = root, root / "dashboard-qualification", reader
        self.path = self.child / "record.json"

    @contextmanager
    def boundary(self) -> Iterator[None]:
        with ExitStack() as stack:
            guards = _hold_directories((self.root, self.child), stack)
            facts = tuple(
                (p, _require_acl(p, self.reader, protected=True)) for p in (self.root, self.child)
            )
            try:
                yield
            finally:
                for guard in guards:
                    guard.assert_identity()
                for path, acl in facts:
                    if _require_acl(path, self.reader, protected=True) != acl:
                        raise QualificationUnavailable()

    def read(self) -> bytes:
        return self.snapshot()[0]

    def snapshot(self) -> tuple[bytes, tuple[object, ...]]:
        with self.boundary():
            _no_links(self.path)
            before = _metadata(self.path)
            if not stat.S_ISREG(before[5]) or before[6] != 1 or not 0 < before[2] <= LIMIT:
                raise QualificationUnavailable()
            acl = _require_acl(self.path, self.reader)
            with _open_executable_lease(self.path) as stream:
                opened = os.fstat(stream.fileno())
                if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != before[:4]:
                    raise QualificationUnavailable()
                content = stream.read(LIMIT + 1)
                if (
                    len(content) != before[2]
                    or _metadata(self.path) != before
                    or os.fstat(stream.fileno()).st_nlink != 1
                    or _require_acl(self.path, self.reader) != acl
                ):
                    raise QualificationUnavailable()
                identity = (
                    before,
                    acl.acl_sha256,
                    *(
                        (
                            _metadata(path)[:2],
                            _require_acl(path, self.reader, protected=True).acl_sha256,
                        )
                        for path in (self.root, self.child)
                    ),
                )
                return content, identity

    def write(self, content: bytes) -> None:
        if type(content) is not bytes or not 0 < len(content) <= LIMIT:
            raise QualificationUnavailable()
        with self.boundary():
            pending = self.child / (uuid4().hex + ".pending")
            try:
                if self.path.exists():
                    self.read()  # never replace a link/unsafe existing object
                with pending.open("xb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                before = _metadata(pending)
                if before[6] != 1 or not stat.S_ISREG(before[5]):
                    raise QualificationUnavailable()
                acl = _require_acl(pending, self.reader)
                if _metadata(pending) != before:
                    raise QualificationUnavailable()
                _replace(pending, self.path)
                after = _metadata(self.path)
                if after[:4] != before[:4] or _require_acl(self.path, self.reader) != acl:
                    raise QualificationUnavailable()
                if self.read() != content:
                    raise QualificationUnavailable()
            finally:
                # Only this invocation's random exclusive staging file is owned here.
                if pending.exists():
                    pending.unlink()
