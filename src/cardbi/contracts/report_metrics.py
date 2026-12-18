"""Versioned statistics and requests; no metric calculation or business thresholds."""

from dataclasses import dataclass
from decimal import Decimal

from cardbi.contracts.report_facts import FactDimensions
from cardbi.contracts.report_input import (
    CapabilityState,
    DateWindow,
    SafeCode,
    _Contract,
    _count,
    _currency,
    _digest,
    _masked_group,
    _money,
    _reject,
    _state,
    _text,
    _tuple_of,
)


@dataclass(frozen=True, slots=True)
class ReportFilters(_Contract):
    window: DateWindow
    institution_ids: tuple[str, ...]
    payment_channel_ids: tuple[str, ...]
    owning_channel_ids: tuple[str, ...]
    merchant_ids: tuple[str, ...]
    currencies: tuple[str, ...]
    transaction_types: tuple[str, ...]
    card_types: tuple[str, ...]
    three_ds_tags: tuple[str, ...]
    payment_type_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        if not isinstance(self.window, DateWindow):
            _reject()
        for name, maximum in (
            ("institution_ids", 128),
            ("payment_channel_ids", 128),
            ("owning_channel_ids", 128),
            ("merchant_ids", 255),
            ("currencies", 3),
            ("transaction_types", 128),
            ("card_types", 128),
            ("three_ds_tags", 128),
            ("payment_type_ids", 128),
        ):
            values = getattr(self, name)
            _tuple_of(values, str, nonempty=name == "institution_ids")
            for value in values:
                _text(value, maximum)
                if name == "currencies":
                    _currency(value)
            object.__setattr__(self, name, tuple(sorted(set(values))))


@dataclass(frozen=True, slots=True)
class ReportRequest(_Contract):
    report_id: str
    window: DateWindow
    comparison_window: DateWindow | None
    filters: ReportFilters

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _text(self.report_id, 64)
        if (
            not isinstance(self.window, DateWindow)
            or not isinstance(self.filters, ReportFilters)
            or self.window != self.filters.window
            or (
                self.comparison_window is not None
                and not isinstance(self.comparison_window, DateWindow)
            )
        ):
            _reject(SafeCode.INVALID_WINDOW)


@dataclass(frozen=True, slots=True)
class MetricDefinition(_Contract):
    metric_id: str
    version: str
    population: str
    unit: str
    dimensions: tuple[str, ...]

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        for value in (self.metric_id, self.population, self.unit):
            _text(value, 128)
        _text(self.version, 64)
        _tuple_of(self.dimensions, str)
        for value in self.dimensions:
            _text(value, 128)
        if len(set(self.dimensions)) != len(self.dimensions):
            _reject()


def _numeric(value: int | Decimal | None) -> None:
    if value is None:
        return
    if type(value) is int:
        _count(value)
    elif not isinstance(value, Decimal) or not value.is_finite():
        _reject(SafeCode.INVALID_MONEY)


@dataclass(frozen=True, slots=True)
class MetricValue(_Contract):
    metric_id: str
    version: str
    numerator: int | Decimal | None
    denominator: int | Decimal | None
    value: int | Decimal | None
    currency: str | None
    state: CapabilityState
    reason_codes: tuple[str, ...]

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _text(self.metric_id, 128)
        _text(self.version, 64)
        _state(self.state, self.reason_codes)
        for number in (self.numerator, self.denominator, self.value):
            _numeric(number)
        if self.currency is not None:
            _currency(self.currency)
            for number in (self.numerator, self.denominator, self.value):
                if number is not None:
                    _money(number)
        if self.state is CapabilityState.UNAVAILABLE:
            if self.value is not None:
                _reject(SafeCode.MISSING_EVIDENCE)
        elif self.value is None:
            _reject(SafeCode.MISSING_EVIDENCE)
        if (
            self.denominator is not None
            and self.denominator == 0
            and self.state is not CapabilityState.UNAVAILABLE
        ):
            _reject(SafeCode.ZERO_DENOMINATOR)


@dataclass(frozen=True, slots=True)
class DwsCell(_Contract):
    dimensions: FactDimensions
    success_count: int
    failed_count: int
    attempt_amount: Decimal
    success_amount: Decimal

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        if not isinstance(self.dimensions, FactDimensions):
            _reject()
        _count(self.success_count)
        _count(self.failed_count)
        _count(self.success_count + self.failed_count)
        _money(self.attempt_amount)
        _money(self.success_amount)


@dataclass(frozen=True, slots=True, repr=False)
class CardGroupCell(_Contract):
    masked_card_group: str
    cell: DwsCell

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _masked_group(self.masked_card_group)
        if not isinstance(self.cell, DwsCell):
            _reject()


@dataclass(frozen=True, slots=True, repr=False)
class DwsResult(_Contract):
    cells: tuple[DwsCell, ...]
    card_groups: tuple[CardGroupCell, ...]
    totals: tuple[MetricValue, ...]
    dws_sha256: str

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _tuple_of(self.cells, DwsCell)
        _tuple_of(self.card_groups, CardGroupCell)
        _tuple_of(self.totals, MetricValue)
        _digest(self.dws_sha256)
        if (
            len({cell.dimensions for cell in self.cells}) != len(self.cells)
            or len({(cell.masked_card_group, cell.cell.dimensions) for cell in self.card_groups})
            != len(self.card_groups)
            or len({(metric.metric_id, metric.version, metric.currency) for metric in self.totals})
            != len(self.totals)
        ):
            _reject()


@dataclass(frozen=True, slots=True)
class BucketDefinition(_Contract):
    currency: str
    version: str
    edges: tuple[Decimal, ...]
    approval_sha256: str

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _currency(self.currency)
        _text(self.version, 64)
        _tuple_of(self.edges, Decimal, nonempty=True)
        for edge in self.edges:
            _money(edge)
        _digest(self.approval_sha256)
        if any(left >= right for left, right in zip(self.edges, self.edges[1:])):
            _reject()
