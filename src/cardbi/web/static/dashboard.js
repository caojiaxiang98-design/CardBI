/* Page composition only: reviewed controller/renderer + injected memory-session HTTP.
 * No fetch, token storage, metric arithmetic, source executor or automatic collection.
 * createDashboardPage(host, {request, canWrite, labels, ...}).mount() reads status.
 */
(function (global) {
  "use strict";
  const PREFIX = "/api/v1/local-validation";
  const DIMENSIONS = {payment_channel_id: "payment_channel_ids", owning_channel_id: "owning_channel_ids", merchant: "merchant_keys", currency: "currencies", card_type: "card_types", payment_type_id: "payment_type_ids", three_ds_tag: "three_ds_tags"};
  const TERMINAL = new Set(["succeeded", "failed", "expired", "unknown"]);
  const COLLECTION_STATES = {queued: "已排队", planning: "正在预检", confirmed: "授权已确认", running: "执行中", succeeded: "已完成", failed: "失败，已停止", expired: "授权已过期", unknown: "结果未知，须核对原请求"};
  const COLLECTION_ERRORS = new Set("UNAUTHORIZED AUTHENTICATION_REQUIRED FORMAL_COLLECTION_DISABLED DIMENSIONS_NOT_READY TIMEOUT CLEANUP_UNKNOWN SOURCE_INCOMPLETE SCHEMA_DRIFT QUALITY_FAILED COMMIT_UNKNOWN CANCELLED LEASE_LOST SOURCE_FAILED PLAN_EXPIRED PLAN_STALE RETRY_CONFIRMATION_REQUIRED LIMIT_EXCEEDED".split(" "));
  const VERSION = "cardbi.dashboard.v1";
  const COLLECTION_FIELDS = Object.freeze({
    consent: "请勾选本次一次性来源预算后再确认采集。",
    institutions: "请选择至少一个授权机构；列表中显示编号不代表已选中。",
    start: "请选择采集开始日期。", end: "请选择采集结束日期。",
    date: "请选择有效的采集日期。", order: "结束日期不能早于开始日期。",
    budget: "单次最多采集7天、2个机构，共14个机构日期单元。",
    frozen: "所选范围包含冻结日期 2026-08-01 至 2026-08-07，请调整采集日期。"
  });
  const fail = code => { throw Object.assign(new Error(code), {code}); };
  const check = value => { if (!value) fail("INVALID_CONTRACT"); };
  function object(value, keys) {
    check(value && typeof value === "object" && !Array.isArray(value));
    check(Object.keys(value).length === keys.length && keys.every(k => Object.hasOwn(value, k))); return value;
  }
  const text = (s, max = 128) => { check(typeof s === "string" && s.length > 0 && Array.from(s).length <= max && !/[\u0000-\u001f\u007f-\u009f\ud800-\udfff]/u.test(s)); return s; };
  const digest = s => { check(typeof s === "string" && /^[0-9a-f]{64}$/.test(s)); return s; };
  const identity = s => { text(s); check(/^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/.test(s)); return s; };
  const safeCode = e => {
    const code = e?.code || e?.message;
    return ["UNKNOWN_DIMENSION", "AUTHENTICATION_REQUIRED", "UNAUTHORIZED", "LIMIT_EXCEEDED", "INVALID_CONTRACT", "DIGEST_MISMATCH", "INVALID_CURSOR", "PLAN_STALE", "PLAN_EXPIRED"].includes(code) ? code : "REQUEST_FAILED";
  };
  const errorText = e => {
    const code = safeCode(e);
    if (code === "AUTHENTICATION_REQUIRED" || e?.status === 401) return "会话凭据不可用，请重新登录；保留旧报表，不自动重新授权。";
    if (code === "UNAUTHORIZED") return "请求范围未获授权；保留旧报表及旧范围，请调整分析条件或核对授权。";
    if (code === "UNKNOWN_DIMENSION") return "新条件尚未应用：所选维度不在快照中。保留旧报表及旧范围，请调整条件后重试。";
    return "请求未完成或条件无效；保留旧报表及旧范围，不自动补采或重新提交。";
  };
  function scopeWire(dto) {
    object(dto, ["window", "comparison_window", "institution_ids", "version"]); check(dto.version === VERSION);
    return {window: {...dto.window}, comparison_window: dto.comparison_window === null ? null : {...dto.comparison_window}, institution_ids: [...dto.institution_ids]};
  }
  function createDashboardPage(host, bridge) {
    const controllerAPI = bridge.controller || global.CardBIDashboardController;
    const rendererAPI = bridge.rendererAPI || global.CardBIDashboardRenderer;
    check(host?.ownerDocument && controllerAPI && rendererAPI && typeof bridge.request === "function" && typeof bridge.canWrite === "function");
    const readCapabilities = bridge.readCapabilities === undefined ? {options_batch: false} : object(bridge.readCapabilities, ["options_batch"]);
    check(typeof readCapabilities.options_batch === "boolean");
    const batchEnabled = readCapabilities.options_batch;
    const doc = host.ownerDocument, find = id => host.querySelector("#" + id);
    const analysis = find("dashboard-analysis-form"), collectionForm = find("dashboard-collection-form");
    check(analysis && collectionForm);
    const setTimer = bridge.setTimer || global.setTimeout.bind(global), clearTimer = bridge.clearTimer || global.clearTimeout.bind(global);
    const renderer = rendererAPI.createDashboardRenderer(host, {labels: bridge.labels});
    const bindings = [], cursors = new Map(), optionAppend = new Map(), statusPins = new Map();
    let alive = true, locked = false, statusValue = null, snapshot = null, pendingSnapshot = null, initialScope = null, acceptedQuery = null;
    let statusSequence = 0, statusAbort = null, formSequence = 0, mountPromise = null;
    let attempt = null, previous = null, pollAbort = null, timer = null, pollErrors = 0, pollSequence = 0;
    const freeze = value => { if (value && typeof value === "object") { Object.values(value).forEach(freeze); Object.freeze(value); } return value; };
    function rememberAttempt() {
      if (bridge.collectionMemory) bridge.collectionMemory.value = attempt ? freeze({key: attempt.key, body: attempt.body, state: attempt.state, requestId: attempt.requestId, previous}) : previous ? freeze({previous}) : null;
    }
    const localMode = host.dataset?.localRuns === "true";
    let localRuns = null;
    const writable = () => alive && !locked && bridge.canWrite() === true;
    const ready = () => writable() && statusValue?.worker_ready === true && statusValue?.source_ready === true;
    const note = (id, value) => { if (alive && find(id)) find(id).textContent = value; };
    const listen = (node, event, fn) => { if (node) { node.addEventListener(event, fn); bindings.push(() => node.removeEventListener(event, fn)); } };
    function permissions() {
      if (!alive) return;
      analysis.querySelector("fieldset").disabled = !writable() || snapshot === null;
      if (!localMode) collectionForm.querySelector("fieldset").disabled = !ready() || attempt !== null;
      if (find("dashboard-query")) find("dashboard-query").disabled = !writable() || snapshot === null;
      if (find("dashboard-accept-snapshot")) find("dashboard-accept-snapshot").disabled = !writable() || pendingSnapshot === null;
      if (!localMode) {
      find("collect-dashboard").disabled = !ready() || !collectionForm.elements.collection_consent.checked || attempt !== null;
      find("collect-dashboard").textContent = !ready() ? "一键采集（暂不可用）" : attempt ? "本次采集已提交" : "一键采集";
      if (find("dashboard-new-collection")) {
        find("dashboard-new-collection").hidden = !attempt || !["succeeded", "expired"].includes(attempt.state);
        find("dashboard-new-collection").disabled = !writable() || Boolean(attempt?.busy);
      }
      find("formal-collection").disabled = true;
      if (find("dashboard-recover-collection")) {
        find("dashboard-recover-collection").hidden = attempt?.state !== "unknown";
        find("dashboard-recover-collection").disabled = !writable() || Boolean(attempt?.busy) || (!attempt?.requestId && !ready());
      }
      } else { localRuns?.permissions(); }
      for (const dimension of Object.keys(DIMENSIONS)) {
        const button = find("dashboard-more-" + dimension);
        if (button) button.disabled = !writable() || !cursors.get(dimension);
      }
    }
    function failure(e, target = "analysis-note") {
      if (e?.status === 401 || safeCode(e) === "AUTHENTICATION_REQUIRED") locked = true;
      note(target, target === "collection-note" && Object.hasOwn(COLLECTION_FIELDS, e?.field || "") ? COLLECTION_FIELDS[e.field] : errorText(e)); permissions();
    }
    const selected = select => Array.from(select.selectedOptions, o => o.value);
    function writeScope(scope) {
      analysis.elements.start.value = scope.window.start; analysis.elements.end.value = scope.window.end;
      analysis.elements.comparison_enabled.checked = scope.comparison_window !== null;
      analysis.elements.comparison_start.value = scope.comparison_window?.start || "";
      analysis.elements.comparison_end.value = scope.comparison_window?.end || "";
      const select = analysis.elements.institution_ids;
      for (const id of scope.institution_ids) if (!Array.from(select.options).some(o => o.value === id)) {
        const option = doc.createElement("option"); option.value = id; option.textContent = id; select.append(option);
      }
      for (const option of select.options) option.selected = scope.institution_ids.includes(option.value);
    }
    function selection() {
      const scope = {window: {start: analysis.elements.start.value, end: analysis.elements.end.value}, comparison_window: null, institution_ids: selected(analysis.elements.institution_ids)};
      if (analysis.elements.comparison_enabled.checked) scope.comparison_window = {start: analysis.elements.comparison_start.value, end: analysis.elements.comparison_end.value};
      const result = {scope};
      for (const [dimension, name] of Object.entries(DIMENSIONS)) {
        const values = selected(analysis.elements[name]);
        result[name] = dimension === "merchant" ? values.map(value => JSON.parse(value)) : values;
      }
      return result;
    }
    const optionValue = option => option.merchant_key === null ? option.value : JSON.stringify(option.merchant_key);
    function applyOptions(page) {
      if (!alive) return;
      const select = analysis.elements[DIMENSIONS[page.dimension]], values = new Map();
      for (const option of select.selectedOptions) values.set(option.value, option);
      if (optionAppend.get(page.dimension)) for (const option of select.options) if (!values.has(option.value)) values.set(option.value, option);
      for (const item of [...page.selected, ...page.options]) {
        const value = optionValue(item);
        let option = values.get(value);
        if (!option) { option = doc.createElement("option"); option.value = value; option.textContent = item.label; values.set(value, option); }
        option.selected = page.selected.some(o => optionValue(o) === value);
      }
      select.replaceChildren(...values.values()); cursors.set(page.dimension, page.next_cursor); permissions();
    }
    function applyOptionsBatch(batch) {
      if (!writable()) fail("AUTHENTICATION_REQUIRED");
      // Prepare new detached nodes for ALL dimensions without moving or changing
      // an old option. A failed preparation leaves all seven lists untouched.
      const prepared = Object.keys(DIMENSIONS).map(dimension => {
        const page = batch.pages[dimension], select = analysis.elements[DIMENSIONS[dimension]];
        check(select && typeof select.replaceChildren === "function");
        const values = new Map(), selectedValues = new Set(page.selected.map(optionValue));
        const add = (value, label) => {
          if (values.has(value)) return;
          const option = doc.createElement("option"); option.value = value; option.textContent = label;
          option.selected = selectedValues.has(value); values.set(value, option);
        };
        for (const option of select.selectedOptions) add(option.value, option.textContent);
        for (const item of [...page.selected, ...page.options]) add(optionValue(item), item.label);
        return {dimension, select, nodes: [...values.values()], old: [...select.options], cursor: page.next_cursor};
      });
      const oldCursors = new Map(cursors);
      try {
        for (const item of prepared) item.select.replaceChildren(...item.nodes);
        for (const item of prepared) cursors.set(item.dimension, item.cursor);
        permissions();
      } catch (e) {
        for (const item of prepared) { try { item.select.replaceChildren(...item.old); } catch (_) { /* retain original error */ } }
        cursors.clear(); for (const [dimension, cursor] of oldCursors) cursors.set(dimension, cursor);
        throw e;
      }
    }
    const controller = controllerAPI.createDashboardController(async (path, options) => {
      check([PREFIX + "/dashboard/query", PREFIX + "/dashboard/options", ...(batchEnabled ? [PREFIX + "/dashboard/options-batch"] : [])].includes(path));
      if (!writable()) fail("AUTHENTICATION_REQUIRED");
      try { return await bridge.request(path.slice(PREFIX.length), options); }
      catch (e) { throw Object.assign(new Error(safeCode(e)), {code: safeCode(e), status: e?.status}); }
    }, {
      onView: packet => {
        if (!writable()) fail("AUTHENTICATION_REQUIRED");
        if (statusPins.has(packet.view.snapshot_id) && statusPins.get(packet.view.snapshot_id) !== packet.view.dataset_sha256) fail("DIGEST_MISMATCH");
        renderer.render(packet); // synchronous atomic consumer; failure leaves old state/DOM
        acceptedQuery = freeze({query: {snapshot_id: packet.view.snapshot_id, selection: packet.selection}, query_sha256: packet.query_sha256, dataset_sha256: packet.view.dataset_sha256});
        snapshot = packet.view.snapshot_id;
        if (pendingSnapshot === snapshot) { pendingSnapshot = null; note("dashboard-snapshot-note", "已按现有筛选接受新快照。"); }
        note("analysis-note", "已显示接受的分析范围；后续筛选变更须等待完整查询成功。"); permissions();
        bridge.onAccepted?.();
      },
      onOptions: ({page}) => applyOptions(page),
      onOptionsBatch: ({batch}) => applyOptionsBatch(batch),
      onError: error => { if (alive) failure(error); },
      onPending: event => { if (alive && event.kind === "query" && event.pending) note("analysis-note", "查询中：新条件尚未应用；旧报表仍绑定旧范围。"); },
      onSnapshot: ({snapshot_id}) => { if (alive) { pendingSnapshot = snapshot_id; note("dashboard-snapshot-note", "发现新的已发布快照。保留旧报表；请明确接受后按现有筛选查询。"); permissions(); } },
    });
    async function loadOptions(dimension, more = false) {
      if (!writable() || !snapshot || !Object.hasOwn(DIMENSIONS, dimension)) return null;
      const after = more ? cursors.get(dimension) : null;
      if (more && !after) return null;
      optionAppend.set(dimension, Boolean(after));
      return controller.options(dimension, after, 50);
    }
    async function query(target = snapshot) {
      const own = ++formSequence;
      if (!writable() || !target) { failure({code: "AUTHENTICATION_REQUIRED"}); return null; }
      for (const dimension of Object.keys(DIMENSIONS)) cursors.delete(dimension);
      permissions();
      let result;
      try { result = await controller.query(selection(), target); }
      catch (e) { controller.reset(); failure(e); return null; }
      if (alive && own === formSequence && result) {
        if (batchEnabled) await controller.optionsBatch(50);
        else await Promise.all(Object.keys(DIMENSIONS).map(d => loadOptions(d)));
      }
      return result;
    }
    async function decodeStatus(envelope) {
      object(envelope, ["status", "correlation_id"]); text(envelope.correlation_id);
      const s = object(envelope.status, ["version", "state", "reasons", "snapshot_id", "dataset_sha256", "scope", "coverage", "cutoff_utc", "worker_ready", "source_ready", "formal_enabled"]);
      check(s.version === "cardbi.dashboard-status.v1" && ["available", "unavailable"].includes(s.state));
      check(Array.isArray(s.reasons) && s.reasons.length <= 100 && s.reasons.every(x => typeof x === "string" && /^[A-Z_]+$/.test(x)));
      check(typeof s.worker_ready === "boolean" && typeof s.source_ready === "boolean" && s.formal_enabled === false);
      if (s.state === "unavailable") check(s.reasons.length > 0 && [s.snapshot_id, s.dataset_sha256, s.scope, s.coverage, s.cutoff_utc].every(x => x === null));
      else {
        digest(s.snapshot_id); digest(s.dataset_sha256); check(s.reasons.length === 0);
        const scope = scopeWire(s.scope);
        await controllerAPI.querySHA256({snapshot_id: s.snapshot_id, selection: {scope}}); // reuse approved scope/normalization gate
        object(s.coverage, ["cells", "current_complete", "comparison_complete", "continuous", "reason_codes"]);
        check(Array.isArray(s.coverage.cells) && s.coverage.cells.length <= 62 && typeof s.cutoff_utc === "string" && Number.isFinite(Date.parse(s.cutoff_utc)));
      }
      return s;
    }
    async function refreshStatus() {
      const own = ++statusSequence; statusAbort?.abort(); statusAbort = new AbortController();
      try {
        const response = await bridge.request("/dashboard/status", {method: "GET", signal: statusAbort.signal});
        if (!alive || own !== statusSequence) return null;
        const s = await decodeStatus(response); if (!alive || own !== statusSequence) return null;
        statusValue = s;
        const indicator = find("dashboard-worker-indicator");
        if (indicator) { indicator.textContent = s.worker_ready && s.source_ready ? "Worker 就绪" : "Worker 未就绪"; indicator.setAttribute("data-ready", String(s.worker_ready && s.source_ready)); }
        note("collection-note", s.worker_ready && s.source_ready ? "来源与 Worker 已通过后端就绪检查；仍须明确选择独立采集范围并同意一次性预算。" : (localMode ? "来源或 Worker 尚未就绪；可明确授权排队，实际执行须等待后端就绪。" : "来源或 Worker 尚未就绪，不能提交采集。缺失单元各一次，失败停止；完整输入复用。"));
        if (s.state === "available") {
          if (statusPins.has(s.snapshot_id) && statusPins.get(s.snapshot_id) !== s.dataset_sha256) fail("DIGEST_MISMATCH");
          if (!statusPins.has(s.snapshot_id) && statusPins.size >= 128) fail("LIMIT_EXCEEDED");
          statusPins.set(s.snapshot_id, s.dataset_sha256);
          if (snapshot === null) {
            snapshot = s.snapshot_id; initialScope = scopeWire(s.scope); writeScope(initialScope); permissions();
            if (!localMode && writable()) await query();
            else if (!localMode) note("analysis-note", "已有固定快照；刷新后没有内存写入凭据，请重新登录后执行只读分析 POST。不会自动登录或采集。");
          } else if (snapshot !== s.snapshot_id) controller.acceptPublished(s.snapshot_id);
        } else note("analysis-note", "当前没有可用的固定数据集；旧报表如存在仍保留，不能把缺失覆盖当作零。");
        permissions(); return s;
      } catch (e) {
        if (alive && own === statusSequence) { statusValue = null; failure(e); note("collection-note", "就绪状态不可用，来源采集保持禁用。"); }
        return null;
      }
    }
    async function reset() {
      if (!alive || !initialScope) return null;
      ++formSequence; controller.reset(); writeScope(initialScope);
      for (const name of Object.values(DIMENSIONS)) analysis.elements[name].replaceChildren();
      cursors.clear(); permissions(); note("analysis-note", "分析条件已重置；旧报表仍保留，等待显式查询。");
      return null; // reset itself never POSTs or creates a source budget
    }
    function decodeCollection(envelope) {
      object(envelope, ["collection", "correlation_id"]); text(envelope.correlation_id);
      const c = object(envelope.collection, ["version", "request_id", "state", "submitted_at", "consent_expires_at", "plan_id", "job_id", "snapshot_id", "safe_error"]);
      check(c.version === VERSION && Object.hasOwn(COLLECTION_STATES, c.state)); identity(c.request_id);
      if (attempt.requestId !== null) check(c.request_id === attempt.requestId);
      for (const name of ["plan_id", "job_id"]) if (c[name] !== null) identity(c[name]);
      if (c.snapshot_id !== null) digest(c.snapshot_id);
      check(typeof c.submitted_at === "string" && typeof c.consent_expires_at === "string" && Number.isFinite(Date.parse(c.submitted_at)) && Date.parse(c.consent_expires_at) - Date.parse(c.submitted_at) === 600000);
      check(c.safe_error === null || COLLECTION_ERRORS.has(c.safe_error));
      return c;
    }
    function stopTimer() { if (timer !== null) clearTimer(timer); timer = null; }
    function collectionUnknown(e) {
      if (!alive || !attempt) return;
      attempt.state = "unknown"; stopTimer();
      rememberAttempt();
      note("dashboard-collection-status", "结果未知；保留原幂等键与请求标识，不自动重新提交或新建预算。请明确核对原请求。");
      if (e?.status === 401 || safeCode(e) === "AUTHENTICATION_REQUIRED") locked = true;
      permissions();
    }
    function schedulePoll() {
      stopTimer(); if (!alive || !attempt?.requestId || TERMINAL.has(attempt.state)) return;
      timer = setTimer(async () => { timer = null; await poll(); }, doc.hidden ? 15000 : 3000);
    }
    function acceptCollection(envelope) {
      const c = decodeCollection(envelope); attempt.requestId = c.request_id; attempt.state = c.state; pollErrors = 0;
      rememberAttempt();
      note("dashboard-collection-status", c.safe_error === "RETRY_CONFIRMATION_REQUIRED"
        ? "所选范围已有采集尝试，需要单独确认重试。本次请求已停止，未新增来源调用；这不是授权过期。可查看已导出数据报告（非正式 / 全天完整性未核实）。"
        : COLLECTION_STATES[c.state] + " · 请求 " + c.request_id + " · 授权到期 " + c.consent_expires_at);
      if (c.snapshot_id !== null) controller.acceptPublished(c.snapshot_id);
      schedulePoll(); permissions(); return c;
    }
    async function poll() {
      if (!alive || !attempt?.requestId || TERMINAL.has(attempt.state)) return null;
      const own = ++pollSequence;
      pollAbort?.abort(); pollAbort = new AbortController();
      try {
        const response = await bridge.request("/dashboard/collections/" + encodeURIComponent(attempt.requestId), {method: "GET", signal: pollAbort.signal});
        if (!alive || own !== pollSequence) return null;
        return acceptCollection(response);
      } catch (e) {
        if (alive && own === pollSequence) {
          if ([401, 403, 404].includes(e?.status) || ++pollErrors >= 3) collectionUnknown(e);
          else { note("dashboard-collection-status", "进度读取暂不可用；仅重查原请求，不重新采集。"); schedulePoll(); }
        }
        return null;
      }
    }
    function collectBody() {
      const requireField = (valid, field) => { if (!valid) throw Object.assign(new Error("INVALID_CONTRACT"), {code: "INVALID_CONTRACT", field}); };
      requireField(collectionForm.elements.collection_consent.checked === true, "consent");
      const start = collectionForm.elements.collection_start.value, end = collectionForm.elements.collection_end.value;
      const institutions = [...new Set(selected(collectionForm.elements.collection_institution_ids))];
      requireField(institutions.length >= 1, "institutions");
      requireField(Boolean(start), "start"); requireField(Boolean(end), "end");
      const date = value => { requireField(/^\d{4}-\d{2}-\d{2}$/.test(value), "date"); const n = Date.parse(value + "T00:00:00Z"); requireField(Number.isFinite(n) && new Date(n).toISOString().slice(0, 10) === value, "date"); return n / 86400000; };
      const days = date(end) - date(start) + 1;
      requireField(days >= 1, "order");
      requireField(days <= 7 && institutions.length <= 2 && days * institutions.length <= 14, "budget");
      requireField(!(start <= "2026-08-07" && end >= "2026-08-01"), "frozen");
      return {scope: {window: {start, end}, comparison_window: null, institution_ids: institutions}, accepted_once: true};
    }
    async function sendCollection() {
      if (attempt.busy) return attempt.busy;
      attempt.state = "submitting";
      rememberAttempt();
      const work = Promise.resolve().then(async () => {
        try {
          const response = await bridge.request("/dashboard/collect", {method: "POST", body: attempt.body, key: attempt.key, signal: attempt.abort.signal});
          if (!alive) return null;
          return acceptCollection(response);
        } catch (e) { collectionUnknown(e); return null; }
        finally { if (attempt) attempt.busy = null; permissions(); }
      });
      attempt.busy = work; permissions(); return work;
    }
    async function submitCollection() {
      if (localMode) return null;
      if (!ready()) { note("collection-note", "没有写入凭据或可信就绪信息；采集保持禁用。"); return null; }
      if (attempt) return attempt.busy || null;
      try {
        const body = collectBody(), key = (bridge.newKey || (() => global.crypto.randomUUID()))(); text(key);
        attempt = {key, body: freeze(body), state: "submitting", requestId: null, busy: null, abort: new AbortController()};
        return await sendCollection();
      } catch (e) { failure(e, "collection-note"); return null; }
    }
    async function recoverCollection() {
      if (localMode) return null;
      if (!writable() || !attempt || attempt.state !== "unknown" || attempt.busy) return null;
      if (attempt.requestId) { attempt.state = "running"; return poll(); }
      if (!ready()) return null;
      return sendCollection(); // exact same body/key; only this explicit action retries POST
    }
    function newCollection() {
      if (localMode) return;
      if (!writable() || !attempt || attempt.busy || !["succeeded", "expired"].includes(attempt.state)) return;
      previous = freeze({requestId: attempt.requestId, state: attempt.state, status: find("dashboard-collection-status").textContent});
      note("dashboard-previous-collection", "上一独立请求：" + previous.status);
      ++pollSequence; pollAbort?.abort(); stopTimer(); attempt = null;
      collectionForm.elements.collection_consent.checked = false;
      rememberAttempt(); permissions(); // no POST/key allocation; original durable request remains intact
    }
    const acceptSnapshot = () => pendingSnapshot === null ? Promise.resolve(null) : query(pendingSnapshot);
    async function acceptBuiltSnapshot(identity, scope) {
      if (!writable()) return null;
      digest(identity); const raw = scopeWire(scope);
      await controllerAPI.querySHA256({snapshot_id: identity, selection: {scope: raw}});
      if (!writable()) return null;
      writeScope(raw); // dimensions stay selected; failed query retains old accepted view/query
      return query(identity);
    }
    const getAcceptedQuery = () => acceptedQuery;
    const getState = () => ({acceptedQuerySHA: controller.getState().acceptedView?.query_sha256 ?? null, pendingSnapshot,
      collection: attempt ? {state: attempt.state, request_id: attempt.requestId} : null});
    const mount = () => { if (!alive) return Promise.resolve(null); if (!mountPromise) mountPromise = localMode ? Promise.all([refreshStatus(), localRuns?.mount() || Promise.resolve(null)]) : refreshStatus(); return mountPromise; };
    function dispose() {
      if (!alive) return;
      localRuns?.dispose();
      rememberAttempt();
      alive = false; ++statusSequence; ++formSequence; ++pollSequence; statusAbort?.abort(); pollAbort?.abort(); attempt?.abort.abort(); stopTimer();
      for (const remove of bindings) remove(); controller.destroy ? controller.destroy() : controller.reset(); renderer.dispose();
    }
    listen(analysis, "submit", event => { event.preventDefault(); return query(); });
    listen(analysis, "change", () => query());
    listen(analysis, "reset", event => { event.preventDefault(); return reset(); });
    listen(collectionForm, "submit", event => { event.preventDefault(); });
    if (!localMode) listen(collectionForm, "change", event => { if (event.target !== collectionForm.elements.collection_consent) collectionForm.elements.collection_consent.checked = false; permissions(); });
    listen(find("collect-dashboard"), "click", () => submitCollection());
    listen(find("dashboard-recover-collection"), "click", () => recoverCollection());
    listen(find("dashboard-new-collection"), "click", () => newCollection());
    listen(find("dashboard-refresh-status"), "click", () => refreshStatus());
    listen(find("dashboard-accept-snapshot"), "click", () => acceptSnapshot());
    for (const dimension of Object.keys(DIMENSIONS)) listen(find("dashboard-more-" + dimension), "click", () => loadOptions(dimension, true));
    listen(doc, "visibilitychange", () => { if (attempt && !TERMINAL.has(attempt.state)) schedulePoll(); });
    const cached = localMode ? null : bridge.collectionMemory?.value;
    previous = cached?.previous || null;
    if (previous) { note("dashboard-collection-status", previous.status); note("dashboard-previous-collection", "上一独立请求：" + previous.status); }
    if (cached?.key) {
      text(cached.key); if (cached.requestId !== null) identity(cached.requestId);
      attempt = {key: cached.key, body: cached.body, requestId: cached.requestId, state: TERMINAL.has(cached.state) ? cached.state : "unknown", busy: null, abort: new AbortController()};
      note("dashboard-collection-status", "保留本次登录中的原采集授权。请核对原请求；不会自动重新提交或生成新预算。");
      rememberAttempt();
    }
    if (localMode && global.CardBIDashboardLocalRuns) localRuns = global.CardBIDashboardLocalRuns.create(host, bridge);
    permissions();
    return Object.freeze({mount, query, loadOptions, reset, refreshStatus, acceptSnapshot, acceptBuiltSnapshot, getAcceptedQuery, submitCollection, recoverCollection, newCollection, dispose, getState});
  }
  const api = Object.freeze({createDashboardPage});
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else global.CardBIDashboardPage = api;
})(typeof window === "undefined" ? globalThis : window);
