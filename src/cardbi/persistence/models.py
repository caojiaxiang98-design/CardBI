"""Immutable, privacy-safe values crossing into input-commit persistence."""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import StrEnum

from cardbi.contracts import BatchIdentity
from cardbi.ingestion.card_order2.input_version import InputVersionCandidate


class AttemptStatus(StrEnum):
    """Closed lifecycle states persisted for one ingestion attempt."""

    RUNNING = "running"
    REJECTED = "rejected"
    COMMITTED = "committed"
    FAILED = "failed"


class CommitDisposition(StrEnum):
    """Safe outcome classes returned by the future repository boundary."""

    COMMITTED = "committed"
    ALREADY_COMMITTED = "already_committed"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True, repr=False)
class P0RawInputEvidence:
    """Durable campaign/source references, never caller-selected RAW paths."""

    campaign_id: str
    manifest_sha256: str
    ordinal: int
    batch_identity: BatchIdentity
    source_alias: str
    institution_alias: str
    run_id: str
    smartbi_unit_id: int
    smartbi_attempt_id: int
    smartbi_package_id: int
    relative_identity: str
    raw_sha256: str
    cli_row_count: int
    cli_total_rows: int
    parsed_row_count: int
    manifest_raw_row_count: int
    input_version_id: str | None

    def __post_init__(self) -> None:
        if (
            type(self.batch_identity) is not BatchIdentity
            or not _is_sha256(self.manifest_sha256)
            or not _is_sha256(self.run_id)
            or not _is_sha256(self.raw_sha256)
            or (self.input_version_id is not None and not _is_sha256(self.input_version_id))
            or any(
                type(value) is not int or value < 1
                for value in (
                    self.ordinal,
                    self.smartbi_unit_id,
                    self.smartbi_attempt_id,
                    self.smartbi_package_id,
                )
            )
            or any(
                type(value) is not int or value < 0
                for value in (
                    self.cli_row_count,
                    self.cli_total_rows,
                    self.parsed_row_count,
                    self.manifest_raw_row_count,
                )
            )
            or any(
                not _is_alias(value)
                for value in (
                    self.campaign_id,
                    self.source_alias,
                    self.institution_alias,
                    self.relative_identity,
                )
            )
        ):
            raise ValueError("P0 RAW input evidence is invalid")

    def __repr__(self) -> str:
        return (
            f"P0RawInputEvidence(ordinal={self.ordinal}, raw_count={self.manifest_raw_row_count}, "
            f"has_input_version={self.input_version_id is not None})"
        )


@dataclass(frozen=True, slots=True, repr=False)
class InputCommitCommand:
    """All safe inputs for one attempt; normal accepted facts require a candidate."""

    batch_identity: BatchIdentity
    run_id: str
    attempt_number: int
    candidate: InputVersionCandidate | None
    raw_size_bytes: int
    raw_sha256: str
    raw_count: int
    parsed_count: int
    accepted_count: int
    duplicate_count: int
    conflict_count: int
    quarantined_count: int
    started_at: datetime
    finished_at: datetime
    source_alias: str
    institution_alias: str
    accepted_versions: tuple[object, ...] = field(default=(), repr=False)
    conflict_versions: tuple[object, ...] = field(default=(), repr=False)
    findings: tuple[object, ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        """Reject identity drift before a database transaction can begin."""
        if (
            type(self.run_id) is not str
            or not self.run_id
            or type(self.attempt_number) is not int
            or self.attempt_number < 1
            or type(self.raw_size_bytes) is not int
            or self.raw_size_bytes < 0
            or not _is_sha256(self.raw_sha256)
            or any(
                type(count) is not int or count < 0
                for count in (
                    self.raw_count,
                    self.parsed_count,
                    self.accepted_count,
                    self.duplicate_count,
                    self.conflict_count,
                    self.quarantined_count,
                )
            )
            or self.parsed_count
            != self.accepted_count
            + self.duplicate_count
            + self.conflict_count
            + self.quarantined_count
            or not _is_utc(self.started_at)
            or not _is_utc(self.finished_at)
            or self.finished_at < self.started_at
            or not _is_alias(self.source_alias)
            or not _is_alias(self.institution_alias)
        ):
            raise ValueError("input commit command is invalid")
        if self.candidate is not None and (
            self.candidate.batch_identity != self.batch_identity
            or self.candidate.run_id != self.run_id
            or self.candidate.raw_sha256 != self.raw_sha256
            or (
                self.candidate.raw_count,
                self.candidate.parsed_count,
                self.candidate.accepted_count,
                self.candidate.duplicate_count,
                self.candidate.conflict_count,
                self.candidate.quarantined_count,
            )
            != (
                self.raw_count,
                self.parsed_count,
                self.accepted_count,
                self.duplicate_count,
                self.conflict_count,
                self.quarantined_count,
            )
        ):
            raise ValueError("input commit command is invalid")

    def __repr__(self) -> str:
        return (
            "InputCommitCommand("
            f"attempt_number={self.attempt_number}, has_candidate={self.candidate is not None}, "
            f"raw_count={self.raw_count}, parsed_count={self.parsed_count}, "
            f"accepted_count={self.accepted_count}, duplicate_count={self.duplicate_count}, "
            f"conflict_count={self.conflict_count}, quarantined_count={self.quarantined_count}, "
            f"accepted_version_count={len(self.accepted_versions)}, "
            f"conflict_version_count={len(self.conflict_versions)}, "
            f"finding_count={len(self.findings)})"
        )


@dataclass(frozen=True, slots=True, repr=False)
class InputCommitResult:
    """Safe aggregate outcome for an input-commit operation."""

    disposition: CommitDisposition
    input_version_id: str | None
    raw_count: int
    parsed_count: int
    accepted_count: int
    duplicate_count: int
    conflict_count: int
    quarantined_count: int
    checkpoint_business_date: date | None

    def __post_init__(self) -> None:
        """Keep returned aggregate evidence internally consistent and non-sensitive."""
        if (
            type(self.disposition) is not CommitDisposition
            or (self.input_version_id is not None and not _is_sha256(self.input_version_id))
            or any(
                type(count) is not int or count < 0
                for count in (
                    self.raw_count,
                    self.parsed_count,
                    self.accepted_count,
                    self.duplicate_count,
                    self.conflict_count,
                    self.quarantined_count,
                )
            )
            or (
                self.checkpoint_business_date is not None
                and type(self.checkpoint_business_date) is not date
            )
        ):
            raise ValueError("input commit result is invalid")

    def __repr__(self) -> str:
        return (
            "InputCommitResult("
            f"disposition={self.disposition!r}, has_input_version={self.input_version_id is not None}, "
            f"raw_count={self.raw_count}, parsed_count={self.parsed_count}, "
            f"accepted_count={self.accepted_count}, duplicate_count={self.duplicate_count}, "
            f"conflict_count={self.conflict_count}, quarantined_count={self.quarantined_count}, "
            f"has_checkpoint={self.checkpoint_business_date is not None})"
        )


def _is_sha256(value: object) -> bool:
    return (
        type(value) is str
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _is_utc(value: object) -> bool:
    return (
        isinstance(value, datetime)
        and value.tzinfo is not None
        and value.utcoffset() == timedelta(0)
    )


def _is_alias(value: object) -> bool:
    return type(value) is str and bool(value)
