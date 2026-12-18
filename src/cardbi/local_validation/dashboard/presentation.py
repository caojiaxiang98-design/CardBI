"""Backend-only full-query projection into the shared eight-chapter view.

No metric formula lives here: merged base cells feed the versioned metric engine.
Numeric strings are presentation units (ratios as percent), never browser inputs
for calculating business metrics. Dataset identity binds frozen bucket versions.
"""

from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext

from cardbi.contracts.report_input import CapabilityState, DateWindow, SafeCode
from cardbi.contracts.report_metrics import MetricValue
from cardbi.contracts.report_models import (
    Conclusion,
    ConclusionKind,
    MetricReference,
)
from cardbi.metrics.buckets import assign_bucket
from .contracts import ChartModel, ChartSeries, DashboardQuery, DashboardView, query_sha256
from .dataset_contracts import DashboardCell, DashboardDataset
from .query_core import QueryContext, days, prepare_query, window_cells
from .table_projection import group_cells, bucket_render_reason, project_modules_and_tables

CHART_IDS = (
    "chartDay",
    "chartHistAmt",
    "chartHistRate",
    "chartGrpAmt",
    "chartGrpPie",
    "chartGrpRate",
    "chartMerch",
    "chartCountry",
    "chartIssuer",
    "chartIssuerAvg",
    "chartIssuerHour",
    "chartFailPie",
    "chartFailBar",
    "chartHour",
    "chartAmtBucket",
)
COUNT = "consumption.terminal_count"
RATE = "consumption.terminal_success_rate"
SUCCESS_AMOUNT = "consumption.success_amount"
FAILED = "consumption.failed_count"


def _point(metric: MetricValue) -> str | None:
    if metric.value is None:
        return None
    if type(metric.value) is int:
        return str(metric.value)
    # Match existing metric_text two-place percent/money semantics, independent
    # of caller precision/rounding/traps. No commas, percent sign or currency text.
    with localcontext(Context(prec=80, rounding=ROUND_HALF_EVEN)):
        if metric.metric_id in (RATE, "consumption.failed_rate", "dimension.share"):
            return f"{Decimal(metric.value) * 100:.2f}"
        return f"{metric.value:.2f}"


def _missing(chart_id: str, kind: str, reason: SafeCode) -> ChartModel:
    return ChartModel(chart_id, kind, CapabilityState.UNAVAILABLE, (reason.value,), (), ())


def _chart(
    chart_id: str,
    kind: str,
    categories: tuple[str, ...],
    values: tuple[tuple[str, tuple[MetricValue, ...]], ...],
    reasons: tuple[str, ...] = (),
) -> ChartModel:
    if not categories or not values:
        return _missing(chart_id, kind, SafeCode.MISSING_EVIDENCE)
    if not any(m.value is not None for _, metrics in values for m in metrics):
        return _missing(chart_id, kind, SafeCode.ZERO_DENOMINATOR)
    all_reasons = tuple(
        dict.fromkeys((*reasons, *(r for _, ms in values for m in ms for r in m.reason_codes)))
    )
    series = tuple(
        ChartSeries(
            f"s{i}",
            label,
            metrics[0].metric_id,
            metrics[0].version,
            metrics[0].currency,
            tuple(_point(m) for m in metrics),
        )
        for i, (label, metrics) in enumerate(values)
    )
    return ChartModel(
        chart_id,
        kind,
        CapabilityState.DEGRADED if all_reasons else CapabilityState.AVAILABLE,
        all_reasons,
        categories,
        series,
    )


def _metric(
    cells: tuple[DashboardCell, ...],
    metric_id: str,
    currencies: tuple[str, ...],
    currency: str | None = None,
    *,
    context: QueryContext,
) -> MetricValue:
    return context.metrics.metric(cells, metric_id, currency)


def _group(
    cells: tuple[DashboardCell, ...],
    fields: tuple[str, ...],
    *,
    rank: str | None = None,
    context: QueryContext,
) -> tuple[tuple[str, tuple[DashboardCell, ...]], ...]:
    groups = group_cells(cells, fields, rank, metrics=context.metrics)
    if rank:
        groups = groups[:10]
    return tuple(
        ((label if len(label := " / ".join(group.key)) <= 255 else label[:254] + "…"), group.cells)
        for group in groups
    )


def _group_chart(
    chart_id: str,
    kind: str,
    groups: tuple[tuple[str, tuple[DashboardCell, ...]], ...],
    metric_id: str,
    context: QueryContext,
    *,
    money: bool = False,
    reasons: tuple[str, ...] = (),
) -> ChartModel:
    if money:
        values = tuple(
            (
                f"成功金额 {currency}",
                tuple(
                    _metric(cells, metric_id, (currency,), currency, context=context)
                    for _, cells in groups
                ),
            )
            for currency in context.currencies
        )
    else:
        values = (
            (
                metric_id,
                tuple(
                    _metric(cells, metric_id, context.currencies, context=context)
                    for _, cells in groups
                ),
            ),
        )
    return _chart(chart_id, kind, tuple(label for label, _ in groups), values, reasons)


def _charts(context: QueryContext) -> tuple[ChartModel, ...]:
    scope = context.query.selection.scope
    current = window_cells(context.matched, scope.window)
    groups = _group(current, ("card_type",), context=context)
    merchants = _group(current, ("institution_id", "merchant_id"), rank=COUNT, context=context)
    bin6 = _group(current, ("bin6",), rank=COUNT, context=context)
    failure_cells = tuple(c for c in current if c.failed_count)
    failure_groups = _group(failure_cells, ("response_code",), context=context)
    models: dict[str, ChartModel] = {}
    if context.coverage.continuous:
        daily = tuple(
            (day.isoformat(), window_cells(current, DateWindow(day, day)))
            for day in days(scope.window)
        )
        models["chartDay"] = _group_chart("chartDay", "line", daily, COUNT, context)
    else:
        models["chartDay"] = _missing("chartDay", "line", SafeCode.OBSERVATION_INCOMPLETE)
    if (
        context.coverage.current_complete
        and context.coverage.comparison_complete
        and scope.comparison_window
    ):
        periods = (
            ("对比期", window_cells(context.matched, scope.comparison_window)),
            ("当前期", current),
        )
        models["chartHistAmt"] = _group_chart(
            "chartHistAmt", "bar", periods, SUCCESS_AMOUNT, context, money=True
        )
        models["chartHistRate"] = _group_chart("chartHistRate", "bar", periods, RATE, context)
    else:
        for name in ("chartHistAmt", "chartHistRate"):
            models[name] = _missing(name, "bar", SafeCode.COMPARISON_INCOMPLETE)
    models["chartGrpAmt"] = _group_chart(
        "chartGrpAmt", "bar", groups, SUCCESS_AMOUNT, context, money=True
    )
    shares = tuple(context.metrics.share(cells, current) for _, cells in groups)
    models["chartGrpPie"] = _chart(
        "chartGrpPie", "pie", tuple(label for label, _ in groups), (("消费笔数占比 %", shares),)
    )
    models["chartGrpRate"] = _group_chart("chartGrpRate", "bar", groups, RATE, context)
    models["chartMerch"] = _group_chart(
        "chartMerch", "bar", merchants, SUCCESS_AMOUNT, context, money=True
    )
    models["chartCountry"] = _group_chart(
        "chartCountry", "bar", bin6, COUNT, context, reasons=(SafeCode.MAPPING_UNAVAILABLE.value,)
    )
    for name in ("chartIssuer", "chartIssuerAvg", "chartIssuerHour"):
        models[name] = _missing(name, "bar", SafeCode.MAPPING_UNAVAILABLE)
    for name, kind in (("chartFailPie", "pie"), ("chartFailBar", "bar")):
        models[name] = _group_chart(
            name,
            kind,
            failure_groups
            if kind == "pie"
            else _group(failure_cells, ("response_code",), rank=FAILED, context=context),
            FAILED,
            context,
            reasons=(SafeCode.MAPPING_UNAVAILABLE.value,),
        )
    hours = tuple(
        (f"{hour:02}:00", tuple(c for c in current if c.dimensions.source_hour == hour))
        for hour in range(24)
    )
    models["chartHour"] = _group_chart(
        "chartHour", "bar", hours, COUNT, context, reasons=(SafeCode.TIMEZONE_UNCONFIRMED.value,)
    )
    definitions = {d.currency: d for d in context.dataset.bucket_definitions}
    bucket_groups = []
    missing = False
    bucket_reason = bucket_render_reason(context)
    if bucket_reason is not SafeCode.LIMIT_EXCEEDED:
        for currency in context.currencies:
            definition = definitions.get(currency)
            if definition is None:
                missing = True
                continue
            for edge in definition.edges:
                label = assign_bucket(edge, definition)
                bucket_groups.append(
                    (
                        f"{currency} {label}",
                        tuple(
                            c
                            for c in current
                            if c.dimensions.currency == currency and c.bucket_label == label
                        ),
                    )
                )
    models["chartAmtBucket"] = _group_chart(
        "chartAmtBucket",
        "bar",
        tuple(bucket_groups),
        "consumption.success_count",
        context,
        reasons=(SafeCode.BUCKET_UNAPPROVED.value,) if missing else (),
    )
    if bucket_reason is not None:
        models["chartAmtBucket"] = _missing("chartAmtBucket", "bar", bucket_reason)
    # Incomplete evidence cannot silently yield observed chart values.
    if not context.coverage.current_complete:
        return tuple(
            _missing(name, models[name].kind, SafeCode.COVERAGE_INCOMPLETE) for name in CHART_IDS
        )
    return tuple(models[name] for name in CHART_IDS)


def project_dashboard(dataset: DashboardDataset, query: DashboardQuery) -> DashboardView:
    """Project one pinned frozen query; caller performs authorization beforehand."""
    context = prepare_query(dataset, query)
    scope = query.selection.scope
    kpis = context.metrics.values(
        window_cells(context.matched, scope.window),
        context.currencies,
        context.coverage.current_complete,
    )
    chapters, tables = project_modules_and_tables(context)
    refs = tuple(
        MetricReference(m.metric_id, m.version)
        for m in kpis
        if m.metric_id in (COUNT, RATE) and m.state is not CapabilityState.UNAVAILABLE
    )
    conclusions = (
        (
            Conclusion(
                "observed-consumption-summary",
                ConclusionKind.FACT,
                refs,
                scope.window,
                context.coverage.reason_codes,
            ),
        )
        if refs
        else ()
    )
    return DashboardView(
        dataset.snapshot_id,
        dataset.dataset_sha256,
        query_sha256(query),
        scope,
        context.coverage,
        dataset.manifest.cutoff_utc,
        tuple(d for d in dataset.manifest.dependencies if d.kind.startswith("metric:")),
        kpis,
        chapters,
        _charts(context),
        conclusions,
        tables=tables,
    )
