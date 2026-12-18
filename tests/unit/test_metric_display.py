"""Ratio display follows versioned units and deterministic two-place formatting."""

from decimal import Decimal, Inexact, ROUND_DOWN, localcontext

import pytest

from cardbi.contracts.report_input import CapabilityState
from cardbi.contracts.report_metrics import MetricValue
from cardbi.web.presentation import metric_text


@pytest.mark.parametrize(
    "value,expected",
    [
        ("0.333333333333333333333333333333333333", "33.33%"),
        ("0.12505", "12.50%"),
        ("0.12515", "12.52%"),
        ("0", "0.00%"),
    ],
)
def test_dimension_share_is_displayed_as_percent(value, expected):
    metric = MetricValue(
        "dimension.share", "v1", 1, 3, Decimal(value), None, CapabilityState.AVAILABLE, ()
    )
    assert metric_text(metric) == expected


def test_percentage_formatting_does_not_inherit_decimal_traps():
    metric = MetricValue(
        "consumption.terminal_success_rate",
        "v1",
        1,
        3,
        Decimal("0.33333333333333333333333333333333"),
        None,
        CapabilityState.AVAILABLE,
        (),
    )
    with localcontext() as context:
        context.prec = 2
        context.rounding = ROUND_DOWN
        context.traps[Inexact] = True
        assert metric_text(metric) == "33.33%"
