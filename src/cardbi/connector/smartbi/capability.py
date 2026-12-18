"""Closed, version-independent SmartBI CLI capability profile contract."""

import hashlib
import json
import os
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
import re
import stat

_FIELDS = (
    "schemaVersion",
    "profileId",
    "commandContract",
    "resultContract",
    "fullExportContract",
    "encodingContract",
    "profileContract",
)
_IDENTIFIERS = (
    "smartbi-native-query-v1",
    "business-view-query-v1",
    "native-ok-data-meta-v1",
    "explicit-limit-zero-v1",
    "exact-card-order2-header-detect-v1",
    "cli-existing-encrypted-profile-v1",
)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_MAX_PROFILE_BYTES = 4096


class SmartBiProfileMode(StrEnum):
    MANAGED_SERVICE = "managed-service"
    PERSONAL_NONFORMAL = "personal-nonformal"


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate capability field")
        result[key] = value
    return result


@dataclass(frozen=True, slots=True)
class SmartBiCliCapabilityProfile:
    schema_version: int
    profile_id: str
    command_contract: str
    result_contract: str
    full_export_contract: str
    encoding_contract: str
    profile_contract: str

    @classmethod
    def from_json_bytes(cls, data: bytes) -> "SmartBiCliCapabilityProfile":
        if len(data) > _MAX_PROFILE_BYTES:
            raise ValueError("capability profile too large")
        try:
            parsed = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_pairs)
        except (UnicodeError, json.JSONDecodeError) as error:
            raise ValueError("invalid capability JSON") from error
        if type(parsed) is not dict or tuple(parsed) != _FIELDS:
            raise ValueError("invalid capability fields")
        values = tuple(parsed.values())
        if type(values[0]) is not int or values[0] != 1 or values[1:] != _IDENTIFIERS:
            raise ValueError("unsupported capability identifier")
        profile = cls(*values)
        if data != profile.canonical_bytes():
            raise ValueError("noncanonical capability JSON")
        return profile

    def canonical_bytes(self) -> bytes:
        values = (
            self.schema_version,
            self.profile_id,
            self.command_contract,
            self.result_contract,
            self.full_export_contract,
            self.encoding_contract,
            self.profile_contract,
        )
        if type(values[0]) is not int or values[0] != 1 or values[1:] != _IDENTIFIERS:
            raise ValueError("unsupported capability identifier")
        return (
            json.dumps(
                dict(zip(_FIELDS, values, strict=True)), separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
            + b"\n"
        )

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.canonical_bytes()).hexdigest()


def _reject_linked_path(path: Path) -> None:
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            details = current.lstat()
        except FileNotFoundError as error:
            raise ValueError("capability file unavailable") from error
        if stat.S_ISLNK(details.st_mode) or int(getattr(details, "st_file_attributes", 0)) & 0x400:
            raise ValueError("linked capability path")


def load_capability_profile(path: Path, expected_sha256: str) -> SmartBiCliCapabilityProfile:
    """Read one stable regular file and verify its canonical approved digest."""
    if not path.is_absolute() or _SHA256.fullmatch(expected_sha256) is None:
        raise ValueError("invalid capability binding")
    _reject_linked_path(path)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode) or before.st_size > _MAX_PROFILE_BYTES:
                raise ValueError("invalid capability file")
            data = os.read(descriptor, _MAX_PROFILE_BYTES + 1)
            after = os.fstat(descriptor)
            _reject_linked_path(path)
            named = path.stat(follow_symlinks=False)
            if (
                len(data) != before.st_size
                or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns
                or before.st_ino != after.st_ino
                or before.st_ino != named.st_ino
                or after.st_mtime_ns != named.st_mtime_ns
            ):
                raise ValueError("unstable capability file")
        finally:
            os.close(descriptor)
    except OSError as error:
        raise ValueError("capability file unavailable") from error
    profile = SmartBiCliCapabilityProfile.from_json_bytes(data)
    if profile.sha256 != expected_sha256:
        raise ValueError("capability digest mismatch")
    return profile
