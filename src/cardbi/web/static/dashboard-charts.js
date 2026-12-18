(function (root) {
  "use strict";
  const VERSION = "cardbi.dashboard.v1";
  const ids = new Set(["chartDay", "chartHistAmt", "chartHistRate", "chartGrpAmt", "chartGrpPie", "chartGrpRate", "chartMerch", "chartCountry", "chartIssuer", "chartIssuerAvg", "chartIssuerHour", "chartFailPie", "chartFailBar", "chartHour", "chartAmtBucket"]);
  const active = new Map();
  const text = value => typeof value === "string" && value.length <= 4096;
  const numeric = value => value === null || (typeof value === "string" && /^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$/.test(value) && Number.isFinite(Number(value)));
  function valid(chart) {
    if (!chart || chart.version !== VERSION || !ids.has(chart.chart_id) || !["line", "bar", "pie"].includes(chart.kind) || !["available", "degraded", "unavailable"].includes(chart.state)) return false;
    if (!Array.isArray(chart.reasons) || !chart.reasons.every(text) || !Array.isArray(chart.categories) || !chart.categories.every(text) || !Array.isArray(chart.series)) return false;
    if (chart.title !== undefined && !text(chart.title)) return false;
    if (chart.state === "unavailable") return chart.reasons.length > 0 && !chart.categories.length && !chart.series.length;
    if (!chart.categories.length || !chart.series.length || (chart.kind === "pie" && chart.series.length !== 1)) return false;
    if (chart.state === "degraded" && !chart.reasons.length) return false;
    if (chart.state === "available" && chart.reasons.length) return false;
    return new Set(chart.series.map(s => s?.series_id)).size === chart.series.length && chart.series.every(s => s && s.version === VERSION && text(s.series_id) && text(s.label) && text(s.metric_id) && text(s.metric_version) && (s.currency === null || /^[A-Z]{3}$/.test(s.currency)) && Array.isArray(s.points) && s.points.length === chart.categories.length && s.points.every(p => numeric(p) && (chart.state !== "available" || p !== null)));
  }
  function disposeCharts(scope) {
    let failed = false, firstFailure;
    for (const [element, record] of active) {
      if (scope === element || scope.contains(element)) {
        try {
          // Each resource is independent; one failing hook must not retain the
          // other listeners/charts or prevent cleanup of the remaining scope.
          for (const cleanup of [
            () => record.observer?.disconnect(),
            () => root.removeEventListener?.("resize", record.resize),
            () => record.motion?.removeEventListener?.("change", record.change),
            () => record.chart.dispose()
          ]) {
            try { cleanup(); }
            catch (error) { if (!failed) firstFailure = error; failed = true; }
          }
        } finally { active.delete(element); }
      }
    }
    if (failed) throw firstFailure;
  }
  function renderCharts(scope, charts) {
    // Validate the entire incoming set before touching an existing rendering.
    if (!Array.isArray(charts) || charts.length > 15 || !charts.every(valid) || new Set(charts.map(c => c.chart_id)).size !== charts.length) throw new Error("INVALID_CHART_MODEL");
    disposeCharts(scope);
    for (const model of charts) {
      const element = scope.querySelector("#" + model.chart_id);
      if (!element) continue;
      element.replaceChildren();
      if (model.state === "unavailable" || !root.echarts) {
        element.textContent = model.state === "unavailable" ? "暂不可用 · " + model.reasons.join(" / ") : "图表资源暂不可用";
        continue;
      }
      const motion = root.matchMedia?.("(prefers-reduced-motion: reduce)");
      const chart = root.echarts.init(element, null, {renderer: "canvas"});
      const series = model.series.map(s => ({name: s.label + (s.currency ? " · " + s.currency : ""), type: model.kind, data: model.kind === "pie" ? s.points.map((value, i) => ({name: model.categories[i], value})) : s.points, connectNulls: false}));
      const option = {
        color: ["#1761ef", "#10a787", "#efad46", "#8b70d7", "#e35d75"],
        textStyle: {fontFamily: '"Segoe UI", "Microsoft YaHei", sans-serif', fontSize: 12, color: "#64748b"},
        animation: !motion?.matches,
        tooltip: {renderMode: "richText", trigger: "item"},
        legend: {type: "scroll", top: 8, icon: "circle", itemWidth: 8, itemHeight: 8},
        series: series.map(s => ({...s, ...(model.kind === "pie" ? {radius: ["48%", "72%"], center: ["50%", "56%"]} : model.kind === "bar" ? {barMaxWidth: 36} : {symbolSize: 6, lineStyle: {width: 2}})})),
        ...(model.kind === "pie" ? {} : {grid: {containLabel: true, left: 16, right: 20, top: 52, bottom: 16}, xAxis: {type: "category", data: model.categories, axisLine: {lineStyle: {color: "#e2e8f0"}}, axisTick: {show: false}}, yAxis: {type: "value", splitLine: {lineStyle: {type: "dashed", color: "#e8edf5"}}}})
      };
      // Titles and business labels never become ECharts rich-text markup or HTML.
      element.setAttribute("aria-label", (model.title || model.chart_id) + (model.reasons.length ? " · " + model.reasons.join(" / ") : ""));
      const resize = () => chart.resize();
      const change = () => chart.setOption({animation: !motion.matches});
      const observer = root.ResizeObserver ? new root.ResizeObserver(resize) : null;
      observer?.observe(element); root.addEventListener?.("resize", resize);
      motion?.addEventListener?.("change", change);
      active.set(element, {chart, observer, resize, motion, change});
      chart.setOption(option, {notMerge: true});
    }
  }
  root.CardBIDashboard = {renderCharts, disposeCharts};
  if (typeof module !== "undefined" && module.exports) module.exports = root.CardBIDashboard;
})(typeof window === "undefined" ? globalThis : window);
