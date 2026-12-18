# 本机非正式采集与报告控制台 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让用户在本机页面确认采集任务、按日期/机构/通道等条件生成明确标注“非正式验证”的可信报告。

**Architecture:** 独立 loopback 控制台 + MySQL 持久化队列 + 单来源 Worker + 隔离本地数据域。
复用既有纯校验、去重、固定输入分析和八章展示，不复用正式来源/资格/发布权限，不修改个人探针职责。

**Tech Stack:** 项目既有 Python 3.14、FastAPI、Jinja2、最小 JS/ECharts、SQLAlchemy/Alembic、MySQL 8.4；Windows Job Object。

**Spec:** [2026-10-19-local-nonformal-console-design.md](../specs/2026-10-19-local-nonformal-console-design.md)

**Status:** 项目负责人于 2026-10-19 批准设计和开发计划，并选择继续子任务协作，现开始实施。
仅本机非正式验证控制台，正式采集保持禁用，不自动发起真实采集。
实际进度、评审及边界裁决记录在本计划独立 SDD 账本；本文件勾选项不是预先完成声明。

## Global Constraints

- 首版模式固定 `local_nonformal`；账号固定 `cardbi-v220`；正式采集前后端禁用。
- 控制台仅监听 `127.0.0.1:8091`，独立会话和同源写入保护，不匿名开放管理员。
- 来源固定 card_order2.v1，机构白名单 AUB/SwiftPass；北京时间单机构单日，显式 `--limit 0`。
- 当前/对比日期并集最多 7 天、最多 14 单元；禁止今天/未来及 2026-08-01—07 冻结日期。
- 来源并发固定 1，每次确认每个缺失单元 1 次预算，无自动来源重试；历史失败也不能靠新建 job 绕过确认。
- 默认超时 1,800 秒，配置范围 60–3,600 秒；心跳 5 秒、lease 30 秒，超时/取消优先于退出码 0。
- 预览有效期 10 分钟；队列上限 20；单来源文件 256 MiB、存储 10 GiB、HTML 20 MiB。
- 本地 RAW/ODS/报告保留 30 天、metadata/脱敏审计 180 天；到期后按依赖闭包清理，保留来源预算 tombstone。
- 仅 HTML 页面与 HTML 下载；本地 PDF/CSV/逐笔导出、周期调度及 LAN 部署不在首版。
- 独立注入的 local schema/账号/存储根；不放宽 formal CHECK/qualification、不开启 allow_synthetic 处理真实数据。
- 所有实现遵循项目 skill。真实数据不作为测试夹具；自动测试仅 fake CLI + 隔离 MySQL，不调用真实 SmartBI。
- 只读预检不是登录/来源能力证明；不得读取/复制/解密 profile 内容或回退 default。
- 不修改 `.agents/skills`、不执行 ignored 历史临时脚本作为产品后台，不推送远端或修改其他项目。

## Review Focus

1. 双击确认、代理重发和两个报告同时缺同一天，必须来源最多启动一次；Task 2/7/8 覆盖。
2. 来源超时却退出码 0、输出晚到、父进程退出但子进程存活，不能成功或自动重发；Task 4 覆盖。
3. 缺日/筛选后空集合/商户空 ID/跨机构同 MID，不能伪零或越权；Task 1/5/6/8 覆盖。
4. 浏览器关闭、Worker 崩溃、DB 提交失联和 lease 过期，不能丢任务或重启来源；Task 2/4/7 覆盖。
5. 真数据被标 synthetic、本地模式混入正式仓储/HTML、profile 改绑后静默复用，必须失败关闭；Task 1/3/6/10 覆盖。

## 分轮交付与任务依赖

| 轮次 | 任务 | 可验收交付 |
| --- | --- | --- |
| R0 | 文档审阅 | 批准 ADR、设计和计划；未批准不实施 |
| R1 | 1–3 | 明确本地契约、持久化及安全配置；不能发真实来源请求 |
| R2 | 4–5 | 合成单次来源、校验和本地输入提交链路 |
| R3 | 6–7 | 本地快照、复用与可靠任务编排 |
| R4 | 8–9 | 认证 API 与可操作任务控制台 |
| R5 | 10 | 统一验收、运维/部署手册及受控部署申请 |

每个任务一个实现/定向评审门禁；发现问题回到所属任务，不反复启动整套独立大评审。
建议沿用子任务协作：Task 1 接口冻结后 2/3 可独立；其他工作依赖明确后才并行，
数据库迁移/真实 SQL 验证/提交由主任务串行控制，避免共享状态冲突。

## 文件职责图

```text
src/cardbi/local_validation/
  contracts.py, policy.py, ports.py       本地 DTO、状态、固定策略、协议
  settings.py, storage.py               环境配置与受限文件/制品/profile 元数据边界
  schema.py, repository.py              独立 MySQL metadata、任务/账本事务
  input_repository.py                  本地 ODS/input 版本和精确成员
  snapshot_repository.py               本地构建阶段、freeze、CAS 指针
  source.py, process.py                 固定来源命令、一次性受控进程
  ingestion.py                         本地证据、校验/去重/映射
  report_builder.py, rendering.py       固定输入分析、envelope、带标记 HTML
  planning.py, coordinator.py           零来源预览、复用/预算/编排
  recovery.py, worker.py                只离线恢复、领取/心跳/取消
  security.py, api.py, app.py, cli.py    本机身份、API、独立 ASGI 与命令入口
local_migrations/                       独立 Alembic，不污染正式迁移
src/cardbi/web/templates/local_validation/ 和 static/local-validation.*
```

按职责拆文件，不把所有流程塞入 app.py；纯报告/指标层不依赖 FastAPI 或 subprocess。
允许提取已有私有纯 helper 为受测 public 接口，但禁止顺带大规模重构。

---

### Task 1：本地模式、策略和跨任务契约

**Files:**
- Create: `src/cardbi/local_validation/__init__.py`, `contracts.py`, `policy.py`, `ports.py`
- Modify: `src/cardbi/contracts/report_input.py`, `src/cardbi/reporting/build_pipeline.py`, `src/cardbi/reporting/snapshot_repository.py`
- Test: `tests/unit/local_validation/test_contracts.py`, `test_policy.py`
- Test: `tests/contract/test_local_formal_isolation.py`
- Create: `tests/helpers/local_validation.py`（全部显式 synthetic fixtures）

**Interfaces:**
- Produces: `LocalPolicy`（全部 Global Constraints 的默认值/上限、account_key、mode、formal_enabled）。
- Produces: `LocalReportSpec`（current/comparison windows、institutions、既有 typed ReportFilters）。
- Produces: `LocalPlan`, `LocalJob`, `LocalUnit`, `LocalAttempt`, `LocalInputReceipt`, `LocalCleanupProof`,
  `LocalSourceEvidence`, `LocalReportEnvelope`（字段及来源见 spec §§6–12，全部 frozen typed DTO）。
- Produces: `LocalRetryReason` 闭合枚举 ACCOUNT_CONFIRMED / TIMEOUT_POLICY_CHANGED / OPERATOR_REVIEWED；不接收任意原因正文。
- Produces: `LocalJobRepository`, `LocalInputRepository`, `LocalSnapshotRepository`, `LocalSourceRunner`
  协议；所有时间 UTC、金额 Decimal、opaque ID 字符串，public DTO 不含敏感值。
- `LocalJobRepository` 对外方法在 Task 2 列出；其余协议按 Task 4–7 的签名定义，不留任意 kwargs 通道。

- [ ] **Step 1: 写失败测试**：`test_policy_is_fixed_local`、`test_scope_bounds_and_frozen_days`、
  `test_filters_are_or_within_and_across_dimensions`、`test_merchant_key_includes_institution`。
  断言 `LocalPolicy().account_key == 'cardbi-v220'`、`formal_enabled is False`、
  第 8 天/第 15 单元、今天、冻结日均在来源前拒绝，profile/limit/account/timeout 不可由 report spec 传入。
- [ ] **Step 2: 观察 RED**：`python -m pytest tests/unit/local_validation/test_contracts.py tests/unit/local_validation/test_policy.py tests/contract/test_local_formal_isolation.py -q`，预期新接口缺失而失败。
- [ ] **Step 3: 实现类型和 `validate_report_spec(spec: LocalReportSpec, principal: Principal, policy: LocalPolicy, today: date) -> LocalReportSpec`**。
  新增 `BuildMode.LOCAL_NONFORMAL='local_nonformal'`；正式 builder/repository 改成显式模式许可集合。
  本地对外 manifest 使用 `cardbi.local-report-input.v1` envelope，不能被正式反序列化入口接受。
- [ ] **Step 4: 观察 GREEN 与兼容回归**：上述命令 PASS；补
  `test_formal_builder_rejects_local_even_with_allow_synthetic`、`test_old_manifest_canonical_bytes_unchanged`、
  `test_formal_schema_check_not_expanded`。不得改 formal SQL CHECK 或 qualification 来让测试通过。
- [ ] **Step 5: 审阅后提交**：仅本任务清单，`feat(local): define nonformal console contracts`。

### Task 2：独立 MySQL 持久队列、账本与迁移

**Files:**
- Create: `src/cardbi/local_validation/schema.py`, `repository.py`
- Create: `local-alembic.ini`, `local_migrations/env.py`, `local_migrations/script.py.mako`, `local_migrations/versions/20261019_l01_local_validation.py`
- Test: `tests/integration/local_validation/test_migrations.py`, `test_job_repository.py`, `test_launch_ledger.py`, `test_permissions.py`

**Interfaces:**
- Consumes: Task 1 DTO/policy/protocol。
- Produces: `MySqlLocalJobRepository(engine: Engine)` 实现：
  `save_plan(plan: LocalPlan) -> LocalPlan`、`confirm_plan(plan_id: str, digest: str, actor: Principal, idempotency_key: str) -> LocalJob`、
  `claim(worker_id: str, now: datetime) -> LocalJob | None`、`heartbeat(job_id: str, owner_token: str, now: datetime) -> None`、
  `reserve_launch(attempt_id: str, owner_token: str) -> LocalAttempt`、
  `record_launch(attempt_id: str, owner_token: str, event: LocalLaunchEvent) -> None`、
  `request_cancel(job_id: str, actor: Principal) -> LocalJob`、`inspect_job(job_id: str, actor: Principal) -> LocalJob`、
  `transition(job_id: str, owner_token: str, change: LocalTransition) -> LocalJob`。
  定义 LocalLaunchEvent/LocalTransition 于 contracts.py，不接受任意状态/表名字符串。
- Produces: spec §9 全部 15 表、独立 `local_alembic_version`，仓储后续分文件实现。

- [ ] **Step 1: 写失败集成测试**：空库 upgrade、保留正式 revision10、同 key 同请求幂等/异请求409、
  并发 claim 一个 winner、同逻辑 unit 第二个 active attempt 拒绝、fencing 旧 owner、预留 budget 唯一，
  profile/account/artifact generation 改变也不能绕过同 source+institution+date 的失败/unknown 防重账本。
- [ ] **Step 2: 观察 RED**：`python -m pytest tests/integration/local_validation/test_migrations.py tests/integration/local_validation/test_job_repository.py tests/integration/local_validation/test_launch_ledger.py -m integration -q`。
- [ ] **Step 3: 实现 schema/短事务仓储**：显式唯一/外键、UTC/Decimal、稳定锁序、lease、局部状态 CAS；
  launch reservation 在 child 创建前提交；未知提交只查询 durable identity，不重建预算。
  测试只在专属 cardbi_test 中建立 local_ 前缀表；不清理正式表或修改其版本表。
- [ ] **Step 4: GREEN/权限与恢复**：上述 PASS；增加 commit-ack 丢失、取消竞争、双 Worker、
  迁移中断、空库 downgrade、有数据 downgrade 拒绝、local 角色对正式表写入拒绝。
  授权测试如需管理员窗口，单独列确切目标申请，不复用此前临时授权。
- [ ] **Step 5: 审阅后提交**：`feat(local): persist jobs and single-launch ledger`。

### Task 3：本地配置、制品/profile 边界与安全存储

**Files:**
- Create: `src/cardbi/local_validation/settings.py`, `storage.py`
- Modify: `.env.example`（只有无凭据配置说明，不改现有真实 .env）
- Test: `tests/unit/local_validation/test_settings.py`, `test_storage.py`, `test_profile_metadata.py`

**Interfaces:**
- Consumes: LocalPolicy。
- Produces: `LocalSettings.from_env() -> LocalSettings`，带独立 control/read/worker DSN、CLI/artifact/capability、root 和绑定 generation。
- Produces: `preflight_local(settings: LocalSettings) -> LocalPreflight`、
  `hold_local_profile(settings: LocalSettings) -> ContextManager[LocalProfileLease]`、
  `reserve_local_output(attempt_id: str, settings: LocalSettings) -> ContextManager[LocalOutputLease]`。
  LocalPreflight 仅含安全 local readiness，不声称登录/来源 READY；lease 不读凭据内容。

- [ ] **Step 1: 写失败测试**：非 loopback、正式/测试 DSN 误配、非固定别名、目录重叠/链接/低空间、
  broad write ACL、profile 替换、制品漂移、路径穿越、超配额以及 profile 原文 never-open sentinel。
- [ ] **Step 2: RED**：`python -m pytest tests/unit/local_validation/test_settings.py tests/unit/local_validation/test_storage.py tests/unit/local_validation/test_profile_metadata.py -q`。
- [ ] **Step 3: 实现上述接口**：复用现有安全路径/held artifact/output 实现；个人 home 继承 ACL 与 managed protected DACL 分策略，
  不给管理模式打补丁、不使用 always-true verifier、不自动 chmod/icacls 个人目录。
  profile/制品元数据变化使旧计划和输入复用失效；配额/retention 策略均类型化。
- [ ] **Step 4: GREEN**：上述 PASS；断言所有错误无个人路径、密码、URL；零 source invocation；超时/容量边界明确。
- [ ] **Step 5: 审阅后提交**：`feat(local): secure runtime settings and artifact storage`。

### Task 4：固定 cardbi-v220 的一次性来源 runner

**Files:**
- Create: `src/cardbi/local_validation/source.py`, `process.py`
- Modify only if needed: `src/cardbi/connector/smartbi/runner.py`（提取受测公共 containment primitive，不改变 managed 行为）
- Test: `tests/unit/local_validation/test_source.py`, `test_process.py`
- Test: `tests/integration/local_validation/test_source_once.py`
- Reuse: `tests/fixtures/fake_smartbi_cli.py`；必要时只追加合成场景。

**Interfaces:**
- Consumes: LocalAttempt、Task 2 launch ledger、Task 3 held output/profile/artifact。
- Produces: `PersonalLocalSourceRunner.run(attempt: LocalAttempt, context: LocalRunContext) -> LocalSourceEvidence`。
  context 仅含固定配置、budget recorder、cancel/lease callbacks，不含任意 argv。
  `inspect_local_cleanup(attempt: LocalAttempt) -> LocalCleanupProof` 只读本机进程/容纳证据，不调用 CLI/网络。

- [ ] **Step 1: 写失败测试**：逐项断言固定 view/account、同一天、limit0、参数数组、无 shell，
  source counter ≤1；多天参数、其他别名、argv 注入先拒绝。
- [ ] **Step 2: RED**：`python -m pytest tests/unit/local_validation/test_source.py tests/unit/local_validation/test_process.py -q`。
- [ ] **Step 3: 实现暂停 child→容纳→durable record→resume、有界 stdout/stderr、独立心跳/取消、完整进程树清理确认**。
  local result 绑定实际请求/held output/opaque version/制品/capability；无响应计数为 None。
  不修改旧 probe 正数 limit 上限，也不调用它发布本地数据。
- [ ] **Step 4: GREEN/真实进程 fake CLI**：`python -m pytest tests/integration/local_validation/test_source_once.py -m integration -q` PASS。
  必含超时+exit0、晚到完整文件、父退子存活、cleanup unknown、DB budget unknown、崩溃后 counter 不增加；
  本机 Windows Job Object 实测，不用 mocks 替代所有进程证据；不执行真实 SmartBI。
- [ ] **Step 5: 审阅后提交**：`feat(local): run explicit one-shot personal collection`。

### Task 5：本地校验、不可变输入与维度选项

**Files:**
- Create: `src/cardbi/local_validation/ingestion.py`, `input_repository.py`
- Modify if required: `src/cardbi/persistence/mapping.py`（提取不依赖 VerifiedRawPackage 的纯分析映射，保留既有适配）
- Test: `tests/unit/local_validation/test_ingestion.py`, `tests/integration/local_validation/test_inputs.py`
- Test: `tests/reconciliation/test_local_input_reconciliation.py`

**Interfaces:**
- Consumes: LocalSourceEvidence、held original/canonical files、既有 parser/classify_rows。
- Produces: `validate_local_source(evidence: LocalSourceEvidence) -> LocalValidatedBatch`、
  `MySqlLocalInputRepository.commit(batch: LocalValidatedBatch) -> LocalInputReceipt`、
  `read_fixed(receipts: tuple[LocalInputReceipt, ...]) -> FixedInputBundle`、
  `dimension_options(scope: LocalDimensionScope, actor: Principal) -> LocalDimensionOptions`。
  FixedInputBundle 内部使用显式 local mode，真实 local committed_at/run/row provenance，不伪造正式 receipt。

- [ ] **Step 1: 写失败测试**：UTF-8/BOM/GB18030、精确29列、count mismatch、空/损坏CSV、
  禁止卡数据、错机构/日期、无效金额/状态/键、重复与冲突，缺日时选项标 incomplete。
- [ ] **Step 2: RED**：`python -m pytest tests/unit/local_validation/test_ingestion.py tests/reconciliation/test_local_input_reconciliation.py -q`。
- [ ] **Step 3: 实现完整单位门禁、原始不变/规范化、隐私映射和 local input 单事务提交**。
  冲突/隔离非零不提交合格输入；成员/来源/行版本摘要精确；维度只读已验证本地输入，不查询来源。
  清理接口按依赖闭包检查，过期不可复用，不删除来源 budget tombstone。
- [ ] **Step 4: GREEN/SQL**：`python -m pytest tests/integration/local_validation/test_inputs.py -m integration -q` PASS，
  包含中途rollback、lost ack receipt核对、重放幂等、跨选中输入冲突、商户空号、同MID跨机构、过期/损坏 RAW 拒绝复用。
- [ ] **Step 5: 审阅后提交**：`feat(local): validate and commit immutable local inputs`。

### Task 6：本地固定快照、共享指标与八章报告

**Files:**
- Create: `src/cardbi/local_validation/report_builder.py`, `snapshot_repository.py`, `rendering.py`
- Modify: `src/cardbi/reporting/coverage.py`, `capabilities.py`, `reconciliation.py`（显式本地 evidence 分支，正式默认不变）
- Modify if needed: `src/cardbi/contracts/report_models.py`, `reporting/serialization.py`（复用模型不复制指标）
- Test: `tests/unit/local_validation/test_report_builder.py`, `test_rendering.py`
- Test: `tests/integration/local_validation/test_snapshots.py`, `tests/reconciliation/test_local_report_consistency.py`

**Interfaces:**
- Consumes: Task 5 receipts/FixedInputBundle + LocalReportSpec，现有 build_dwd/aggregate_dws/assemble_report/metric 定义。
- Produces: `LocalReportBuilder.build(receipts: tuple[LocalInputReceipt, ...], spec: LocalReportSpec) -> LocalReportEnvelope`、
  `MySqlLocalSnapshotRepository.resolve(snapshot_id: str, actor: Principal) -> LocalReportEnvelope`、
  `publish(envelope: LocalReportEnvelope, expected_revision: int) -> LocalPublicationReceipt`、
  `render_local_html(envelope: LocalReportEnvelope) -> bytes`。
- 共享接口：`evaluate_capabilities(coverage: CoverageResult, evidence: CapabilityEvidence, *, mode: BuildMode = BuildMode.QUALIFIED) -> tuple[ModuleCapability, ...]`；
  默认 formal 行为保持不变，只有本地 builder 显式传 LOCAL_NONFORMAL；本地模式不制造 qualification_id。
  `evaluate_coverage(bundle, request)` 从已验证 manifest.mode 分流，`reconcile_snapshot(bundle, dwd, dws, model)` 保持既有签名并校验同一分流结果。

- [ ] **Step 1: 写失败测试**：数据不是 synthetic/qualified；固定输入摘要、全日缺失拒绝发布、
  筛选后真零、零分母不可用、按币种金额、比较期等长/覆盖、旧快照历史重现、八章与 watermark。
- [ ] **Step 2: RED**：`python -m pytest tests/unit/local_validation/test_report_builder.py tests/unit/local_validation/test_rendering.py tests/reconciliation/test_local_report_consistency.py -q`。
- [ ] **Step 3: 实现本地 builder、显式 local coverage/capabilities、共享对账、冻结及独立 CAS 指针**。
  纯算法一份，不能复制 rates/money 公式到本地模板；共享 reconciliation 必须识别 local evidence 而非伪 qualification。
  HTML 只从 envelope 渲染；本地时区资格限制/不可用能力/输入与筛选均可见。
- [ ] **Step 4: GREEN/SQL**：`python -m pytest tests/integration/local_validation/test_snapshots.py -m integration -q` PASS，
  包含 build/validate/freeze/publish 断点、CAS落后发布拒绝、指针提交未知查询恢复、旧报告保留。
  `test_formal_publisher_cannot_accept_local_envelope` 同时通过；原正式八章回归不变。
- [ ] **Step 5: 审阅后提交**：`feat(local): build isolated immutable validation reports`。

### Task 7：预览、复用、Worker 编排与人工恢复

2026-10-20 内部实现细化：按 SDD `task-7-parent-decisions.md` 补充类型化控制请求/选项持久化、
查询/控制 ports、最小 Web/聚合读取 settings、来源检查器及历史发布持有边界。
最初 Task 2 的 15 表是初始基线；本任务另加 `local_control_request`、`local_control_value`
及独立本地迁移，保持既有计划与输入语义，禁止命令载荷塞入审计字段。
此细化不授权部署、创建运行账号/ACL 或真实采集；原 Task 5/6 验收依赖不变。
确切文件分工和签名在 Task 7 接口 handoff 冻结后再分片实施，避免并发修改已验收模块。

**Files:**
- Create: `src/cardbi/local_validation/planning.py`, `coordinator.py`, `recovery.py`, `worker.py`
- Test: `tests/unit/local_validation/test_planning.py`, `test_coordinator.py`, `test_recovery.py`
- Test: `tests/integration/local_validation/test_worker_recovery.py`, `test_pipeline.py`

**Interfaces:**
- Consumes: Tasks 1–6 的类型和已实现 ports。
- Produces: `LocalPlanningService.preview(spec: LocalReportSpec, actor: Principal) -> LocalPlan`、
  `retry_preview(attempt_id: str, reason: LocalRetryReason, actor: Principal) -> LocalPlan`；
  `LocalCoordinator.run_claimed(job: LocalJob) -> LocalJob`、`LocalWorker.tick(now: datetime) -> bool`；
  `LocalOfflineRecovery.resume(job_id: str, actor: Principal) -> LocalJob`，装配中不持有 LocalSourceRunner；
  `reconcile_unknown(attempt_id: str, proof: LocalCleanupProof, actor: Principal) -> LocalAttempt`。
  proof 只能来自 Task 4 的本机检查，不接受浏览器自填“进程已停”声明。

- [ ] **Step 1: 写失败测试**：preview source counter=0、已有完整输入→report_only、并发unit复用、
  10分钟过期/漂移重预览、冻结/历史失败阻塞、filter变化不加source、队列20上限，
  无本地维度选项的非空筛选在来源前拒绝 DIMENSIONS_NOT_READY，切绑定/策略不重置逻辑 unit 预算。
- [ ] **Step 2: RED**：`python -m pytest tests/unit/local_validation/test_planning.py tests/unit/local_validation/test_coordinator.py tests/unit/local_validation/test_recovery.py -q`。
- [ ] **Step 3: 实现串行按日执行、持久阶段、首失败停止、显式retry plan、no-source离线恢复**。
  启动时只从精确白名单的两份历史安全摘要导入 consumed tombstone，缺失/损坏则保守阻塞 Aug9/AUB，
  不遍历个人目录、不读取旧交易文件、不伪造可复用输入。
  Worker仅恢复未预留预算queued任务；reserved/running崩溃记unknown，等待本机核对。
- [ ] **Step 4: GREEN/恢复组合**：`python -m pytest tests/integration/local_validation/test_worker_recovery.py tests/integration/local_validation/test_pipeline.py -m integration -q` PASS。
  覆盖双worker/关浏览器/进程崩溃、DB中断、多个日期首失败后suffix未启动、取消与publish竞争、
  手动新job绕过attempt拒绝、单次retry票据重放拒绝、resume_offline永远无source依赖。
  本机cleanup proof不能宣称远端查询已撤销；保留remote-effect未知标记及新的显式风险确认。
- [ ] **Step 5: 审阅后提交**：`feat(local): orchestrate reusable jobs without source retries`。

### Task 8：本机认证、受保护 API 和独立应用入口

**Files:**
- Create: `src/cardbi/local_validation/security.py`, `api.py`, `app.py`, `cli.py`
- Modify: `pyproject.toml`（新增 `cardbi-local-console`、`cardbi-local-worker` 入口，无新依赖）
- Test: `tests/unit/local_validation/test_security.py`, `tests/contract/test_local_api.py`, `test_local_assembly_isolation.py`

**Interfaces:**
- Consumes: LocalPlanningService/JobRepository/LocalSnapshotRepository/OfflineRecovery。
- Produces: `create_local_app(services: LocalServices, settings: LocalSettings) -> FastAPI`、
  `LocalSessionAuthenticator`、`main_console() -> None`、`main_worker() -> None`。
  LocalServices 在 ports.py 定义，只注入本地 ports；不依赖正式 publication 存在。
- HTTP 路径、请求/响应、角色/范围按 spec §§11–12；补
  `POST /attempts/{id}/reconcile-local`：管理员触发 Task 4 本机只读检查并记录 proof，不执行来源。

- [ ] **Step 1: 写失败测试**：无cookie/过期/伪造cookie、错误Origin/Host/FetchMetadata/CSRF、
  未授权机构、越权job/report/dimensions/download、formalmode、未知字段、请求注入、queuefull。
- [ ] **Step 2: RED**：`python -m pytest tests/unit/local_validation/test_security.py tests/contract/test_local_api.py tests/contract/test_local_assembly_isolation.py -q`。
- [ ] **Step 3: 实现一次性bootstrap登录、30min idle/8h max会话、写保护、分页和安全错误**。
  只显示bootstrap code给本机终端，不写URL/log/数据库，CLI凭据不进入Web；端口/host固定。
  确认返回202，不在HTTP请求里等CLI；重复请求用durable Idempotency-Key。
- [ ] **Step 4: GREEN**：上述PASS；`test_preview_poll_refresh_download_have_zero_source_calls`、
  `test_no_published_formal_report_required_for_console`、`test_formal_mode_rejected_before_enqueue`、
  `test_local_worker_has_no_formal_or_root_credentials`。旧web/导出回归通过。
- [ ] **Step 5: 审阅后提交**：`feat(local): expose authenticated loopback task APIs`。

### Task 9：任务控制台页面与交互

**Files:**
- Create: `src/cardbi/web/templates/local_validation/base.html`, `login.html`, `index.html`, `new.html`, `job.html`, `report.html`
- Create: `src/cardbi/web/static/local-validation.js`, `local-validation.css`
- Modify: `src/cardbi/local_validation/app.py`, `rendering.py`（装配共享模板，不在模板计算指标）
- Test: `tests/contract/test_local_pages.py`, `tests/e2e/test_local_console.py`

**Interfaces:**
- Consumes: Task 8 API、LocalReportEnvelope及现有设计tokens/formatters。
- Produces: spec §5 全部页面；固定账号/非正式横幅、双渠道字段、零来源预览、明确确认、任务进度/取消/重试计划/离线恢复、八章报告与固定快照HTML下载。

- [ ] **Step 1: 写失败页面/交互测试**：首次空状态、disabled正式按钮、无数据维度待采集、
  双击确认只有一个job、刷新不submit、真实零/不可用、failed/unknown/timed_out不同文案、watermark和八章。
- [ ] **Step 2: RED**：`python -m pytest tests/contract/test_local_pages.py -q`；浏览器合成流程预期入口不存在。
- [ ] **Step 3: 实现页面**：复用既有样式而非重设计全站；表单明确支付通道/所属渠道；
  unknown单元不显示可直接重试；轮询3秒/后台15秒/终态停止，不伪造来源百分比或ETA。
  输入/输出均转义，按钮可键盘使用，状态更新用aria-live，长名称/长ID不溢出。
- [ ] **Step 4: GREEN/浏览器验证**：`python -m pytest tests/contract/test_local_pages.py tests/e2e/test_local_console.py -q` PASS。
  使用可用浏览器工具检查桌面及390px移动端；不新增浏览器依赖前先查既有工具。
  浏览器测试连接fake source后台；记录无控制台错误、无跨源请求、任务/筛选/取消及HTML与页面快照一致。
- [ ] **Step 5: 审阅后提交**：`feat(local): add collection and report task console`。

### Task 10：统一验收、部署与回滚文档

**Files:**
- Create: `docs/operations/local-nonformal-console.md`, `docs/evidence/local-nonformal-console-acceptance.md`
- Modify: `README.md`, `docs/依赖说明.md`, `docs/adr/0003-local-nonformal-task-console.md`（只按实际审批/结果更新）
- Create: `ops/local-validation/` 下精确目标的备份/启动/停止检查脚本，安全入口需测试；不得自动建库/改ACL。

**Interfaces:**
- Consumes: Tasks 1–9 全部实现、独立审查意见、合成SQL/浏览器证据。
- Produces: 可重复本机部署说明、代码版本/配置/权限/回滚清单、软件验证与真实来源验收分开的结果。

- [ ] **Step 1: 执行完整静态/单元门禁**：
  `python -m ruff format --check src tests migrations local_migrations`、
  `python -m ruff check src tests migrations local_migrations`、`python -m mypy src`、
  `python -m pytest -m 'not integration' -q`，均exit0；平台skip原样披露，不放宽权限断言。
- [ ] **Step 2: 执行真实隔离MySQL集成门禁**：`python -m pytest -m integration -q`；
  若按分区执行，原生收集清单逐节点覆盖并保留JUnit，不把skip/未跑当pass，不重复跑已无关的健康长批次。
  只使用专属测试端点/临时批准窗口，finally撤销；不得修改既有开发密码或其他实例。
- [ ] **Step 3: 对账/契约/浏览器/安全门禁**：
  `python -m pytest tests/reconciliation tests/contract tests/e2e -q`、
  `python -m cardbi.security.evidence_scan --tracked --evidence-root docs/evidence`、`git diff --check`。
  包含首次空库、doubleworker、进程中断、模式隔离、formal V1/V2/historical快照和导出的回归。
- [ ] **Step 4: 完成独立全变更评审**：来源次数/幂等、ACL/会话/CSRF、localformal隔离、
  schema权限/恢复、metrics复用、缺数据状态。只修证实问题，通过所属任务TDD和必要delta门禁。
- [ ] **Step 5: 写部署手册及验收结果**：列出准确schema/账号/受限根/端口、配置注入、
  bootstrap登录、worker启动停止、只读健康检查、独立迁移、备份/恢复、依赖闭包保留清理与有数据回滚限制。
  不声称真实全日采集已经成功，不把300秒超时解释为已定位的性能瓶颈。
- [ ] **Step 6: 提交文档并交付部署申请**：`docs: record local console verification and rollout`。
  真实来源验收由用户在页面明确确认新的范围/预算后进行；这一Task不自动发起。

## 执行前与交付边界

1. 用户审阅批准本设计/ADR/计划后才开始Task 1；不因以前对其他轮次的授权跳过本次范围确认。
2. 工作目录仍为 `D:\Projects\CardBI`；执行前检查dirty tree并保留用户更改。
   Git隔离/分支按用户选择和项目当前约定处理，不擅自搬走本地开发内容或推送远端。
3. 数据库/账号/ACL/真实来源均是后续部署/运行的独立授权事项；开发测试不使用真实SmartBI。
4. 交付软件后，先确认本机环境已配置、控制台可达，再由页面启动一次批准任务。
   如果来源仍失败，任务中心展示实证，不自动重采；报告只有在完整质量/发布门禁通过后出现。

## 计划自审映射

| 设计部分 | 实现任务 |
| --- | --- |
| 模式/范围/筛选/禁止假资格 | 1、6 |
| 队列/预算/幂等/并发/迁移/权限 | 2、7 |
| 文件/profile/制品/配额/保留 | 3、5、10 |
| 来源/超时/取消/进程树证明 | 4、7 |
| RAW校验/去重/ODS/维度 | 5 |
| 固定分析/八章/对账/快照/本地指针 | 6 |
| 预览/复用/历史失败/人工重试/离线恢复 | 7 |
| 认证/同源保护/loopback/API/formal禁用 | 8 |
| 交互/移动端/可访问性/下载 | 9 |
| 完整验收/正式回归/运维/安全回滚 | 10 |

上述任务是待实施清单，不是已完成声明。每轮可根据实际接口或验收发现调整后续细节，
但不能越过本机非正式隔离、来源单次预算、数据真实与正式禁用边界。
