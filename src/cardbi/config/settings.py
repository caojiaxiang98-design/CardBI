"""Offline RAW ingestion settings loaded from the process environment."""

from dataclasses import dataclass
import os
from pathlib import Path


class SettingsError(ValueError):
    """Raised when an environment setting is missing or invalid."""


def _required(key: str) -> str:
    try:
        return os.environ[key]
    except KeyError as error:
        raise SettingsError(f"{key}: is required") from error


def _absolute_path(key: str) -> Path:
    path = Path(_required(key))
    if not path.is_absolute():
        raise SettingsError(f"{key}: must be absolute")
    return path.resolve()


def _integer(key: str, *, positive: bool = False) -> int:
    try:
        value = int(_required(key))
    except ValueError as error:
        raise SettingsError(f"{key}: must be an integer") from error
    if positive and value <= 0:
        raise SettingsError(f"{key}: must be positive")
    return value


@dataclass(frozen=True)
class RawIngestionSettings:
    """Validated configuration for accepting offline RAW packages."""

    raw_inbox: Path
    raw_archive: Path
    contract_version: int
    max_package_bytes: int

    @classmethod
    def from_env(cls) -> "RawIngestionSettings":
        """Load and validate RAW ingestion settings from the environment."""
        raw_inbox = _absolute_path("CARDBI_RAW_INBOX")
        raw_archive = _absolute_path("CARDBI_RAW_ARCHIVE")
        if raw_inbox == raw_archive:
            raise SettingsError("CARDBI_RAW_ARCHIVE: must be different from CARDBI_RAW_INBOX")

        return cls(
            raw_inbox=raw_inbox,
            raw_archive=raw_archive,
            contract_version=_integer("CARDBI_RAW_CONTRACT_VERSION"),
            max_package_bytes=_integer("CARDBI_MAX_PACKAGE_BYTES", positive=True),
        )
