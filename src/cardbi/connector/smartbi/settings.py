"""Environment-only configuration for a managed SmartBI collector node."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from cardbi.connector.smartbi.capability import SmartBiProfileMode

_EXECUTABLE = "CARDBI_SMARTBI_EXECUTABLE"
_RAW_ROOT = "CARDBI_SMARTBI_RAW_ROOT"
_STAGING_ROOT = "CARDBI_SMARTBI_STAGING_ROOT"
_TEMP_ROOT = "CARDBI_SMARTBI_TEMP_ROOT"
_NODE_ID = "CARDBI_SMARTBI_NODE_ID"
_TIMEOUT_SECONDS = "CARDBI_SMARTBI_TIMEOUT_SECONDS"
_MAX_ATTEMPTS = "CARDBI_SMARTBI_MAX_ATTEMPTS"
_LEASE_SECONDS = "CARDBI_SMARTBI_LEASE_SECONDS"
_USERNAME = "CARDBI_SMARTBI_USERNAME"
_PASSWORD = "CARDBI_SMARTBI_PASSWORD"
_SERVER_URL = "CARDBI_SMARTBI_SERVER_URL"
_TOOL_EXPIRES = "CARDBI_SMARTBI_TOOL_EXPIRES_AT_UTC"
_CREDENTIAL_EXPIRES = "CARDBI_SMARTBI_CREDENTIAL_EXPIRES_AT_UTC"
_EXECUTABLE_SHA256 = "CARDBI_SMARTBI_EXECUTABLE_SHA256"
_CAPABILITY_PROFILE = "CARDBI_SMARTBI_CAPABILITY_PROFILE"
_CAPABILITY_SHA256 = "CARDBI_SMARTBI_CAPABILITY_PROFILE_SHA256"
_PROFILE_MODE = "CARDBI_SMARTBI_PROFILE_MODE"
_PROFILE_ROOT = "CARDBI_SMARTBI_PROFILE_ROOT"
_ACCOUNT_KEY = "CARDBI_SMARTBI_ACCOUNT_KEY"
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_UTC_INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")
# Covers cancellation observation, forced tree termination, reap confirmation,
# drain cancellation, and owned-handle cleanup with the production runner limits.
SOURCE_TERMINATION_BUDGET_SECONDS = 15


@dataclass(frozen=True, slots=True)
class SmartBiSettings:
    """Non-secret, immutable configuration for one managed collector node."""

    executable: Path
    raw_root: Path
    staging_root: Path
    temp_root: Path
    node_id: str
    timeout_seconds: int
    max_attempts: int
    lease_seconds: int
    capability_profile_path: Path = Path("/unbound/capability.json")
    capability_profile_sha256: str = "0" * 64
    profile_mode: SmartBiProfileMode = SmartBiProfileMode.MANAGED_SERVICE
    profile_root: Path = Path("/unbound/profile")
    account_key: str = field(default="", repr=False)
    # Explicit audit observation for P0/readiness; never selects runtime behavior.
    approved_tool_version: str = "unobserved"
    tool_expires_at: datetime = datetime.max.replace(tzinfo=UTC)
    credential_expires_at: datetime = datetime.max.replace(tzinfo=UTC)
    executable_sha256: str = "0" * 64
    business_timezone: ZoneInfo = field(
        default_factory=lambda: ZoneInfo("Asia/Shanghai"), init=False
    )

    def __post_init__(self) -> None:
        for name, value in (
            ("timeout_seconds", self.timeout_seconds),
            ("max_attempts", self.max_attempts),
            ("lease_seconds", self.lease_seconds),
        ):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.lease_seconds <= self.timeout_seconds + SOURCE_TERMINATION_BUDGET_SECONDS:
            raise ValueError(
                "lease_seconds must exceed timeout_seconds plus the source termination budget"
            )

    @classmethod
    def from_env(cls) -> "SmartBiSettings":
        """Load only the explicitly supported process environment variables."""
        environment = os.environ
        executable = _absolute_path(environment, _EXECUTABLE)
        raw_root = _managed_root(environment, _RAW_ROOT)
        staging_root = _managed_root(environment, _STAGING_ROOT)
        temp_root = _managed_root(environment, _TEMP_ROOT)
        _reject_overlapping_roots((raw_root, staging_root, temp_root))
        timeout_seconds = _positive_integer(environment, _TIMEOUT_SECONDS)
        lease_seconds = _positive_integer(environment, _LEASE_SECONDS)
        if lease_seconds <= timeout_seconds + SOURCE_TERMINATION_BUDGET_SECONDS:
            raise ValueError(
                f"{_LEASE_SECONDS} must exceed {_TIMEOUT_SECONDS} plus the source termination budget"
            )
        return cls(
            executable=executable,
            raw_root=raw_root,
            staging_root=staging_root,
            temp_root=temp_root,
            node_id=_required_text(environment, _NODE_ID),
            timeout_seconds=timeout_seconds,
            max_attempts=_positive_integer(environment, _MAX_ATTEMPTS),
            lease_seconds=lease_seconds,
            capability_profile_path=_absolute_path(environment, _CAPABILITY_PROFILE),
            capability_profile_sha256=_sha256(environment, _CAPABILITY_SHA256),
            profile_mode=_profile_mode(environment),
            profile_root=_absolute_path(environment, _PROFILE_ROOT),
            account_key=_required_text(environment, _ACCOUNT_KEY),
            tool_expires_at=_utc_instant(environment, _TOOL_EXPIRES),
            credential_expires_at=_utc_instant(environment, _CREDENTIAL_EXPIRES),
            executable_sha256=_sha256(environment, _EXECUTABLE_SHA256),
        )


@dataclass(frozen=True, slots=True)
class SmartBiSecret:
    """Historical input value contract; neither managed extraction nor probes accepts it.

    Kept for old offline tests during harness migration. There is no plaintext
    profile producer and current operations never load these environment values.
    """

    username: str = field(repr=False)
    password: str = field(repr=False)
    server_url: str = field(repr=False)

    @classmethod
    def from_env(cls) -> "SmartBiSecret":
        """Load required credentials from the process environment without profile fallback."""
        environment = os.environ
        server_url = _required_text(environment, _SERVER_URL)
        _validate_server_url(server_url)
        return cls(
            username=_required_text(environment, _USERNAME),
            password=_required_text(environment, _PASSWORD),
            server_url=server_url,
        )


def _validate_server_url(value: str) -> None:
    if value != value.strip() or "\\" in value or any(ord(character) < 32 for character in value):
        raise ValueError(f"{_SERVER_URL} must be a safe HTTP(S) URL")
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError:
        raise ValueError(f"{_SERVER_URL} must be a safe HTTP(S) URL") from None
    hostname = parsed.hostname
    expected_authority = ""
    if hostname:
        expected_authority = f"[{hostname}]" if ":" in hostname else hostname
        if port is not None:
            expected_authority = f"{expected_authority}:{port}"
    if (
        parsed.scheme not in {"http", "https"}
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or (port is not None and not 1 <= port <= 65535)
        or parsed.netloc.casefold() != expected_authority.casefold()
    ):
        raise ValueError(f"{_SERVER_URL} must be a safe HTTP(S) URL")


def _required_text(environment: Mapping[str, str], name: str) -> str:
    value = environment.get(name)
    if value is None or not value.strip():
        raise ValueError(f"{name} is required and must not be empty")
    return value


def _positive_integer(environment: Mapping[str, str], name: str) -> int:
    value = _required_text(environment, name)
    try:
        parsed = int(value)
    except ValueError as error:
        raise ValueError(f"{name} must be a positive integer") from error
    if parsed <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return parsed


def _absolute_path(environment: Mapping[str, str], name: str) -> Path:
    value = _required_text(environment, name)
    path = Path(value)
    if not path.is_absolute():
        raise ValueError(f"{name} must be an absolute path")
    _reject_linked_components(path, name)
    return path


def _managed_root(environment: Mapping[str, str], name: str) -> Path:
    path = _absolute_path(environment, name)
    if any(part.casefold() == ".smartbiaic" for part in path.parts):
        raise ValueError(f"{name} must not be inside a personal .smartbiaic directory")
    return path


def _reject_overlapping_roots(roots: tuple[Path, Path, Path]) -> None:
    for index, root in enumerate(roots):
        for other in roots[index + 1 :]:
            if root == other or root in other.parents or other in root.parents:
                raise ValueError("SmartBI raw, staging, and temp roots must not overlap")


def _profile_mode(environment: Mapping[str, str]) -> SmartBiProfileMode:
    try:
        return SmartBiProfileMode(_required_text(environment, _PROFILE_MODE))
    except ValueError:
        raise ValueError(f"{_PROFILE_MODE} is invalid") from None


def _sha256(environment: Mapping[str, str], name: str) -> str:
    value = _required_text(environment, name)
    if _SHA256.fullmatch(value) is None:
        raise ValueError(f"{name} must be lowercase SHA-256")
    return value


def _utc_instant(environment: Mapping[str, str], name: str) -> datetime:
    value = _required_text(environment, name)
    if _UTC_INSTANT.fullmatch(value) is None:
        raise ValueError(f"{name} must be canonical UTC")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        raise ValueError(f"{name} must be canonical UTC") from None
    if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != value:
        raise ValueError(f"{name} must be canonical UTC")
    return parsed


def _reject_linked_components(path: Path, name: str) -> None:
    """Reject an existing symlink or Windows reparse point without resolving it."""
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            details = current.lstat()
        except FileNotFoundError:
            continue
        attributes = int(getattr(details, "st_file_attributes", 0))
        if stat.S_ISLNK(details.st_mode) or attributes & 0x400:
            raise ValueError(f"{name} must not traverse a link or reparse point")
