"""Bound work on real 8k-row/2k-cell queries, not an elapsed-time placebo."""

from collections import Counter
from copy import deepcopy
from decimal import Context, Inexact, localcontext

import pytest

from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.dashboard import presentation, query_core
from cardbi.metrics import calculations as engine
from tests.performance.test_dashboard_baseline import (
    assert_view_reconciles,
    make_baseline_fixture,
    make_cases,
    project_case,
)
from tests.unit.local_validation.dashboard.test_query import make_dataset, project


@pytest.fixture(scope="module")
def representative():
    return make_baseline_fixture(transaction_count=8000, merchant_count=1000)


def test_single_count_chart_does_not_evaluate_unrequested_rates(representative, monkeypatch):
    case = make_cases(representative)[0]
    context = query_core.prepare_query(representative.dataset, case.query)
    requested_ratios = []
    original = engine._ratio

    def observe(identity, *args, **kwargs):
        requested_ratios.append(identity)
        return original(identity, *args, **kwargs)

    monkeypatch.setattr(engine, "_ratio", observe)
    model = presentation._group_chart(
        "chartDay",
        "line",
        (("whole", context.matched),),
        "consumption.terminal_count",
        context,
    )
    assert model.series[0].points == ("8000",)
    assert requested_ratios == [], (
        "a count-only series must not evaluate unused success/failure rates"
    )


def test_query_merge_and_validation_work_tracks_unique_populations(representative, monkeypatch):
    created = []
    calls = Counter()
    original_cell, original_cells = query_core.DwsCell, engine._cells

    def cell(*args, **kwargs):
        value = original_cell(*args, **kwargs)
        created.append(value)  # strong references prevent id reuse hiding extra construction
        return value

    def population(cells):
        calls["validated_populations"] += 1
        return original_cells(cells)

    monkeypatch.setattr(query_core, "DwsCell", cell)
    monkeypatch.setattr(engine, "_cells", population)
    case = make_cases(representative)[0]
    view = project_case(representative, case)
    assert_view_reconciles(view, representative.oracle, case.query)
    assert len(created) <= representative.dataset.cell_count * 2 + 20
    assert calls["validated_populations"] <= representative.merchant_count + 300


def test_batched_engine_validates_real_population_once_and_preserves_scalar_results(
    representative, monkeypatch
):
    batch = getattr(engine, "evaluate_metrics", None)
    assert callable(batch), "missing single validated-population batch boundary"
    cells = query_core.merge_cells(representative.dataset.cells[:16])
    requests = tuple((m, None) for m in query_core.COUNT_IDS) + tuple(
        (m, c) for m in query_core.MONEY_IDS for c in ("HKD", "PHP", "USD")
    )
    expected = tuple(
        engine.evaluate_metric(m, cells)
        if c is None
        else engine.evaluate_money(
            m, tuple(cell for cell in cells if cell.dimensions.currency == c), c
        )
        for m, c in requests
    )
    original = engine._cells
    validated = []

    def observe(population):
        validated.append(population)
        return original(population)

    monkeypatch.setattr(engine, "_cells", observe)
    with localcontext(Context(prec=2, traps=[Inexact])):
        assert batch(cells, requests) == expected
    assert len(validated) == 1 and validated[0] is cells
    with pytest.raises(SnapshotContractError):
        batch((cells[0], cells[0]), requests)
    corrupt = deepcopy(cells)
    object.__setattr__(corrupt[0], "success_count", -1)
    with pytest.raises(SnapshotContractError):
        batch(corrupt, requests)


def test_query_local_reuse_never_skips_later_dataset_revalidation(monkeypatch):
    dataset = make_dataset(buckets=True)
    calls = []
    original = type(dataset).revalidate

    def observe(value):
        calls.append(value)
        return original(value)

    monkeypatch.setattr(type(dataset), "revalidate", observe)
    project(dataset)
    object.__setattr__(dataset.cells[0], "failed_count", 999)
    with pytest.raises(SnapshotContractError):
        project(dataset)
    assert calls == [dataset, dataset]


def test_query_population_memo_rejects_clones_and_duplicate_members():
    from dataclasses import replace
    from cardbi.local_validation.dashboard.contracts import DashboardQuery, DashboardSelection

    dataset = make_dataset(buckets=True)
    context = query_core.prepare_query(
        dataset, DashboardQuery(dataset.snapshot_id, DashboardSelection(dataset.scope))
    )
    source = context.matched[0]
    with pytest.raises(SnapshotContractError):
        context.metrics.metric((replace(source),), "consumption.terminal_count")
    with pytest.raises(SnapshotContractError):
        context.metrics.metric((source, source), "consumption.terminal_count")


def test_real_api_wire_and_archive_share_reconciled_metric_values(representative):
    import json
    from decimal import Decimal
    from cardbi.local_validation.dashboard.api import router
    from cardbi.local_validation.dashboard.archive_rendering import render_dashboard_archive
    from cardbi.local_validation.dashboard.contracts import DashboardView
    from cardbi.local_validation.dashboard.query import DashboardQueryService
    from cardbi.local_validation.dashboard.serialization import from_json, to_json
    from tests.contract.test_local_api import client
    from tests.unit.local_validation.dashboard.test_query_service import Reader

    case = make_cases(representative)[0]
    direct = project_case(representative, case)
    wire = json.loads(to_json(case.query))
    for part in (wire, wire["selection"], wire["selection"]["scope"]):
        part.pop("version")
    test, ports, sessions = client()
    reader = Reader(representative.dataset)
    reads = DashboardQueryService(reader, cursor_key=b"synthetic-perf-parity-key-32bytes!")
    test.app.include_router(router(sessions, reads))
    response = test.post("/api/v1/local-validation/dashboard/query", json=wire)
    assert response.status_code == 200, response.text
    restored = from_json(json.dumps(response.json()["view"]).encode(), DashboardView)
    assert_view_reconciles(restored, representative.oracle, case.query)
    assert to_json(restored) == to_json(direct)
    archive = render_dashboard_archive(restored)
    assert archive == render_dashboard_archive(direct)
    for currency in ("HKD", "PHP", "USD"):
        cents = sum(r.cents for r in representative.oracle if r.currency == currency and r.success)
        amount = Decimal(f"{cents // 100}.{cents % 100:02}")
        assert f"{currency} {amount:,.2f}".encode() in archive
    assert ports.calls == [] and ports.source_calls == 0 and len(reader.calls) == 1
