"""Independent synthetic S0 values, without using Task 2's reader or DWD builder."""

from dataclasses import fields, replace
from datetime import date
from decimal import Decimal
from hashlib import sha256

import pytest

from cardbi.contracts.report_facts import (
    DwdFact,
    DwdResult,
    FactDimensions,
    FactLineage,
    FixedInputBundle,
    FixedInputRow,
    InputEvidence,
    TransactionKind,
)
from cardbi.contracts.report_input import (
    CapabilityState,
    DateWindow,
    SnapshotContractError,
    _canonical,
    _wire,
)
from cardbi.contracts.report_metrics import ReportFilters, ReportRequest
from cardbi.metrics.calculations import evaluate_card_groups, evaluate_metric
from cardbi.warehouse.dws import aggregate_dws, cell_identity
from tests.helpers.report_snapshots import CUTOFF, digest, manifest, persisted_record, selection


def dimensions(**changes: object) -> FactDimensions:
    result = FactDimensions(
        date(2020, 1, 1),
        0,
        "000109",
        "p1",
        "o1",
        "m1",
        "PHP",
        "消费",
        "Visa",
        "411111",
        "non 3DS",
        "t1",
        "unknown",
    )
    return replace(result, **changes)


def fact(label: str = "one", **changes: object) -> DwdFact:
    dims = dimensions(**changes)
    record = replace(
        persisted_record(),
        row_version_id=digest("row:" + label),
        candidate_key_digest=digest("key:" + label),
        institution_id=dims.institution_id,
        payment_channel_id=dims.payment_channel_id,
        owning_channel_id=dims.owning_channel_id,
        merchant_id=dims.merchant_id,
        currency=dims.currency,
        transaction_type=dims.transaction_type,
        bin6=dims.bin6,
        card_type=dims.card_type,
        three_ds_fee_tag=dims.three_ds_tag,
        payment_type_id=dims.payment_type_id,
        payment_response_code=dims.response_code,
        amount=Decimal("0.10"),
        masked_card_group="12**34",
    )
    chosen = selection(dims.business_date.day, dims.institution_id)
    lineage = FactLineage(
        chosen.input_version_id,
        record.row_version_id,
        1,
        chosen.run_id,
        chosen.raw_sha256,
        CUTOFF,
        CUTOFF,
    )
    kinds = {
        "消费": TransactionKind.CONSUMPTION,
        "退货": TransactionKind.RETURN,
        "退款": TransactionKind.REFUND,
        "预授权": TransactionKind.PREAUTHORIZATION,
    }
    return DwdFact(
        record, dims, kinds.get(dims.transaction_type, TransactionKind.UNKNOWN), None, (lineage,)
    )


def dwd(facts: tuple[DwdFact, ...]) -> DwdResult:
    ordered = tuple(sorted(facts, key=lambda item: item.record.row_version_id))
    result = DwdResult(ordered, len(ordered), sum(len(f.lineage) for f in ordered), "0" * 64)
    payload = {
        field.name: _wire(getattr(result, field.name))
        for field in fields(result)
        if field.name != "facts_sha256"
    }
    return replace(
        result,
        facts_sha256=sha256(
            _canonical({"domain": "cardbi.report-dwd.v1", "result": payload})
        ).hexdigest(),
    )


def request(**changes: object) -> ReportRequest:
    window = DateWindow(date(2020, 1, 1), date(2020, 1, 2))
    filters = ReportFilters(window, ("000109", "000110"), (), (), (), (), (), (), (), ())
    filters = replace(filters, **changes)
    return ReportRequest("synthetic-metrics", filters.window, None, filters)


def synthetic_bundle(*, empty: bool = False) -> FixedInputBundle:
    first, second = selection(1), selection(2)
    inputs = manifest(inputs=(first, second))
    one, two = fact("one").record, fact("two", merchant_id="m2").record
    two = replace(two, amount=Decimal("0.20"))
    rows = (
        ()
        if empty
        else (
            FixedInputRow(one, first, 1, CUTOFF, CUTOFF),
            FixedInputRow(two, first, 1, CUTOFF, CUTOFF),
            FixedInputRow(one, second, 2, CUTOFF, CUTOFF),
        )
    )
    evidence = tuple(
        InputEvidence(
            chosen,
            CUTOFF,
            raw,
            raw,
            accepted,
            duplicates,
            conflicts,
            quarantined,
            sha256(
                _canonical(
                    {
                        "domain": "cardbi.report-members.v1",
                        "input_version_id": chosen.input_version_id,
                        "row_version_ids": sorted(
                            row.record.row_version_id for row in rows if row.selection == chosen
                        ),
                    }
                )
            ).hexdigest(),
            True,
        )
        for chosen, raw, accepted, duplicates, conflicts, quarantined in (
            (
                first,
                0 if empty else 6,
                0 if empty else 2,
                0 if empty else 2,
                0 if empty else 1,
                0 if empty else 1,
            ),
            (second, 0 if empty else 1, 0 if empty else 1, 0, 0, 0),
        )
    )
    return FixedInputBundle(inputs, evidence, rows)


@pytest.mark.parametrize(
    ("filter_name", "dimension", "different"),
    [
        ("institution_ids", "institution_id", "000110"),
        ("payment_channel_ids", "payment_channel_id", "p2"),
        ("owning_channel_ids", "owning_channel_id", "o2"),
        ("merchant_ids", "merchant_id", "m2"),
        ("currencies", "currency", "USD"),
        ("transaction_types", "transaction_type", "退货"),
        ("card_types", "card_type", "MasterCard"),
        ("three_ds_tags", "three_ds_tag", "on 3DS"),
        ("payment_type_ids", "payment_type_id", "t2"),
    ],
)
def test_all_filters_have_exact_fact_population(
    filter_name: str,
    dimension: str,
    different: str,
) -> None:
    one = fact("one")
    other = fact("other", **{dimension: different})
    selected = request(**{filter_name: (getattr(one.dimensions, dimension),)})
    result = aggregate_dws(dwd((one, other)), selected)
    assert len(result.cells) == 1
    assert result.cells[0].dimensions == one.dimensions
    assert result.cells[0].success_count == 1


def test_filter_intersection_and_closed_window() -> None:
    facts = (
        fact("inside"),
        fact("before", business_date=date(2019, 12, 31)),
        fact("after", business_date=date(2020, 1, 3)),
        fact("channel", payment_channel_id="p2"),
        fact("merchant", merchant_id="m2"),
    )
    result = aggregate_dws(dwd(facts), request(payment_channel_ids=("p1",), merchant_ids=("m1",)))
    assert sum(cell.success_count for cell in result.cells) == 1


def test_sparse_base_cells_are_additive_and_all_kinds_retained() -> None:
    facts = (
        fact("one"),
        fact("two"),
        fact("return", transaction_type="退货"),
        fact("preauth", transaction_type="预授权"),
        fact("unknown", transaction_type="other"),
    )
    result = aggregate_dws(dwd(facts), request())
    assert len(result.cells) == 4
    assert sum(cell.success_count + cell.failed_count for cell in result.cells) == 5
    assert evaluate_metric("consumption.terminal_count", result.cells).value == 2
    assert len({cell_identity(c.dimensions) for c in result.cells}) == 4


def test_masked_group_distinct_is_union_not_sum() -> None:
    first = fact("one")
    second = fact("two", business_date=date(2020, 1, 2))
    result = aggregate_dws(dwd((first, second)), request())
    assert len(result.card_groups) == 2
    observed = evaluate_card_groups(result.card_groups)
    assert observed.value == 1
    assert observed.state is CapabilityState.DEGRADED
    assert "OBSERVATION_INCOMPLETE" in observed.reason_codes
    assert "12**34" not in repr(result)


def test_missing_masked_group_and_response_description_keep_unknown_evidence() -> None:
    first = fact("one")
    first = replace(
        first, record=replace(first.record, masked_card_group="", payment_response_description="")
    )
    result = aggregate_dws(dwd((first,)), request())
    metrics = {m.metric_id: m for m in result.totals}
    assert result.cells[0].dimensions.response_code == "unknown"
    assert result.card_groups[0].masked_card_group == "unknown"
    assert metrics["response.description_coverage"].value == Decimal("0")
    assert metrics["card_group.observed_count"].state is CapabilityState.DEGRADED


def test_money_totals_are_per_currency_and_empty_scope_does_not_invent_currency() -> None:
    result = aggregate_dws(dwd((fact(), fact("usd", currency="USD"))), request())
    money = {
        m.currency: m.value for m in result.totals if m.metric_id == "consumption.attempt_amount"
    }
    assert money == {"PHP": Decimal("0.10"), "USD": Decimal("0.10")}
    zero = aggregate_dws(dwd(()), request(currencies=("PHP",)))
    assert next(
        m for m in zero.totals if m.metric_id == "consumption.attempt_amount"
    ).value == Decimal("0.00")
    absent = aggregate_dws(dwd(()), request())
    assert (
        next(m for m in absent.totals if m.metric_id == "consumption.attempt_amount").value is None
    )


def test_current_totals_exclude_comparison_window_but_cells_retain_it() -> None:
    current = request()
    current = replace(current, comparison_window=DateWindow(date(2019, 12, 31), date(2019, 12, 31)))
    result = aggregate_dws(
        dwd((fact(), fact("previous", business_date=date(2019, 12, 31)))), current
    )
    assert len(result.cells) == 2
    assert next(m for m in result.totals if m.metric_id == "consumption.terminal_count").value == 1


def test_dws_digest_is_deterministic_and_binds_values() -> None:
    one, two = fact(), fact("other", merchant_id="m2")
    first = aggregate_dws(dwd((one, two)), request())
    assert first == aggregate_dws(dwd((two, one)), request())
    changed = replace(two, record=replace(two.record, amount=Decimal("0.11")))
    assert first.dws_sha256 != aggregate_dws(dwd((one, changed)), request()).dws_sha256
    with pytest.raises(SnapshotContractError, match="DIGEST_MISMATCH"):
        aggregate_dws(replace(dwd((one,)), facts_sha256="0" * 64), request())


def test_kind_dimension_disagreement_is_rejected() -> None:
    invalid = replace(fact(), kind=TransactionKind.UNKNOWN)
    with pytest.raises(SnapshotContractError, match="INVALID_CONTRACT"):
        aggregate_dws(dwd((invalid,)), request())


def test_unknown_and_case_sensitive_merchant_ids_remain_separate() -> None:
    result = aggregate_dws(
        dwd(
            (
                fact("unknown", merchant_id="unknown"),
                fact("lower", merchant_id="mid"),
                fact("upper", merchant_id="MID"),
            )
        ),
        request(),
    )
    assert {cell.dimensions.merchant_id for cell in result.cells} == {"unknown", "mid", "MID"}
    assert sum(cell.success_count for cell in result.cells) == 3


def test_source_hour_is_grain_only_and_no_confirmed_time_is_invented() -> None:
    result = aggregate_dws(dwd((fact(), fact("hour", source_hour=23))), request())
    assert {cell.dimensions.source_hour for cell in result.cells} == {0, 23}
    assert len(result.cells) == 2


def test_dws_overflow_stops_instead_of_rounding_large_cells() -> None:
    one, two = fact(), fact("other")
    one = replace(one, record=replace(one.record, amount=Decimal("9" * 63 + ".99")))
    two = replace(two, record=replace(two.record, amount=Decimal("0.01")))
    with pytest.raises(SnapshotContractError, match="INVALID_MONEY"):
        aggregate_dws(dwd((one, two)), request())


def test_failed_attempt_amount_is_not_success_amount_or_revenue() -> None:
    successful, failed = fact(), fact("failed")
    failed = replace(
        failed,
        record=replace(
            failed.record, amount=Decimal("0.20"), status=type(failed.record.status)("失败")
        ),
    )
    result = aggregate_dws(dwd((successful, failed)), request())
    assert len(result.cells) == 1
    assert (result.cells[0].success_count, result.cells[0].failed_count) == (1, 1)
    totals = {metric.metric_id: metric for metric in result.totals}
    assert totals["consumption.terminal_success_rate"].value == Decimal("0.5")
    assert totals["consumption.attempt_amount"].value == Decimal("0.30")
    assert totals["consumption.success_amount"].value == Decimal("0.10")


def test_duplicate_versions_rejected_before_aggregation() -> None:
    one = fact()
    with pytest.raises(SnapshotContractError, match="CONFLICTING_VERSION"):
        dwd((one, one))
    different = fact("different")
    different = replace(
        different,
        record=replace(different.record, candidate_key_digest=one.record.candidate_key_digest),
    )
    with pytest.raises(SnapshotContractError, match="CONFLICTING_VERSION"):
        dwd((one, different))
