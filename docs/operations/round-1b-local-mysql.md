# Round 1B 本地 MySQL 运维

本流程只适用于 CardBI 专用 MySQL 8.4 开发环境。服务名为 `cardbi-mysql-84`，主机端口为
`127.0.0.1:3307`，命名卷为 `cardbi_mysql84_data`。所有启动、迁移、备份恢复和核验都必须保持
在这一边界内；不得连接、停止、重建或检查其他项目占用的 3306 容器。

## 凭据与账户边界

从 `.env.example` 复制键名到被 `.gitignore` 排除的 `.env`，为 root、migration、ingestion、
collector、operator 和 test 生成彼此独立的密码。不得把值、DSN、个人路径或含敏感参数的完整命令写入文档、
命令历史、日志或 Git。应用不会自动加载 `.env`；运行受控脚本前，由 PowerShell 或获批的密钥
系统把所需配置注入进程环境。

账户职责：

- `cardbi_migration`：仅在受控迁移窗口执行 Alembic。bootstrap 阶段临时授予 schema 级
  `SELECT, UPDATE` 和全局 `SET_ANY_DEFINER`，以完成前向数据迁移并创建显式 definer 的例程；
  post-migration 阶段必须先撤销全部权限，再收敛为迁移 DDL、Alembic 控制表和列明证据表权限；
- `cardbi_ingestion`：只执行获批的运行期 ingestion DML，并通过例程附加 input evidence；
  对 `ods_card_order_version`、`ods_card_order_conflict_version`、`input_version` 和
  `input_version_member` 仅有 `SELECT, INSERT`，提交后的历史证据只能追加，不能由运行身份
  `UPDATE` 或 `DELETE`；batch、attempt、current pointer、finding 和 checkpoint 继续保留其状态机
  所需的运行期更新权限；
- `cardbi_collector`：只维护 Round 2 source ledger，并通过例程创建 P0 intent、附加 source evidence；
- `cardbi_operator`：只执行 source-effect resolution、P0 approval/continuation 和只读检查例程；
- `cardbi_test`：只管理字面量数据库 `cardbi_test`，供破坏性迁移循环和集成测试使用；
- `cardbi_p0_definer`：稳定的非登录例程所有者，必须始终 `ACCOUNT LOCK`，不得作为应用或人工
  会话身份；
- root：只用于容器初始化、授权收敛、备份恢复和紧急本地维护，不供应用使用。

## 启动与健康检查

```powershell
docker compose up -d cardbi-mysql-84
docker compose ps cardbi-mysql-84
docker inspect --format "{{.State.Health.Status}}" cardbi-mysql-84
```

健康状态必须为 `healthy`，并确认唯一暴露为 `127.0.0.1:3307`。发现任何涉及 3306 的目标、
映射或命令时立即停止，不得把它“临时”改作 CardBI 目标。

## 强制 provisioning 与迁移顺序

当前唯一迁移头为 `20261008_08`，其前一版本为 `20261007_07`。无论全新安装还是从 07 升级到
08，都必须从仓库根目录执行包装脚本；不得用直接的 `python -m alembic upgrade head` 代替：

```powershell
docker/mysql/provision-cardbi.ps1
```

脚本顺序是安全边界，不得拆分、交换或跳过：

1. `docker/mysql/init/01-cardbi-init.sh` 创建/锁定稳定的 `cardbi_p0_definer@%`，初始化数据库、
   账户和 Alembic 控制表，并向 migration 临时授予数据迁移及 `SET_ANY_DEFINER` 权限；
2. Alembic 升级到 `20261008_08`，revision 08 以显式
   `DEFINER='cardbi_p0_definer'@'%' SQL SECURITY DEFINER` 创建或重建受控例程；
3. `docker/mysql/post-migration/02-cardbi-runtime-grants.sh` 以 revoke-before-grant 方式收敛权限，
   撤销 migration 的临时 `SET_ANY_DEFINER` 和宽表权限，并应用逐表、逐列、逐例程运行期授权；
4. 包装脚本运行 `alembic current` 核验迁移头。

在已经证明全部受保护证据为空、并获准执行开发基线 08→07 重建时，bootstrap 会先撤销旧权限，
然后仅当 `assert_p0_downgrade_safe` 仍存在时，临时恢复 migration 对该门禁的 `EXECUTE`，以及锁定
definer 对该门禁自身的 `EXECUTE` 和它实际读取的七张表的 `SELECT`。它不会授予
`cardbi_dev.*` 读取权限；全新安装或已经位于 07 的 schema 因例程不存在而跳过这些临时授权。
降级完成后例程及其授权随之移除，最终 08 安装仍必须通过包装脚本重新创建并收敛权限。

直接运行 Alembic 不能保证显式 definer 已存在且锁定，也不能保证 migration 在创建例程时临时
拥有 `SET_ANY_DEFINER`，更不会执行最后的授权收敛。四个阶段全部成功前，runtime worker、
collector、ingestion 和 operator 流程都不得启动。

## Revision 08 对象与权限核验

Revision 08 新增五张 P0 表：

- `p0_campaign`
- `p0_campaign_unit`
- `p0_execution_intent`
- `p0_managed_node_approval`
- `p0_continuation_audit`

它还把 `smartbi_package` 的 `cli_row_count`、`cli_total_rows`、`parsed_row_count` 和
`manifest_raw_row_count` 固化为不可变 package completeness metadata。四列必须精确为 nullable
`BIGINT UNSIGNED`、NULL default，无 extra/comment/generation expression。verified-count CHECK
必须 ENFORCED，精确约束四列全部 NULL，或四列全部非 NULL 且相等；五张 P0 表的 CHECK 也必须
ENFORCED。父键 `uq_uq_smartbi_package_unit_attempt_target` 必须 UNIQUE，列顺序精确为
`(unit_id,attempt_id,package_id)`。迁移测试通过真实 schema 变更验证这些漂移会被检出。
Revision 08 创建或重建以下受控例程：

- `record_smartbi_source_effect_resolution`
- `create_p0_execution_intent`
- `recover_p0_execution_intent`（collector；只恢复精确 token 的当前启动权限）
- `evaluate_p0_execution_intent`（仅 definer 内部使用；正常和恢复共用门禁）
- `reconcile_p0_registration_evidence`（migration；仅采纳已提交的精确证据）
- `assert_p0_downgrade_safe`（migration；无参，只检查降级证据边界）
- `attach_p0_source_evidence`
- `attach_p0_input_evidence`
- `record_p0_managed_node_approval`
- `record_p0_continuation`
- `inspect_p0_continuation_decision`
- `lock_p0_authorization_scope`（仅 definer 内部使用）
- `validate_p0_affected_chains`（仅 definer 内部使用）
- `validate_p0_current_authorization`（仅 definer 内部使用，共享当前授权门禁）
- `validate_p0_source_start`（仅 collector 的窄入口，返回授权布尔值）
- `inspect_p0_readiness`
- `inspect_p0_campaign_status`
- `inspect_p0_campaign_report`

包装脚本成功后，在获批的本地管理员 SQL 会话中运行以下只读核验；不要把连接参数或结果中的
敏感值复制到工单或日志：

```sql
SELECT version_num FROM cardbi_dev.alembic_version;

SELECT User, Host, account_locked
FROM mysql.user
WHERE User = 'cardbi_p0_definer' AND Host = '%';

SELECT ROUTINE_NAME, ROUTINE_TYPE, SECURITY_TYPE, DEFINER
FROM information_schema.ROUTINES
WHERE ROUTINE_SCHEMA = 'cardbi_dev'
  AND ROUTINE_NAME IN (
    'record_smartbi_source_effect_resolution',
    'create_p0_execution_intent',
    'recover_p0_execution_intent',
    'evaluate_p0_execution_intent',
    'reconcile_p0_registration_evidence',
    'assert_p0_downgrade_safe',
    'attach_p0_source_evidence',
    'attach_p0_input_evidence',
    'record_p0_managed_node_approval',
    'record_p0_continuation',
    'inspect_p0_continuation_decision',
    'lock_p0_authorization_scope',
    'validate_p0_affected_chains',
    'validate_p0_current_authorization',
    'validate_p0_source_start',
    'inspect_p0_readiness',
    'inspect_p0_campaign_status',
    'inspect_p0_campaign_report'
  )
ORDER BY ROUTINE_NAME;

SHOW GRANTS FOR 'cardbi_migration'@'%';
SHOW GRANTS FOR 'cardbi_ingestion'@'%';
SHOW GRANTS FOR 'cardbi_collector'@'%';
SHOW GRANTS FOR 'cardbi_operator'@'%';
SHOW GRANTS FOR 'cardbi_p0_definer'@'%';
```

验收条件：head 恰为 `20261008_08`；definer 恰有一条 `%` 身份且为锁定状态；上列十八个例程都
是 `SQL SECURITY DEFINER` 且 definer 恰为 `cardbi_p0_definer@%`；migration 不再拥有
`SET_ANY_DEFINER`；ingestion、collector 和 operator 均没有 `CREATE`、`ALTER`、`DROP`、
`INDEX`、`REFERENCES`、`CREATE ROUTINE`、`ALTER ROUTINE` 或 `alembic_version` 写权限，因而
不能执行迁移。不要通过让 runtime 身份实际尝试修改 `cardbi_dev` schema 来“证明”拒绝；
`SHOW GRANTS`、权限测试和受控的 `cardbi_test` 负向证据才是验证方式。

`cardbi_p0_definer` 仅保有例程实现所需的最小表/列权限和被依赖例程的 `EXECUTE`。collector、
ingestion 和 operator 对 P0 的变更必须分别经过授权例程；不得临时补发直接 P0 表写权限。

历史报告的不可变边界由两层共同组成：固定 manifest 只读取精确 `input_version_member` 和对应
ODS row version；runtime grant convergence 在完整 `REVOKE ALL PRIVILEGES` 后重建 allowlist，确保
ingestion 对上述四张不可变证据表只有 `SELECT, INSERT`。迁移账户、root 和 test 身份仍属于受控
schema/admin 维护边界，不是日常运行身份；它们的使用、审计和恢复流程继续受本手册约束。
Round 4 Task 7/8 增加 revision 09 存储与读取身份时，必须把这组 append-only 权限纳入 grant
inventory 和 schema preflight，不能重新授予 runtime `UPDATE/DELETE`。

`record_p0_continuation` 返回完整的不可变 decision；精确重试返回同一 decision。
operator 的提交结果确认通过
`inspect_p0_continuation_decision(campaign_id, manifest_sha256, continuation_token)` 完成，
只返回三个参数全部匹配的 decision，不授予 operator 直接读取或修改 P0 audit 表的权限。
这个检查返回审计事实，不证明当前仍可启动；启动授权仍须经过 intent 例程的当前证据检查。

授权事务按固定顺序锁定本 campaign 的十四个来源身份
（`source_resource_id, institution_id, business_date` 排序，`FOR UPDATE` 独占锁）、P0 units（ordinal 升序，
排他锁）、campaign（共享锁），然后对 attempt、package、已完成 input 血缘、未知效果历史、
approval 和 continuation 作 locking/current
read。内部锁定及 affected-chain 检查例程只给 definer 精确 EXECUTE；definer 仅增加创建来源身份
所需的九列 INSERT、仅用于 locking read 的 `updated_at_utc` 单列 UPDATE，以及读取不可变
source-effect resolution 历史的 SELECT。该列权限不授权业务状态变更。来源身份创建
本身不代表源请求、attempt 或 launch。
approval 同样经过这个锁定顺序，以 P0 unit 排他锁串行化 token 写入；来源独占锁阻止 Round 2
来源排他锁下的 attempt 写入。Repository 的 attachment 预检查仅是只读诊断，最终授权和状态
写入由 definer 例程当前读完成，不要求 runtime 直接取得 P0 修改权限。

halt、来源证据扩展及 input 完成时间由数据库 `UTC_TIMESTAMP(6)` 写入；attachment 接口的
旧 `p_updated` 参数保留兼容但不参与授权时间。验证后发现完全相同的 source/input tuple 时
不改状态、input 或时间；真正的 package 扩展才推进证据时间，并要求新的 readiness。
unknown/active/launched、多 attempt、缺失或不匹配 intent，以及曾出现未知效果并被 resolution
处理的链都不能由 `unit_local` cause 覆盖。所有较早链和目标自己的 attempt 额度在续行创建及
正常 intent 授权时重新检查。

这些 revision-08 例程变更当前只在可重建的 `cardbi_test` 验证。已有持久化 revision-08 的环境
需在受控维护窗口通过后续 forward repair migration 更新已安装例程，再收敛授权；修改历史
迁移文件不会自动替换线上例程。

重复 `register()` 先按 source identity 排序锁定固定的十四个来源，再按 ordinal 锁定 P0
units，最后锁 campaign。初次注册也在插入 campaign/FK 之前持有来源锁。migration 只有
`reconcile_p0_registration_evidence` 和 `assert_p0_downgrade_safe` 的精确 EXECUTE 权限，
仍没有 P0 UPDATE 或审计表读取权限。注册 reconciliation 例程只根据现存 intent、唯一
attempt/package、已验证 counts/hash 和已提交 input
lineage 采纳 NULL→value 证据；证据不变时保留状态、引用及时间。多份、未知或矛盾证据停止
注册；恢复全程不重新请求来源。

intent 丢失提交确认或没有结果集时，先保留精确已提交 token、ordinal、时间和 CLI tuple，
再调用 `recover_p0_execution_intent`，与正常创建共用当前读、续行、最新 approval、halt 时间
及 attempt census 门禁。已提交事实不代表当前可启动；新 evidence 或 superseded approval
会停止恢复。恢复例程不能创建 intent、选择更晚 unit 或替换 token。仅提交前确定未落库的
数据库事务可按原身份有界重试。

## Round 2 ledger 约束

Round 2 ledger 表使用 `utf8mb4_0900_bin`，数据库默认仍为 `utf8mb4_0900_as_cs`：ledger
标识和相对 evidence identity 需要字节稳定比较。跨表关联必须使用具有相同 collation 的显式列。

`delivered` 是在同一短事务内、紧邻 `acknowledged` 之前写入的单调内部状态。它为未来持久交付
handoff 保留；当前不是独立发布或外部可见状态。

Orphan cleanup fail-closed：每次最多 claim 100 项，claim token 与 expiry 由 due index 支持。
package 文件系统层只扫描配置的 managed root 并执行 entry quota。只有类型化 `DELETED` 证据
可以写入 `reclaimed`；替换或不支持精确 handle 删除时，保留 `ORPHAN_REPLACED` 或
`ORPHAN_RETAINED` 的持久 `failed` 证据并告警。过期的 `claimed`/`deleting` 可由新 worker 接管，
但不能为强制删除牺牲 replacement safety。

## Revision 08 备份边界

在 07→08 升级、revision 08 修复或恢复演练前，先用获批的加密备份机制保存完整
`cardbi_dev` schema/data、相应 binlog/PITR 边界和独立故障域副本。此 runbook 不提供带密码、
DSN 或落盘路径的备份命令。备份清单必须逐项核验，不能只记录“数据库备份成功”：

1. schema 版本：`alembic_version`，以及恢复所需的表、索引、约束、字符集和 collation 定义；
2. 五张 P0 表：`p0_campaign`、`p0_campaign_unit`、`p0_execution_intent`、
   `p0_managed_node_approval`、`p0_continuation_audit`；
3. 与 P0 引用相连的 Round 2 source evidence：`smartbi_extraction_unit`、
   `smartbi_extraction_attempt`、`smartbi_package`、`smartbi_extraction_checkpoint`、
   `smartbi_source_effect_resolution`。`smartbi_package` 必须包含 package identity/SHA-256、
   verified/confirmed timestamps，以及四个 revision 08 completeness metadata 字段；
4. input version 与完整 lineage：`ingestion_batch`、`ingestion_attempt`、
   `ingestion_row_finding`、`input_version`、`input_version_member`、`ingestion_checkpoint`、
   `ods_card_order_version`、`ods_card_order_conflict_version`、`ods_card_order_current`；
5. 数据库外的不可变 RAW：被 `smartbi_package.relative_identity` 引用的原始 source bytes、
   canonical UTF-8 package/manifest、文件大小、SHA-256、RAW row count、source controls、
   application/CLI version 和 retention metadata。只保存相对引用或批准的 opaque identity，
   不把个人绝对路径写入备份清单；
6. 上节列出的十八个例程的定义、`DEFINER` 和 `SQL SECURITY` metadata；
7. `cardbi_migration@%`、`cardbi_ingestion@%`、`cardbi_collector@%`、
   `cardbi_operator@%`、`cardbi_p0_definer@%` 的 `SHOW GRANTS` 输出，以及 definer 的锁定状态。

表数据、RAW 对象、例程/授权证据和备份时间点必须属于同一个可解释恢复集。`SHOW GRANTS` 输出
用于审计和对比，不作为盲目重放脚本；账户、例程和最终授权由当前仓库中的 bootstrap、revision
和 post-migration 脚本重建与收敛。

## Populated 08 的降级与恢复策略

Revision 08 的 downgrade 必须在首个 DDL 前确认以下边界全部满足：五张 P0 表全部为空，
`smartbi_extraction_attempt` 和 `smartbi_package` 没有任何行，且 package 的四个 completeness
count 均不存在非 NULL 值。任何 campaign、unit、intent、approval 或 continuation evidence
存在时，以 `P0 campaign evidence exists; downgrade refused` 拒绝；任何 count 非 NULL
（包括真实零值和部分列非 NULL 的漂移数据）以
`Package completeness evidence exists; downgrade refused` 拒绝；其余 attempt/package evidence
以 `Durable source evidence exists; downgrade refused` 拒绝。

三项检查由无参 `assert_p0_downgrade_safe()` 在 locked definer 下执行；该例程仅作
`READS SQL DATA`，不返回审计行或接受调用者筛选条件。post-migration 只向 migration 授予
该门禁的精确 EXECUTE，并保留 definer 所需的精确 SELECT/EXECUTE；不得给 migration 直接
读取 approval/continuation 表的权限，也不得给 runtime 授予门禁 EXECUTE。downgrade 首先
CALL 门禁，拒绝发生在首个 DDL 之前并保留上述精确错误消息；允许路径删除门禁例程，再移除
revision 08 对象。门禁无法执行时迁移失败，不得跳过检查或临时扩大权限。

升级重建 `record_smartbi_source_effect_resolution` 前使用 `DROP PROCEDURE IF EXISTS`，
允许空库部分迁移中旧例程已被移除的情形。它不使 revision 08 的所有 DDL 可重复执行；部分
DDL 已提交时仍需按实际 schema 进行受控恢复，不能盲目重跑升级。

这是保守的全表来源证据边界，覆盖 P0 范围之外的已有来源记录。旧版 package 的四个 count
全部为 NULL 仍是 durable package evidence，必须拒绝；任何 attempt 都拒绝，无论状态、
是否执行 child 或 count 是否可用。仅有来源身份行、没有 attempt/package/P0 evidence 的 schema
仍允许 07→08→07→08；真正无证据的 schema 往返也保留。NULL 不表示零，不得补造或重新计算
counts 来取得降级资格。上述检查在拒绝时保留版本、例程、表、列、约束及来源身份/值。

迁移前必须停止所有 runtime 和其他来源证据写者，并保持维护窗口直到迁移完成。预检不是并发
屏障，MySQL DDL 会隐式提交。证据保护机制不得通过删除、截断、改写 P0/关联 source/input/RAW
证据来绕过；测试中的合成记录清理仅适用于可重建的 `cardbi_test`。

对 populated revision 08 一律 roll-forward first：先停止 runtime，保留现场和备份，并发布
新的前向修复 revision。授权收敛脚本会在任何 revoke 前核验 head、关键索引和新例程；它不会
修复 schema，也不会对旧 08 继续执行。应用回滚不得自动降级 schema，也
不得删除已提交 intent、source attempt/package、input version 或 RAW。只有在明确维护窗口、完整
恢复演练和负责人批准后，才可把整个一致恢复集恢复到隔离的替代 3307 环境；不得对 populated
08 做局部 08→07 回退。

## 恢复与恢复后 reconciliation

恢复期间保持所有 runtime 停止，并保持 3306 完全不受影响。对新的替代 3307 环境，先让当前
初始化流程创建并锁定稳定 definer，再以替换而非 overlay 方式恢复同一备份集中的完整
schema/data 和 RAW；不得合并到已有业务 evidence 的 `cardbi_dev`。随后必须执行
`docker/mysql/provision-cardbi.ps1`。对已在 08 的恢复库，Alembic 阶段应保持在 head，最后阶段
重新收敛 grants；不得以手工 grant 代替脚本。

P0 表有外键指向 Round 2 与 input/ODS 证据；若备份工具不负责依赖顺序，必须先恢复 referenced
source、package、ingestion、input 和 ODS 记录，再恢复五张 P0 表。不得只恢复 P0 表或只恢复
数据库而遗漏 RAW 对象。

恢复后，在启动任何 runtime 前完成并留存仅含聚合计数/opaque digest 的 reconciliation：

- 重新执行 revision head、locked definer、十八个例程 metadata 和全部 `SHOW GRANTS` 核验；
- 对每个 P0 unit 核对冻结的 source/institution/business-date controls、manifest digest、单调
  `formal_launch_consumed` 和 control state；
- 对每个已消费 unit 核对唯一且完全一致的 execution intent、Round 2 unit/attempt、source
  run identity、attempt ordinal/effect evidence；发现多次 launch/attempt、悬空或不匹配引用即矛盾；
- 对每个 attached package 核对相对 identity、package SHA-256、verified/confirmed 状态、恢复的
  RAW bytes/manifest SHA-256，以及
  `cli_row_count = cli_total_rows = parsed_row_count = manifest_raw_row_count`；
- 对每个 attached input version 核对 committed batch/attempt、run identity、
  `input_version.raw_sha256 = smartbi_package.package_sha256`、版本计数、member/ODS lineage 和
  finding 分类；
- 核对恢复时间点、binlog/PITR 边界、RAW retention 与数据库引用一致，并记录实际 RPO/RTO。

恢复和 reconciliation 只能读取已经保存的数据库与 RAW evidence，绝不重新调用 SmartBI 来补齐
或“验证”结果。任一缺失、部分存在、hash/count 不一致、多 attempt、grant/definer 偏差或 lineage
矛盾都必须停止恢复验收，保持 runtime 关闭并保留现场；不得猜测、覆盖、删除或 source rerun。

## 未知提交结果

P0 source start 在既有来源租约事务内调用 `validate_p0_source_start`，复用 intent issuance
的 `validate_p0_current_authorization`。仅 collector 增加前一个窄入口的 EXECUTE；
后一个内部门禁及 `lock_p0_authorization_scope` 只允许 locked definer 执行，不增加表写权限。
完整 scope 从一开始就按稳定顺序对 source identities 取得独占锁，再锁 P0 units 与 campaign；
不得先持有共享 source scope 后升级目标 lease。为满足 MySQL locking read，locked definer 只额外
拥有 `smartbi_extraction_unit.updated_at_utc` 的单列 UPDATE；没有整表 UPDATE，也没有登录能力。
本地组合环境中的同一 locked definer 会在 revoke-before-grant 后恢复对隔离 `cardbi_test` 的
`SELECT/INSERT/UPDATE` 与 `EXECUTE`，仅用于 Alembic 集成测试建模和 teardown；runtime 角色
仍不得跨到测试库，正式数据也不得写入测试库。
新的 `ix_p0_campaign_unit_batch` 按 source/institution/date 查找冻结绑定，范围最多取两条以
检测歧义。认证/权限、CLI 身份/到期、参数、schema 和禁止字段的 authoritative error code
按 P0 契约阻止 continuation；operator reason 不可覆盖。精确 attempt 的 `INSERT IGNORE`
后回读采用当前锁定读，旧 REPEATABLE READ 快照也必须看见已提交的同一 attempt。

本轮仍处于 revision 08 冻结前的本地开发阶段。已安装较早 08 的库不能靠
`alembic upgrade head` 自动更新已有例程/索引：只有在受控维护窗口中证明五张 P0 表、全部
source attempt/package 和 input version 都为空，才允许执行 08→07→最终 08 的开发基线重建，
随后立即收敛 grants 并复核例程/索引 inventory。任一受保护证据存在或无法证明为空时，必须
发布新的前向修复 revision；不得手工补 DDL、stamp 或局部回退。populated 库的 downgrade
refusal 和一致备份恢复要求始终适用。

常规 provisioning 在执行 identity bootstrap 之前先以 `existing` 模式运行 schema preflight：
未初始化或低于 head 的 schema 可继续迁移；已经标记为 08 但缺少最终索引/例程时立即停止，
因此不会先由 bootstrap 撤销 runtime grants。迁移后，grant convergence 以 `final` 模式再次
要求最终 08 shape，随后才允许执行 revoke-before-grant 收敛。

连接在 COMMIT 附近中断时，不得直接假设失败并重复发布。服务重新连接并核对 input version、
attempt/batch 状态、成员、不可变行身份、current 指针、finding 计数和连续 checkpoint：

- 证据完整：返回 `already_committed`；
- 完全没有证据：仅在配置上限内从头重试完整数据库事务；
- 证据部分存在或互相矛盾：以 `persistence.integrity` 失败关闭，保留现场人工诊断。

数据库事务重试不等于 source rerun。P0 formal source request 一旦存在 child、attempt、launch 或
unknown effect 证据，就永久消费该 unit 的 launch allowance。

诊断期间只使用安全代码、聚合计数、ledger 和 RAW SHA-256，不输出 DSN、密码、原始交易行、
授权码或路径。

## 测试与重置边界

迁移 downgrade/forward 和权限负向验证只允许通过测试夹具作用于字面量 `cardbi_test`。测试夹具
必须在连接后核验数据库名和 test 账户身份；不得把生产、开发或其他项目数据库 URL 传给破坏性
流程。`cardbi_dev` 默认只做前向迁移。

## 停止与回滚

普通停止保留数据卷：

```powershell
docker compose stop cardbi-mysql-84
```

再次启动时使用 `docker compose up -d cardbi-mysql-84`，随后按需要运行包装 provisioning。
`docker compose down -v` 会删除命名卷和数据库数据，属于破坏性操作，不是正常回滚步骤；没有
项目负责人逐次明确授权不得执行。
