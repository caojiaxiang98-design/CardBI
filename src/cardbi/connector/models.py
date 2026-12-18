"""Immutable request and result values for source extraction."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import PureWindowsPath
from types import MappingProxyType
from collections.abc import Mapping

from cardbi.contracts.batch import BatchIdentity


class ExtractionStatus(StrEnum):
    """States owned by the source extraction boundary."""

    PENDING = "pending"
    RUNNING = "running"
    EXTRACTED = "extracted"
    PACKAGED = "packaged"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class ExtractionRequest:
    """One extraction attempt for a stable logical source batch."""

    batch_identity: BatchIdentity
    run_id: str
    attempt: int
    source_parameters: Mapping[str, str]

    def __post_init__(self) -> None:
        """Validate the attempt and detach parameters from mutable state."""
        if not isinstance(self.batch_identity, BatchIdentity):
            raise TypeError("batch_identity must be a BatchIdentity")
        _require_nonempty_string("run_id", self.run_id)
        if len(self.run_id.encode("utf-8")) > 64 or any(
            ord(character) < 32 or ord(character) == 127 for character in self.run_id
        ):
            raise ValueError("run_id must be at most 64 UTF-8 bytes with no control characters")
        if type(self.attempt) is not int:
            raise TypeError("attempt must be an integer")
        if self.attempt <= 0:
            raise ValueError("attempt must be positive")
        if self.attempt > 2_147_483_647:
            raise ValueError("attempt must fit a signed 32-bit integer")
        if not isinstance(self.source_parameters, Mapping) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in self.source_parameters.items()
        ):
            raise TypeError("source_parameters must be a string-to-string mapping")
        object.__setattr__(
            self,
            "source_parameters",
            MappingProxyType(dict(self.source_parameters)),
        )


@dataclass(frozen=True, slots=True)
class ExtractionResult:
    """Validated synchronous snapshot returned by a source extractor.

    ``PENDING`` has not started; ``RUNNING`` has started but not finished;
    ``EXTRACTED`` has finished extraction without a package; ``PACKAGED`` has
    finished with a package; and ``FAILED`` has finished with a safe error code.
    All five states are valid synchronous return snapshots.
    """

    status: ExtractionStatus
    package_directory: str | None
    raw_row_count: int
    started_at: datetime | None
    finished_at: datetime | None
    safe_error_code: str | None
    attempts_used: int | None = None
    source_tool_version: str | None = None
    source_tool_expires_at: datetime | None = None
    recovery_action: str | None = None

    def __post_init__(self) -> None:
        """Enforce strict, internally consistent extraction snapshots."""
        if not isinstance(self.status, ExtractionStatus):
            raise TypeError("status must be an ExtractionStatus")
        if type(self.raw_row_count) is not int:
            raise TypeError("raw_row_count must be an integer")
        if self.raw_row_count < 0:
            raise ValueError("raw_row_count must be nonnegative")
        _validate_optional_utc_timestamp("started_at", self.started_at)
        _validate_optional_utc_timestamp("finished_at", self.finished_at)
        _validate_optional_positive_integer("attempts_used", self.attempts_used)
        _validate_optional_nonempty_string("source_tool_version", self.source_tool_version)
        _validate_optional_utc_timestamp("source_tool_expires_at", self.source_tool_expires_at)
        _validate_optional_nonempty_string("recovery_action", self.recovery_action)
        if self.package_directory is not None:
            _validate_package_directory(self.package_directory)
        if self.safe_error_code is not None:
            _validate_safe_error_code(self.safe_error_code)
        if (
            self.started_at is not None
            and self.finished_at is not None
            and self.finished_at < self.started_at
        ):
            raise ValueError("finished_at must not be earlier than started_at")
        self._validate_status_invariants()

    def _validate_status_invariants(self) -> None:
        metadata = (
            self.attempts_used,
            self.source_tool_version,
            self.source_tool_expires_at,
            self.recovery_action,
        )
        if self.status in {ExtractionStatus.PENDING, ExtractionStatus.RUNNING} and any(
            value is not None for value in metadata
        ):
            raise ValueError("completion metadata requires a finished extraction result")
        if self.status is ExtractionStatus.PENDING:
            if (
                any(
                    value is not None
                    for value in (self.package_directory, self.started_at, self.finished_at)
                )
                or self.raw_row_count != 0
            ):
                raise ValueError("pending result must be unstarted and have zero rows")
        elif self.status is ExtractionStatus.RUNNING:
            if self.started_at is None or any(
                value is not None for value in (self.package_directory, self.finished_at)
            ):
                raise ValueError("running result must have only a start time")
        elif self.status is ExtractionStatus.EXTRACTED:
            if (
                self.started_at is None
                or self.finished_at is None
                or self.package_directory is not None
            ):
                raise ValueError("extracted result must be finished without a package")
        elif self.status is ExtractionStatus.PACKAGED:
            if (
                self.started_at is None
                or self.finished_at is None
                or self.package_directory is None
            ):
                raise ValueError("packaged result must be finished with a package")
        elif (
            self.package_directory is not None
            or self.started_at is None
            or self.finished_at is None
            or self.safe_error_code is None
        ):
            raise ValueError("failed result must be finished with only a safe error code")

        if self.status is not ExtractionStatus.FAILED and self.safe_error_code is not None:
            raise ValueError("non-failed result must not have a safe error code")
        if self.recovery_action is not None and self.status is not ExtractionStatus.EXTRACTED:
            raise ValueError("recovery_action requires an extracted no-op result")


def _validate_package_directory(value: object) -> None:
    if (
        not isinstance(value, str)
        or not value
        or "\\" in value
        or PureWindowsPath(value).drive
        or any(segment in {"", ".", ".."} for segment in value.split("/"))
    ):
        raise ValueError("package_directory must be a canonical POSIX relative path")


def _validate_optional_utc_timestamp(field_name: str, value: object) -> None:
    if value is None:
        return
    if not isinstance(value, datetime):
        raise TypeError(f"{field_name} must be a datetime or None")
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError(f"{field_name} must be UTC-aware")


def _validate_optional_positive_integer(field_name: str, value: object) -> None:
    if value is None:
        return
    if type(value) is not int:
        raise TypeError(f"{field_name} must be an integer or None")
    if value <= 0:
        raise ValueError(f"{field_name} must be positive")


def _validate_optional_nonempty_string(field_name: str, value: object) -> None:
    if value is None:
        return
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string or None")
    if not value or any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(f"{field_name} must be non-empty and contain no control characters")


def _validate_safe_error_code(value: object) -> None:
    if not isinstance(value, str):
        raise TypeError("safe_error_code must be a string or None")
    if not value or any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError("safe_error_code must be non-empty and contain no control characters")


def _require_nonempty_string(field_name: str, value: object) -> None:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    if not value:
        raise ValueError(f"{field_name} must not be empty")
