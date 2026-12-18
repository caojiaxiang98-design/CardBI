"""Reconcile the pure full-set query against literal synthetic fixture totals."""

from decimal import Decimal
from cardbi.local_validation.dashboard.contracts import DashboardSelection
from tests.unit.local_validation.dashboard.test_query import make_dataset, project, metric, chart


def test_dashboard_filters_reconcile_currency_separation_and_population():
    dataset = make_dataset()
    view = project(dataset)
    assert metric(view, "consumption.terminal_count").value == 7
    assert metric(view, "consumption.success_count").value == 5
    assert metric(view, "consumption.failed_count").value == 2
    assert metric(view, "consumption.attempt_amount", "PHP").value == Decimal("57.00")
    assert metric(view, "consumption.success_amount", "PHP").value == Decimal("49.00")
    first = project(dataset, DashboardSelection(dataset.scope, payment_channel_ids=("01",)))
    second = project(dataset, DashboardSelection(dataset.scope, payment_channel_ids=("02",)))
    assert metric(first, "consumption.terminal_count").value == 3
    assert metric(second, "consumption.terminal_count").value == 4
    assert chart(view, "chartFailBar").state.value == "degraded"


def test_currency_amounts_never_fx_or_cross_currency_summed():
    dataset = make_dataset(original_currencies=True)
    view = project(dataset)
    assert metric(view, "consumption.terminal_count").value == 7
    assert metric(view, "consumption.attempt_amount", "USD").value == Decimal("40.00")
    assert metric(view, "consumption.success_amount", "USD").value == Decimal("37.00")
    assert metric(view, "consumption.attempt_amount", "HKD").value == Decimal("17.00")
    assert metric(view, "consumption.success_amount", "HKD").value == Decimal("12.00")
    assert {s.currency for s in chart(view, "chartGrpAmt").series} == {"USD", "HKD"}
