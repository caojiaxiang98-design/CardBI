"""Bounded, escaped HTML with mandatory local context and shared chapter template."""

import json
from pathlib import Path

from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, StrictUndefined

from cardbi.contracts.report_input import SafeCode, _reject, _wire
from cardbi.local_validation.contracts import LocalPolicy, LocalReportEnvelope
from cardbi.local_validation.report_builder import validate_local_report_envelope
from cardbi.web.presentation import capability_label, metric_text, reason_label

MAX_HTML_BYTES = LocalPolicy().max_html_bytes

_BASE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; base-uri 'none'; form-action 'none'; frame-src 'none'">
<title>{% block title %}CardBI 非正式验证{% endblock %}</title></head><body>
<header><h1>非正式验证 / 本机个人 CLI</h1><p>账号 cardbi-v220 · local_nonformal</p>
<p>来源时间仅按 Asia/Shanghai 作本地解释，未证明正式资格或受管时区。</p>
<p>快照 {{ envelope.snapshot_id }} · 输入 manifest {{ envelope.model.manifest_sha256 }}</p>
<p>生成时间 {{ envelope.provenance.generated_at_utc.isoformat() }}</p></header>
<section aria-label="报告范围与来源"><h2>范围、筛选、覆盖与输入 lineage</h2>
<pre>{{ context_json }}</pre></section>
{% block content %}{% endblock %}
<details><summary>同一快照的完整分组与版本化指标（章节预览最多 12 行）</summary>
<pre>{{ model_json }}</pre></details>
<footer>非正式验证 · 不证明正式 P0 或生产就绪</footer></body></html>"""


def render_local_html(envelope: LocalReportEnvelope) -> bytes:
    """No bare model or formal snapshot is accepted; no formulas or source reads."""
    validate_local_report_envelope(envelope)
    context = {
        "mode": envelope.mode.value,
        "request": _wire(envelope.request),
        "coverage": _wire(envelope.model.coverage),
        "provenance": _wire(envelope.provenance),
    }
    environment = Environment(
        loader=ChoiceLoader(
            (
                DictLoader({"base.html": _BASE}),
                FileSystemLoader(Path(__file__).parents[1] / "web" / "templates"),
            )
        ),
        autoescape=True,
        undefined=StrictUndefined,
    )
    environment.filters["metric"] = metric_text
    environment.globals.update(capability_label=capability_label, reason_label=reason_label)
    chunks = environment.get_template("report.html").generate(
        envelope=envelope,
        page={
            "available": True,
            "model": envelope.model,
            "snapshot": {"identity": {"snapshot_id": envelope.snapshot_id}},
        },
        context_json=json.dumps(context, ensure_ascii=False, sort_keys=True, indent=2),
        model_json=json.dumps(_wire(envelope.model), ensure_ascii=False, sort_keys=True, indent=2),
    )
    output = bytearray()
    for chunk in chunks:
        data = chunk.encode("utf-8")
        if len(output) + len(data) > MAX_HTML_BYTES:
            _reject(SafeCode.LIMIT_EXCEEDED)
        output.extend(data)
    return bytes(output)


__all__ = ["render_local_html"]
