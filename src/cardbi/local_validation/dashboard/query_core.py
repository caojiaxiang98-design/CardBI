"""Full frozen-set filtering, bucket merge and bounded options. No I/O or authority.

Callers must authorize before obtaining the dataset. A raw after key is an
internal ordering bound only; transport must bind/authenticate its own cursor.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import cast

from cardbi.contracts.report_facts import FactDimensions
from cardbi.contracts.report_input import (
    CapabilityState,
    DateWindow,
    SafeCode,
    SourceTimeState,
    _reject,
)
from cardbi.contracts.report_metrics import DwsCell, MetricValue
from cardbi.contracts.report_models import CoverageCell, CoverageResult
from cardbi.local_validation.contracts import LocalMerchantKey
from .contracts import (
    DashboardQuery,
    DashboardScope,
    DashboardSelection,
    query_sha256,
    _source_value,
)
from .dataset_contracts import DashboardCell, DashboardDataset, scope_units
from .query_contracts import DIMENSIONS, OptionKey, DashboardOption, DashboardOptionPage
from cardbi.metrics.calculations import (
    evaluate_dimension_share,
    evaluate_metrics,
    sum_money,
    unavailable,
)
from cardbi.reporting.coverage import _quality_reasons

COUNT_IDS = (
    "consumption.terminal_count",
    "consumption.success_count",
    "consumption.failed_count",
    "consumption.terminal_success_rate",
    "consumption.failed_rate",
)
MONEY_IDS = ("consumption.attempt_amount", "consumption.success_amount")
FIELDS = {
    "payment_channel_ids": "payment_channel_id",
    "owning_channel_ids": "owning_channel_id",
    "currencies": "currency",
    "card_types": "card_type",
    "payment_type_ids": "payment_type_id",
    "three_ds_tags": "three_ds_tag",
}


@dataclass(frozen=True, slots=True)
class QueryContext:
    dataset: DashboardDataset
    query: DashboardQuery
    coverage: CoverageResult
    scoped: tuple[DashboardCell, ...]
    matched: tuple[DashboardCell, ...]
    currencies: tuple[str, ...]
    metrics: "_QueryMetrics"


def days(window: DateWindow) -> tuple[date, ...]:
    return tuple(
        window.start + timedelta(days=i) for i in range((window.end - window.start).days + 1)
    )


def dimension_value(cell: DashboardCell, dimension: str) -> OptionKey | None:
    if dimension == "merchant_keys":
        if cell.dimensions.merchant_id == "unknown":
            return None  # Retain unknown merchant population, never create a selectable identity.
        return LocalMerchantKey(cell.dimensions.institution_id, cell.dimensions.merchant_id)
    return cast(str, getattr(cell.dimensions, FIELDS[dimension]))


def key_order(key: OptionKey) -> tuple[str, ...]:
    return (key.institution_id, key.merchant_id) if isinstance(key, LocalMerchantKey) else (key,)


def _option(key: OptionKey) -> DashboardOption:
    label = (
        f"{key.institution_id} / {key.merchant_id}" if isinstance(key, LocalMerchantKey) else key
    )
    return DashboardOption(key, label if len(label) <= 255 else label[:254] + "…")


def matches(cell: DashboardCell, selection: DashboardSelection, ignore: str | None = None) -> bool:
    return all(
        dimension == ignore
        or not (values := getattr(selection, dimension))
        or dimension_value(cell, dimension) in values
        for dimension in DIMENSIONS
    )


def merge_cells(cells: tuple[DashboardCell, ...]) -> tuple[DwsCell, ...]:
    """Collapse bucket splits before unified metrics' duplicate-grain guard."""
    return tuple(
        _merge_grain(dimensions, group) for dimensions, group in _grain_groups(cells).items()
    )


def _grain_groups(
    cells: tuple[DashboardCell, ...],
) -> dict[FactDimensions, list[DashboardCell]]:
    groups: dict[FactDimensions, list[DashboardCell]] = defaultdict(list)
    for cell in cells:
        groups[cell.dimensions].append(cell)
    return groups


def _merge_grain(dimensions: FactDimensions, group: list[DashboardCell]) -> DwsCell:
    return DwsCell(
        dimensions,
        sum(c.success_count for c in group),
        sum(c.failed_count for c in group),
        sum_money(tuple(c.attempt_amount for c in group)),
        sum_money(tuple(c.success_amount for c in group)),
    )


class _QueryMetrics:
    """Exact-object population memo owned by one synchronous, revalidated query.

    Keys are membership identities, not DTO/dataset hashes or caller authority.
    Strong references prevent id reuse; every population must be a duplicate-free
    subset of these same frozen cells. A bucket subset gets its own grain key.
    The metric engine still validates each evaluated population on its real batch
    entry; reuse here concerns immutable merge/results, not external authorization.
    """

    def __init__(self, cells: tuple[DashboardCell, ...]) -> None:
        self._source = {id(c): c for c in cells}
        self._grains: dict[frozenset[int], DwsCell] = {}
        self._populations: dict[frozenset[int], tuple[DwsCell, ...]] = {}
        self._values: dict[tuple[frozenset[int], str, str | None], MetricValue] = {}

    def _key(self, cells: tuple[DashboardCell, ...]) -> frozenset[int]:
        key = frozenset(id(c) for c in cells)
        if len(key) != len(cells) or any(self._source.get(id(c)) is not c for c in cells):
            _reject(SafeCode.INPUT_MISMATCH)
        return key

    def merged(self, cells: tuple[DashboardCell, ...]) -> tuple[DwsCell, ...]:
        key = self._key(cells)
        if key not in self._populations:
            merged = []
            for dimensions, group in _grain_groups(cells).items():
                grain = frozenset(id(c) for c in group)
                if grain not in self._grains:
                    self._grains[grain] = _merge_grain(dimensions, group)
                merged.append(self._grains[grain])
            self._populations[key] = tuple(merged)
        return self._populations[key]

    def requested(
        self,
        cells: tuple[DashboardCell, ...],
        requests: tuple[tuple[str, str | None], ...],
    ) -> tuple[MetricValue, ...]:
        key = self._key(cells)
        missing = tuple(r for r in dict.fromkeys(requests) if (key, *r) not in self._values)
        if missing:
            results = evaluate_metrics(self.merged(cells), missing)
            for (identity, currency), result in zip(missing, results, strict=True):
                self._values[(key, identity, currency)] = result
        return tuple(self._values[(key, identity, currency)] for identity, currency in requests)

    def metric(
        self, cells: tuple[DashboardCell, ...], identity: str, currency: str | None = None
    ) -> MetricValue:
        return self.requested(cells, ((identity, currency),))[0]

    def values(
        self,
        cells: tuple[DashboardCell, ...],
        currencies: tuple[str, ...],
        complete: bool = True,
        *,
        counts_only: bool = False,
    ) -> tuple[MetricValue, ...]:
        if not complete:
            return metric_values(cells, currencies, False)
        requests = tuple((m, None) for m in COUNT_IDS) + (
            () if counts_only else tuple((m, c) for m in MONEY_IDS for c in currencies)
        )
        results = self.requested(cells, requests)
        return results + (
            tuple(unavailable(m) for m in MONEY_IDS) if not currencies and not counts_only else ()
        )

    def share(
        self, selected: tuple[DashboardCell, ...], base: tuple[DashboardCell, ...]
    ) -> MetricValue:
        return evaluate_dimension_share(self.merged(selected), self.merged(base))


def window_cells(cells: tuple[DashboardCell, ...], window: DateWindow) -> tuple[DashboardCell, ...]:
    return tuple(c for c in cells if window.start <= c.dimensions.business_date <= window.end)


def metric_values(
    cells: tuple[DashboardCell, ...], currencies: tuple[str, ...], complete: bool = True
) -> tuple[MetricValue, ...]:
    if not complete:
        return tuple(unavailable(m, SafeCode.COVERAGE_INCOMPLETE) for m in COUNT_IDS) + tuple(
            unavailable(m, SafeCode.COVERAGE_INCOMPLETE, currency=currency)
            for m in MONEY_IDS
            for currency in (currencies or (None,))
        )
    merged = merge_cells(cells)
    requests = tuple((m, None) for m in COUNT_IDS) + tuple(
        (m, currency) for m in MONEY_IDS for currency in currencies
    )
    results = evaluate_metrics(merged, requests)
    return results + (tuple(unavailable(m) for m in MONEY_IDS) if not currencies else ())


def _coverage(dataset: DashboardDataset, scope: DashboardScope) -> CoverageResult:
    selected = scope_units(scope)
    coverage = tuple(
        CoverageCell(
            e.selection.batch_identity,
            e.selection.input_version_id,
            CapabilityState.DEGRADED
            if (reasons := _quality_reasons(e))
            else CapabilityState.AVAILABLE,
            reasons,
        )
        for e in sorted(
            dataset.evidence,
            key=lambda e: (
                e.selection.batch_identity.business_date,
                e.selection.batch_identity.institution_id,
            ),
        )
        if (e.selection.batch_identity.business_date, e.selection.batch_identity.institution_id)
        in selected
    )

    def complete(window: DateWindow) -> bool:
        wanted = {(day, inst) for day in days(window) for inst in scope.institution_ids}
        good = {
            (c.batch_identity.business_date, c.batch_identity.institution_id)
            for c in coverage
            if c.state is CapabilityState.AVAILABLE
        }
        return wanted <= good

    current = complete(scope.window)
    comparison = scope.comparison_window is not None and complete(scope.comparison_window)
    coverage_reasons = list(dict.fromkeys(r for c in coverage for r in c.reason_codes))
    if not current:
        coverage_reasons.append(SafeCode.COVERAGE_INCOMPLETE.value)
    if not comparison:
        coverage_reasons.append(SafeCode.COMPARISON_INCOMPLETE.value)
    if dataset.manifest.source_time_state is SourceTimeState.TIMEZONE_UNCONFIRMED:
        coverage_reasons.append(SafeCode.TIMEZONE_UNCONFIRMED.value)
    return CoverageResult(
        coverage,
        current,
        comparison,
        current and len(days(scope.window)) > 1,
        tuple(dict.fromkeys(coverage_reasons)),
    )


def prepare_query(dataset: DashboardDataset, query: DashboardQuery) -> QueryContext:
    if type(dataset) is not DashboardDataset or type(query) is not DashboardQuery:
        _reject()
    dataset.revalidate()
    query_sha256(query)  # Recheck the complete closed DTO tree and fixed versions.
    if query.snapshot_id != dataset.snapshot_id:
        _reject(SafeCode.INPUT_MISMATCH)
    selected = scope_units(query.selection.scope)
    if not selected <= scope_units(dataset.scope):
        _reject(SafeCode.UNAUTHORIZED)
    scoped = tuple(
        c
        for c in dataset.cells
        if (c.dimensions.business_date, c.dimensions.institution_id) in selected
    )
    # Validate each selection against the full scope, before cross-filtering.
    # Known values may legitimately have an empty intersection.
    for dimension in DIMENSIONS:
        known = {dimension_value(c, dimension) for c in scoped}
        if any(value not in known for value in getattr(query.selection, dimension)):
            _reject(SafeCode.UNKNOWN_DIMENSION)
    currencies = query.selection.currencies or tuple(
        sorted({c.dimensions.currency for c in scoped})
    )
    matched = tuple(c for c in scoped if matches(c, query.selection))
    return QueryContext(
        dataset,
        query,
        _coverage(dataset, query.selection.scope),
        scoped,
        matched,
        currencies,
        _QueryMetrics(matched),
    )


def query_options(
    dataset: DashboardDataset,
    query: DashboardQuery,
    dimension: str,
    after_value: OptionKey | None = None,
    limit: int = 50,
) -> DashboardOptionPage:
    if type(dimension) is not str or dimension not in DIMENSIONS:
        _reject(SafeCode.UNKNOWN_DIMENSION)
    if type(limit) is not int or not 1 <= limit <= 100:
        _reject(SafeCode.LIMIT_EXCEEDED)
    if after_value is not None and (
        type(after_value) is not (LocalMerchantKey if dimension == "merchant_keys" else str)
    ):
        _reject(SafeCode.INVALID_ID)
    if isinstance(after_value, str):
        _source_value(after_value)
    elif isinstance(after_value, LocalMerchantKey):
        after_value.__post_init__()
        _source_value(after_value.institution_id)
        _source_value(after_value.merchant_id, 255)
    context = prepare_query(dataset, query)
    return _prepared_options(context, dimension, after_value, limit, query_sha256(query))


def _prepared_options(
    context: QueryContext,
    dimension: str,
    after_value: OptionKey | None,
    limit: int,
    query_digest: str,
) -> DashboardOptionPage:
    dataset, query = context.dataset, context.query
    keys = sorted(
        {
            value
            for c in context.scoped
            if matches(c, query.selection, ignore=dimension)
            and (value := dimension_value(c, dimension)) is not None
        },
        key=key_order,
    )
    remaining = [k for k in keys if after_value is None or key_order(k) > key_order(after_value)]
    page = remaining[:limit]
    selected = sorted(getattr(query.selection, dimension), key=key_order)
    return DashboardOptionPage(
        dataset.snapshot_id,
        dataset.dataset_sha256,
        query_digest,
        dimension,
        tuple(_option(k) for k in page),
        tuple(_option(k) for k in selected),
        page[-1] if len(remaining) > limit else None,
    )
