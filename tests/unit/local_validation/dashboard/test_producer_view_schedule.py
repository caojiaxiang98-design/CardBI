"""Genuine small old-path oracle; cells exist only in this test-side port."""

from dataclasses import replace
from decimal import Decimal

import pytest

from cardbi.contracts.report_input import SnapshotContractError, SafeCode
from cardbi.local_validation.dashboard import presentation as p, query_core as q
from cardbi.local_validation.dashboard import producer_view_schedule as v
from cardbi.local_validation.dashboard import table_projection as t
from cardbi.local_validation.dashboard.contracts import DashboardQuery, DashboardSelection
from cardbi.local_validation.dashboard.producer_outcomes import (
    StepOutcome,
    StructuralOutcome,
    StructuralFailure,
    Primitive,
)
from cardbi.local_validation.dashboard.producer_schedule import Operation
from cardbi.local_validation.dashboard.serialization import to_json
from tests.helpers import producer_trace as oracle
from tests.unit.local_validation.dashboard.test_query import make_dataset


def inputs(dataset, query):
    ctx = q.prepare_query(dataset, query)
    current = q.window_cells(ctx.matched, query.selection.scope.window)
    categories = []
    for name, fields in t.GROUP_FIELDS.items():
        cells = (
            tuple(c for c in current if c.failed_count) if name == "raw-failure-code" else current
        )
        keys = sorted(
            {
                tuple(str(getattr(c.dimensions, f)) for f in fields)
                for c in cells
                if c.dimensions.transaction_type == "消费"
            }
        )
        categories.append(v.CategoryDomain(name, tuple(keys)))
    categories.append(
        v.CategoryDomain(
            "currency-amount-buckets",
            tuple(
                sorted(
                    {
                        (c.dimensions.currency, c.bucket_label)
                        for c in current
                        if c.dimensions.transaction_type == "消费"
                        and c.bucket_label != "unavailable"
                    }
                )
            ),
        )
    )
    metadata = v.ViewMetadata(
        ctx.currencies,
        ctx.coverage,
        dataset.manifest.cutoff_utc,
        dataset.manifest.dependencies,
        dataset.bucket_definitions,
        dataset.dataset_sha256,
    )
    return ctx, metadata, tuple(categories)


def run(dataset, query, instructions):
    ctx, metadata, categories = inputs(dataset, query)
    program = v.compile_view_schedule(query, metadata, categories)

    def cells(pop):
        selected = q.window_cells(ctx.matched, pop.window)
        return tuple(
            c
            for c in selected
            if (not pop.consumption_only or c.dimensions.transaction_type == "消费")
            and (not pop.failed_only or c.failed_count)
            and all(str(getattr(c.dimensions, f)) == key for f, key in pop.keys)
            and (pop.bucket is None or c.bucket_label == pop.bucket)
        )

    try:
        request = next(program)
        while True:
            instructions.append(request)
            packets = ()
            if request.step.operation is Operation.STRUCTURAL:
                ctx.metrics.merged(cells(request.population))
                verdict = StructuralOutcome(request.step, ())
            else:
                verdict = StepOutcome(request.step)
                if request.step.operation in (Operation.METRIC, Operation.RANK_SCORE):
                    packets = ctx.metrics.requested(cells(request.population), request.requests)
                elif request.step.operation is Operation.SHARE:
                    packets = (ctx.metrics.share(cells(request.population), cells(request.base)),)
            request = program.send(v.ViewReply(verdict, packets))
    except StopIteration as done:
        return done.value


def logical_trace(result):
    # Actual DTO invocations, formatting and requested engine calls, interleaved.
    # merged/primitive counts differ: symbolic predicates deliberately do not
    # assert source membership/grain equivalence (a future trusted port duty).
    return [
        (
            {k: e[k] for k in ("name", "identity", "labels")}
            if e["kind"] == "dto"
            else {k: e[k] for k in ("identity", "currency")}
            if e["kind"] == "point"
            else {
                "requests": e["requests"],
                **({"population": e["population"]} if e["kind"] == "requested" else {}),
            }
        )
        for e in result.events
        if e["phase"] == "enter" and e["kind"] in ("dto", "point", "engine", "requested")
    ]


@pytest.mark.parametrize(
    "kind",
    [
        "base",
        "comparison",
        "rank",
        "empty",
        "incomplete",
        "loser",
        "comparison-incomplete",
        "daily",
        "failures",
        "bucket-limit",
    ],
)
def test_full_view_bytes_and_interleaved_real_barriers(kind):
    if kind == "base":
        data = make_dataset(buckets=True)
    elif kind == "comparison":
        data = oracle.dataset([dict(day=17), dict(day=15)], comparison=True)
    elif kind == "rank":
        data = oracle.dataset(
            [dict(card_type=b, merchant_id="same") for b in "ABB BCCC" if b != " "]
        )
    elif kind == "empty":
        data = oracle.dataset([])
    elif kind == "incomplete":
        data = oracle.dataset([dict()], early_days=(17,))
    elif kind == "comparison-incomplete":
        data = oracle.dataset([dict(day=17), dict(day=15)], comparison=True, early_days=(15,))
    elif kind == "daily":
        data = make_dataset(days=(17, 18))
    elif kind == "failures":
        data = make_dataset(extra=12, extra_failures=True)
    elif kind == "bucket-limit":
        data = make_dataset(buckets=True, bucket_edges=tuple(Decimal(i) for i in range(101)))
    else:
        data = oracle.dataset(
            [dict(merchant_id=f"good-{i}") for i in range(10) for _ in range(2)]
            + [dict(merchant_id="bad\nloser")]
        )
    query = DashboardQuery(data.snapshot_id, DashboardSelection(data.scope))
    old = oracle.trace(lambda: p.project_dashboard(data, query))
    instructions = []
    new = oracle.trace(lambda: run(data, query, instructions))
    assert new.error == old.error is None
    assert to_json(new.value) == to_json(old.value)
    assert logical_trace(new) == logical_trace(old)
    assert instructions[-1].step.operation is Operation.VIEW


def test_label_barrier_precedes_later_comparison_money():
    data = oracle.dataset(
        [
            dict(card_type="bad\nlabel"),
            dict(day=15, merchant_id="a", amount=oracle.MAX_MONEY),
            dict(day=15, merchant_id="b", amount=oracle.MAX_MONEY),
        ],
        comparison=True,
    )
    query = DashboardQuery(data.snapshot_id, DashboardSelection(data.scope))
    old = oracle.trace(lambda: p.project_dashboard(data, query))
    instructions = []
    new = oracle.trace(lambda: run(data, query, instructions))
    assert new.error == old.error == "INVALID_CONTRACT"
    assert instructions[-1].step.operation is Operation.TABLE_ROW
    assert logical_trace(new) == logical_trace(old)


@pytest.mark.parametrize("count", [29, 30])
def test_currency_width_and_historical_currency_first(count):
    currencies = tuple(f"X{a}{b}" for a in "AB" for b in "ABCDEFGHIJKLMNOPQRSTUVWXYZ")[:count]
    data = oracle.dataset(
        [dict(currency=c, day=day) for c in currencies for day in (15, 17)], comparison=True
    )
    query = DashboardQuery(data.snapshot_id, DashboardSelection(data.scope))
    old = oracle.trace(lambda: p.project_dashboard(data, query))
    instructions = []
    new = oracle.trace(lambda: run(data, query, instructions))
    assert old.error == new.error is None
    assert to_json(new.value) == to_json(old.value)
    assert logical_trace(new) == logical_trace(old)
    rows = [r for r in instructions if r.step.operation is Operation.METRIC and r.identity == "row"]
    assert len(rows[0].requests) == (63 if count == 29 else 5)


def test_bucket_subsets_and_definition_order():
    from cardbi.contracts.report_metrics import BucketDefinition

    definition = BucketDefinition("PHP", "test-v1", (Decimal("0.00"), Decimal("2.00")), "b" * 64)
    data = oracle.dataset(
        [
            dict(amount=Decimal("1.00"), merchant_id="same"),
            dict(amount=Decimal("3.00"), merchant_id="same"),
        ],
        buckets=(definition,),
    )
    query = DashboardQuery(data.snapshot_id, DashboardSelection(data.scope))
    old = oracle.trace(lambda: p.project_dashboard(data, query))
    new = oracle.trace(lambda: run(data, query, []))
    assert old.error == new.error is None
    assert to_json(new.value) == to_json(old.value)
    assert logical_trace(new) == logical_trace(old)


def test_reply_binding_is_protocol_failure():
    from cardbi.local_validation.dashboard.producer_schedule import ProducerProtocolError

    data = make_dataset()
    query = DashboardQuery(data.snapshot_id, DashboardSelection(data.scope))
    _, metadata, categories = inputs(data, query)
    program = v.compile_view_schedule(query, metadata, categories)
    request = next(program)
    wrong = replace(request.step, request_digest="f" * 64)
    with pytest.raises(ProducerProtocolError):
        program.send(v.ViewReply(StepOutcome(wrong)))


@pytest.mark.parametrize(
    "kind",
    ["prelude", "prelude-loser", "comparison-money", "nonconsumption", "nonconsumption-split"],
)
def test_real_old_first_failure_and_nonconsumption(kind):
    from cardbi.contracts.report_metrics import BucketDefinition

    definition = BucketDefinition("PHP", "test-v1", (Decimal("0.00"), oracle.MAX_MONEY), "b" * 64)
    if kind in ("prelude", "prelude-loser"):
        losing = kind == "prelude-loser"
        merchant = "zz-loser" if losing else "same"
        rows = (
            [dict(merchant_id=f"good-{i}") for i in range(10) for _ in range(3)] if losing else []
        )
        rows += [
            dict(merchant_id=merchant, amount=oracle.MAX_MONEY),
            dict(merchant_id=merchant, amount=Decimal("1.00")),
        ]
        data = oracle.dataset(
            rows,
            buckets=(definition,),
            early_days=(17,),
        )
    elif kind == "comparison-money":
        data = oracle.dataset(
            [
                dict(),
                dict(day=15, merchant_id="a", amount=oracle.MAX_MONEY),
                dict(day=15, merchant_id="b", amount=oracle.MAX_MONEY),
            ],
            comparison=True,
        )
    elif kind == "nonconsumption":
        data = oracle.dataset(
            [
                dict(transaction_type="退货", merchant_id=m, amount=oracle.MAX_MONEY)
                for m in ("a", "b")
            ]
        )
    else:
        data = oracle.dataset(
            [
                dict(transaction_type="退货", merchant_id="same", amount=amount)
                for amount in (oracle.MAX_MONEY, Decimal("1.00"))
            ],
            buckets=(definition,),
        )
    query = DashboardQuery(data.snapshot_id, DashboardSelection(data.scope))
    old = oracle.trace(lambda: p.project_dashboard(data, query))
    instructions = []
    new = oracle.trace(lambda: run(data, query, instructions))
    assert new.error == old.error == (None if kind == "nonconsumption" else "INVALID_MONEY")
    if kind == "nonconsumption":
        assert to_json(old.value) == to_json(new.value)
    elif kind in ("prelude", "prelude-loser"):
        assert not any(r.identity == "chartDay" for r in instructions)
        assert instructions[-1].step.operation is Operation.STRUCTURAL
        if kind == "prelude-loser":
            assert ("merchant_id", "zz-loser") in instructions[-1].population.keys


@pytest.mark.parametrize("mode", ["same_money", "same_count", "across_grains"])
def test_real_grain_primitive_witness_replayed_at_structural_instruction(mode):
    # Actual individually validated cells provide an offline witness oracle;
    # none are passed into the compiler, including for these negative fragments.
    data = make_dataset()
    query = DashboardQuery(data.snapshot_id, DashboardSelection(data.scope))
    _, metadata, categories = inputs(data, query)
    program = v.compile_view_schedule(query, metadata, categories)
    prepare = next(program)
    structural = program.send(v.ViewReply(StepOutcome(prepare.step)))
    assert structural.step.operation is Operation.STRUCTURAL
    cells, code = oracle.failure_cells(mode)
    old = oracle.trace(lambda: q._QueryMetrics(cells).values(cells, ("PHP",)))
    primitive = [e for e in old.events if e["kind"] == "primitive" and e["phase"] == "enter"][-1]
    witness = StructuralFailure(min(primitive["population"]), Primitive[primitive["name"].upper()])
    with pytest.raises(SnapshotContractError) as caught:
        program.send(v.ViewReply(StructuralOutcome(structural.step, (witness,))))
    assert str(caught.value.code) == old.error == code


@pytest.mark.parametrize("bad", ["missing", "duplicate", "foreign", "mutable", "callback"])
def test_closed_category_protocol_rejects_bad_envelopes(bad):
    from cardbi.local_validation.dashboard.producer_schedule import ProducerProtocolError

    data = make_dataset()
    query = DashboardQuery(data.snapshot_id, DashboardSelection(data.scope))
    _, metadata, categories = inputs(data, query)
    supplied = {
        "missing": categories[:-1],
        "duplicate": categories + categories[:1],
        "foreign": categories + (v.CategoryDomain("foreign", ()),),
        "mutable": list(categories),
        "callback": (lambda: categories,),
    }[bad]
    with pytest.raises(ProducerProtocolError):
        next(v.compile_view_schedule(query, metadata, supplied))


def test_supplied_business_failure_stops_before_later_rank_expansion():
    data = make_dataset()
    query = DashboardQuery(data.snapshot_id, DashboardSelection(data.scope))
    _, metadata, categories = inputs(data, query)
    program = v.compile_view_schedule(query, metadata, categories)
    prepare = next(program)
    with pytest.raises(SnapshotContractError) as caught:
        program.send(v.ViewReply(StepOutcome(prepare.step, SafeCode.UNKNOWN_DIMENSION)))
    assert caught.value.code == SafeCode.UNKNOWN_DIMENSION


def test_prepare_binds_explicit_context_and_rejects_other_query_reply():
    from cardbi.local_validation.dashboard.producer_schedule import ProducerProtocolError

    data = make_dataset()
    query = DashboardQuery(data.snapshot_id, DashboardSelection(data.scope))
    _, metadata, categories = inputs(data, query)
    other = replace(query, selection=replace(query.selection, currencies=("PHP",)))
    left = v.compile_view_schedule(query, metadata, categories)
    right = v.compile_view_schedule(other, metadata, categories)
    one, two = next(left), next(right)
    assert one.context_json != two.context_json
    with pytest.raises(ProducerProtocolError):
        left.send(v.ViewReply(StepOutcome(two.step)))


def test_malformed_failure_reply_cannot_hide_extra_packet():
    from cardbi.local_validation.dashboard.producer_schedule import ProducerProtocolError

    data = make_dataset()
    query = DashboardQuery(data.snapshot_id, DashboardSelection(data.scope))
    ctx, metadata, categories = inputs(data, query)
    packet = ctx.metrics.metric(ctx.matched, p.COUNT)
    program = v.compile_view_schedule(query, metadata, categories)
    request = next(program)
    with pytest.raises(ProducerProtocolError):
        program.send(v.ViewReply(StepOutcome(request.step, SafeCode.INVALID_MONEY), (packet,)))


def test_return_only_bucket_keeps_raw_chart_spine_and_eligible_zero():
    from cardbi.contracts.report_metrics import BucketDefinition

    definition = BucketDefinition(
        "PHP", "test-v1", (Decimal("0.00"), Decimal("2.00"), Decimal("10.00")), "b" * 64
    )
    data = oracle.dataset(
        [
            dict(amount=Decimal("1.00")),
            dict(amount=Decimal("3.00")),
            dict(amount=Decimal("11.00"), transaction_type="退货"),
        ],
        buckets=(definition,),
    )
    query = DashboardQuery(data.snapshot_id, DashboardSelection(data.scope))
    old = oracle.trace(lambda: p.project_dashboard(data, query))
    instructions = []
    new = oracle.trace(lambda: run(data, query, instructions))
    assert old.error == new.error is None
    assert to_json(new.value) == to_json(old.value)
    assert logical_trace(new) == logical_trace(old)
    buckets = [r for r in instructions if r.identity == "chartAmtBucket" and r.requests]
    assert len(buckets) == 3 and not buckets[-1].population.consumption_only
    assert len([r for r in instructions if r.identity == "chartHour" and r.requests]) == 24
    assert (
        next(c for c in new.value.charts if c.chart_id == "chartAmtBucket").series[0].points[-1]
        == "0"
    )


def test_numeric_source_hour_order_is_not_lexical():
    from datetime import UTC, datetime

    data = make_dataset(
        record_changes={
            i: {
                "transaction_time_source_text": f"2026/10/17 {hour:02}:00",
                "transaction_time_utc": datetime(2026, 10, 17, hour, tzinfo=UTC),
            }
            for i, hour in enumerate((2, 10, 2, 10))
        }
    )
    query = DashboardQuery(data.snapshot_id, DashboardSelection(data.scope))
    old = oracle.trace(lambda: p.project_dashboard(data, query))
    instructions = []
    new = oracle.trace(lambda: run(data, query, instructions))
    assert old.error == new.error is None
    assert to_json(new.value) == to_json(old.value)
    assert logical_trace(new) == logical_trace(old)
    table = next(table for table in new.value.tables if table.module_id == "source-hour")
    assert [r.labels for r in table.rows] == [("2",), ("10",), ("12",)]


def test_prepare_outside_held_scope_preserves_real_unauthorized_and_stops():
    """VIEW-01: exact independent-review reproduction, without a serving port."""
    from datetime import date
    from inspect import GEN_CLOSED, getgeneratorstate

    from cardbi.contracts.report_input import DateWindow

    data = oracle.dataset([dict()])
    data.revalidate()
    valid = DashboardQuery(data.snapshot_id, DashboardSelection(data.scope))
    _, metadata, categories = inputs(data, valid)
    assert data.scope.window == DateWindow(date(2026, 10, 17), date(2026, 10, 17))
    outside = replace(data.scope, window=DateWindow(date(2026, 10, 18), date(2026, 10, 18)))
    query = replace(valid, selection=DashboardSelection(outside))
    assert query.snapshot_id == data.snapshot_id
    assert query.selection.scope.institution_ids == data.scope.institution_ids
    old = oracle.trace(lambda: p.project_dashboard(data, query))
    assert old.error == "UNAUTHORIZED" and old.value is None
    assert [(e["kind"], e["phase"]) for e in old.events] == [
        ("prepare", "enter"),
        ("prepare", "error"),
    ]

    program = v.compile_view_schedule(query, metadata, categories)
    prepare = next(program)
    assert prepare.step.operation is Operation.PREPARE and prepare.step.ordinal == 0
    emitted = [prepare]

    def resume():
        # No cells/auth flag are supplied to the compiler. The real old failure
        # is explicitly carried at the declared PREPARE boundary.
        emitted.append(program.send(v.ViewReply(StepOutcome(prepare.step, SafeCode(old.error)))))

    new = oracle.trace(resume)
    # trace catches SnapshotContractError only; ProducerProtocolError propagates.
    assert new.error == old.error == "UNAUTHORIZED" and new.value is None
    assert new.events == ()  # no metrics, merges, ranking, formatting or DTO work
    assert emitted == [prepare]
    assert getgeneratorstate(program) == GEN_CLOSED
    with pytest.raises(StopIteration):
        next(program)
