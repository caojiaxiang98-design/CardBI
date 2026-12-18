"""S2A old-path characterization only; no schedule/compiler/SQL/authority."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from hashlib import sha256
import importlib
import importlib.util
from functools import wraps
from unittest.mock import patch

import pytest

from cardbi.contracts.report_input import DateWindow, _canonical
from cardbi.local_validation.dashboard.contracts import DashboardQuery, DashboardSelection
from cardbi.local_validation.dashboard.query_core import COUNT_IDS
from cardbi.local_validation.dashboard.serialization import to_json
from cardbi.reporting.view_models import CHAPTER_LAYOUT
from tests.helpers.local_validation import principal
from tests.unit.local_validation.dashboard.test_query import make_dataset
from tests.unit.local_validation.dashboard.test_query_service import Reader


def oracle():
    assert importlib.util.find_spec("tests.helpers.producer_trace") is not None, (
        "S2A real old-path trace helper missing"
    )
    return importlib.import_module("tests.helpers.producer_trace")


def query(dataset):
    return DashboardQuery(dataset.snapshot_id, DashboardSelection(dataset.scope))


def events(result, kind):
    return [e for e in result.events if e["kind"] == kind and e["phase"] == "enter"]


def test_full_genuine_view_trace_preserves_bytes_and_all_barriers():
    o = oracle()
    from cardbi.local_validation.dashboard import presentation as p, query_core as q

    dataset = make_dataset(buckets=True)
    expected = to_json(p.project_dashboard(dataset, query(dataset)))
    assert (
        sha256(expected).hexdigest()
        == "ce83c47b5e11d2cb11837378f9fde91d45eb932a8f2752102dbf409ca02a738a"
    )
    original = q._merge_grain
    result = o.trace(lambda: p.project_dashboard(dataset, query(dataset)))
    assert result.error is None and to_json(result.value) == expected
    assert q._merge_grain is original
    # Pinned from the actual old path, not a proposed compiler/model. A source
    # order change requires an explicit reviewed oracle update, never auto-reseal.
    assert len(result.events) == 1284
    assert (
        sha256(_canonical(result.events)).hexdigest()
        == "1ec7f4ad02630cd2b6c2b05e4b45c2031ef9a629ca021f0d38fb0a13c95787bd"
    )
    assert events(result, "requested")[0]["requests"] == tuple((n, None) for n in COUNT_IDS) + (
        ("consumption.attempt_amount", "PHP"),
        ("consumption.success_amount", "PHP"),
    )
    barriers = events(result, "dto")
    assert [e["identity"] for e in barriers if e["name"] == "ModuleView"] == [
        n for _, _, ns in CHAPTER_LAYOUT for n in ns
    ]
    assert [e["identity"] for e in barriers if e["name"] == "ChartModel"] == list(p.CHART_IDS)
    assert barriers[-1]["name"] == "DashboardView"
    for index, event in enumerate(barriers):
        if event["name"] == "DimensionRow":
            assert barriers[index + 1]["name"] == "DashboardTableRow"
    kinds = [(e["kind"], e.get("name")) for e in result.events if e["phase"] == "enter"]
    assert kinds.index(("dto", "Conclusion")) < kinds.index(("charts", None))


def test_eager_merchant_bin_prelude_precedes_day_and_hist_currency_period_order():
    o = oracle()
    from cardbi.local_validation.dashboard import presentation as p, query_core as q

    dataset = make_dataset(
        days=(15, 16, 17, 18),
        comparison=DateWindow(date(2026, 10, 15), date(2026, 10, 16)),
        buckets=True,
        original_currencies=True,
    )
    result = o.trace(lambda: p._charts(q.prepare_query(dataset, query(dataset))))
    assert result.error is None
    ranked = events(result, "group")
    assert [(e["fields"], e["rank"]) for e in ranked[:3]] == [
        (("card_type",), None),
        (("institution_id", "merchant_id"), p.COUNT),
        (("bin6",), p.COUNT),
    ]
    first_day = next(
        i
        for i, e in enumerate(result.events)
        if e["kind"] == "group_chart" and e["phase"] == "enter"
    )
    assert all(result.events.index(e) < first_day for e in ranked[:3])
    hist = [e for e in events(result, "metric") if e["chart"] == "chartHistAmt"]
    assert [(e["currency"], bool(e["population"])) for e in hist] == [
        ("HKD", False),
        ("HKD", True),
        ("USD", False),
        ("USD", True),
    ]


def test_rank_scores_raw_order_but_rows_final_rank_and_ties():
    o = oracle()
    from cardbi.local_validation.dashboard import presentation as p

    dataset = o.dataset(
        [dict(card_type=brand, merchant_id="same") for brand in ("A", "B", "B", "B", "C", "C", "C")]
    )
    result = o.trace(lambda: p.project_dashboard(dataset, query(dataset)))
    assert result.error is None
    group = next(
        e
        for e in events(result, "group")
        if e["fields"] == ("card_type",) and e["rank"] is not None
    )
    assert group["raw"] == (("A",), ("B",), ("C",))
    finish = next(
        e
        for e in result.events
        if e["kind"] == "group" and e["phase"] == "exit" and e["call"] == group["call"]
    )
    assert finish["order"] == (("B",), ("C",), ("A",))
    by_id = {c.cell_id: c.dimensions.card_type for c in dataset.cells}
    between = result.events[result.events.index(group) + 1 : result.events.index(finish)]
    scores = [e for e in between if e["kind"] == "metric" and e["phase"] == "enter"]
    assert [by_id[e["population"][0]] for e in scores] == ["A", "B", "C"]
    rows = [
        e["labels"]
        for e in events(result, "dto")
        if e["name"] == "DashboardTableRow" and e["labels"] in [("A",), ("B",), ("C",)]
    ]
    assert rows[:3] == [("B",), ("C",), ("A",)]


@pytest.mark.parametrize("mode", ["same_money", "same_count", "across_grains"])
def test_merge_first_fault_is_actual_grain_then_primitive(mode):
    o = oracle()
    from cardbi.local_validation.dashboard.query_core import _QueryMetrics

    cells, code = o.failure_cells(mode)
    result = o.trace(lambda: _QueryMetrics(cells).values(cells, ("PHP",)))
    assert result.error == code
    primitive = events(result, "primitive")
    assert primitive[0]["name"] == "attempt_amount"
    if mode == "same_money":
        assert len(primitive) == 1
    else:
        assert [e["name"] for e in primitive[:3]] == [
            "attempt_amount",
            "success_amount",
            "success_count",
        ]
        assert len(events(result, "merge")) == 1


def test_memo_reuses_exact_success_but_bucket_subset_is_distinct():
    o = oracle()
    from cardbi.local_validation.dashboard.query_core import _QueryMetrics

    from cardbi.contracts.report_metrics import BucketDefinition

    definition = BucketDefinition("PHP", "s2a-v1", (Decimal("0.00"), Decimal("2.00")), "b" * 64)
    cells = o.dataset(
        [
            dict(merchant_id="same", amount=Decimal("1.00")),
            dict(merchant_id="same", amount=Decimal("3.00")),
        ],
        buckets=(definition,),
    ).cells

    def work():
        metrics = _QueryMetrics(cells)
        first = metrics.metric(cells, "consumption.terminal_count")
        assert metrics.metric(cells, "consumption.terminal_count") is first
        return metrics.metric(cells[:1], "consumption.terminal_count")

    result = o.trace(work)
    assert result.error is None
    assert len(events(result, "engine")) == 2 and len(events(result, "merge")) == 2
    assert result.value.value == 1


def test_earlier_selected_label_barrier_beats_later_comparison_money():
    o = oracle()
    from cardbi.local_validation.dashboard import presentation as p

    rows = [
        dict(day=17, card_type="bad\nlabel"),
        dict(day=15, merchant_id="old-a", amount=o.MAX_MONEY),
        dict(day=15, merchant_id="old-b", amount=o.MAX_MONEY),
    ]
    dataset = o.dataset(rows, comparison=True)
    result = o.trace(lambda: p.project_dashboard(dataset, query(dataset)))
    assert result.error == "INVALID_CONTRACT"
    assert any(
        e["labels"] == ("bad\nlabel", "pay")
        for e in events(result, "dto")
        if e["name"] == "DashboardTableRow"
    )
    assert not any(
        e["population"]
        and all(
            c in {x.cell_id for x in dataset.cells if x.dimensions.business_date.day == 15}
            for c in e["population"]
        )
        for e in events(result, "values")
    )
    good = o.dataset(
        [dict(r, card_type="good") if r.get("day") == 17 else r for r in rows], comparison=True
    )
    assert o.trace(lambda: p.project_dashboard(good, query(good))).error == "INVALID_MONEY"


def test_losing_merchant_label_is_ranked_but_never_validated_as_display_row():
    o = oracle()
    from cardbi.local_validation.dashboard import presentation as p

    rows = [dict(merchant_id=f"good-{i:02}") for i in range(10) for _ in range(2)] + [
        dict(merchant_id="bad\nloser")
    ]
    dataset = o.dataset(rows)
    result = o.trace(lambda: p.project_dashboard(dataset, query(dataset)))
    assert result.error is None
    assert any(
        ("100570000001", "bad\nloser") in e["raw"]
        for e in events(result, "group")
        if e["fields"] == ("institution_id", "merchant_id")
    )
    assert not any("bad\nloser" in e.get("labels", ()) for e in events(result, "dto"))


@pytest.mark.parametrize("kind", ["single", "batch"])
def test_options_real_service_has_zero_metric_merge_arithmetic(kind):
    o = oracle()
    from cardbi.local_validation.dashboard.query import DashboardQueryService

    dataset = make_dataset(buckets=True)
    reads = DashboardQueryService(Reader(dataset), cursor_key=b"synthetic-trace-oracle-32-bytes!!")
    result = o.trace(
        lambda: (
            reads.options_batch(query(dataset), principal())
            if kind == "batch"
            else reads.options(query(dataset), "card_types", None, principal())
        )
    )
    assert result.error is None
    assert not any(
        e["kind"] in {"values", "requested", "metric", "merge", "primitive", "engine", "share"}
        for e in result.events
    )
    assert len(events(result, "prepare")) == 1
    from cardbi.local_validation.dashboard.query_contracts import DIMENSIONS

    assert [e["dimension"] for e in events(result, "option_page")] == (
        list(DIMENSIONS) if kind == "batch" else ["card_types"]
    )


@pytest.mark.parametrize("first,code", [("count", "INVALID_COUNT"), ("money", "INVALID_MONEY")])
def test_requested_metric_first_fault_not_global_error_priority(first, code):
    o = oracle()
    from cardbi.local_validation.dashboard.query_core import _QueryMetrics

    cells = o.split_cells()
    second = o.split_cells(replace(cells[0].dimensions, merchant_id="second-grain"))[0]
    cells = (
        replace(
            cells[0],
            success_count=o.MAX_COUNT,
            attempt_amount=o.MAX_MONEY,
            success_amount=o.MAX_MONEY,
        ),
        replace(second, attempt_amount=o.MAX_MONEY, success_amount=o.MAX_MONEY),
    )
    requests = (("consumption.terminal_count", None), ("consumption.attempt_amount", "PHP"))
    if first == "money":
        requests = tuple(reversed(requests))
    result = o.trace(lambda: _QueryMetrics(cells).requested(cells, requests))
    assert result.error == code
    assert events(result, "metric_gate")[0]["identity"] == requests[0][0]


def test_different_grain_nonconsumption_wide_money_is_zero_but_same_grain_split_fails():
    o = oracle()
    from cardbi.local_validation.dashboard import query_core as q

    base = o.split_cells()
    dims = replace(base[0].dimensions, transaction_type="退货")
    first = o.split_cells(dims)[0]
    second = o.split_cells(replace(dims, merchant_id="other"))[0]
    cells = tuple(
        replace(c, attempt_amount=o.MAX_MONEY, success_amount=o.MAX_MONEY) for c in (first, second)
    )
    result = o.trace(lambda: q._QueryMetrics(cells).values(cells, ("PHP",)))
    assert result.error is None and all(
        m.value == 0
        for m in result.value
        if m.metric_id not in ("consumption.terminal_success_rate", "consumption.failed_rate")
    )
    split = tuple(
        replace(c, attempt_amount=o.MAX_MONEY, success_amount=o.MAX_MONEY)
        for c in o.split_cells(dims)
    )
    assert (
        o.trace(lambda: q._QueryMetrics(split).metric(split, "consumption.terminal_count")).error
        == "INVALID_MONEY"
    )


def test_eager_rank_failure_precedes_day_even_when_current_coverage_is_incomplete():
    o = oracle()
    from cardbi.contracts.report_metrics import BucketDefinition
    from cardbi.local_validation.dashboard import presentation as p

    definition = BucketDefinition("PHP", "s2a-v1", (Decimal("0.00"), o.MAX_MONEY), "b" * 64)
    # Actual two source records -> distinct approved buckets of ONE exact grain.
    dataset = o.dataset(
        [
            dict(merchant_id="same", amount=o.MAX_MONEY),
            dict(merchant_id="same", amount=Decimal("1.00")),
        ],
        buckets=(definition,),
        early_days=(17,),
    )
    result = o.trace(lambda: p.project_dashboard(dataset, query(dataset)))
    assert result.error == "INVALID_MONEY"
    assert any(e["kind"] == "charts" for e in result.events)
    assert not any(e.get("identity") == "chartDay" for e in events(result, "dto"))
    assert [e["fields"] for e in events(result, "group")] == [
        ("card_type",),
        ("institution_id", "merchant_id"),
    ]


def test_incomplete_current_still_computes_charts_before_final_unavailable_override():
    o = oracle()
    from cardbi.local_validation.dashboard import presentation as p

    dataset = o.dataset([{}], early_days=(17,))
    result = o.trace(lambda: p.project_dashboard(dataset, query(dataset)))
    assert result.error is None and not result.value.coverage.current_complete
    assert all(c.state.value == "unavailable" for c in result.value.charts)
    assert events(result, "engine") and not events(result, "values")[0]["complete"]


def test_incomplete_comparison_suppresses_only_original_period_branches():
    o = oracle()
    from cardbi.local_validation.dashboard import presentation as p

    dataset = o.dataset([dict(day=17), dict(day=15)], comparison=True, early_days=(15,))
    result = o.trace(lambda: p.project_dashboard(dataset, query(dataset)))
    assert (
        result.error is None
        and result.value.coverage.current_complete
        and not result.value.coverage.comparison_complete
    )
    assert (
        next(
            m
            for ch in result.value.chapters
            for m in ch.modules
            if m.module_id == "period-comparison"
        ).rows
        == ()
    )
    assert not any(e["chart"] == "chartHistAmt" for e in events(result, "metric"))
    assert any(e["chart"] == "chartGrpAmt" for e in events(result, "metric"))


@pytest.mark.parametrize("size", [29, 30])
def test_currency_row_width_transition_does_not_omit_chart_currencies(size):
    o = oracle()
    from cardbi.local_validation.dashboard import presentation as p

    rows = [dict(currency="A" + chr(65 + i // 26) + chr(65 + i % 26)) for i in range(size)]
    dataset = o.dataset(rows)
    result = o.trace(lambda: p.project_dashboard(dataset, query(dataset)))
    assert result.error is None
    overview = next(
        m for ch in result.value.chapters for m in ch.modules if m.module_id == "overview"
    )
    assert len(overview.rows[0].metrics) == (63 if size == 29 else 5)
    assert len(next(c for c in result.value.charts if c.chart_id == "chartGrpAmt").series) == size


def test_patch_lifetime_restores_even_for_consumer_interrupt():
    o = oracle()
    from cardbi.local_validation.dashboard import query_core as q

    original = q._merge_grain
    with pytest.raises(KeyboardInterrupt):
        o.trace(lambda: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert q._merge_grain is original


def test_point_formatting_is_observed_before_series_and_model_barriers():
    o = oracle()
    from cardbi.local_validation.dashboard import presentation as p, query_core as q

    dataset = make_dataset(buckets=True)
    result = o.trace(lambda: p._charts(q.prepare_query(dataset, query(dataset))))
    points = events(result, "point")
    assert points
    series = next(e for e in events(result, "dto") if e["name"] == "ChartSeries")
    assert result.events.index(points[0]) < result.events.index(series)
    assert [e["identity"] for e in events(result, "dto") if e["name"] == "ChartModel"] == list(
        p.CHART_IDS
    )


def test_losing_group_unused_wide_display_money_not_evaluated_but_rank_grains_are():
    o = oracle()
    from cardbi.local_validation.dashboard import query_core as q, table_projection as t

    source = o.split_cells()[0]
    cells = []
    for i in range(10):
        cells.append(o.split_cells(replace(source.dimensions, merchant_id=f"winner-{i:02}"))[0])
    losers = []
    for hour in (1, 2):
        cell = o.split_cells(replace(source.dimensions, merchant_id="loser", source_hour=hour))[0]
        losers.append(
            replace(cell, success_count=0, attempt_amount=o.MAX_MONEY, success_amount=o.MAX_MONEY)
        )
    cells = tuple(sorted((*cells, *losers), key=lambda c: c.cell_id))

    def work():
        metrics = q._QueryMetrics(cells)
        ranked = t.group_cells(cells, ("merchant_id",), t.COUNT, metrics=metrics)
        return tuple(metrics.values(g.cells, ("PHP",)) for g in ranked[:10])

    result = o.trace(work)
    assert result.error is None
    loser_ids = {c.cell_id for c in losers}
    requests = [e for e in events(result, "requested") if set(e["population"]) == loser_ids]
    assert len(requests) == 1 and requests[0]["requests"] == ((t.COUNT, None),)
    assert not any(set(e["population"]) == loser_ids for e in events(result, "values"))
    assert any(loser_ids.intersection(e["population"]) for e in events(result, "merge"))


def test_rank_checks_raw_later_group_even_when_only_first_winner_would_be_rendered():
    o = oracle()
    from cardbi.local_validation.dashboard import query_core as q, table_projection as t

    base = o.split_cells()[0]
    winner = o.split_cells(replace(base.dimensions, merchant_id="A"))[0]
    bad = o.split_cells(replace(base.dimensions, merchant_id="Z"))
    bad = (replace(bad[0], success_count=o.MAX_COUNT), bad[1])
    cells = tuple(sorted((winner, *bad), key=lambda c: c.cell_id))
    result = o.trace(
        lambda: t.group_cells(cells, ("merchant_id",), t.COUNT, metrics=q._QueryMetrics(cells))[:1]
    )
    assert result.error == "INVALID_COUNT"
    metrics = events(result, "metric")
    assert [e["population"] for e in metrics] == [
        (winner.cell_id,),
        tuple(c.cell_id for c in cells if c.dimensions.merchant_id == "Z"),
    ]


def test_bucket_definition_order_and_raw_hour_bucket_spines():
    o = oracle()
    from cardbi.contracts.report_metrics import BucketDefinition
    from cardbi.metrics.buckets import assign_bucket
    from cardbi.local_validation.dashboard import presentation as p

    definition = BucketDefinition(
        "PHP", "s2a-v1", (Decimal("0.00"), Decimal("2.00"), Decimal("10.00")), "b" * 64
    )
    dataset = o.dataset(
        [
            dict(amount=Decimal("1.00")),
            dict(amount=Decimal("3.00")),
            dict(amount=Decimal("11.00"), transaction_type="退货"),
        ],
        buckets=(definition,),
    )
    result = o.trace(lambda: p.project_dashboard(dataset, query(dataset)))
    assert result.error is None
    module = next(
        m
        for ch in result.value.chapters
        for m in ch.modules
        if m.module_id == "currency-amount-buckets"
    )
    table = next(t for t in result.value.tables if t.module_id == module.module_id)
    assert [r.labels for r in table.rows] == [
        ("PHP", assign_bucket(e, definition)) for e in definition.edges[:2]
    ]
    hours = [e for e in events(result, "metric") if e["chart"] == "chartHour"]
    assert len(hours) == 24
    bucket = [e for e in events(result, "metric") if e["chart"] == "chartAmtBucket"]
    assert len(bucket) == 3
    returns = {c.cell_id for c in dataset.cells if c.dimensions.transaction_type == "退货"}
    assert set(bucket[-1]["population"]) == returns
    chart = next(c for c in result.value.charts if c.chart_id == "chartAmtBucket")
    assert chart.series[0].points[-1] == "0"


def test_merge_primitive_order_pins_actual_distinct_operands_not_slot_labels():
    o = oracle()
    from cardbi.local_validation.dashboard.query_core import _QueryMetrics

    cells = o.split_cells()
    cells = (
        replace(
            cells[0],
            success_count=1,
            failed_count=2,
            attempt_amount=Decimal("3.00"),
            success_amount=Decimal("1.00"),
        ),
        replace(
            cells[1],
            success_count=2,
            failed_count=5,
            attempt_amount=Decimal("4.00"),
            success_amount=Decimal("2.00"),
        ),
    )
    result = o.trace(lambda: _QueryMetrics(cells).merged(cells))
    assert result.error is None
    primitives = events(result, "primitive")
    assert [e["operands"] for e in primitives[:2]] == [("3.00", "4.00"), ("1.00", "2.00")]
    assert [e["operand"] for e in primitives[2:]] == [3, 7, 10]


@pytest.mark.parametrize(
    "path",
    [
        "metric",
        "values",
        "requested",
        "merged",
        "share",
        "group",
        "engine",
        "prepare",
        "point",
        "group_chart",
        "option_page",
        "merge",
        "money",
        "count",
    ],
)
def test_observation_accepts_original_positional_mixed_and_keyword_forms(path):
    o = oracle()
    from cardbi.local_validation.dashboard import (
        query_core as q,
        presentation as p,
        table_projection as t,
    )
    from cardbi.contracts import report_metrics as rm

    dataset = make_dataset(buckets=True)
    cells = dataset.cells[:1]
    context = q.prepare_query(dataset, query(dataset))
    engine_cells = q.merge_cells(cells)
    point_metric = q._QueryMetrics(cells).metric(cells, "consumption.terminal_count")

    def invoke(form):
        metrics = q._QueryMetrics(cells)
        choices = {
            "metric": (metrics.metric, dict(cells=cells, identity="consumption.terminal_count")),
            "values": (metrics.values, dict(cells=cells, currencies=("PHP",))),
            "requested": (
                metrics.requested,
                dict(cells=cells, requests=(("consumption.terminal_count", None),)),
            ),
            "merged": (metrics.merged, dict(cells=cells)),
            "share": (metrics.share, dict(selected=cells, base=cells)),
            "group": (t.group_cells, dict(cells=cells, fields=("merchant_id",))),
            "engine": (
                q.evaluate_metrics,
                dict(cells=engine_cells, requests=(("consumption.terminal_count", None),)),
            ),
            "prepare": (p.prepare_query, dict(dataset=dataset, query=query(dataset))),
            "point": (p._point, dict(metric=point_metric)),
            "group_chart": (
                p._group_chart,
                dict(
                    chart_id="chartDay",
                    kind="line",
                    groups=(("current", cells),),
                    metric_id=p.COUNT,
                    context=context,
                ),
            ),
            "option_page": (
                q._prepared_options,
                dict(
                    context=context,
                    dimension="card_types",
                    after_value=None,
                    limit=50,
                    query_digest="a" * 64,
                ),
            ),
            "merge": (q._merge_grain, dict(dimensions=cells[0].dimensions, group=list(cells))),
            "money": (q.sum_money, dict(amounts=(Decimal("1.00"),))),
            "count": (rm._count, dict(value=1)),
        }
        fn, values = choices[path]
        ordered = list(values.values())
        if form == "positional":
            return fn(*ordered)
        if form == "mixed":
            return fn(ordered[0], **dict(list(values.items())[1:]))
        return fn(**values)

    original = q._QueryMetrics.metric
    for form in ("positional", "mixed", "keyword"):
        expected = invoke(form)
        result = o.trace(lambda: invoke(form))
        assert result.error is None
        if path == "prepare":
            assert result.value.dataset is expected.dataset and result.value.query == expected.query
            assert all(
                getattr(result.value, name) == getattr(expected, name)
                for name in ("coverage", "scoped", "matched", "currencies")
            )
        else:
            assert result.value == expected
        assert q._QueryMetrics.metric is original


def test_keyword_contract_failure_and_consumer_interrupt_restore_all_hooks():
    o = oracle()
    from cardbi.local_validation.dashboard import (
        query_core as q,
        presentation as p,
        table_projection as t,
    )
    from cardbi.contracts.report_input import SnapshotContractError

    cells = o.split_cells()
    hooks = (
        q._QueryMetrics.metric,
        q._merge_grain,
        q.evaluate_metrics,
        t.group_cells,
        p._point,
        p.ChartSeries,
    )

    def bad():
        return q._QueryMetrics(cells).metric(cells=cells, identity="not-a-metric")

    with pytest.raises(SnapshotContractError) as direct:
        bad()
    result = o.trace(bad)
    assert result.error == str(direct.value.code)
    with pytest.raises(KeyboardInterrupt):
        o.trace(lambda: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert hooks == (
        q._QueryMetrics.metric,
        q._merge_grain,
        q.evaluate_metrics,
        t.group_cells,
        p._point,
        p.ChartSeries,
    )


def test_observation_forwards_exact_original_keyword_objects_without_defaults():
    o = oracle()
    from cardbi.local_validation.dashboard import query_core as q

    cells = o.split_cells()
    metrics = q._QueryMetrics(cells)
    original = q._QueryMetrics.metric
    calls = []

    @wraps(original)
    def delegated(*args, **kwargs):
        calls.append((args, dict(kwargs)))
        return original(*args, **kwargs)

    with patch.object(q._QueryMetrics, "metric", delegated):
        result = o.trace(lambda: metrics.metric(cells=cells, identity="consumption.terminal_count"))
        assert q._QueryMetrics.metric is delegated
    assert result.error is None and len(calls) == 1
    assert calls[0][0] == (metrics,)
    assert set(calls[0][1]) == {"cells", "identity"}
    assert calls[0][1]["cells"] is cells
    assert q._QueryMetrics.metric is original
