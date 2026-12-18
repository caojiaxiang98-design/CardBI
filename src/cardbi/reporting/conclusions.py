"""Closed, evidence-linked conclusion identifiers; no generated business prose."""

from cardbi.contracts.report_input import CapabilityState
from cardbi.contracts.report_models import (
    Conclusion,
    ConclusionKind,
    MetricReference,
    ReportViewModel,
)


def build_conclusions(model: ReportViewModel) -> tuple[Conclusion, ...]:
    model.__post_init__()
    current = {
        (metric.metric_id, metric.version): metric
        for chapter in model.chapters
        for module in chapter.modules
        for row in module.rows
        if row.window == model.request.window
        for metric in row.metrics
        if metric.state is not CapabilityState.UNAVAILABLE
    }
    refs = tuple(
        MetricReference(metric_id, "v1")
        for metric_id in (
            "consumption.terminal_count",
            "consumption.terminal_success_rate",
        )
        if (metric_id, "v1") in current
    )
    if not refs:
        return ()
    limitations = tuple(model.coverage.reason_codes)
    kind = ConclusionKind.FACT if model.coverage.current_complete else ConclusionKind.NEEDS_REVIEW
    if kind is ConclusionKind.NEEDS_REVIEW and not limitations:
        return ()
    return (
        Conclusion(
            "observed-consumption-summary",
            kind,
            refs,
            model.request.window,
            limitations,
        ),
    )
