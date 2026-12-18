# Dashboard options 首页面批量读取 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把一次看板更新的 query + 七个 options 请求收敛为 query + 一次 options-batch，保持样品页面和筛选语义。

**Architecture:** 新增七维首页面只读批次；一次真实 Reader hold、一次 options preparation，逐维复用原投影和 cursor。旧单维接口继续处理 More，静态组合能力控制兼容路径。

**Tech Stack:** 既有 Python/FastAPI/Jinja2/JavaScript/ECharts 5.6.0，无新依赖。

**Spec:** [2026-10-28-dashboard-options-batch-design.md](../specs/2026-10-28-dashboard-options-batch-design.md)

## Global Constraints

- 仅本机非正式验证；正式采集禁用，不启动真实 Worker、不调用来源、不读取 SmartBI 配置。
- 用户已持续授权按推荐方案推进，采用既定子任务协作；本轮不额外要求逐步确认。
- 响应为 `{batch, correlation_id}`；batch 为 `cardbi.dashboard-options-batch.v1`，恰七页、身份一致。
- UI limit=50；API limit 默认50、整数1..100；保留旧 HMAC cursor、More、门控和字段上限。
- capability=false 保持旧路径；声明 true 后出错不自动重发七次；不增加权限、数据库对象或依赖。
- `.git` 受保护，本轮保留工作区修改及审查记录，不执行提交。

## Review Focus

- 批次中某页属于另一个 query/snapshot：整批拒绝，保持旧 dropdown，不影响已接受主 view。
- 某页准备或 Reader 正常退出时授权失效：无任何部分响应。
- 旧服务替身、旧页面缺少能力字段：false 默认，不能调用不存在的新方法。
- More 使用批次返回的 cursor：仍走旧接口，并保持原 limit/context。
- query/reset/401/destroy 与旧响应交错：无陈旧写入、无自动采集或失败 fallback。

## Task 1：后端批次及静态组合能力

Parent 已在现有用户委托内批准本设计与 Task 1 实施；无需新增逐步人工确认。后端独占 Python/template，Euler 独占前端 JS。

**Files:** `src/cardbi/local_validation/dashboard/query.py`、`query_core.py`、`request_models.py`、`api.py`（后面三项同属 dashboard 目录）；静态接线为 `src/cardbi/local_validation/dashboard/runtime_web.py`、`src/cardbi/local_validation/cli.py`、`app.py`、`pages.py`（后面两项同属 local_validation 目录）、`src/cardbi/web/templates/dashboard/index.html`。新增 `tests/unit/local_validation/dashboard/test_options_batch.py`、`tests/contract/test_dashboard_options_batch_api.py`，必要时扩展既有 pages/runtime 测试。

**Interfaces:** `DashboardQueryService.options_batch(query: DashboardQuery, actor: Principal, *, limit: int = 50) -> DashboardOptionsBatch`。service pages 按内部 DIMENSIONS 固定顺序，wire 映射为设计中的七个 singular keys。页面输出独立 `dashboard-read-capabilities` JSON：`{options_batch:boolean}`；不得修改 actions-capabilities 的二键契约。

- [x] 写 `test_batch_matches_seven_single_pages_and_cursors`、`test_batch_uses_one_hold_and_prepare`、`test_batch_exit_failure_has_no_result`，观察新增入口缺失的 RED。
- [x] 提取私有 prepared-options 投影；旧单维入口仍完整 prepare，批次 prepare 一次后复用投影；禁止可跨请求使用的验证 flag/context。
- [x] 实现闭合 DTO/request decoder/POST endpoint 与静态默认 false 接线；真实 compose_web 显式 true。
- [x] 覆盖复合 merchant、Unicode、selected 不在首屏、有效空交集、真实零、limit 0/1/100/101/bool、重复/额外 JSON 键、401/CSRF/Origin/429及 cap=false 兼容。
- [x] 运行新增定向测试及 `test_query.py`、`test_query_service.py`、`test_local_dashboard_api.py`，检查相关文件 Ruff/mypy。已记录实际结果；独立复审已通过，实际合成浏览器集成已通过。

## Task 2：前端批量接受及兼容

**Files:** `src/cardbi/web/static/dashboard-controller.js`、`dashboard.js`、`local-validation.js`；新增 `tests/contract/test_dashboard_options_batch_javascript.py`，必要时扩展既有 controller/javascript 测试。Task 1 独占 Python/template，Task 2 独占 JS，避免并行覆盖。

**Interfaces:** controller 新增 `optionsBatch(limit = 50)`；成功仅一次 `onOptionsBatch`。bridge 读取独立 read-capabilities；缺失为 false、存在但格式非法拒绝。全部页校验后准备七组 DOM/cursors，再统一提交。

- [x] 写 enabled 只发一次 query + 一次 batch、缺页/混合 SHA 不接受、batch 失败无七次 fallback 的 RED。
- [x] 实现整批 abort/sequence/身份验证；query/reset/新快照/401/destroy 撤销旧批次。保留旧 options() 和 More。
- [x] 实现七组 DOM/cursors 的共同准备与提交，失败保留旧 dropdown，旧 query 的 More cursor 不可继续使用；样式、renderer 和 actions 不变。
- [x] 覆盖 readonly 凭据门控、More cursor/limit、旧 capability=false、恶意文本、乱序和取消；运行新增及既有 controller/javascript 定向测试，完成 JS 语法检查和独立复审。

## Task 3：合成页面集成验收

- [x] 仅在隔离合成 ASGI/浏览器中验证 true 与 false 两条路径；无真实环境、CLI、Worker、数据库或凭据。
- [x] 验证实际请求计数、七维筛选和 More、批次失败保持旧选择、正常筛选后 ECharts/KPI/表格同快照；保留 8 章/15 图位及移动宽度布局。
- [x] 确认外部请求、浏览器异常及来源调用为零，所有本轮服务器/浏览器关闭后记录证据。
- [x] 更新功能与验收说明。减少重复读取不等于性能门通过；目标规模性能另行测量。

独立审查：后端 23 项定向测试通过；前端 31 项定向测试及 3 个独立 Node 探针通过，均无 P1/P2 问题。Task 3 实际合成浏览器集成已通过，不据此声明性能达标。

2026-10-28 联合合成 Edge 验收通过：enabled 初始 query1+batch1，legacy 初始 query1+options7；More、选中项保留、畸形末页整批拒绝及主 view 保留、1440/390 布局通过。8 章/15 槽、10 个可用 Canvas；错误/外部请求/SQL/来源/任务调用为零。所有自有浏览器与服务器已关闭。报告记录了脚本启动及注入准备失败，最终通过不代表首次即成功，也不代表真实部署或性能验收。
