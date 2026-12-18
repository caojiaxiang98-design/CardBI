"""Evidence-linked conclusion contracts; execution is deferred."""

from cardbi.contracts.report_input import CapabilityState
from cardbi.contracts.report_models import ConclusionKind
from tests.unit.reporting.test_assembler import model


def test_every_conclusion_references_exact_metric_scope() -> None:
    report = model()
    available = {
        (row.window, metric.metric_id, metric.version)
        for chapter in report.chapters
        for module in chapter.modules
        for row in module.rows
        for metric in row.metrics
        if metric.state is not CapabilityState.UNAVAILABLE
    }
    assert report.conclusions
    for conclusion in report.conclusions:
        assert conclusion.window in (report.request.window, report.request.comparison_window)
        assert conclusion.metric_references
        assert all(
            (conclusion.window, reference.metric_id, reference.version) in available
            for reference in conclusion.metric_references
        )
        assert conclusion.kind in (ConclusionKind.FACT, ConclusionKind.NEEDS_REVIEW)


def test_conclusions_never_claim_revenue_cause_wallet_or_legitimacy() -> None:
    report = model()
    prohibited = ("revenue", "cause", "wallet", "legitimate", "fraud-confirmed")
    assert all(
        not any(word in conclusion.conclusion_id for word in prohibited)
        for conclusion in report.conclusions
    )
