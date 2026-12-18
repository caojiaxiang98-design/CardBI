"""Fixed eight-chapter projections and deterministic public-model ordering."""

from dataclasses import replace
from decimal import Decimal

from cardbi.contracts.report_facts import FactDimensions
from cardbi.contracts.report_models import DimensionRow, ReportViewModel

CHAPTER_LAYOUT: tuple[tuple[int, str, tuple[str, ...]], ...] = (
    (1, "总体汇总", ("overview", "daily", "card-payment")),
    (2, "历史对比", ("period-comparison", "fraud-trace", "chargeback-events", "business-shape")),
    (3, "卡组细分", ("card-brand", "3ds-tags", "wallet")),
    (4, "商户与脱敏卡组行为", ("merchant", "bin6", "masked-group-observation")),
    (5, "发卡行", ("issuer",)),
    (6, "失败原因", ("raw-failure-code", "confirmed-failure-category")),
    (7, "时段和金额", ("source-hour", "currency-amount-buckets")),
    (8, "数据结论", ("conclusions",)),
)

MODULE_METRICS: dict[str, tuple[str, ...]] = {
    "overview": (
        "consumption.terminal_count",
        "consumption.success_count",
        "consumption.failed_count",
        "consumption.terminal_success_rate",
        "consumption.failed_rate",
        "consumption.attempt_amount",
        "consumption.success_amount",
        "source.raw_count",
        "source.parsed_count",
        "source.accepted_count",
        "source.duplicate_ratio",
        "source.conflict_count",
        "source.quarantined_count",
        "source.field_completeness",
    ),
    "daily": (
        "consumption.terminal_count",
        "consumption.success_count",
        "consumption.failed_count",
        "consumption.terminal_success_rate",
        "consumption.failed_rate",
        "consumption.attempt_amount",
        "consumption.success_amount",
    ),
    "card-payment": ("consumption.terminal_count", "consumption.terminal_success_rate"),
    "period-comparison": (
        "consumption.terminal_count",
        "consumption.success_count",
        "consumption.failed_count",
        "consumption.terminal_success_rate",
        "consumption.attempt_amount",
        "consumption.success_amount",
    ),
    "fraud-trace": (),
    "chargeback-events": (),
    "business-shape": ("consumption.terminal_count",),
    "card-brand": ("consumption.terminal_count", "consumption.terminal_success_rate"),
    "3ds-tags": ("consumption.terminal_count", "consumption.terminal_success_rate"),
    "wallet": (),
    "merchant": ("consumption.terminal_count", "consumption.success_amount"),
    "bin6": ("consumption.terminal_count", "consumption.terminal_success_rate"),
    "masked-group-observation": ("card_group.observed_count",),
    "issuer": (),
    "raw-failure-code": ("consumption.failed_count", "consumption.failed_rate"),
    "confirmed-failure-category": (),
    "source-hour": ("consumption.terminal_count", "consumption.terminal_success_rate"),
    "currency-amount-buckets": (),
    "conclusions": ("consumption.terminal_count", "consumption.terminal_success_rate"),
}

MODULE_GROUP_BY: dict[str, tuple[str, ...]] = {
    "daily": ("business_date",),
    "card-payment": ("payment_type_id",),
    "business-shape": ("transaction_type",),
    "card-brand": ("card_type",),
    "3ds-tags": ("three_ds_tag",),
    "merchant": ("institution_id", "merchant_id"),
    "bin6": ("bin6",),
    "raw-failure-code": ("response_code",),
    "source-hour": ("source_hour",),
}

RANKED_MODULES = frozenset(
    {
        "card-payment",
        "card-brand",
        "3ds-tags",
        "merchant",
        "bin6",
        "raw-failure-code",
    }
)


def _dimensions_key(value: FactDimensions | None) -> tuple[str | int, ...]:
    if value is None:
        return ()
    return (
        value.business_date.isoformat(),
        value.source_hour,
        value.institution_id,
        value.payment_channel_id,
        value.owning_channel_id,
        value.merchant_id,
        value.currency,
        value.transaction_type,
        value.card_type,
        value.bin6,
        value.three_ds_tag,
        value.payment_type_id,
        value.response_code,
    )


def _rank_value(row: DimensionRow) -> Decimal:
    values = [metric.value for metric in row.metrics if metric.value is not None]
    if not values:
        return Decimal("-1")
    value = values[0]
    return value if isinstance(value, Decimal) else Decimal(value)


def canonicalize_report(model: ReportViewModel) -> ReportViewModel:
    """Sort existing projections only; never recalculate or fill a value."""
    model.__post_init__()
    chapters = []
    for chapter in model.chapters:
        modules = []
        for module in chapter.modules:
            if module.module_id in RANKED_MODULES:
                rows = tuple(
                    sorted(
                        module.rows,
                        key=lambda row: (
                            -_rank_value(row),
                            row.window.start,
                            row.window.end,
                            row.group_by,
                            _dimensions_key(row.dimensions),
                        ),
                    )
                )
            else:
                rows = tuple(
                    sorted(
                        module.rows,
                        key=lambda row: (
                            row.window.start,
                            row.window.end,
                            row.group_by,
                            _dimensions_key(row.dimensions),
                        ),
                    )
                )
            modules.append(replace(module, rows=rows))
        chapters.append(replace(chapter, modules=tuple(modules)))
    result = replace(
        model,
        chapters=tuple(chapters),
        conclusions=tuple(sorted(model.conclusions, key=lambda item: item.conclusion_id)),
    )
    result.__post_init__()
    return result
