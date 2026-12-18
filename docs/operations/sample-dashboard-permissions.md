# Sample dashboard 组合运行身份权限矩阵

状态：**部署评审稿，待 Franklin / parent 复审；不是部署许可。** 本文不证明现有账号已具备或缺少某项权限，不执行 SQL、账号创建、GRANT、REVOKE、迁移或 Worker 启动。既有账号升级、精确 Host、迁移及真实来源窗口均须另行批准；不能因为本文列出所需动作而直接修改账号。

范围为 `local_nonformal` 的现有 console 与可选 dashboard 组合装配。CONTROL、READ、WORKER 对应 `cardbi_local_control`、`cardbi_local_read`、`cardbi_local_worker`；数据库与凭据仍由获批配置注入，本文不包含 DSN、密码、真实设置或可执行授权脚本。正式 schema / P0 不在范围内。

## 装配边界及先行裁定项

以 [build_console](../../src/cardbi/local_validation/cli.py)、[compose_web](../../src/cardbi/local_validation/dashboard/runtime_web.py) 和 [compose_worker](../../src/cardbi/local_validation/dashboard/runtime_worker.py) 为调用依据。不能把端口的构造参数当作每条 SQL 使用的连接：事务内传入的 `native` / `connection` 决定实际运行身份。

以下容易遗漏的权限已先报告给 parent，矩阵将其明确列出，仍需复审；没有核查现有部署 grants，因此不称为已部署缺权：

1. **CONTROL health 两表 SELECT。** collection submit 在 CONTROL 队列事务里调用 `WorkerHealth.locked_ready(connection, ...)`，`MySqlHealthReads.get_tx` 使用该连接，尽管该 reader 原先注入 READ engine。两张 health 表都是共享当前读，不需要 UPDATE。
2. **CONTROL archive 父关系三表 SELECT。** 下载的 audit guard 经 `parent.assert_current(native)`，在 CONTROL 事务内读取 `local_dashboard_dataset`、`local_dashboard_input`、`local_dashboard_publication`。不能只给 READ 这些权限。请求锁已是共享当前读，不能据此授予 CONTROL archive UPDATE。
3. **CONTROL build_freeze SELECT。** 普通 build submit 的幂等重放会调用 `_match_request`；Worker 可能已经写入 freeze，所以 CONTROL 即使不创建 freeze，也必须能读该表。它不因此需要 freeze/input/dependency 的 INSERT。
4. **旧 console 的 CONTROL 仍有确认与取消写入。** 确认写 job、更新 plan/filter/unit；取消更新 job，并观察旧 snapshot/pointer。retry 确认会核对 source unit/attempt 与 launch closing proof；不能只给新请求表权限，也不能把这些元数据读取扩大为 ODS/member 读取或 source DML。
5. **同一 WORKER 包含来源与新 pump。** 不是 source-free 账号。legacy coordinator/input/snapshot publisher 的必要写入必须保留；CollectionPump 还会主动 `submit_preview`，所以 Worker 的 `local_control_request` 必须 SELECT/INSERT/UPDATE，`local_control_value` 必须 SELECT/INSERT。归档 audit INSERT 仍只属于 CONTROL。

READ 对旧 `local_report_pointer` 的兼容项见表后说明：当前历史 resolve 不依赖该指针；已有旧 READ 配置是否保留该额外 SELECT，由 parent 单独裁定，本文不授权自动撤销。

## 39 对象逐表矩阵

清单为 l01 的 15 表 + l02 的 2 表 + 未发布 l03 的 13 表 + l04 的 4 表 + l05 的 4 表 + 独立迁移版本表，共 **39 个普通关系**。不含其他 schema、视图、过程或通配对象。

`S` = 表级 SELECT，`I` = 表级 INSERT，`U` = 表级 UPDATE；`U_E` / `U_C` / `U_A` **仅表示下节逐列列出的 UPDATE**，不包含表级 UPDATE。`—` 表示当前装配未提出该对象权限，不表示允许撤销既有账号权限。没有任何 DELETE、DDL、GRANT OPTION、LOCK TABLES、全局 DML 或 schema-wide 权限。

WORKER 列逐项复用 [qualification_grants.py](../../src/cardbi/local_validation/dashboard/qualification_grants.py) 的 `WORKER_TABLE_GRANTS` / `WORKER_COLUMN_GRANTS`，不是从表名前缀或“所有表可写”推断。本文编写时该源文件 SHA256 为 `1d11840765758298827be44cc8e76236fb80f173ce6b6ed7fd247017f6832aa6`；版本变化须重新对照，本文不能覆盖 validator 的评审门禁。

| 对象 | CONTROL | READ | WORKER | 实际用途 / 读取依据 |
| --- | --- | --- | --- | --- |
| `local_alembic_version` | — | — | S | Worker 显式 qualification 核对精确迁移 head；应用不写版本表 |
| `local_artifact` | — | S | S,I | 旧冻结 HTML/receipt 元数据读取及 Worker 发布 |
| `local_control_request` | S,I | — | S,I,U | console 提交/轮询；CollectionPump 主动 preview；Worker 写结果 |
| `local_control_value` | S,I | — | S,I | 请求机构/筛选行；Worker 存储 OPTION 结果；Web 读已存结果 |
| `local_event` | S,I,U_E | — | S,I,U_E | 旧控制事件/审计及共享队列 gate；列例外不扩成表 UPDATE |
| `local_input_member` | — | — | S,I | Worker 摄取与固定输入成员验证；Web 不读逐行关联 |
| `local_input_version` | S | S | S,I,U_C | CONTROL coverage/确认/状态；READ 旧快照提交头证明；Worker 摄取/父锁 |
| `local_job` | S,I,U | — | S,I,U | CONTROL 确认/取消/状态；Worker claim、租约及生命周期 |
| `local_job_filter` | S,U | — | S,I,U | Worker 保存 plan 筛选；CONTROL 确认关联 job_id、重建请求 |
| `local_job_unit` | S,U | — | S,I,U | Worker 保存/推进单元；CONTROL 确认关联与状态读取 |
| `local_launch_event` | S | — | S,I | CONTROL retry closing proof；Worker 启动/清理事件追加 |
| `local_ods_row_version` | — | — | S,I | Worker 解析后 ODS 插入及固定输入读取；不供 Web 行读取 |
| `local_plan` | S,U | — | S,I,U | CONTROL 确认 confirmed_at 与查询；Worker 创建计划 |
| `local_report_pointer` | S | — | S,I,U | CONTROL 旧报告选择/取消发布观察；Worker CAS；READ 兼容项另述 |
| `local_report_snapshot` | S | S | S,I,U | CONTROL 旧下载审计/发布观察；READ 冻结模型；Worker stage/publish |
| `local_snapshot_input` | — | S | S,I | READ 历史快照输入绑定；Worker 追加绑定 |
| `local_source_attempt` | S | — | S,I,U | CONTROL 状态/coverage/retry；Worker 分配、预留、提交与收尾 |
| `local_source_unit` | S | — | S,I,U | CONTROL 历史拒绝/coverage；Worker 来源单元与 active attempt |
| `local_dashboard_dataset` | S | S | S,I | READ 历史 dataset；CONTROL audit 同事务父头重验；Worker stage |
| `local_dashboard_input` | S | S | S,I | 聚合输入头；CONTROL audit 同事务重验；不是旧 ODS/member |
| `local_dashboard_member` | — | S | S,I | 已发布聚合成员证据；Worker 追加 |
| `local_dashboard_dependency` | — | S | S,I | 冻结依赖；Worker 追加 |
| `local_dashboard_bucket` | — | S | S,I | 冻结分桶定义；Worker 追加，不凭配置补造审批 |
| `local_dashboard_cell` | — | S | S,I | 聚合 cell；Worker 追加；Web 不修改/重算存储事实 |
| `local_dashboard_pointer` | — | S | S,I,U | READ 最新可见快照选择；Worker CAS；历史读取不以它替代 publication |
| `local_dashboard_build` | S,I | — | S,I,U | CONTROL submit/get；Worker claim/lease/完成；Web 不 claim |
| `local_dashboard_build_institution` | S,I | — | S,I | CONTROL submit 与 actor-bound get 重建 scope；Worker 固定构建 |
| `local_dashboard_publication` | S | S | S,I | 历史发布证明；CONTROL audit 同事务重验；Worker 原子追加 |
| `local_dashboard_build_freeze` | S | — | S,I | CONTROL submit 幂等重放；Worker 持久 freeze |
| `local_dashboard_build_input` | — | — | S,I | Worker 恢复固定输入，不暴露给普通 Web get |
| `local_dashboard_build_dependency` | — | — | S,I | Worker 恢复固定依赖，不暴露给普通 Web get |
| `local_dashboard_worker_health` | S | S | S,I,U | READ 状态；CONTROL submit 事务当前读；Worker heartbeat |
| `local_dashboard_collection_request` | S,I | — | S,U | CONTROL submit/get；Worker claim、确认/状态链接，不重新提交 |
| `local_dashboard_collection_institution` | S,I | — | S | CONTROL submit/get scope；Worker 读取 |
| `local_dashboard_health_institution` | S | S | S,I | READ/CONTROL 精确 health scope；Worker 追加 |
| `local_dashboard_archive` | S,I | S | S,U_A | CONTROL submit/audit 共享锁；READ status；Worker 独占租约/结果 |
| `local_dashboard_archive_institution` | S,I | S | S | CONTROL 存储/审计重建 scope；READ/Worker 读取 |
| `local_dashboard_archive_filter` | S,I | S | S | CONTROL 存储/审计重建 query；READ/Worker 读取 |
| `local_dashboard_archive_audit` | S,I | — | S | CONTROL 追加及原 audit 提交恢复；Worker 资格全 shape/后续保留闭包只读 |

READ 不是“39 表只读”。旧历史 resolve/resolve_html 的 SQL 闭包为 `local_report_snapshot`、`local_snapshot_input`、`local_artifact`、`local_input_version`；dashboard 历史读为七张 immutable aggregate/publication 表，最新选择再读 dashboard pointer，状态再读两张 health，archive 状态再读其 header/institution/filter。build get 和 collection get 当前装配使用 CONTROL，不能据测试 harness 中其他角色的 superset 推导 READ 也需要其表权限。

**旧 READ pointer 兼容裁定：** 既有历史 READ 原生测试配置曾列 `local_report_pointer` SELECT，但该测试明确观察 resolve 实际访问四表、不访问 pointer；当前 `snapshot_repository._held_resolution` 也如此。因此最小列标 `—`。既有账号若已有此 SELECT，不得按本文自动 REVOKE；parent 可为旧兼容调用保留，或经独立变更批准后收紧。不能为了收紧权限而令历史读取依赖新 pointer 或重建旧报告。

## 精确列权限及真实能力

### U_E：CONTROL 与 WORKER 的队列锁例外

仅 `UPDATE(local_event.event_id)`，不包括 `action`、`object_ref`、actor、时间或其他列。旧 `_write_once` 对持久 queue gate 做独占当前读；在已有 SELECT/INSERT 之外，此例外满足该锁的权限需要。CONTROL 不因此获得来源分配、输入提交或新 archive lease 权限。

它不是 `WHERE event_id=queue_constant` 的行级授权；任意 SQL 持有者可以修改符合数据库约束的 event_id，包括非队列键。应用持有、外键及幂等协议仍是必要条件，不得声称任意 SQL 凭据泄露下 ledger 不可变。

### U_C：仅 WORKER 的输入父锁例外

仅 `UPDATE(local_input_version.complete)`；不能 UPDATE 输入 ID、计数、摘要、机构日期或其他列。保留原摄取 INSERT，不能用 SELECT-only 的 source-free 配置替代实际组合 Worker。

资格验证前须通过完整 live shape、成员 FK/sequence shape、complete 非空、精确 `conflict_count=0 AND quarantined_count=0 AND complete=1` 且实际 ENFORCED=YES。合法 complete=1 no-op 仍是可执行 SQL；这不产生任意 SQL 会话下绝对不可变性的保证，也不允许其他 immutable 表 UPDATE/DELETE。

### U_A：仅 WORKER 的 archive 可变结果/租约列

仅以下 11 列：`state`、`lease_owner`、`lease_generation`、`lease_expires_at_utc`、`safe_error`、`view_sha256`、`artifact_id`、`artifact_sha256`、`byte_count`、`receipt_id`、`receipt_sha256`。

不包括 actor、query/scope/dataset 绑定、请求时间、截止时间或其他列；不授予表级 UPDATE。CONTROL 对 ready request 的 audit gate 使用 `with_for_update(read=True)`，MySQL 编译为共享当前锁；其 SELECT 足够，不添加 UPDATE/DELETE/LOCK TABLES。WORKER 仍使用独占 claim 锁与 fencing，列权限不是持有者身份或行级 fence。

## 调用链证据与事务身份

- **旧 console：** `cli.build_console` 将 controls、queries、jobs 放在 CONTROL，旧 snapshot reader 放在 READ。`console_service` 的 preview/dimensions/retry/resume/reconcile 只提交控制请求；确认经 `repository._confirm_plan_tx` 写 job、更新 plan/filter/unit；取消经 `request_cancel` 写 job。`_check_unit_history` 与 `_closing_proof_valid` 说明 CONTROL 的 source 元数据/launch SELECT。保存 plan、摄取和发布仍由 Worker 承担。
- **旧下载：** READ `snapshot_repository._held_resolution` 验证冻结模型、输入头、关联和保护文件；CONTROL `record_html_download` 重验 snapshot/job/plan/filter 并追加 `local_event`，成功后才释放字节。CONTROL 不需 READ 端的 ODS/member 权限，也不能把“记录审计”写成已收取证明。
- **Dashboard query/options/status：** `DashboardDatasetReader` 从 READ 加载 actor-bound 历史聚合和实际 publication；`latest_snapshot_statement` 再读 pointer。Reader 不读 build queue/freeze 或旧 source 表；legacy input header SELECT 只服务独立旧历史 reader。
- **Collection：** CONTROL `MySqlCollectionRepository.submit` 使用原 jobs 队列事务，写 collection header/institution、追加 event，在同一连接读 health 两表。poll 同样走 CONTROL。Worker 首步 `CollectionPump.tick -> controls.submit_preview -> _submit` 写 control request/value/event；之后旧 Worker `finish_plan` 写 plan/unit/filter/options；确认仍在原事务里核对 consent、当前 health 与精确 child rows。不能用表级权限替代这些条件。
- **Build：** CONTROL `DashboardBuildService.submit/get` 只经普通 submit/get 路径写 build/institution、读幂等 freeze；不调用 Worker 的 claim/renew/cancel/freeze/publish。Worker 两种 build 入口及固定输入 authority 使用组合 Worker 权限，保持实际 legacy 写兼容。
- **Archive：** READ 用于已发布父数据 hold 与 archive status；CONTROL 存储请求、读取 audit 原提交、INSERT audit。`guard(native)` 使 audit 的父 dataset/input/publication 重验落在 CONTROL 事务，而非构造时的 READ engine。Worker 渲染/保护文件工作在 SQL gate 外，只写准许的 header 结果列，不插 audit。审计提交或原提交恢复、退出/长读后的新时钟与授权重验仍须在 bytes 返回前完成。

## 缺资格、升级与回滚保护

Web 构造与轮询不运行 qualification、CLI、profile 解析或 schema/grants 探测。资格 Reader 只读固定受保护记录；缺失、损坏、ACL/identity/domain/version 不符时返回不可用。Worker 仅在显式获批 startup 执行实际 qualification；nonce/绑定/verified_at 与不超过 15 秒的 heartbeat 必须匹配，dashboard 确认时还用 Worker current 核对当前绑定。缺有效资格或匹配心跳时，dashboard 一键采集准入及确认拒绝执行；DB READY、文件存在、裸 hash 或临时扩权不能替代这些检查。已发布数据在自身授权/有效期条件内仍可读。local-ready 不等于 SmartBI 登录已验证、正式来源资格或真实来源执行批准。

dashboard 资格不是所有 legacy 来源路径的全局停止开关，也不撤销已有确认。旧 console 与已确认队列继续受原预览、授权、即时 preflight、预算和互斥保护。运行中资格丢失不能证明来源已停止；停机应显式请求停止，确认拥有的线程均已退出后再释放连接。

SQL 权限也不扩张业务预算：分析的合计最多 31 天 / 62 机构日期单元不等于来源采集许可；来源仍受 7 天 / 14 单元、单次确认、原 attempt/重试协议以及 2026-08-01 至 08-07 冻结范围约束。历史冻结数据的读取与重新启动来源是不同授权，不能用报表查询或新建 archive 绕过来源拒绝。

部署升级必须独立提出现有账号的精确有效 TABLE/COLUMN 权限差异、精确 Host 与回滚方案，获批后才可执行。不得复用临时测试账号；不读取或重置现有凭据；不把本文转换成 wildcard GRANT。保留原 legacy Worker source/ingest/publisher 所需动作，不以 source-free 新表清单覆盖整个账号。本文没有 CONTROL/READ 生产 grant validator 的上线声明；相关清单仍需独立正反向原生角色测试。

迁移只由独立受控迁移身份执行。应用身份没有 CREATE/ALTER/DROP/DDL，也不写 `local_alembic_version`。现状要求 l01/l02 + l03(13) + l04/l05 的精确 authored shape；应用启动不能补表、修索引、补授权或忽略部分 DDL。回滚先停止/排空获批拥有的工作与确认各 pump 停止，再按受控方案处理版本/权限，不能删除数据换取 downgrade 成功。已有 migration 的全 survivor 验证和任何新证据阻止首次 drop 的保护不得被绕过；l03/l04/l05 降级也不能误删别域 inventory。

旧 snapshot/input/receipt/保护文件及可审计历史关联必须保留。新 dashboard qualification、grant 更新、pointer 切换或当前 parser/template 变化都不能重写或重渲染旧快照。下载继续使用原冻结字节、原发布证明与审计；保留闭包、备份/恢复和迁移回滚验收是另外的部署门禁。本文的“无 DELETE”不是批准用其他身份清理历史；任何 retention 维护也须独立授权。

## 本文离线核对与尚未完成的门禁

只做代码读取与五个有界 SQLAlchemy MySQL 8.4 方言编译 trace：CONTROL health 两表、CONTROL audit 三张父关系、CONTROL build replay freeze、CONTROL 旧 cancel publication join、CONTROL archive shared lock。捕获真实 adapter 生成的 SELECT 表达式，使用合成占位参数并在映射前停止；共享锁编译为 `LOCK IN SHARE MODE`，没有 `FOR UPDATE`。**5 项 PASS；未创建 Engine/数据库连接，未执行 SQL、读取设置或生成凭据。** 这不是有效 grants 或 native acceptance 证据。

另以纯离线检查确认矩阵恰好 39 个唯一对象，WORKER 的表动作和列集合与当前静态清单一致。仅文档变更，不修改已交审 validator/application。本文不复用作者的测试数量作为角色许可或全套验收；Franklin/parent 仍须复审核心缺权项、旧写路径兼容、READ/CONTROL 最小闭包及旧 pointer 兼容裁定，之后另行决定是否提出实际部署变更。
