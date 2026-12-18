"""Synthetic formula regressions; execution is deferred by the task contract."""

from dataclasses import replace
from decimal import Decimal, localcontext

import pytest

from cardbi.contracts.report_input import CapabilityState, SnapshotContractError
from cardbi.contracts.report_metrics import DwsCell
from cardbi.metrics.calculations import (
    evaluate_card_groups,
    evaluate_dimension_share,
    evaluate_input_quality,
    evaluate_metric,
    evaluate_response_coverage,
    sum_money,
)
from cardbi.metrics.definitions import METRIC_DEFINITIONS_V1, metric_dependencies
from tests.unit.warehouse.test_dws import dimensions, fact, synthetic_bundle


def cell(success: int, failed: int, **changes: object) -> DwsCell:
    return DwsCell(dimensions(**changes), success, failed, Decimal("0.00"), Decimal("0.00"))


def test_success_rate_uses_merged_numerator_denominator() -> None:
    cells = (cell(1, 0), cell(1, 8, merchant_id="synthetic-other"))
    rate = evaluate_metric("consumption.terminal_success_rate", cells)
    assert (rate.numerator, rate.denominator, rate.value) == (2, 10, Decimal("0.20"))
    failure = evaluate_metric("consumption.failed_rate", cells)
    assert (failure.numerator, failure.denominator, failure.value) == (8, 10, Decimal("0.80"))
    assert evaluate_metric("consumption.terminal_count", cells).value == 10
    assert evaluate_metric("consumption.success_count", cells).value == 2
    assert evaluate_metric("consumption.failed_count", cells).value == 8


def test_zero_terminal_count_has_unavailable_rate() -> None:
    assert evaluate_metric("consumption.terminal_count", ()).value == 0
    rate = evaluate_metric("consumption.terminal_success_rate", ())
    assert (rate.numerator, rate.denominator, rate.value) == (0, 0, None)
    assert rate.state is CapabilityState.UNAVAILABLE
    assert rate.reason_codes == ("ZERO_DENOMINATOR",)


def test_money_is_separate_by_currency_and_exact() -> None:
    cells = (
        replace(cell(1, 0), attempt_amount=Decimal("0.10"), success_amount=Decimal("0.10")),
        replace(
            cell(1, 0, merchant_id="synthetic-other"),
            attempt_amount=Decimal("0.20"),
            success_amount=Decimal("0.20"),
        ),
    )
    with localcontext() as context:
        context.prec = 2
        metric = evaluate_metric("consumption.success_amount", cells)
    assert metric.value == Decimal("0.30")
    assert metric.currency == "PHP"
    with pytest.raises(SnapshotContractError):
        evaluate_metric("consumption.attempt_amount", cells + (cell(1, 0, currency="USD"),))


def test_63_digit_amounts_accumulate_exactly_and_overflow_is_rejected() -> None:
    huge = Decimal("9" * 63 + ".98")
    first = replace(cell(1, 0), attempt_amount=huge, success_amount=huge)
    penny = replace(
        cell(1, 0, merchant_id="synthetic-other"),
        attempt_amount=Decimal("0.01"),
        success_amount=Decimal("0.01"),
    )
    with localcontext() as context:
        context.prec = 3
        result = evaluate_metric("consumption.attempt_amount", (first, penny))
    assert result.value == Decimal("9" * 63 + ".99")
    with pytest.raises(SnapshotContractError, match="INVALID_MONEY"):
        evaluate_metric(
            "consumption.attempt_amount", (first, replace(penny, attempt_amount=Decimal("0.02")))
        )


def test_returns_preauth_and_unknown_do_not_affect_consumption() -> None:
    cells = (
        cell(2, 3),
        cell(100, 1, transaction_type="退货"),
        cell(100, 1, transaction_type="预授权"),
        cell(100, 1, transaction_type="new-kind"),
    )
    assert evaluate_metric("consumption.terminal_count", cells).value == 5
    cells = tuple(
        replace(item, attempt_amount=Decimal("7.00"), success_amount=Decimal("3.00"))
        for item in cells
    )
    assert evaluate_metric("consumption.attempt_amount", cells).value == Decimal("7.00")
    assert evaluate_metric("consumption.success_amount", cells).value == Decimal("3.00")


def test_ratio_precision_does_not_depend_on_ambient_rounding() -> None:
    with localcontext() as context:
        context.prec = 2
        first = evaluate_metric("consumption.terminal_success_rate", (cell(1, 2),))
    second = evaluate_metric("consumption.terminal_success_rate", (cell(1, 2),))
    assert first == second
    assert isinstance(first.value, Decimal)
    assert str(first.value).startswith("0.333333333333333333333333333333")


def test_rollup_duplicates_and_unknown_metrics_are_rejected() -> None:
    with pytest.raises(SnapshotContractError, match="RECONCILIATION_FAILED"):
        evaluate_metric("consumption.terminal_count", (cell(1, 0), cell(1, 0)))
    with pytest.raises(SnapshotContractError):
        evaluate_metric("revenue", ())


def test_dimension_share_requires_an_exact_base_population() -> None:
    selected = cell(1, 0)
    base = (selected, cell(1, 8, merchant_id="synthetic-other"))
    share = evaluate_dimension_share((selected,), base)
    assert (share.numerator, share.denominator, share.value) == (1, 10, Decimal("0.10"))
    with pytest.raises(SnapshotContractError, match="RECONCILIATION_FAILED"):
        evaluate_dimension_share((replace(selected, success_count=2),), base)
    assert evaluate_metric("dimension.share", base).value is None


def test_input_quality_comes_from_evidence_not_fact_counts() -> None:
    bundle = synthetic_bundle()
    values = {value.metric_id: value for value in evaluate_input_quality(bundle)}
    assert values["source.raw_count"].value == 7
    assert values["source.parsed_count"].value == 7
    assert values["source.accepted_count"].value == 3
    ratio = values["source.duplicate_ratio"]
    assert (ratio.numerator, ratio.denominator) == (2, 7)
    assert values["source.conflict_count"].value == 1
    assert values["source.quarantined_count"].value == 1
    assert values["source.field_completeness"].state is CapabilityState.UNAVAILABLE
    assert values["source.field_completeness"].value is None
    assert evaluate_metric("source.raw_count", (cell(4, 5),)).value is None


def test_zero_input_quality_ratio_is_unavailable() -> None:
    values = {
        value.metric_id: value for value in evaluate_input_quality(synthetic_bundle(empty=True))
    }
    assert values["source.raw_count"].value == 0
    assert values["source.duplicate_ratio"].value is None
    assert values["source.duplicate_ratio"].denominator == 0


def test_registry_dependencies_cover_every_stable_metric() -> None:
    ids = {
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
        "dimension.share",
        "response.description_coverage",
        "card_group.observed_count",
    }
    assert {definition.metric_id for definition in METRIC_DEFINITIONS_V1} == ids
    assert {dependency.kind for dependency in metric_dependencies()} == {"metric:" + i for i in ids}
    assert all(dependency.version == "v1" for dependency in metric_dependencies())


def test_card_groups_cannot_be_recovered_from_ordinary_cells() -> None:
    assert evaluate_metric("card_group.observed_count", (cell(1, 0),)).value is None
    assert evaluate_card_groups(()).value == 0


def test_response_description_coverage_uses_deduplicated_consumption_facts() -> None:
    described = fact("described")
    described = replace(
        described,
        record=replace(
            described.record, payment_response_description="synthetic approved description"
        ),
    )
    missing = fact("missing")
    ignored = fact("return", transaction_type="退货")
    result = evaluate_response_coverage((described, missing, ignored))
    assert (result.numerator, result.denominator, result.value) == (1, 2, Decimal("0.5"))
    assert evaluate_metric("response.description_coverage", (cell(1, 0),)).value is None


def test_incomplete_source_observation_degrades_duplicate_ratio() -> None:
    bundle = synthetic_bundle()
    incomplete = replace(bundle.evidence[0], raw_count=7, complete=False)
    bundle = replace(bundle, evidence=(incomplete, bundle.evidence[1]))
    values = {value.metric_id: value for value in evaluate_input_quality(bundle)}
    assert values["source.raw_count"].value == 8
    assert values["source.duplicate_ratio"].state is CapabilityState.DEGRADED
    assert values["source.duplicate_ratio"].reason_codes == ("OBSERVATION_INCOMPLETE",)


def test_combined_unsigned_counts_cannot_overflow() -> None:
    cells = (cell(2**64 - 1, 0), cell(1, 0, merchant_id="synthetic-other"))
    with pytest.raises(SnapshotContractError, match="INVALID_COUNT"):
        evaluate_metric("consumption.terminal_count", cells)


def test_money_rejects_float_nonfinite_and_nonzero_extra_scale() -> None:
    for amount in (0.1, Decimal("NaN"), Decimal("Infinity"), Decimal("0.001")):
        with pytest.raises(SnapshotContractError):
            sum_money((amount,))  # type: ignore[arg-type]


def test_money_representation_has_two_places_without_rounding_source_values() -> None:
    assert str(sum_money((Decimal("1.0000"), Decimal("0.10")))) == "1.10"
    assert str(sum_money((Decimal("-0.00"),))) == "0.00"
