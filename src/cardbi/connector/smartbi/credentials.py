"""Path security primitives; legacy plaintext provisioning is retired."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import stat
import subprocess
from typing import ContextManager, Final, Protocol

_PROFILE_DIRECTORY: Final = ".smartbiaic"
_CONFIG_FILE: Final = "config.json"
_REPARSE_POINT: Final = 0x400
RaceHook = Callable[[str], None]
CommandRunner = Callable[..., subprocess.CompletedProcess[bytes]]
_ACL_SCRIPT: Final = r"""
$ErrorActionPreference='Stop'
$path=$env:CARDBI_ACL_PATH
$isDirectory=$env:CARDBI_ACL_KIND -eq 'directory'
$lockDelete=$env:CARDBI_ACL_LOCK -eq 'true'
$sid=[Security.Principal.WindowsIdentity]::GetCurrent().User
$acl=if($isDirectory){
  New-Object Security.AccessControl.DirectorySecurity
}else{New-Object Security.AccessControl.FileSecurity}
$acl.SetAccessRuleProtection($true,$false)
@($acl.Access) | ForEach-Object { [void]$acl.RemoveAccessRuleSpecific($_) }
$inheritance=if($isDirectory){
  [Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit'
}else{[Security.AccessControl.InheritanceFlags]::None}
$rule=New-Object Security.AccessControl.FileSystemAccessRule(
  $sid,[Security.AccessControl.FileSystemRights]::FullControl,$inheritance,
  [Security.AccessControl.PropagationFlags]::None,[Security.AccessControl.AccessControlType]::Allow)
[void]$acl.AddAccessRule($rule)
if($lockDelete){
  $deny=New-Object Security.AccessControl.FileSystemAccessRule(
    $sid,[Security.AccessControl.FileSystemRights]'Delete,DeleteSubdirectoriesAndFiles',
    [Security.AccessControl.AccessControlType]::Deny)
  [void]$acl.AddAccessRule($deny)
}
if($isDirectory){
  [IO.Directory]::SetAccessControl($path,$acl)
}else{[IO.File]::SetAccessControl($path,$acl)}
$verified=Get-Acl -LiteralPath $path
$rules=@($verified.Access)
$allows=@($rules | Where-Object {$_.AccessControlType -eq 'Allow'})
$denies=@($rules | Where-Object {$_.AccessControlType -eq 'Deny'})
if($allows.Count -ne 1 -or $allows[0].IdentityReference.Translate(
  [Security.Principal.SecurityIdentifier]).Value -ne $sid.Value -or
  ($allows[0].FileSystemRights -band [Security.AccessControl.FileSystemRights]::FullControl) -ne
    [Security.AccessControl.FileSystemRights]::FullControl){exit 7}
if($lockDelete){
  if($denies.Count -ne 1 -or ($denies[0].FileSystemRights -band
    [Security.AccessControl.FileSystemRights]::Delete) -eq 0){exit 8}
}elseif($denies.Count -ne 0 -or $rules.Count -ne 1){exit 9}
"""


class CredentialSetupError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class DirectoryLease(Protocol):
    def assert_identity(self) -> None: ...


class PathSecurity(Protocol):
    def restrict_path(self, path: Path, *, directory: bool) -> None: ...

    def hold_directory(self, path: Path, root: Path) -> ContextManager[DirectoryLease]: ...

    def write_new_file(self, lease: DirectoryLease, path: Path, content: bytes) -> None: ...


class _PosixLease:
    def __init__(self, path: Path, root: Path) -> None:
        self._path = path
        self._root = root.resolve(strict=True)
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        self._fd = os.open(path, flags)
        self._identity = (os.fstat(self._fd).st_dev, os.fstat(self._fd).st_ino)

    def assert_identity(self) -> None:
        resolved = self._path.resolve(strict=True)
        resolved.relative_to(self._root)
        metadata = self._path.lstat()
        if stat.S_ISLNK(metadata.st_mode) or (metadata.st_dev, metadata.st_ino) != self._identity:
            raise OSError("untrusted directory")

    def close(self) -> None:
        os.close(self._fd)

    @property
    def descriptor(self) -> int:
        return self._fd


class PosixPathSecurity:
    def restrict_path(self, path: Path, *, directory: bool) -> None:
        os.chmod(path, 0o700 if directory else 0o600)

    @contextmanager
    def hold_directory(self, path: Path, root: Path) -> Iterator[_PosixLease]:
        lease = _PosixLease(path, root)
        try:
            lease.assert_identity()
            yield lease
        finally:
            lease.close()

    def write_new_file(self, lease: DirectoryLease, path: Path, content: bytes) -> None:
        lease.assert_identity()
        if not isinstance(lease, _PosixLease):
            raise OSError("invalid POSIX directory lease")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path.name, flags, 0o600, dir_fd=lease.descriptor)
        try:
            with os.fdopen(descriptor, "wb", closefd=False) as stream:
                stream.write(content)
                stream.flush()
        finally:
            os.close(descriptor)
        self.restrict_path(path, directory=False)


class _WindowsLease:
    def __init__(self, path: Path, root: Path) -> None:
        self._path = path
        self._root = root.resolve(strict=True)
        self._handle = _open_windows_directory(path)
        self._identity = _windows_identity(self._handle)

    def assert_identity(self) -> None:
        self._path.resolve(strict=True).relative_to(self._root)
        metadata = self._path.lstat()
        if getattr(metadata, "st_file_attributes", 0) & _REPARSE_POINT:
            raise OSError("reparse directory rejected")
        if _windows_identity(self._handle) != self._identity:
            raise OSError("untrusted directory")
        named_handle = _open_windows_directory(self._path)
        try:
            if _windows_identity(named_handle) != self._identity:
                raise OSError("untrusted directory")
        finally:
            _close_windows_handle(named_handle)

    def close(self) -> None:
        _close_windows_handle(self._handle)


class WindowsPathSecurity:
    """Apply a current-user-only DACL and hold non-delete-share directory handles."""

    def __init__(
        self, *, command_timeout: float = 10.0, command_runner: CommandRunner | None = None
    ) -> None:
        self._command_timeout = command_timeout
        self._command_runner = command_runner or subprocess.run

    def restrict_path(self, path: Path, *, directory: bool) -> None:
        self._apply_acl(path, directory=directory, lock_delete=False)

    def _apply_acl(self, path: Path, *, directory: bool, lock_delete: bool) -> None:
        environment = {
            name: os.environ[name]
            for name in ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR")
            if name in os.environ
        }
        environment["CARDBI_ACL_PATH"] = str(path)
        environment["CARDBI_ACL_KIND"] = "directory" if directory else "file"
        environment["CARDBI_ACL_LOCK"] = "true" if lock_delete else "false"
        completed = self._command_runner(
            ("powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _ACL_SCRIPT),
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=self._command_timeout,
            check=False,
            env=environment,
        )
        if completed.returncode != 0:
            raise OSError("ACL application or verification failed")

    @contextmanager
    def hold_directory(self, path: Path, root: Path) -> Iterator[_WindowsLease]:
        self._apply_acl(path, directory=True, lock_delete=True)
        lease = _WindowsLease(path, root)
        try:
            lease.assert_identity()
            yield lease
        finally:
            lease.close()
            self._apply_acl(path, directory=True, lock_delete=False)

    def write_new_file(self, lease: DirectoryLease, path: Path, content: bytes) -> None:
        lease.assert_identity()
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_BINARY)
        try:
            with os.fdopen(descriptor, "wb", closefd=False) as stream:
                stream.write(content)
                stream.flush()
        finally:
            os.close(descriptor)
        self.restrict_path(path, directory=False)


def default_path_security() -> PathSecurity:
    return WindowsPathSecurity() if os.name == "nt" else PosixPathSecurity()


@contextmanager
def temporary_cli_home(*_args: object, **_kwargs: object) -> Iterator[Path]:
    """Retired import tombstone: plaintext provisioning can never execute."""
    raise CredentialSetupError("plaintext_profile_retired")
    yield  # pragma: no cover -- contextmanager protocol, deliberately unreachable


@contextmanager
def hold_cli_home(
    cli_home: Path, temp_root: Path, security: PathSecurity | None = None
) -> Iterator[DirectoryLease]:
    selected = security or default_path_security()
    try:
        root = temp_root.resolve(strict=True)
        with selected.hold_directory(root, root) as root_lease:
            root_lease.assert_identity()
            with selected.hold_directory(cli_home, root) as lease:
                lease.assert_identity()
                yield lease
    except OSError, ValueError:
        raise CredentialSetupError("credential_home_untrusted") from None


def validate_cli_home(cli_home: Path, temp_root: Path) -> None:
    with hold_cli_home(cli_home, temp_root):
        pass


class _ByHandleFileInformation(ctypes.Structure):
    _fields_ = [
        ("attributes", wintypes.DWORD),
        ("creation_low", wintypes.DWORD),
        ("creation_high", wintypes.DWORD),
        ("access_low", wintypes.DWORD),
        ("access_high", wintypes.DWORD),
        ("write_low", wintypes.DWORD),
        ("write_high", wintypes.DWORD),
        ("volume", wintypes.DWORD),
        ("size_high", wintypes.DWORD),
        ("size_low", wintypes.DWORD),
        ("links", wintypes.DWORD),
        ("index_high", wintypes.DWORD),
        ("index_low", wintypes.DWORD),
    ]


def _open_windows_directory(path: Path) -> int:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.GetFileInformationByHandle.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(_ByHandleFileInformation),
    )
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.CreateFileW(
        str(path),
        0x80,
        0x00000001,
        None,
        3,
        0x02000000 | 0x00200000,
        None,
    )
    if handle == wintypes.HANDLE(-1).value:
        raise OSError("directory handle open failed")
    info = _ByHandleFileInformation()
    if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        kernel32.CloseHandle(handle)
        raise OSError("directory identity failed")
    if info.attributes & _REPARSE_POINT:
        kernel32.CloseHandle(handle)
        raise OSError("reparse directory rejected")
    return int(handle)


def _windows_identity(handle: int) -> tuple[int, int, int]:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetFileInformationByHandle.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(_ByHandleFileInformation),
    )
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    info = _ByHandleFileInformation()
    if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise OSError("directory identity failed")
    return info.volume, info.index_high, info.index_low


def _close_windows_handle(handle: int) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle(handle)
