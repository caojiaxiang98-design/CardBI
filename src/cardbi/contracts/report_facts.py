"""Fixed ODS evidence and DWD contracts, with no infrastructure imports at runtime."""

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from cardbi.contracts.report_input import (
    InputSelection,
    ReportInputManifest,
    SafeCode,
    _Contract,
    _count,
    _currency,
    _digest,
    _enum,
    _bool,
    _masked_group,
    _money,
    _reject,
    _text,
    _tuple_of,
    _utc,
    verify_manifest,
)

if TYPE_CHECKING:
    from cardbi.persistence.mapping import PersistedCardOrderVersion


class TransactionKind(StrEnum):
    CONSUMPTION = "consumption"
    RETURN = "return"
    REFUND = "refund"
    PREAUTHORIZATION = "preauthorization"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class FactDimensions(_Contract):
    business_date: date
    source_hour: int
    institution_id: str
    payment_channel_id: str
    owning_channel_id: str
    merchant_id: str
    currency: str
    transaction_type: str
    card_type: str
    bin6: str
    three_ds_tag: str
    payment_type_id: str
    response_code: str

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        if type(self.business_date) is not date:
            _reject()
        _count(self.source_hour)
        if self.source_hour > 23:
            _reject(SafeCode.INVALID_TIME)
        _text(self.institution_id, 128)
        _text(self.merchant_id)
        for value in (
            self.payment_channel_id,
            self.owning_channel_id,
            self.transaction_type,
            self.card_type,
            self.bin6,
            self.three_ds_tag,
            self.payment_type_id,
            self.response_code,
        ):
            _text(value, 128)
        _currency(self.currency)


@dataclass(frozen=True, slots=True, repr=False)
class InputEvidence(_Contract):
    selection: InputSelection
    committed_at_utc: datetime
    raw_count: int
    parsed_count: int
    accepted_count: int
    duplicate_count: int
    conflict_count: int
    quarantined_count: int
    member_sha256: str
    complete: bool

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        if not isinstance(self.selection, InputSelection):
            _reject()
        _utc(self.committed_at_utc)
        for value in (
            self.raw_count,
            self.parsed_count,
            self.accepted_count,
            self.duplicate_count,
            self.conflict_count,
            self.quarantined_count,
        ):
            _count(value)
        _digest(self.member_sha256)
        _bool(self.complete)
        if (
            self.parsed_count
            != self.accepted_count
            + self.duplicate_count
            + self.conflict_count
            + self.quarantined_count
            or self.raw_count < self.parsed_count
            or (self.complete and self.raw_count != self.parsed_count)
        ):
            _reject(SafeCode.INVALID_COUNT)


def _record(value: PersistedCardOrderVersion) -> None:
    """Validate existing frozen ODS values without importing its DB-loading package."""
    if (
        type(value).__name__ != "PersistedCardOrderVersion"
        or type(value).__module__ != "cardbi.persistence.mapping"
    ):
        _reject()
    for digest in (
        value.row_version_id,
        value.candidate_key_digest,
        value.canonical_digest,
        value.raw_sha256,
    ):
        _digest(digest)
    _count(value.row_number, 1)
    _money(value.amount)
    _money(value.three_ds_fee)
    _masked_group(value.masked_card_group, allow_empty=True)
    _currency(value.currency)
    _utc(value.transaction_time_utc)
    _text(value.source_resource_id)
    _text(value.institution_id, 128)
    _text(value.first_observed_run_id, 64)
    # Consume the existing TransactionStatus enum without importing ingestion's package.
    if (
        type(value.status).__name__ != "TransactionStatus"
        or type(value.status).__module__ != "cardbi.ingestion.card_order2.models"
        or value.status.value not in ("成功", "失败")
    ):
        _reject()


@dataclass(frozen=True, slots=True, repr=False)
class FixedInputRow(_Contract):
    record: PersistedCardOrderVersion
    selection: InputSelection
    batch_id: int
    observed_at_utc: datetime
    committed_at_utc: datetime

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _record(self.record)
        if not isinstance(self.selection, InputSelection):
            _reject()
        _count(self.batch_id, 1)
        _utc(self.observed_at_utc)
        _utc(self.committed_at_utc)
        if (
            self.observed_at_utc > self.committed_at_utc
            or self.record.source_resource_id != self.selection.batch_identity.source_resource_id
            or self.record.institution_id != self.selection.batch_identity.institution_id
        ):
            _reject(SafeCode.INPUT_MISMATCH)


@dataclass(frozen=True, slots=True, repr=False)
class FixedInputBundle(_Contract):
    manifest: ReportInputManifest
    evidence: tuple[InputEvidence, ...]
    rows: tuple[FixedInputRow, ...]

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        verify_manifest(self.manifest)
        _tuple_of(self.evidence, InputEvidence)
        _tuple_of(self.rows, FixedInputRow)
        selected = {item.input_version_id: item for item in self.manifest.inputs}
        if len(self.evidence) != len(selected) or {item.selection for item in self.evidence} != set(
            selected.values()
        ):
            _reject(SafeCode.INPUT_MISMATCH)
        members: set[tuple[str, str]] = set()
        for row in self.rows:
            if selected.get(row.selection.input_version_id) != row.selection:
                _reject(SafeCode.INPUT_MISMATCH)
            member = (row.selection.input_version_id, row.record.row_version_id)
            if member in members:
                _reject(SafeCode.MEMBER_MISMATCH)
            members.add(member)
            if row.committed_at_utc > self.manifest.cutoff_utc:
                _reject(SafeCode.INVALID_TIME)
        for item in self.evidence:
            count = sum(row.selection == item.selection for row in self.rows)
            if count != item.accepted_count:
                _reject(SafeCode.MEMBER_MISMATCH)
            if item.committed_at_utc > self.manifest.cutoff_utc:
                _reject(SafeCode.INVALID_TIME)
        # Reader verifies the durable member digest; this DTO cannot assert DB truth.


@dataclass(frozen=True, slots=True, repr=False)
class FactLineage(_Contract):
    input_version_id: str
    row_version_id: str
    batch_id: int
    run_id: str
    raw_sha256: str
    observed_at_utc: datetime
    committed_at_utc: datetime

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        for value in (self.input_version_id, self.row_version_id, self.raw_sha256):
            _digest(value)
        _count(self.batch_id, 1)
        _text(self.run_id, 64)
        _utc(self.observed_at_utc)
        _utc(self.committed_at_utc)
        if self.observed_at_utc > self.committed_at_utc:
            _reject(SafeCode.INVALID_TIME)


@dataclass(frozen=True, slots=True, repr=False)
class DwdFact(_Contract):
    record: PersistedCardOrderVersion
    dimensions: FactDimensions
    kind: TransactionKind
    confirmed_event_utc: datetime | None
    lineage: tuple[FactLineage, ...]

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _record(self.record)
        if not isinstance(self.dimensions, FactDimensions):
            _reject()
        _enum(self.kind, TransactionKind)
        _tuple_of(self.lineage, FactLineage, nonempty=True)
        if self.confirmed_event_utc is not None:
            _utc(self.confirmed_event_utc)
        if (
            self.record.institution_id != self.dimensions.institution_id
            or self.record.currency != self.dimensions.currency
            or self.record.transaction_type != self.dimensions.transaction_type
            or (self.record.bin6 or "unknown") != self.dimensions.bin6
            or any(item.row_version_id != self.record.row_version_id for item in self.lineage)
            or len({(item.input_version_id, item.row_version_id) for item in self.lineage})
            != len(self.lineage)
        ):
            _reject(SafeCode.MEMBER_MISMATCH)
        # The DWD builder must consult the manifest before setting confirmed_event_utc.


@dataclass(frozen=True, slots=True, repr=False)
class DwdResult(_Contract):
    facts: tuple[DwdFact, ...]
    unique_fact_count: int
    member_count: int
    facts_sha256: str

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _tuple_of(self.facts, DwdFact)
        _count(self.unique_fact_count)
        _count(self.member_count)
        _digest(self.facts_sha256)
        if (
            self.unique_fact_count != len(self.facts)
            or self.member_count != sum(len(fact.lineage) for fact in self.facts)
            or len({fact.record.row_version_id for fact in self.facts}) != len(self.facts)
            or len({fact.record.candidate_key_digest for fact in self.facts}) != len(self.facts)
        ):
            _reject(SafeCode.CONFLICTING_VERSION)
