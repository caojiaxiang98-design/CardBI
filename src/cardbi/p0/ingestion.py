"""Commit one P0 input from immutable RAW, with no source execution boundary."""

from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
import re
from typing import Protocol, cast

from cardbi.ingestion.card_order2.controls import SourceRowControlsError
from cardbi.ingestion.card_order2.deduplication import RowClassification
from cardbi.ingestion.card_order2.pipeline import ingest_verified_card_order2
from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMN_INDEX
from cardbi.ingestion.card_order2.validation import (
    BatchRejectionCode,
    CardOrder2BatchRejected,
    read_card_order2_csv,
)
from cardbi.ingestion.raw_verifier import (
    RawPackageVerificationError,
    VerifiedRawPackage,
    verify_raw_package,
)
from cardbi.p0.contract import P0CampaignManifest
from cardbi.p0.repository import (
    P0CampaignConflictError,
    P0CampaignIntegrityError,
    P0EvidenceState,
    P0UnitEvidence,
    P0ManagedRawInputEvidence,
)
from cardbi.ingestion.raw_manifest import SourceEvidenceV2, parse_source_evidence
from cardbi.persistence.mapping import (
    InputCommitAttemptMetadata,
    PersistedCardOrderVersion,
    RowFindingCommand,
    build_input_commit_command,
)
from cardbi.persistence.models import (
    CommitDisposition,
    InputCommitCommand,
    InputCommitResult,
    P0RawInputEvidence,
)
from cardbi.persistence.repository import CommitEvidence
from cardbi.persistence.service import InputCommitService
from cardbi.security.safe_path import is_windows_reparse_point


class P0InputIntegrityError(RuntimeError):
    """Safe error: unresolved or contradictory evidence halts this unit."""

    def __init__(self) -> None:
        super().__init__("p0.input_integrity")


class P0InputStatus(StrEnum):
    COMMITTED = "committed"
    ALREADY_COMMITTED = "already_committed"
    INPUT_COMMITTED = "input_committed_attachment_pending"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True, repr=False)
class P0InputOutcome:
    """Input commit is distinct from campaign attachment and report publication."""

    campaign_id: str
    ordinal: int
    status: P0InputStatus
    input_version_id: str | None
    result: InputCommitResult
    safe_error_code: str | None = None

    def __repr__(self) -> str:
        return (
            f"P0InputOutcome(ordinal={self.ordinal}, status={self.status!r}, "
            f"has_input_version={self.input_version_id is not None})"
        )


class _InputEvidenceRepository(Protocol):
    def resolve_raw_input(
        self, campaign_id: str, ordinal: int, expected_manifest_sha256: str
    ) -> P0RawInputEvidence: ...

    def inspect_input_commit(self, input_version_id: str) -> CommitEvidence: ...

    def attach_input_evidence(
        self, campaign_id: str, ordinal: int, input_version_id: str, /
    ) -> P0UnitEvidence: ...

    def inspect_input_attachment(
        self, campaign_id: str, ordinal: int, input_version_id: str
    ) -> P0UnitEvidence | None: ...


class P0IngestionService:
    """Replay RAW locally; reuse the parser and bounded input-commit service."""

    def __init__(
        self,
        *,
        manifest: P0CampaignManifest,
        repository: _InputEvidenceRepository,
        input_commit_service: InputCommitService,
        raw_root: Path,
        max_data_bytes: int,
    ) -> None:
        if type(manifest) is not P0CampaignManifest:
            raise TypeError("an exact P0 manifest is required")
        manifest.verify_integrity()
        if type(max_data_bytes) is not int or max_data_bytes < 1:
            raise ValueError("max_data_bytes must be positive")
        self._manifest = manifest
        self._repository = repository
        self._commits = input_commit_service
        self._raw_root = raw_root
        self._max_data_bytes = max_data_bytes

    def commit_unit(self, campaign_id: str, ordinal: int) -> P0InputOutcome:
        """Commit/adopt one input, then attach only its proven exact lineage."""
        if (
            type(campaign_id) is not str
            or campaign_id != self._manifest.campaign_id
            or type(ordinal) is not int
            or not 1 <= ordinal <= len(self._manifest.units)
        ):
            raise P0InputIntegrityError
        try:
            return self._commit_unit(campaign_id, ordinal)
        except P0InputIntegrityError:
            raise
        except Exception:
            # Driver/parser/path exceptions can retain commands and source values.
            raise P0InputIntegrityError from None

    def _commit_unit(self, campaign_id: str, ordinal: int) -> P0InputOutcome:
        raw = self._repository.resolve_raw_input(
            campaign_id, ordinal, self._manifest.manifest_sha256
        )
        self._validate_raw_reference(raw, ordinal)
        directory = self._package_directory(raw)
        package = verify_raw_package(directory, 1, self._max_data_bytes)
        self._validate_package(raw, package)
        metadata = InputCommitAttemptMetadata(
            1,
            package.manifest.started_at,
            package.manifest.finished_at,
            raw.source_alias,
            raw.institution_alias,
        )
        rejection_code = None
        try:
            # Full numeric PAN is prohibited even when its checksum is invalid.
            _, rows = read_card_order2_csv(package.paths.data)
            if any(
                re.fullmatch(
                    r"[0-9]{12,19}", re.sub(r"[ -]", "", row[CARD_ORDER2_COLUMN_INDEX["卡号"]])
                )
                for row in rows
            ):
                raise CardOrder2BatchRejected(BatchRejectionCode.PROHIBITED_CARD_DATA)
            parsed = ingest_verified_card_order2(package)
            command = build_input_commit_command(
                parsed, package, CARD_ORDER2_COLUMN_INDEX, metadata
            )
        except (CardOrder2BatchRejected, SourceRowControlsError) as error:
            rejection_code = (
                error.code.value
                if isinstance(error, CardOrder2BatchRejected)
                else "INVALID_SOURCE_CONTROLS"
            )
            command = self._rejected_command(raw, package, metadata, rejection_code)
        # Detect changes between verification and parsing/mapping, before any DML.
        again = verify_raw_package(directory, 1, self._max_data_bytes)
        self._validate_package(raw, again)
        if again != package:
            raise P0InputIntegrityError
        candidate = command.candidate
        if candidate is None:
            if raw.input_version_id is not None:
                raise P0InputIntegrityError
            result = self._commits.commit(command)
            if result.disposition is not CommitDisposition.REJECTED:
                raise P0InputIntegrityError
            return P0InputOutcome(
                campaign_id,
                ordinal,
                P0InputStatus.REJECTED,
                None,
                result,
                rejection_code or "ROW_VALIDATION_REJECTED",
            )
        input_id = candidate.input_version_id
        if raw.input_version_id is not None and raw.input_version_id != input_id:
            raise P0InputIntegrityError
        evidence = self._repository.inspect_input_commit(input_id)
        if evidence.is_fully_committed:
            result = self._confirmed_result(command, evidence)
            result = replace(result, disposition=CommitDisposition.ALREADY_COMMITTED)
        else:
            if raw.input_version_id is not None or _has_partial_evidence(evidence):
                raise P0InputIntegrityError
            result = self._commits.commit(command)
            if result.disposition is CommitDisposition.REJECTED:
                return P0InputOutcome(
                    campaign_id,
                    ordinal,
                    P0InputStatus.REJECTED,
                    None,
                    result,
                    "INPUT_CONFLICT_REJECTED",
                )
            confirmed = self._repository.inspect_input_commit(input_id)
            self._confirmed_result(command, confirmed)
            if result.input_version_id != input_id:
                raise P0InputIntegrityError
        unit: P0UnitEvidence | None
        try:
            unit = self._repository.attach_input_evidence(campaign_id, ordinal, input_id)
        except P0CampaignConflictError, P0CampaignIntegrityError:
            raise P0InputIntegrityError from None
        except Exception:
            # Never retry blindly or adopt another unit's/another input's attachment.
            unit = self._repository.inspect_input_attachment(campaign_id, ordinal, input_id)
            if unit is None:
                return P0InputOutcome(
                    campaign_id,
                    ordinal,
                    P0InputStatus.INPUT_COMMITTED,
                    input_id,
                    result,
                    "INPUT_ATTACHMENT_PENDING",
                )
        self._validate_attachment(raw, unit, input_id)
        status = (
            P0InputStatus.ALREADY_COMMITTED
            if result.disposition is CommitDisposition.ALREADY_COMMITTED
            else P0InputStatus.COMMITTED
        )
        return P0InputOutcome(campaign_id, ordinal, status, input_id, result)

    def _validate_raw_reference(self, raw: P0RawInputEvidence, ordinal: int) -> None:
        unit = self._manifest.units[ordinal - 1]
        if type(raw) not in (P0RawInputEvidence, P0ManagedRawInputEvidence) or (
            raw.campaign_id != self._manifest.campaign_id
            or raw.manifest_sha256 != self._manifest.manifest_sha256
            or raw.ordinal != ordinal
            or raw.batch_identity != unit.batch_identity
            or raw.source_alias != unit.source_alias
            or len(
                {
                    raw.cli_row_count,
                    raw.cli_total_rows,
                    raw.parsed_row_count,
                    raw.manifest_raw_row_count,
                }
            )
            != 1
        ):
            raise P0InputIntegrityError
        raw.__post_init__()

    def _package_directory(self, raw: P0RawInputEvidence) -> Path:
        expected = (
            raw.source_alias,
            raw.batch_identity.institution_id,
            raw.batch_identity.business_date.isoformat(),
            raw.run_id,
        )
        if raw.relative_identity != "/".join(expected):
            raise P0InputIntegrityError
        root = self._raw_root.resolve(strict=True)
        current = root
        for name in expected:
            if name in {".", ".."} or "/" in name or "\\" in name or ":" in name:
                raise P0InputIntegrityError
            current = current / name
            if current.is_symlink() or is_windows_reparse_point(current.lstat()):
                raise P0InputIntegrityError
            if not current.is_dir() or not current.resolve(strict=True).is_relative_to(root):
                raise P0InputIntegrityError
        return current

    @staticmethod
    def _validate_package(raw: P0RawInputEvidence, package: VerifiedRawPackage) -> None:
        if (
            package.manifest.batch_identity != raw.batch_identity
            or package.manifest.run_id != raw.run_id
            or package.manifest.attempt != 1
            or package.actual_sha256 != raw.raw_sha256
            or package.manifest.raw_row_count != raw.manifest_raw_row_count
            or package.parsed_row_count != raw.parsed_row_count
        ):
            raise RawPackageVerificationError("durable RAW evidence mismatch")
        if type(raw) is P0ManagedRawInputEvidence and raw.managed_binding is not None:
            sidecar = package.paths.manifest.parent / "source-evidence.json"
            before = sidecar.lstat()
            if (
                sidecar.is_symlink()
                or is_windows_reparse_point(before)
                or not sidecar.is_file()
                or before.st_size > 65536
            ):
                raise RawPackageVerificationError("P0 source binding mismatch")
            with sidecar.open("rb") as stream:
                data = stream.read(65537)
            after = sidecar.lstat()
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_dev,
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
            ):
                raise RawPackageVerificationError("P0 source binding mismatch")
            source = parse_source_evidence(data)
            if (
                type(source) is not SourceEvidenceV2
                or source.capability_profile_id != raw.managed_binding.capability_profile_id
                or source.capability_profile_sha256 != raw.managed_binding.capability_profile_sha256
                or source.executable_sha256 != raw.cli_artifact_sha256
                or source.reported_version != raw.cli_version
            ):
                raise RawPackageVerificationError("P0 source binding mismatch")

    @staticmethod
    def _rejected_command(
        raw: P0RawInputEvidence,
        package: VerifiedRawPackage,
        metadata: InputCommitAttemptMetadata,
        code: str,
    ) -> InputCommitCommand:
        # Batch-wide rejection: verified row occurrences become safe findings;
        # never persist their prohibited source values as ODS facts.
        count = package.parsed_row_count
        return InputCommitCommand(
            raw.batch_identity,
            raw.run_id,
            1,
            None,
            package.actual_bytes,
            package.actual_sha256,
            package.manifest.raw_row_count,
            count,
            0,
            0,
            0,
            count,
            metadata.started_at,
            metadata.finished_at,
            raw.source_alias,
            raw.institution_alias,
            findings=tuple(
                RowFindingCommand(row_number, RowClassification.QUARANTINED, code, None, None)
                for row_number in range(2, count + 2)
            ),
        )

    @staticmethod
    def _confirmed_result(
        command: InputCommitCommand, evidence: CommitEvidence
    ) -> InputCommitResult:
        result = evidence.result
        candidate = command.candidate
        if (
            not evidence.is_fully_committed
            or result is None
            or candidate is None
            or evidence.input_version_id != candidate.input_version_id
            or result.input_version_id != candidate.input_version_id
            or (
                result.raw_count,
                result.parsed_count,
                result.accepted_count,
                result.duplicate_count,
                result.conflict_count,
                result.quarantined_count,
            )
            != (
                command.raw_count,
                command.parsed_count,
                command.accepted_count,
                command.duplicate_count,
                command.conflict_count,
                command.quarantined_count,
            )
            or evidence.member_row_version_ids
            != tuple(
                sorted(
                    cast(PersistedCardOrderVersion, version).row_version_id
                    for version in command.accepted_versions
                )
            )
        ):
            raise P0InputIntegrityError
        return result

    @staticmethod
    def _validate_attachment(raw: P0RawInputEvidence, unit: P0UnitEvidence, input_id: str) -> None:
        if type(unit) is not P0UnitEvidence or (
            unit.ordinal != raw.ordinal
            or unit.source_resource_id != raw.batch_identity.source_resource_id
            or unit.source_alias != raw.source_alias
            or unit.institution_id != raw.batch_identity.institution_id
            or unit.business_date != raw.batch_identity.business_date
            or unit.intent_token != raw.run_id
            or unit.smartbi_unit_id != raw.smartbi_unit_id
            or unit.smartbi_attempt_id != raw.smartbi_attempt_id
            or unit.smartbi_package_id != raw.smartbi_package_id
            or unit.input_version_id != input_id
            or unit.control_state != "complete"
            or not unit.formal_launch_consumed
            or unit.state is not P0EvidenceState.INPUT_COMMITTED
        ):
            raise P0InputIntegrityError


def _has_partial_evidence(evidence: CommitEvidence) -> bool:
    return any(
        (
            evidence.result is not None,
            evidence.attempt_status is not None,
            evidence.batch_status is not None,
            evidence.attempt_input_version_id is not None,
            bool(evidence.member_row_version_ids),
            bool(evidence.current_row_version_ids),
            evidence.checkpoint_is_consistent,
            evidence.member_identities_are_valid,
            evidence.finding_counts_match,
        )
    )
