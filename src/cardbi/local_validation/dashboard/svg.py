"""Bounded static SVG geometry over already-computed ChartModel series only."""

from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from math import cos, sin, tau
import xml.etree.ElementTree as ET

from cardbi.contracts.report_input import CapabilityState, SafeCode, _reject
from .contracts import ChartModel, ChartSeries
from .serialization import to_json

MAX_CATEGORIES = 100
MAX_SERIES = 8
MAX_LABEL = 256
_COLORS = ("#1E88E5", "#43A047", "#FF8F00", "#8E24AA", "#00897B", "#e53935")


def validate_chart_bounds(chart: ChartModel) -> None:
    if type(chart) is not ChartModel:
        _reject()
    if len(chart.categories) > MAX_CATEGORIES or len(chart.series) > MAX_SERIES:
        _reject(SafeCode.LIMIT_EXCEEDED)
    for label in (*chart.categories, *(s.label for s in chart.series)):
        if type(label) is not str or len(label) > MAX_LABEL:
            _reject(SafeCode.LIMIT_EXCEEDED)
    for series in chart.series:
        for point in series.points:
            if point is not None:
                if type(point) is not str or len(point) > 96:
                    _reject(SafeCode.LIMIT_EXCEEDED)
                try:
                    value = Decimal(point)
                except InvalidOperation:
                    _reject(SafeCode.INVALID_MONEY)
                if not value.is_finite() or value.copy_abs() > Decimal("1e64"):
                    _reject(SafeCode.INVALID_MONEY)


def _coordinate(value: Decimal | float | int) -> str:
    number = Decimal(str(value))
    if not number.is_finite() or abs(number) > 100000:
        _reject(SafeCode.INVALID_MONEY)
    return format(number, ".3f")


def _text(parent: ET.Element, x: Decimal | int, y: Decimal | int, text: str) -> None:
    ET.SubElement(
        parent,
        "text",
        {"x": _coordinate(x), "y": _coordinate(y), "fill": "#333", "font-size": "12"},
    ).text = text


def _cartesian(svg: ET.Element, chart: ChartModel, series: ChartSeries, top: int) -> None:
    points = tuple(None if p is None else Decimal(p) for p in series.points)
    present = tuple(p for p in points if p is not None)
    if not present:
        _text(svg, 40, top + 80, "全部缺失；不绘制模拟值")
        return
    low, high = min(Decimal(0), *present), max(Decimal(0), *present)

    # Scaling is geometry only. All-zero input uses a centered zero baseline.
    def y(value: Decimal) -> Decimal:
        return (
            Decimal(top + 140)
            if high == low
            else Decimal(top + 240) - (value - low) / (high - low) * 180
        )

    zero = y(Decimal(0))
    ET.SubElement(
        svg,
        "line",
        {
            "x1": "60",
            "x2": "660",
            "y1": _coordinate(zero),
            "y2": _coordinate(zero),
            "stroke": "#90a4ae",
        },
    )
    _text(svg, 4, top + 65, format(high, "f"))
    _text(svg, 4, top + 245, format(low, "f"))
    step = Decimal(580) / len(points)
    segment: list[str] = []

    def finish_segment() -> None:
        if segment:
            ET.SubElement(
                svg,
                "polyline",
                {
                    "points": " ".join(segment),
                    "fill": "none",
                    "stroke": "#1E88E5",
                    "stroke-width": "2",
                },
            )
            segment.clear()

    for index, point in enumerate(points):
        x = Decimal(70) + step * (Decimal(index) + Decimal("0.5"))
        # Long/dense category text is retained in full in the accompanying table.
        _text(svg, x, top + 275, str(index + 1))
        if point is None:
            finish_segment()
            continue
        position = y(point)
        if chart.kind == "bar":
            ET.SubElement(
                svg,
                "rect",
                {
                    "x": _coordinate(x - step / 3),
                    "y": _coordinate(min(position, zero)),
                    "width": _coordinate(step * 2 / 3),
                    "height": _coordinate(abs(position - zero)),
                    "fill": "#1E88E5",
                },
            )
        else:
            segment.append(_coordinate(x) + "," + _coordinate(position))
            ET.SubElement(
                svg,
                "circle",
                {"cx": _coordinate(x), "cy": _coordinate(position), "r": "3", "fill": "#1E88E5"},
            )
    if chart.kind == "line":
        finish_segment()


def _pie(svg: ET.Element, series: ChartSeries, top: int) -> None:
    if any(p is None for p in series.points):
        _text(svg, 40, top + 80, "存在缺失值；不绘制不完整占比，参见数据表")
        return
    points = tuple(Decimal(p) for p in series.points if p is not None)
    if any(p < 0 for p in points):
        _text(svg, 40, top + 80, "负值不支持饼图；原始值完整保留在数据表")
        return
    total = sum(points, Decimal(0))  # sector geometry, never a displayed business total
    if not total:
        _text(svg, 40, top + 80, "全零：真实零值，无可绘制占比")
        return
    angle = 0.0
    cy = top + 160
    for index, point in enumerate(points):
        if not point:
            continue
        sweep = float(point / total) * tau
        color = _COLORS[index % len(_COLORS)]
        if point == total:
            ET.SubElement(svg, "circle", {"cx": "350", "cy": str(cy), "r": "90", "fill": color})
        else:
            start_x, start_y = 350 + 90 * cos(angle), cy + 90 * sin(angle)
            end_x, end_y = 350 + 90 * cos(angle + sweep), cy + 90 * sin(angle + sweep)
            path = (
                f"M 350 {cy} L {_coordinate(start_x)} {_coordinate(start_y)} "
                f"A 90 90 0 {int(sweep > tau / 2)} 1 {_coordinate(end_x)} {_coordinate(end_y)} Z"
            )
            ET.SubElement(svg, "path", {"d": path, "fill": color})
        angle += sweep


def render_chart_svg(chart: ChartModel) -> ET.Element:
    """Only typed models in; only locally constructed known XML primitives out."""
    validate_chart_bounds(chart)
    to_json(chart)  # revalidate nested series, shape, kind, states and numeric strings
    height = max(1, len(chart.series)) * 320
    svg = ET.Element(
        "svg",
        {
            "xmlns": "http://www.w3.org/2000/svg",
            "viewBox": f"0 0 700 {height}",
            "width": "700",
            "height": str(height),
            "role": "img",
        },
    )
    from .labels import chart_label

    ET.SubElement(svg, "title").text = chart_label(chart.chart_id)
    ET.SubElement(svg, "desc").text = "按系列和币种独立绘制；类别序号对应完整数据表，不合并币种。"
    if chart.state is CapabilityState.UNAVAILABLE:
        _text(svg, 40, 80, "暂不可用 · " + " / ".join(chart.reasons))
        return svg
    with localcontext(Context(prec=160, rounding=ROUND_HALF_EVEN)):
        for index, series in enumerate(chart.series):
            top = index * 320
            _text(
                svg,
                30,
                top + 25,
                series.label + (" · " + series.currency if series.currency else ""),
            )
            if chart.kind == "pie":
                _pie(svg, series, top)
            else:
                _cartesian(svg, chart, series, top)
    return svg
