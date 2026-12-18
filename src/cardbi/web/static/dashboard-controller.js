/* Pure injected-transport controller. No DOM, HTTP adapter, session or source wiring.
 * transport(path, {method: 'POST', body: object, signal}) resolves a decoded API envelope.
 * query(queryWire) or query(selectionWire, snapshotId) is always explicit.
 * onView({view, selection, query_sha256}) is the sole complete-view acceptance callback.
 * Other optional callbacks: onPending, onError, onOptions, onOptionsBatch, onReset, onSnapshot.
 * initialQuery sets reset scope/snapshot without dispatch; reset clears filters.
 * getState() exposes frozen state. At most 128 snapshot digests are pinned per instance;
 * exceeding this bound fails closed (create a fresh controller for a new session).
 * Digests check response identity/consistency, never authenticate source data.
 */
(function (root) {
  "use strict";
  const V = "cardbi.dashboard.v1", OV = "cardbi.dashboard-options.v1", BV = "cardbi.dashboard-options-batch.v1";
  // Same-realm frozen, fully validated view packets for synchronous DOM consumers.
  // This brand is response-validation provenance, never source/publication authority.
  const verified = new WeakSet();
  function verifiedPayload(packet) { check(verified.has(packet)); return packet; }
  const PREFIX = "/api/v1/local-validation/dashboard/";
  const FILTERS = ["payment_channel_ids", "owning_channel_ids", "currencies", "card_types", "payment_type_ids", "three_ds_tags"];
  const DIMENSIONS = {payment_channel_id: "payment_channel_ids", owning_channel_id: "owning_channel_ids", merchant: "merchant_keys", currency: "currencies", card_type: "card_types", payment_type_id: "payment_type_ids", three_ds_tag: "three_ds_tags"};
  const CHARTS = "chartDay chartHistAmt chartHistRate chartGrpAmt chartGrpPie chartGrpRate chartMerch chartCountry chartIssuer chartIssuerAvg chartIssuerHour chartFailPie chartFailBar chartHour chartAmtBucket".split(" ");
  const LABELS = "business_date institution_id merchant_id card_type payment_type_id three_ds_tag bin6 response_code source_hour currency bucket_label period payment_channel_id owning_channel_id".split(" ");
  // SafeCode wire enum from the approved report-input contract; never render exceptions.
  const CODES = new Set(("INVALID_CONTRACT INVALID_ID INVALID_DIGEST DIGEST_MISMATCH INVALID_TIME INVALID_WINDOW INVALID_MONEY INVALID_COUNT MUTABLE_VALUE DUPLICATE_INPUT DUPLICATE_DEPENDENCY MISSING_EVIDENCE UNQUALIFIED_INPUT TIMEZONE_UNCONFIRMED COVERAGE_INCOMPLETE COMPARISON_INCOMPLETE SOURCE_UNAVAILABLE MAPPING_UNAVAILABLE EVENT_UNAVAILABLE BUCKET_UNAPPROVED RULE_UNAPPROVED ZERO_DENOMINATOR INPUT_MISMATCH MEMBER_MISMATCH CONFLICTING_VERSION RECONCILIATION_FAILED BUILD_FAILED VALIDATION_FAILED PUBLICATION_FAILED PUBLICATION_CONFLICT COMMIT_UNKNOWN NOT_PUBLISHED UNAUTHORIZED LIMIT_UNCONFIGURED LIMIT_EXCEEDED UNKNOWN_DIMENSION PARTIAL_QUARANTINE OBSERVATION_INCOMPLETE").split(" "));
  const ERRORS = new Set(["INVALID_CONTRACT", "LIMIT_EXCEEDED", "UNKNOWN_DIMENSION", "UNAUTHORIZED", "NOT_FOUND", "EXPIRED", "DIGEST_MISMATCH", "SOURCE_UNAVAILABLE", "UNAVAILABLE", "INVALID_CURSOR", "CURSOR_EXPIRED"]);
  const fail = (code = "INVALID_CONTRACT") => { throw Object.assign(new Error(code), {code}); };
  const check = value => { if (!value) fail(); };
  const cp = (a, b) => {
    const x = Array.from(a, c => c.codePointAt(0)), y = Array.from(b, c => c.codePointAt(0));
    for (let i = 0; i < Math.min(x.length, y.length); i++) if (x[i] !== y[i]) return x[i] - y[i];
    return x.length - y.length;
  };
  function text(value, max = 128) {
    check(typeof value === "string" && value.length > 0 && Array.from(value).length <= max && !/[\u0000-\u001f\u007f-\u009f]/u.test(value));
    for (const c of value) check(!(c.codePointAt(0) >= 0xd800 && c.codePointAt(0) <= 0xdfff));
    return value;
  }
  const digest = x => { check(typeof x === "string" && /^[0-9a-f]{64}$/.test(x)); return x; };
  const arr = (x, max = 100) => { check(Array.isArray(x) && x.length <= max); return x; };
  function shape(x, required, optional = []) {
    check(x !== null && typeof x === "object" && !Array.isArray(x));
    check(required.every(k => Object.hasOwn(x, k)) && Object.keys(x).every(k => required.includes(k) || optional.includes(k)));
    return x;
  }
  function version(x, expected = V) { check(x.version === expected); }
  const currency = x => { check(typeof x === "string" && /^[A-Z]{3}$/.test(x)); };
  function unique(items, key = x => x) { check(new Set(items.map(key)).size === items.length); }
  function codes(x) { arr(x).forEach(v => { text(v); check(CODES.has(v)); }); unique(x); }
  function state(x, reasons) {
    check(["available", "degraded", "unavailable"].includes(x)); codes(reasons);
    check(x === "available" ? reasons.length === 0 : reasons.length > 0);
  }
  function day(s) {
    check(typeof s === "string" && /^\d{4}-\d{2}-\d{2}$/.test(s) && s.slice(0, 4) !== "0000");
    const n = Date.parse(s + "T00:00:00Z"); check(Number.isFinite(n) && new Date(n).toISOString().slice(0, 10) === s);
    return n / 86400000;
  }
  function windowValue(w) { shape(w, ["start", "end"]); check(day(w.start) <= day(w.end)); return {start: w.start, end: w.end}; }
  function scopeValue(s, dto = false) {
    shape(s, ["window", "institution_ids", ...(dto ? ["comparison_window", "version"] : [])], dto ? [] : ["comparison_window"]);
    if (dto) version(s);
    const w = windowValue(s.window), comparison = s.comparison_window == null ? null : windowValue(s.comparison_window);
    const length = day(w.end) - day(w.start) + 1;
    check(length * (comparison ? 2 : 1) <= 31);
    if (comparison) check(day(comparison.end) < day(w.start) && day(comparison.end) - day(comparison.start) + 1 === length);
    const institutions = [...new Set(arr(s.institution_ids).map(x => text(x)))].sort(cp);
    check(institutions.length > 0 && institutions.every(i => ["100570000001", "101590000109"].includes(i)));
    return {window: w, comparison_window: comparison, institution_ids: institutions};
  }
  function merchant(x, scope) {
    shape(x, ["institution_id", "merchant_id"]); text(x.institution_id); text(x.merchant_id, 255);
    if (scope) check(scope.institution_ids.includes(x.institution_id));
    return {institution_id: x.institution_id, merchant_id: x.merchant_id};
  }
  function selectionValue(s) {
    shape(s, ["scope"], [...FILTERS, "merchant_keys"]);
    const result = {scope: scopeValue(s.scope)};
    for (const name of FILTERS) {
      result[name] = [...new Set(arr(s[name] === undefined ? [] : s[name]).map(x => text(x)))].sort(cp);
      if (name === "currencies") result[name].forEach(currency);
    }
    const merchants = arr(s.merchant_keys === undefined ? [] : s.merchant_keys).map(x => merchant(x, result.scope));
    const compare = (a, b) => cp(a.institution_id, b.institution_id) || cp(a.merchant_id, b.merchant_id);
    result.merchant_keys = merchants.sort(compare).filter((x, i, xs) => i === 0 || compare(x, xs[i - 1]) !== 0);
    return result;
  }
  function queryValue(q) {
    shape(q, ["snapshot_id", "selection"]);
    const result = {snapshot_id: digest(q.snapshot_id), selection: selectionValue(q.selection)};
    if (new TextEncoder().encode(JSON.stringify(result)).length > 65536) fail("LIMIT_EXCEEDED");
    return result;
  }
  const canonical = x => {
    if (Array.isArray(x)) return "[" + x.map(canonical).join(",") + "]";
    if (x !== null && typeof x === "object") return "{" + Object.keys(x).sort(cp).map(k => JSON.stringify(k) + ":" + canonical(x[k])).join(",") + "}";
    return JSON.stringify(x);
  };
  const same = (a, b) => canonical(a) === canonical(b);
  async function querySHA256(input) {
    const q = queryValue(input);
    const dto = {...q, version: V, selection: {...q.selection, version: V, scope: {...q.selection.scope, version: V}}};
    const hash = await root.crypto.subtle.digest("SHA-256", new TextEncoder().encode(canonical(dto)));
    return Array.from(new Uint8Array(hash), n => n.toString(16).padStart(2, "0")).join("");
  }
  function freeze(x) { if (x && typeof x === "object") { Object.values(x).forEach(freeze); Object.freeze(x); } return x; }
  function copyBounded(x) {
    let nodes = 0, bytes = 0;
    function visit(v, depth) {
      if (++nodes > 100000 || depth > 24) fail("LIMIT_EXCEEDED");
      if (v === null || typeof v === "boolean") return v;
      if (typeof v === "number") { check(Number.isSafeInteger(v)); return v; }
      if (typeof v === "string") {
        check(v.length <= 8192); bytes += new TextEncoder().encode(v).length;
        if (bytes > 2 * 1024 * 1024) fail("LIMIT_EXCEEDED");
        for (const c of v) check(!(c.codePointAt(0) >= 0xd800 && c.codePointAt(0) <= 0xdfff));
        return v;
      }
      check(v && typeof v === "object" && (Array.isArray(v) || Object.getPrototypeOf(v) === Object.prototype || Object.getPrototypeOf(v) === null));
      if (Array.isArray(v)) { arr(v, 10000); return v.map(c => visit(c, depth + 1)); }
      const out = Object.create(null); check(Object.keys(v).length <= 40);
      for (const key of Object.keys(v)) {
        check(key !== "__proto__" && key !== "constructor" && key !== "prototype");
        check(Object.hasOwn(Object.getOwnPropertyDescriptor(v, key), "value"));
        out[key] = visit(v[key], depth + 1);
      }
      return out;
    }
    // Return ordinary JSON records for callback ergonomics after rejecting unsafe values.
    return JSON.parse(JSON.stringify(visit(x, 0)));
  }
  function numeric(x, nullable = true) {
    if (x === null && nullable) return;
    if (typeof x === "number") { check(Number.isSafeInteger(x) && x >= 0); return; }
    check(typeof x === "string" && x.length <= 256 && /^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$/.test(x) && Number.isFinite(Number(x)));
  }
  const metricKey = m => canonical([m.metric_id, m.version, m.currency]);
  const refKey = r => canonical([r.metric_id, r.version]);
  function metric(m, versions) {
    shape(m, ["metric_id", "version", "numerator", "denominator", "value", "currency", "state", "reason_codes"]);
    text(m.metric_id); text(m.version, 64); check(versions.has(refKey(m))); state(m.state, m.reason_codes);
    for (const n of [m.numerator, m.denominator, m.value]) numeric(n);
    if (m.currency !== null) currency(m.currency);
    check(m.state === "unavailable" ? m.value === null : m.value !== null);
    if (m.state !== "unavailable" && m.denominator !== null) check(Number(m.denominator) !== 0);
  }
  function metrics(ms, versions) { arr(ms, 64).forEach(m => metric(m, versions)); unique(ms, metricKey); }
  function references(rs, versions) {
    arr(rs, 64).forEach(r => { shape(r, ["metric_id", "version"]); text(r.metric_id); text(r.version, 64); check(versions.has(refKey(r))); });
    unique(rs, refKey);
  }
  function within(w, scope) {
    windowValue(w); return [scope.window, scope.comparison_window].some(p => p && p.start <= w.start && w.end <= p.end);
  }
  function viewValue(v, q, sha) {
    shape(v, ["snapshot_id", "dataset_sha256", "query_sha256", "scope", "coverage", "cutoff_utc", "metric_versions", "kpis", "chapters", "charts", "conclusions", "tables", "version"]);
    version(v); digest(v.snapshot_id); digest(v.dataset_sha256); digest(v.query_sha256);
    if (v.snapshot_id !== q.snapshot_id || v.query_sha256 !== sha) fail("DIGEST_MISMATCH");
    check(same(scopeValue(v.scope, true), q.selection.scope));
    check(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$/.test(v.cutoff_utc) && Number.isFinite(Date.parse(v.cutoff_utc)));
    day(v.cutoff_utc.slice(0, 10));
    const versions = new Set();
    arr(v.metric_versions, 64).forEach(d => {
      shape(d, ["kind", "version", "sha256"]); text(d.kind); text(d.version, 64); digest(d.sha256);
      check(d.kind.startsWith("metric:")); versions.add(canonical([d.kind.slice(7), d.version]));
    }); unique(v.metric_versions, d => d.kind);
    metrics(v.kpis, versions);
    const coverage = v.coverage;
    shape(coverage, ["cells", "current_complete", "comparison_complete", "continuous", "reason_codes"]);
    for (const name of ["current_complete", "comparison_complete", "continuous"]) check(typeof coverage[name] === "boolean");
    codes(coverage.reason_codes); check(!coverage.continuous || coverage.current_complete);
    check(coverage.current_complete || coverage.reason_codes.length > 0);
    arr(coverage.cells, 62).forEach(c => {
      shape(c, ["batch_identity", "input_version_id", "state", "reason_codes"]);
      shape(c.batch_identity, ["source_resource_id", "institution_id", "business_date"]);
      check(c.batch_identity.source_resource_id === "card_order2.v1");
      check(q.selection.scope.institution_ids.includes(c.batch_identity.institution_id));
      check(within({start: c.batch_identity.business_date, end: c.batch_identity.business_date}, q.selection.scope));
      state(c.state, c.reason_codes); if (c.input_version_id !== null) digest(c.input_version_id); else check(c.state === "unavailable");
    }); unique(coverage.cells, c => canonical(c.batch_identity));
    check(!(coverage.current_complete || coverage.comparison_complete || coverage.continuous) || coverage.cells.length > 0);
    // Check completeness claims against the returned date/institution grid only;
    // this verifies response consistency, not the underlying source receipts.
    const observed = new Set(coverage.cells.filter(c => c.state === "available").map(c => canonical([day(c.batch_identity.business_date), c.batch_identity.institution_id])));
    for (const [w, complete] of [[q.selection.scope.window, coverage.current_complete], [q.selection.scope.comparison_window, coverage.comparison_complete]]) {
      if (!complete) continue;
      check(w !== null);
      for (let date = day(w.start); date <= day(w.end); date++) {
        for (const institution of q.selection.scope.institution_ids) check(observed.has(canonical([date, institution])));
      }
    }
    const modules = new Map();
    check(arr(v.chapters, 8).length === 8);
    v.chapters.forEach((chapter, i) => {
      shape(chapter, ["chapter_id", "title", "modules"]); check(chapter.chapter_id === i + 1); text(chapter.title, 4096);
      arr(chapter.modules, 100).forEach(m => {
        shape(m, ["module_id", "capability", "metric_references", "rows"]); text(m.module_id);
        check(!modules.has(m.module_id)); modules.set(m.module_id, m);
        const c = m.capability; shape(c, ["module_id", "state", "reason_codes", "required_fields"]);
        check(c.module_id === m.module_id); state(c.state, c.reason_codes); arr(c.required_fields).forEach(x => text(x));
        references(m.metric_references, versions); const refs = new Set(m.metric_references.map(refKey));
        arr(m.rows, 1000).forEach(r => {
          shape(r, ["window", "group_by", "dimensions", "metrics"]);
          check(arr(r.group_by).length === 0 && r.dimensions === null && within(r.window, q.selection.scope));
          metrics(r.metrics, versions); check(r.metrics.every(x => refs.has(refKey(x))));
        }); check(c.state !== "unavailable" || m.rows.length === 0);
      });
    });
    check(arr(v.charts, 15).length === 15); unique(v.charts, c => c.chart_id);
    v.charts.forEach(c => {
      shape(c, ["chart_id", "kind", "state", "reasons", "categories", "series", "version"]); version(c);
      check(CHARTS.includes(c.chart_id) && ["line", "bar", "pie"].includes(c.kind)); state(c.state, c.reasons);
      arr(c.categories, 1000).forEach(x => text(x, 4096)); arr(c.series, 100); unique(c.series, s => s.series_id);
      if (c.state === "unavailable") check(c.categories.length === 0 && c.series.length === 0);
      else check(c.categories.length > 0 && c.series.length > 0 && (c.kind !== "pie" || c.series.length === 1));
      c.series.forEach(s => {
        shape(s, ["series_id", "label", "metric_id", "metric_version", "currency", "points", "version"]); version(s);
        for (const id of [s.series_id, s.metric_id, s.metric_version]) { text(id); check(/^[A-Za-z0-9_.:-]{1,128}$/.test(id)); }
        text(s.label, 4096); text(s.metric_version, 64);
        check(versions.has(canonical([s.metric_id, s.metric_version]))); if (s.currency !== null) currency(s.currency);
        check(arr(s.points, 1000).length === c.categories.length);
        s.points.forEach(p => { check(p === null || typeof p === "string"); numeric(p, c.state !== "available"); });
      });
    });
    arr(v.tables, 40); unique(v.tables, t => t.table_id);
    v.tables.forEach(t => {
      shape(t, ["table_id", "module_id", "label_fields", "rows", "version"]); version(t, "cardbi.dashboard-table.v1");
      for (const id of [t.table_id, t.module_id]) { text(id); check(/^[a-z0-9_-]+$/.test(id)); }
      check(modules.has(t.module_id)); check(arr(t.label_fields, 4).length > 0); unique(t.label_fields);
      check(t.label_fields.every(f => LABELS.includes(f)));
      arr(t.rows).forEach(r => {
        shape(r, ["window", "labels", "metrics"]); check(within(r.window, q.selection.scope));
        check(arr(r.labels, 4).length === t.label_fields.length); r.labels.forEach(x => text(x, 255));
        metrics(r.metrics, versions); check(r.metrics.length > 0);
        check(modules.get(t.module_id).rows.some(e => same(e.window, r.window) && same(e.metrics, r.metrics)));
      });
    });
    arr(v.conclusions); unique(v.conclusions, c => c.conclusion_id);
    v.conclusions.forEach(c => {
      shape(c, ["conclusion_id", "kind", "metric_references", "window", "limitations"]); text(c.conclusion_id);
      check(["fact", "needs_review"].includes(c.kind)); references(c.metric_references, versions); check(c.metric_references.length > 0);
      check([q.selection.scope.window, q.selection.scope.comparison_window].some(w => same(w, c.window)));
      codes(c.limitations); check(c.kind !== "needs_review" || c.limitations.length > 0);
      const evidence = new Set([...modules.values()].flatMap(m => m.rows.filter(r => same(r.window, c.window)).flatMap(r => r.metrics.filter(x => x.state !== "unavailable").map(refKey))));
      check(c.metric_references.every(r => evidence.has(refKey(r))));
    });
    return freeze(v);
  }
  function pageValue(p, q, sha, dimension, limit) {
    shape(p, ["version", "snapshot_id", "dataset_sha256", "query_sha256", "dimension", "options", "selected", "next_cursor"]); version(p, OV);
    digest(p.snapshot_id); digest(p.dataset_sha256); digest(p.query_sha256);
    if (p.snapshot_id !== q.snapshot_id || p.query_sha256 !== sha) fail("DIGEST_MISMATCH");
    check(p.dimension === dimension); if (p.next_cursor !== null) text(p.next_cursor, 2048);
    const optionKey = o => canonical(dimension === "merchant" ? o.merchant_key : o.value);
    for (const list of [arr(p.options, limit), arr(p.selected)]) {
      list.forEach(o => {
        shape(o, ["value", "merchant_key", "label"]); text(o.label, 4096);
        if (dimension === "merchant") { check(o.value === null); merchant(o.merchant_key, q.selection.scope); }
        else { text(o.value); check(o.merchant_key === null); if (dimension === "currency") currency(o.value); }
      }); unique(list, optionKey);
    }
    const selected = q.selection[DIMENSIONS[dimension]].map(canonical).sort(cp);
    check(same(p.selected.map(optionKey).sort(cp), selected));
    return freeze(p);
  }
  function createDashboardController(transport, callbacks = {}) {
    check(typeof transport === "function");
    const emit = (name, value) => { if (typeof callbacks[name] === "function") callbacks[name](freeze(value)); };
    const initial = callbacks.initialQuery === undefined ? null : freeze(queryValue(copyBounded(callbacks.initialQuery)));
    let requested = initial, accepted = null, pendingSnapshot = null, sequence = 0, queryAbort = null, queryPending = false, batchRequest = null, destroyed = false;
    const optionRequests = new Map(), pins = new Map();
    function cancelOptions() {
      if (batchRequest) {
        batchRequest.abort.abort(); batchRequest = null;
        emit("onPending", {kind: "optionsBatch", pending: false, cancelled: true});
      }
      for (const [dimension, r] of optionRequests) {
        r.abort.abort(); emit("onPending", {kind: "options", dimension, pending: false, cancelled: true});
      }
      optionRequests.clear();
    }
    function invalidate() {
      sequence++; queryAbort?.abort(); queryAbort = null;
      if (queryPending) {
        queryPending = false; emit("onPending", {kind: "query", pending: false, cancelled: true, selection: requested?.selection ?? null});
      }
      cancelOptions();
    }
    function pin(snapshot, sha) {
      if (pins.has(snapshot) && pins.get(snapshot) !== sha) fail("DIGEST_MISMATCH");
      if (!pins.has(snapshot) && pins.size >= 128) fail("LIMIT_EXCEEDED");
    }
    function remember(snapshot, sha) { pins.set(snapshot, sha); }
    function error(kind, e) {
      if (e?.status === 401) {
        invalidate(); emit("onError", {kind, code: "UNAUTHORIZED", status: 401});
      } else emit("onError", {kind, code: ERRORS.has(e?.code) ? e.code : "REQUEST_FAILED"});
    }
    const getState = () => freeze({requestedSelection: requested?.selection ?? null, requestedSnapshot: requested?.snapshot_id ?? null,
      acceptedSelection: accepted?.selection ?? null, acceptedView: accepted?.view ?? null, pendingSnapshot});
    async function query(selectionOrQuery, snapshotId) {
      if (destroyed) return null;
      invalidate(); const id = sequence; const abort = new AbortController(); queryAbort = abort;
      let q;
      try {
        const input = snapshotId === undefined ? selectionOrQuery : {snapshot_id: snapshotId, selection: selectionOrQuery};
        q = freeze(queryValue(copyBounded(input))); requested = q;
        queryPending = true;
        emit("onPending", {kind: "query", pending: true, selection: q.selection});
        const sha = await querySHA256(q); if (id !== sequence) return null;
        const response = await transport(PREFIX + "query", {method: "POST", body: q, signal: abort.signal});
        if (id !== sequence) return null;
        const envelope = copyBounded(response); shape(envelope, ["view", "correlation_id"]); text(envelope.correlation_id);
        const view = viewValue(envelope.view, q, sha); pin(q.snapshot_id, view.dataset_sha256);
        const next = freeze({view, selection: q.selection, query_sha256: sha});
        verified.add(next);
        remember(q.snapshot_id, view.dataset_sha256);
        emit("onView", next);
        if (id !== sequence) return null;
        accepted = next;
        if (pendingSnapshot === q.snapshot_id) pendingSnapshot = null;
        return next;
      } catch (e) { if (id === sequence) error("query", e); return null; }
      finally {
        if (id === sequence) {
          queryPending = false; emit("onPending", {kind: "query", pending: false, selection: requested?.selection ?? null});
        }
      }
    }
    async function options(dimension, after = null, limit = 50) {
      if (destroyed) return null;
      const id = sequence, q = requested; let record;
      try {
        check(q && Object.hasOwn(DIMENSIONS, dimension)); check(Number.isInteger(limit) && limit >= 1 && limit <= 100);
        if (after !== null) text(after, 2048);
        optionRequests.get(dimension)?.abort.abort(); record = {abort: new AbortController()}; optionRequests.set(dimension, record);
        const current = () => id === sequence && optionRequests.get(dimension) === record;
        emit("onPending", {kind: "options", dimension, pending: true});
        const sha = await querySHA256(q); if (!current()) return null;
        const body = freeze({query: q, dimension, after, limit});
        const response = await transport(PREFIX + "options", {method: "POST", body, signal: record.abort.signal});
        if (!current()) return null;
        const envelope = copyBounded(response); shape(envelope, ["page", "correlation_id"]); text(envelope.correlation_id);
        const page = pageValue(envelope.page, q, sha, dimension, limit); pin(q.snapshot_id, page.dataset_sha256);
        remember(q.snapshot_id, page.dataset_sha256); const result = freeze({page}); emit("onOptions", result); return result;
      } catch (e) { if (id === sequence && (!record || optionRequests.get(dimension) === record)) error("options", e); return null; }
      finally {
        if (record && id === sequence && optionRequests.get(dimension) === record) {
          optionRequests.delete(dimension); emit("onPending", {kind: "options", dimension, pending: false});
        }
      }
    }
    async function optionsBatch(limit = 50) {
      if (destroyed) return null;
      const id = sequence, original = accepted; let record;
      try {
        check(original && !queryPending && requested && requested.snapshot_id === original.view.snapshot_id && same(requested.selection, original.selection));
        check(Number.isInteger(limit) && limit >= 1 && limit <= 100);
        cancelOptions(); record = {abort: new AbortController()}; batchRequest = record;
        const current = () => id === sequence && batchRequest === record && accepted === original && !destroyed;
        const q = freeze({snapshot_id: original.view.snapshot_id, selection: original.selection});
        emit("onPending", {kind: "optionsBatch", pending: true});
        const response = await transport(PREFIX + "options-batch", {method: "POST", body: freeze({query: q, limit}), signal: record.abort.signal});
        if (!current()) return null;
        const envelope = copyBounded(response); shape(envelope, ["batch", "correlation_id"]); text(envelope.correlation_id);
        const batch = envelope.batch;
        shape(batch, ["version", "snapshot_id", "dataset_sha256", "query_sha256", "pages"]); version(batch, BV);
        digest(batch.snapshot_id); digest(batch.dataset_sha256); digest(batch.query_sha256);
        if (batch.snapshot_id !== q.snapshot_id || batch.dataset_sha256 !== original.view.dataset_sha256 || batch.query_sha256 !== original.query_sha256) fail("DIGEST_MISMATCH");
        shape(batch.pages, Object.keys(DIMENSIONS));
        for (const dimension of Object.keys(DIMENSIONS)) {
          const page = pageValue(batch.pages[dimension], q, original.query_sha256, dimension, limit);
          if (page.dataset_sha256 !== batch.dataset_sha256) fail("DIGEST_MISMATCH");
        }
        const result = freeze({batch}); emit("onOptionsBatch", result);
        return current() ? result : null;
      } catch (e) {
        if (id === sequence && (!record || batchRequest === record)) error("optionsBatch", e);
        return null;
      } finally {
        if (record && batchRequest === record) { batchRequest = null; emit("onPending", {kind: "optionsBatch", pending: false}); }
      }
    }
    function reset() {
      invalidate(); const base = initial || requested;
      requested = base ? freeze(queryValue({snapshot_id: base.snapshot_id, selection: {scope: base.selection.scope}})) : null;
      emit("onReset", {selection: requested?.selection ?? null}); return getState();
    }
    function acceptPublished(snapshotId) {
      digest(snapshotId); invalidate(); pendingSnapshot = snapshotId;
      emit("onSnapshot", {snapshot_id: snapshotId}); return getState();
    }
    function destroy() { if (!destroyed) { destroyed = true; invalidate(); } }
    return Object.freeze({query, options, optionsBatch, reset, acceptPublished, destroy, getState});
  }
  const api = Object.freeze({createDashboardController, querySHA256, verifiedPayload});
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.CardBIDashboardController = api;
})(typeof window === "undefined" ? globalThis : window);
