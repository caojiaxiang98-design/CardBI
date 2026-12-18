# 样品样式交互看板与一键采集 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 交付样品HTML样式的八章主看板、一键采集工作流、币种/通道等联动及一致HTML归档，控制台退为辅助入口。

**Architecture:** 保留本机独立数据域、现有任务/来源账本与固定输入。新增版本化快照聚合数据集及只读分析服务，浏览器只接收同一快照/筛选的完整展示模型。采集和分析构建使用不同的耐久请求，只有显式采集请求能到达既有来源执行链。

**Tech Stack:** 项目现有Python3.14、MySQL8.4/InnoDB/utf8mb4、SQLAlchemy、Alembic、FastAPI、Jinja2、固定版本本地ECharts、最小JS；无新应用框架/消息中间件。

**Spec:** `docs/superpowers/specs/2026-10-26-sample-dashboard-design.md`（2026-10-26已批准），配套ADR-0004。

**执行状态：** 项目负责人于2026-10-26确认计划，2026-10-27继续执行。沿用子任务协作，不另建用户侧chat。

## Global Constraints

- 仅 `local_nonformal`、`127.0.0.1:8091`、`cardbi-v220`；正式采集保持服务端和页面双重禁用。
- 单次采集最多7个日期、14个机构日期单元；冻结2026-08-01至08-07范围保持禁止。
- 来源并发1、默认超时1800秒、失败停止及不自动重采不变。
- 分析日期并集最多31个自然日；完整固定输入可离线组合，不能扩大采集预算。
- 一键同意有效期10分钟；确认须早于同意与plan两个截止时间，过期不自动续授权。
- 金额与比例显示两位小数；计数显示整数；分母为零显示不可计算。
- 全部币种金额分开，卡号不作为真实唯一卡；无钱包/BIN/发卡行/关联证据的模块不可用。
- Web不读取RAW/ODS、Worker凭据、`runtime.dpapi`或CLI登录配置；测试不读取真实历史输入。
- 运行库迁移、既有账号授权改变、真实Worker及来源验收另行批准；此计划仅实施软件和合成验证。
- 原报告内容/CSP不改写；历史无聚合数据集时明确不可交互，不自动重建。
- 复用统一指标实现，JS和模板不计算业务指标；缺失、降级、零和不可用分开。
- 保护工作区既有README、运维说明、启动器修改；不重置、覆盖、不改skill。

## Review Focus

1. 原来筛选过的报告不能当作完整数据集；新筛选不可越过冻结输入范围（Task2/3）。
2. 查询途中清理/过期/新发布不能混用快照；失败保留旧页面并显示旧筛选（Task2/6）。
3. 同MID跨机构、缺失ID、Unicode标签与HTML内容不能越权或形成XSS（Task1/3/6/7）。
4. 点击同意后绑定改变、plan到期、崩溃重启不能自动续授权或新建来源预算（Task5）。
5. 筛选后无匹配并不等于来源没覆盖；缺日、分母零、多币种不能伪装成正常统计（Task1/3/7）。

## 文件及依赖地图

新增目录 `src/cardbi/local_validation/dashboard/`，按contracts/schema/dataset/repository/query/presentation/api/collection/archive分工；
不把整轮代码继续塞进已有千行repository。新增测试同名归属。
迁移仅 `local_migrations/`，正式 `migrations/` 不变。所有命令在 `D:\Projects\CardBI` 使用 `.venv\Scripts\python.exe`。

任务依赖：1→2→3；1→4；2+3→5；3+4+5→6；3+4→7；2至7→8。
Task4可与2/3并行，Task7渲染可与5并行；共同文件由主实现者合并，不能让子任务并发编辑同一文件。
每任务先观察失败测试，再最小实现、通过测试、独立审查；只暂存该任务文件，提交前不夹带既有变更。

---

### Task 1: 锁定看板查询、图表及一键DTO

**Files:** Create `src/cardbi/local_validation/dashboard/__init__.py`、`contracts.py`、`ports.py`；Test `tests/unit/local_validation/dashboard/test_contracts.py`。

**Interfaces:**
- `DashboardScope(window: DateWindow, comparison_window: DateWindow | None, institution_ids: tuple[str,...])`：日期并集≤31；对比等长更早不重叠。
- `DashboardSelection`：scope、payment_channel_ids、owning_channel_ids、merchant_keys（沿用LocalMerchantKey）、currencies、card_types、payment_type_ids、three_ds_tags；各集合排序去重，最多100项。
- `DashboardQuery(snapshot_id: str, selection: DashboardSelection)`；`query_sha256(query) -> str`。
- `ChartSeries`：series_id、label、metric_id、metric_version、currency、points（后端数值字符串）；`ChartModel`：chart_id、kind(line/bar/pie)、state、reasons、categories、series。
- `DashboardView`：snapshot_id、dataset_sha256、query_sha256、scope、coverage、cutoff_utc、metric_versions、kpis、八章modules、15个charts、conclusions；不含敏感key/卡号。
- `CollectionSpec(scope: DashboardScope, accepted_once: bool)`：另验证7天/14单元及冻结范围，不使用31天分析上限放宽来源。
- `CollectionStatus`：request_id、state、submitted_at、consent_expires_at、plan_id/job_id/snapshot_id可空、安全错误；不暴露lease/内部路径。
- 所有DTO不可变、有版本、显式序列化字段allowlist；请求unknown字段/重复key拒绝，沿用现有闭合错误码，不返回任意异常文本。

- [ ] 写 `test_union_31_allowed_32_rejected`、`test_collection_7_allowed_8_rejected`、`test_composite_mid_scope`、`test_query_digest_canonical`：assert边界准确、跨机构MID不同、排序后摘要相同。
- [ ] 运行 `python -m pytest tests/unit/local_validation/dashboard/test_contracts.py -q`，观察缺少DTO导致FAIL。
- [ ] 实现上述DTO、摘要及ports，包含Task2/3/5/7定义的协议签名；保留缺失与空集合语义。
- [ ] 重跑同命令，所有用例PASS；执行Ruff/mypy，提交本任务文件。

### Task 2: 冻结聚合数据集与31天离线组合发布

**Files:** Create dashboard `schema.py`、`dataset.py`、`dataset_repository.py`、`build_service.py`；Create `local_migrations/versions/20261026_l03_dashboard.py`；Modify `schema.py`、`snapshot_repository.py`、`cli.py`（仅集成）；Test `tests/unit/local_validation/dashboard/test_dataset.py`、`tests/integration/local_validation/dashboard/test_dataset_publication.py`、`test_migrations.py`。

**Interfaces:**
- `build_dataset(bundle: FixedInputBundle, scope: DashboardScope, snapshot_id: str) -> DashboardDataset`：Worker认证的固定输入，内部复用DWD/指标及版本化桶；交易数/分币种金额和lineage可对账。
- `DashboardDataset`：版本、独立dashboard snapshot_id、scope、固定input及source snapshot引用、依赖版本、cells、cell_count、规范dataset_sha256。
- `DashboardCell`：设计§6普通维度列+版本化金额桶+成功/失败计数、尝试/成功Decimal金额；不包含masked PAN或group key。
- `DashboardDatasetWriter.publish(dataset: DashboardDataset, expected_revision: int) -> DashboardDatasetReceipt`；`DashboardDatasetReader.hold(snapshot_id: str, actor: Principal) -> AbstractContextManager[DashboardDataset]`。
- `DashboardBuildService.submit(scope: DashboardScope, actor: Principal, key: str) -> DashboardBuildStatus`：只离线读固定输入；31天组合不传入受7天限制的LocalReportSpec。

明确存储：头表 `local_dashboard_dataset`、单元表 `local_dashboard_cell`，另用 `local_dashboard_input`保存精确输入成员与来源快照引用、`local_dashboard_pointer`保存actor/机构/日期范围的CAS发布指针、`local_dashboard_build`保存耐久离线构建请求。
dashboard snapshot与旧report snapshot是独立版本的发布对象，不伪造旧LocalReportEnvelope或放宽其7天来源契约；头表冻结输入/依赖摘要，receipt证明单元内容及发布。源任务发布后可请求对应dashboard离线构建，无额外来源权力。
所有表InnoDB、显式PK/二进制collation；新迁移下接 `20261020_l02`，有任何新证据拒绝downgrade，旧版本数据不改写。
旧报表只作归档/输入引用，不把其TopN当分析数据集。新候选完整写入、摘要和对账完成后才能原子CAS。

- [ ] 写 `test_input_scope_not_filtered_report_rows`、`test_bucket_boundaries_from_fixed_facts`、`test_publication_failure_keeps_prior_pointer`、`test_hold_survives_pointer_change_but_not_expiry`、`test_31_day_offline_build_has_no_source`，断言准确计数/Decimal金额、旧指针保持、过期拒绝、来源spy调用0。
- [ ] 运行单元测试观察FAIL，再实现纯构建与摘要校验；持久层不能信任调用者传入的裸digest或布尔通过值。
- [ ] 在明确隔离、获批的合成MySQL域验证迁移、CAS竞争、重复发布、部分提交恢复、追加写权限、保留期和降级拒绝；不运行会重置既有开发库账号的全套fixture。
- [ ] 发布并读回的全范围指标与统一指标实现逐项相等，篡改任何input/cell/receipt拒绝；迁移和对账PASS后提交。

### Task 3: 只读查询、选项与统一八章投影

**Files:** Create dashboard `query.py`、`query_repository.py`、`presentation.py`、`api.py`；Modify `app.py`、`cli.py`、`ports.py`（集成）；Test `tests/unit/local_validation/dashboard/test_query.py`、`tests/contract/test_local_dashboard_api.py`、`tests/reconciliation/test_dashboard_filters.py`。

**Interfaces:**
- `DashboardQueryService.query(query: DashboardQuery, actor: Principal) -> DashboardView`。
- `DashboardQueryService.options(query: DashboardQuery, dimension: str, after: str | None, limit: int = 50) -> DashboardOptionPage`：当前维度忽略自身选择，其他维度条件生效；保留已选项标签，不静默清空；未知所选值拒绝，不当作全部。
- `DashboardQueryService.status(actor: Principal) -> DashboardStatus`：最新已发布指针和覆盖，来源执行ready字段默认false，Task5接入受认证Worker健康后才可true。
- `POST /api/v1/local-validation/dashboard/query`、`/options`，`GET /status`；沿用session/Host/Origin/CSRF，body≤现有MAX_BODY_BYTES、options每页≤100、游标绑定snapshot/query/维度并验签或摘要认证。
- `POST /analysis-builds`及`GET /analysis-builds/{id}`使用Task2离线构建，不授予来源预算，状态只显示本人和授权机构。

后端合并计数/金额后复用现有指标计算成功率及结论，不平均cell成功率。不得从TopN再筛选。
卡组distinct/行为在无精确非可加证据时明确degraded/unavailable，本轮不新增卡号读取权限。
历史无dataset返回明确缺失原因；仅显式analysis-build请求可构建新快照，不在GET/query中补数据。

- [ ] 写 `test_php_two_channel_and_mid_filter`、`test_topn_after_filter`、`test_zero_match_with_full_coverage`、`test_missing_comparison_not_zero`、`test_zero_denominator_unavailable`、`test_option_cursor_cannot_cross_actor_or_snapshot`，断言数值、币种、覆盖和状态精确一致。
- [ ] 运行上述单元/contract测试观察FAIL；实现有界SQL和纯模型转换，不在API函数里写SQL或公式。
- [ ] spy阻止Runner/subprocess/RAW读取，重复查询/options/status/build poll均为0调用；越权在读cells前拒绝；Unicode/恶意标签只作为文本。
- [ ] 单元、contract、reconciliation及真实最小SELECT身份集成PASS，提交。

### Task 4: 样品外观、十五图位与默认主入口

**Files:** Create `src/cardbi/web/templates/dashboard/base.html`、`index.html`、`_chapter.html`；Create static `dashboard.css`、`dashboard-charts.js`、`vendor/echarts.min.js`、`vendor/echarts.LICENSE`、`vendor/manifest.json`；Modify `local_validation/pages.py`及登录成功导航JS；Test `tests/contract/test_dashboard_pages.py`。

**Interfaces:** `dashboard-charts.js`导出 `renderCharts(root, charts)`、`disposeCharts(root)`；只消费Task1的ChartModel，不计算比率/金额；空数据不伪造0曲线。
新路由 `/local-validation/dashboard`，根路径重定向到此，未登录仍认证。原工作台路径保留，“采集管理”从页头进入。
固定ECharts5.6.0（用户于2026-10-27单独批准，替代有已知tooltip问题的样品5.5.0）本地托管并核对官方分发及license；只允许文本/Canvas渲染，禁用HTML tooltip、raw HTML formatter、任意链接和dataView。
新在线页面CSP只准本地脚本/样式及必要ECharts canvas属性；历史归档CSP不放宽。

- [ ] 写 `test_login_lands_dashboard`、`test_eight_chapters_fifteen_slots`、`test_vendor_is_local`、`test_empty_page_has_no_fake_values`，断言8章/15位、1400px/900px样式边界和正式按钮禁用。
- [ ] 观察FAIL后实现样品页头、KPI、章节、双列图表、表头、黄色说明及折叠lineage；不复制样品交易行或数字。
- [ ] 以合成typed模型检查柱/饼/线图、resize、dispose、不可用占位；桌面1440px与手机390px无横向溢出（宽表允许容器内滚动）。
- [ ] contract及浏览器初始布局PASS后提交。此任务可与2/3并行，仅父实现者整合共享app/cli。

### Task 5: 一次点击的耐久授权与Worker接入

**Files:** Create dashboard `collection.py`、`collection_repository.py`、`health.py`；Create `local_migrations/versions/20261026_l04_collection.py`；Modify dashboard `schema.py`、`api.py`、既有 `worker.py`/`cli.py`（组合）；Test `tests/unit/local_validation/dashboard/test_collection.py`、`tests/integration/local_validation/dashboard/test_collection_recovery.py`。

**Interfaces:**
- `CollectionService.submit(spec: CollectionSpec, actor: Principal, key: str, correlation_id: str) -> CollectionStatus`；`get(request_id: str, actor: Principal) -> CollectionStatus`。
- `CollectionPump.tick(now: datetime) -> bool`：后台预检→保存精确plan→在两个截止时间内原子确认并关联job，全部复用现有Worker授权/fencing/预算检查；HTTP无Runner。
- `WorkerHealth.ready(actor: Principal, now: datetime) -> bool`：后台心跳≤15秒、schema/grants/来源绑定预检通过的同一generation；无法证明即false。Web不可自报ready，不为健康检查启动CLI或读profile内容。
- API：`POST /collect`、`GET /collections/{id}`；状态queued/planning/confirmed/running/succeeded/failed/expired/unknown，均只返回闭合DTO。

新增 `local_collection_request`和`local_dashboard_worker_health`，核心范围/同意/截止/generation/幂等/plan/job/claim为普通列。
迁移l04下接l03。未知确认提交先按原幂等键/plan/job关联查证，不能重新请求plan、换key或新建attempt。
确认完成后10分钟届满不撤销既有job；确认前到期不延长。历史失败/UNKNOWN/绑定变化均退出辅助处理。
来源任务结束后仅提交Task2离线dashboard构建；dashboard构建失败不撤销input或重采来源。

- [ ] 写 `test_double_click_one_request_one_job`、`test_consent_600_seconds_not_extended`、`test_plan_expires_before_consent`、`test_binding_changed_rejects`、`test_confirmed_job_may_wait`、`test_unknown_commit_recovers_same_job`、`test_dead_worker_not_ready`，断言精确状态/关联和每单元launch≤1。
- [ ] 观察FAIL后实现耐久事务、租约恢复及Worker pump组合；独立来源spy证明查询和健康检查不调用源。
- [ ] 合成MySQL+fake CLI证明崩溃点、并发、取消、失败停止、UNKNOWN不续行、7/14/冻结范围、身份撤销以及不存在Web权限提升。
- [ ] 全部用例PASS并由独立审查重点检查授权和预算，提交；不启动安装的真实Worker。

### Task 6: 筛选联动、一键按钮及原子界面更新

**Files:** Create `src/cardbi/web/static/dashboard.js`；Modify dashboard模板和CSS、`local-validation.js`（仅共享会话/软导航适配）；Test `tests/e2e/test_sample_dashboard.py`、`tests/contract/test_dashboard_javascript.py`。

**Interfaces:** JS `createDashboardController(transport)`提供 `query(selection)`、`options(dimension, cursor)`、`collect(spec)`、`reset()`、`acceptPublished(snapshotId)`；使用Task3/5既定API，不复制计划确认逻辑。
会话CSRF只在内存，软导航保留，完整刷新按现有只读限制提示重新建立写会话，不把token塞localStorage。
图表/表格/KPI/结论通过同一个已验证query_sha响应一次替换；AbortController+单调序号丢弃过期响应。
初始未ready不启用采集，用户明确勾选一次性同意后才可点击；提交中固定幂等键，失败结果未知先查原请求。

- [ ] 写浏览器用例：选择PHP和两个通道后8章同scope；慢响应晚返回不覆盖；错误保留旧scope标签；MID跨机构不串；刷新不提交；双击一次POST；新snapshot不支持所选条件时不自动清空。
- [ ] 先观察未实现时FAIL，再实现筛选、分页选项、日期/对比、采集状态和新快照提示。
- [ ] 浏览器拦截并断言筛选/options不调用collect；不得“为了演示”自动POST真实采集。用父进程显式启动合成服务，禁止fixture启动真实Worker。
- [ ] 1440×1000及390px、键盘操作、无错误日志、图表变化与服务端值相等后提交。

### Task 7: 当前筛选的单文件HTML归档

**Files:** Create dashboard `archive.py`、`svg.py`、`archive_repository.py`；Create `web/templates/dashboard/archive.html`；Create `local_migrations/versions/20261026_l05_dashboard_archive.py`；Modify dashboard API/schema及Worker组合；Test `tests/unit/local_validation/dashboard/test_archive.py`、`tests/integration/local_validation/dashboard/test_archive_audit.py`。

**Interfaces:**
- `render_dashboard_archive(view: DashboardView) -> bytes`：内嵌样式与静态SVG及文字表格，不含脚本/网络地址/采集按钮/token。
- `DashboardArchiveService.submit(query: DashboardQuery, actor: Principal, key: str) -> DashboardArchiveStatus`；`download(archive_id: str, actor: Principal, correlation_id: str) -> bytes`。
- API `POST /archives`、`GET /archives/{id}`、`GET /archives/{id}/download`，固定query+dataset+renderer/CSS/模板/图表摘要；下载经CONTROL耐久审计成功才释放bytes。
新 `local_dashboard_archive`表追加l05，kind与旧HTML分开；使用既有受限artifact能力和20MiB HTML上限，不把可执行SVG内容接入静态renderer。

- [ ] 写 `test_archive_equals_selected_dashboard`、`test_offline_has_no_network_or_script`、`test_malicious_labels_escaped`、`test_renderer_upgrade_does_not_rewrite_old_bytes`、`test_audit_failure_releases_no_bytes`、`test_expired_dataset_fails_closed`，断言指标/摘要相等、旧文件字节不变。
- [ ] 观察FAIL后实现冻结单文件及静态图表转换；只做坐标/图形转换，不算指标；所有标签转义，不插入任意HTML/SVG。
- [ ] 用合成真实最小权限角色验证请求/读取/审计，下载、生成、重放均无Runner；离线浏览器断网打开文件图表可见。
- [ ] 旧归档回归及新格式一致性、审计测试PASS后提交。

### Task 8: 统一验收、权限清单与部署交接

**Files:** Create `ops/local-validation/dashboard-grants.sql.example`、`docs/evidence/sample-dashboard-acceptance.md`、`tests/performance/test_dashboard_baseline.py`；Modify `README.md`、`docs/operations/local-nonformal-console.md`、`docs/依赖说明.md`。

**Interfaces:** `run_dashboard_baseline(seed: int = 20261026) -> BenchmarkReport`（测试模块内）：2机构、31天、200000去重交易、≤100000cells、16支付通道、64所属渠道、5000机构MID、3币种；5预热另计、至少30次有效查询，记录冷启动/P95及机器。
grant模板只描述精确新增表/列和角色，默认不执行、不读环境、不包含密码、不reset/revoke既有账号。
测试角色/DDL仅限事先获准的空合成测试域；缺少批准时只collect并明确UNRUN，不擅自建对象。

- [ ] 先写baseline计数/币种对账断言与性能记录结构测试，观察FAIL，再实现生成器/测量；P95>3秒或初始有效内容>5秒记录失败，不改阈值。
- [ ] 执行新的unit/contract/reconciliation和获准MySQL集成/迁移/权限测试，逐项列明命令、数量、跳过和原因；不把pytest收集或历史通过当本次PASS。
- [ ] 运行 `python -m ruff format --check src tests`、`python -m ruff check src tests`、`python -m mypy src`、项目敏感信息扫描及 `git diff --check`；回归旧console/formal隔离/旧报告。
- [ ] 用本轮浏览器验证桌面/手机、15图位、零/缺失/错误、筛选与下载一致；保存证据不含token或真实交易。
- [ ] 独立全差异代码审查并处理所有阻塞问题，更新状态清单：软件已验收/运行迁移未批准/Worker未启动/来源未验收分别说明。
- [ ] 交付启动命令、角色/迁移申请、回滚保留证据步骤；不执行运行库变更、推送、合并或真实采集。

## 计划自检记录

- 设计§1–4对应Task1/4/6；§5–7对应Task1/2/3；§8和12.1对应Task5/6；§9及12.2对应Task7；§10–11及12.3对应Task8。
- 31天分析单独离线build，不通过扩大LocalPolicy完成；7天旧输入/报告和正式迁移兼容。
- 非可加卡组首版缺精确证据就降级；不为凑齐图表私自授予明细权限。
- 新增独立dashboard发布、build/pointer/input、健康和archive表是设计内持久化细化；需在Task2/5/7分别验证事务和权限，不宣称既有部署已具备这些表。
- 所有接口由上述任务定义；共享files合并由主实现者负责，不让子任务各自创造平行API。
- 本计划没有执行测试、安装依赖或修改产品代码；计划审阅通过后再进入实现及其质量门禁。
