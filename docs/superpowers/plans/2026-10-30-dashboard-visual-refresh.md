# CardBI Dashboard Visual Refresh Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans. Work directly in the user-requested workspace; preserve unrelated changes and do not commit automatically.

**Goal:** Implement the desktop dashboard concept approved by the user, with responsive navigation, compact filters, report-first composition and a separately confirmed collection drawer.

**Architecture:** Preserve FastAPI/Jinja2, existing controller/renderer and exact API contracts. Use locally hosted pinned Tabler CSS and Tom Select with a presentation-only shell adapter. No CLI, database, metrics, session/security policy or automatic collection changes.

**Tech Stack:** Jinja2, existing JavaScript, CSS, ECharts 5.6.0, locally vendored Tabler and Tom Select.

**Spec:** User-approved generated concept `exec-1cc2feb1-b4dd-465e-9c7f-936401c42b3e.png`; `docs/frontend-component-research-20261030.md`; existing sample-dashboard design and project skill.

## Global Constraints

- Preserve all eight chapters, fifteen chart slots, fixed-snapshot semantics, unavailable states and currency separation.
- Keep collection scope independent of analysis; explicit consent and submission only. Formal entry remains disabled.
- No real collection, source calls, Worker startup, runtime schema or credential changes during implementation/QA.
- Asset sources are pinned, checksummed, licensed and same-origin; retain strict CSP.
- No sample curves or fake values in the running app. Empty states intentionally differ from illustrative concept curves.
- Design tokens: background #f5f7fb, white surfaces, navy text, blue #1761ef accent, gray borders, 10px radius, 180–212px desktop sidebar, 360–400px collection drawer. Small screens use an explicit navigation toggle and single-column content.

## Review Focus

- Refresh/read-only session still cannot write; opening drawer must never submit or acquire budget.
- Search-select UI must synchronize atomically replaced options, selected values and inherited fieldset disabled state.
- Drawer closes with Escape and returns focus; keyboard navigation remains usable.
- Long identifiers, unavailable messages and tables must not overflow mobile width.
- Existing accepted report remains unchanged after invalid selection/query failure; no auto-retry.

### Task 1: Approved layout and design system

Files: dashboard/base.html, dashboard/index.html, dashboard.css; contract template tests.

- [x] Add contract assertions for sidebar, compact primary filters, advanced details, hidden collection drawer and retained IDs/eight chapters.
- [x] Observe failure, implement template/CSS layout without changing renderer/controller ownership.
- [x] Verify with `pytest tests/contract/test_dashboard_pages.py` and rendered desktop/mobile inspection.

### Task 2: Presentation-only interactions

Files: new dashboard-shell.js; new focused JavaScript shell tests. Parent wires lifecycle in local-validation.js.

Interface: `CardBIDashboardShell.createDashboardShell(host)` returns `{dispose}`. It handles drawer `#dashboard-collection-drawer`, opener `#dashboard-open-collection`, `[data-close-collection]`, mobile `#dashboard-toggle-nav`, and `select[data-search-select]`. All remain inside `#local-main` for same-document login navigation. No network or collection calls.

- [x] Write failing focused checks for dialog open/close/focus and selection/disabled-state synchronization.
- [x] Implement shell and dispose listeners/observers/widgets on navigation.
- [x] Run offline tests; browser verify select updates and keyboard behavior.

### Task 3: Resources, integration and clear collection validation

Files: pages.py asset allowlist; local-validation.js asset/lifecycle wiring; pinned vendor assets and separate manifest/licenses; dashboard.js field validation; focused contract tests.

- [x] Vendor approved public packages locally, record SHA256/license/source and reject unexpected content.
- [x] Add direct and same-document navigation resource loading, disposal and CSP/asset tests.
- [x] Add RED/GREEN checks that missing institutions/dates produce specific safe guidance without any submitted request; explicitly select sole authorized institution in markup and retain consent reset after user changes scope.
- [x] Run relevant page, controller, renderer, action and navigation contracts plus Ruff/mypy for changed Python.

### Task 4: Browser fidelity and review

- [x] Use a source-free mounted fixture server with real templates/scripts; verify empty and synthetic accepted states separately and clearly label synthetic fixtures.
- [x] Inspect desktop and mobile screenshots, drawer interaction, filter controls, console and request guards; never click real collection against runtime.
- [x] Independent review focused on security invariants, lifecycle and fidelity; fix material findings.
- [x] Report changes, checks, screenshots and any remaining runtime restart requirement. No automatic deploy/process restart.

## Verification outcome

Scoped source-free contracts: 235 passed. After final proxy-select hardening, the directly affected page/shell/navigation/JS suites passed 97 tests. Ruff and focused mypy passed. Browser verification used the actual templates/scripts and an isolated synthetic fixture gateway on loopback 8097: 1280px desktop and 390px mobile, no horizontal overflow, drawer open/Escape/focus return, mobile menu, empty/read-only guards, and channel selection updating the accepted scope and KPIs. Browser console had no relevant warnings/errors. Independent review findings on stylesheet rollback and vendor option-map keys were fixed and rereviewed.

Intentional evidence-driven differences from the illustrative concept: existing four KPI definitions and fifteen chart slots remain; no fabricated summary pie/curves or new metrics were introduced. The date range uses the existing separate start/end fields. No runtime process restart, database/credential changes, Worker start or source collection was performed. Runtime Web must be restarted to load the new asset allowlist.
