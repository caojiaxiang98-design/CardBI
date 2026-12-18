"""Allowlist-only observability events for source extraction and RAW packages."""

from dataclasses import dataclass
from datetime import date
from enum import StrEnum
import re
from typing import Self

from cardbi.connector.models import ExtractionRequest, ExtractionResult
from cardbi.ingestion.raw_manifest import RawManifestV1

EventValue = str | int | None
_ULID_PATTERN = re.compile(r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")
_SAFE_SLUG_PATTERN = r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?"


class EventStage(StrEnum):
    """Round-0 stages approved for observability output."""

    RAW_PACKAGE_VERIFIED = "raw_package_verified"
    SOURCE_PACKAGED = "source_packaged"
    SOURCE_FAILED = "source_failed"
    CARD_ORDER2_CLASSIFIED = "card_order2_classified"
    CARD_ORDER2_REJECTED = "card_order2_rejected"
    INPUT_COMMIT_RETRYING = "input_commit_retrying"
    INPUT_COMMIT_COMMITTED = "input_commit_committed"
    INPUT_COMMIT_RECOVERED = "input_commit_recovered"
    INPUT_COMMIT_FAILED = "input_commit_failed"

    @classmethod
    def _missing_(cls, value: object) -> None:
        raise ValueError("stage must be a known Round-0 EventStage") from None

    @classmethod
    def parse(cls, value: object) -> Self:
        """Parse a stage without exposing rejected input in exceptions."""
        if not isinstance(value, str):
            raise TypeError("stage must be a string")
        return cls(value)


class SafeErrorCode(StrEnum):
    """Round-0 error codes approved for observability output."""

    SOURCE_TIMEOUT = "SOURCE_TIMEOUT"
    FAILED = "FAILED"
    UNMAPPED_SOURCE_ERROR = "UNMAPPED_SOURCE_ERROR"
    SCHEMA_DRIFT = "SCHEMA_DRIFT"
    INVALID_CSV = "INVALID_CSV"
    TRUNCATED_BATCH = "TRUNCATED_BATCH"
    INSTITUTION_MISMATCH = "INSTITUTION_MISMATCH"
    BUSINESS_DATE_MISMATCH = "BUSINESS_DATE_MISMATCH"
    PROHIBITED_CARD_DATA = "PROHIBITED_CARD_DATA"

    @classmethod
    def _missing_(cls, value: object) -> None:
        raise ValueError("safe_error_code must be a known Round-0 SafeErrorCode") from None

    @classmethod
    def parse(cls, value: object) -> Self:
        """Parse an approved code without exposing rejected input in exceptions."""
        if not isinstance(value, str):
            raise TypeError("safe_error_code must be a string")
        return cls(value)

    @classmethod
    def from_raw(cls, value: str | None) -> Self | None:
        """Map unknown upstream error text to one approved non-sensitive code."""
        if value is None:
            return None
        try:
            return cls.parse(value)
        except TypeError, ValueError:
            return cls.UNMAPPED_SOURCE_ERROR


class PersistenceEventCode(StrEnum):
    """Allowlisted persistence codes safe for structured commit events."""

    DEADLOCK = "DEADLOCK"
    LOCK_TIMEOUT = "LOCK_TIMEOUT"
    CONNECTION_LOST = "CONNECTION_LOST"
    AUTHENTICATION = "AUTHENTICATION"
    PERMISSION = "PERMISSION"
    SCHEMA = "SCHEMA"
    INTEGRITY = "INTEGRITY"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class InputCommitEvent:
    """Privacy-minimized aggregate event for one input-commit stage."""

    run_id: str
    source_alias: str
    institution_alias: str
    business_date: date
    stage: EventStage
    attempt_number: int
    accepted_count: int
    duplicate_count: int
    conflict_count: int
    quarantined_count: int
    safe_error_code: PersistenceEventCode | None

    def __post_init__(self) -> None:
        for name in ("run_id", "source_alias", "institution_alias"):
            value = getattr(self, name)
            if type(value) is not str or re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value) is None:
                raise ValueError(f"{name} must be a safe identifier")
        if type(self.business_date) is not date:
            raise TypeError("business_date must be an exact date")
        if self.stage not in (
            EventStage.INPUT_COMMIT_RETRYING,
            EventStage.INPUT_COMMIT_COMMITTED,
            EventStage.INPUT_COMMIT_RECOVERED,
            EventStage.INPUT_COMMIT_FAILED,
        ):
            raise ValueError("stage must be an input-commit stage")
        for name in (
            "attempt_number",
            "accepted_count",
            "duplicate_count",
            "conflict_count",
            "quarantined_count",
        ):
            _validate_nonnegative_integer(name, getattr(self, name))
        if self.attempt_number < 1:
            raise ValueError("attempt_number must be positive")
        if (
            self.safe_error_code is not None
            and type(self.safe_error_code) is not PersistenceEventCode
        ):
            raise TypeError("safe_error_code must be an approved persistence code")

    def as_dict(self) -> dict[str, EventValue]:
        return {
            "run_id": self.run_id,
            "source_alias": self.source_alias,
            "institution_alias": self.institution_alias,
            "business_date": self.business_date.isoformat(),
            "stage": self.stage.value,
            "attempt_number": self.attempt_number,
            "accepted_count": self.accepted_count,
            "duplicate_count": self.duplicate_count,
            "conflict_count": self.conflict_count,
            "quarantined_count": self.quarantined_count,
            "safe_error_code": (
                self.safe_error_code.value if self.safe_error_code is not None else None
            ),
        }


@dataclass(frozen=True, slots=True)
class SourceAlias:
    """A bounded semantic alias for a configured source."""

    value: str

    def __post_init__(self) -> None:
        if type(self.value) is not str:
            raise TypeError("source_alias must be a string")
        if re.fullmatch(rf"source\.{_SAFE_SLUG_PATTERN}", self.value) is None:
            raise ValueError("source_alias must use source.<safe-slug>")


@dataclass(frozen=True, slots=True)
class InstitutionAlias:
    """A bounded semantic alias for a configured institution."""

    value: str

    def __post_init__(self) -> None:
        if type(self.value) is not str:
            raise TypeError("institution_alias must be a string")
        if re.fullmatch(rf"institution\.{_SAFE_SLUG_PATTERN}", self.value) is None:
            raise ValueError("institution_alias must use institution.<safe-slug>")


@dataclass(frozen=True, slots=True)
class RawPackageEvent:
    """A safe, fixed-shape event for the RAW ingestion boundary."""

    run_id: str
    source_alias: SourceAlias
    institution_alias: InstitutionAlias
    business_date: date
    stage: EventStage
    duration_ms: int
    raw_row_count: int
    parsed_row_count: int | None
    safe_error_code: SafeErrorCode | None

    def __post_init__(self) -> None:
        """Reject values that could forge or corrupt structured log records."""
        _validate_run_id(self.run_id)
        if type(self.source_alias) is not SourceAlias:
            raise TypeError("source_alias must be a SourceAlias")
        if type(self.institution_alias) is not InstitutionAlias:
            raise TypeError("institution_alias must be an InstitutionAlias")
        if type(self.stage) is not EventStage:
            raise TypeError("stage must be a known Round-0 EventStage")
        if self.safe_error_code is not None and type(self.safe_error_code) is not SafeErrorCode:
            raise TypeError("safe_error_code must be a known Round-0 SafeErrorCode or None")
        _validate_nonnegative_integer("duration_ms", self.duration_ms)
        _validate_nonnegative_integer("raw_row_count", self.raw_row_count)
        if self.parsed_row_count is not None:
            _validate_nonnegative_integer("parsed_row_count", self.parsed_row_count)
        if type(self.business_date) is not date:
            raise TypeError("business_date must be an exact date")

    @classmethod
    def from_manifest(
        cls,
        manifest: RawManifestV1,
        *,
        source_alias: SourceAlias,
        institution_alias: InstitutionAlias,
        stage: EventStage,
        duration_ms: int,
        parsed_row_count: int | None = None,
    ) -> "RawPackageEvent":
        """Build an event without serializing non-allowlisted manifest fields."""
        if not isinstance(manifest, RawManifestV1):
            raise TypeError("manifest must be a RawManifestV1")
        return cls(
            run_id=manifest.run_id,
            source_alias=source_alias,
            institution_alias=institution_alias,
            business_date=manifest.business_date,
            stage=stage,
            duration_ms=duration_ms,
            raw_row_count=manifest.raw_row_count,
            parsed_row_count=parsed_row_count,
            safe_error_code=_map_safe_error_code(manifest.safe_error_code),
        )

    @classmethod
    def from_extraction(
        cls,
        request: ExtractionRequest,
        result: ExtractionResult,
        *,
        source_alias: SourceAlias,
        institution_alias: InstitutionAlias,
        stage: EventStage,
        duration_ms: int,
    ) -> "RawPackageEvent":
        """Build an event without serializing parameters or package paths."""
        if not isinstance(request, ExtractionRequest):
            raise TypeError("request must be an ExtractionRequest")
        if not isinstance(result, ExtractionResult):
            raise TypeError("result must be an ExtractionResult")
        return cls(
            run_id=request.run_id,
            source_alias=source_alias,
            institution_alias=institution_alias,
            business_date=request.batch_identity.business_date,
            stage=stage,
            duration_ms=duration_ms,
            raw_row_count=result.raw_row_count,
            parsed_row_count=None,
            safe_error_code=_map_safe_error_code(result.safe_error_code),
        )

    def as_dict(self) -> dict[str, EventValue]:
        """Return only the fields approved for routine structured logs."""
        return {
            "run_id": self.run_id,
            "source_alias": self.source_alias.value,
            "institution_alias": self.institution_alias.value,
            "business_date": self.business_date.isoformat(),
            "stage": self.stage.value,
            "duration_ms": self.duration_ms,
            "raw_row_count": self.raw_row_count,
            "parsed_row_count": self.parsed_row_count,
            "safe_error_code": (
                self.safe_error_code.value if self.safe_error_code is not None else None
            ),
        }


@dataclass(frozen=True, slots=True)
class CardOrder2Event:
    """Safe aggregate event emitted after offline row classification."""

    run_id: str
    source_alias: SourceAlias
    institution_alias: InstitutionAlias
    business_date: date
    stage: EventStage
    duration_ms: int
    accepted_count: int
    duplicate_count: int
    conflict_count: int
    quarantined_count: int

    def __post_init__(self) -> None:
        _validate_run_id(self.run_id)
        if type(self.source_alias) is not SourceAlias:
            raise TypeError("source_alias must be a SourceAlias")
        if type(self.institution_alias) is not InstitutionAlias:
            raise TypeError("institution_alias must be an InstitutionAlias")
        if type(self.stage) is not EventStage:
            raise TypeError("stage must be an EventStage")
        if self.stage not in (EventStage.CARD_ORDER2_CLASSIFIED, EventStage.CARD_ORDER2_REJECTED):
            raise ValueError("stage must be a card-order event stage")
        if type(self.business_date) is not date:
            raise TypeError("business_date must be an exact date")
        for name in (
            "duration_ms",
            "accepted_count",
            "duplicate_count",
            "conflict_count",
            "quarantined_count",
        ):
            _validate_nonnegative_integer(name, getattr(self, name))

    def as_dict(self) -> dict[str, EventValue]:
        return {
            "run_id": self.run_id,
            "source_alias": self.source_alias.value,
            "institution_alias": self.institution_alias.value,
            "business_date": self.business_date.isoformat(),
            "stage": self.stage.value,
            "duration_ms": self.duration_ms,
            "accepted_count": self.accepted_count,
            "duplicate_count": self.duplicate_count,
            "conflict_count": self.conflict_count,
            "quarantined_count": self.quarantined_count,
        }


def _validate_run_id(value: object) -> None:
    if not isinstance(value, str):
        raise TypeError("run_id must be a string")
    if _ULID_PATTERN.fullmatch(value) is None:
        raise ValueError("run_id must be a canonical uppercase ULID")


def _map_safe_error_code(value: str | None) -> SafeErrorCode | None:
    return SafeErrorCode.from_raw(value)


def _validate_nonnegative_integer(field_name: str, value: object) -> None:
    if type(value) is not int:
        raise TypeError(f"{field_name} must be an integer")
    if value < 0:
        raise ValueError(f"{field_name} must be nonnegative")
