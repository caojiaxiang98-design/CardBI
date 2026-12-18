"""Pure synthetic archive consumer tests; no queries, services, files or audit."""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal, Inexact, localcontext
from html.parser import HTMLParser
from importlib import import_module
import xml.etree.ElementTree as ET
from types import SimpleNamespace

import pytest

from cardbi.contracts.report_input import (
    CapabilityState as State,
    DateWindow,
    DependencyVersion,
    SnapshotContractError,
)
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
from cardbi.local_validation.contracts import LOCAL_INSTITUTIONS
from cardbi.local_validation.dashboard.contracts import (
    ChartModel,
    ChartSeries,
    DashboardScope,
    DashboardView,
)

HOSTILE = '</script><svg onload="alert(1)"><foreignObject>恶意 & 标签'
IDS = (
    "chartDay",
    "chartHistAmt",
    "chartHistRate",
    "chartGrpAmt",
    "chartGrpPie",
    "chartGrpRate",
    "chartMerch",
    "chartCountry",
    "chartIssuer",
    "chartIssuerAvg",
    "chartIssuerHour",
    "chartFailPie",
    "chartFailBar",
    "chartHour",
    "chartAmtBucket",
)


def synthetic_view():
    """Public synthetic fixture for parent file QA; never calls a service."""
    window = DateWindow(date(2026, 10, 1), date(2026, 10, 2))
    metrics = (
        MetricValue("count", "v1", None, None, 0, None, State.AVAILABLE, ()),
        MetricValue(
            "success_amount", "v1", None, None, Decimal("12.34"), "USD", State.AVAILABLE, ()
        ),
        MetricValue(
            "success_amount", "v1", None, None, Decimal("56.78"), "HKD", State.AVAILABLE, ()
        ),
        MetricValue("success_rate", "v1", None, None, Decimal("0.125"), None, State.AVAILABLE, ()),
    )
    refs = tuple(
        MetricReference(name, "v1") for name in ("count", "success_amount", "success_rate")
    )
    module = ModuleView(
        "summary",
        ModuleCapability("summary", State.AVAILABLE, (), ()),
        refs,
        (DimensionRow(window, (), None, metrics),),
    )
    usd = ChartSeries("usd", HOSTILE, "success_amount", "v1", "USD", ("0", "12.34"))
    hkd = ChartSeries("hkd", "Hong Kong", "success_amount", "v1", "HKD", ("56.78", "0"))
    charts = tuple(
        ChartModel(
            identity,
            ("bar", "line", "pie")[i],
            State.AVAILABLE,
            (),
            (HOSTILE, "第二日"),
            (replace(usd, points=("6.17", "12.34")), replace(hkd, points=("56.78", "28.39")))
            if i == 2
            else (usd, hkd),
        )
        if i < 3
        else ChartModel(identity, "bar", State.UNAVAILABLE, ("MAPPING_UNAVAILABLE",), (), ())
        for i, identity in enumerate(IDS)
    )
    return DashboardView(
        "a" * 64,
        "b" * 64,
        "c" * 64,
        DashboardScope(window, None, LOCAL_INSTITUTIONS),
        CoverageResult((), False, False, False, ("COVERAGE_INCOMPLETE",)),
        datetime(2026, 10, 3, tzinfo=UTC),
        tuple(DependencyVersion("metric:" + ref.metric_id, "v1", "d" * 64) for ref in refs),
        metrics,
        tuple(
            ChapterView(i, HOSTILE if i == 1 else f"Chapter {i}", (module,) if i == 1 else ())
            for i in range(1, 9)
        ),
        charts,
        (Conclusion("observed-zero", ConclusionKind.FACT, (refs[0],), window, ()),),
    )


@pytest.fixture
def renderer():
    try:
        return import_module("cardbi.local_validation.dashboard.archive_rendering")
    except ModuleNotFoundError:

        def missing(view):
            pytest.fail("Task7a pure archive renderer is missing")

        return SimpleNamespace(render_dashboard_archive=missing)


class Parsed(HTMLParser):
    def __init__(self, payload):
        super().__init__()
        self.tags = []
        self.text = []
        self.feed(payload.decode("utf-8"))

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def handle_data(self, data):
        self.text.append(data)


def test_values_chapters_slots_and_lineage_are_from_view(renderer):
    view = synthetic_view()
    raw = renderer.render_dashboard_archive(view)
    dom = Parsed(raw)
    content = " ".join(dom.text)
    for value in (
        "USD 12.34",
        "HKD 56.78",
        "12.50%",
        "0",
        "2026-10-01",
        "2026-10-03",
        "cardbi-v220",
        "a" * 64,
        "b" * 64,
        "c" * 64,
        "observed-zero",
        "MAPPING_UNAVAILABLE",
    ):
        assert value in content
    assert [a["data-chapter"] for t, a in dom.tags if "data-chapter" in a] == list("12345678")
    assert [a["data-chart-id"] for t, a in dom.tags if "data-chart-id" in a] == list(IDS)
    assert len(raw) <= 20 * 1024 * 1024
    assert "USD 69.12" not in content


def test_offline_hostile_labels_are_text_not_active_dom(renderer):
    dom = Parsed(renderer.render_dashboard_archive(synthetic_view()))
    assert HOSTILE in " ".join(dom.text)
    forbidden = {
        "script",
        "foreignobject",
        "iframe",
        "object",
        "embed",
        "image",
        "img",
        "link",
        "form",
        "button",
        "input",
        "use",
        "animate",
        "set",
    }
    for tag, attrs in dom.tags:
        assert tag not in forbidden
        for name, value in attrs.items():
            assert not name.startswith("on")
            assert name not in {"src", "srcset", "style", "xlink:href"}
            if name == "href":
                assert value.startswith("#")
    assert all("url(" not in text.lower() and "@import" not in text.lower() for text in dom.text)


def test_all_chart_geometry_is_static_finite_and_currency_separate(renderer):
    payload = renderer.render_dashboard_archive(synthetic_view()).decode()
    svgs = payload.split("<svg")[1:]
    assert len(svgs) == 3
    tags = set()
    for part in svgs:
        tree = ET.fromstring("<svg" + part.split("</svg>")[0] + "</svg>")
        for element in tree.iter():
            tags.add(element.tag.rsplit("}", 1)[-1])
            for name in ("x", "y", "width", "height", "cx", "cy", "r", "x1", "x2", "y1", "y2"):
                if name in element.attrib:
                    assert Decimal(element.attrib[name]).is_finite()
        assert "USD" in "".join(tree.itertext()) and "HKD" in "".join(tree.itertext())
    assert {"rect", "polyline", "path"} <= tags
    assert tags <= {"svg", "title", "desc", "text", "rect", "line", "circle", "polyline", "path"}


def test_deterministic_context_independent_and_changed_view_changes_bytes(renderer):
    view = synthetic_view()
    before = renderer.render_dashboard_archive(view)
    with localcontext() as context:
        context.prec = 3
        assert renderer.render_dashboard_archive(view) == before
    with localcontext() as context:
        context.prec = 3
        context.Emax = 2
        context.Emin = -2
        context.traps[Inexact] = True
        assert renderer.render_dashboard_archive(view) == before
    changed = replace(view, kpis=(replace(view.kpis[0], value=7),) + view.kpis[1:])
    assert renderer.render_dashboard_archive(changed) != before
    assert renderer.render_dashboard_archive(view) == before


def test_zero_pie_missing_and_negative_values_are_honest(renderer):
    view = synthetic_view()
    first = view.charts[0]
    zero = replace(first, kind="pie", series=(replace(first.series[0], points=("0", "0")),))
    missing = replace(
        view.charts[1],
        state=State.DEGRADED,
        reasons=("COVERAGE_INCOMPLETE",),
        series=(replace(first.series[0], points=(None, "12.34")),),
    )
    negative = replace(
        view.charts[2], kind="bar", series=(replace(first.series[0], points=("-4", "12.34")),)
    )
    raw = renderer.render_dashboard_archive(
        replace(view, charts=(zero, missing, negative) + view.charts[3:])
    )
    content = " ".join(Parsed(raw).text)
    assert "全零" in content and "缺失" in content and "-4" in content and "降级" in content
    first_svg = raw.decode().split("<svg")[1].split("</svg>")[0]
    assert "<path" not in first_svg and "<circle" not in first_svg


@pytest.mark.parametrize(
    "mutation",
    [
        "snapshot",
        "query",
        "dataset",
        "scope",
        "chapter",
        "chart",
        "series",
        "dependency",
        "conclusion",
        "kind",
        "version",
        "subclass",
    ],
)
def test_entire_typed_view_is_revalidated(renderer, mutation):
    view = deepcopy(synthetic_view())
    target, field, value = {
        "snapshot": (view, "snapshot_id", "invalid"),
        "query": (view, "query_sha256", "invalid"),
        "dataset": (view, "dataset_sha256", "invalid"),
        "scope": (view.scope, "institution_ids", ("unauthorized",)),
        "chapter": (view, "chapters", view.chapters[:7]),
        "chart": (view, "charts", view.charts[:14]),
        "series": (view.charts[0].series[0], "points", ("NaN", "0")),
        "dependency": (view, "metric_versions", ()),
        "conclusion": (
            view.conclusions[0],
            "metric_references",
            (MetricReference("missing", "v1"),),
        ),
        "kind": (view.charts[0], "kind", "custom"),
        "version": (view, "version", "unknown"),
        "subclass": (view, "kpis", ({"value": 123},)),
    }[mutation]
    object.__setattr__(target, field, value)
    with pytest.raises(SnapshotContractError):
        renderer.render_dashboard_archive(view)


def test_bounded_input_work_and_output_reject_without_partial_archive(renderer, monkeypatch):
    view = synthetic_view()
    wide = deepcopy(view)
    object.__setattr__(wide.charts[0], "categories", ("x",) * 10001)
    with pytest.raises(SnapshotContractError):
        renderer.render_dashboard_archive(wide)
    huge = deepcopy(view)
    object.__setattr__(huge.kpis[1], "value", Decimal("1e999999"))
    with pytest.raises(SnapshotContractError):
        renderer.render_dashboard_archive(huge)
    # Exercise the exact emitted-byte boundary using the real streaming renderer.
    raw = renderer.render_dashboard_archive(view)
    monkeypatch.setattr(renderer, "MAX_HTML_BYTES", len(raw))
    assert renderer.render_dashboard_archive(view) == raw
    monkeypatch.setattr(renderer, "MAX_HTML_BYTES", len(raw) - 1)
    with pytest.raises(SnapshotContractError, match="LIMIT_EXCEEDED"):
        renderer.render_dashboard_archive(view)


def test_labelled_tables_keep_safe_labels_and_exact_evidence_values(renderer):
    from cardbi.local_validation.dashboard.table_contracts import DashboardTable, DashboardTableRow

    view = synthetic_view()
    table = DashboardTable(
        "brand-mid",
        "summary",
        ("card_type", "merchant_id"),
        (DashboardTableRow(view.scope.window, (HOSTILE, "MID-000007"), view.kpis),),
    )
    raw = renderer.render_dashboard_archive(replace(view, tables=(table,)))
    dom = Parsed(raw)
    content = " ".join(dom.text)
    assert "MID-000007" in content and "card_type" in content and "merchant_id" in content
    assert "USD 12.34" in content and "HKD 56.78" in content
    assert "brand-mid" in content
    assert not any(tag == "foreignobject" or "onload" in attrs for tag, attrs in dom.tags)
    for change in ("metric", "protected-label"):
        broken = deepcopy(replace(view, tables=(table,)))
        if change == "metric":
            object.__setattr__(
                broken.tables[0].rows[0], "metrics", (replace(view.kpis[0], value=999),)
            )
        else:
            object.__setattr__(
                broken.tables[0], "label_fields", ("masked_card_group", "merchant_id")
            )
        with pytest.raises(SnapshotContractError):
            renderer.render_dashboard_archive(broken)


@pytest.mark.parametrize("change", ["categories", "series", "label", "chart-id"])
def test_unsupported_or_tampered_render_work_is_rejected(renderer, change):
    view = synthetic_view()
    chart = view.charts[0]
    if change == "categories":
        chart = replace(
            chart,
            categories=tuple(f"day{i}" for i in range(101)),
            series=(replace(chart.series[0], points=("0",) * 101),),
        )
    elif change == "series":
        chart = replace(
            chart, series=tuple(replace(chart.series[0], series_id=f"s{i}") for i in range(9))
        )
    elif change == "label":
        chart = deepcopy(chart)
        object.__setattr__(chart, "categories", ("x" * 257, "ok"))
    else:
        chart = replace(chart, chart_id="unknown-slot")
    object.__setattr__(view, "charts", (chart,) + view.charts[1:])
    with pytest.raises(SnapshotContractError):
        renderer.render_dashboard_archive(view)


def test_render_reads_only_its_fixed_template_and_never_historical_bytes(
    renderer, tmp_path, monkeypatch
):
    import builtins
    from pathlib import Path

    historical = tmp_path / "historical.html"
    historical.write_bytes(b"frozen-historical-bytes")
    template = (
        Path(__file__).resolve().parents[4] / "src/cardbi/web/templates/dashboard/archive.html"
    )
    original_open = builtins.open
    reads = []

    def guarded_open(file, mode="r", *args, **kwargs):
        assert Path(file).resolve() == template.resolve(), "Renderer accessed non-template bytes"
        assert mode in ("r", "rb"), "Pure renderer must not write storage"
        reads.append(Path(file).resolve())
        return original_open(file, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", guarded_open)
        result = renderer.render_dashboard_archive(synthetic_view())
    assert result.startswith(b"<!doctype html>")
    assert reads == [template.resolve()]
    assert historical.read_bytes() == b"frozen-historical-bytes"
