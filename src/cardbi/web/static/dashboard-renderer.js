/* Synchronous verified-view consumer. No transport, controls, metric formulas or auto-run.
 * createDashboardRenderer(host, {labels, charts?, controller?, onCleanupError?})
 * render(packet) accepts the exact frozen same-realm Task6a onView packet only.
 * All preparation occurs in an attached inert, hidden-but-sized sibling stage.
 * Task6c owns caller wiring; a synchronous render throw leaves accepted state unchanged.
 */
(function (global) {
  "use strict";
  const instances = new Map();
  const STATES = {available: "可用", degraded: "降级", unavailable: "暂不可用"};
  const KPI = ["consumption.terminal_count", "consumption.success_count", "consumption.terminal_success_rate", "consumption.success_amount"];
  const COLORS = ["blue", "green", "orange", "purple"];
  const fail = code => { throw new Error(code); };
  const grouped = s => s.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  function scaled(value, places, shift = 0) {
    const raw = String(value);
    if (!/^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$/.test(raw) || raw.length > 256) fail("INVALID_CONTRACT");
    const negative = raw.startsWith("-"), parts = (negative ? raw.slice(1) : raw).split(".");
    const fraction = parts[1] || "", coefficient = BigInt(parts[0] + fraction);
    const exponent = places + shift - fraction.length;
    let result;
    if (exponent >= 0) result = coefficient * (10n ** BigInt(exponent));
    else {
      const divisor = 10n ** BigInt(-exponent), remainder = coefficient % divisor;
      result = coefficient / divisor;
      if (remainder * 2n > divisor || (remainder * 2n === divisor && result % 2n === 1n)) result++;
    }
    const digits = result.toString().padStart(places + 1, "0");
    return (negative ? "-" : "") + grouped(places ? digits.slice(0, -places) : digits) + (places ? "." + digits.slice(-places) : "");
  }
  function formatMetric(metric, labels) {
    if (metric.state === "unavailable" || metric.value === null) return "暂不可用";
    if (metric.currency !== null) return metric.currency + " " + scaled(metric.value, 2);
    if (labels.units[metric.metric_id + "@" + metric.version] === "ratio" || /(?:rate|ratio|coverage|completeness)$/.test(metric.metric_id)) {
      // Percentage formatting has no thousands grouping in the shared Python formatter.
      return scaled(metric.value, 2, 2).replaceAll(",", "") + "%";
    }
    if (typeof metric.value === "number") {
      if (!Number.isSafeInteger(metric.value)) fail("INVALID_CONTRACT");
      return grouped(String(metric.value));
    }
    return String(metric.value);
  }
  function createDashboardRenderer(host, adapters) {
    const labels = adapters?.labels ? global.structuredClone(adapters.labels) : null, chartAPI = adapters?.charts || global.CardBIDashboard;
    const controller = adapters?.controller || global.CardBIDashboardController || (typeof require === "function" ? require("./dashboard-controller.js") : null);
    if (!host?.ownerDocument || !labels || typeof chartAPI?.renderCharts !== "function" || typeof chartAPI?.disposeCharts !== "function" || !controller?.verifiedPayload || instances.has(host)) fail("INVALID_RENDERER");
    const doc = host.ownerDocument;
    let current = host.querySelector("#dashboard-report"), stage = null, disposed = false;
    if (!current || !Array.isArray(labels.chapters) || labels.chapters.length !== 8) fail("INVALID_RENDERER");
    const slotIds = labels.chapters.flatMap(c => Array.isArray(c.charts) ? c.charts : []);
    if (slotIds.length !== 15 || new Set(slotIds).size !== 15 || !slotIds.every(id => /^[A-Za-z][A-Za-z0-9]*$/.test(id) && Object.hasOwn(labels.charts, id))) fail("INVALID_RENDERER");
    const node = (tag, text, css) => {
      const e = doc.createElement(tag);
      if (text !== undefined) e.textContent = text;
      if (css) e.className = css;
      return e;
    };
    const human = (group, key, fallback) => typeof labels[group]?.[key] === "string" ? labels[group][key] : fallback;
    function displaySeries(series) {
      const known = labels.metrics?.[series.metric_id];
      let label = series.label;
      // Only exact fixed-label cases are localized. Source/custom labels remain
      // verbatim; the chart adapter alone adds the unchanged currency suffix.
      if (typeof known === "string" && (label === series.metric_id || (series.currency !== null && label === known + " " + series.currency))) label = known;
      return {...series, label};
    }
    const reason = code => human("reasons", code, "能力证据尚未满足");
    const period = w => w.start + " — " + w.end;
    const titleMetric = m => human("metrics", m.metric_id, "未命名指标");
    const limitation = "来源时间仅按 Asia/Shanghai 作本地解释，未证明受管时区资格。金额按币种独立展示，不作汇率合并。";
    function cleanup(scope) {
      if (!scope) return;
      // Continue cleanup across independent charts even if one dispose() throws.
      for (const c of scope.querySelectorAll(".chart")) {
        try { chartAPI.disposeCharts(c); }
        catch (_) { try { adapters.onCleanupError?.({code: "RENDER_CLEANUP_FAILED"}); } catch (_) { /* cleanup never changes accepted outcome */ } }
      }
    }
    function metadata(packet, report) {
      const {view: v, selection: s} = packet, header = node("header", undefined, "section accepted-report-header");
      header.append(node("h2", "已接受的分析范围"));
      const summary = node("p", period(s.scope.window) + " · 机构 " + s.scope.institution_ids.join(" / "));
      summary.id = "dashboard-accepted-selection";
      if (s.scope.comparison_window) summary.append(node("span", " · 对比 " + period(s.scope.comparison_window)));
      for (const [name, label] of Object.entries(labels.filters)) {
        const values = s[name];
        if (values.length) summary.append(node("span", " · " + label + "：" + values.map(x => typeof x === "string" ? x : x.institution_id + " / MID " + x.merchant_id).join(" / ")));
      }
      header.append(summary);
      const proof = node("details"), list = node("ul"); proof.append(node("summary", "覆盖与版本信息"));
      proof.append(node("p", "数据截止时间（UTC）：" + v.cutoff_utc), node("p", limitation, "note"));
      for (const [name, value] of [["固定快照", v.snapshot_id], ["数据集摘要", v.dataset_sha256], ["查询摘要", v.query_sha256]]) list.append(node("li", name + "：" + value));
      list.append(node("li", "当前期覆盖：" + (v.coverage.current_complete ? "完整" : "不完整") + " · 对比期覆盖：" + (v.coverage.comparison_complete ? "完整" : "未完整验证")));
      for (const c of v.coverage.cells) list.append(node("li", c.batch_identity.institution_id + " · " + c.batch_identity.business_date + " · " + STATES[c.state] + " · 输入版本 " + (c.input_version_id || "暂不可用")));
      for (const d of v.metric_versions) list.append(node("li", d.kind + " / " + d.version + " · " + d.sha256));
      for (const code of v.coverage.reason_codes) list.append(node("li", reason(code)));
      proof.append(list); header.append(proof); report.append(header);
    }
    function kpis(view, section) {
      const row = node("div", undefined, "kpi-row");
      KPI.forEach((id, i) => {
        const card = node("div", undefined, "kpi " + COLORS[i]);
        card.append(node("div", human("metrics", id, "统计指标") + (i === 3 ? "（分币种）" : ""), "label"));
        const matches = view.kpis.filter(m => m.metric_id === id), values = node("div", undefined, "value");
        if (!matches.length) values.append(node("p", "暂不可用"));
        for (const metric of matches) values.append(node("p", formatMetric(metric, labels)));
        card.append(values); row.append(card);
      }); section.append(row);
    }
    function table(model, section) {
      const scroll = node("div", undefined, "dashboard-table-scroll"), t = node("table"), head = node("thead"), header = node("tr"), body = node("tbody");
      t.append(node("caption", human("modules", model.module_id, "统计明细")));
      for (const label of ["统计期间", ...model.label_fields.map(f => human("fields", f, "统计维度")), "指标", "数值 / 币种", "能力状态"]) {
        const th = node("th", label); th.setAttribute("scope", "col"); header.append(th);
      }
      head.append(header); t.append(head, body);
      if (!model.rows.length) {
        const tr = node("tr"), td = node("td", "当前筛选结果为空；未生成虚构分组或替代零。");
        td.setAttribute("colspan", String(model.label_fields.length + 4)); tr.append(td); body.append(tr);
      }
      for (const r of model.rows) for (const metric of r.metrics) {
        const tr = node("tr");
        for (const value of [period(r.window), ...r.labels, titleMetric(metric), formatMetric(metric, labels), STATES[metric.state]]) tr.append(node("td", value));
        body.append(tr);
      }
      scroll.append(t); section.append(scroll);
    }
    function build(packet) {
      const view = packet.view, report = node("div"); report.id = "dashboard-report";
      metadata(packet, report);
      const nav = node("nav", undefined, "chapter-nav"); nav.setAttribute("aria-label", "分析章节");
      labels.chapters.forEach((chapter, i) => {
        const a = node("a", "一二三四五六七八"[i] + "、" + chapter.title); a.setAttribute("href", "#chapter-" + (i + 1)); nav.append(a);
      }); report.append(nav);
      for (const [i, chapter] of view.chapters.entries()) {
        const section = node("section", undefined, "section"); section.id = "chapter-" + (i + 1); section.setAttribute("data-chapter", String(i + 1));
        section.append(node("h2", "一二三四五六七八"[i] + "、" + labels.chapters[i].title));
        if (i === 0) kpis(view, section);
        const charts = node("div", undefined, "charts-2col");
        for (const id of labels.chapters[i].charts) {
          const slot = node("div"), element = node("div", undefined, "chart" + (id === "chartDay" ? "" : " chart-sm"));
          element.id = id; element.setAttribute("role", "img"); element.setAttribute("aria-label", human("charts", id, "统计图表"));
          slot.append(node("h3", human("charts", id, "统计图表")), element); charts.append(slot);
        }
        section.append(charts);
        for (const module of chapter.modules) {
          section.append(node("h3", human("modules", module.module_id, "统计模块")));
          const reasons = module.capability.reason_codes.map(reason);
          section.append(node("p", STATES[module.capability.state] + (reasons.length ? " · " + reasons.join(" / ") : ""), "dashboard-capability"));
          if (module.capability.required_fields.length) section.append(node("p", "所需字段：" + module.capability.required_fields.map(f => human("fields", f, "待验证字段")).join(" / ")));
          for (const model of view.tables.filter(t => t.module_id === module.module_id)) table(model, section);
        }
        if (i === 2) section.append(node("p", "Apple Pay / Google Pay 钱包分析暂不可用，需要明确的钱包字段；MADA 识别另需批准的 BIN 字典。不从原始支付类型推断钱包。", "note"));
        if (i === 3) section.append(node("p", "BIN6 排名不代表国家或发卡行；脱敏卡组不是唯一物理卡。", "note"));
        if (i === 4) section.append(node("p", "发卡行能力取决于批准的映射与匹配覆盖证据；缺失时保持暂不可用。", "note"));
        if (i === 6) section.append(node("p", limitation, "note"));
        if (i === 7) {
          if (!view.conclusions.length) section.append(node("p", "暂不可用 · 尚无后端事实描述或指标引用。"));
          for (const c of view.conclusions) {
            const item = node("article");
            item.append(node("h3", c.kind === "fact" ? "后端事实引用" : "需要复核的后端引用"), node("p", period(c.window)));
            for (const ref of c.metric_references) item.append(node("p", human("metrics", ref.metric_id, "未命名指标")));
            if (c.limitations.length) item.append(node("p", c.limitations.map(reason).join(" / "), "note"));
            const proof = node("details"); proof.append(node("summary", "结论引用标识"), node("p", c.conclusion_id + " · " + c.metric_references.map(r => r.metric_id + " / " + r.version).join("；")));
            item.append(proof); section.append(item);
          }
        }
        report.append(section);
      }
      return report;
    }
    function render(packet) {
      if (disposed) fail("RENDERER_DISPOSED");
      controller.verifiedPayload(packet); // no second semantic validator or forged partial success
      if (!packet.view.charts.every(c => slotIds.includes(c.chart_id))) fail("INVALID_RENDERER");
      let next;
      try {
        next = build(packet); stage = node("div", undefined, "dashboard-report-stage");
        stage.inert = true; stage.setAttribute("inert", ""); stage.setAttribute("aria-hidden", "true");
        stage.append(next); host.append(stage);
        if (!adapters.charts && !global.echarts && packet.view.charts.some(c => c.state !== "unavailable")) fail("RENDER_PREPARE_FAILED");
        const models = packet.view.charts.map(c => ({...c, title: human("charts", c.chart_id, "统计图表"), reasons: c.reasons.map(reason), series: c.series.map(displaySeries)}));
        chartAPI.renderCharts(next, models);
        current.replaceWith(next); // single commit: labels, header, tables and values move together
      } catch (_) {
        cleanup(next); stage?.remove(); stage = null; fail("RENDER_PREPARE_FAILED");
      }
      const previous = current; current = next;
      try { stage.remove(); } catch (_) { /* detached empty staging cleanup cannot undo commit */ }
      stage = null; cleanup(previous);
      return current;
    }
    function dispose() {
      if (disposed) return;
      disposed = true; cleanup(stage); stage?.remove(); stage = null; cleanup(current); instances.delete(host);
    }
    const renderer = Object.freeze({render, dispose}); instances.set(host, renderer); return renderer;
  }
  function disposeWithin(scope) {
    for (const [host, renderer] of [...instances]) if (scope === host || scope.contains(host)) renderer.dispose();
  }
  const api = Object.freeze({createDashboardRenderer, formatMetric, disposeWithin});
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else global.CardBIDashboardRenderer = api;
})(typeof window === "undefined" ? globalThis : window);
