"""Privacy-minimizing mapping from verified Round 1A results to persistence values."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
from typing import Mapping, TypedDict

from cardbi.ingestion.card_order2.deduplication import (
    ClassifiedRow,
    ClassificationResult,
    RowClassification,
    classify_rows,
)
from cardbi.ingestion.card_order2.input_version import build_input_version_candidate
from cardbi.ingestion.card_order2.models import CardOrder2Record, TimePrecision, TransactionStatus
from cardbi.ingestion.card_order2.pipeline import CardOrder2IngestionResult
from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMN_INDEX
from cardbi.ingestion.raw_verifier import VerifiedRawPackage
from cardbi.persistence.models import InputCommitCommand


_CANDIDATE_KEY_DOMAIN = "cardbi.card-order2.candidate-key.v1"
_ROW_VERSION_DOMAIN = "cardbi.card-order2.row-version.v1"


class _AnalyticsPayload(TypedDict):
    row_number: int
    source_resource_id: str
    first_observed_run_id: str
    raw_sha256: str
    transaction_time_source_text: str
    transaction_time_utc: datetime
    transaction_time_precision: TimePrecision
    institution_id: str
    institution_name: str
    payment_channel_id: str
    payment_channel_name: str
    payment_type_id: str
    payment_type_name: str
    owning_channel_id: str
    owning_channel_name: str
    merchant_id: str
    merchant_name: str
    transaction_type: str
    card_type: str
    currency: str
    amount_text: str
    amount: Decimal
    status: TransactionStatus
    bin6: str
    masked_card_group: str
    amount_band: str
    three_ds_fee_text: str
    three_ds_fee: Decimal
    three_ds_fee_tag: str
    payment_response_code: str
    payment_response_description: str
    risk_response_code: str
    risk_response_description: str


class RowMappingContractError(ValueError):
    """Raised for an association mismatch without retaining source values or paths."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"mapping.{code}")

    def __repr__(self) -> str:
        return f"RowMappingContractError(code={self.code!r})"


@dataclass(frozen=True, slots=True, repr=False)
class InputCommitAttemptMetadata:
    """Safe attempt metadata provided by the caller, never obtained from RAW paths."""

    attempt_number: int
    started_at: datetime
    finished_at: datetime
    source_alias: str
    institution_alias: str

    def __post_init__(self) -> None:
        if (
            type(self.attempt_number) is not int
            or self.attempt_number < 1
            or not _is_utc(self.started_at)
            or not _is_utc(self.finished_at)
            or self.finished_at < self.started_at
            or type(self.source_alias) is not str
            or not self.source_alias
            or type(self.institution_alias) is not str
            or not self.institution_alias
        ):
            raise ValueError("attempt metadata is invalid")

    def __repr__(self) -> str:
        return (
            "InputCommitAttemptMetadata("
            f"attempt_number={self.attempt_number}, has_source_alias=True, "
            "has_institution_alias=True)"
        )


@dataclass(frozen=True, slots=True, repr=False)
class PersistedCardOrderVersion:
    """Approved analytical fields for an accepted immutable ODS row version."""

    row_version_id: str
    row_number: int
    candidate_key_digest: str
    canonical_digest: str
    source_resource_id: str
    first_observed_run_id: str
    raw_sha256: str
    transaction_time_source_text: str
    transaction_time_utc: datetime
    transaction_time_precision: TimePrecision
    institution_id: str
    institution_name: str
    payment_channel_id: str
    payment_channel_name: str
    payment_type_id: str
    payment_type_name: str
    owning_channel_id: str
    owning_channel_name: str
    merchant_id: str
    merchant_name: str
    transaction_type: str
    card_type: str
    currency: str
    amount_text: str
    amount: Decimal
    status: TransactionStatus
    bin6: str
    masked_card_group: str
    amount_band: str
    three_ds_fee_text: str
    three_ds_fee: Decimal
    three_ds_fee_tag: str
    payment_response_code: str
    payment_response_description: str
    risk_response_code: str
    risk_response_description: str

    def __repr__(self) -> str:
        return (
            "PersistedCardOrderVersion("
            f"has_row_version_id=True, currency={self.currency!r}, status={self.status!r})"
        )


@dataclass(frozen=True, slots=True, repr=False)
class PersistedConflictVersion:
    """Approved analytical fields for one immutable in-batch conflict row version."""

    conflict_version_id: str
    row_number: int
    candidate_key_digest: str
    canonical_digest: str
    source_resource_id: str
    first_observed_run_id: str
    raw_sha256: str
    transaction_time_source_text: str
    transaction_time_utc: datetime
    transaction_time_precision: TimePrecision
    institution_id: str
    institution_name: str
    payment_channel_id: str
    payment_channel_name: str
    payment_type_id: str
    payment_type_name: str
    owning_channel_id: str
    owning_channel_name: str
    merchant_id: str
    merchant_name: str
    transaction_type: str
    card_type: str
    currency: str
    amount_text: str
    amount: Decimal
    status: TransactionStatus
    bin6: str
    masked_card_group: str
    amount_band: str
    three_ds_fee_text: str
    three_ds_fee: Decimal
    three_ds_fee_tag: str
    payment_response_code: str
    payment_response_description: str
    risk_response_code: str
    risk_response_description: str

    def __repr__(self) -> str:
        return (
            "PersistedConflictVersion("
            f"has_conflict_version_id=True, currency={self.currency!r}, status={self.status!r})"
        )


@dataclass(frozen=True, slots=True, repr=False)
class RowFindingCommand:
    """Safe evidence for a duplicate, conflict, or quarantined source row."""

    row_number: int
    classification: RowClassification
    issue_code: str | None
    candidate_key_digest: str | None
    canonical_digest: str | None

    def __post_init__(self) -> None:
        if self.classification is RowClassification.ACCEPTED:
            raise ValueError("row finding is invalid")

    def __repr__(self) -> str:
        return (
            "RowFindingCommand("
            f"row_number={self.row_number}, classification={self.classification!r}, "
            f"has_issue_code={self.issue_code is not None}, "
            f"has_candidate_key_digest={self.candidate_key_digest is not None}, "
            f"has_canonical_digest={self.canonical_digest is not None})"
        )


def build_input_commit_command(
    result: CardOrder2IngestionResult,
    package: VerifiedRawPackage,
    column_index: Mapping[str, int],
    attempt: InputCommitAttemptMetadata,
) -> InputCommitCommand:
    """Map verified data without reading RAW files or retaining sensitive identifiers in reprs."""
    _validate_boundary(result, package, column_index)
    records = _records_by_row_number(result.classification.parsed_records)
    rows = _rows_by_row_number(result.classification.rows)
    _validate_row_associations(rows, records)
    _validate_record_institutions(records, result.batch_identity.institution_id)
    _validate_counts(result.classification, package)
    _validate_candidate(result, package, records)

    accepted_versions: list[PersistedCardOrderVersion] = []
    conflict_versions: list[PersistedConflictVersion] = []
    findings: list[RowFindingCommand] = []
    for row_number, classified in sorted(rows.items()):
        record = records.get(row_number)
        candidate_digest = (
            _candidate_key_digest(
                result.batch_identity.source_resource_id,
                result.batch_identity.institution_id,
                record,
            )
            if record is not None
            else None
        )
        if classified.classification is RowClassification.ACCEPTED:
            if record is None or candidate_digest is None:
                raise RowMappingContractError("missing_accepted_record")
            accepted_versions.append(
                _accepted_version(record, candidate_digest, package, column_index)
            )
        elif classified.classification is RowClassification.CONFLICT:
            if record is None or candidate_digest is None:
                raise RowMappingContractError("missing_conflict_record")
            conflict_versions.append(
                _conflict_version(record, candidate_digest, package, column_index)
            )
            findings.append(_finding(classified, candidate_digest))
        else:
            findings.append(_finding(classified, candidate_digest))

    return InputCommitCommand(
        batch_identity=result.batch_identity,
        run_id=package.manifest.run_id,
        attempt_number=attempt.attempt_number,
        candidate=result.candidate,
        raw_size_bytes=package.actual_bytes,
        raw_sha256=package.actual_sha256,
        raw_count=package.manifest.raw_row_count,
        parsed_count=package.parsed_row_count,
        accepted_count=result.classification.accepted_count,
        duplicate_count=result.classification.duplicate_count,
        conflict_count=result.classification.conflict_count,
        quarantined_count=result.classification.quarantined_count,
        started_at=attempt.started_at,
        finished_at=attempt.finished_at,
        source_alias=attempt.source_alias,
        institution_alias=attempt.institution_alias,
        accepted_versions=tuple(accepted_versions),
        conflict_versions=tuple(conflict_versions),
        findings=tuple(findings),
    )


def _validate_boundary(
    result: CardOrder2IngestionResult,
    package: VerifiedRawPackage,
    column_index: Mapping[str, int],
) -> None:
    if (
        result.batch_identity != package.manifest.batch_identity
        or dict(column_index) != dict(CARD_ORDER2_COLUMN_INDEX)
        or (result.classification.is_committable != (result.candidate is not None))
    ):
        raise RowMappingContractError("invalid_boundary")


def _records_by_row_number(
    records: tuple[CardOrder2Record, ...],
) -> dict[int, CardOrder2Record]:
    output: dict[int, CardOrder2Record] = {}
    for record in records:
        if record.row_number in output:
            raise RowMappingContractError("duplicate_parsed_row_number")
        output[record.row_number] = record
    return output


def _rows_by_row_number(rows: tuple[ClassifiedRow, ...]) -> dict[int, ClassifiedRow]:
    output: dict[int, ClassifiedRow] = {}
    for row in rows:
        if row.row_number in output:
            raise RowMappingContractError("duplicate_classified_row_number")
        output[row.row_number] = row
    return output


def _validate_row_associations(
    rows: Mapping[int, ClassifiedRow], records: Mapping[int, CardOrder2Record]
) -> None:
    required_record_rows: set[int] = set()
    for row_number, row in rows.items():
        record = records.get(row_number)
        if row.classification is RowClassification.QUARANTINED:
            if record is not None or row.canonical_digest is not None:
                raise RowMappingContractError("invalid_quarantine_association")
            continue
        if record is None or row.canonical_digest is None:
            raise RowMappingContractError("missing_row_association")
        if row.canonical_digest != record.canonical_digest:
            raise RowMappingContractError("canonical_digest_mismatch")
        required_record_rows.add(row_number)
    if set(records) != required_record_rows:
        raise RowMappingContractError("missing_row_association")


def _validate_counts(classification: ClassificationResult, package: VerifiedRawPackage) -> None:
    actual_counts = {
        classification_type: sum(
            row.classification is classification_type for row in classification.rows
        )
        for classification_type in RowClassification
    }
    if (
        classification.accepted_count != actual_counts[RowClassification.ACCEPTED]
        or classification.duplicate_count != actual_counts[RowClassification.DUPLICATE]
        or classification.conflict_count != actual_counts[RowClassification.CONFLICT]
        or classification.quarantined_count != actual_counts[RowClassification.QUARANTINED]
        or package.parsed_row_count != len(classification.rows)
        or package.manifest.raw_row_count != package.parsed_row_count
    ):
        raise RowMappingContractError("invalid_counts")


def _validate_candidate(
    result: CardOrder2IngestionResult,
    package: VerifiedRawPackage,
    records: Mapping[int, CardOrder2Record],
) -> None:
    if result.candidate is None:
        return
    reconstructed = classify_rows(
        result.batch_identity,
        tuple(records[row_number] for row_number in sorted(records)),
    )
    if (
        result.classification.rows != reconstructed.rows
        or result.classification.accepted_records != reconstructed.accepted_records
    ):
        raise RowMappingContractError("classification_mismatch")
    expected = build_input_version_candidate(package, reconstructed)
    if result.candidate != expected:
        raise RowMappingContractError("candidate_mismatch")


def _validate_record_institutions(
    records: Mapping[int, CardOrder2Record], institution_id: str
) -> None:
    if any(record.institution_id != institution_id for record in records.values()):
        raise RowMappingContractError("invalid_record_institution")


def _candidate_key_digest(
    source_resource_id: str, institution_id: str, record: CardOrder2Record
) -> str:
    return _digest(
        _CANDIDATE_KEY_DOMAIN, source_resource_id, institution_id, record.system_trace_no
    )


def _row_version_id(candidate_key_digest: str, canonical_digest: str) -> str:
    return _digest(_ROW_VERSION_DOMAIN, candidate_key_digest, canonical_digest)


def _digest(domain: str, *parts: str) -> str:
    digest = hashlib.sha256()
    for value in (domain, *parts):
        encoded = value.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()


def _accepted_version(
    record: CardOrder2Record,
    candidate_key_digest: str,
    package: VerifiedRawPackage,
    column_index: Mapping[str, int],
) -> PersistedCardOrderVersion:
    return PersistedCardOrderVersion(
        row_version_id=_row_version_id(candidate_key_digest, record.canonical_digest),
        candidate_key_digest=candidate_key_digest,
        canonical_digest=record.canonical_digest,
        **_analytics_payload(
            record,
            column_index,
            source_resource_id=package.manifest.batch_identity.source_resource_id,
            run_id=package.manifest.run_id,
            raw_sha256=package.actual_sha256,
        ),
    )


def _conflict_version(
    record: CardOrder2Record,
    candidate_key_digest: str,
    package: VerifiedRawPackage,
    column_index: Mapping[str, int],
) -> PersistedConflictVersion:
    return PersistedConflictVersion(
        conflict_version_id=_row_version_id(candidate_key_digest, record.canonical_digest),
        candidate_key_digest=candidate_key_digest,
        canonical_digest=record.canonical_digest,
        **_analytics_payload(
            record,
            column_index,
            source_resource_id=package.manifest.batch_identity.source_resource_id,
            run_id=package.manifest.run_id,
            raw_sha256=package.actual_sha256,
        ),
    )


def map_card_order2_analytical_row(
    record: CardOrder2Record,
    column_index: Mapping[str, int],
    *,
    source_resource_id: str,
    run_id: str,
    raw_sha256: str,
) -> PersistedCardOrderVersion:
    """Map an already validated row with explicit provenance, without formal qualification.

    This pure projection is not a source gate or durable input receipt. Callers
    validate the whole source unit and its metadata before invoking it.
    """
    if dict(column_index) != dict(CARD_ORDER2_COLUMN_INDEX):
        raise RowMappingContractError("invalid_boundary")
    candidate_digest = _candidate_key_digest(source_resource_id, record.institution_id, record)
    return PersistedCardOrderVersion(
        row_version_id=_row_version_id(candidate_digest, record.canonical_digest),
        candidate_key_digest=candidate_digest,
        canonical_digest=record.canonical_digest,
        **_analytics_payload(
            record,
            column_index,
            source_resource_id=source_resource_id,
            run_id=run_id,
            raw_sha256=raw_sha256,
        ),
    )


def _analytics_payload(
    record: CardOrder2Record,
    column_index: Mapping[str, int],
    *,
    source_resource_id: str,
    run_id: str,
    raw_sha256: str,
) -> _AnalyticsPayload:
    values = record.raw_values
    return {
        "row_number": record.row_number,
        "source_resource_id": source_resource_id,
        "first_observed_run_id": run_id,
        "raw_sha256": raw_sha256,
        "transaction_time_source_text": record.transaction_time_text,
        "transaction_time_utc": record.transaction_time_utc,
        "transaction_time_precision": record.time_precision,
        "institution_id": record.institution_id,
        "institution_name": values[column_index["机构名称"]],
        "payment_channel_id": values[column_index["支付通道id"]],
        "payment_channel_name": values[column_index["支付通道名称"]],
        "payment_type_id": values[column_index["支付类型id"]],
        "payment_type_name": values[column_index["支付类型名称"]],
        "owning_channel_id": values[column_index["所属渠道id"]],
        "owning_channel_name": values[column_index["所属渠道"]],
        "merchant_id": values[column_index["商户号"]],
        "merchant_name": values[column_index["商户名称"]],
        "transaction_type": values[column_index["交易类型"]],
        "card_type": values[column_index["卡类型"]],
        "currency": record.currency,
        "amount_text": record.amount_text,
        "amount": record.amount,
        "status": record.status,
        "bin6": values[column_index["卡号前六位"]],
        "masked_card_group": values[column_index["卡号"]],
        "amount_band": values[column_index["金额区间"]],
        "three_ds_fee_text": record.three_ds_fee_text,
        "three_ds_fee": record.three_ds_fee,
        "three_ds_fee_tag": values[column_index["3DS交易标签"]],
        "payment_response_code": values[column_index["支付通道响应码"]],
        "payment_response_description": values[column_index["响应信息描述"]],
        "risk_response_code": values[column_index["风控响应码"]],
        "risk_response_description": values[column_index["风控响应描述信息"]],
    }


def _finding(classified: ClassifiedRow, candidate_key_digest: str | None) -> RowFindingCommand:
    return RowFindingCommand(
        row_number=classified.row_number,
        classification=classified.classification,
        issue_code=classified.issue_code.value if classified.issue_code is not None else None,
        candidate_key_digest=candidate_key_digest,
        canonical_digest=classified.canonical_digest,
    )


def _is_utc(value: object) -> bool:
    return (
        isinstance(value, datetime)
        and value.tzinfo is not None
        and value.utcoffset() == timedelta(0)
    )
