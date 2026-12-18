"""One bounded module/table projection with raw structured source keys.

The full frozen set is grouped/ranked first. Only selected groups become public
rows; table rows reuse the exact immutable metric tuples of module evidence.
Chart display strings are never consulted for identity or table labels.
"""

from collections import defaultdict
from dataclasses import dataclass
from typing import cast

from cardbi.contracts.report_input import CapabilityState, DateWindow, SafeCode
from cardbi.contracts.report_models import (
    ChapterView,
    DimensionRow,
    MetricReference,
    ModuleCapability,
    ModuleView,
)
from cardbi.metrics.buckets import assign_bucket
from cardbi.metrics.calculations import evaluate_metric
from cardbi.reporting.view_models import CHAPTER_LAYOUT
from .dataset_contracts import DashboardCell
from .query_core import COUNT_IDS, QueryContext, _QueryMetrics, days, merge_cells, window_cells
from .table_contracts import DashboardTable, DashboardTableRow

TABLE_LIMIT = 100
TOP_N = 10
COUNT = "consumption.terminal_count"
FAILED = "consumption.failed_count"
GROUP_FIELDS = {
    "card-payment": ("card_type", "payment_type_id"),
    "card-brand": ("card_type",),
    "3ds-tags": ("three_ds_tag",),
    "merchant": ("institution_id", "merchant_id"),
    "bin6": ("bin6",),
    "raw-failure-code": ("response_code",),
    "source-hour": ("source_hour",),
}
RANKED_TOP10 = frozenset(("merchant", "bin6", "raw-failure-code"))
UNSUPPORTED = {
    "fraud-trace": SafeCode.EVENT_UNAVAILABLE,
    "chargeback-events": SafeCode.EVENT_UNAVAILABLE,
    "wallet": SafeCode.SOURCE_UNAVAILABLE,
    "issuer": SafeCode.MAPPING_UNAVAILABLE,
    "masked-group-observation": SafeCode.MISSING_EVIDENCE,
    "confirmed-failure-category": SafeCode.MAPPING_UNAVAILABLE,
}


@dataclass(frozen=True, slots=True)
class RawGroup:
    key: tuple[str, ...]
    cells: tuple[DashboardCell, ...]


@dataclass(frozen=True, slots=True)
class RowPlan:
    window: DateWindow
    labels: tuple[str, ...]
    cells: tuple[DashboardCell, ...]
    currencies: tuple[str, ...]


def group_cells(
    cells: tuple[DashboardCell, ...],
    fields: tuple[str, ...],
    rank: str | None = None,
    *,
    metrics: _QueryMetrics | None = None,
) -> tuple[RawGroup, ...]:
    groups: dict[tuple[str, ...], list[DashboardCell]] = defaultdict(list)
    for cell in cells:
        if cell.dimensions.transaction_type != "消费":
            continue
        key = tuple(str(getattr(cell.dimensions, field)) for field in fields)
        groups[key].append(cell)
    ordered = sorted(groups)
    if fields == ("source_hour",):
        ordered.sort(key=lambda key: int(key[0]))
    if rank:
        ordered.sort(
            key=lambda key: (
                -cast(
                    int,
                    (
                        metrics.metric(tuple(groups[key]), rank)
                        if metrics is not None
                        else evaluate_metric(rank, merge_cells(tuple(groups[key])))
                    ).value,
                )
            )
        )
    return tuple(RawGroup(key, tuple(groups[key])) for key in ordered)


def bucket_render_reason(context: QueryContext) -> SafeCode | None:
    definitions = [
        d for d in context.dataset.bucket_definitions if d.currency in context.currencies
    ]
    if not definitions:
        return SafeCode.BUCKET_UNAPPROVED
    if sum(len(d.edges) for d in definitions) > TABLE_LIMIT:
        return SafeCode.LIMIT_EXCEEDED
    return None


def _unavailable_reason(name: str, context: QueryContext) -> SafeCode | None:
    if not context.coverage.current_complete:
        return SafeCode.COVERAGE_INCOMPLETE
    if name in ("period-comparison", "business-shape") and not context.coverage.comparison_complete:
        return SafeCode.COMPARISON_INCOMPLETE
    if name == "daily" and not context.coverage.continuous:
        return SafeCode.OBSERVATION_INCOMPLETE
    if name == "currency-amount-buckets":
        return bucket_render_reason(context)
    return UNSUPPORTED.get(name)


def _plans(
    name: str, context: QueryContext, current: tuple[DashboardCell, ...]
) -> tuple[tuple[str, ...], tuple[RowPlan, ...], int | None, bool]:
    scope = context.query.selection.scope
    if name == "daily":
        return (
            ("business_date",),
            tuple(
                RowPlan(
                    DateWindow(day, day),
                    (day.isoformat(),),
                    window_cells(current, DateWindow(day, day)),
                    context.currencies,
                )
                for day in days(scope.window)
            ),
            None,
            False,
        )
    if name in ("period-comparison", "business-shape"):
        assert scope.comparison_window is not None  # capability gate checked first
        return (
            ("period",),
            (
                RowPlan(
                    scope.comparison_window,
                    ("对比期",),
                    window_cells(context.matched, scope.comparison_window),
                    context.currencies,
                ),
                RowPlan(scope.window, ("当前期",), current, context.currencies),
            ),
            None,
            False,
        )
    if name == "currency-amount-buckets":
        grouped: dict[tuple[str, str], list[DashboardCell]] = defaultdict(list)
        for cell in current:
            if cell.dimensions.transaction_type == "消费" and cell.bucket_label != "unavailable":
                grouped[(cell.dimensions.currency, cell.bucket_label)].append(cell)
        plans = []
        # Frozen definition order, not lexical interval-string order.
        for definition in context.dataset.bucket_definitions:
            if definition.currency not in context.currencies:
                continue
            for edge in definition.edges:
                key = (definition.currency, assign_bucket(edge, definition))
                if key in grouped:
                    plans.append(
                        RowPlan(scope.window, key, tuple(grouped[key]), (definition.currency,))
                    )
        return ("currency", "bucket_label"), tuple(plans), None, False
    if name in GROUP_FIELDS:
        cells = (
            tuple(c for c in current if c.failed_count) if name == "raw-failure-code" else current
        )
        limit = TOP_N if name in RANKED_TOP10 else (None if name == "source-hour" else TABLE_LIMIT)
        groups = group_cells(
            cells,
            GROUP_FIELDS[name],
            FAILED if name == "raw-failure-code" else COUNT if limit else None,
            metrics=context.metrics,
        )
        truncated = limit is not None and len(groups) > limit
        chosen = groups[:limit] if limit is not None else groups
        return (
            GROUP_FIELDS[name],
            tuple(
                RowPlan(scope.window, group.key, group.cells, context.currencies)
                for group in chosen
            ),
            limit,
            truncated,
        )
    return (
        ("period",),
        (RowPlan(scope.window, ("当前期",), current, context.currencies),),
        None,
        False,
    )


def project_modules_and_tables(
    context: QueryContext,
) -> tuple[tuple[ChapterView, ...], tuple[DashboardTable, ...]]:
    scope = context.query.selection.scope
    current = window_cells(context.matched, scope.window)
    chapters = []
    tables = []
    for chapter_id, title, names in CHAPTER_LAYOUT:
        modules = []
        for name in names:
            reason = _unavailable_reason(name, context)
            if reason is not None:
                modules.append(
                    ModuleView(
                        name,
                        ModuleCapability(name, CapabilityState.UNAVAILABLE, (reason.value,), ()),
                        (),
                        (),
                    )
                )
                continue
            label_fields, plans, top_n, truncated = _plans(name, context, current)
            assert len(plans) <= TABLE_LIMIT
            rows = []
            table_rows = []
            counts_only = False
            for plan in plans:
                if len(COUNT_IDS) + 2 * len(plan.currencies) > 64:
                    # Shared row width cannot hold every money currency. Keep
                    # exact count evidence and explicitly mark this partial view;
                    # never choose currencies silently or combine their money.
                    metrics = context.metrics.values(plan.cells, (), counts_only=True)
                    counts_only = True
                else:
                    metrics = context.metrics.values(plan.cells, plan.currencies)
                rows.append(DimensionRow(plan.window, (), None, metrics))
                table_rows.append(DashboardTableRow(plan.window, plan.labels, metrics))
            refs = tuple(
                MetricReference(metric_id, version)
                for metric_id, version in sorted(
                    {(m.metric_id, m.version) for row in rows for m in row.metrics}
                )
            )
            reasons: list[str] = []
            if name == "source-hour":
                reasons.append(SafeCode.TIMEZONE_UNCONFIRMED.value)
            elif name in ("bin6", "raw-failure-code"):
                reasons.append(SafeCode.MAPPING_UNAVAILABLE.value)
            elif name == "currency-amount-buckets" and any(
                currency not in {d.currency for d in context.dataset.bucket_definitions}
                for currency in context.currencies
            ):
                reasons.append(SafeCode.BUCKET_UNAPPROVED.value)
            if truncated or counts_only:
                reasons.append(SafeCode.LIMIT_EXCEEDED.value)
            modules.append(
                ModuleView(
                    name,
                    ModuleCapability(
                        name,
                        CapabilityState.DEGRADED if reasons else CapabilityState.AVAILABLE,
                        tuple(reasons),
                        (),
                    ),
                    refs,
                    tuple(rows),
                )
            )
            suffix = f"-top-{top_n}" if top_n is not None else ""
            if counts_only:
                suffix += "-counts-only"
            tables.append(DashboardTable(name + suffix, name, label_fields, tuple(table_rows)))
        chapters.append(ChapterView(chapter_id, title, tuple(modules)))
    return tuple(chapters), tuple(tables)
