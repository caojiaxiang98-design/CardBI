"""RAW occurrences and immutable memberships must not become transaction KPIs."""

from dataclasses import replace
from decimal import Decimal

from cardbi.metrics.calculations import evaluate_input_quality
from cardbi.warehouse.dws import aggregate_dws
from tests.unit.warehouse.test_dws import dwd, fact, request, synthetic_bundle


def test_raw_membership_unique_fact_and_dws_reconcile_separately() -> None:
    bundle = synthetic_bundle()
    first = fact("one")
    extra = replace(
        first.lineage[0],
        input_version_id=bundle.manifest.inputs[1].input_version_id,
        batch_id=2,
        run_id=bundle.manifest.inputs[1].run_id,
        raw_sha256=bundle.manifest.inputs[1].raw_sha256,
    )
    # Independently construct one fact with the two exact selected memberships.
    first = replace(
        first,
        lineage=tuple(
            sorted(
                (first.lineage[0], extra),
                key=lambda item: (item.input_version_id, item.row_version_id),
            )
        ),
    )
    second = fact("two", merchant_id="m2")
    second = replace(second, record=replace(second.record, amount=Decimal("0.20")))
    fixed = dwd((first, second))
    result = aggregate_dws(fixed, request())
    quality = {m.metric_id: m for m in evaluate_input_quality(bundle)}
    assert quality["source.raw_count"].value == 7
    assert quality["source.accepted_count"].value == 3
    assert fixed.member_count == 3
    assert fixed.unique_fact_count == 2
    assert {(row.selection.input_version_id, row.record.row_version_id) for row in bundle.rows} == {
        (member.input_version_id, member.row_version_id)
        for item in fixed.facts
        for member in item.lineage
    }
    assert sum(c.success_count + c.failed_count for c in result.cells) == 2
    totals = {m.metric_id: m for m in result.totals}
    assert totals["consumption.terminal_count"].value == 2
    assert totals["consumption.success_amount"].value == Decimal("0.30")
    assert totals["source.raw_count"].value is None
