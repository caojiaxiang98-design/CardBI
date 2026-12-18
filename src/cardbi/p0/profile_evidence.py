"""Digest-only observation of a held existing profile; never read profile contents."""

from contextlib import AbstractContextManager, contextmanager
from collections.abc import Iterator
import ctypes
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
from typing import Protocol

from cardbi.p0.binding import P0CapabilityBinding
from cardbi.connector.smartbi.profile import ExistingCliProfileBinding
from cardbi.connector.smartbi.capability import SmartBiProfileMode


class HeldProfile(Protocol):
    @property
    def profile_root(self) -> Path: ...
    def held_for_run(self) -> AbstractContextManager[Path]: ...


def _acl_bytes(path: Path) -> bytes:
    if os.name != "nt":
        details = path.stat(follow_symlinks=False)
        return json.dumps((details.st_uid, details.st_gid, details.st_mode)).encode()
    # Self-relative owner/group/DACL descriptor, with no SACL privilege needed.
    from ctypes import wintypes

    api = ctypes.WinDLL("advapi32", use_last_error=True).GetFileSecurityW
    api.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    api.restype = wintypes.BOOL
    needed = wintypes.DWORD()
    api(str(path), 7, None, 0, ctypes.byref(needed))
    if not 1 <= needed.value <= 65536:
        raise ValueError("p0.profile_acl_unavailable")
    buffer = ctypes.create_string_buffer(needed.value)
    if not api(str(path), 7, buffer, needed.value, ctypes.byref(needed)):
        raise ValueError("p0.profile_acl_unavailable")
    return buffer.raw[: needed.value]


def observe_profile_binding(
    profile: HeldProfile, approved: P0CapabilityBinding
) -> P0CapabilityBinding:
    """Hold/validate profile ACLs before and after digesting exact directory identities."""
    try:
        with profile.held_for_run() as root:
            return _observe_root(root, approved)
    except Exception:
        raise ValueError("p0.profile_evidence_unavailable") from None


def _observe_root(root: Path, approved: P0CapabilityBinding) -> P0CapabilityBinding:
    paths = (root, root / ".smartbiaic", root / ".smartbiaic/config.json")
    before = [(path.stat(follow_symlinks=False), _acl_bytes(path)) for path in paths]
    identities = [
        (str(path.absolute()).replace("\\", "/"), details.st_dev, details.st_ino)
        for path, (details, _acl) in zip(paths, before, strict=True)
    ]
    identity = hashlib.sha256(json.dumps(identities, separators=(",", ":")).encode()).hexdigest()
    acl = hashlib.sha256(
        json.dumps([data.hex() for _details, data in before], separators=(",", ":")).encode()
    ).hexdigest()
    after = [(path.stat(follow_symlinks=False), _acl_bytes(path)) for path in paths]
    if any(
        (first.st_dev, first.st_ino, first_acl) != (last.st_dev, last.st_ino, last_acl)
        for (first, first_acl), (last, last_acl) in zip(before, after, strict=True)
    ):
        raise ValueError("p0.profile_identity_changed")
    return replace(approved, profile_root_identity_sha256=identity, profile_root_acl_sha256=acl)


class ApprovedP0ProfileBinding(ExistingCliProfileBinding):
    """Delegate all public profile operations and add P0's exact digest gate.

    The managed connector's command/runner assert_identity calls now also prove
    the profile identity/ACL tuple approved by readiness, including at launch.
    """

    def __init__(self, profile: ExistingCliProfileBinding, approved: P0CapabilityBinding) -> None:
        self._profile_boundary = profile
        self._approved_binding = approved

    @property
    def account_key(self) -> str:
        return self._profile_boundary.account_key

    @property
    def mode(self) -> SmartBiProfileMode:
        return self._profile_boundary.mode

    @property
    def profile_root(self) -> Path:
        return self._profile_boundary.profile_root

    def assert_identity(self) -> None:
        try:
            self._profile_boundary.assert_identity()
            if _observe_root(self.profile_root, self._approved_binding) != self._approved_binding:
                raise ValueError
        except Exception:
            raise ValueError("p0.profile_binding_mismatch") from None

    @contextmanager
    def hold(self) -> Iterator[Path]:
        with self._profile_boundary.hold() as root:
            self.assert_identity()
            yield root
            self.assert_identity()

    @contextmanager
    def held_for_run(self) -> Iterator[Path]:
        with self._profile_boundary.held_for_run() as root:
            self.assert_identity()
            yield root
            self.assert_identity()
