"""Bind audit evidence to a held, approved CLI artifact and capability contract."""

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
from typing import BinaryIO
import unicodedata

from cardbi.connector.smartbi.capability import load_capability_profile
from cardbi.connector.smartbi.runner import (
    _open_executable_lease,
    _popen,
    _default_process_owner,
    _BoundedDrain,
    _transfer_pipe,
    _cancel_drain,
    _close_owned_pipe,
    _close_process_handle,
    _WINDOWS_CREATE_SUSPENDED,
)

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_MAX_VERSION_BYTES = 256
VersionReader = Callable[[BinaryIO, tuple[str, ...]], bytes]


def read_artifact_version(executable: Path, held: BinaryIO, args: tuple[str, ...]) -> bytes:
    """Bound version output and lifetime while the inspector holds artifact identity."""
    if args != ("--version",) or held.closed:
        raise ValueError("version read invalid")
    launch_options: dict[str, object] = {}
    if os.name != "nt":
        launch_options["pass_fds"] = (held.fileno(),)
    process = _popen(
        (str(executable), *args),
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={key: value for key, value in os.environ.items() if key in {"SYSTEMROOT", "WINDIR"}},
        creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0) | _WINDOWS_CREATE_SUSPENDED)
        if os.name == "nt"
        else 0,
        **launch_options,
    )
    owner = None
    drain = None
    data = b""
    cleanup_failed = False
    try:
        if process.stdout is None:
            raise ValueError("version output unavailable")
        drain = _BoundedDrain(_transfer_pipe(process.stdout), _MAX_VERSION_BYTES + 1)
        owner = _default_process_owner(process)
        if not owner.resume():
            raise ValueError("version process unavailable")
        drain.start()
        if process.wait(timeout=5) != 0:
            raise ValueError("version read invalid")
    finally:
        if owner is not None:
            cleanup_failed = owner.close()
        if process.returncode is None:
            process.kill()
        process.wait(timeout=5)
        if drain is not None:
            data, drain_failed = drain.finish(
                0.2, _cancel_drain, _close_owned_pipe, _close_owned_pipe
            )
            cleanup_failed = cleanup_failed or drain_failed
        cleanup_failed = not _close_process_handle(process) or cleanup_failed
    if cleanup_failed or not data or len(data) > _MAX_VERSION_BYTES:
        raise ValueError("version output invalid")
    return data


@dataclass(frozen=True, slots=True)
class SmartBiArtifactEvidence:
    executable_sha256: str
    reported_version: str
    capability_profile_id: str
    capability_profile_sha256: str


def _reject_linked_path(path: Path) -> None:
    if not path.is_absolute():
        raise ValueError("artifact path invalid")
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        details = current.lstat()
        if stat.S_ISLNK(details.st_mode) or int(getattr(details, "st_file_attributes", 0)) & 0x400:
            raise ValueError("artifact path invalid")


def _identity(details: os.stat_result) -> tuple[int, int, int, int]:
    return details.st_dev, details.st_ino, details.st_size, details.st_mtime_ns


def _version_text(data: bytes) -> str:
    if type(data) is not bytes or len(data) > _MAX_VERSION_BYTES:
        raise ValueError("version output invalid")
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        raise ValueError("version output invalid") from None
    text = text.removesuffix("\n").removesuffix("\r")
    if (
        not text
        or text != text.strip()
        or any(
            unicodedata.category(char).startswith("C") or unicodedata.category(char) in {"Zl", "Zp"}
            for char in text
        )
    ):
        raise ValueError("version output invalid")
    return text


class SmartBiArtifactInspector:
    """Inspect a pinned executable; callers inject a bounded non-business version reader."""

    def __init__(
        self,
        executable: Path,
        executable_sha256: str,
        capability_profile_path: Path,
        capability_profile_sha256: str,
        version_reader: VersionReader,
    ) -> None:
        if (
            not isinstance(executable, Path)
            or not executable.is_absolute()
            or _SHA256.fullmatch(executable_sha256) is None
        ):
            raise ValueError("artifact binding invalid")
        if (
            not isinstance(capability_profile_path, Path)
            or not capability_profile_path.is_absolute()
            or _SHA256.fullmatch(capability_profile_sha256) is None
        ):
            raise ValueError("capability binding invalid")
        self._executable = executable
        self._executable_sha256 = executable_sha256
        self._profile_path = capability_profile_path
        self._profile_sha256 = capability_profile_sha256
        self._version_reader = version_reader

    def inspect(self) -> SmartBiArtifactEvidence:
        try:
            profile = load_capability_profile(self._profile_path, self._profile_sha256)
        except ValueError:
            raise ValueError("capability digest mismatch") from None
        try:
            _reject_linked_path(self._executable)
            before = self._executable.stat(follow_symlinks=False)
            if not stat.S_ISREG(before.st_mode):
                raise ValueError("artifact identity invalid")
            with _open_executable_lease(self._executable) as held:
                opened = os.fstat(held.fileno())
                digest = hashlib.sha256()
                while chunk := held.read(8192):
                    digest.update(chunk)
                if (
                    _identity(before) != _identity(opened)
                    or digest.hexdigest() != self._executable_sha256
                ):
                    raise ValueError("artifact identity invalid")
                held.seek(0)
                try:
                    data = self._version_reader(held, ("--version",))
                except Exception:
                    raise ValueError("version read unavailable") from None
                _reject_linked_path(self._executable)
                after = self._executable.stat(follow_symlinks=False)
                if _identity(before) != _identity(after) or _identity(opened) != _identity(
                    os.fstat(held.fileno())
                ):
                    raise ValueError("artifact identity invalid")
        except OSError:
            raise ValueError("artifact identity unavailable") from None
        return SmartBiArtifactEvidence(
            self._executable_sha256,
            _version_text(data),
            profile.profile_id,
            self._profile_sha256,
        )
