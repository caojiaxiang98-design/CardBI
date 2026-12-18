"""Eight-chapter public models and separate authorized detail DTOs."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
import hashlib
from typing import TYPE_CHECKING

from cardbi.contracts.batch import BatchIdentity
from cardbi.contracts.report_facts import FactDimensions, TransactionKind
from cardbi.contracts.report_input import (
    CapabilityState,
    DateWindow,
    DependencyVersion,
    InputSelection,
    SafeCode,
    SourceTimeState,
    _Contract,
    _bool,
    _canonical,
    _codes,
    _count,
    _dependencies,
    _digest,
    _enum,
    _money,
    _reject,
    _selections,
    _state,
    _text,
    _time_contract,
    _tuple_of,
    _utc,
    _wire,
)
from cardbi.contracts.report_metrics import CardGroupCell, MetricValue, ReportFilters, ReportRequest

if TYPE_CHECKING:
    from cardbi.ingestion.card_order2.models import TransactionStatus


@dataclass(frozen=True, slots=True, repr=False)
class CoverageCell(_Contract):
    batch_identity: BatchIdentity
    input_version_id: str | None
    state: CapabilityState
    reason_codes: tuple[str, ...]

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        if not isinstance(self.batch_identity, BatchIdentity):
            _reject()
        _text(self.batch_identity.source_resource_id)
        _text(self.batch_identity.institution_id, 128)
        _state(self.state, self.reason_codes)
        if self.input_version_id is not None:
            _digest(self.input_version_id)
        elif self.state is not CapabilityState.UNAVAILABLE:
            _reject(SafeCode.MISSING_EVIDENCE)


@dataclass(frozen=True, slots=True, repr=False)
class CoverageResult(_Contract):
    cells: tuple[CoverageCell, ...]
    current_complete: bool
    comparison_complete: bool
    continuous: bool
    reason_codes: tuple[str, ...]

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _tuple_of(self.cells, CoverageCell)
        for value in (self.current_complete, self.comparison_complete, self.continuous):
            _bool(value)
        _codes(self.reason_codes)
        if len({cell.batch_identity for cell in self.cells}) != len(self.cells):
            _reject(SafeCode.DUPLICATE_INPUT)
        if (
            self.current_complete or self.comparison_complete or self.continuous
        ) and not self.cells:
            _reject(SafeCode.MISSING_EVIDENCE)
        if self.continuous and not self.current_complete:
            _reject(SafeCode.COVERAGE_INCOMPLETE)
        if not self.current_complete and not self.reason_codes:
            _reject(SafeCode.COVERAGE_INCOMPLETE)


@dataclass(frozen=True, slots=True, repr=False)
class CapabilityEvidence(_Contract):
    source_inputs: tuple[InputSelection, ...]
    source_time_state: SourceTimeState
    confirmed_source_timezone: str | None
    mapping_versions: tuple[DependencyVersion, ...]
    event_inputs: tuple[InputSelection, ...]
    bucket_approval_sha256s: tuple[str, ...]
    rule_approval_sha256s: tuple[str, ...]
    qualification_id: str | None

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _selections(self.source_inputs, nonempty=False)
        _selections(self.event_inputs, nonempty=False)
        _dependencies(self.mapping_versions)
        if any(not item.kind.startswith("mapping:") for item in self.mapping_versions):
            _reject()
        _time_contract(self.source_time_state, self.confirmed_source_timezone)
        for values in (self.bucket_approval_sha256s, self.rule_approval_sha256s):
            _tuple_of(values, str)
            for value in values:
                _digest(value)
            if len(set(values)) != len(values):
                _reject()
        if self.qualification_id is not None:
            _text(self.qualification_id, 64)
        elif self.source_time_state is SourceTimeState.CONFIRMED:
            _reject(SafeCode.UNQUALIFIED_INPUT)


@dataclass(frozen=True, slots=True)
class ModuleCapability(_Contract):
    module_id: str
    state: CapabilityState
    reason_codes: tuple[str, ...]
    required_fields: tuple[str, ...]

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _text(self.module_id, 128)
        _state(self.state, self.reason_codes)
        _tuple_of(self.required_fields, str)
        for value in self.required_fields:
            _text(value, 128)


@dataclass(frozen=True, slots=True)
class MetricReference(_Contract):
    metric_id: str
    version: str

    def __post_init__(self) -> None:
        _text(self.metric_id, 128)
        _text(self.version, 64)


@dataclass(frozen=True, slots=True)
class DimensionRow(_Contract):
    window: DateWindow
    group_by: tuple[str, ...]
    dimensions: FactDimensions | None
    metrics: tuple[MetricValue, ...]

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        if not isinstance(self.window, DateWindow):
            _reject()
        self.window.__post_init__()
        allowed = (
            "business_date",
            "source_hour",
            "institution_id",
            "payment_channel_id",
            "owning_channel_id",
            "merchant_id",
            "currency",
            "transaction_type",
            "card_type",
            "bin6",
            "three_ds_tag",
            "payment_type_id",
            "response_code",
        )
        _tuple_of(self.group_by, str)
        if (
            len(set(self.group_by)) != len(self.group_by)
            or any(name not in allowed for name in self.group_by)
            or self.group_by != tuple(name for name in allowed if name in self.group_by)
        ):
            _reject(SafeCode.UNKNOWN_DIMENSION)
        if self.group_by:
            if not isinstance(self.dimensions, FactDimensions):
                _reject(SafeCode.MISSING_EVIDENCE)
            self.dimensions.__post_init__()
            if "business_date" in self.group_by and (
                self.window.start != self.window.end
                or self.dimensions.business_date != self.window.start
            ):
                _reject(SafeCode.INVALID_WINDOW)
        elif self.dimensions is not None:
            _reject(SafeCode.UNKNOWN_DIMENSION)
        _tuple_of(self.metrics, MetricValue)
        if (
            len({(item.metric_id, item.version, item.currency) for item in self.metrics})
            != len(self.metrics)
            or self.dimensions is not None
            and "currency" in self.group_by
            and any(
                item.currency is not None and item.currency != self.dimensions.currency
                for item in self.metrics
            )
        ):
            _reject()


@dataclass(frozen=True, slots=True)
class ModuleView(_Contract):
    module_id: str
    capability: ModuleCapability
    metric_references: tuple[MetricReference, ...]
    rows: tuple[DimensionRow, ...]

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _text(self.module_id, 128)
        if (
            not isinstance(self.capability, ModuleCapability)
            or self.module_id != self.capability.module_id
        ):
            _reject()
        _tuple_of(self.metric_references, MetricReference)
        _tuple_of(self.rows, DimensionRow)
        refs = {(ref.metric_id, ref.version) for ref in self.metric_references}
        if len(refs) != len(self.metric_references) or any(
            (metric.metric_id, metric.version) not in refs
            for row in self.rows
            for metric in row.metrics
        ):
            _reject()
        if self.capability.state is CapabilityState.UNAVAILABLE and self.rows:
            _reject(SafeCode.MISSING_EVIDENCE)


@dataclass(frozen=True, slots=True)
class ChapterView(_Contract):
    chapter_id: int
    title: str
    modules: tuple[ModuleView, ...]

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _count(self.chapter_id, 1)
        if self.chapter_id > 8:
            _reject()
        _text(self.title)
        _tuple_of(self.modules, ModuleView)
        if len({module.module_id for module in self.modules}) != len(self.modules):
            _reject()


class ConclusionKind(StrEnum):
    FACT = "fact"
    NEEDS_REVIEW = "needs_review"


@dataclass(frozen=True, slots=True)
class Conclusion(_Contract):
    conclusion_id: str
    kind: ConclusionKind
    metric_references: tuple[MetricReference, ...]
    window: DateWindow
    limitations: tuple[str, ...]

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _text(self.conclusion_id, 128)
        _enum(self.kind, ConclusionKind)
        _tuple_of(self.metric_references, MetricReference, nonempty=True)
        if not isinstance(self.window, DateWindow):
            _reject()
        _codes(self.limitations)
        if self.kind is ConclusionKind.NEEDS_REVIEW and not self.limitations:
            _reject(SafeCode.MISSING_EVIDENCE)


@dataclass(frozen=True, slots=True)
class ReportViewModel(_Contract):
    snapshot_id: str
    manifest_sha256: str
    cutoff_utc: datetime
    request: ReportRequest
    coverage: CoverageResult
    metric_versions: tuple[DependencyVersion, ...]
    dependency_versions: tuple[DependencyVersion, ...]
    chapters: tuple[ChapterView, ...]
    conclusions: tuple[Conclusion, ...]

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _digest(self.snapshot_id)
        _digest(self.manifest_sha256)
        _utc(self.cutoff_utc)
        if not isinstance(self.request, ReportRequest) or not isinstance(
            self.coverage, CoverageResult
        ):
            _reject()
        _dependencies(self.metric_versions)
        _dependencies(self.dependency_versions)
        if any(not item.kind.startswith("metric:") for item in self.metric_versions):
            _reject()
        expected_metrics = tuple(
            item for item in self.dependency_versions if item.kind.startswith("metric:")
        )
        if self.metric_versions != expected_metrics:
            _reject(SafeCode.INPUT_MISMATCH)
        _tuple_of(self.chapters, ChapterView)
        _tuple_of(self.conclusions, Conclusion)
        if tuple(chapter.chapter_id for chapter in self.chapters) != tuple(range(1, 9)):
            _reject()
        versions = {
            (item.kind.removeprefix("metric:"), item.version) for item in self.metric_versions
        }
        modules = tuple(module for chapter in self.chapters for module in chapter.modules)
        if len({module.module_id for module in modules}) != len(modules):
            _reject()
        for module in modules:
            if any(
                (ref.metric_id, ref.version) not in versions for ref in module.metric_references
            ):
                _reject(SafeCode.INPUT_MISMATCH)
            for row in module.rows:
                in_current = _within(row.window, self.request.window)
                in_comparison = self.request.comparison_window is not None and _within(
                    row.window, self.request.comparison_window
                )
                if (
                    not (in_current or in_comparison)
                    or row.dimensions is not None
                    and not _group_filtered(row.dimensions, row.group_by, self.request.filters)
                ):
                    _reject(SafeCode.INPUT_MISMATCH)
        for conclusion in self.conclusions:
            if conclusion.window not in (
                self.request.window,
                self.request.comparison_window,
            ) or any(
                (ref.metric_id, ref.version) not in versions for ref in conclusion.metric_references
            ):
                _reject(SafeCode.INPUT_MISMATCH)
            evidence_refs = {
                (metric.metric_id, metric.version)
                for module in modules
                for row in module.rows
                for metric in row.metrics
                if row.window == conclusion.window
                and metric.state is not CapabilityState.UNAVAILABLE
            }
            if any(
                (ref.metric_id, ref.version) not in evidence_refs
                for ref in conclusion.metric_references
            ):
                _reject(SafeCode.MISSING_EVIDENCE)
        if len({item.conclusion_id for item in self.conclusions}) != len(self.conclusions):
            _reject()


@dataclass(frozen=True, slots=True, repr=False)
class AuthorizedReadScope(_Contract):
    institution_ids: tuple[str, ...]
    detail_allowed: bool
    actor_ref: str

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _tuple_of(self.institution_ids, str, nonempty=True)
        for value in self.institution_ids:
            _text(value, 128)
        _bool(self.detail_allowed)
        _text(self.actor_ref, 128)
        object.__setattr__(self, "institution_ids", tuple(sorted(set(self.institution_ids))))


@dataclass(frozen=True, slots=True, repr=False)
class DetailQuery(_Contract):
    filters: ReportFilters
    after_fact_id: str | None
    page_size: int

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        if not isinstance(self.filters, ReportFilters):
            _reject()
        if self.after_fact_id is not None:
            _digest(self.after_fact_id)
        _count(self.page_size, 1)


@dataclass(frozen=True, slots=True, repr=False)
class DetailRow(_Contract):
    fact_id: str
    dimensions: FactDimensions
    kind: TransactionKind
    confirmed_event_utc: datetime | None
    amount: Decimal
    status: TransactionStatus

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _digest(self.fact_id)
        if not isinstance(self.dimensions, FactDimensions):
            _reject()
        _enum(self.kind, TransactionKind)
        if self.confirmed_event_utc is not None:
            _utc(self.confirmed_event_utc)
        _money(self.amount)
        if (
            type(self.status).__name__ != "TransactionStatus"
            or type(self.status).__module__ != "cardbi.ingestion.card_order2.models"
            or self.status.value not in ("成功", "失败")
        ):
            _reject()


def _detail_boundary(
    snapshot_id: str,
    scope: AuthorizedReadScope,
    query: DetailQuery,
    count: int,
    next_fact_id: str | None,
) -> None:
    _digest(snapshot_id)
    if not isinstance(scope, AuthorizedReadScope) or not isinstance(query, DetailQuery):
        _reject()
    if not scope.detail_allowed or not set(query.filters.institution_ids) <= set(
        scope.institution_ids
    ):
        _reject(SafeCode.UNAUTHORIZED)
    if count > query.page_size:
        _reject(SafeCode.LIMIT_EXCEEDED)
    if next_fact_id is not None:
        _digest(next_fact_id)
        if count == 0 or next_fact_id == query.after_fact_id:
            _reject()


def _filtered(
    dimensions: FactDimensions, filters: ReportFilters, *, window: DateWindow | None = None
) -> bool:
    period = filters.window if window is None else window
    if not period.start <= dimensions.business_date <= period.end:
        return False
    return all(
        not allowed or getattr(dimensions, name) in allowed
        for name, allowed in (
            ("institution_id", filters.institution_ids),
            ("payment_channel_id", filters.payment_channel_ids),
            ("owning_channel_id", filters.owning_channel_ids),
            ("merchant_id", filters.merchant_ids),
            ("currency", filters.currencies),
            ("transaction_type", filters.transaction_types),
            ("card_type", filters.card_types),
            ("three_ds_tag", filters.three_ds_tags),
            ("payment_type_id", filters.payment_type_ids),
        )
    )


def _within(value: DateWindow, outer: DateWindow) -> bool:
    return outer.start <= value.start <= value.end <= outer.end


def _group_filtered(
    dimensions: FactDimensions,
    group_by: tuple[str, ...],
    filters: ReportFilters,
) -> bool:
    filter_names = {
        "institution_id": "institution_ids",
        "payment_channel_id": "payment_channel_ids",
        "owning_channel_id": "owning_channel_ids",
        "merchant_id": "merchant_ids",
        "currency": "currencies",
        "transaction_type": "transaction_types",
        "card_type": "card_types",
        "three_ds_tag": "three_ds_tags",
        "payment_type_id": "payment_type_ids",
    }
    for name, filter_name in filter_names.items():
        allowed = getattr(filters, filter_name)
        if name in group_by and allowed and getattr(dimensions, name) not in allowed:
            return False
    return True


def _card_cursor(snapshot_id: str, row: CardGroupCell) -> str:
    return hashlib.sha256(
        _canonical(
            {
                "domain": "cardbi.card-group-cursor.v1",
                "snapshot_id": snapshot_id,
                "masked_card_group": row.masked_card_group,
                "dimensions": _wire(row.cell.dimensions),
            }
        )
    ).hexdigest()


@dataclass(frozen=True, slots=True, repr=False)
class DetailPage(_Contract):
    snapshot_id: str
    scope: AuthorizedReadScope
    query: DetailQuery
    rows: tuple[DetailRow, ...]
    next_fact_id: str | None

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _tuple_of(self.rows, DetailRow)
        _detail_boundary(
            self.snapshot_id, self.scope, self.query, len(self.rows), self.next_fact_id
        )
        if (
            any(not _filtered(row.dimensions, self.query.filters) for row in self.rows)
            or len({row.fact_id for row in self.rows}) != len(self.rows)
            or tuple(row.fact_id for row in self.rows)
            != tuple(sorted(row.fact_id for row in self.rows))
            or self.query.after_fact_id is not None
            and any(row.fact_id <= self.query.after_fact_id for row in self.rows)
            or self.next_fact_id is not None
            and self.next_fact_id != self.rows[-1].fact_id
        ):
            _reject(SafeCode.INPUT_MISMATCH)


@dataclass(frozen=True, slots=True, repr=False)
class CardGroupPage(_Contract):
    snapshot_id: str
    scope: AuthorizedReadScope
    query: DetailQuery
    rows: tuple[CardGroupCell, ...]
    next_fact_id: str | None

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _tuple_of(self.rows, CardGroupCell)
        _detail_boundary(
            self.snapshot_id, self.scope, self.query, len(self.rows), self.next_fact_id
        )
        if any(not _filtered(row.cell.dimensions, self.query.filters) for row in self.rows) or len(
            {(row.masked_card_group, row.cell.dimensions) for row in self.rows}
        ) != len(self.rows):
            _reject(SafeCode.INPUT_MISMATCH)
        cursors = tuple(_card_cursor(self.snapshot_id, row) for row in self.rows)
        if (
            cursors != tuple(sorted(cursors))
            or self.query.after_fact_id is not None
            and any(cursor <= self.query.after_fact_id for cursor in cursors)
            or self.next_fact_id is not None
            and self.next_fact_id != cursors[-1]
        ):
            _reject(SafeCode.INPUT_MISMATCH)
