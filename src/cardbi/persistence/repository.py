"""Atomic SQLAlchemy Core repository for immutable MySQL input commits."""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
import hashlib
import json
from typing import TypeVar, cast

from sqlalchemy import Connection, RowMapping, and_, insert, or_, select, tuple_, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.sql.elements import ColumnElement

from cardbi.ingestion.card_order2.deduplication import RowClassification
from cardbi.ingestion.card_order2.input_version import InputVersionCandidate
from cardbi.ingestion.card_order2.schema import (
    CARD_ORDER2_DEDUP_VERSION,
    CARD_ORDER2_PARSER_VERSION,
    CARD_ORDER2_SCHEMA_VERSION,
)
from cardbi.persistence.mapping import (
    PersistedCardOrderVersion,
    PersistedConflictVersion,
    RowFindingCommand,
)
from cardbi.persistence.errors import raise_safe_persistence_error
from cardbi.persistence.models import (
    AttemptStatus,
    CommitDisposition,
    InputCommitCommand,
    InputCommitResult,
)
from cardbi.persistence.schema import (
    ingestion_attempt,
    ingestion_batch,
    ingestion_checkpoint,
    ingestion_row_finding,
    input_version,
    input_version_member,
    ods_card_order_conflict_version,
    ods_card_order_current,
    ods_card_order_version,
)


class CommitStage(StrEnum):
    """Named transaction boundaries used by rollback integration tests."""

    BATCH_LOCKED = "batch_locked"
    CHECKPOINT_LOCKED = "checkpoint_locked"
    ATTEMPT_RECORDED = "attempt_recorded"
    CONFLICTS_RECORDED = "conflicts_recorded"
    ROW_VERSIONS_RECORDED = "row_versions_recorded"
    INPUT_VERSION_RECORDED = "input_version_recorded"
    MEMBERSHIP_RECORDED = "membership_recorded"
    CURRENT_POINTERS_RECORDED = "current_pointers_recorded"
    FINDINGS_RECORDED = "findings_recorded"
    CHECKPOINT_ADVANCED = "checkpoint_advanced"
    FINALIZED = "finalized"


class PersistenceIntegrityError(RuntimeError):
    """A deterministic identity resolved to contradictory persisted evidence."""

    def __init__(self) -> None:
        super().__init__("persistence.integrity")


class InjectedCommitFailure(RuntimeError):
    """Test-only failpoint exception carrying no source or database details."""

    def __init__(self, stage: CommitStage) -> None:
        self.stage = stage
        super().__init__(f"persistence.injected_failure.{stage.value}")


@dataclass(frozen=True, slots=True)
class CommitEvidence:
    """Safe durable evidence used by later unknown-outcome recovery."""

    input_version_id: str
    result: InputCommitResult | None
    attempt_status: AttemptStatus | None
    batch_status: AttemptStatus | None
    attempt_input_version_id: str | None
    member_row_version_ids: tuple[str, ...]
    current_row_version_ids: tuple[str, ...]
    checkpoint_is_consistent: bool
    member_identities_are_valid: bool
    finding_counts_match: bool

    @property
    def is_fully_committed(self) -> bool:
        """Return whether every durable component needed for recovery reconciles."""
        return (
            self.result is not None
            and self.attempt_status is AttemptStatus.COMMITTED
            and self.batch_status is AttemptStatus.COMMITTED
            and self.attempt_input_version_id == self.input_version_id
            and self.result.checkpoint_business_date is not None
            and len(self.member_row_version_ids) == self.result.accepted_count
            and self.member_row_version_ids == self.current_row_version_ids
            and self.checkpoint_is_consistent
            and self.member_identities_are_valid
            and self.finding_counts_match
        )


_ANALYTICS_FIELDS = (
    "transaction_time_source_text",
    "transaction_time_utc",
    "transaction_time_precision",
    "institution_id",
    "institution_name",
    "payment_channel_id",
    "payment_channel_name",
    "payment_type_id",
    "payment_type_name",
    "owning_channel_id",
    "owning_channel_name",
    "merchant_id",
    "merchant_name",
    "transaction_type",
    "card_type",
    "currency",
    "amount_text",
    "amount",
    "status",
    "bin6",
    "masked_card_group",
    "amount_band",
    "three_ds_fee_text",
    "three_ds_fee",
    "three_ds_fee_tag",
    "payment_response_code",
    "payment_response_description",
    "risk_response_code",
    "risk_response_description",
)
_ROW_VERSION_DOMAIN = "cardbi.card-order2.row-version.v1"
_DML_BATCH_SIZE = 500
_T = TypeVar("_T")


class MySqlInputCommitRepository:
    """Commit one validated input command in one explicit MySQL transaction."""

    def __init__(
        self, connection: Connection, *, fail_after_stage: CommitStage | None = None
    ) -> None:
        self._connection = connection
        self._fail_after_stage = fail_after_stage

    def commit(self, command: InputCommitCommand) -> InputCommitResult:
        """Persist accepted input or rejected evidence atomically and idempotently."""
        try:
            _validate_command(command)
            with self._connection.begin():
                batch_id = self._lock_or_create_batch(command)
                self._failpoint(CommitStage.BATCH_LOCKED)
                checkpoint = self._lock_checkpoint(command)
                self._failpoint(CommitStage.CHECKPOINT_LOCKED)

                existing_attempt = self._existing_attempt(batch_id, command)
                if existing_attempt is not None:
                    return self._reconcile_replay(command, existing_attempt, checkpoint)

                if command.candidate is not None:
                    committed_attempt = self._attempt_for_input(command.candidate.input_version_id)
                    if committed_attempt is not None:
                        original_command = replace(
                            command, attempt_number=cast(int, committed_attempt["attempt_number"])
                        )
                        return self._reconcile_replay(
                            original_command, committed_attempt, checkpoint
                        )

                attempt_id = self._insert_attempt(batch_id, command)
                self._failpoint(CommitStage.ATTEMPT_RECORDED)
                if command.candidate is None:
                    return self._reject(
                        batch_id,
                        attempt_id,
                        command,
                        checkpoint,
                        conflict_versions=_conflict_versions(command),
                        findings=_findings(command),
                    )

                cross_batch_conflicts = self._cross_batch_conflicts(command)
                if cross_batch_conflicts:
                    conflict_versions, conflict_findings = _cross_batch_evidence(
                        cross_batch_conflicts
                    )
                    return self._reject(
                        batch_id,
                        attempt_id,
                        command,
                        checkpoint,
                        conflict_versions=conflict_versions,
                        findings=(*_findings(command), *conflict_findings),
                    )

                return self._commit_candidate(batch_id, attempt_id, command, checkpoint)
        except DBAPIError as error:
            raise_safe_persistence_error(error)

    def inspect_commit(self, input_version_id: str) -> CommitEvidence:
        """Read safe ledger, membership, pointer, and checkpoint evidence."""
        try:
            with self._connection.begin() as transaction:
                evidence = self._inspect_commit(input_version_id)
                transaction.rollback()
                return evidence
        except DBAPIError as error:
            raise_safe_persistence_error(error)

    def _inspect_commit(self, input_version_id: str) -> CommitEvidence:
        input_id = _digest_bytes(input_version_id)
        statement = (
            select(
                input_version,
                ingestion_attempt.c.attempt_id.label("attempt_id"),
                ingestion_attempt.c.status.label("attempt_status"),
                ingestion_attempt.c.committed_input_version_id.label("attempt_input_version_id"),
                ingestion_batch.c.source_resource_id,
                ingestion_batch.c.institution_id,
                ingestion_batch.c.status.label("batch_status"),
            )
            .select_from(
                input_version.join(
                    ingestion_attempt,
                    and_(
                        input_version.c.batch_id == ingestion_attempt.c.batch_id,
                        input_version.c.run_id == ingestion_attempt.c.run_id,
                        input_version.c.attempt_number == ingestion_attempt.c.attempt_number,
                    ),
                ).join(ingestion_batch, input_version.c.batch_id == ingestion_batch.c.batch_id)
            )
            .where(input_version.c.input_version_id == input_id)
        )
        row = self._connection.execute(statement).mappings().one_or_none()
        if row is None:
            return CommitEvidence(
                input_version_id=input_version_id,
                result=None,
                attempt_status=None,
                batch_status=None,
                attempt_input_version_id=None,
                member_row_version_ids=(),
                current_row_version_ids=(),
                checkpoint_is_consistent=False,
                member_identities_are_valid=False,
                finding_counts_match=False,
            )

        member_rows = self._connection.execute(
            select(
                input_version_member.c.row_version_id,
                ods_card_order_version.c.candidate_key_digest,
                ods_card_order_version.c.canonical_digest,
            )
            .select_from(
                input_version_member.outerjoin(
                    ods_card_order_version,
                    input_version_member.c.row_version_id
                    == ods_card_order_version.c.row_version_id,
                )
            )
            .where(input_version_member.c.input_version_id == input_id)
            .order_by(input_version_member.c.row_version_id)
        ).all()
        members = tuple(cast(bytes, member.row_version_id).hex() for member in member_rows)
        member_canonical_digests = tuple(
            cast(bytes, member.canonical_digest).hex()
            for member in member_rows
            if member.canonical_digest is not None
        )
        member_identities_are_valid = all(
            member.candidate_key_digest is not None
            and member.canonical_digest is not None
            and cast(bytes, member.row_version_id).hex()
            == _row_version_identity(
                cast(bytes, member.candidate_key_digest).hex(),
                cast(bytes, member.canonical_digest).hex(),
            )
            for member in member_rows
        ) and row["accepted_content_sha256"] == _digest_bytes(
            _canonical_content_digest(member_canonical_digests)
        )
        current = (
            tuple(
                value.hex()
                for value in self._connection.execute(
                    select(ods_card_order_current.c.row_version_id)
                    .where(
                        ods_card_order_current.c.row_version_id.in_(
                            tuple(bytes.fromhex(v) for v in members)
                        )
                    )
                    .order_by(ods_card_order_current.c.row_version_id)
                ).scalars()
            )
            if members
            else ()
        )
        checkpoint_date = self._connection.execute(
            select(ingestion_checkpoint.c.confirmed_business_date).where(
                ingestion_checkpoint.c.source_resource_id == row["source_resource_id"],
                ingestion_checkpoint.c.institution_id == row["institution_id"],
            )
        ).scalar_one_or_none()
        committed_dates = tuple(
            self._connection.execute(
                select(ingestion_batch.c.business_date)
                .join(input_version, input_version.c.batch_id == ingestion_batch.c.batch_id)
                .where(
                    ingestion_batch.c.source_resource_id == row["source_resource_id"],
                    ingestion_batch.c.institution_id == row["institution_id"],
                )
                .distinct()
                .order_by(ingestion_batch.c.business_date)
            ).scalars()
        )
        checkpoint_is_consistent = (
            checkpoint_date is not None
            and checkpoint_date == _maximum_contiguous_date(committed_dates)
        )
        finding_classes = tuple(
            self._connection.execute(
                select(ingestion_row_finding.c.classification).where(
                    ingestion_row_finding.c.attempt_id == row["attempt_id"]
                )
            ).scalars()
        )
        finding_counts_match = (
            finding_classes.count(RowClassification.DUPLICATE.value) == row["duplicate_count"]
            and finding_classes.count(RowClassification.CONFLICT.value) == row["conflict_count"]
            and finding_classes.count(RowClassification.QUARANTINED.value)
            == row["quarantined_count"]
            and len(finding_classes)
            == row["duplicate_count"] + row["conflict_count"] + row["quarantined_count"]
        )
        result = _result_from_input_row(row, CommitDisposition.ALREADY_COMMITTED, checkpoint_date)
        return CommitEvidence(
            input_version_id=input_version_id,
            result=result,
            attempt_status=AttemptStatus(row["attempt_status"]),
            batch_status=AttemptStatus(row["batch_status"]),
            attempt_input_version_id=(
                cast(bytes, row["attempt_input_version_id"]).hex()
                if row["attempt_input_version_id"] is not None
                else None
            ),
            member_row_version_ids=members,
            current_row_version_ids=current,
            checkpoint_is_consistent=checkpoint_is_consistent,
            member_identities_are_valid=member_identities_are_valid,
            finding_counts_match=finding_counts_match,
        )

    def _lock_or_create_batch(self, command: InputCommitCommand) -> int:
        condition = _batch_condition(command)
        batch_id = self._connection.execute(
            select(ingestion_batch.c.batch_id).where(condition).with_for_update()
        ).scalar_one_or_none()
        if batch_id is not None:
            return cast(int, batch_id)
        return self._insert_batch(command)

    def _insert_batch(self, command: InputCommitCommand) -> int:
        created_at = _mysql_datetime(command.started_at)
        statement = mysql_insert(ingestion_batch).values(
            source_resource_id=command.batch_identity.source_resource_id,
            institution_id=command.batch_identity.institution_id,
            business_date=command.batch_identity.business_date,
            status=AttemptStatus.RUNNING.value,
            created_at_utc=created_at,
            updated_at_utc=created_at,
        )
        self._connection.execute(
            statement.on_duplicate_key_update(batch_id=ingestion_batch.c.batch_id)
        )
        batch_id = self._connection.execute(
            select(ingestion_batch.c.batch_id).where(_batch_condition(command)).with_for_update()
        ).scalar_one_or_none()
        if type(batch_id) is not int:
            raise PersistenceIntegrityError
        return batch_id

    def _lock_checkpoint(self, command: InputCommitCommand) -> RowMapping | None:
        return (
            self._connection.execute(
                select(ingestion_checkpoint)
                .where(
                    ingestion_checkpoint.c.source_resource_id
                    == command.batch_identity.source_resource_id,
                    ingestion_checkpoint.c.institution_id == command.batch_identity.institution_id,
                )
                .with_for_update()
            )
            .mappings()
            .one_or_none()
        )

    def _existing_attempt(self, batch_id: int, command: InputCommitCommand) -> RowMapping | None:
        return (
            self._connection.execute(
                select(ingestion_attempt).where(
                    ingestion_attempt.c.batch_id == batch_id,
                    ingestion_attempt.c.run_id == command.run_id,
                    ingestion_attempt.c.attempt_number == command.attempt_number,
                )
            )
            .mappings()
            .one_or_none()
        )

    def _attempt_for_input(self, input_version_id: str) -> RowMapping | None:
        return (
            self._connection.execute(
                select(ingestion_attempt)
                .join(
                    input_version,
                    and_(
                        input_version.c.batch_id == ingestion_attempt.c.batch_id,
                        input_version.c.run_id == ingestion_attempt.c.run_id,
                        input_version.c.attempt_number == ingestion_attempt.c.attempt_number,
                    ),
                )
                .where(input_version.c.input_version_id == _digest_bytes(input_version_id))
                .with_for_update(read=True)
            )
            .mappings()
            .one_or_none()
        )

    def _insert_attempt(self, batch_id: int, command: InputCommitCommand) -> int:
        candidate = command.candidate
        versions = _candidate_versions(candidate)
        result = self._connection.execute(
            insert(ingestion_attempt).values(
                batch_id=batch_id,
                run_id=command.run_id,
                attempt_number=command.attempt_number,
                stage="input_commit",
                status=AttemptStatus.RUNNING.value,
                started_at_utc=_mysql_datetime(command.started_at),
                finished_at_utc=None,
                raw_sha256=_digest_bytes(command.raw_sha256),
                raw_size_bytes=command.raw_size_bytes,
                schema_version=versions[0],
                parser_version=versions[1],
                dedup_version=versions[2],
                raw_count=command.raw_count,
                parsed_count=command.parsed_count,
                accepted_count=command.accepted_count,
                duplicate_count=command.duplicate_count,
                conflict_count=command.conflict_count,
                quarantined_count=command.quarantined_count,
                safe_error_code=None,
                committed_input_version_id=None,
            )
        )
        primary_key = result.inserted_primary_key
        if primary_key is None or type(primary_key[0]) is not int:
            raise PersistenceIntegrityError
        return primary_key[0]

    def _reject(
        self,
        batch_id: int,
        attempt_id: int,
        command: InputCommitCommand,
        checkpoint: RowMapping | None,
        *,
        conflict_versions: Sequence[PersistedConflictVersion],
        findings: Sequence[RowFindingCommand],
    ) -> InputCommitResult:
        counts = _rejected_counts(command, findings)
        self._insert_or_verify_conflicts(batch_id, attempt_id, command, conflict_versions)
        self._failpoint(CommitStage.CONFLICTS_RECORDED)
        self._insert_findings(attempt_id, command, findings)
        self._failpoint(CommitStage.FINDINGS_RECORDED)
        self._connection.execute(
            update(ingestion_attempt)
            .where(ingestion_attempt.c.attempt_id == attempt_id)
            .values(
                status=AttemptStatus.REJECTED.value,
                finished_at_utc=_mysql_datetime(command.finished_at),
                safe_error_code="content_conflict" if conflict_versions else "not_committable",
                **counts,
            )
        )
        batch_has_input = (
            self._connection.execute(
                select(input_version.c.input_version_id)
                .where(input_version.c.batch_id == batch_id)
                .limit(1)
            ).first()
            is not None
        )
        self._connection.execute(
            update(ingestion_batch)
            .where(ingestion_batch.c.batch_id == batch_id)
            .values(
                status=(
                    AttemptStatus.COMMITTED.value
                    if batch_has_input
                    else AttemptStatus.REJECTED.value
                ),
                updated_at_utc=_mysql_datetime(command.finished_at),
            )
        )
        self._failpoint(CommitStage.FINALIZED)
        return _rejected_result(command, counts, _checkpoint_date(checkpoint))

    def _cross_batch_conflicts(
        self, command: InputCommitCommand
    ) -> tuple[PersistedCardOrderVersion, ...]:
        accepted = _accepted_versions(command)
        if not accepted:
            return ()
        keys = tuple(_digest_bytes(version.candidate_key_digest) for version in accepted)
        current_rows = self._connection.execute(
            select(
                ods_card_order_current.c.candidate_key_digest,
                ods_card_order_current.c.row_version_id,
            )
            .where(ods_card_order_current.c.candidate_key_digest.in_(keys))
            .with_for_update()
        ).all()
        row_version_ids = tuple(row_version_id for _, row_version_id in current_rows)
        canonical_by_version: dict[bytes, bytes] = (
            {
                cast(bytes, row_version_id): cast(bytes, canonical_digest)
                for row_version_id, canonical_digest in self._connection.execute(
                    select(
                        ods_card_order_version.c.row_version_id,
                        ods_card_order_version.c.canonical_digest,
                    ).where(ods_card_order_version.c.row_version_id.in_(row_version_ids))
                )
            }
            if row_version_ids
            else {}
        )
        if len(canonical_by_version) != len(row_version_ids):
            raise PersistenceIntegrityError
        current = {
            candidate.hex(): canonical_by_version[row_version_id].hex()
            for candidate, row_version_id in current_rows
        }
        return tuple(
            version
            for version in accepted
            if version.candidate_key_digest in current
            and current[version.candidate_key_digest] != version.canonical_digest
        )

    def _commit_candidate(
        self,
        batch_id: int,
        attempt_id: int,
        command: InputCommitCommand,
        checkpoint: RowMapping | None,
    ) -> InputCommitResult:
        candidate = cast(InputVersionCandidate, command.candidate)
        accepted = _accepted_versions(command)
        self._insert_or_verify_accepted_versions(batch_id, command, accepted)
        self._failpoint(CommitStage.ROW_VERSIONS_RECORDED)

        self._insert_input_version(batch_id, candidate, command)
        self._failpoint(CommitStage.INPUT_VERSION_RECORDED)
        input_id = _digest_bytes(candidate.input_version_id)
        for versions in _chunks(accepted):
            self._connection.execute(
                insert(input_version_member),
                [
                    {
                        "input_version_id": input_id,
                        "row_version_id": _digest_bytes(version.row_version_id),
                        "created_at_utc": _mysql_datetime(command.finished_at),
                    }
                    for version in versions
                ],
            )
        self._failpoint(CommitStage.MEMBERSHIP_RECORDED)

        self._insert_or_verify_current_pointers(command, accepted)
        self._failpoint(CommitStage.CURRENT_POINTERS_RECORDED)

        self._insert_findings(attempt_id, command, _findings(command))
        self._failpoint(CommitStage.FINDINGS_RECORDED)
        checkpoint_date = self._advance_checkpoint(command, checkpoint)
        self._failpoint(CommitStage.CHECKPOINT_ADVANCED)

        self._connection.execute(
            update(ingestion_attempt)
            .where(ingestion_attempt.c.attempt_id == attempt_id)
            .values(
                status=AttemptStatus.COMMITTED.value,
                finished_at_utc=_mysql_datetime(command.finished_at),
                safe_error_code=None,
                committed_input_version_id=input_id,
            )
        )
        self._connection.execute(
            update(ingestion_batch)
            .where(ingestion_batch.c.batch_id == batch_id)
            .values(
                status=AttemptStatus.COMMITTED.value,
                updated_at_utc=_mysql_datetime(command.finished_at),
            )
        )
        self._failpoint(CommitStage.FINALIZED)
        return _result(
            command, CommitDisposition.COMMITTED, candidate.input_version_id, checkpoint_date
        )

    def _insert_or_verify_accepted_versions(
        self,
        batch_id: int,
        command: InputCommitCommand,
        versions: Sequence[PersistedCardOrderVersion],
    ) -> None:
        for version_chunk in _chunks(versions):
            row_ids = tuple(_digest_bytes(version.row_version_id) for version in version_chunk)
            identities = tuple(
                (
                    _digest_bytes(version.candidate_key_digest),
                    _digest_bytes(version.canonical_digest),
                )
                for version in version_chunk
            )
            existing_rows = (
                self._connection.execute(
                    select(ods_card_order_version).where(
                        or_(
                            ods_card_order_version.c.row_version_id.in_(row_ids),
                            tuple_(
                                ods_card_order_version.c.candidate_key_digest,
                                ods_card_order_version.c.canonical_digest,
                            ).in_(identities),
                        )
                    )
                )
                .mappings()
                .all()
            )
            by_id = {row["row_version_id"]: row for row in existing_rows}
            by_identity = {
                (row["candidate_key_digest"], row["canonical_digest"]): row for row in existing_rows
            }
            inserts: list[dict[str, object]] = []
            for version in version_chunk:
                row_id = _digest_bytes(version.row_version_id)
                identity = (
                    _digest_bytes(version.candidate_key_digest),
                    _digest_bytes(version.canonical_digest),
                )
                existing = by_id.get(row_id) or by_identity.get(identity)
                semantic = _accepted_semantic_values(version)
                if existing is not None:
                    _require_matching(existing, semantic)
                    if existing["row_version_id"] != row_id:
                        raise PersistenceIntegrityError
                    continue
                inserts.append(
                    {
                        **semantic,
                        "first_observed_batch_id": batch_id,
                        "first_observed_run_id": version.first_observed_run_id,
                        "raw_sha256": _digest_bytes(version.raw_sha256),
                        "observed_at_utc": _mysql_datetime(command.finished_at),
                        "committed_at_utc": _mysql_datetime(command.finished_at),
                    }
                )
            if inserts:
                self._connection.execute(insert(ods_card_order_version), inserts)

    def _insert_or_verify_current_pointers(
        self,
        command: InputCommitCommand,
        versions: Sequence[PersistedCardOrderVersion],
    ) -> None:
        for version_chunk in _chunks(versions):
            keys = tuple(_digest_bytes(version.candidate_key_digest) for version in version_chunk)
            current_rows = self._connection.execute(
                select(
                    ods_card_order_current.c.candidate_key_digest,
                    ods_card_order_current.c.row_version_id,
                ).where(ods_card_order_current.c.candidate_key_digest.in_(keys))
            ).all()
            existing: dict[bytes, bytes] = {
                cast(bytes, row.candidate_key_digest): cast(bytes, row.row_version_id)
                for row in current_rows
            }
            inserts: list[dict[str, object]] = []
            for version in version_chunk:
                key = _digest_bytes(version.candidate_key_digest)
                row_id = _digest_bytes(version.row_version_id)
                current_id = existing.get(key)
                if current_id is not None:
                    if current_id != row_id:
                        raise PersistenceIntegrityError
                    continue
                inserts.append(
                    {
                        "candidate_key_digest": key,
                        "row_version_id": row_id,
                        "created_at_utc": _mysql_datetime(command.finished_at),
                        "updated_at_utc": _mysql_datetime(command.finished_at),
                    }
                )
            if inserts:
                self._connection.execute(insert(ods_card_order_current), inserts)

    def _insert_or_verify_conflicts(
        self,
        batch_id: int,
        attempt_id: int,
        command: InputCommitCommand,
        versions: Sequence[PersistedConflictVersion],
    ) -> None:
        for version_chunk in _chunks(versions):
            conflict_ids = tuple(
                _digest_bytes(version.conflict_version_id) for version in version_chunk
            )
            existing_rows = (
                self._connection.execute(
                    select(ods_card_order_conflict_version).where(
                        ods_card_order_conflict_version.c.conflict_version_id.in_(conflict_ids)
                    )
                )
                .mappings()
                .all()
            )
            by_id = {row["conflict_version_id"]: row for row in existing_rows}
            inserts: list[dict[str, object]] = []
            pending: dict[bytes, Mapping[str, object]] = {}
            for version in version_chunk:
                conflict_id = _digest_bytes(version.conflict_version_id)
                semantic = _conflict_semantic_values(version)
                existing = by_id.get(conflict_id)
                if existing is not None:
                    _require_matching(existing, semantic)
                    continue
                values: dict[str, object] = {
                    **semantic,
                    "attempt_id": attempt_id,
                    "first_observed_batch_id": batch_id,
                    "first_observed_run_id": version.first_observed_run_id,
                    "raw_sha256": _digest_bytes(version.raw_sha256),
                    "observed_at_utc": _mysql_datetime(command.finished_at),
                    "committed_at_utc": _mysql_datetime(command.finished_at),
                }
                previous = pending.get(conflict_id)
                if previous is not None:
                    if previous != values:
                        raise PersistenceIntegrityError
                    continue
                pending[conflict_id] = values
                inserts.append(values)
            if inserts:
                self._connection.execute(insert(ods_card_order_conflict_version), inserts)

    def _insert_input_version(
        self, batch_id: int, candidate: InputVersionCandidate, command: InputCommitCommand
    ) -> None:
        values = _input_values(batch_id, candidate, command)
        existing = (
            self._connection.execute(
                select(input_version).where(
                    input_version.c.input_version_id == _digest_bytes(candidate.input_version_id)
                )
            )
            .mappings()
            .one_or_none()
        )
        if existing is not None:
            _require_matching(existing, values)
            raise PersistenceIntegrityError
        self._connection.execute(insert(input_version).values(**values))

    def _insert_findings(
        self,
        attempt_id: int,
        command: InputCommitCommand,
        findings: Sequence[RowFindingCommand],
    ) -> None:
        for finding_chunk in _chunks(findings):
            self._connection.execute(
                insert(ingestion_row_finding),
                [_finding_values(attempt_id, command, finding) for finding in finding_chunk],
            )

    def _advance_checkpoint(
        self, command: InputCommitCommand, checkpoint: RowMapping | None
    ) -> date:
        business_date = command.batch_identity.business_date
        updated_at = _mysql_datetime(command.finished_at)
        if checkpoint is None:
            self._connection.execute(
                insert(ingestion_checkpoint).values(
                    source_resource_id=command.batch_identity.source_resource_id,
                    institution_id=command.batch_identity.institution_id,
                    confirmed_business_date=business_date,
                    revision=1,
                    updated_at_utc=updated_at,
                )
            )
            return business_date

        confirmed = cast(date, checkpoint["confirmed_business_date"])
        if business_date <= confirmed:
            return confirmed
        committed_dates = tuple(
            self._connection.execute(
                select(ingestion_batch.c.business_date)
                .join(input_version, input_version.c.batch_id == ingestion_batch.c.batch_id)
                .where(
                    ingestion_batch.c.source_resource_id
                    == command.batch_identity.source_resource_id,
                    ingestion_batch.c.institution_id == command.batch_identity.institution_id,
                    ingestion_batch.c.business_date > confirmed,
                )
                .distinct()
                .order_by(ingestion_batch.c.business_date)
            ).scalars()
        )
        contiguous = confirmed
        for committed_date in committed_dates:
            expected = contiguous + timedelta(days=1)
            if committed_date != expected:
                break
            contiguous = committed_date
        if contiguous == confirmed:
            return confirmed
        revision = cast(int, checkpoint["revision"])
        result = self._connection.execute(
            update(ingestion_checkpoint)
            .where(
                ingestion_checkpoint.c.checkpoint_id == checkpoint["checkpoint_id"],
                ingestion_checkpoint.c.revision == revision,
            )
            .values(
                confirmed_business_date=contiguous,
                revision=revision + 1,
                updated_at_utc=updated_at,
            )
        )
        if result.rowcount != 1:
            raise PersistenceIntegrityError
        return contiguous

    def _reconcile_replay(
        self,
        command: InputCommitCommand,
        attempt: RowMapping,
        checkpoint: RowMapping | None,
    ) -> InputCommitResult:
        status = AttemptStatus(attempt["status"])
        if status is AttemptStatus.COMMITTED and command.candidate is not None:
            _require_matching(attempt, _attempt_evidence(command))
            candidate = command.candidate
            if attempt["committed_input_version_id"] != _digest_bytes(candidate.input_version_id):
                raise PersistenceIntegrityError
            row = (
                self._connection.execute(
                    select(input_version).where(
                        input_version.c.input_version_id
                        == _digest_bytes(candidate.input_version_id)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise PersistenceIntegrityError
            _require_matching(
                row, _input_values(cast(int, attempt["batch_id"]), candidate, command)
            )
            accepted = _accepted_versions(command)
            members = set(
                self._connection.execute(
                    select(input_version_member.c.row_version_id).where(
                        input_version_member.c.input_version_id
                        == _digest_bytes(candidate.input_version_id)
                    )
                ).scalars()
            )
            expected = {_digest_bytes(version.row_version_id) for version in accepted}
            if members != expected:
                raise PersistenceIntegrityError
            for version in accepted:
                row = (
                    self._connection.execute(
                        select(ods_card_order_version).where(
                            ods_card_order_version.c.row_version_id
                            == _digest_bytes(version.row_version_id)
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if row is None:
                    raise PersistenceIntegrityError
                _require_matching(row, _accepted_semantic_values(version))
            current = (
                set(
                    self._connection.execute(
                        select(ods_card_order_current.c.row_version_id).where(
                            ods_card_order_current.c.row_version_id.in_(tuple(expected))
                        )
                    ).scalars()
                )
                if expected
                else set()
            )
            if current != expected:
                raise PersistenceIntegrityError
            if not self._inspect_commit(candidate.input_version_id).is_fully_committed:
                raise PersistenceIntegrityError
            return _result(
                command,
                CommitDisposition.ALREADY_COMMITTED,
                candidate.input_version_id,
                _checkpoint_date(checkpoint),
            )
        if status is AttemptStatus.REJECTED:
            _require_matching(attempt, _attempt_identity_evidence(command))
            counts = self._reconcile_rejected(command, cast(int, attempt["attempt_id"]), attempt)
            return _rejected_result(command, counts, _checkpoint_date(checkpoint))
        raise PersistenceIntegrityError

    def _reconcile_rejected(
        self, command: InputCommitCommand, attempt_id: int, attempt: RowMapping
    ) -> Mapping[str, int]:
        finding_rows = (
            self._connection.execute(
                select(ingestion_row_finding).where(
                    ingestion_row_finding.c.attempt_id == attempt_id
                )
            )
            .mappings()
            .all()
        )
        original_findings = {finding.row_number: finding for finding in _findings(command)}
        accepted_by_row = {version.row_number: version for version in _accepted_versions(command)}
        expected_findings: list[RowFindingCommand] = []
        cross_versions: list[PersistedCardOrderVersion] = []
        for row in finding_rows:
            row_number = cast(int, row["row_number"])
            finding = original_findings.get(row_number)
            if finding is None and command.candidate is not None:
                version = accepted_by_row.get(row_number)
                if version is not None:
                    cross_versions.append(version)
                    _, generated = _cross_batch_evidence((version,))
                    finding = generated[0]
            if finding is None:
                raise PersistenceIntegrityError
            _require_matching(row, _finding_values(attempt_id, command, finding))
            expected_findings.append(finding)
        if not set(original_findings).issubset(
            {finding.row_number for finding in expected_findings}
        ) or (command.candidate is not None and not cross_versions):
            raise PersistenceIntegrityError

        expected_conflicts = (
            _conflict_versions(command)
            if command.candidate is None
            else _cross_batch_evidence(cross_versions)[0]
        )
        expected_by_id = {
            _digest_bytes(version.conflict_version_id): version for version in expected_conflicts
        }
        conflict_rows = (
            self._connection.execute(
                select(ods_card_order_conflict_version).where(
                    ods_card_order_conflict_version.c.conflict_version_id.in_(tuple(expected_by_id))
                )
            )
            .mappings()
            .all()
            if expected_by_id
            else []
        )
        if len(conflict_rows) != len(expected_by_id):
            raise PersistenceIntegrityError
        for row in conflict_rows:
            expected_conflict = expected_by_id.get(row["conflict_version_id"])
            if expected_conflict is None:
                raise PersistenceIntegrityError
            _require_matching(row, _conflict_semantic_values(expected_conflict))

        counts = _rejected_counts(command, expected_findings)
        _require_matching(attempt, counts)
        return counts

    def _failpoint(self, stage: CommitStage) -> None:
        if self._fail_after_stage is stage:
            raise InjectedCommitFailure(stage)


def _validate_command(command: InputCommitCommand) -> None:
    if type(command) is not InputCommitCommand:
        raise TypeError("command must be InputCommitCommand")
    accepted = _accepted_versions(command)
    conflicts = _conflict_versions(command)
    findings = _findings(command)
    if len(accepted) != command.accepted_count or len(findings) != (
        command.duplicate_count + command.conflict_count + command.quarantined_count
    ):
        raise PersistenceIntegrityError
    if command.candidate is None:
        if len(conflicts) != command.conflict_count:
            raise PersistenceIntegrityError
    elif conflicts or command.conflict_count or command.quarantined_count:
        raise PersistenceIntegrityError
    elif command.candidate.accepted_content_sha256 != _accepted_content_digest(accepted):
        raise PersistenceIntegrityError
    elif command.candidate.input_version_id != _input_version_identity(command.candidate):
        raise PersistenceIntegrityError

    expected_source = command.batch_identity.source_resource_id
    expected_institution = command.batch_identity.institution_id
    for accepted_version in accepted:
        _validate_version_lineage(command, accepted_version, expected_source, expected_institution)
        if accepted_version.row_number < 1:
            raise PersistenceIntegrityError
    for conflict_version in conflicts:
        _validate_version_lineage(command, conflict_version, expected_source, expected_institution)
        if conflict_version.row_number < 1:
            raise PersistenceIntegrityError
    for accepted_version in accepted:
        _digest_bytes(accepted_version.row_version_id)
        if accepted_version.row_version_id != _row_version_identity(
            accepted_version.candidate_key_digest, accepted_version.canonical_digest
        ):
            raise PersistenceIntegrityError
    for conflict_version in conflicts:
        _digest_bytes(conflict_version.conflict_version_id)
        if conflict_version.conflict_version_id != _row_version_identity(
            conflict_version.candidate_key_digest, conflict_version.canonical_digest
        ):
            raise PersistenceIntegrityError

    if len({version.row_version_id for version in accepted}) != len(accepted) or len(
        {version.candidate_key_digest for version in accepted}
    ) != len(accepted):
        raise PersistenceIntegrityError
    conflict_versions_by_id: dict[str, PersistedConflictVersion] = {}
    for conflict_version in conflicts:
        existing_version = conflict_versions_by_id.setdefault(
            conflict_version.conflict_version_id, conflict_version
        )
        if replace(conflict_version, row_number=existing_version.row_number) != existing_version:
            raise PersistenceIntegrityError

    classification_counts = {
        classification: sum(finding.classification is classification for finding in findings)
        for classification in (
            RowClassification.DUPLICATE,
            RowClassification.CONFLICT,
            RowClassification.QUARANTINED,
        )
    }
    if classification_counts != {
        RowClassification.DUPLICATE: command.duplicate_count,
        RowClassification.CONFLICT: command.conflict_count,
        RowClassification.QUARANTINED: command.quarantined_count,
    }:
        raise PersistenceIntegrityError
    for finding in findings:
        if finding.row_number < 1:
            raise PersistenceIntegrityError
        if finding.candidate_key_digest is not None:
            _digest_bytes(finding.candidate_key_digest)
        if finding.canonical_digest is not None:
            _digest_bytes(finding.canonical_digest)
    if len({finding.row_number for finding in findings}) != len(findings):
        raise PersistenceIntegrityError
    if len(
        {version.row_number for version in accepted} | {finding.row_number for finding in findings}
    ) != (len(accepted) + len(findings)):
        raise PersistenceIntegrityError


def _accepted_versions(command: InputCommitCommand) -> tuple[PersistedCardOrderVersion, ...]:
    if not all(type(version) is PersistedCardOrderVersion for version in command.accepted_versions):
        raise PersistenceIntegrityError
    return cast(tuple[PersistedCardOrderVersion, ...], command.accepted_versions)


def _validate_version_lineage(
    command: InputCommitCommand,
    version: PersistedCardOrderVersion | PersistedConflictVersion,
    expected_source: str,
    expected_institution: str,
) -> None:
    if (
        version.source_resource_id != expected_source
        or version.institution_id != expected_institution
        or version.first_observed_run_id != command.run_id
        or version.raw_sha256 != command.raw_sha256
    ):
        raise PersistenceIntegrityError
    _digest_bytes(version.candidate_key_digest)
    _digest_bytes(version.canonical_digest)
    _digest_bytes(version.raw_sha256)
    _mysql_datetime(version.transaction_time_utc)


def _conflict_versions(command: InputCommitCommand) -> tuple[PersistedConflictVersion, ...]:
    if not all(type(version) is PersistedConflictVersion for version in command.conflict_versions):
        raise PersistenceIntegrityError
    return cast(tuple[PersistedConflictVersion, ...], command.conflict_versions)


def _findings(command: InputCommitCommand) -> tuple[RowFindingCommand, ...]:
    if not all(type(finding) is RowFindingCommand for finding in command.findings):
        raise PersistenceIntegrityError
    return cast(tuple[RowFindingCommand, ...], command.findings)


def _cross_batch_evidence(
    versions: Sequence[PersistedCardOrderVersion],
) -> tuple[tuple[PersistedConflictVersion, ...], tuple[RowFindingCommand, ...]]:
    conflicts: list[PersistedConflictVersion] = []
    findings: list[RowFindingCommand] = []
    for version in versions:
        values = {
            name: getattr(version, name)
            for name in PersistedConflictVersion.__dataclass_fields__
            if name != "conflict_version_id"
        }
        conflicts.append(
            PersistedConflictVersion(conflict_version_id=version.row_version_id, **values)
        )
        findings.append(
            RowFindingCommand(
                row_number=version.row_number,
                classification=RowClassification.CONFLICT,
                issue_code="CROSS_BATCH_CONTENT_CONFLICT",
                candidate_key_digest=version.candidate_key_digest,
                canonical_digest=version.canonical_digest,
            )
        )
    return tuple(conflicts), tuple(findings)


def _candidate_versions(candidate: InputVersionCandidate | None) -> tuple[str, str, str]:
    if candidate is None:
        return (
            CARD_ORDER2_SCHEMA_VERSION,
            CARD_ORDER2_PARSER_VERSION,
            CARD_ORDER2_DEDUP_VERSION,
        )
    return candidate.schema_version, candidate.parser_version, candidate.dedup_version


def _attempt_evidence(command: InputCommitCommand) -> Mapping[str, object]:
    versions = _candidate_versions(command.candidate)
    return {
        "run_id": command.run_id,
        "attempt_number": command.attempt_number,
        "stage": "input_commit",
        "started_at_utc": _mysql_datetime(command.started_at),
        "raw_sha256": _digest_bytes(command.raw_sha256),
        "raw_size_bytes": command.raw_size_bytes,
        "schema_version": versions[0],
        "parser_version": versions[1],
        "dedup_version": versions[2],
        "raw_count": command.raw_count,
        "parsed_count": command.parsed_count,
        "accepted_count": command.accepted_count,
        "duplicate_count": command.duplicate_count,
        "conflict_count": command.conflict_count,
        "quarantined_count": command.quarantined_count,
    }


def _attempt_identity_evidence(command: InputCommitCommand) -> Mapping[str, object]:
    values = dict(_attempt_evidence(command))
    for name in ("accepted_count", "duplicate_count", "conflict_count", "quarantined_count"):
        values.pop(name)
    return values


def _rejected_counts(
    command: InputCommitCommand, findings: Sequence[RowFindingCommand]
) -> dict[str, int]:
    counts = {
        "duplicate_count": sum(
            finding.classification is RowClassification.DUPLICATE for finding in findings
        ),
        "conflict_count": sum(
            finding.classification is RowClassification.CONFLICT for finding in findings
        ),
        "quarantined_count": sum(
            finding.classification is RowClassification.QUARANTINED for finding in findings
        ),
    }
    counts["accepted_count"] = command.parsed_count - sum(counts.values())
    if counts["accepted_count"] < 0:
        raise PersistenceIntegrityError
    return counts


def _accepted_content_digest(versions: Sequence[PersistedCardOrderVersion]) -> str:
    return _canonical_content_digest(tuple(version.canonical_digest for version in versions))


def _canonical_content_digest(canonical_digests: Sequence[str]) -> str:
    payload = json.dumps(
        sorted(canonical_digests),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(payload).hexdigest()


def _input_version_identity(candidate: InputVersionCandidate) -> str:
    payload = {
        "batch_identity": {
            "source_resource_id": candidate.batch_identity.source_resource_id,
            "institution_id": candidate.batch_identity.institution_id,
            "business_date": candidate.batch_identity.business_date.isoformat(),
        },
        "run_id": candidate.run_id,
        "raw_sha256": candidate.raw_sha256,
        "schema_version": candidate.schema_version,
        "parser_version": candidate.parser_version,
        "dedup_version": candidate.dedup_version,
        "accepted_content_sha256": candidate.accepted_content_sha256,
        "raw_count": candidate.raw_count,
        "parsed_count": candidate.parsed_count,
        "accepted_count": candidate.accepted_count,
        "duplicate_count": candidate.duplicate_count,
        "conflict_count": candidate.conflict_count,
        "quarantined_count": candidate.quarantined_count,
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _row_version_identity(candidate_key_digest: str, canonical_digest: str) -> str:
    digest = hashlib.sha256()
    for value in (_ROW_VERSION_DOMAIN, candidate_key_digest, canonical_digest):
        encoded = value.encode()
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()


def _accepted_semantic_values(version: PersistedCardOrderVersion) -> dict[str, object]:
    values = _analytics_values(version)
    values.update(
        row_version_id=_digest_bytes(version.row_version_id),
        candidate_key_digest=_digest_bytes(version.candidate_key_digest),
        canonical_digest=_digest_bytes(version.canonical_digest),
        source_resource_id=version.source_resource_id,
    )
    return values


def _conflict_semantic_values(
    version: PersistedConflictVersion,
) -> dict[str, object]:
    values = _analytics_values(version)
    values.update(
        conflict_version_id=_digest_bytes(version.conflict_version_id),
        candidate_key_digest=_digest_bytes(version.candidate_key_digest),
        canonical_digest=_digest_bytes(version.canonical_digest),
        source_resource_id=version.source_resource_id,
    )
    return values


def _analytics_values(version: object) -> dict[str, object]:
    values = {name: getattr(version, name) for name in _ANALYTICS_FIELDS}
    values["transaction_time_utc"] = _mysql_datetime(cast(datetime, values["transaction_time_utc"]))
    values["transaction_time_precision"] = values["transaction_time_precision"].value
    values["status"] = values["status"].value
    return values


def _input_values(
    batch_id: int, candidate: InputVersionCandidate, command: InputCommitCommand
) -> dict[str, object]:
    return {
        "input_version_id": _digest_bytes(candidate.input_version_id),
        "batch_id": batch_id,
        "run_id": candidate.run_id,
        "attempt_number": command.attempt_number,
        "raw_sha256": _digest_bytes(candidate.raw_sha256),
        "schema_version": candidate.schema_version,
        "parser_version": candidate.parser_version,
        "dedup_version": candidate.dedup_version,
        "accepted_content_sha256": _digest_bytes(candidate.accepted_content_sha256),
        "raw_count": candidate.raw_count,
        "parsed_count": candidate.parsed_count,
        "accepted_count": candidate.accepted_count,
        "duplicate_count": candidate.duplicate_count,
        "conflict_count": candidate.conflict_count,
        "quarantined_count": candidate.quarantined_count,
        "committed_at_utc": _mysql_datetime(command.finished_at),
    }


def _finding_values(
    attempt_id: int, command: InputCommitCommand, finding: RowFindingCommand
) -> dict[str, object]:
    return {
        "attempt_id": attempt_id,
        "row_number": finding.row_number,
        "classification": finding.classification.value,
        "issue_code": finding.issue_code,
        "candidate_key_digest": (
            _digest_bytes(finding.candidate_key_digest)
            if finding.candidate_key_digest is not None
            else None
        ),
        "canonical_digest": (
            _digest_bytes(finding.canonical_digest)
            if finding.canonical_digest is not None
            else None
        ),
        "created_at_utc": _mysql_datetime(command.finished_at),
    }


def _require_matching(row: RowMapping, expected: Mapping[str, object]) -> None:
    if any(row[key] != value for key, value in expected.items()):
        raise PersistenceIntegrityError


def _result(
    command: InputCommitCommand,
    disposition: CommitDisposition,
    input_version_id: str | None,
    checkpoint_business_date: date | None,
) -> InputCommitResult:
    return InputCommitResult(
        disposition=disposition,
        input_version_id=input_version_id,
        raw_count=command.raw_count,
        parsed_count=command.parsed_count,
        accepted_count=command.accepted_count,
        duplicate_count=command.duplicate_count,
        conflict_count=command.conflict_count,
        quarantined_count=command.quarantined_count,
        checkpoint_business_date=checkpoint_business_date,
    )


def _rejected_result(
    command: InputCommitCommand,
    counts: Mapping[str, int],
    checkpoint_business_date: date | None,
) -> InputCommitResult:
    return InputCommitResult(
        disposition=CommitDisposition.REJECTED,
        input_version_id=None,
        raw_count=command.raw_count,
        parsed_count=command.parsed_count,
        accepted_count=counts["accepted_count"],
        duplicate_count=counts["duplicate_count"],
        conflict_count=counts["conflict_count"],
        quarantined_count=counts["quarantined_count"],
        checkpoint_business_date=checkpoint_business_date,
    )


def _result_from_input_row(
    row: RowMapping, disposition: CommitDisposition, checkpoint_date: date | None
) -> InputCommitResult:
    return InputCommitResult(
        disposition=disposition,
        input_version_id=cast(bytes, row["input_version_id"]).hex(),
        raw_count=cast(int, row["raw_count"]),
        parsed_count=cast(int, row["parsed_count"]),
        accepted_count=cast(int, row["accepted_count"]),
        duplicate_count=cast(int, row["duplicate_count"]),
        conflict_count=cast(int, row["conflict_count"]),
        quarantined_count=cast(int, row["quarantined_count"]),
        checkpoint_business_date=checkpoint_date,
    )


def _checkpoint_date(checkpoint: RowMapping | None) -> date | None:
    return None if checkpoint is None else cast(date, checkpoint["confirmed_business_date"])


def _maximum_contiguous_date(committed_dates: Sequence[date]) -> date | None:
    if not committed_dates:
        return None
    contiguous = committed_dates[0]
    for committed_date in committed_dates[1:]:
        if committed_date != contiguous + timedelta(days=1):
            break
        contiguous = committed_date
    return contiguous


def _chunks(values: Sequence[_T]) -> Iterator[Sequence[_T]]:
    for start in range(0, len(values), _DML_BATCH_SIZE):
        yield values[start : start + _DML_BATCH_SIZE]


def _batch_condition(command: InputCommitCommand) -> ColumnElement[bool]:
    return and_(
        ingestion_batch.c.source_resource_id == command.batch_identity.source_resource_id,
        ingestion_batch.c.institution_id == command.batch_identity.institution_id,
        ingestion_batch.c.business_date == command.batch_identity.business_date,
    )


def _digest_bytes(value: str) -> bytes:
    try:
        if len(value) != 64:
            raise ValueError
        return bytes.fromhex(value)
    except TypeError, ValueError:
        raise PersistenceIntegrityError from None


def _mysql_datetime(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise PersistenceIntegrityError
    return value.astimezone(timezone.utc).replace(tzinfo=None)
