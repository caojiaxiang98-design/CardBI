# Round 3 P0 能力验证运行手册

本手册保留原 Round 3 Task 5（历史基线 `73f1ce3`）的运行边界，并于 2026-10-16 更新为 capability/V2 Windows 工作流及精确 revision10 门禁。离线验证不证明受管 READY 或正式采集获准。下文 Task7/9 指 Round 3 原计划的预检/执行证据阶段，不等同于新版适配计划的同号任务。P0 报告只描述采集、RAW 和输入质量，不计算 Round 4 交易指标或发布业务报表。

受管节点、专用服务身份、CLI 创建的加密服务 profile 及更新后的 readiness/审批前提尚未满足。合成 native CLI 测试只验证软件契约；2026-10-13 个人一行探针只验证有限功能，其导出已删除，两者都不能替代正式 managed-source 验证。本次不运行来源查询，也不重复该探针。

## 受管节点前置条件

正式运行只能使用已审批受管节点、专用服务账号和专用只读 SmartBI 账号。禁止使用开发者个人计算机、个人会话、个人配置文件或交互登录凭证。安装已批准 CardBI 构建和 Python 3.14；精确 CLI 可执行路径/SHA-256、capability profile ID/规范 SHA-256、加密 profile 根身份/ACL、有效期、凭证有效期、调度任务、根目录 ACL、时间同步和 MySQL TLS 身份均须有独立审批证据。CLI 报告版本为有界不透明审计文本，不是版本白名单，也不选择 command/result/encoding/profile 行为。

`smartbi-native-query-v1` 绑定五个闭合 ID：`business-view-query-v1`、`native-ok-data-meta-v1`、`explicit-limit-zero-v1`、`exact-card-order2-header-detect-v1`、`cli-existing-encrypted-profile-v1`。capability 文档不含任意命令、路径、账户或解析表达式。同一规范摘要须贯穿 attestation、renewed readiness、intent、attempt 和 SourceEvidenceV2；额外 native 字段仅可在必需字段验证后忽略，必需语义不符则停止。版本兼容不免除新制品审批；语义不兼容须新增经测试的 capability。

正式 `managed-service` 仅绑定采集进程外已由 CLI 创建的加密服务 profile 和显式 account 引用；CardBI 不读取、解析、复制、解密或创建 SmartBI 配置，不用密码 argv、不搜索个人目录或回退个人会话。profile 目录专用、受限 ACL、无链接/reparse point，身份/ACL 纳入 baseline/attestation。配置、轮换与一致部署回滚按 [Round 2 手册](round-2-smartbi-collector.md)；不发明 CLI provisioning 命令，也不以来源查询验证配置。profile 路径/account 不得进入报告。

数据库角色按现有配置契约注入，独立 MySQL 8.4 / InnoDB / `utf8mb4` 的实例位置由验证后的 DSN 提供，不假定同机、容器或固定主机名。正式运行要求 `production` 配置和 `verify_identity` TLS。禁止借用 migration/test/root 身份执行应用命令；本手册不包含建库、迁移或修改授权的操作。

使用受管机进程环境或批准秘密提供方注入变量，不读取 `.env`：

| 配置 | 用途 |
| --- | --- |
| `CARDBI_P0_MANAGED_NODE=approved` | 受管部署声明；不能代替实际审批 |
| `CARDBI_P0_EVIDENCE_ROOT` | 已存在、受保护、非个人目录的证据根 |
| `CARDBI_P0_ATTESTATION_PATH`、`CARDBI_P0_ATTESTATION_SHA256` | 根内规范化 `ManagedNodeAttestation` 与独立审批摘要 |
| `CARDBI_P0_OPERATOR_GRANTS_PATH` | 根内审批的 operator 授权 JSON 字符串数组 |
| `CARDBI_P0_MINIMUM_DISK_BYTES` | 各受管根最小空闲字节数，正整数 |
| `CARDBI_P0_MAX_ATTESTATION_AGE_SECONDS` | attestation 最大年龄，1–86400 秒 |
| `CARDBI_MAX_PACKAGE_BYTES` | RAW 验证及封装上限，正整数 |
| `CARDBI_P0_ROLE` | 可选角色声明；指定时必须与命令角色相同 |
| `CARDBI_P0_PYTHON_PATH`、`CARDBI_P0_PYTHON_SHA256` | PowerShell 使用的绝对解释器路径及审批摘要 |
| `CARDBI_P0_SERVICE_ACCOUNT`、`CARDBI_P0_SCHEDULER_TASK_NAME` | host baseline 当前身份及单一调度任务 |
| `CARDBI_P0_TIME_SYNC_EVIDENCE_PATH`、`CARDBI_P0_TIME_SYNC_EVIDENCE_SHA256` | 根内独立时间同步证据及审批摘要 |
| `CARDBI_P0_DOCKER_PATH`、`CARDBI_P0_DOCKER_SHA256` | 固定 Docker CLI artifact；仅用于只读采集 3306/3307 容器事实 |
| `CARDBI_P0_MYSQL_CLIENT_PATH`、`CARDBI_P0_MYSQL_CLIENT_SHA256` | 固定 MySQL client；仅查询 `cardbi_test` 的 schema/安全投影 |
| `CARDBI_P0_MYSQL_TEST_HOST/PORT/DATABASE/USERNAME/PASSWORD` | 隔离的测试证据连接；前四项必须精确为 `127.0.0.1/3307/cardbi_test/cardbi_test`，密码只进入子进程环境 |
| `CARDBI_P0_MYSQL_TLS_CA_PATH`、`CARDBI_P0_MYSQL_TLS_CA_SHA256` | 测试实例批准 CA 及摘要；证书身份必须覆盖字面量 `127.0.0.1` |
| `CARDBI_SMARTBI_CAPABILITY_PROFILE`、`CARDBI_SMARTBI_CAPABILITY_PROFILE_SHA256` | 规范 capability 文档及审批摘要 |
| `CARDBI_SMARTBI_PROFILE_MODE`、`CARDBI_SMARTBI_PROFILE_ROOT`、`CARDBI_SMARTBI_ACCOUNT_KEY` | managed-service 既有加密 profile/account 绑定；不打印值 |
| `CARDBI_SMARTBI_EXECUTABLE`、`CARDBI_SMARTBI_EXECUTABLE_SHA256` | 精确获批制品；观察版本从持有制品读取 |
| `CARDBI_SMARTBI_TOOL_EXPIRES_AT_UTC`、`CARDBI_SMARTBI_CREDENTIAL_EXPIRES_AT_UTC` | 与受管 attestation/readiness 一致的权威工具/凭证有效期；native 也报告时须精确一致 |
| `CARDBI_P0_HOST_BASELINE_SHA256` | 人工审批后的 baseline 文件摘要；验证器仍会重采集全部事实 |
| `CARDBI_P0_CAMPAIGN_ID`、`CARDBI_P0_MANIFEST_SHA256` | PowerShell 使用的冻结范围及摘要 |

同时注入获批 capability/artifact/profile 绑定及生产 OPERATOR 的标准 `CARDBI_MYSQL_*` 公共/TLS/pool/timeout/角色配置；它们供权威 readiness 验证受管部署的生产库，与上述隔离测试证据连接不能混用。仅正式执行路径绑定既有加密服务 profile，不再加载明文 SmartBI 密码创建临时配置。RAW、staging、temp 与证据目录应专用、互不嵌套、拒绝链接/reparse point；ACL 只允许服务身份、SYSTEM、Administrators。证据输入与授权清单本身敏感，只有安全报告可进入普通运维输出。

capture、current-capture 和 readiness 子进程均传递上述五项 capability/profile/account 配置，不再传递旧 `CARDBI_SMARTBI_TOOL_VERSION`。baseline 从持有的获批制品观察有界不透明版本，并精确核对 V2 attestation 的制品/版本/capability 及当前 profile 身份/ACL；不以 settings 默认值或环境声明充当版本证据。历史 canonical attestation 继续可读，但不能授权新 baseline 或新执行。测试库精确要求 revision `20261013_10`；生产 readiness 另行验证当前 revision10 定义、签名和授权，不以旧过程数量代替。

## 冻结 manifest 与零效应预检

以下命令中的占位符须替换为受管部署中审批的值；命令名来自现有接口，正式运行前仍须核对集成后的构建。manifest 固定两个机构、2026-08-01 至 2026-08-07、14 个单元和单日参数，不设正数业务行数上限。来源 argv 必须显式 `--limit 0`，不是省略 limit；默认预览不构成全量。不得扩展范围或重新排序。

每单元只准一次正式来源启动，无自动来源重试；scheduler 自动重启、人工重跑或重新注册都不能重置预算。首次启动前重绑新 capability 须先证明 formal effect 为零，重新绑定 manifest、attestation 与 operator approval。任何正式效应已消费后不得静默重绑，须 safe-stop 并遵循既有明确 continuation 政策；该许可只面向后续未启动单元，不授权第二次启动已消费单元。

正式结果要求权威 total = returned rows = parsed rows = manifest rows。先固定并散列原始字节，按 BOM 与精确有序 29 列表头唯一检测严格 UTF-8、UTF-8 BOM、GB18030；未知/歧义编码、替换解码、模式/行数/机构/日期或禁止卡数据门禁失败均不能发布。原始字节不变，canonical `data.csv` 为无 BOM UTF-8；新 SourceEvidenceV2 绑定检测契约/编码、原始 size/SHA、CLI 与 capability 身份，历史 GB18030 V1 只读验证/重放，不改写或 V2 降级。RAW Package Contract v1 仍为下游边界；样例八章、按币种金额、能力状态及同一快照的 API/HTML/PDF/CSV 语义不变。

```powershell
python -m cardbi.operations.p0_validate manifest --output <managed-path>
python -m cardbi.operations.p0_validate readiness --campaign-id <id> --manifest-sha256 <sha>
```

manifest 无 DB 角色、无来源访问。输出 basename 必须为 `manifest.json`，位于证据根内已存在的目录；文件不存在时独占创建，拒绝覆盖、个人目录、越界、链接、UNC、设备或 ADS 路径。report 同样限定 basename `report.json` 或 `report.md`。每次留档使用新的受管子目录，不覆盖历史证据。

operator 人工核对 manifest 和摘要，按既有 Task 2/3 审批接口完成 registration/managed-node approval；本 CLI 不自动注册、批准或绕过门禁。readiness 使用 OPERATOR，只调用 readiness 及其独立定义校验过程，额外只读会话身份/TLS/授权元数据，不读取业务行或修复环境。输出 census 是观察值：探测不可用时 `capability_state=unavailable`，`census=null`、`unit_count=null`、`readiness_sha256=null`，即使旧内部接口返回全零 sentinel 也不得输出这些零。

PowerShell 7 脚本使用批准计划规定的显式路径/模式参数，其余配置仅来自上述环境：

```powershell
pwsh -NoProfile -NonInteractive -File ops/p0/capture-round3-host-baseline.ps1 `
  -OutputPath <managed-evidence-root>\round3-host-baseline.json

# Task 7：只接受当前 formal source effect 全零
pwsh -NoProfile -NonInteractive -File ops/p0/verify-round3-preflight.ps1 `
  -BaselinePath <managed-evidence-root>\round3-host-baseline.json `
  -RequireZeroFormalSource `
  -OutputPath <managed-evidence-root>\round3-preflight.json

# Task 9：按 14 个单元逐项验证正式执行证据
pwsh -NoProfile -NonInteractive -File ops/p0/verify-round3-preflight.ps1 `
  -BaselinePath <managed-evidence-root>\round3-host-baseline.json `
  -ExpectedCampaignId round3-p0-capability-validation-v1 `
  -OutputPath <managed-evidence-root>\round3-final-verification.json
```

基线与验证输出都必须位于 `CARDBI_P0_EVIDENCE_ROOT` 下且以 exclusive-create 写入。基线由操作者另行审核并把文件 SHA-256 配置为 `CARDBI_P0_HOST_BASELINE_SHA256`；验证器不会仅信任该摘要，而会再次采集并逐字段比较当前 service account、完整 scheduler principal/actions/triggers/settings/enabled 配置摘要、CLI/Python/Docker artifact、受管根 ACL、时间同步证据、attestation，以及 3306/3307 容器 identity/start time/restart count。RAW、staging、temp 三个来源根的当前 ACL 会按稳定记录单独形成 `source_root_acl_evidence_sha256`，并与 attestation 的 `approved_root_acl_evidence_sha256` 精确比较；仅验证已批准摘要的格式不构成 ACL 证明。Scheduler XML 采用属性稳定排序、保留具执行含义的子项顺序后散列，输出不包含 action 路径或参数正文。任一事实变化均 fail closed。

两种验证模式互斥。Task 7 的 `-RequireZeroFormalSource` 首先在隔离 `cardbi_test` 上验证数据库身份及精确 `alembic_version=20261013_10`，再直接按冻结的 14 个 `source_resource_id + institution_id + business_date` 组合清点全部 Round 2 source attempt、contained child、package、ingestion attempt、committed input、execution intent 及未挂接证据；该步骤不依赖 campaign 已注册，任何既有效应都拒绝。随后它通过生产 OPERATOR 连接独立调用现有 `p0_validate readiness`，只有 `cardbi_dev` 的精确 revision10 schema/routine definitions、grants、approval、V2 canonical attestation、生产 TLS 和 readiness 全部为 READY 才成功；未注册 campaign 或探测不可用只能返回 NOT_READY，不能形成伪零 census。输出把 `test_database_evidence` 与 `production_readiness_evidence` 分开绑定；测试库 schema/head 不能证明生产 readiness，生产 readiness 也不能替代测试库 census 的 schema/head 证据。

Task 9 的 `-ExpectedCampaignId` 将证据完整性与覆盖/结果分开验证。已尝试单元必须为 `formal_launch_consumed=1` 且恰有一个 durable attempt；child 为 0 只接受 revision08 延续规则认可的 `failed_before_child` 安全分类，RAW 或 input 完整则 child 必须为 1。出现权威 `control_state=halted` 停止单元后，后续单元可以保持 `formal_launch_consumed=0`、attempt=0、child=0，但必须是连续的真正未尝试后缀。若后来按批准的 `unit_local` 流程继续，每一个实际尝试的后续目标都必须具有唯一 continuation audit，并精确绑定最近阻断单元、更新后的 readiness/approval、目标 intent 与 source attempt；审批必须晚于停止证据且不被启动前更新审批取代，前序安全链仍须通过只读验证。未经批准、目标或阻断单元不匹配、审批过期、跳过单元、重复来源启动，或真正未尝试后缀之后再尝试，均失败关闭。无停止证据却出现未尝试单元、unknown 或任何矛盾也失败。每单元还交叉核对 derived state、RAW 完整性等式、输入质量等式、不可变 lineage 和工具身份。成功输出的顶层 status 只表示 `evidence_verified`，并分别给出 `coverage_state`、`outcome_state`、attempted/unattempted 数量；safe-stop 不完整覆盖为 `incomplete_safe_stop/stopped_incomplete`，不得显示成完整执行或 publication-ready。两种模式的直接证据查询都只连接字面量 `127.0.0.1:3307/cardbi_test`，强制 `VERIFY_IDENTITY`、批准 CA 和非空 `Ssl_cipher`，并重新确认 3306 未变化；Task 7 另以生产 OPERATOR 连接完成权威 readiness。脚本不发起 SmartBI BI 查询；重采集 host facts 时可对持有的获批 CLI 制品运行 `--version` 非业务命令以核验观察版本。

capture 只读取当前身份、OS、调度配置、根 ACL、固定制品、批准时间证据、attestation 和 Docker 端口事实，写入指定的独占 baseline JSON，stdout 只含固定安全事件。它通过批准 Python artifact 直接调用 `ManagedNodeAttestation.from_json_bytes`，重新计算完整 canonical body SHA-256，并以 `SmartBiSettings.from_env` 核对 CLI 身份及工具/凭证有效期；过期、未来或超龄证据 fail closed。它可对持有的获批 SmartBI CLI 制品运行 `--version` 非业务命令以观察版本，不发起 BI 查询，也不自行生成数据库/TLS attestation 或证明时间同步。baseline 的哈希由 operator 独立审批。

verify 先用同一采集器重建当前事实并和 baseline/attestation 精确比较，再执行上述安全投影。所有子进程先进入带 `KILL_ON_JOB_CLOSE` 的 Windows Job Object，目标程序只有在 job 绑定成功后才启动；读取 stdout/stderr 时同步按字节计数。任一流超限或超时都会终止整个 job 并确认 active process 已归零，即使直接父进程已退出而后代仍持有管道也不能绕过清理。无法确认进程树已清空时返回固定 `PROCESS_TREE_CLEANUP_UNCONFIRMED`，不得吞掉清理失败；原始 stderr/stdout 不写日志。漂移、unknown 或证据矛盾同样 fail closed；不会执行 `execute-next`。

## 一次一个单元

```powershell
python -m cardbi.operations.p0_validate status --campaign-id <id> --manifest-sha256 <sha>
python -m cardbi.operations.p0_validate execute-next --campaign-id <id> --manifest-sha256 <sha>
python -m cardbi.operations.p0_validate ingest --campaign-id <id> --ordinal <1..14> --manifest-sha256 <sha>
python -m cardbi.operations.p0_validate report --campaign-id <id> --manifest-sha256 <sha> --output <managed-path>
```

| 命令 | 执行身份与效应 |
| --- | --- |
| status/report | OPERATOR，只调用安全 status/report 过程；不加载来源 runner 或 SmartBI 凭据配置 |
| execute-next | COLLECTOR 来源写入；先用独立 OPERATOR 身份完成 renewed readiness。门禁通过后才进入 managed profile 绑定与执行路径；单次最多一个来源单元，无循环，无自动重复来源启动 |
| ingest | INGESTION，调用 Task 4 RAW-only 服务；只处理所选 ordinal，核验确定的 RAW/输入绑定，不调用来源 |

execute-next 的 operator 凭证仅用于零来源效应门禁，不授予 collector operator 权限。各命令用自己的环境角色配置，不能传入 `--role` 改权。未知/额外/重复参数、错误摘要、ordinal 非规范整数、错误输出路径会在构建后端前拒绝。

一旦失败、unknown effect、未知提交或附件 pending，保留 RAW、intent、输入证据，立即停止该单元。检查安全状态及数据库权威证据；禁止重跑来源命令以验证差异。只有已审批 continuation 才能让协调器选择后续未启动单元；本 CLI 不新增 continuation 审批命令。输入恢复只用 ingest 原 ordinal 的 RAW-only 路径，禁止以 execute-next 代替。首次/后续真实执行还必须遵守 Task 7–9 的审批和不可重跑契约。

个人 `personal-nonformal` 探针仅允许另行批准、冻结范围外的正数有界单元；一次启动、无自动重试，仅留安全摘要并删除临时导出。结构上没有 publisher、正式 ledger/P0 repository、MySQL/ODS、warehouse 或 report 依赖，不能注册/消费 P0、发布 RAW、推进 checkpoint、构建快照或发布报告。不能把其结果、已删除的一行观察或合成夹具导入 campaign；禁止任何来源查询探索兼容性或解释差异。

回滚必须整体选择此前获批且有效的 executable、capability profile 和加密服务 profile，配套构建/任务定义并更新审批、baseline 与 readiness。不得改写 RAW/ledger、倒退 checkpoint/报告指针、重试未知源效应或恢复明文/个人生产认证。无兼容部署身份则采集 unavailable，上一已发布报告快照保持可读；尚未发布时保持 unavailable。

## 状态、比较和输出契约

每单元独立展示 `source_effect`、`raw_state`、`input_state`、`campaign_state`。显示优先级：`input_committed > raw_complete > unresolved > failed > source_attempted > not_attempted`。输入失败或未确认附件不会抹去 complete RAW；campaign halt 不改写 RAW/input。总计只有全范围每个成员的该项计数均有证据时才求和，否则 value 为 null；真实已验证零的 value 为 0。部分已知单元不能当作完整覆盖。

报告列出覆盖、质量计数、身份/工具证据和 2026-08-01 两次历史观察的比较。AUB 37,069→23,220、SwiftPass 14,052→8,921 只是比较背景，不是新批次成功断言。差异原因只允许六项：source_change、parameter_mismatch、schema_change、candidate_key_failure、same_key_content_change、incomplete_extraction。没有原因证据时保持 unknown，禁止猜测，也不得因此重取。

revision08 安全 OPERATOR 投影返回正交状态、逐单元协议计数、RAW/run/input 不透明摘要、CLI 身份和聚合质量计数；它不返回路径、源行、原始错误正文或内部 surrogate ID。PowerShell 的 Task 9 只对隔离 `cardbi_test` 使用额外的只读逐单元安全分类查询，并且最终输出仍只有聚合结果。不得以直接业务表授权或扩大生产 OPERATOR 权限补充证据。

stdout 仅一行 JSON：`{schema_version:1,event:"P0_RESULT",command,exit_code,payload}`；操作类 payload 只有 ordinal 与 display_state，readiness 为固定字段，status/report 为规范报告模型。错误时 stdout 为空，stderr 仅一行 `{schema_version:1,event:"P0_ERROR",command,exit_code,safe_error_code}`。不会打印原始异常、命令、路径、账号、PAN、授权码或源行。PowerShell 仅 stdout 输出固定 `P0_PREFLIGHT` 事件。

| 退出码 | 含义 |
| --- | --- |
| 0 | 请求完成；不自动等于整个 campaign 或数据发布完成 |
| 10 | invalid：参数、角色或输出边界拒绝 |
| 20 | not_ready：受管节点/readiness 未满足 |
| 30 | stopped：campaign 已停止或没有当前执行许可 |
| 40 | failed：已知操作失败/证据扫描有发现 |
| 50 | unresolved：来源/输入/附件结果未知或中断 |
| 60 | internal：安全边界内部错误，需要调查 |

## 证据扫描与事件升级

```powershell
python -m cardbi.security.evidence_scan --tracked --evidence-root <path>
```

从仓库根运行，扫描 tracked 文件及独立的可共享证据目录；不要指向 RAW 根、个人目录、`.env` 或 `.idea`。只扫描 UTF-8 普通文件；二进制、无效 UTF-8、超限文件、读失败、链接/reparse point 均作为失败发现，不能静默跳过。每文件上限 8 MiB。普通报告不保存 source CSV、原始授权数据、全命令或秘密；受控 RAW 留存不等于可共享运维证据。

扫描 stdout 固定字段 `schema_version,event,files_scanned,findings,clean`；findings 只有 rule ID 到计数，不含路径、匹配字符串、行号或摘录。规则覆盖 credential、dsn、personal_path、source_command、authorization_data、source_rows、full_pan；安全且已批准的脱敏 synthetic 数据可用于测试。无发现返回 0，有发现/无法扫描返回 40，参数无效 10，内部错误 60。此扫描器是确定性保守门禁，不能代替人工敏感信息复核或已批准的组织秘密扫描工具。

发现禁止卡数据或秘密：限制相关文件访问，停止来源/输入后续操作与发布，向批准的安全运维通道升级安全代码和计数；不得粘贴实际命令、文件内容或账号。差异记录只分析已有证据，不发起重跑。认证/CLI 过期、schema 漂移、摘要矛盾、授权不匹配、unknown effect/commit 均要求 operator 调查与新的明确审批。

## 延期验证清单

本轮没有执行下列命令，未证明运行通过：

```powershell
python -m pytest tests/unit/p0/test_report.py tests/contract/test_p0_operations.py tests/contract/test_p0_preflight_scripts.py tests/unit/security/test_evidence_scan.py -q
python -m ruff format --check src tests
python -m ruff check src tests
python -m mypy src
```

以上是原 Round 3 延期记录，不证明当前树验证状态。本次 Task9 文档切片只运行指定文档的敏感信息扫描和 diff 检查，不运行代码测试、PowerShell 预检、MySQL 或来源请求。Task9 后续须提供合成 native CLI（UTF-8/BOM/GB18030、零行、权威行数、未来版本、漂移、恢复、启动不确定/取消、P0 外部启动计数不超过一次）集成证据，之后才有最终软件验收；即使通过也不能替代尚未满足的受管节点/加密服务 profile/readiness 和正式源验证。
