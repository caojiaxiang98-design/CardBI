"""Independent local configuration; never loads dotenv files or connects to MySQL."""

from collections.abc import Mapping
from dataclasses import dataclass, field
import ipaddress
import os
from pathlib import Path
import re

from sqlalchemy.engine import make_url

from cardbi.connector.smartbi.capability import SmartBiProfileMode
from cardbi.local_validation.contracts import LocalPolicy

_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_GENERATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
_DATABASE = re.compile(r"cardbi_local_[a-z0-9_]{1,48}\Z")
_REQUIRED = (
    "CONTROL_DSN",
    "READ_DSN",
    "WORKER_DSN",
    "EXECUTABLE",
    "EXECUTABLE_SHA256",
    "CAPABILITY_PROFILE",
    "CAPABILITY_SHA256",
    "PROFILE_ROOT",
    "STORAGE_ROOT",
    "BINDING_GENERATION",
)
_OPTIONAL = ("SOURCE_TIMEOUT_SECONDS", "PROFILE_MODE", "LISTEN_HOST", "LISTEN_PORT")
ENV_FIELDS = tuple("CARDBI_LOCAL_" + key for key in (*_REQUIRED, *_OPTIONAL))


class LocalSettingsError(ValueError):
    def __init__(self) -> None:
        super().__init__("LOCAL_SETTINGS_INVALID")


def _local_path(path: Path) -> None:
    if (
        not isinstance(path, Path)
        or not path.is_absolute()
        or path.drive.startswith("\\\\")
        or path == Path(path.anchor)
        or ".." in path.parts
        or any(":" in part or part.endswith((".", " ")) for part in path.parts[1:])
        or any(ord(char) < 32 for char in str(path))
    ):
        raise LocalSettingsError()


def _local_dsns(roles: tuple[tuple[str, str], ...]) -> None:
    endpoints = []
    for role, dsn in roles:
        if not isinstance(dsn, str) or any(ord(char) < 32 for char in dsn):
            raise LocalSettingsError()
        url = make_url(dsn)
        if (
            url.drivername != "mysql+pymysql"
            or url.username != "cardbi_local_" + role
            or not url.password
            or not url.host
            or not ipaddress.ip_address(url.host).is_loopback
            or url.port is None
            or not 1 <= url.port <= 65535
            or not url.database
            or not _DATABASE.fullmatch(url.database)
            or url.query
        ):
            raise LocalSettingsError()
        endpoints.append((url.host, url.port, url.database))
    if len(set(endpoints)) != 1:
        raise LocalSettingsError()


@dataclass(frozen=True, slots=True, repr=False)
class LocalWebSettings:
    """Web credentials only; no Worker credential or filesystem/source authority."""

    control_dsn: str
    read_dsn: str
    policy: LocalPolicy = field(default_factory=LocalPolicy)

    def __post_init__(self) -> None:
        try:
            if not isinstance(self.policy, LocalPolicy):
                raise LocalSettingsError()
            self.policy.__post_init__()
            _local_dsns((("control", self.control_dsn), ("read", self.read_dsn)))
        except Exception:
            raise LocalSettingsError() from None

    @classmethod
    def from_env(cls, environment: Mapping[str, str] | None = None) -> "LocalWebSettings":
        env = os.environ if environment is None else environment
        try:
            _local_environment(env)
            return cls(_env_value(env, "CONTROL_DSN"), _env_value(env, "READ_DSN"))
        except Exception:
            raise LocalSettingsError() from None


@dataclass(frozen=True, slots=True, repr=False)
class LocalReportReadSettings:
    """Aggregate-only paths, never Worker/profile/RAW settings or credentials."""

    storage_root: Path
    report_root: Path
    policy: LocalPolicy = field(default_factory=LocalPolicy)

    def __post_init__(self) -> None:
        try:
            if not isinstance(self.policy, LocalPolicy):
                raise LocalSettingsError()
            self.policy.__post_init__()
            _local_path(self.storage_root)
            _local_path(self.report_root)
            if self.report_root != self.storage_root / "reports":
                raise LocalSettingsError()
        except Exception:
            raise LocalSettingsError() from None

    @classmethod
    def from_env(cls, environment: Mapping[str, str] | None = None) -> "LocalReportReadSettings":
        env = os.environ if environment is None else environment
        try:
            _local_environment(env)
            root = Path(_env_value(env, "STORAGE_ROOT"))
            return cls(root, root / "reports")
        except Exception:
            raise LocalSettingsError() from None


def _env_value(env: Mapping[str, str], key: str) -> str:
    value = env["CARDBI_LOCAL_" + key]
    if not isinstance(value, str) or not value or value != value.strip():
        raise LocalSettingsError()
    return value


def _local_environment(env: Mapping[str, str]) -> None:
    if any(key.startswith("CARDBI_LOCAL_") and key not in ENV_FIELDS for key in env):
        raise LocalSettingsError()
    if env.get("CARDBI_LOCAL_LISTEN_HOST", "127.0.0.1") != "127.0.0.1":
        raise LocalSettingsError()
    if env.get("CARDBI_LOCAL_LISTEN_PORT", "8091") != "8091":
        raise LocalSettingsError()


@dataclass(frozen=True, slots=True, repr=False)
class LocalSettings:
    """Internal settings: paths and DSNs must never be serialized into public results.

    Roles are intentionally independent of core DatabaseRole. Runtime validates
    isolation of names/endpoints; deployment must separately verify actual grants.
    """

    control_dsn: str
    read_dsn: str
    worker_dsn: str
    executable: Path
    executable_sha256: str
    capability_profile_path: Path
    capability_profile_sha256: str
    profile_root: Path
    storage_root: Path
    binding_generation: str
    policy: LocalPolicy = field(default_factory=LocalPolicy)
    profile_mode: SmartBiProfileMode = SmartBiProfileMode.PERSONAL_NONFORMAL

    def __post_init__(self) -> None:
        try:
            if not isinstance(self.policy, LocalPolicy):
                raise LocalSettingsError()
            self.policy.__post_init__()
            if not isinstance(self.profile_mode, SmartBiProfileMode):
                raise LocalSettingsError()
            if not isinstance(self.binding_generation, str) or not _GENERATION.fullmatch(
                self.binding_generation
            ):
                raise LocalSettingsError()
            for digest in (self.executable_sha256, self.capability_profile_sha256):
                if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
                    raise LocalSettingsError()
            paths = (
                self.profile_root,
                self.storage_root,
                self.executable,
                self.capability_profile_path,
            )
            for path in paths:
                _local_path(path)
            if _overlap(self.profile_root, self.storage_root):
                raise LocalSettingsError()
            for artifact in (self.executable, self.capability_profile_path):
                if (
                    _overlap(artifact, self.profile_root)
                    or _overlap(artifact, self.storage_root)
                    or any(part.casefold() == ".smartbiaic" for part in artifact.parts)
                ):
                    raise LocalSettingsError()
            if self.executable == self.capability_profile_path:
                raise LocalSettingsError()
            _local_dsns(
                (
                    ("control", self.control_dsn),
                    ("read", self.read_dsn),
                    ("worker", self.worker_dsn),
                )
            )
        except Exception:
            raise LocalSettingsError() from None

    @classmethod
    def from_env(cls, environment: Mapping[str, str] | None = None) -> "LocalSettings":
        env = os.environ if environment is None else environment
        try:
            if any(key.startswith("CARDBI_LOCAL_") and key not in ENV_FIELDS for key in env):
                raise LocalSettingsError()
            values = {}
            for key in _REQUIRED:
                value = env["CARDBI_LOCAL_" + key]
                if not isinstance(value, str) or not value or value != value.strip():
                    raise LocalSettingsError()
                values[key] = value
            if env.get("CARDBI_LOCAL_LISTEN_HOST", "127.0.0.1") != "127.0.0.1":
                raise LocalSettingsError()
            if env.get("CARDBI_LOCAL_LISTEN_PORT", "8091") != "8091":
                raise LocalSettingsError()
            timeout = env.get("CARDBI_LOCAL_SOURCE_TIMEOUT_SECONDS", "1800")
            if re.fullmatch(r"[0-9]{2,4}", timeout) is None:
                raise LocalSettingsError()
            return cls(
                control_dsn=values["CONTROL_DSN"],
                read_dsn=values["READ_DSN"],
                worker_dsn=values["WORKER_DSN"],
                executable=Path(values["EXECUTABLE"]),
                executable_sha256=values["EXECUTABLE_SHA256"],
                capability_profile_path=Path(values["CAPABILITY_PROFILE"]),
                capability_profile_sha256=values["CAPABILITY_SHA256"],
                profile_root=Path(values["PROFILE_ROOT"]),
                storage_root=Path(values["STORAGE_ROOT"]),
                binding_generation=values["BINDING_GENERATION"],
                policy=LocalPolicy(timeout_seconds=int(timeout)),
                profile_mode=SmartBiProfileMode(
                    env.get("CARDBI_LOCAL_PROFILE_MODE", "personal-nonformal")
                ),
            )
        except Exception:
            raise LocalSettingsError() from None

    @property
    def evidence_root(self) -> Path:
        return self.storage_root / "evidence"

    @property
    def staging_root(self) -> Path:
        return self.storage_root / "staging"

    @property
    def temp_root(self) -> Path:
        return self.storage_root / "temp"

    @property
    def report_root(self) -> Path:
        return self.storage_root / "reports"

    @property
    def backup_root(self) -> Path:
        return self.storage_root / "backups"

    @property
    def storage_roots(self) -> tuple[Path, ...]:
        return (
            self.evidence_root,
            self.staging_root,
            self.temp_root,
            self.report_root,
            self.backup_root,
        )


def _overlap(left: Path, right: Path) -> bool:
    return left == right or left in right.parents or right in left.parents
