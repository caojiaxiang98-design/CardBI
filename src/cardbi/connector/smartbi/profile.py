"""Read-free binding to an existing CLI-created encrypted profile home."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from enum import Enum
import os
from pathlib import Path
import re
import stat
from typing import Any, Protocol

from cardbi.connector.smartbi.capability import SmartBiProfileMode
from cardbi.connector.smartbi.credentials import _PosixLease, _WindowsLease

_PROFILE_CONTRACT = "cli-existing-encrypted-profile-v1"
_ACCOUNT_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
AclVerifier = Callable[[Path], bool]
ConfigAclVerifier = Callable[[Path, Path], bool]
_SUPPORTED_PARENT_ALLOW_ACE_FLAGS = frozenset(
    {
        0x0,
        0x1,
        0x2,
        0x3,
        0x5,
        0x6,
        0x7,
        0x9,
        0xA,
        0xB,
        0xD,
        0xE,
        0xF,
    }
)


class AclOwnership(Enum):
    CURRENT = "current"
    TRUSTED_SYSTEM = "trusted-system"


def _is_home_traversal_grant(trustee: str, mask: int, flags: int) -> bool:
    """Narrow capability traversal evidence; only personal HOME may consume it."""
    return (
        re.fullmatch(r"S-1-15-3-65536-(?:[0-9]+-)*[0-9]+", trustee) is not None
        and type(mask) is int
        and 0 < mask <= 0x100020
        and mask & ~0x100020 == 0
        and type(flags) is int
        and flags in (0, 0x10)
    )


@dataclass(frozen=True)
class _WindowsAclEvidence:
    protected: bool
    # "owner" labels the current process user, independently of the object owner.
    grants: tuple[tuple[str, int, int], ...] = field(repr=False)
    ownership: AclOwnership = AclOwnership.CURRENT
    home_traversal_grants: tuple[tuple[str, int, int], ...] = field(default=(), repr=False)


def _has_owner_read(evidence: _WindowsAclEvidence) -> bool:
    """Require effective read grants for the current process user."""
    return any(
        trustee == "owner" and mask & 0x120089 == 0x120089 and not flags & 0x8
        for trustee, mask, flags in evidence.grants
    )


class ProfileBindingError(ValueError):
    """Safe failure for an untrusted existing profile boundary."""


class _Lease(Protocol):
    def assert_identity(self) -> None: ...
    def close(self) -> None: ...


def _reject_linked_directory(path: Path) -> None:
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        details = current.lstat()
        if (
            not stat.S_ISDIR(details.st_mode)
            or stat.S_ISLNK(details.st_mode)
            or int(getattr(details, "st_file_attributes", 0)) & 0x400
        ):
            raise ValueError("profile path untrusted")


def _default_acl_verifier(path: Path) -> bool:
    if os.name == "nt":
        return _windows_acl_verifier(path)
    details = path.stat(follow_symlinks=False)
    return details.st_uid == getattr(os, "geteuid")() and details.st_mode & 0o077 == 0


def _windows_acl_verifier(path: Path) -> bool:
    """Require a protected DACL owned by this process identity with no broad grants."""
    evidence = _read_windows_acl(path)
    return (
        evidence is not None
        and evidence.ownership is AclOwnership.CURRENT
        and not evidence.home_traversal_grants
        and evidence.protected
        and _has_owner_read(evidence)
    )


def _default_config_acl_verifier(path: Path, protected_parent: Path) -> bool:
    if os.name == "nt":
        return _windows_config_acl_verifier(path, protected_parent)
    return _default_acl_verifier(path)


def _windows_config_acl_verifier(path: Path, protected_parent: Path) -> bool:
    """Verify the file DACL, including inheritance from its protected direct parent."""
    if path.parent != protected_parent:
        return False
    parent = _read_windows_acl(protected_parent)
    evidence = _read_windows_acl(path)
    if (
        parent is None
        or parent.ownership is not AclOwnership.CURRENT
        or parent.home_traversal_grants
        or not parent.protected
        or not _has_owner_read(parent)
        or any(flags not in _SUPPORTED_PARENT_ALLOW_ACE_FLAGS for _, _, flags in parent.grants)
        or evidence is None
        or evidence.ownership is not AclOwnership.CURRENT
        or evidence.home_traversal_grants
        or not _has_owner_read(evidence)
    ):
        return False
    if evidence.protected:
        return True
    # Files inherit ObjectInherit ACEs, with propagation flags replaced by Inherited.
    expected = sorted(
        (trustee, _file_inherited_mask(mask), 0x10)
        for trustee, mask, flags in parent.grants
        if flags & 0x1
    )
    inherited = sorted(grant for grant in evidence.grants if grant[2] & 0x10)
    return (
        bool(expected)
        and inherited == expected
        and all(flags in (0, 0x10) for _, _, flags in evidence.grants)
    )


def _file_inherited_mask(mask: int) -> int:
    """Map Windows generic rights to file rights when comparing inherited ACEs."""
    mapped = mask & 0x0FFFFFFF
    for generic, specific in (
        (0x80000000, 0x120089),
        (0x40000000, 0x120116),
        (0x20000000, 0x1200A0),
        (0x10000000, 0x1F01FF),
    ):
        if mask & generic:
            mapped |= specific
    return mapped


def _read_windows_acl(path: Path) -> _WindowsAclEvidence | None:
    """Read typed owner/DACL metadata; consumers must apply their ownership policy."""
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security_descriptor = ctypes.c_void_p()
    owner = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    token = wintypes.HANDLE()
    try:
        advapi.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        advapi.EqualSid.restype = wintypes.BOOL
        advapi.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
        advapi.GetAce.restype = wintypes.BOOL
        advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
        advapi.ConvertSidToStringSidW.restype = wintypes.BOOL
        advapi.GetSecurityDescriptorControl.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.WORD),
            ctypes.POINTER(wintypes.DWORD),
        ]
        advapi.GetSecurityDescriptorControl.restype = wintypes.BOOL
        advapi.OpenProcessToken.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        advapi.OpenProcessToken.restype = wintypes.BOOL
        advapi.GetTokenInformation.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        advapi.GetTokenInformation.restype = wintypes.BOOL
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        advapi.GetNamedSecurityInfoW.argtypes = [
            wintypes.LPWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        advapi.GetNamedSecurityInfoW.restype = wintypes.DWORD
        if (
            advapi.GetNamedSecurityInfoW(
                str(path),
                1,
                0x5,
                ctypes.byref(owner),
                None,
                ctypes.byref(dacl),
                None,
                ctypes.byref(security_descriptor),
            )
            != 0
            or not dacl
        ):
            return None
        control = wintypes.WORD()
        revision = wintypes.DWORD()
        if not advapi.GetSecurityDescriptorControl(
            security_descriptor, ctypes.byref(control), ctypes.byref(revision)
        ):
            return None
        if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
            return None
        needed = wintypes.DWORD()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
        if not needed.value or needed.value > 4096:
            return None
        token_user = ctypes.create_string_buffer(needed.value)
        if not advapi.GetTokenInformation(token, 1, token_user, needed, ctypes.byref(needed)):
            return None
        current_sid = ctypes.c_void_p.from_buffer(token_user).value
        if not current_sid:
            return None
        if advapi.EqualSid(owner, current_sid):
            ownership = AclOwnership.CURRENT
        elif owner.value and _windows_trusted_sid(advapi, kernel, owner.value) == "S-1-5-18":
            ownership = AclOwnership.TRUSTED_SYSTEM
        else:
            return None
        # ACL header: revision, reserved, size, ACE count, reserved.
        assert dacl.value is not None
        ace_count = ctypes.c_ushort.from_address(dacl.value + 4).value
        if ace_count == 0 or ace_count > 64:
            return None
        grants: list[tuple[str, int, int]] = []
        home_traversal: list[tuple[str, int, int]] = []
        for index in range(ace_count):
            ace = ctypes.c_void_p()
            if not advapi.GetAce(dacl, index, ctypes.byref(ace)) or not ace.value:
                return None
            if ctypes.c_ubyte.from_address(ace.value).value != 0:
                return None
            flags = ctypes.c_ubyte.from_address(ace.value + 1).value
            mask = ctypes.c_uint32.from_address(ace.value + 4).value
            sid = ace.value + 8
            if advapi.EqualSid(sid, current_sid):
                trustee = "owner"
            else:
                trustee_sid = _windows_sid_text(advapi, kernel, sid)
                if trustee_sid in {"S-1-5-18", "S-1-5-32-544"}:
                    trustee = trustee_sid
                elif trustee_sid is not None and _is_home_traversal_grant(trustee_sid, mask, flags):
                    home_traversal.append((trustee_sid, mask, flags))
                    continue
                else:
                    return None
            grants.append((trustee, mask, flags))
        return _WindowsAclEvidence(
            bool(control.value & 0x1000), tuple(grants), ownership, tuple(home_traversal)
        )
    except Exception:
        return None
    finally:
        if token:
            kernel.CloseHandle(token)
        if security_descriptor:
            kernel.LocalFree(security_descriptor)


def _windows_trusted_sid(advapi: Any, kernel: Any, sid: int) -> str | None:
    """Accept only LocalSystem and built-in Administrators beside the current owner."""
    value = _windows_sid_text(advapi, kernel, sid)
    return value if value in {"S-1-5-18", "S-1-5-32-544"} else None


def _windows_sid_text(advapi: Any, kernel: Any, sid: int) -> str | None:
    pointer = wintypes.LPWSTR()
    if not advapi.ConvertSidToStringSidW(sid, ctypes.byref(pointer)):
        return None
    try:
        return pointer.value
    finally:
        kernel.LocalFree(pointer)


class ExistingCliProfileBinding:
    """Hold profile directory identity without reading, copying, or writing config.json."""

    def __init__(
        self,
        profile_root: Path,
        account_key: str,
        mode: SmartBiProfileMode,
        profile_contract: str,
        *,
        acl_verifier: AclVerifier | None = None,
        config_acl_verifier: ConfigAclVerifier | None = None,
    ) -> None:
        if (
            not isinstance(profile_root, Path)
            or not profile_root.is_absolute()
            or profile_root == Path(profile_root.anchor)
        ):
            raise ValueError("profile root invalid")
        if type(account_key) is not str or _ACCOUNT_KEY.fullmatch(account_key) is None:
            raise ValueError("profile account key invalid")
        if not isinstance(mode, SmartBiProfileMode) or profile_contract != _PROFILE_CONTRACT:
            raise ValueError("profile contract invalid")
        if any(part.casefold() == ".smartbiaic" for part in profile_root.parts):
            raise ValueError("profile root invalid")
        self._root = profile_root
        self._profile = profile_root / ".smartbiaic"
        self._config = self._profile / "config.json"
        self._account_key = account_key
        self._mode = mode
        self._verify_acl = acl_verifier or _default_acl_verifier
        # Existing injected verifiers still check the file; the native default uses
        # purpose-specific evidence rather than requiring a protected file DACL.
        self._verify_config_acl = config_acl_verifier or (
            (lambda path, _parent: acl_verifier(path))
            if acl_verifier is not None
            else _default_config_acl_verifier
        )
        self._leases: tuple[_Lease, _Lease] | None = None

    @property
    def account_key(self) -> str:
        return self._account_key

    @property
    def profile_root(self) -> Path:
        """Internal identity input; never include this path in events or summaries."""
        return self._root

    @property
    def mode(self) -> SmartBiProfileMode:
        return self._mode

    @contextmanager
    def held_for_run(self) -> Iterator[Path]:
        """Reuse a caller's active hold; otherwise acquire the same validated hold."""
        if self._leases is not None:
            self.assert_identity()
            yield self._root
            self.assert_identity()
        else:
            with self.hold() as root:
                yield root

    def _validate(self) -> None:
        _reject_linked_directory(self._root)
        _reject_linked_directory(self._profile)
        config = self._config.lstat()
        if (
            not stat.S_ISREG(config.st_mode)
            or config.st_size <= 0
            or int(getattr(config, "st_file_attributes", 0)) & 0x400
        ):
            raise ValueError("profile provisioning unavailable")
        try:
            acl_trusted = (
                self._verify_acl(self._root)
                and self._verify_acl(self._profile)
                and self._verify_config_acl(self._config, self._profile)
            )
        except Exception:
            raise ProfileBindingError("profile ACL unavailable") from None
        if not acl_trusted:
            raise ValueError("profile ACL unavailable")

    def assert_identity(self) -> None:
        try:
            self._validate()
            if self._leases is None:
                raise ValueError("profile not held")
            for lease in self._leases:
                lease.assert_identity()
        except OSError, ValueError:
            raise ProfileBindingError("profile identity untrusted") from None

    @contextmanager
    def hold(self) -> Iterator[Path]:
        if self._leases is not None:
            raise ProfileBindingError("profile already held")
        stack = ExitStack()
        try:
            self._validate()
            lease_type = _WindowsLease if os.name == "nt" else _PosixLease
            root = lease_type(self._root, self._root)
            stack.callback(root.close)
            profile = lease_type(self._profile, self._root)
            stack.callback(profile.close)
            self._leases = (root, profile)
            self.assert_identity()
        except Exception:
            self._leases = None
            try:
                stack.close()
            except Exception:
                pass
            raise ProfileBindingError("profile identity untrusted") from None
        try:
            yield self._root
            self.assert_identity()
        finally:
            self._leases = None
            stack.close()
