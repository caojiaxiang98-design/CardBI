"""Versioned immutable dashboard DTOs, independent of source authorization."""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from hashlib import sha256
import re

from cardbi.contracts.report_input import (
    CapabilityState,
    DateWindow,
    DependencyVersion,
    SafeCode,
    _currency,
    _dependencies,
    _digest,
    _reject,
    _state,
    _text,
)
from cardbi.contracts.report_metrics import MetricValue
from cardbi.contracts.report_models import ChapterView, Conclusion, CoverageResult
from cardbi.local_validation.contracts import (
    LOCAL_INSTITUTIONS,
    LocalErrorCode,
    _LocalContract,
    LocalMerchantKey,
)
from enum import StrEnum
from .table_contracts import DashboardTable

VERSION = "cardbi.dashboard.v1"


def _id(value: str) -> None:
    if re.fullmatch(r"[\w.:-]{1,128}", value, flags=re.ASCII) is None:
        _reject(SafeCode.INVALID_ID)


def _source_value(value: str, maximum: int = 128) -> None:
    """Opaque source strings: preserve case, spaces, Unicode and punctuation."""
    _text(value, maximum)
    if any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value):
        _reject(SafeCode.INVALID_ID)


@dataclass(frozen=True, slots=True, repr=False)
class DashboardScope(_LocalContract):
    window: DateWindow
    comparison_window: DateWindow | None
    institution_ids: tuple[str, ...]
    version: str = field(default=VERSION, init=False)

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        self.window.__post_init__()
        days = (self.window.end - self.window.start).days + 1
        if self.comparison_window is not None:
            self.comparison_window.__post_init__()
            if (
                self.comparison_window.end - self.comparison_window.start
            ).days + 1 != days or self.comparison_window.end >= self.window.start:
                _reject(SafeCode.INVALID_WINDOW)
            days *= 2
        if days > 31:
            _reject(SafeCode.LIMIT_EXCEEDED)
        if not self.institution_ids or any(
            i not in LOCAL_INSTITUTIONS for i in self.institution_ids
        ):
            _reject(SafeCode.UNAUTHORIZED)
        object.__setattr__(self, "institution_ids", tuple(sorted(set(self.institution_ids))))


@dataclass(frozen=True, slots=True, repr=False)
class DashboardSelection(_LocalContract):
    scope: DashboardScope
    payment_channel_ids: tuple[str, ...] = ()
    owning_channel_ids: tuple[str, ...] = ()
    merchant_keys: tuple[LocalMerchantKey, ...] = ()
    currencies: tuple[str, ...] = ()
    card_types: tuple[str, ...] = ()
    payment_type_ids: tuple[str, ...] = ()
    three_ds_tags: tuple[str, ...] = ()
    version: str = field(default=VERSION, init=False)

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        for name in (
            "payment_channel_ids",
            "owning_channel_ids",
            "merchant_keys",
            "currencies",
            "card_types",
            "payment_type_ids",
            "three_ds_tags",
        ):
            values = getattr(self, name)
            if len(values) > 100:
                _reject(SafeCode.LIMIT_EXCEEDED)
            if name == "merchant_keys":
                for key in self.merchant_keys:
                    _source_value(key.merchant_id, 255)
                    if key.institution_id not in self.scope.institution_ids:
                        _reject(SafeCode.UNAUTHORIZED)
                normalized = tuple(
                    sorted(set(values), key=lambda k: (k.institution_id, k.merchant_id))
                )
            else:
                for value in values:
                    _currency(value) if name == "currencies" else _source_value(value)
                normalized = tuple(sorted(set(values)))
            object.__setattr__(self, name, normalized)


@dataclass(frozen=True, slots=True, repr=False)
class DashboardQuery(_LocalContract):
    snapshot_id: str
    selection: DashboardSelection
    version: str = field(default=VERSION, init=False)

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        _digest(self.snapshot_id)


def query_sha256(query: DashboardQuery) -> str:
    from .serialization import to_json

    if type(query) is not DashboardQuery:
        _reject()
    return sha256(to_json(query)).hexdigest()


@dataclass(frozen=True, slots=True, repr=False)
class ChartSeries(_LocalContract):
    series_id: str
    label: str
    metric_id: str
    metric_version: str
    currency: str | None
    points: tuple[str | None, ...]
    version: str = field(default=VERSION, init=False)

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        for value in (self.series_id, self.metric_id, self.metric_version):
            _id(value)
        if self.currency is not None:
            _currency(self.currency)
        for point in self.points:
            if (
                point is not None
                and re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", point) is None
            ):
                _reject(SafeCode.INVALID_MONEY)


@dataclass(frozen=True, slots=True, repr=False)
class ChartModel(_LocalContract):
    chart_id: str
    kind: str
    state: CapabilityState
    reasons: tuple[str, ...]
    categories: tuple[str, ...]
    series: tuple[ChartSeries, ...]
    version: str = field(default=VERSION, init=False)

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        _id(self.chart_id)
        _state(self.state, self.reasons)
        if self.kind not in ("line", "bar", "pie"):
            _reject()
        if len({s.series_id for s in self.series}) != len(self.series):
            _reject()
        if any(len(s.points) != len(self.categories) for s in self.series):
            _reject()
        if self.state is CapabilityState.UNAVAILABLE:
            if self.series or self.categories:
                _reject(SafeCode.MISSING_EVIDENCE)
        elif not self.categories or not self.series:
            _reject(SafeCode.MISSING_EVIDENCE)
        if self.state is CapabilityState.AVAILABLE and any(
            p is None for s in self.series for p in s.points
        ):
            _reject(SafeCode.MISSING_EVIDENCE)


@dataclass(frozen=True, slots=True, repr=False)
class DashboardView(_LocalContract):
    snapshot_id: str
    dataset_sha256: str
    query_sha256: str
    scope: DashboardScope
    coverage: CoverageResult
    cutoff_utc: datetime
    metric_versions: tuple[DependencyVersion, ...]
    kpis: tuple[MetricValue, ...]
    chapters: tuple[ChapterView, ...]
    charts: tuple[ChartModel, ...]
    conclusions: tuple[Conclusion, ...]
    tables: tuple[DashboardTable, ...] = ()
    version: str = field(default=VERSION, init=False)

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        _digest(self.snapshot_id)
        _dependencies(self.metric_versions)
        if tuple(c.chapter_id for c in self.chapters) != tuple(range(1, 9)):
            _reject()
        if len(self.charts) != 15 or len({c.chart_id for c in self.charts}) != 15:
            _reject()
        versions = {(v.kind.removeprefix("metric:"), v.version) for v in self.metric_versions}
        if any(not v.kind.startswith("metric:") for v in self.metric_versions):
            _reject()
        for metric in self.kpis:
            if (metric.metric_id, metric.version) not in versions:
                _reject(SafeCode.INPUT_MISMATCH)
        for chart in self.charts:
            for series in chart.series:
                if (series.metric_id, series.metric_version) not in versions:
                    _reject(SafeCode.INPUT_MISMATCH)
        windows = tuple(
            w for w in (self.scope.window, self.scope.comparison_window) if w is not None
        )
        modules = tuple(module for chapter in self.chapters for module in chapter.modules)
        if len({module.module_id for module in modules}) != len(modules):
            _reject(SafeCode.DUPLICATE_INPUT)
        if len(self.tables) > 40 or len({table.table_id for table in self.tables}) != len(
            self.tables
        ):
            _reject(SafeCode.LIMIT_EXCEEDED)
        # Public chapters carry aggregate metrics only, never fact dimensions/IDs/cards.
        for module in modules:
            module.__post_init__()
            if any((r.metric_id, r.version) not in versions for r in module.metric_references):
                _reject(SafeCode.INPUT_MISMATCH)
            for row in module.rows:
                row.__post_init__()
                if row.dimensions is not None or row.group_by:
                    _reject(SafeCode.UNAUTHORIZED)
                if not any(w.start <= row.window.start <= row.window.end <= w.end for w in windows):
                    _reject(SafeCode.INPUT_MISMATCH)
        module_index = {module.module_id: module for module in modules}
        for table in self.tables:
            table.__post_init__()
            table_module = module_index.get(table.module_id)
            if table_module is None:
                _reject(SafeCode.MISSING_EVIDENCE)
            for table_row in table.rows:
                if not any(
                    table_row.window == evidence.window and table_row.metrics == evidence.metrics
                    for evidence in table_module.rows
                ):
                    _reject(SafeCode.INPUT_MISMATCH)
        if len({c.conclusion_id for c in self.conclusions}) != len(self.conclusions):
            _reject(SafeCode.DUPLICATE_INPUT)
        for conclusion in self.conclusions:
            conclusion.__post_init__()
            if conclusion.window not in windows or any(
                (ref.metric_id, ref.version) not in versions for ref in conclusion.metric_references
            ):
                _reject(SafeCode.INPUT_MISMATCH)
            evidence_refs = {
                (metric.metric_id, metric.version)
                for module in modules
                for row in module.rows
                if row.window == conclusion.window
                for metric in row.metrics
                if metric.state is not CapabilityState.UNAVAILABLE
            }
            if any(
                (ref.metric_id, ref.version) not in evidence_refs
                for ref in conclusion.metric_references
            ):
                _reject(SafeCode.MISSING_EVIDENCE)


@dataclass(frozen=True, slots=True, repr=False)
class CollectionSpec(_LocalContract):
    scope: DashboardScope
    accepted_once: bool
    version: str = field(default=VERSION, init=False)

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        window = self.scope.window
        days = (window.end - window.start).days + 1
        if not self.accepted_once:
            _reject(SafeCode.UNAUTHORIZED)
        if (
            self.scope.comparison_window is not None
            or days > 7
            or days * len(self.scope.institution_ids) > 14
            or (window.start <= date(2026, 8, 7) and window.end >= date(2026, 8, 1))
        ):
            _reject(SafeCode.LIMIT_EXCEEDED)


class CollectionState(StrEnum):
    QUEUED = "queued"
    PLANNING = "planning"
    CONFIRMED = "confirmed"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    EXPIRED = "expired"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True, repr=False)
class CollectionStatus(_LocalContract):
    request_id: str
    state: CollectionState
    submitted_at: datetime
    consent_expires_at: datetime
    plan_id: str | None = None
    job_id: str | None = None
    snapshot_id: str | None = None
    safe_error: LocalErrorCode | None = None
    version: str = field(default=VERSION, init=False)

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        for value in (self.request_id, self.plan_id, self.job_id):
            if value is not None:
                _id(value)
        if self.snapshot_id is not None:
            _digest(self.snapshot_id)
        if self.consent_expires_at - self.submitted_at != timedelta(seconds=600):
            _reject(SafeCode.INVALID_TIME)
