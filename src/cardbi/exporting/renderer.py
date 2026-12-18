"""Deterministic aggregate exports from one frozen model."""

import csv
from dataclasses import dataclass
from html import escape
from pathlib import Path
import os

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from cardbi.contracts.report_snapshot import FrozenSnapshot
from cardbi.contracts.report_input import SafeCode, SnapshotContractError
from cardbi.web.presentation import metric_text


def _require_formal_snapshot(snapshot: FrozenSnapshot) -> None:
    """Reject local envelopes and revalidate snapshots before any output/font IO."""
    if not isinstance(snapshot, FrozenSnapshot):
        raise SnapshotContractError(SafeCode.INVALID_CONTRACT)
    snapshot.__post_init__()


def _csv_cell(value: object) -> object:
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


@dataclass(frozen=True, slots=True)
class _ExportRow:
    record_type: str
    chapter_id: str
    chapter_title: str
    module_id: str
    module_state: str
    module_reason_codes: str
    required_fields: str
    window_start: str
    window_end: str
    group_by: str
    dimensions: str
    metric_id: str
    metric_version: str
    currency: str
    state: str
    reason_codes: str
    value: str
    conclusion_id: str
    conclusion_kind: str
    metric_references: str
    limitations: str


_EXPORT_COLUMNS = tuple(_ExportRow.__dataclass_fields__)


def _dimension_text(row: object) -> str:
    group_by = getattr(row, "group_by")
    dimensions = getattr(row, "dimensions")
    if dimensions is None:
        return ""
    return ";".join(f"{name}={getattr(dimensions, name)}" for name in group_by)


def _export_rows(snapshot: FrozenSnapshot) -> tuple[_ExportRow, ...]:
    rows: list[_ExportRow] = []
    for chapter in snapshot.model.chapters:
        for module in chapter.modules:
            if not module.rows:
                rows.append(
                    _ExportRow(
                        "module",
                        str(chapter.chapter_id),
                        chapter.title,
                        module.module_id,
                        module.capability.state.value,
                        ",".join(module.capability.reason_codes),
                        ",".join(module.capability.required_fields),
                        "",
                        "",
                        "",
                        "",
                        "",
                        "",
                        "",
                        module.capability.state.value,
                        ",".join(module.capability.reason_codes),
                        "",
                        "",
                        "",
                        "",
                        "",
                    )
                )
            for row in module.rows:
                for metric in row.metrics:
                    rows.append(
                        _ExportRow(
                            "metric",
                            str(chapter.chapter_id),
                            chapter.title,
                            module.module_id,
                            module.capability.state.value,
                            ",".join(module.capability.reason_codes),
                            ",".join(module.capability.required_fields),
                            row.window.start.isoformat(),
                            row.window.end.isoformat(),
                            ",".join(row.group_by),
                            _dimension_text(row),
                            metric.metric_id,
                            metric.version,
                            metric.currency or "",
                            metric.state.value,
                            ",".join(metric.reason_codes),
                            metric_text(metric),
                            "",
                            "",
                            "",
                            "",
                        )
                    )
    for conclusion in snapshot.model.conclusions:
        rows.append(
            _ExportRow(
                "conclusion",
                "8",
                "数据结论",
                "conclusions",
                "",
                "",
                "",
                conclusion.window.start.isoformat(),
                conclusion.window.end.isoformat(),
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                conclusion.conclusion_id,
                conclusion.kind.value,
                ";".join(
                    f"{reference.metric_id}@{reference.version}"
                    for reference in conclusion.metric_references
                ),
                ",".join(conclusion.limitations),
            )
        )
    return tuple(rows)


def render_csv(snapshot: FrozenSnapshot, target: Path, *, maximum_rows: int) -> None:
    _require_formal_snapshot(snapshot)
    rows = _export_rows(snapshot)
    if len(rows) > maximum_rows:
        raise ValueError("export row limit exceeded")
    temporary = target.with_suffix(target.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        metadata = (
            ("report_id", snapshot.identity.report_id),
            ("snapshot_id", snapshot.identity.snapshot_id),
            ("manifest_sha256", snapshot.identity.manifest_sha256),
            ("content_sha256", snapshot.content_sha256),
            ("cutoff_utc", snapshot.model.cutoff_utc.isoformat().replace("+00:00", "Z")),
            (
                "window",
                f"{snapshot.model.request.window.start}/{snapshot.model.request.window.end}",
            ),
            ("coverage_current_complete", str(snapshot.model.coverage.current_complete).lower()),
            (
                "coverage_comparison_complete",
                str(snapshot.model.coverage.comparison_complete).lower(),
            ),
            ("coverage_continuous", str(snapshot.model.coverage.continuous).lower()),
            (
                "dependency_versions",
                ";".join(
                    f"{item.kind}:{item.version}:{item.sha256}"
                    for item in snapshot.model.dependency_versions
                ),
            ),
        )
        writer.writerows((_csv_cell(key), _csv_cell(value)) for key, value in metadata)
        writer.writerow(())
        writer.writerow(_EXPORT_COLUMNS)
        writer.writerows(
            tuple(_csv_cell(getattr(row, column)) for column in _EXPORT_COLUMNS) for row in rows
        )
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, target)


def render_html(snapshot: FrozenSnapshot, target: Path, *, maximum_rows: int) -> None:
    _require_formal_snapshot(snapshot)
    rows = _export_rows(snapshot)
    if len(rows) > maximum_rows:
        raise ValueError("export row limit exceeded")
    sections = []
    for chapter in snapshot.model.chapters:
        modules = []
        for module in chapter.modules:
            body = "".join(
                "<tr>"
                f"<td>{row.window.start}–{row.window.end}</td>"
                f"<td>{escape(_dimension_text(row))}</td>"
                f"<td>{escape(metric.metric_id)}</td>"
                f"<td>{escape(metric.version)}</td>"
                f"<td>{escape(metric.currency or '')}</td>"
                f"<td>{escape(metric.state.value)}</td>"
                f"<td>{escape(','.join(metric.reason_codes))}</td>"
                f"<td>{escape(metric_text(metric))}</td></tr>"
                for row in module.rows
                for metric in row.metrics
            ) or (
                "<tr><td colspan='8' class='empty'>"
                f"{escape(', '.join(module.capability.reason_codes))}</td></tr>"
            )
            modules.append(
                f"<article><h3>{escape(module.module_id)}</h3>"
                f"<p class='state'>{escape(module.capability.state.value)} · module_reason_codes="
                f"{escape(','.join(module.capability.reason_codes))} · required_fields="
                f"{escape(','.join(module.capability.required_fields))}</p>"
                "<table><thead><tr><th>window</th><th>dimensions</th><th>metric_id</th>"
                "<th>metric_version</th><th>currency</th><th>state</th>"
                f"<th>reason_codes</th><th>value</th></tr></thead><tbody>{body}</tbody>"
                "</table></article>"
            )
        sections.append(
            f"<section><h2>{chapter.chapter_id}. {escape(chapter.title)}</h2>"
            + "".join(modules)
            + "</section>"
        )
    conclusions = "".join(
        "<tr>"
        f"<td>{escape(item.conclusion_id)}</td><td>{escape(item.kind.value)}</td>"
        f"<td>{item.window.start}–{item.window.end}</td>"
        f"<td>{escape(';'.join(f'{ref.metric_id}@{ref.version}' for ref in item.metric_references))}</td>"
        f"<td>{escape(','.join(item.limitations))}</td></tr>"
        for item in snapshot.model.conclusions
    )
    html = f"""<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>
<title>CardBI {escape(snapshot.identity.report_id)}</title><style>
body{{font-family:Arial,'Microsoft YaHei',sans-serif;color:#10223d;margin:32px;line-height:1.5}}
header{{border-bottom:3px solid #15375e;padding-bottom:18px}}h1{{margin:0}}code{{word-break:break-all}}
section{{page-break-before:always}}article{{border-top:1px solid #dce4ed;padding:12px 0}}
.state,.empty{{color:#65758b;font-size:12px}}table{{width:100%;border-collapse:collapse;font-size:12px}}
th,td{{border-bottom:1px solid #e7edf3;padding:7px;text-align:left;vertical-align:top}}
th{{background:#15375e;color:white}}@media print{{body{{margin:12mm}}}}
</style></head><body><header><h1>CardBI 动态八章报告</h1>
<p>报告 {escape(snapshot.identity.report_id)} · 快照 <code>{
        snapshot.identity.snapshot_id
    }</code></p>
<p>统计窗口 {snapshot.model.request.window.start} 至 {snapshot.model.request.window.end} · 截止
{snapshot.model.cutoff_utc.isoformat().replace("+00:00", "Z")}</p>
<p>Manifest <code>{snapshot.identity.manifest_sha256}</code> · 内容
<code>{snapshot.content_sha256}</code></p>
<p>覆盖：当前 {str(snapshot.model.coverage.current_complete).lower()} · 对比
{str(snapshot.model.coverage.comparison_complete).lower()} · 连续
{str(snapshot.model.coverage.continuous).lower()}</p>
<p>依赖版本：{
        escape(
            "; ".join(
                f"{item.kind}:{item.version}:{item.sha256}"
                for item in snapshot.model.dependency_versions
            )
        )
    }</p></header>
{"".join(sections)}<section><h2>冻结结论</h2><table><thead><tr><th>conclusion_id</th>
<th>kind</th><th>window</th><th>metric_references</th><th>limitations</th></tr></thead>
<tbody>{conclusions}</tbody></table></section></body></html>"""
    temporary = target.with_suffix(target.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(html)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, target)


def render_pdf(
    snapshot: FrozenSnapshot, target: Path, *, maximum_rows: int, font_path: Path
) -> None:
    _require_formal_snapshot(snapshot)
    rows = _export_rows(snapshot)
    if len(rows) > maximum_rows or not font_path.is_absolute() or not font_path.is_file():
        raise ValueError("PDF export settings are invalid")
    pdfmetrics.registerFont(TTFont("CardBI-CJK", str(font_path)))
    temporary = target.with_suffix(target.suffix + ".tmp")
    styles = getSampleStyleSheet()
    for style in styles.byName.values():
        style.fontName = "CardBI-CJK"
    cell_style = ParagraphStyle(
        "CardBI-TableCell",
        parent=styles["BodyText"],
        fontName="CardBI-CJK",
        fontSize=6.5,
        leading=8,
        splitLongWords=1,
        wordWrap="CJK",
    )

    def cell(value: object) -> Paragraph:
        return Paragraph(escape(str(value)).replace("\n", "<br/>"), cell_style)

    document = SimpleDocTemplate(
        str(temporary),
        pagesize=A4,
        leftMargin=16 * mm,
        rightMargin=16 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=f"CardBI {snapshot.identity.report_id}",
        invariant=1,
    )
    story = [
        Paragraph("CardBI 动态八章报告", styles["Title"]),
        Spacer(1, 4 * mm),
        Paragraph(f"报告：{snapshot.identity.report_id}", styles["BodyText"]),
        Paragraph(f"快照：{snapshot.identity.snapshot_id}", styles["BodyText"]),
        Paragraph(f"Manifest：{snapshot.identity.manifest_sha256}", styles["BodyText"]),
        Paragraph(f"内容摘要：{snapshot.content_sha256}", styles["BodyText"]),
        Paragraph(
            f"统计窗口：{snapshot.model.request.window.start} 至 "
            f"{snapshot.model.request.window.end}",
            styles["BodyText"],
        ),
        Paragraph(
            "截止：" + snapshot.model.cutoff_utc.isoformat().replace("+00:00", "Z"),
            styles["BodyText"],
        ),
        Paragraph(
            "覆盖：当前 {} · 对比 {} · 连续 {}".format(
                snapshot.model.coverage.current_complete,
                snapshot.model.coverage.comparison_complete,
                snapshot.model.coverage.continuous,
            ),
            styles["BodyText"],
        ),
        Paragraph(
            "依赖版本："
            + escape(
                "; ".join(
                    f"{item.kind}:{item.version}:{item.sha256}"
                    for item in snapshot.model.dependency_versions
                )
            ),
            styles["BodyText"],
        ),
    ]
    for chapter in snapshot.model.chapters:
        story.extend(
            (
                PageBreak(),
                Paragraph(f"{chapter.chapter_id}. {escape(chapter.title)}", styles["Heading1"]),
            )
        )
        for module in chapter.modules:
            story.append(
                Paragraph(
                    f"{escape(module.module_id)} - {module.capability.state.value} · 原因："
                    f"{escape(','.join(module.capability.reason_codes))} · 所需字段："
                    f"{escape(','.join(module.capability.required_fields))}",
                    styles["Heading2"],
                )
            )
            data: list[list[object]] = [["窗口 / 维度", "指标 / 版本", "币种", "状态", "值"]]
            data.extend(
                [
                    cell(f"{row.window.start}–{row.window.end}\n{_dimension_text(row)}"),
                    cell(f"{metric.metric_id}\n{metric.version}"),
                    cell(metric.currency or ""),
                    cell(f"{metric.state.value}\n{','.join(metric.reason_codes)}"),
                    cell(metric_text(metric)),
                ]
                for row in module.rows
                for metric in row.metrics
            )
            if len(data) == 1:
                data.append(
                    [
                        cell("证据不足"),
                        cell(module.module_id),
                        cell(""),
                        cell("unavailable"),
                        cell(", ".join(module.capability.reason_codes)),
                    ]
                )
            table = Table(
                data,
                colWidths=(54 * mm, 49 * mm, 14 * mm, 25 * mm, 24 * mm),
                repeatRows=1,
            )
            table.setStyle(
                TableStyle(
                    [
                        ("FONTNAME", (0, 0), (-1, -1), "CardBI-CJK"),
                        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#15375e")),
                        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#dce4ed")),
                        ("FONTSIZE", (0, 0), (-1, -1), 7.5),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        (
                            "ROWBACKGROUNDS",
                            (0, 1),
                            (-1, -1),
                            (colors.white, colors.HexColor("#f6f8fb")),
                        ),
                    ]
                )
            )
            story.extend((table, Spacer(1, 4 * mm)))
    if snapshot.model.conclusions:
        story.extend((PageBreak(), Paragraph("冻结结论", styles["Heading1"])))
        conclusion_data: list[list[object]] = [["结论", "类型 / 窗口", "指标版本", "限制"]]
        conclusion_data.extend(
            [
                cell(item.conclusion_id),
                cell(f"{item.kind.value}\n{item.window.start}–{item.window.end}"),
                cell(
                    "\n".join(
                        f"{reference.metric_id}@{reference.version}"
                        for reference in item.metric_references
                    )
                ),
                cell(", ".join(item.limitations)),
            ]
            for item in snapshot.model.conclusions
        )
        conclusion_table = Table(
            conclusion_data,
            colWidths=(44 * mm, 36 * mm, 52 * mm, 34 * mm),
            repeatRows=1,
        )
        conclusion_table.setStyle(
            TableStyle(
                [
                    ("FONTNAME", (0, 0), (-1, -1), "CardBI-CJK"),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#15375e")),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#dce4ed")),
                    ("FONTSIZE", (0, 0), (-1, -1), 7.5),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ]
            )
        )
        story.append(conclusion_table)

    def add_page_number(canvas: Canvas, _: SimpleDocTemplate) -> None:
        canvas.saveState()
        canvas.setFont("CardBI-CJK", 7)
        canvas.setFillColor(colors.HexColor("#65758b"))
        canvas.drawRightString(A4[0] - 16 * mm, 8 * mm, f"第 {canvas.getPageNumber()} 页")
        canvas.restoreState()

    document.build(
        story,
        onFirstPage=add_page_number,
        onLaterPages=add_page_number,
    )
    os.replace(temporary, target)


__all__ = ["render_csv", "render_html", "render_pdf"]
