from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timedelta, UTC
import json

import pytest

from cardbi.contracts.report_input import DateWindow, SnapshotContractError, CapabilityState
from cardbi.local_validation.contracts import LOCAL_INSTITUTIONS, LocalMerchantKey
from cardbi.local_validation.dashboard.contracts import (
    DashboardScope,
    DashboardSelection,
    DashboardQuery,
    query_sha256,
    ChartSeries,
    ChartModel,
    CollectionSpec,
    CollectionStatus,
    CollectionState,
)
from cardbi.local_validation.dashboard.serialization import to_json, from_json


def scope(days=7):
    return DashboardScope(
        DateWindow(date(2026, 8, 1), date(2026, 8, days)), None, LOCAL_INSTITUTIONS
    )


def test_union_31_allowed_32_rejected():
    assert scope(31).window.end == date(2026, 8, 31)
    with pytest.raises(SnapshotContractError):
        DashboardScope(DateWindow(date(2026, 8, 1), date(2026, 9, 1)), None, LOCAL_INSTITUTIONS)
    for comparison in (
        DateWindow(date(2026, 7, 31), date(2026, 8, 6)),
        DateWindow(date(2026, 7, 1), date(2026, 7, 3)),
    ):
        with pytest.raises(SnapshotContractError):
            replace(scope(), comparison_window=comparison)
    assert replace(scope(), comparison_window=DateWindow(date(2026, 7, 25), date(2026, 7, 31)))


def collection_scope(start=date(2026, 10, 27), days=1):
    return DashboardScope(
        DateWindow(start, start + timedelta(days=days - 1)), None, LOCAL_INSTITUTIONS
    )


def test_collection_7_allowed_8_rejected():
    assert CollectionSpec(collection_scope(days=7), True)
    for bad in (
        collection_scope(days=8),
        replace(
            collection_scope(), comparison_window=DateWindow(date(2026, 10, 26), date(2026, 10, 26))
        ),
    ):
        with pytest.raises(SnapshotContractError):
            CollectionSpec(bad, True)
    for accepted in (False, 1, "true", None):
        with pytest.raises(SnapshotContractError):
            CollectionSpec(collection_scope(), accepted)


@pytest.mark.parametrize(
    "start,days",
    [
        (date(2026, 10, 27), 1),
        (date(2026, 10, 1), 1),
        (date(2026, 7, 31), 1),
        (date(2026, 8, 8), 1),
        (date(2026, 7, 25), 7),
        (date(2026, 8, 8), 7),
    ],
)
def test_collection_outside_freeze_allowed(start, days):
    spec = CollectionSpec(collection_scope(start, days), True)
    assert from_json(to_json(spec), CollectionSpec) == spec


@pytest.mark.parametrize(
    "start,days",
    [
        (date(2026, 8, 3), 1),
        (date(2026, 8, 1), 1),
        (date(2026, 8, 7), 1),
        (date(2026, 8, 1), 7),
        (date(2026, 7, 31), 2),
        (date(2026, 8, 7), 2),
    ],
)
def test_collection_any_frozen_overlap_rejected(start, days):
    with pytest.raises(SnapshotContractError):
        CollectionSpec(collection_scope(start, days), True)


def test_composite_mid_scope():
    key = LocalMerchantKey(LOCAL_INSTITUTIONS[1], "001")
    assert DashboardSelection(scope(), merchant_keys=(key, key)).merchant_keys == (key,)
    with pytest.raises(SnapshotContractError):
        DashboardSelection(
            replace(scope(), institution_ids=(LOCAL_INSTITUTIONS[0],)), merchant_keys=(key,)
        )


def test_query_digest_canonical():
    a = DashboardQuery(
        "a" * 64, DashboardSelection(scope(), payment_channel_ids=("02", "01", "02"))
    )
    b = DashboardQuery("a" * 64, DashboardSelection(scope(), payment_channel_ids=("01", "02")))
    assert query_sha256(a) == query_sha256(b)
    assert query_sha256(a) != query_sha256(replace(a, snapshot_id="b" * 64))
    assert from_json(to_json(a), DashboardQuery) == a
    with pytest.raises(FrozenInstanceError):
        a.snapshot_id = "b" * 64


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(currencies=("usd",)),
        dict(payment_channel_ids=(1,)),
        dict(card_types=[]),
        dict(payment_type_ids=("",)),
        dict(three_ds_tags=("x\n",)),
    ],
)
def test_invalid_selection(kwargs):
    with pytest.raises(SnapshotContractError):
        DashboardSelection(scope(), **kwargs)


def test_invalid_institution_and_snapshot():
    for institutions in (("other",), (), [LOCAL_INSTITUTIONS[0]], (1,)):
        with pytest.raises(SnapshotContractError):
            replace(scope(), institution_ids=institutions)
    with pytest.raises(SnapshotContractError):
        DashboardQuery("private/path", DashboardSelection(scope()))


def test_max100_and_unknown_duplicate_decoding():
    assert (
        len(DashboardSelection(scope(), card_types=tuple(map(str, range(100)))).card_types) == 100
    )
    with pytest.raises(SnapshotContractError):
        DashboardSelection(scope(), card_types=tuple(map(str, range(101))))
    query = DashboardQuery("a" * 64, DashboardSelection(scope()))
    raw = to_json(query).decode()
    for bad in (
        raw.replace('"snapshot_id":', '"extra":0,"snapshot_id":'),
        raw.replace('"snapshot_id":', '"snapshot_id":"x","snapshot_id":'),
        raw.replace('"comparison_window":', '"secret":1,"comparison_window":'),
    ):
        with pytest.raises(SnapshotContractError) as caught:
            from_json(bad, DashboardQuery)
        assert "secret" not in str(caught.value)
    payload = json.loads(to_json(CollectionSpec(collection_scope(), True)))
    payload["accepted_once"] = 1
    with pytest.raises(SnapshotContractError):
        from_json(json.dumps(payload), CollectionSpec)


def test_render_state_shape():
    series = ChartSeries("s", "Count", "attempt_count", "v1", None, ("0", None))
    chart = ChartModel(
        "c", "line", CapabilityState.DEGRADED, ("COVERAGE_INCOMPLETE",), ("a", "b"), (series,)
    )
    assert from_json(to_json(chart), ChartModel) == chart
    for change in (
        dict(categories=("a",)),
        dict(kind="scatter"),
        dict(state=CapabilityState.AVAILABLE, reasons=()),
        dict(state=CapabilityState.UNAVAILABLE),
    ):
        with pytest.raises(SnapshotContractError):
            replace(chart, **change)
    for point in ("NaN", "Infinity", "1e2", 1.0):
        with pytest.raises(SnapshotContractError):
            replace(series, points=(point,))


def test_collection_status_consent_utc_and_closed_errors():
    now = datetime(2026, 8, 1, tzinfo=UTC)
    status = CollectionStatus("r1", CollectionState.QUEUED, now, now + timedelta(seconds=600))
    assert from_json(to_json(status), CollectionStatus) == status
    for changes in (
        dict(consent_expires_at=now + timedelta(seconds=601)),
        dict(submitted_at=now.replace(tzinfo=None)),
        dict(safe_error="private/path"),
        dict(state="queued"),
    ):
        with pytest.raises(SnapshotContractError):
            replace(status, **changes)


def test_dashboard_view_shape_and_roundtrip():
    from cardbi.contracts.report_models import ChapterView, CoverageResult
    from cardbi.local_validation.dashboard.contracts import DashboardView

    view = DashboardView(
        "a" * 64,
        "b" * 64,
        "c" * 64,
        scope(),
        CoverageResult((), False, False, False, ("COVERAGE_INCOMPLETE",)),
        datetime(2026, 8, 1, tzinfo=UTC),
        (),
        (),
        tuple(ChapterView(i, f"Chapter {i}", ()) for i in range(1, 9)),
        tuple(
            ChartModel(f"c{i}", "bar", CapabilityState.UNAVAILABLE, ("SOURCE_UNAVAILABLE",), (), ())
            for i in range(15)
        ),
        (),
    )
    assert from_json(to_json(view), DashboardView) == view
    for changes in (
        dict(charts=view.charts[:14]),
        dict(chapters=view.chapters[:7]),
        dict(charts=(view.charts[0],) * 15),
        dict(kpis=[]),
    ):
        with pytest.raises(SnapshotContractError):
            replace(view, **changes)


def test_view_rejects_unversioned_module_references():
    from cardbi.contracts.report_models import (
        ChapterView,
        CoverageResult,
        MetricReference,
        ModuleCapability,
        ModuleView,
    )
    from cardbi.local_validation.dashboard.contracts import DashboardView

    module = ModuleView(
        "m",
        ModuleCapability("m", CapabilityState.UNAVAILABLE, ("SOURCE_UNAVAILABLE",), ()),
        (MetricReference("missing", "v1"),),
        (),
    )
    with pytest.raises(SnapshotContractError):
        DashboardView(
            "a" * 64,
            "b" * 64,
            "c" * 64,
            scope(),
            CoverageResult((), False, False, False, ("COVERAGE_INCOMPLETE",)),
            datetime(2026, 8, 1, tzinfo=UTC),
            (),
            (),
            tuple(ChapterView(i, f"Chapter {i}", (module,) if i == 1 else ()) for i in range(1, 9)),
            tuple(
                ChartModel(
                    f"c{i}", "bar", CapabilityState.UNAVAILABLE, ("SOURCE_UNAVAILABLE",), (), ()
                )
                for i in range(15)
            ),
            (),
        )


@pytest.mark.parametrize(
    "field,values",
    [
        ("three_ds_tags", ("on 3DS", "non 3DS")),
        ("card_types", ("信用卡", "Debit card", "<card label>")),
        ("payment_type_ids", ("在线 支付", "payment/type 01")),
    ],
)
def test_source_dimension_labels_preserve_query_digest_and_wire(field, values):
    selection = DashboardSelection(scope(), **{field: values + values[:1]})
    assert getattr(selection, field) == tuple(sorted(values))
    query = DashboardQuery("a" * 64, selection)
    assert from_json(to_json(query), DashboardQuery) == query
    reordered = DashboardQuery("a" * 64, DashboardSelection(scope(), **{field: values[::-1]}))
    assert query_sha256(query) == query_sha256(reordered)
    different = DashboardQuery("a" * 64, DashboardSelection(scope(), **{field: values[:1]}))
    assert query_sha256(query) != query_sha256(different)


@pytest.mark.parametrize("field", ["payment_channel_ids", "owning_channel_ids", "payment_type_ids"])
def test_opaque_source_ids_preserved(field):
    values = ("000001", "0" * 127 + "1", "MID/001", "通道 001", " id ")
    selection = DashboardSelection(scope(), **{field: values})
    assert getattr(selection, field) == tuple(sorted(values))
    query = DashboardQuery("a" * 64, selection)
    assert from_json(to_json(query), DashboardQuery) == query


@pytest.mark.parametrize("merchant", ["000001", "0" * 254 + "1", "店铺 001", "MID/001"])
def test_opaque_composite_merchant_preserved(merchant):
    key = LocalMerchantKey(LOCAL_INSTITUTIONS[1], merchant)
    selection = DashboardSelection(scope(), merchant_keys=(key,))
    query = DashboardQuery("a" * 64, selection)
    assert from_json(to_json(query), DashboardQuery).selection.merchant_keys == (key,)
    with pytest.raises(SnapshotContractError):
        DashboardSelection(
            replace(scope(), institution_ids=(LOCAL_INSTITUTIONS[0],)), merchant_keys=(key,)
        )


@pytest.mark.parametrize("value", ["", "x" * 129, "line\n", "a\x00b", "a\x7fb", "a\x85b"])
def test_opaque_dimension_bounds_and_controls(value):
    with pytest.raises(SnapshotContractError):
        DashboardSelection(scope(), payment_channel_ids=(value,))


@pytest.mark.parametrize("value", ["x" * 256, "a\nb", "a\x7fb", "a\x85b"])
def test_opaque_merchant_bounds_and_controls(value):
    with pytest.raises(SnapshotContractError):
        DashboardSelection(scope(), merchant_keys=(LocalMerchantKey(LOCAL_INSTITUTIONS[0], value),))


@pytest.fixture
def evidence_view():
    from cardbi.contracts.report_input import DependencyVersion
    from cardbi.contracts.report_metrics import MetricValue
    from cardbi.contracts.report_models import (
        ChapterView,
        Conclusion,
        ConclusionKind,
        CoverageResult,
        DimensionRow,
        MetricReference,
        ModuleCapability,
        ModuleView,
    )
    from cardbi.local_validation.dashboard.contracts import DashboardView

    metric = MetricValue("attempt_count", "v1", None, None, 0, None, CapabilityState.AVAILABLE, ())
    refs = (MetricReference("attempt_count", "v1"),)
    module = ModuleView(
        "overview",
        ModuleCapability("overview", CapabilityState.AVAILABLE, (), ()),
        refs,
        (DimensionRow(scope().window, (), None, (metric,)),),
    )
    return DashboardView(
        "a" * 64,
        "b" * 64,
        "c" * 64,
        scope(),
        CoverageResult((), False, False, False, ("COVERAGE_INCOMPLETE",)),
        datetime(2026, 8, 1, tzinfo=UTC),
        (DependencyVersion("metric:attempt_count", "v1", "d" * 64),),
        (),
        tuple(ChapterView(i, f"Chapter {i}", (module,) if i == 1 else ()) for i in range(1, 9)),
        tuple(
            ChartModel(f"c{i}", "bar", CapabilityState.UNAVAILABLE, ("SOURCE_UNAVAILABLE",), (), ())
            for i in range(15)
        ),
        (Conclusion("zero-attempts", ConclusionKind.FACT, refs, scope().window, ()),),
    )


def test_conclusion_evidence_backed_roundtrip(evidence_view):
    assert from_json(to_json(evidence_view), type(evidence_view)) == evidence_view


@pytest.mark.parametrize(
    "change", ["outside-window", "subset-window", "metric", "version", "duplicate"]
)
def test_conclusion_rejects_inconsistent_provenance(evidence_view, change):
    from cardbi.contracts.report_models import MetricReference

    conclusion = evidence_view.conclusions[0]
    if change == "outside-window":
        conclusion = replace(conclusion, window=DateWindow(date(2026, 9, 1), date(2026, 9, 7)))
    elif change == "subset-window":
        conclusion = replace(conclusion, window=DateWindow(date(2026, 8, 1), date(2026, 8, 2)))
    elif change == "metric":
        conclusion = replace(conclusion, metric_references=(MetricReference("missing", "v1"),))
    elif change == "version":
        conclusion = replace(
            conclusion, metric_references=(MetricReference("attempt_count", "v2"),)
        )
    conclusions = (conclusion, conclusion) if change == "duplicate" else (conclusion,)
    with pytest.raises(SnapshotContractError):
        replace(evidence_view, conclusions=conclusions)
    # The decoder must enforce enclosing consistency too, not just nested shape.
    payload = json.loads(to_json(evidence_view))
    payload["conclusions"] = (json.loads(to_json(conclusion)),)
    payload["conclusions"] = list(payload["conclusions"])
    if change == "duplicate":
        payload["conclusions"] *= 2
    with pytest.raises(SnapshotContractError):
        from_json(json.dumps(payload), type(evidence_view))


@pytest.mark.parametrize("change", ["unavailable", "no-rows", "wrong-window", "partial-window"])
def test_conclusion_requires_nonmissing_evidence_in_exact_window(evidence_view, change):
    module = evidence_view.chapters[0].modules[0]
    row = module.rows[0]
    view_scope = replace(
        evidence_view.scope, comparison_window=DateWindow(date(2026, 7, 25), date(2026, 7, 31))
    )
    if change == "unavailable":
        metric = replace(
            row.metrics[0],
            value=None,
            state=CapabilityState.UNAVAILABLE,
            reason_codes=("SOURCE_UNAVAILABLE",),
        )
        row = replace(row, metrics=(metric,))
    elif change == "wrong-window":
        row = replace(row, window=view_scope.comparison_window)
    elif change == "partial-window":
        row = replace(row, window=DateWindow(date(2026, 8, 1), date(2026, 8, 2)))
    module = replace(module, rows=() if change == "no-rows" else (row,))
    chapters = (replace(evidence_view.chapters[0], modules=(module,)),) + evidence_view.chapters[1:]
    with pytest.raises(SnapshotContractError):
        replace(evidence_view, scope=view_scope, chapters=chapters)


@pytest.mark.parametrize(
    "window",
    [
        DateWindow(date(2026, 7, 31), date(2026, 8, 1)),
        DateWindow(date(2026, 8, 8), date(2026, 8, 8)),
    ],
)
def test_module_rows_cannot_cross_analysis_scope(evidence_view, window):
    module = evidence_view.chapters[0].modules[0]
    module = replace(module, rows=(replace(module.rows[0], window=window),))
    chapters = (replace(evidence_view.chapters[0], modules=(module,)),) + evidence_view.chapters[1:]
    with pytest.raises(SnapshotContractError):
        replace(evidence_view, chapters=chapters, conclusions=())


def test_conclusion_comparison_evidence_and_contained_rows_allowed(evidence_view):
    comparison = DateWindow(date(2026, 7, 25), date(2026, 7, 31))
    module = evidence_view.chapters[0].modules[0]
    comparison_row = replace(module.rows[0], window=comparison)
    partial_row = replace(module.rows[0], window=DateWindow(date(2026, 8, 1), date(2026, 8, 2)))
    module = replace(module, rows=(comparison_row, partial_row))
    chapters = (replace(evidence_view.chapters[0], modules=(module,)),) + evidence_view.chapters[1:]
    view = replace(
        evidence_view,
        scope=replace(evidence_view.scope, comparison_window=comparison),
        chapters=chapters,
        conclusions=(replace(evidence_view.conclusions[0], window=comparison),),
    )
    assert from_json(to_json(view), type(view)) == view


def test_comparison_union_30_allowed_32_rejected():
    current = DashboardScope(
        DateWindow(date(2026, 10, 1), date(2026, 10, 15)),
        DateWindow(date(2026, 8, 1), date(2026, 8, 15)),
        LOCAL_INSTITUTIONS,
    )
    assert current.comparison_window.end == date(2026, 8, 15)
    with pytest.raises(SnapshotContractError):
        DashboardScope(
            DateWindow(date(2026, 10, 1), date(2026, 10, 16)),
            DateWindow(date(2026, 8, 1), date(2026, 8, 16)),
            LOCAL_INSTITUTIONS,
        )


@pytest.mark.parametrize("operation", ["query", "submit", "get"])
def test_ports_accept_approved_integration_calls(operation):
    # Bind the declared seam to DTO call arguments; no adapter invocation or I/O.
    from inspect import signature
    from cardbi.local_validation.dashboard.ports import DashboardReads, DashboardCollection

    query = DashboardQuery("a" * 64, DashboardSelection(scope()))
    spec = CollectionSpec(collection_scope(), True)
    if operation == "query":
        method = getattr(DashboardReads, "query", None)
        assert callable(method), "DashboardReads must expose query(query, actor)"
        assert signature(method).bind(None, query=query, actor=None).arguments["query"] == query
    elif operation == "submit":
        bound = signature(DashboardCollection.submit).bind(
            None, spec=spec, actor=None, key="k1", correlation_id="corr1"
        )
        assert bound.arguments["correlation_id"] == "corr1"
    else:
        method = getattr(DashboardCollection, "get", None)
        assert callable(method), "DashboardCollection must expose get(request_id, actor)"
        assert (
            signature(method).bind(None, request_id="r1", actor=None).arguments["request_id"]
            == "r1"
        )
