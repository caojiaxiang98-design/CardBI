/* Local presentation only. No source calls, business formulas or persisted credentials. */
(function (root) {
  "use strict";
  const API = "/api/v1/local-validation";
  const UI = "/local-validation";
  const terminal = new Set(["succeeded", "failed", "cancelled", "unknown", "timed_out"]);
  const states = {
    queued: "已排队（不证明来源就绪）", running: "执行中", succeeded: "成功，固定快照已生成",
    failed: "执行失败；查看安全原因并申请单元重试", timed_out: "来源超时；不自动重新采集",
    unknown: "效应未知；必须先核对本机效应，禁止直接重试", cancelled: "已取消",
    planned: "尚未预留来源预算", launch_reserved: "一次性预算已预留，未证明来源已执行",
    child_contained: "本机进程已容纳", launched: "来源执行中，暂无线性进度",
    extracted: "来源证据已保存，等待验证", validated: "来源证据已验证"
  };
  const stages = {preflight: "本地预检", collecting: "采集", validating: "验证", input_committing: "输入提交", building: "报告构建", reconciling: "报告对账", publishing: "快照发布"};
  const dispositions = {reuse_input: "复用固定输入", new_source: "新的单次来源启动", retry_source: "人工确认的新单次预算", in_flight: "同单元已有任务", blocked: "历史失败或未知效应，禁止自动启动"};
  const stateText = state => states[state] || "状态暂不可用";
  const pollDelay = (hidden, state) => terminal.has(state) ? null : hidden ? 15000 : 3000;
  const workbenchState = items => items.some(item => ["queued", "running"].includes(item.state)) ? "running" : "succeeded";
  const fields = {payment_channel_id: "payment_channel_ids", owning_channel_id: "owning_channel_ids", merchant: "merchant_keys", currency: "currencies", card_type: "card_types", payment_type_id: "payment_type_ids", three_ds_tag: "three_ds_tags"};
  function dimensionOption(option) {
    const name = fields[option.dimension];
    if (!name) return null;
    if (name === "merchant_keys") return {name, value: JSON.stringify(option.merchant_key), text: option.merchant_key.institution_id + " / MID " + option.merchant_key.merchant_id};
    return {name, value: option.value, text: option.value};
  }
  function retainDimensionSelections(selects) {
    for (const select of selects) {
      // Keep the chosen value AND its label visible even before its page reloads.
      select.replaceChildren(...select.selectedOptions);
      select.disabled = true;
    }
  }
  function renderDimensionOptions(selects, options, makeOption) {
    for (const option of options) {
      const rendered = dimensionOption(option);
      const select = rendered && [...selects].find(item => item.name === rendered.name);
      if (!select) continue;
      if (![...select.options].some(item => item.value === rendered.value)) {
        const entry = makeOption(rendered.text);
        entry.value = rendered.value;
        select.append(entry);
      }
    }
  }
  function planFormBody(form, comparisonEnabled) {
    const institutions = [...form.querySelectorAll('[name="institution_ids"]:checked')].map(input => input.value);
    if (!institutions.length) throw new Error("INSTITUTION_REQUIRED");
    const body = {window: {start: form.elements.start.value, end: form.elements.end.value}, institution_ids: institutions, filters: {}, merchant_keys: []};
    if (comparisonEnabled) body.comparison_window = {start: form.elements.comparison_start.value, end: form.elements.comparison_end.value};
    for (const name of Object.values(fields)) {
      const values = [...form.elements[name].selectedOptions].map(option => option.value);
      if (name === "merchant_keys") body.merchant_keys = values.map(value => JSON.parse(value));
      else body.filters[name] = values;
    }
    return body;
  }
  function recoverableRead(error) {
    if (["AUTHENTICATION_REQUIRED", "UNAUTHORIZED", "REQUEST_REJECTED"].includes(error.message)) return false;
    const status = error.status;
    return status === undefined || status < 400 || status === 408 || status === 429 || status >= 500;
  }
  async function pollRead({read, render, state, lastState, isCurrent, onError, schedule, next}) {
    let value;
    try { value = await read(); }
    catch (error) {
      if (!isCurrent()) return;
      onError(error);
      if (recoverableRead(error) && !terminal.has(lastState)) schedule(next, lastState);
      return;
    }
    if (!isCurrent()) return;
    render(value);
    const nextState = state(value);
    if (!terminal.has(nextState)) schedule(next, nextState);
  }
  const identity = value => {
    if (typeof value !== "string" || !/^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/.test(value)) throw new Error("INVALID_ID");
    return encodeURIComponent(value);
  };

  function createController(request, newKey) {
    let operation = null, planSignature = null, previewKey, confirmKey, confirming = null, previewComplete = false;
    let confirmed = null, dimensionPlan = null, dimensionKey = null, planIdentity = null;
    const reconciled = new Set();
    const c = {plan: null, pendingId: null};
    const accept = (value, action) => {
      if (value.detail?.code === "CONTROL_PENDING") {
        identity(value.detail.request_id);
        c.pendingId = value.detail.request_id;
        operation = action;
        return null;
      }
      c.pendingId = null;
      operation = null;
      return value;
    };
    const loadPlan = async (path, body, key) => {
      const value = accept(await request(path, {method: "POST", body, key}), () => loadPlan(path, body, key));
      if (value) {
        previewComplete = true;
        if (planIdentity !== value.plan_id) { confirmed = null; confirmKey = newKey(); }
        planIdentity = value.plan_id;
        c.plan = value;
        confirmKey ||= newKey();
      }
      return value;
    };
    c.preview = async body => {
      if (c.pendingId) throw new Error("CONTROL_PENDING");
      const signature = JSON.stringify(body);
      if (signature !== planSignature || previewComplete) {
        planSignature = signature;
        previewKey = newKey();
        previewComplete = false;
        confirmKey = null; confirmed = null;
      }
      c.plan = null;
      return loadPlan("/plans", body, previewKey);
    };
    c.resolvePending = async () => {
      if (!c.pendingId || !operation) return null;
      const reply = await request("/control-requests/" + identity(c.pendingId));
      const control = reply.control;
      if (["queued", "processing"].includes(control.state)) return null;
      if (!["completed", "reconciled"].includes(control.state)) {
        c.pendingId = null; operation = null;
        throw new Error(control.safe_error || "CONTROL_" + control.state.toUpperCase());
      }
      const next = operation;
      c.pendingId = null;
      operation = null;
      return next(control);
    };
    c.confirm = () => {
      if (confirmed) return Promise.resolve(confirmed);
      if (confirming) return confirming;
      if (!c.plan || c.pendingId) return Promise.reject(new Error("PLAN_REQUIRED"));
      const {plan_id, digest} = c.plan;
      confirming = request("/jobs", {method: "POST", key: confirmKey,
        body: {plan_id, digest, confirmation: true}}).then(value => {
        confirmed = value; return value;
      }).finally(() => { confirming = null; });
      return confirming;
    };
    c.dimensions = async offset => {
      if (!c.plan || c.pendingId) throw new Error("PLAN_REQUIRED");
      if (dimensionPlan !== c.plan.plan_id) {
        dimensionPlan = c.plan.plan_id;
        dimensionKey = newKey();
      }
      const path = "/dimensions?plan_id=" + identity(dimensionPlan) + "&limit=25&offset=" + offset;
      const load = async () => accept(await request(path, {key: dimensionKey}), load);
      return load();
    };
    c.retry = async (unit, reason, risk) => {
      if (c.pendingId) throw new Error("CONTROL_PENDING");
      if (unit.state === "unknown" && !reconciled.has(unit.attempt_id)) throw new Error("UNKNOWN_REQUIRES_RECONCILE");
      if (!["failed", "timed_out", "cancelled", "unknown"].includes(unit.state)) throw new Error("RETRY_NOT_ALLOWED");
      const body = {reason, remote_risk_accepted: risk, confirmation: true};
      const signature = JSON.stringify([unit.attempt_id, body]);
      if (signature !== planSignature || previewComplete) {
        planSignature = signature; previewKey = newKey(); confirmKey = null; confirmed = null;
        previewComplete = false;
      }
      c.plan = null;
      return loadPlan("/attempts/" + identity(unit.attempt_id) + "/retry-plans", body, previewKey);
    };
    const controls = new Map();
    c.control = async (path, attemptId) => {
      if (c.pendingId) throw new Error("CONTROL_PENDING");
      if (!controls.has(path)) controls.set(path, newKey());
      const reply = await request(path, {method: "POST", body: {}, key: controls.get(path)});
      const finish = control => {
        if (attemptId && control.state === "reconciled") reconciled.add(attemptId);
        return {control};
      };
      if (["queued", "processing"].includes(reply.control.state)) {
        c.pendingId = reply.control.request_id;
        operation = finish;
      } else {
        if (!["completed", "reconciled"].includes(reply.control.state)) throw new Error(reply.control.safe_error || "CONTROL_" + reply.control.state.toUpperCase());
        finish(reply.control);
      }
      return reply;
    };
    c.canRetry = unit => ["failed", "timed_out", "cancelled"].includes(unit.state) || (unit.state === "unknown" && reconciled.has(unit.attempt_id));
    return c;
  }

  if (typeof module !== "undefined" && module.exports) module.exports = {createController, stateText, pollDelay, dimensionOption, workbenchState, retainDimensionSelections, renderDimensionOptions, planFormBody, pollRead};
  if (!root.document) return;
  const document = root.document;
  let csrf = null, timer = null, generation = 0, controller = null, currentJob = null, readsStopped = false;
  let nextDimension = 0, retryUnit = null, busy = false, workbenchStatus = "running";
  let renderedLocation = root.location.pathname + root.location.search;
  let dashboardAssets = null, dashboardPage = null, dashboardActions = null, dashboardShell = null;
  const dashboardCollectionMemory = {value: null}; // request/key metadata only, same-document session
  const dashboardActionsMemory = {value: null};
  function loadDashboardAssets() {
    if (root.CardBIDashboard && root.echarts && root.CardBIDashboardController && root.CardBIDashboardRenderer && root.CardBIDashboardPage && root.CardBIDashboardActions && root.CardBIDashboardShell && root.CardBIDashboardLocalRuns && root.TomSelect) return Promise.resolve();
    if (dashboardAssets) return dashboardAssets;
    const load = name => new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = UI + "/assets/" + name;
      script.onload = resolve;
      script.onerror = () => { script.remove(); reject(new Error("LOCAL_UNAVAILABLE")); };
      document.head.append(script);
    });
    dashboardAssets = (async () => {
      if (!root.TomSelect) await load("vendor/tom-select.min.js");
      if (!root.CardBIDashboardShell) await load("dashboard-shell.js");
      if (!root.echarts) await load("vendor/echarts.min.js");
      if (!root.CardBIDashboard) await load("dashboard-charts.js");
      if (!root.CardBIDashboardController) await load("dashboard-controller.js");
      if (!root.CardBIDashboardRenderer) await load("dashboard-renderer.js");
      if (!root.CardBIDashboardPage) await load("dashboard.js");
      if (!root.CardBIDashboardActions) await load("dashboard-actions.js");
      if (!root.CardBIDashboardLocalRuns) await load("dashboard-local-runs.js");
    })().catch(error => { dashboardAssets = null; throw error; });
    return dashboardAssets;
  }
  function renderDashboard() {
    const target = $("#dashboard-chart-models");
    const labels = $("#dashboard-labels"), host = $("#local-main");
    if (target && labels && root.CardBIDashboardPage) {
      if (!dashboardPage) {
        if (!dashboardShell && root.CardBIDashboardShell) dashboardShell = root.CardBIDashboardShell.createDashboardShell(host);
        const readCapabilities = $("#dashboard-read-capabilities");
        dashboardPage = root.CardBIDashboardPage.createDashboardPage(host, {
          request, canWrite: () => csrf !== null, labels: JSON.parse(labels.textContent), collectionMemory: dashboardCollectionMemory,
          readCapabilities: readCapabilities ? JSON.parse(readCapabilities.textContent) : undefined,
          newKey: () => root.crypto.randomUUID(), onAccepted: () => dashboardActions?.refresh()
        });
        const capabilities = $("#dashboard-actions-capabilities");
        if (capabilities && root.CardBIDashboardActions) dashboardActions = root.CardBIDashboardActions.createDashboardActions(host, {
          request, canWrite: () => csrf !== null, capabilities: JSON.parse(capabilities.textContent), memory: dashboardActionsMemory,
          getAcceptedQuery: () => dashboardPage.getAcceptedQuery(), acceptSnapshot: (id, scope) => dashboardPage.acceptBuiltSnapshot(id, scope),
          newKey: () => root.crypto.randomUUID()
        });
        dashboardPage.mount().catch(showError);
      }
      return;
    }
    if (target) root.CardBIDashboard?.renderCharts($("#local-main"), JSON.parse(target.textContent));
  }
  const $ = selector => document.querySelector(selector);
  const message = text => { const target = $("#local-status"); if (target) target.textContent = text; };
  const errors = {
    PLAN_STALE: "预览已过期或范围发生变化，请重新预览。", PLAN_EXPIRED: "预览已过期，请重新预览。",
    DIMENSIONS_NOT_READY: "该范围的维度尚未就绪，请先生成全范围报告。",
    AUTHENTICATION_REQUIRED: "本机会话已失效，请使用新终端登录码登录。",
    UNAUTHORIZED: "当前会话无权访问此范围。", REQUEST_REJECTED: "同源或会话校验未通过。",
    TIMEOUT: "来源超时；不会自动重采。", CLEANUP_UNKNOWN: "本机清理效应未知，须先核对。",
    CONTROL_PENDING: "已有持久请求处理中；继续查询原请求。", SOURCE_INCOMPLETE: "本地结果暂不可用；再次操作将使用同一确认键。"
  };
  function showError(error) {
    if (["PLAN_STALE", "PLAN_EXPIRED"].includes(error.message) && controller) { controller.plan = null; confirmEnabled(); }
    message(errors[error.message] || "操作未完成，请查看安全错误码：" + (/^[A-Z_]+$/.test(error.message) ? error.message : "LOCAL_UNAVAILABLE"));
  }
  function readError(error) {
    if (!recoverableRead(error)) readsStopped = true;
    showError(error);
  }
  async function request(path, options = {}) {
    const method = options.method || "GET";
    if (method !== "GET" && !csrf) throw new Error("AUTHENTICATION_REQUIRED");
    const headers = {};
    if (options.key) headers["Idempotency-Key"] = options.key;
    if (method !== "GET") { headers["Content-Type"] = "application/json"; headers["X-CSRF-Token"] = csrf; }
    const response = await fetch(API + path, {method, headers, credentials: "same-origin", cache: "no-store", redirect: "error", ...(options.signal ? {signal: options.signal} : {}), ...(method === "GET" ? {} : {body: JSON.stringify(options.body)})});
    let value;
    try { value = await response.json(); }
    catch (error) { error.status = response.status; throw error; }
    if (!response.ok && value.detail?.code !== "CONTROL_PENDING") {
      const error = new Error(value.detail?.code || "LOCAL_UNAVAILABLE");
      error.status = response.status;
      throw error;
    }
    return value;
  }
  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  }
  const link = (text, href) => { const a = node("a", text); a.href = href; return a; };
  function writes() {
    document.querySelectorAll("[data-write]").forEach(button => { button.disabled = !csrf || busy || !!controller?.pendingId; });
    document.querySelectorAll("#plan-form fieldset").forEach(fieldset => { fieldset.disabled = !csrf || busy || !!controller?.pendingId; });
    if ($("#more-dimensions")) $("#more-dimensions").disabled = !csrf || busy || !!controller?.pendingId || !controller?.plan;
    const note = $("#session-note");
    if (note && csrf) note.textContent = "本机会话有效；当前页面内导航保留临时写入凭据。刷新后仅可读取。";
  }
  async function visit(path) {
    const url = new URL(path, root.location.origin);
    if (url.origin !== root.location.origin || !(url.pathname === UI || url.pathname.startsWith(UI + "/"))) throw new Error("INVALID_ID");
    const response = await fetch(url.href, {credentials: "same-origin", cache: "no-store", redirect: "follow"});
    if (!response.ok) throw new Error("LOCAL_UNAVAILABLE");
    const parsed = new DOMParser().parseFromString(await response.text(), "text/html");
    const main = parsed.querySelector("#local-main");
    if (!main) throw new Error("LOCAL_UNAVAILABLE");
    const styles = main.dataset.view === "dashboard" ? ["vendor/tabler.min.css", "vendor/tom-select.min.css", "dashboard.css"] : ["app.css", "local-validation.css"];
    // The fetched CSP does not replace the live document policy. All assets remain
    // same-origin under the original strict policy; no inline scripts/styles.
    if (main.dataset.view === "dashboard") await loadDashboardAssets();
    const stagedStyles = [];
    let incomingStyles;
    try { incomingStyles = await Promise.all(styles.map(name => new Promise((resolve, reject) => {
      const sheet = document.createElement("link"); sheet.rel = "stylesheet";
      sheet.media = "not all";
      stagedStyles.push(sheet);
      sheet.href = UI + "/assets/" + name;
      sheet.onload = () => resolve(sheet);
      sheet.onerror = () => { sheet.remove(); reject(new Error("LOCAL_UNAVAILABLE")); };
      document.head.append(sheet);
    }))); } catch (error) {
      stagedStyles.forEach(sheet => sheet.remove());
      throw error;
    }
    clearTimeout(timer); generation++;
    dashboardActions?.dispose(); dashboardActions = null; dashboardPage?.dispose(); dashboardPage = null;
    dashboardShell?.dispose(); dashboardShell = null;
    root.CardBIDashboardRenderer?.disposeWithin(document.body);
    root.CardBIDashboard?.disposeCharts(document.body);
    incomingStyles.forEach(sheet => { sheet.media = "all"; });
    document.head.querySelectorAll('link[rel="stylesheet"]').forEach(sheet => {
      if (!incomingStyles.includes(sheet) && new URL(sheet.href).pathname.startsWith(UI + "/assets/")) sheet.remove();
    });
    document.body.className = parsed.body.className;
    document.body.replaceChildren(...Array.from(parsed.body.children)
      .filter(element => element.tagName !== "SCRIPT")
      .map(element => document.importNode(element, true)));
    document.title = parsed.title;
    root.history.pushState(null, "", response.url);
    renderedLocation = root.location.pathname + root.location.search;
    initialize();
    renderDashboard();
  }
  async function guarded(action) {
    if (busy) return;
    busy = true; writes();
    try { await action(); } catch (error) { showError(error); }
    finally { busy = false; writes(); confirmEnabled(); }
  }
  function schedule(action, state = "running") {
    clearTimeout(timer);
    const delay = pollDelay(document.hidden, state), own = generation;
    if (delay === null) return;
    timer = setTimeout(async () => {
      if (own !== generation) return;
      try { await action(); } catch (error) { showError(error); }
    }, delay);
  }
  function confirmEnabled() {
    const button = $("#confirm-plan"), consent = $("#consent");
    if (!button || !consent) return;
    const blocked = controller?.plan?.units?.some(unit => ["blocked", "in_flight"].includes(unit.disposition));
    consent.disabled = !csrf || !controller?.plan || !!controller?.pendingId || !!blocked || busy;
    button.disabled = consent.disabled || !consent.checked;
  }
  function renderPlan(plan) {
    const target = $("#plan-summary");
    if (!target) return;
    target.replaceChildren(node("h3", "冻结计划 " + plan.plan_id));
    target.append(node("p", "零来源预览：本次预览来源启动数 0。确认后来源启动单元数 " + plan.source_unit_count + " · 固定超时 " + plan.timeout_seconds + " 秒 · 到期 " + plan.expires_at_utc));
    const spec = plan.spec;
    if (spec) target.append(node("pre", JSON.stringify(spec, null, 2)));
    for (const unit of plan.units) target.append(node("p", unit.key.institution_id + " · " + unit.key.business_date + " · " + (dispositions[unit.disposition] || "暂不可用") + " · 输入 " + (unit.input_version_id ?? "暂不可用") + " · 旧 attempt " + (unit.prior_attempt_id ?? "无") + (unit.safe_error ? " · " + unit.safe_error : "")));
    if ($("#consent")) $("#consent").checked = false;
    confirmEnabled();
  }
  async function pending(done) {
    if (!controller.pendingId) return;
    message("持久请求 " + controller.pendingId + " 处理中；不会提交新键。来源状态未知。");
    const own = generation;
    const step = async () => {
      try {
        const value = await controller.resolvePending();
        if (own !== generation) return;
        if (controller.pendingId) return schedule(step);
        writes(); await done(value);
      } catch (error) {
        if (own !== generation) return;
        showError(error); writes();
        if (controller.pendingId && !["AUTHENTICATION_REQUIRED", "UNAUTHORIZED", "REQUEST_REJECTED"].includes(error.message)) schedule(step);
      }
    };
    schedule(step);
  }
  async function previewDone(plan) {
    if (!plan) return pending(previewDone);
    renderPlan(plan); message("冻结预览已就绪。请检查范围与单元后明确确认。");
    if (!$("#plan-form")) return;
    const coverage = await request("/coverage?plan_id=" + identity(plan.plan_id));
    $("#coverage-summary").textContent = coverage.units.map(unit => unit.key.institution_id + " / " + unit.key.business_date + " / " + unit.state + " / 输入 " + (unit.input_version_id ?? "暂不可用")).join("；");
    nextDimension = 0;
    // The successful plan has revalidated these selections in its fixed scope.
    // Scope changes clear them in the form change handler before any new preview.
    retainDimensionSelections(document.querySelectorAll("#filter-fields select"));
    await loadDimensions();
  }
  async function dimensionsDone(reply) {
    if (!reply) return pending(dimensionsDone);
    $("#dimensions-note").textContent = (reply.complete ? "已验证输入选项。" : "覆盖不完整；仅显示已覆盖输入的选项，其余采集后可选。") + " 输入版本 " + (reply.input_version_ids?.join(" / ") || "暂不可用");
    const selects = document.querySelectorAll("#filter-fields select");
    renderDimensionOptions(selects, reply.options.items, text => node("option", text));
    selects.forEach(select => { select.disabled = !csrf || !select.options.length; });
    nextDimension = reply.options.offset + reply.options.limit;
    $("#more-dimensions").hidden = !reply.options.has_more;
    writes(); confirmEnabled();
  }
  async function loadDimensions() { await dimensionsDone(await controller.dimensions(nextDimension)); }
  function formBody(form) {
    return planFormBody(form, $("#comparison-enabled").checked);
  }
  function actionButton(text, action) {
    const button = node("button", text); button.type = "button"; button.dataset.write = "";
    button.disabled = !csrf; button.addEventListener("click", () => guarded(action)); return button;
  }
  function renderJob(job) {
    currentJob = job;
    $("#job-status").replaceChildren(node("p", stateText(job.state) + " · " + (stages[job.stage] || job.stage)), node("p", job.safe_error || "尚无安全错误码"));
    if (job.cancel_requested) $("#job-status").append(node("p", "取消已申请，等待服务端确认；尚不能证明来源进程已停止。"));
    $("#cancel-job").hidden = terminal.has(job.state) || job.cancel_requested;
    $("#resume-job").hidden = !["failed", "unknown"].includes(job.state);
    $("#job-report").replaceChildren();
    if (job.snapshot_id) $("#job-report").append(link("打开固定报告", UI + "/reports/" + identity(job.snapshot_id)));
    const units = $("#job-units"); units.replaceChildren();
    for (const unit of job.units) {
      const item = node("article");
      item.append(node("h3", unit.key.institution_id + " · " + unit.key.business_date), node("p", stateText(unit.state)), node("p", "单元 " + unit.unit_id + " · attempt " + (unit.attempt_id ?? "暂不可用")), node("p", "固定输入版本 " + (unit.input_version_id ?? "暂不可用")));
      if (unit.attempt_id && ["unknown", "failed", "timed_out", "cancelled"].includes(unit.state)) {
        item.append(actionButton("核对本机效应", async () => {
          await controller.control("/attempts/" + identity(unit.attempt_id) + "/reconcile-local", unit.attempt_id);
          const done = () => { message("本机核对已记录；不证明远端查询已撤销。请重新检查后再申请重试。"); renderJob(currentJob); };
          if (controller.pendingId) await pending(done); else done();
        }));
      }
      if (unit.attempt_id && controller.canRetry(unit)) item.append(actionButton("查看单元重试计划", async () => {
        retryUnit = unit; $("#retry-panel").hidden = false;
        $("#retry-attempt").textContent = "关联旧 attempt：" + unit.attempt_id;
        $("#retry-consent").checked = false; $("#remote-risk").checked = false;
        $("#retry-panel").scrollIntoView({block: "start"});
      }));
      units.append(item);
    }
    $("#job-observation").textContent = "输入已提交单元 " + job.units.filter(unit => unit.input_version_id != null).length + " / " + job.units.length + " · 已验证来源行数暂不可用 · 终态耗时暂不可用";
    writes();
  }
  async function pollJob() {
    if (readsStopped) return;
    const own = generation;
    const target = $("#job-id");
    if (!target) return;
    const path = "/jobs/" + identity(target.dataset.jobId);
    await pollRead({read: () => request(path), render: renderJob, state: job => job.state,
      lastState: currentJob?.state || "running", isCurrent: () => own === generation && !readsStopped,
      onError: readError, next: pollJob,
      schedule: (action, state) => { if (!controller.pendingId) schedule(action, state); }});
  }
  async function pollWorkbench() {
    if (readsStopped) return;
    const target = $("#job-list");
    if (!target) return;
    const own = generation;
    const path = "/jobs?limit=" + target.dataset.limit + "&offset=" + target.dataset.offset;
    await pollRead({read: () => request(path), render: jobs => {
      target.replaceChildren();
      if (!jobs.items.length) target.append(node("p", "尚无本地任务。先查看零来源预览，再明确确认。"));
      for (const job of jobs.items) {
        const item = node("article", undefined, "local-panel");
        item.append(link(job.job_id, UI + "/jobs/" + identity(job.job_id)), node("p", "创建 " + job.created_at_utc + " · " + job.window.start + " — " + job.window.end + " · " + job.institution_ids.join(" / ")),
          node("p", stateText(job.state) + " / " + (stages[job.stage] || job.stage) + " · " + (job.report_only ? "只生成报告" : "采集 + 报告") + " · 终态耗时暂不可用"));
        if (job.snapshot_id) item.append(link("打开固定报告", UI + "/reports/" + identity(job.snapshot_id)));
        target.append(item);
      }
      workbenchStatus = workbenchState(jobs.items);
    }, state: jobs => workbenchState(jobs.items), lastState: workbenchStatus,
      isCurrent: () => own === generation && !readsStopped, onError: readError, schedule, next: pollWorkbench});
  }
  function initialize() {
    const navigation = $(".sidebar nav");
    if (navigation && $("#local-main")?.dataset.view !== "login") {
      const dashboardLink = link("交易分析看板", UI + "/dashboard");
      dashboardLink.className = "nav-item";
      navigation.append(dashboardLink);
    }
    controller = createController(request, () => root.crypto.randomUUID());
    busy = false; currentJob = null; retryUnit = null; workbenchStatus = "running"; readsStopped = false;
    writes();
    const login = $("#login-form");
    if (login) login.addEventListener("submit", event => {
      event.preventDefault();
      guarded(async () => {
        const button = login.querySelector("button"), input = $("#bootstrap-code");
        button.disabled = true;
        const body = new URLSearchParams({bootstrap_code: input.value}); input.value = "";
        try {
          const response = await fetch(API + "/auth/session", {method: "POST", body, credentials: "same-origin", cache: "no-store", redirect: "error"});
          const grant = await response.json();
          if (!response.ok) throw new Error(grant.detail?.code || "AUTHENTICATION_REQUIRED");
          dashboardActions?.dispose(); dashboardActions = null; dashboardPage?.dispose(); dashboardPage = null;
          dashboardActionsMemory.value = null; dashboardCollectionMemory.value = null; csrf = grant.csrf_token; await visit(UI + "/dashboard");
        } finally { body.delete("bootstrap_code"); button.disabled = false; }
      });
    });
    $("#logout")?.addEventListener("click", () => guarded(async () => {
      await request("/auth/logout", {method: "POST", body: {}});
      dashboardActions?.dispose(); dashboardActions = null; dashboardPage?.dispose(); dashboardPage = null;
      csrf = null; dashboardActionsMemory.value = null; dashboardCollectionMemory.value = null; await visit(UI + "/login");
    }));
    const form = $("#plan-form");
    if (form) {
      form.addEventListener("change", event => {
        if (controller.pendingId) return;
        controller.plan = null; confirmEnabled();
        writes();
        if (event.target.id === "comparison-enabled") {
          for (const name of ["comparison_start", "comparison_end"]) {
            form.elements[name].disabled = !event.target.checked;
            form.elements[name].required = event.target.checked;
          }
        }
        if (["start", "end", "institution_ids", "comparison_start", "comparison_end"].includes(event.target.name) || event.target.id === "comparison-enabled") {
          document.querySelectorAll("#filter-fields select").forEach(select => { select.replaceChildren(node("option", "采集后可选")); select.disabled = true; });
          $("#more-dimensions").hidden = true;
          $("#coverage-summary").textContent = "范围已变化，请重新预览。";
        }
      });
      form.addEventListener("submit", event => {
        event.preventDefault(); guarded(async () => {
          const body = formBody(form);
          await previewDone(await controller.preview(body));
        });
      });
      $("#more-dimensions").addEventListener("click", () => guarded(loadDimensions));
    }
    $("#consent")?.addEventListener("change", confirmEnabled);
    $("#confirm-plan")?.addEventListener("click", () => guarded(async () => {
      if (!$("#consent").checked) return;
      const job = await controller.confirm(); await visit(UI + "/jobs/" + identity(job.job_id));
    }));
    if ($("#job-id")) {
      pollJob();
      $("#cancel-job").addEventListener("click", () => guarded(async () => {
        renderJob(await request("/jobs/" + identity(currentJob.job_id) + "/cancel", {method: "POST", body: {}}));
        schedule(pollJob, currentJob.state);
      }));
      $("#resume-job").addEventListener("click", () => guarded(async () => {
        await controller.control("/jobs/" + identity(currentJob.job_id) + "/resume-offline");
        if (controller.pendingId) await pending(pollJob); else await pollJob();
      }));
      $("#retry-preview").addEventListener("click", () => guarded(async () => {
        if (!retryUnit || !$("#retry-consent").checked) throw new Error("CONFIRMATION_REQUIRED");
        await previewDone(await controller.retry(retryUnit, $("#retry-reason").value, $("#remote-risk").checked));
      }));
    }
    if ($("#job-list")) pollWorkbench();
  }
  document.addEventListener("click", event => {
    const anchor = event.target.closest("a");
    if (!anchor || event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || anchor.hasAttribute("download")) return;
    const url = new URL(anchor.href);
    if (url.pathname === root.location.pathname && url.search === root.location.search && url.hash) return;
    if (url.origin === root.location.origin && (url.pathname === UI || url.pathname.startsWith(UI + "/")) && !url.pathname.startsWith(UI + "/assets/")) {
      event.preventDefault(); guarded(() => visit(url.href));
    }
  });
  document.addEventListener("visibilitychange", () => {
    if (readsStopped || controller?.pendingId) return;
    if (currentJob) schedule(pollJob, currentJob.state);
    else if ($("#job-list") && workbenchStatus === "running") schedule(pollWorkbench, workbenchStatus);
  });
  root.addEventListener("popstate", () => {
    // Native chapter/hash history stays in this realm with its memory-only grant.
    // Route/query history still reloads to avoid displaying the wrong page.
    if (root.location.pathname + root.location.search !== renderedLocation) root.location.reload();
  });
  root.addEventListener("pagehide", () => { dashboardActions?.dispose(); dashboardActions = null; dashboardPage?.dispose(); dashboardPage = null; dashboardShell?.dispose(); dashboardShell = null; });
  initialize();
  if ($("#dashboard-chart-models")) loadDashboardAssets().then(renderDashboard).catch(showError);
})(typeof window === "undefined" ? globalThis : window);
