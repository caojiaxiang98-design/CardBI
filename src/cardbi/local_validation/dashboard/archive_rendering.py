"""Deterministic offline HTML consumer. No query, storage, download or audit role."""

from dataclasses import fields
from datetime import date, datetime
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
from enum import StrEnum
from pathlib import Path
import xml.etree.ElementTree as ET

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from markupsafe import Markup

from cardbi.contracts.report_input import SafeCode, _reject
from cardbi.web.presentation import capability_label, metric_text, reason_label
from .contracts import ChartModel, DashboardView
from .serialization import ALLOWLIST, to_json
from .svg import render_chart_svg, validate_chart_bounds

MAX_HTML_BYTES = 20 * 1024 * 1024
RENDERER_VERSION = "cardbi.dashboard-archive.svg.v2"
_SLOTS = (
    ("chartDay",),
    ("chartHistAmt", "chartHistRate"),
    ("chartGrpAmt", "chartGrpPie", "chartGrpRate"),
    ("chartMerch", "chartCountry"),
    ("chartIssuer", "chartIssuerAvg", "chartIssuerHour"),
    ("chartFailPie", "chartFailBar"),
    ("chartHour", "chartAmtBucket"),
    (),
)


def _bounded_tree(value: object, budget: list[int], depth: int = 0) -> None:
    """Bound work before recursive contract validation or numeric formatting."""
    budget[0] -= 1
    if budget[0] < 0 or depth > 20:
        _reject(SafeCode.LIMIT_EXCEEDED)
    if value is None or type(value) in (bool, date, datetime):
        return
    if type(value) is int:
        if abs(value) > 10**64:
            _reject(SafeCode.LIMIT_EXCEEDED)
        return
    if type(value) is Decimal:
        shape = value.as_tuple()
        if not value.is_finite() or len(shape.digits) > 80 or abs(int(shape.exponent)) > 80:
            _reject(SafeCode.LIMIT_EXCEEDED)
        return
    if type(value) is str or isinstance(value, StrEnum):
        if len(value) > 2048:
            _reject(SafeCode.LIMIT_EXCEEDED)
        if any(
            not (
                char in "\t\n\r"
                or 32 <= ord(char) <= 0xD7FF
                or 0xE000 <= ord(char) <= 0xFFFD
                or 0x10000 <= ord(char) <= 0x10FFFF
            )
            for char in value
        ):
            _reject()
        return
    if type(value) is tuple:
        if len(value) > 4096:
            _reject(SafeCode.LIMIT_EXCEEDED)
        for child in value:
            _bounded_tree(child, budget, depth + 1)
        return
    if type(value) not in ALLOWLIST:
        _reject()
    for field in fields(value):  # type: ignore[arg-type]
        child = getattr(value, field.name)
        if not field.init and child != field.default:
            _reject()
        _bounded_tree(child, budget, depth + 1)


def _svg_markup(chart: ChartModel) -> Markup:
    # Never accept a string/Markup/SVG input: only this strict model-to-XML
    # construction is trusted, with all labels escaped by ElementTree.
    return Markup(ET.tostring(render_chart_svg(chart), encoding="unicode"))


def _render(view: DashboardView) -> bytes:
    """Revalidate the whole view, then return one bounded UTF-8 offline artifact."""
    if type(view) is not DashboardView:
        _reject()
    _bounded_tree(view, [100000])
    to_json(view)  # full recursive and enclosing provenance/evidence validation
    expected = {identity for chapter in _SLOTS for identity in chapter}
    if {chart.chart_id for chart in view.charts} != expected:
        _reject(SafeCode.INVALID_ID)
    for chart in view.charts:
        validate_chart_bounds(chart)
    environment = Environment(
        loader=FileSystemLoader(Path(__file__).parents[2] / "web" / "templates"),
        autoescape=True,
        undefined=StrictUndefined,
    )
    environment.filters.update(metric=metric_text, svg=_svg_markup)
    from .labels import chart_label, field_label, metric_label, module_label

    environment.globals.update(
        capability_label=capability_label,
        reason_label=reason_label,
        chart_label=chart_label,
        field_label=field_label,
        metric_label=metric_label,
        module_label=module_label,
    )
    charts = {chart.chart_id: chart for chart in view.charts}
    output = bytearray()
    with localcontext() as context:
        context.prec = 160
        context.rounding = "ROUND_HALF_EVEN"
        chunks = environment.get_template("dashboard/archive.html").generate(
            view=view,
            slots=_SLOTS,
            charts=charts,
            renderer_version=RENDERER_VERSION,
        )
        for chunk in chunks:
            data = chunk.encode("utf-8")
            if len(output) + len(data) > MAX_HTML_BYTES:
                _reject(SafeCode.LIMIT_EXCEEDED)
            output.extend(data)
    return bytes(output)


def render_dashboard_archive(view: DashboardView) -> bytes:
    """Isolate validation, formatting and geometry from the caller's Decimal context."""
    with localcontext(Context(prec=160, rounding=ROUND_HALF_EVEN)):
        return _render(view)


__all__ = ["render_dashboard_archive"]
