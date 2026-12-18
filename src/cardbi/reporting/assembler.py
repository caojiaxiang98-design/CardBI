"""Assemble public report projections from already calculated DWS statistics."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import cast

from cardbi.contracts.report_facts import FactDimensions
from cardbi.contracts.report_input import (
    CapabilityState,
    DateWindow,
    DependencyVersion,
    SafeCode,
    _reject,
    _tuple_of,
)
from cardbi.contracts.report_metrics import DwsCell, DwsResult, MetricValue, ReportRequest
from cardbi.contracts.report_models import (
    ChapterView,
    CoverageResult,
    DimensionRow,
    MetricReference,
    ModuleCapability,
    ModuleView,
    ReportViewModel,
)
from cardbi.contracts.report_snapshot import BuildIdentity, request_sha256
from cardbi.metrics.calculations import (
    MONEY_METRIC_IDS,
    evaluate_metric,
    evaluate_money,
    unavailable,
)
from cardbi.reporting.conclusions import build_conclusions
from cardbi.reporting.view_models import (
    CHAPTER_LAYOUT,
    MODULE_GROUP_BY,
    MODULE_METRICS,
)
from cardbi.warehouse.ads import build_ads


def _cells_for_window(cells: tuple[DwsCell, ...], window: DateWindow) -> tuple[DwsCell, ...]:
    return tuple(
        cell for cell in cells if window.start <= cell.dimensions.business_date <= window.end
    )


def _metric_values(
    metric_ids: tuple[str, ...],
    cells: tuple[DwsCell, ...],
    currencies: tuple[str, ...],
) -> tuple[MetricValue, ...]:
    values: list[MetricValue] = []
    for metric_id in metric_ids:
        if metric_id in MONEY_METRIC_IDS:
            scoped = tuple(
                sorted(
                    set(currencies) | {cell.dimensions.currency for cell in cells},
                )
            )
            values.extend(
                evaluate_money(
                    metric_id,
                    tuple(cell for cell in cells if cell.dimensions.currency == currency),
                    currency,
                )
                for currency in scoped
            )
        else:
            values.append(evaluate_metric(metric_id, cells))
    return tuple(values)


def _placeholder(
    request: ReportRequest,
    window: DateWindow,
    group_by: tuple[str, ...],
    values: tuple[object, ...],
    cells: tuple[DwsCell, ...],
) -> FactDimensions:
    if cells:
        dimensions = cells[0].dimensions
    else:
        dimensions = FactDimensions(
            window.start,
            0,
            request.filters.institution_ids[0],
            "unknown",
            "unknown",
            "unknown",
            request.filters.currencies[0] if request.filters.currencies else "UNK",
            "unknown",
            "unknown",
            "unknown",
            "unknown",
            "unknown",
            "unknown",
        )
    changes = dict(zip(group_by, values, strict=True))
    if "business_date" not in changes:
        changes["business_date"] = window.start
    allowed = {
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
    }
    if not set(changes) <= allowed:
        _reject(SafeCode.UNKNOWN_DIMENSION)
    return FactDimensions(
        business_date=cast(date, changes.get("business_date", dimensions.business_date)),
        source_hour=cast(int, changes.get("source_hour", dimensions.source_hour)),
        institution_id=cast(str, changes.get("institution_id", dimensions.institution_id)),
        payment_channel_id=cast(
            str, changes.get("payment_channel_id", dimensions.payment_channel_id)
        ),
        owning_channel_id=cast(str, changes.get("owning_channel_id", dimensions.owning_channel_id)),
        merchant_id=cast(str, changes.get("merchant_id", dimensions.merchant_id)),
        currency=cast(str, changes.get("currency", dimensions.currency)),
        transaction_type=cast(str, changes.get("transaction_type", dimensions.transaction_type)),
        card_type=cast(str, changes.get("card_type", dimensions.card_type)),
        bin6=cast(str, changes.get("bin6", dimensions.bin6)),
        three_ds_tag=cast(str, changes.get("three_ds_tag", dimensions.three_ds_tag)),
        payment_type_id=cast(str, changes.get("payment_type_id", dimensions.payment_type_id)),
        response_code=cast(str, changes.get("response_code", dimensions.response_code)),
    )


def _group_rows(
    module_id: str,
    metric_ids: tuple[str, ...],
    cells: tuple[DwsCell, ...],
    request: ReportRequest,
    window: DateWindow,
) -> tuple[DimensionRow, ...]:
    base_group = MODULE_GROUP_BY[module_id]
    rows: list[DimensionRow] = []
    nonmoney = tuple(metric for metric in metric_ids if metric not in MONEY_METRIC_IDS)
    money = tuple(metric for metric in metric_ids if metric in MONEY_METRIC_IDS)

    groups: dict[tuple[object, ...], list[DwsCell]] = {}
    for cell in cells:
        key = tuple(getattr(cell.dimensions, name) for name in base_group)
        groups.setdefault(key, []).append(cell)
    if module_id == "daily":
        day = window.start
        while day <= window.end:
            groups.setdefault((day,), [])
            day += timedelta(days=1)

    for key in sorted(groups):
        selected = tuple(groups[key])
        day = cast(date, key[0])
        dimensions = _placeholder(
            request,
            DateWindow(day, day) if base_group == ("business_date",) else window,
            base_group,
            key,
            selected,
        )
        row_window = DateWindow(day, day) if base_group == ("business_date",) else window
        if nonmoney:
            rows.append(
                DimensionRow(
                    row_window,
                    base_group,
                    dimensions,
                    _metric_values(nonmoney, selected, request.filters.currencies),
                )
            )
        if money:
            currencies = tuple(
                sorted(
                    set(request.filters.currencies)
                    | {cell.dimensions.currency for cell in selected}
                )
            )
            for currency in currencies:
                currency_cells = tuple(
                    cell for cell in selected if cell.dimensions.currency == currency
                )
                money_group = tuple(
                    name
                    for name in (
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
                    if name in (*base_group, "currency")
                )
                money_values = tuple(
                    currency if name == "currency" else key[base_group.index(name)]
                    for name in money_group
                )
                money_dimensions = _placeholder(
                    request,
                    row_window,
                    money_group,
                    money_values,
                    currency_cells or selected,
                )
                rows.append(
                    DimensionRow(
                        row_window,
                        money_group,
                        money_dimensions,
                        _metric_values(money, currency_cells, (currency,)),
                    )
                )
    return tuple(rows)


def _aggregate_row(
    window: DateWindow,
    metric_ids: tuple[str, ...],
    values: tuple[MetricValue, ...],
) -> DimensionRow:
    by_id = {(value.metric_id, value.currency): value for value in values}
    metrics: list[MetricValue] = []
    for metric_id in metric_ids:
        found = tuple(value for (current, _), value in by_id.items() if current == metric_id)
        metrics.extend(sorted(found, key=lambda value: value.currency or ""))
        if not found:
            metrics.append(unavailable(metric_id))
    return DimensionRow(window, (), None, tuple(metrics))


def assemble_report(
    identity: BuildIdentity,
    cutoff_utc: datetime,
    request: ReportRequest,
    dws: DwsResult,
    quality: tuple[MetricValue, ...],
    coverage: CoverageResult,
    capabilities: tuple[ModuleCapability, ...],
    dependencies: tuple[DependencyVersion, ...],
) -> ReportViewModel:
    if (
        not isinstance(identity, BuildIdentity)
        or not isinstance(request, ReportRequest)
        or not isinstance(dws, DwsResult)
        or not isinstance(coverage, CoverageResult)
    ):
        _reject()
    identity.__post_init__()
    request.__post_init__()
    dws.__post_init__()
    coverage.__post_init__()
    _tuple_of(quality, MetricValue)
    _tuple_of(capabilities, ModuleCapability)
    _tuple_of(dependencies, DependencyVersion)
    if identity.report_id != request.report_id or identity.request_sha256 != request_sha256(
        request
    ):
        _reject(SafeCode.INPUT_MISMATCH)
    capability_by_id = {item.module_id: item for item in capabilities}
    module_ids = tuple(module for _, _, modules in CHAPTER_LAYOUT for module in modules)
    if len(capability_by_id) != len(capabilities) or set(capability_by_id) != set(module_ids):
        _reject(SafeCode.MISSING_EVIDENCE)
    dependency_versions = tuple(sorted(dependencies, key=lambda item: item.kind))
    metric_versions = tuple(item for item in dependency_versions if item.kind.startswith("metric:"))
    metric_version_by_id = {
        item.kind.removeprefix("metric:"): item.version for item in metric_versions
    }
    available_metric_ids = set(metric_version_by_id)
    required_metric_ids = {metric for planned in MODULE_METRICS.values() for metric in planned}
    if (
        not required_metric_ids <= available_metric_ids
        or any(version != "v1" for version in metric_version_by_id.values())
        or any(
            metric.metric_id not in available_metric_ids
            or metric.version != metric_version_by_id[metric.metric_id]
            for metric in (*dws.totals, *quality)
        )
    ):
        _reject(SafeCode.MISSING_EVIDENCE)
    current_cells = _cells_for_window(dws.cells, request.window)
    combined_totals = tuple(dws.totals) + tuple(quality)

    chapters: list[ChapterView] = []
    for chapter_id, title, chapter_modules in CHAPTER_LAYOUT:
        modules: list[ModuleView] = []
        for module_id in chapter_modules:
            planned = MODULE_METRICS[module_id]
            missing = tuple(metric for metric in planned if metric not in available_metric_ids)
            capability = capability_by_id[module_id]
            refs = tuple(
                MetricReference(metric, metric_version_by_id[metric])
                for metric in planned
                if metric in available_metric_ids
            )
            if missing and capability.state is not CapabilityState.UNAVAILABLE:
                capability = ModuleCapability(
                    module_id,
                    CapabilityState.UNAVAILABLE,
                    tuple(
                        dict.fromkeys((*capability.reason_codes, SafeCode.MISSING_EVIDENCE.value))
                    ),
                    tuple(
                        dict.fromkeys(
                            (
                                *capability.required_fields,
                                *(f"metric:{metric}" for metric in missing),
                            )
                        )
                    ),
                )
            rows: tuple[DimensionRow, ...] = ()
            if capability.state is not CapabilityState.UNAVAILABLE and not missing:
                if module_id == "overview":
                    rows = (_aggregate_row(request.window, planned, combined_totals),)
                elif module_id == "period-comparison" and request.comparison_window is not None:
                    base_cells = _cells_for_window(dws.cells, request.comparison_window)
                    rows = (
                        _aggregate_row(
                            request.window,
                            planned,
                            _metric_values(planned, current_cells, request.filters.currencies),
                        ),
                        _aggregate_row(
                            request.comparison_window,
                            planned,
                            _metric_values(planned, base_cells, request.filters.currencies),
                        ),
                    )
                elif module_id == "masked-group-observation":
                    rows = (_aggregate_row(request.window, planned, dws.totals),)
                elif module_id in MODULE_GROUP_BY:
                    selected = current_cells
                    if module_id == "raw-failure-code":
                        selected = tuple(cell for cell in selected if cell.failed_count > 0)
                    rows = _group_rows(module_id, planned, selected, request, request.window)
            modules.append(ModuleView(module_id, capability, refs, rows))
        chapters.append(ChapterView(chapter_id, title, tuple(modules)))
    provisional = ReportViewModel(
        identity.snapshot_id,
        identity.manifest_sha256,
        cutoff_utc,
        request,
        coverage,
        metric_versions,
        dependency_versions,
        tuple(chapters),
        (),
    )
    result = replace(provisional, conclusions=build_conclusions(provisional))
    return build_ads(result)
