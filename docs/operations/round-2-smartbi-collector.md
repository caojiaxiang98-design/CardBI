# Round 2 SmartBI 托管采集器运维

## 生产边界与前置条件

生产环境不支持本地 CLI 登录，也不依赖个人电脑、个人配置目录或交互式会话。一个任务只处理一个获批来源别名、一个机构和一个 Asia/Shanghai 自然日；禁止日期范围和生产行数上限。准备固定的 Python 3.14、以 wheel 安装到专用 venv 的 CardBI、经审批并固定 SHA-256 的 SmartBI CLI、gMSA 服务账号、独立 MySQL collector 账号以及受 ACL 保护的 RAW、staging、temporary、日志目录。collector 仅能读写四张 SmartBI ledger/package/checkpoint 表，不能访问 ODS、input version、其他 schema、DDL 或授权管理。

当前状态（2026-10-16）：Windows 包装器已切换到 capability/V2 配置闭集，保留精确制品、ACL 和 profile 绑定。离线合成测试不代表受管节点 READY；服务身份、CLI 创建的加密服务 profile 和 renewed readiness/审批仍须在实际部署满足。本手册不授权真实来源查询。

## Capability 与制品审批

CLI 版本只记录为有界、不透明审计文本；不得按版本白名单选择命令、结果解析器、编码、profile 或重试策略。兼容升级不必改 CardBI 代码，但必须重新批准精确可执行路径/SHA-256，并批准已支持 capability profile 的规范 SHA-256。首个 profile 的闭合标识如下：

| 字段 | ID |
| --- | --- |
| profileId | `smartbi-native-query-v1` |
| commandContract | `business-view-query-v1` |
| resultContract | `native-ok-data-meta-v1` |
| fullExportContract | `explicit-limit-zero-v1` |
| encodingContract | `exact-card-order2-header-detect-v1` |
| profileContract | `cli-existing-encrypted-profile-v1` |

capability JSON 仅含 `schemaVersion=1` 和上述闭合 ID，不允许任意 argv 模板、URL、路径、账户、JSON 指针或正则。规范文档摘要与 executable 摘要是分别审批的事实，须贯穿 attestation、renewed readiness、intent、attempt 和 V2 RAW 来源证据。允许忽略额外 native 字段的前提是必需语义已验证；必需字段缺失、重复、类型改变或矛盾均停止。改变 command/count/output/profile/encoding 语义须新增经测试的 capability，不能靠版本判断或帮助文字猜测。

不发明独立健康命令；非业务版本观察仅作审计，帮助文本不是机器权威证明。工具/凭据到期来自供应方或账号管理系统的受管 attestation UTC 证据；到期即在源调用前失败，native 也返回到期字段时须精确一致。非查询预检验证规范化非 reparse 路径、稳定制品、capability 摘要、Python 3.14、CardBI wheel 发行身份/来源和 profile 身份/ACL。CardBI wheel 版本校验不等于 CLI 版本门禁。

## 受管环境注入与验证

部署系统从批准配置/秘密系统注入 `CARDBI_SMARTBI_CAPABILITY_PROFILE`、`CARDBI_SMARTBI_CAPABILITY_PROFILE_SHA256`、`CARDBI_SMARTBI_PROFILE_MODE`、`CARDBI_SMARTBI_PROFILE_ROOT`、`CARDBI_SMARTBI_ACCOUNT_KEY`，以及 executable 路径/摘要、权威到期证据和独立 MySQL collector 配置。包装器仅向采集子进程传递此闭集；版本/import 预检子进程不接收 profile/account 或数据库秘密。只核对名称/存在性，不显示值。旧 SmartBI 用户名/密码/server URL 和 `CARDBI_SMARTBI_TOOL_VERSION` 不再转发；CLI 观察版本来自持有的获批制品。

## 凭据迁移与加密服务 profile 配置

凭据迁移指将采集授权切换到批准的服务身份及其独立加密 profile，不是迁移个人配置文件。先停止旧调度并确认源进程树退出，在采集进程外按供应方 CLI 的已审核流程，为最小权限服务账号独立配置加密 profile；保留原有 ledger、intent 和 RAW 证据。旧明文临时 profile 流程已退役，不得为兼容旧包装器恢复该流程；既有加密服务 profile 由运维管理，采集结束时不得将其作为临时文件删除。

正式 mode 为 `managed-service`。运维须先在采集进程外，以批准服务身份按供应方 CLI 的已审核流程配置或刷新加密 profile；具体 provisioning/rotation 命令以获批 CLI 操作接口为准。CardBI 仅绑定已经存在的 CLI 加密 profile root 与 account 引用，不读取、解析、复制、解密或创建配置，不从个人 profile 搬运配置，不搜索用户主目录，不向 argv 传密码，不回退个人会话。不得打印凭据、account 引用、profile 路径、环境值或完整命令。

profile 目录须专用、服务账号所有、ACL 限制、无 symlink/junction/reparse point，根身份及 ACL 摘要纳入 host baseline/attestation。服务账号仅获程序读取/执行及受管根必要权限。RAW、staging、temp 专用且互不嵌套；预检失败不得创建 profile、CSV 或修改 ACL。子进程只接收显式闭合环境，不能转发其他应用秘密。account 引用、profile 路径和环境值都不进入普通日志/证据。

轮换时停止调度并确认全部源进程树退出，保留现有 intent/ledger/RAW。在采集进程外刷新加密服务 profile，重新确认 account 绑定、目录身份/ACL、权威到期值，更新基线、attestation 与 operator 审批后再做非查询预检。轮换不重置已消费 P0 单元，也不允许查询验证凭据是否可用。

## 安装、预检与启用

1. 暂停旧调度，确认旧进程树退出，备份账本并保留未决效应；在不可原地修改的制品目录准备批准 wheel/CLI。
2. 计算并审批精确 CLI 路径/SHA-256、观察版本和 capability 规范摘要，用录制/合成夹具验证已有契约；不发生产来源查询探索兼容性。
3. 按上一节配置既有加密服务 profile，核对最小权限、受管根、独立 MySQL 8.4 的注入 DSN/TLS、时间同步及到期证据。
4. 捕获新 host baseline/attestation，operator 审核后执行非查询预检及 renewed readiness。历史 attestation 可读，但迁移截止后不能批准新执行。
5. 仅在集成验收及明确执行审批后启用匹配的任务定义。普通调度的 `install-cardbi-extraction-task.ps1` 安装任务，`invoke-cardbi-extraction.ps1` 执行预检/采集；启用前须核对其实际接口与本手册契约一致。冻结 P0 必须通过正式协调器，每单元最多一次正式来源启动；禁用可能造成额外来源启动的自动重启/补跑，不能用普通每日任务绕过 P0。

预检成功不等于来源验证成功。P0 外也只允许对已分类、已证明没有源效应的失败有界退避；unknown、已产生输出或矛盾证据只能恢复，不能重启来源。

## 全量、编码与 RAW 证据

正式命令契约显式携带 `--limit 0`，一个资源、一个机构、相等起止日期；无正数生产行数上限，不依赖默认十行预览。此处只说明契约，不给可复制的完整源命令。输出为 held staging 内独占 run 文件，参数分 argv、`shell=False`。native `ok/data/meta` 须严格 UTF-8 JSON、唯一键且有大小/深度上限；输出身份须与请求文件一致，权威 total = returned rows = parsed rows = manifest rows，缺少权威 total 的结果不能发布，合法零行也必须通过同一完整性检查。

先取得稳定原始快照并计算摘要，再检查 BOM；只接受契约支持的 UTF-8 BOM，无 BOM 时严格 UTF-8/GB18030 配合精确有序 29 列 `card_order2.v1` 表头，必须恰有一个成功候选。未知 BOM、错误/重排表头、替换字符解码、歧义、源文件变化或超限均失败关闭；不得采用系统区域设置或 native 自报编码。全文件仍受字段、记录、列宽及行数限制，卡数据/机构/日期硬门禁不变。

原始 CSV 字节不变，记录 size/SHA-256/detected encoding；canonical `data.csv` 为无 BOM 严格 UTF-8。下游 RAW Package Contract v1 的 manifest、hash、`COMPLETE` 和消费边界不变；新包 SourceEvidenceV2 绑定 encoding detector ID、编码、原始文件身份/大小/摘要、CLI 摘要/观察版本、capability ID/摘要和保留分类。历史 GB18030 SourceEvidenceV1 继续验证/重放，不改写，V2 生产者不能降级 V1。不需要 ODS/DWD/DWS/ADS 业务表或报告快照迁移；P0 控制面迁移另按 Task8 审核。

## 非正式个人探针

`personal-nonformal` 只绑定既有个人 profile 和显式 account 引用，单次另行批准、正数有界 limit、冻结 P0 之外的单元，一次启动且无自动来源重试。只共享纯检查/解析边界，不具备 publisher、正式 ledger/P0 repository、MySQL、ingestion、warehouse 或 reporting 效应；不能注册/消费 P0、发布 RAW、写 ODS、推进 checkpoint、构建快照或发布报告。只留安全摘要，临时导出验证后删除。

2026-10-13 的一行探针仅观察到资源/参数、29 列 UTF-8 及 native envelope；导出已删除，不能证明全日覆盖、去重总量、加密服务 profile 就绪或正式 readiness。本次不重复探针；新的真实探针或正式来源验证需独立批准，禁止把来源查询当兼容性实验。

## 手工恢复与状态

值班流程覆盖健康检查、重试、包恢复、模式漂移、行数不一致、告警、磁盘与保留期管理。

普通调度的最后运行时间和任务退出码可用 `Get-ScheduledTaskInfo` 只读检查；任务成功不等于来源完整性或 P0 就绪，仍须核对 ledger 和安全事件。

只恢复一个明确单元；先只读检查状态和证据，不调用抽取命令来检查能否恢复。冻结 P0 的恢复/后续单元只能走 [Round 3 手册](round-3-p0-validation.md) 的审批路径。

先核对 ledger、候选包、`COMPLETE`、`producer-result.json` 及全部摘要。不确定提交必须先查证；包恢复不得删除 ledger。恢复会用与在线结果相同的严格校验器核对嵌套结果、批次、状态、行数、工具版本及两个到期时间。`CARDBI_SMARTBI_LEASE_SECONDS` 必须严格大于单次 `CARDBI_SMARTBI_TIMEOUT_SECONDS` 加 15 秒强制终止/回收/清理预算，直接构造和环境加载都会拒绝不安全组合。运行中租约由独立心跳续期；任何普通心跳异常都按租约丢失安全关闭，跳过优雅等待、立即强制终止并同步确认源进程树退出，然后才允许调用返回，同时禁止转换、发布和确认。

每次尝试在启动 CLI 前，必须在当前租约和 fencing token 下持久化 `active` source-effect；只有 runner 同步确认整个进程树退出后才能持久化 `stopped`。崩溃、启动/终止结果不明或停止状态无法确认时，ledger 保留未决标记。租约过期后的采集/恢复事务将 `active` 或 `launched` 转为 `unknown`，记录 UTC `source_effect_unknown_at_utc`，保留 attempt/unit/generation 和启动身份，并继续阻断来源调用。

启动事务按 unit→attempt 持锁，验证租约所有者、有效期、fencing token、精确代次、`active` 状态及不存在解除审计。锁内只创建受控子进程（Windows 挂起创建并加入 Job；POSIX 独立进程组中的管道门禁），记录 `launched`、随机 `source_launch_id`、PID 和 UTC 创建时间。POSIX 还要求 Python/内核支持按文件描述符执行（`os.execve` 位于 `os.supports_fd`），并要求获批 CLI 是原生可执行文件；runner 将已校验的打开文件对象作为唯一继承描述符交给门禁 bootstrap，释放时按该对象执行并在源进程映像中关闭描述符。只有提交明确成功后，runner 才恢复执行或释放管道门禁；业务查询和等待结果不占用该事务。创建失败时回滚且不会查询来源；创建后连接丢失、提交失败或提交结果不明时，同步强制终止并确认进程退出，保持未决效应，绝不通过查账确认后继续启动。恢复及 operator 事务使用相同锁序，在启动事务后串行处理。已经提交但尚未恢复执行的子进程也属于取证范围，不能把“尚未调用来源”当作“进程不存在”。已 acknowledged 单元仍可幂等返回完成。

异常解除使用独立 `cardbi_operator` 数据库身份；该凭据不得部署到采集主机、Task Scheduler 环境或采集包装器。先由两人控制的外部取证流程生成不可变进程缺失制品，制品至少包含稳定进程树身份、检查范围、检查结果、当前 `source_effect_generation` 和 UTC 观察时间；保存到获批只读证据库后计算 SHA-256。受控运维程序仅调用类型化库边界，提交精确 unit/attempt/generation、经验证的操作人身份、规范 `urn:cardbi:process-absence:<uuid>` 引用、小写 SHA-256、24 小时内 UTC 观察时间及固定 `process_absence_verified` 原因。

审计写入必须通过 `record_smartbi_source_effect_resolution` 存储过程；operator 只有该过程的 EXECUTE 和审计表 SELECT 权限，不能直接 INSERT、UPDATE、DELETE 审计，不能查询交易、ODS、SmartBI ledger 或执行 DDL/授权。过程按 unit→attempt 顺序持锁，仅接受 `unknown`；`active`、`launched`、`none`、`stopped` 一律拒绝。代次必须完全相等，观察时间必须不早于 `source_effect_unknown_at_utc`，不得缺失或位于未来。数据库记录连接的 `USER()`（包含连接来源），而非存储过程定义者的 `CURRENT_USER()`，调用方不能传入数据库身份。collector 只能读审计，不能调用解除过程。每次来源激活在同一事务中递增代次；旧代次、未来代次、提前写入或未提交的审计均不能解除当前效应。未知提交必须逐项读回 unit、attempt、generation、来源范围、操作人、原连接数据库身份、证据引用/哈希、观察 UTC、原因和创建时间，任何不一致均保持未决。

升级须停止所有旧版采集器并确认其进程树退出、备份账本，在受控迁移窗口完成 `20261007_07` 和权限收口后再部署新代码。05 修复旧 04 的历史推断；06 将已有 active/unknown 转为 unknown、代次加一，并记录迁移时的 UTC unknown 时间，使旧 05 中可能提前写入的审计不能解除当前效应，原审计保留。07 增加启动身份与 `launched` 状态，不将历史未知效应推断为已停止。已有 acknowledged 单元仍保持幂等完成。新尝试从代次 0 开始。迁移账号需要 schema 内 CREATE ROUTINE/ALTER ROUTINE 及迁移期 DML 权限；迁移后重新运行权限收口脚本，授予 collector 对启动身份列的必要更新权限，保留 operator 权限边界。07 存在启动证据时拒绝降级；更早迁移的审计/代次保护仍有效，需保留证据并使用经过批准的备份恢复；不得删证据以绕过降级保护。安装过非正式实验 schema 的数据库仍须在迁移前核验其结构。

缺失、篡改、绑定不一致、过期、未来时间、数据库结果不确定且无法精确读回的证据均保持未决。不得仅因等待超时、租约到期、PID 瞬时缺失或人工直接改表而解除。

capability/profile/制品漂移、模式变化、行数不一致或编码未知时保留证据、阻止发布并告警，不自动重试。CLI/包损坏按审批恢复兼容部署身份，再运行非查询预检。认证到期按采集进程外加密 profile 轮换流程续期并更新权威 UTC 证据/审批；不得以查询测试续期，也不赋予额外来源启动许可。

## 稳定退出码

| 退出码 | 含义 | 操作 |
|---:|---|---|
| `0` | 成功、已确认或仅预检就绪 | 记录成功 |
| `10` | 来源/机构/日期参数无效 | 修正单一单元参数，不重试 |
| `20` | 已分类的来源抽取失败 | P0 无自动来源重试；P0 外仅已证明无源效应的合格失败可有界重试 |
| `30` | 环境、Python/CardBI 来源或 SmartBI 制品摘要预检失败 | 修复配置或恢复获批制品后重新预检 |
| `40` | 包装器内部失败或子进程输出不安全 | 保留安全日志，升级值班人员 |
| `50` | 预检/抽取超时或中断 | 核对进程、租约和 ledger 后决定恢复 |

日志只保留 `SMARTBI_EXTRACTION` 和 `SMARTBI_HEALTH` 等重建后的 allowlist JSON 事件；健康事件从 ledger/checkpoint、RAW 磁盘和受管到期设置取值，包含到期、认证、checkpoint 过旧、磁盘不足、连续瞬时失败、schema/count mismatch 和缺少最后成功等告警决策。原始 stdout/stderr、路径、命令、凭据和交易行不会持久化。

## 安装失败、回滚与卸载

安装失败时检查脚本签名、规范化本地路径、wheel 来源、CLI/capability 摘要、profile 身份/ACL 和 gMSA 授权；不得使用密码参数。回滚先停调度并确认进程树退出，选择此前获批且仍有效的 executable、capability profile、加密服务 profile 作为一致部署身份，配套兼容 CardBI 构建和任务定义，重新核对到期、baseline、attestation/审批及非查询预检。无兼容身份则停止采集，保留上一已发布快照可读；首次尚未发布则 unavailable。

回滚不改写 RAW/V1/V2、删除来源证据/ledger、倒退 checkpoint/报告指针、重启 unknown 源效应，不能恢复明文 profile、个人生产会话、隐式 preview 或版本白名单。P0 首次启动前仅在零效应证明与新 manifest/attestation 审批后重绑；已有消费效应时不得静默重绑，须 safe-stop 和明确 continuation 审批。

卸载命令：

```powershell
Stop-ScheduledTask -TaskName 'CardBI-SmartBI-card_order2.v1-101590000109' -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName 'CardBI-SmartBI-card_order2.v1-101590000109' -Confirm:$false
```

卸载不删除 RAW、ledger 或日志。按批准的保留期处理磁盘与归档；不得删除仍被 input version 引用的包。监控 ACL、磁盘、最后成功日、超时、模式漂移、行数不一致、续期和 MySQL 故障。

## 官方 API 替换边界

未来官方 API 只替换 `SourceExtractor` 来源适配器，继续产生同一 RAW Package Contract、ledger 身份和安全事件。替换前需独立 ADR、契约及对账测试；DWD/DWS/ADS 和报告不得感知 CLI/API 差异。
