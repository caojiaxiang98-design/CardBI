"""Presentation-only formatting; business formulas remain in report metrics."""

from dataclasses import dataclass
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext

from cardbi.contracts.report_input import CapabilityState, SafeCode
from cardbi.contracts.report_metrics import MetricValue
from cardbi.contracts.report_models import ModuleView, ReportViewModel
from cardbi.contracts.report_snapshot import FrozenSnapshot, PublishedReport
from cardbi.metrics.definitions import METRIC_DEFINITIONS_V1

_METRIC_UNITS = {(item.metric_id, item.version): item.unit for item in METRIC_DEFINITIONS_V1}


@dataclass(frozen=True, slots=True)
class PageContext:
    available: bool
    reason_code: str | None
    snapshot: FrozenSnapshot | None
    model: ReportViewModel | None
    modules: dict[str, ModuleView]


def page_context(report: PublishedReport) -> PageContext:
    report.__post_init__()
    if report.snapshot is None:
        reason = report.reason_codes[0] if report.reason_codes else SafeCode.NOT_PUBLISHED.value
        return PageContext(False, reason, None, None, {})
    model = report.snapshot.model
    modules = {module.module_id: module for chapter in model.chapters for module in chapter.modules}
    return PageContext(True, None, report.snapshot, model, modules)


def metric_text(metric: MetricValue) -> str:
    metric.__post_init__()
    if metric.state is CapabilityState.UNAVAILABLE or metric.value is None:
        return "暂不可用"
    value = metric.value
    if metric.currency is not None:
        return f"{metric.currency} {Decimal(value):,.2f}"
    if _METRIC_UNITS.get(
        (metric.metric_id, metric.version)
    ) == "ratio" or metric.metric_id.endswith(("rate", "ratio", "coverage", "completeness")):
        with localcontext(Context(prec=160, rounding=ROUND_HALF_EVEN)):
            return f"{Decimal(value) * 100:.2f}%"
    if type(value) is int:
        return f"{value:,}"
    return format(Decimal(value), "f")


def first_metric(module: ModuleView | None, metric_id: str) -> MetricValue | None:
    if module is None:
        return None
    return next(
        (metric for row in module.rows for metric in row.metrics if metric.metric_id == metric_id),
        None,
    )


def money_metrics(module: ModuleView | None, metric_id: str) -> tuple[MetricValue, ...]:
    if module is None:
        return ()
    return tuple(
        metric for row in module.rows for metric in row.metrics if metric.metric_id == metric_id
    )


def capability_label(state: CapabilityState) -> str:
    return {
        CapabilityState.AVAILABLE: "可用",
        CapabilityState.DEGRADED: "降级",
        CapabilityState.UNAVAILABLE: "暂不可用",
    }[state]


def reason_label(code: str) -> str:
    return {
        "NOT_PUBLISHED": "尚无已发布报告快照",
        "COVERAGE_INCOMPLETE": "请求范围的数据覆盖不完整",
        "COMPARISON_INCOMPLETE": "同期对比范围尚未完整验证",
        "TIMEZONE_UNCONFIRMED": "源交易时间时区尚未确认",
        "MISSING_EVIDENCE": "缺少经过验证的必要证据",
        "SOURCE_UNAVAILABLE": "当前数据源未提供必要字段",
        "MAPPING_UNAVAILABLE": "批准的映射字典尚不可用",
        "EVENT_UNAVAILABLE": "事件数据尚未通过验证",
        "BUCKET_UNAPPROVED": "金额区间定义尚未批准",
        "RULE_UNAPPROVED": "行为规则尚未批准",
    }.get(code, "能力证据尚未满足")


__all__ = [
    "PageContext",
    "capability_label",
    "first_metric",
    "metric_text",
    "money_metrics",
    "page_context",
    "reason_label",
]
