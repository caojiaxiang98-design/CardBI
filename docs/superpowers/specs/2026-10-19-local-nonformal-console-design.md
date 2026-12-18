# 本机“非正式验证”采集与报告控制台设计

日期：2026-10-19（Asia/Shanghai）

状态：项目负责人已于 2026-10-19 批准设计和开发计划，开始实施。

当前授权：子任务协作；只做本机非正式验证控制台；正式采集禁用；不自动发起真实采集。

架构决策：[ADR-0003](../../adr/0003-local-nonformal-task-console.md)。

## 1. 已确认目标与边界

让用户在前端选择机构、日期和报告维度，查看将发生的来源请求，明确确认后启动后台任务，
观察真实阶段/失败原因，完成后打开报告，不再依赖开发者手写一次性脚本。

本机首版固定为 `local_nonformal`，CLI 账号固定为 `cardbi-v220`。
所有页面、API 结果和 HTML 均标注“非正式验证”；正式采集入口禁用。
本机验证不证明受管采集、正式 P0 或生产就绪。

本设计的默认上限、保留期和交互规则属于已批准开发范围，但不是已部署配置。

### 首版包含

- 独立本机登录、任务工作台、新建/预览/确认、任务列表及详情、报告预览与 HTML 下载。
- 完整日期批次采集、已有数据复用、持久化排队、进程容纳、超时、取消、人工重试确认及离线恢复。
- 严格校验/去重、隔离 MySQL 本地 ODS/input version、固定输入分析、对账和不可变本地报告快照。
- 查询来源、运行账号与所有资源限制由服务端配置，不能由浏览器覆盖。

### 首版不包含

正式运行/资格登记、自动来源重试、定时采集、任意 SQL/CLI 参数、账号管理/登录到 SmartBI、
钱包/发卡行等缺数据能力补齐、逐笔/卡号导出、本地 PDF/CSV 导出、多人或局域网公开部署。
现有正式页面及其导出功能不删除、不降级；本地模式不用正式导出队列。

## 2. 当前事实与本次要解决的问题

- 既有四页应用只读已发布报告；POST 路由用于导出，没有采集任务 API。
- 正式 `TrustedReportBuilder` 要求 reviewed qualification；不能直接接个人采集数据。
- `BuildMode` 目前只有 synthetic/qualified；正式库对应 CHECK 也只允许这两类。
- 既有个人探针最多 1,000 行、无 RAW/数据库/报告效应；不修改该接口的职责。
- AUB 2026-08-09 的 default 尝试被“引用”权限拒绝；另行批准使用 cardbi-v220 后，
  300 秒没有 CSV 或最终响应，结果为 timed_out。退出码 0 没有构成成功。
- 这些事实不足以证明 cardbi-v220 的全日采集能力，也不足以定位服务端耗时原因。

新控制台解决的是操作和可靠编排，不承诺更长超时一定能解决来源问题。
禁止自动重新执行上述历史尝试；它们只能登记为安全摘要，不能伪造成已验证输入。

## 3. 总体方案

```text
浏览器：选择范围/筛选 → 零来源效应预览 → 明确确认
                      ↓
本机 API：认证/授权/同源保护 → 冻结计划 → MySQL 持久化任务
                      ↓
独立本机 Worker：串行领取 → 复用或单次采集 → 校验 → 本地 ODS/input version
                      ↓
固定输入 DWD/DWS/ADS → 对账 → 冻结本地快照 → 短事务切换本地指针
                      ↓
浏览器查询进度/读取固定快照/下载同一快照的带标记 HTML
```

推荐独立控制台而不是把写入口直接塞进正式只读应用。复用既有样式、组件及纯业务代码，
新增路由可来自同一个代码仓库，但独立应用装配、端口、数据库身份、存储根与 cookie。
不引入 FastAPI BackgroundTasks 作为持久队列；HTTP 断开不影响已入队任务。

## 4. 范围、筛选和指标口径

### 4.1 采集范围

| 字段 | 首版规则 |
| --- | --- |
| 来源 | 固定 card_order2.v1 / 刷卡交易订单2；不接受浏览器资源 ID |
| 机构 | AUB 100570000001、SwiftPass 101590000109，按服务端授权范围交集，多选 |
| 业务日期 | 北京时间自然日，日历闭区间；默认昨日，不允许今天/未来 |
| 对比期 | 可选；等长、早于当前期且不重叠，显式选择，不自动猜同期 |
| 上限 | 当前期与对比期的日期并集合计最多 7 个自然日、最多 14 个机构日期单元 |
| 冻结范围 | 2026-08-01 至 2026-08-07 在首版本机模式硬拒绝，不借本机入口重跑 P0 |
| 已尝试历史单元 | 2026-08-09/AUB 明确显示既有失败摘要；需要新的单元级人工重试确认 |

每个实际来源命令的 start_date=end_date，显式 `--limit 0`。
跨多日是后台拆分，不是向 CLI 传入一个多日查询。机构×日期按日期、机构 ID 稳定排序。

### 4.2 报告筛选

| 维度 | 真实字段/标识 | 语义 |
| --- | --- | --- |
| 支付通道 | 支付通道id/名称 | 与所属渠道分开 |
| 所属渠道 | 所属渠道id/所属渠道 | 不使用笼统“通道”字段 |
| 商户 | 机构编号 + 商户号 | 缺失商户号不是实体，不能按名称猜身份 |
| 币种 | 商户币种 | 金额始终按币种，不隐式换汇 |
| 卡类型 | 卡类型 | 只展示来源已观察原值 |
| 支付类型 | 支付类型id/名称 | 不推断钱包 |
| 3DS | 3DS交易标签 | 不代表认证结果 |

机构/日期用于确定完整输入；其余条件仅筛选固定输入，不下推为 CLI 参数。
同一维度多选 OR、不同维度 AND；空数组表示全部。未知值与“全部”不是一回事。
商户选择器提交复合键，不提交跨机构不唯一 MID；名字仅用于显示，名称冲突显示 ID 辅助。
所有 ID 保留字符串和前导零，使用既有精确格式化 ID 映射，不做浮点或科学计数法还原。

来源完整性以整个机构日期单位为准；筛选后零行不意味着来源缺失。
只有完整输入上产生的真实空集合才显示零，零分母成功率显示不可用。
首版不提供“只看成功/失败”的全局过滤，避免把成功率的分母改变成成功子集；原始状态可在说明中查看。
小时先作为分析分布，任意小时范围过滤不在首版；所有请求/报告清楚显示来源时间解释及资格限制。

### 4.3 筛选选项来源

只从本地已验证输入、当前用户机构范围和所选日期提取，不调用 SmartBI catalog/meta/query。
无数据时允许先选机构日期并生成全范围报告，其余选项显示“采集后可选”。
采集后用户改变筛选会创建新报告任务，复用同一固定输入，不重新采集。
有部分数据时，不将部分选项标成全部可用，显示覆盖来源；提交值须在固定输入候选中重新校验。
本地没有对应维度选项时，非空筛选请求在预览阶段返回 DIMENSIONS_NOT_READY；不能接受任意 ID 后先采集再碰运气。
当前/对比期应用同一筛选口径；完整全日输入会包含多个渠道、商户与币种。

## 5. 前端页面与用户交互

### 5.1 工作台 `/local-validation`

持久横幅“非正式验证 / 本机个人 CLI”，账号卡片只显示 cardbi-v220，不能切换或输入密码。
显示本地预检状态、Worker 是否在线、排队/执行数量、最近任务和可打开的本地报告。
“正式采集”按钮禁用且解释原因；即使伪造请求，后端也拒绝。
本地预检只证明文件/权限/版本/库/Worker 配置，不标成“来源已登录、可全量采集”。

### 5.2 新建任务 `/local-validation/new`

顺序：日期/机构→可用数据覆盖→报告筛选→预览→确认。
预览显示复用输入、新采集单元、历史失败/未知单元、固定超时、是否要来源启动、预计单元数；
不展示没有证据的精确剩余时间或来源行数预测。
确认文案写明“为列出的缺失单元各授权 1 次来源启动；失败停止，不自动重采”。
管理员可修改的资源配置不放在此表单；浏览器不提交 executable/profile/account/path/limit/timeout。

### 5.3 任务列表与详情

- 列表有创建时间、日期范围、机构、状态、类型（采集+报告/只生成报告）、耗时、报告链接。
- 详情显示每个单元的来源/校验/入库阶段、已完成数量及真实计数，注明采集/报告两个不同阶段。
- CLI 不提供进度时显示“来源执行中，暂无线性进度”，只显示已完成单元数和耗时。
- 只有成功落盘核验后的计数可以展示；不把 stderr 当进度。
- 页面每 3 秒轮询；隐藏标签页降频为 15 秒，终态停止；刷新页面不提交新任务。
- 可以取消；失败任务只能“查看原因/离线恢复/申请单元重试”，没有无确认的通用重跑按钮。

### 5.4 报告页

沿用八章和共享 typed view model、设计 tokens、格式化、图表；展示固定 snapshot_id、输入版本、
机构日期、筛选、币种、指标版本、生成时间、来源/质量/非正式标记。
HTML 下载与页面绑定同一个快照。首版不开放原始 CSV、逐笔数据或卡号导出。
历史比较、趋势依赖实际连续覆盖；钱包、发卡行、BIN 国家、欺诈/拒付关联、未审批金额分桶明确不可用。

## 6. 预览、幂等与数据复用

预览写入本地 plan 记录但来源启动数恒为 0；有效期 10 分钟，绑定 actor、scope、
规范化请求摘要、覆盖版本、账号绑定指纹、制品/capability 摘要、运行策略版本。
确认需 `Idempotency-Key`；同 key 同请求返回原 job，不同请求返回 409。
过期/覆盖变化/绑定变化必须重做预览，不能静默扩大采集范围或增加预算。

2026-10-20 实现细化：Web 持久确认后返回 202 与真实 job_id，仅表示排队，
不表示来源已就绪或获准执行。Worker 在分配 attempt、预留预算及启动来源前，重新验证
授权、完整计划摘要、覆盖、绑定/制品/capability、策略、保留期与筛选选项；漂移使同一任务
安全失败，不自动更新计划、替换任务或恢复预算。队列等待不延长确认有效期。
2026-10-21 语义澄清：10 分钟约束预览计划的**确认提交时点**；排队不能把已过期的预览
变回可确认，也不能续期重试票据或增加来源次数。有效期内已持久确认的同一任务可继续排队，
不是另设“确认后必须在预览到期前启动”的期限。真正执行仍须通过上述全部即时校验；
已分配但从未预留的恢复只复用原任务/attempt/确认，不形成新授权。此澄清沿用既有 D3
实现契约，不改变来源执行超时、租约或一次性预算。
预览与维度发现委派给 Worker，仍为零来源效应；最多等待 2 秒，未完成返回安全 503、
opaque request_id 与 Retry-After，同幂等键查询原请求，不伪造计划。Web 不持有 Worker DSN 或 RAW 权限。

复用键：local mode + source + institution + business_date + account/profile binding generation
+ CLI artifact/capability + parser/dedup contract。读取时验证 RAW/输入摘要及成员完整性。
默认没有“强制刷新成功批次”；需要刷新时另行设计/授权，不因筛选变化或任务名称变化刷新来源。

已有可复用完整输入→只创建报告任务；同单元正在采集→返回现有任务/阻塞提示，不重复排队。
历史 failed/timeout/unknown 单元→不当作新单元自动采集，必须绑定旧 attempt 的一次性 retry confirmation。
注册旧临时尝试只读取精确名单中的安全摘要和散列，记录为已消费来源预算，不导入任何数据或重置次数。
同一个复用键在未知效应、取消未确认或损坏证据时锁定；新建另一个任务不能绕过锁定。
启动防重与锁定使用更高一级的逻辑键：mode+source+institution+business_date，**不含账号、profile、制品或策略版本**。
它与数据复用键不同；切账号、升级 CLI、更新 profile 或延长超时都不能把失败/未知单位变成“首次采集”。
这些变化只能使旧数据不再自动复用，仍须经过关联旧 attempt 的人工新预算确认。

## 7. 后台任务、状态机与恢复

### 7.1 进程和队列

API 与 Worker 是两个独立进程。MySQL 持久化队列与短事务 claim，来源并发固定 1。
Worker 另持有当前本机数据域的 OS mutex；DB owner token、lease 和 fencing 防止双领取。
不在持有数据库事务/行锁期间等待 CLI，不给网页进程注入 CLI 凭据或 collector 权限。

任务主状态：queued→running→succeeded；也可 failed/cancelled/unknown。
阶段独立记录：preflight / collecting / validating / input_committing / building /
reconciling / publishing。任务完成必须已有冻结快照和本地指针提交证据。
多单元串行，任一单元失败即安全停止后续单元，整体不生成缺日拼接报告。

### 7.2 来源启动状态

```text
planned → launch_reserved → child_contained → launched → extracted → validated
                                                        ↘ failed / timed_out / cancelled / unknown
```

数据库在创建 child 前持久化一次性启动预算；提交结果未知先查账本，不启动来源。
创建暂停进程、加入 Windows Job Object、记录身份并确认账本后才 resume。
预留预算不等于已经向服务端完成请求，UI 必须区分；崩溃窗口保守记 unknown，不靠猜测恢复成 planned。
CLI 只启动一次；它内部按已批准行为分页，不另发探测、计数查询或“补一页”请求。

### 7.3 超时与取消

首版建议默认单单元 1,800 秒，配置范围 60–3,600 秒，单任务最多 14 单元；
在确认前冻结，运行时不能无限续期，延长超时不被描述为来源问题的修复。
心跳 5 秒、lease 30 秒；来源执行通过独立监督持续刷新 lease，不用单线程长等待阻塞心跳。
取消/超时/lease 丢失均停止整个受控进程树并确认 active process=0；无法证明则 unknown 并阻止后续来源。
超时、取消或 cleanup_failed 优先于退出码 0，不能靠晚到响应改成 succeeded。
即使留下局部文件，也不直接进输入提交或报告构建。

排队任务取消无需来源启动；执行中显示 cancel_requested，确认进程停止后才 cancelled。
运行中断恢复：queued 且未预留预算的可重新领取；预留/启动中的只核对证据并锁定，绝不自动重发。
取消不能撤销已确认输入提交；已经原子发布的报告也不能通过取消倒退指针。

### 7.4 人工重试与离线恢复

来源重试必须管理员选择失败单元、选择闭合原因码（ACCOUNT_CONFIRMED / TIMEOUT_POLICY_CHANGED /
OPERATOR_REVIEWED）、确认 prior attempt、确认进程树已停止；首版不记录可能夹带秘密的任意原因正文，
服务端创建短效一次性重试票据，预览列出新的单次预算；旧记录不可改写。
unknown 必须先有本地效应核对/关闭证明，不能直接点重试。
本机进程树归零只证明本机清理，不证明 SmartBI 服务端查询已撤销；远端效应仍未知时必须保留该事实，
管理员需明确接受可能仍有远端查询的风险，才可确认新的单次本地尝试，不能把检查按钮当作来源成功/取消证明。
未曾执行的后续单元也需要新计划确认，不自动续跑被停止的任务。

验证、入库、构建、发布可基于同一已完整保存证据做离线恢复，不重新访问来源。
MySQL 瞬态故障仅按既有策略有限重试整段 DML；未知提交先查 receipt/input/snapshot/pointer。
“离线恢复”端点在类型和依赖上不能持有来源 runner。恢复与取消/重试都写审计。

## 8. 数据与报告流水线

1. 本地来源证据使用新 `cardbi.local-source.v1`，记录真实模式/启动/原始响应摘要/文件摘要及版本。
   保留原始字节；不是正式 RAW v1 COMPLETE 包或 SourceEvidenceV2，不调用正式 publisher。
2. 使用现有编码检测、精确 29 列、计数/机构/日期/禁止卡数据门禁，生成 canonical UTF-8。
   任一门禁失败，隔离访问、停止报告；禁止卡数据发现后不再复制到分析/展示存储。
3. 复用既有 parser、dedup 和隐私最小化行映射。相同键相同内容只接受一次；冲突/空键等证据保留。
   首版来源单位要求冲突=0、隔离=0；不能靠筛选排除坏行使整单位“合格”。
4. 短 MySQL DML 提交 local ODS immutable row versions、成员、质量和 local input version。
   跨选择输入仍检查同 candidate key 的矛盾版本，不把多个日期相加代替冲突判断。
5. 报告冻结每个单位的 input version 及全部成员摘要；复用 build_dwd/aggregate_dws/
   assemble_report/共享指标，构建八章 ADS。来源完整性统计与报告筛选交易指标明确分开。
6. 复用既有对账身份，检查 raw→accepted 分类、ODS→DWD 成员、success+failed、按币种金额、
   请求范围及全部模块状态；不查询 mutable current rows 作为历史依据。
7. 先持久化冻结 model 和 artifact 摘要，另一个短事务 CAS 切换仅属于本地 report 的 publication pointer。
   失败保留上一版；重新筛选创建新的 immutable snapshot，不能修改既有报告内容。

### 8.1 显式模式兼容

Python 契约新增 BuildMode.LOCAL_NONFORMAL=`local_nonformal`，保持历史 canonical bytes 不变。
对外本地 manifest envelope 版本为 `cardbi.local-report-input.v1`；共享 Python 分析 DTO 可携带显式 local mode，
不把本地 wire 内容宣称为正式 report-input v1，正式 wire 解析入口明确拒绝本地 envelope/mode。
本地使用独立 local input/receipt/snapshot 存储和本地 evidence wrapper；不伪造 qualification_id，
不把真实数据变成 synthetic，也不向正式表插入该 mode。正式 SQL CHECK 与 revision10 保持不变。

TrustedReportBuilder 和正式 snapshot/publication repository 必须显式拒绝 LOCAL_NONFORMAL，
包括 allow_synthetic=True 的测试配置；合成许可只能许可 SYNTHETIC，不能许可一切非 qualified。
纯 coverage/capability/reconciliation 的本地分支显式使用本地验证证据，只解释本地范围质量；
正式默认分支仍要求原 reviewed qualification，不以本地完整计数替代。
共享 view model 放入 `LocalReportEnvelope(mode, snapshot_id, request, model, provenance)`，
所有本地读取和 HTML renderer 必须要求这个 envelope，无法去掉标记当正式结果返回。

源时间按用户已确认的 Asia/Shanghai 解析、展示；本地来源不伪造受管时区资格。
共享 v1 manifest 中的正式确认条件不放宽，小时模块保留“本地时间解释/非正式来源”的降级说明。

## 9. 持久化、权限和文件存储

推荐独立 schema `cardbi_local_validation`，实际位置/名称由验证过的配置注入。
不得默认连接 cardbi_dev/cardbi_test、host3306、或另一个项目的实例。
部署提案可复用专属 MySQL 8.4 实例，不强制启动新容器；创建 schema/账号需另行授权。
所有新表 InnoDB、utf8mb4_0900_bin、显式主键、外键/唯一约束，金额 DECIMAL、时间 UTC。

| 表 | 核心职责/约束 |
| --- | --- |
| local_plan | actor、scope、request digest、coverage generation、expiry、确认状态 |
| local_job | request、actor、state/stage、cancel、owner/fencing、policy、safe error |
| local_job_filter | job+dimension+string value；商户含机构，不把核心筛选只藏在 JSON |
| local_job_unit | job+来源机构日期；链接 input 或 acquisition attempt，稳定执行序号 |
| local_source_unit | 唯一逻辑防重键、active attempt、generation；输入按绑定另选，不覆盖历史 |
| local_source_attempt | unit+ordinal、授权链、预算/进程状态、固定超时、版本、计数、效应 |
| local_launch_event | 唯一 attempt+launch kind；预留/contain/resume/cleanup 的不可变事件 |
| local_ods_row_version | 版本化候选键、隐私最小化分析字段、RAW/run provenance |
| local_input_version | unit、RAW/accepted/member digests、完整性/质量及提交 receipt |
| local_input_member | input+row version 精确成员，禁止泛化 fact upsert |
| local_report_snapshot | 本地 build identity、阶段摘要、固定请求、typed model、freeze state |
| local_snapshot_input | snapshot+input 及依赖摘要，精确历史输入 |
| local_report_pointer | report 本地 namespace 的当前快照及 CAS revision |
| local_artifact | 类型/owner/snapshot、相对安全对象键、摘要、size、expiry，无客户端绝对路径 |
| local_event | actor、action、对象、脱敏状态、correlation、时间；无原始响应和命令 |
| local_control_request | 2026-10-20 增补：类型化预览/维度/重试预览请求、幂等摘要、有效期及结果 plan 引用；不保存命令或任意 JSON |
| local_control_value | 增补：请求机构/筛选/复合商户及 Worker 认证后的选项规范化行；闭合 row_kind 与维度约束 |

最初 15 表保持既有语义；Task 7 通过独立本地迁移增加上述两表，不修改正式迁移或部署数据库。
这是为既有页面能力补齐持久化与最小权限边界的内部细化，不增加产品范围或来源授权。
控制请求最多待处理 20 个、有效期 600 秒、可续租 lease 30 秒；选项最多 10,000 行，
分页上限 100，溢出整体拒绝，不能截断后声称完整。控制事件链最多 256 条，
未决/未知请求的权威事件链不得按普通审计期限删除。账号、schema 与 ACL 部署仍需独立授权。

plan/job 对机构日期的关系来自子表，filter 来自规范化表；model_json 是固定 ADS 表示，
不是可变事实的替代。重试票据绑定 attempt 的独占 plan，确认消耗状态也持久化，不能重放。

独立 local migration 账号仅受控窗口 DDL；Web 控制账号仅 plan/job/filter/event 必要操作，
读取账号只读已授权模型；Worker 仅本地 ledger/ODS/build/artifact 必要 DML，无 DDL/GRANT。
所有本地角色对正式 schema 无写权限；Worker 不注入任何正式 DSN 或 P0 repository。
新迁移独立 metadata 与 local_alembic_version，不向 migrations/env.py 混入本地表。

文件根建议 `raw/local-validation/`，内部分证据/暂存/临时/报告，全部受限且 Git 忽略。
运行前检查当前 owner、有效 ACL、无链接/reparse point、空间和专属目录身份；不自动更改个人 home/profile ACL。
新存储根 ACL 创建是部署授权事项，之前对另一目录的授权不能被扩展到此根。
文件独占创建、原始对象持有、SHA-256、size/行数上限继承现有安全实现，不使用路径重开绕过 held object。

建议配额：单来源文件 256 MiB、全本地存储 10 GiB、最多 20 个排队任务、单 HTML 20 MiB。
本地 RAW/ODS/报告默认保留 30 天，metadata/脱敏审计 180 天；依赖尚存时先标记到期不可新建报告，
删除须按 snapshot→input→RAW 的依赖闭包统一执行，不能只删 RAW 而声称历史报告可复现。
过期清理不清零来源预算，保留最小单位/attempt tombstone，直到数据域另行批准销毁；
180 天 metadata 保留期不使这个最小防重记录过期。未清理导致超限时停止新任务。
备份同样敏感，30 天保留，恢复清单包含 RAW/input/snapshot/账本；首版无生产 RPO/RTO 声明。

## 10. CLI/profile 边界

新建 LocalSourceRunner，仅用于本机 exception，经独立策略校验后使用既有个人 profile。
不改 ExistingCliProfileBinding 的 managed-service 条件，不给旧个人 probe 增加副作用，
不复制 ignored 临时脚本进生产目录直接执行。

继承 ACL 在本机策略中可以存在，但必须验证 config/profile owner、无不可信写入权限、
无链接和对象身份；不能用永远返回 True 的 ACL verifier 绕过检查。
本机 runner 不要求整个个人 home 具有 service 专用 protected DACL，但不擅自修个人目录权限。
配置内容不读取/解析/复制/解密；凭据由 CLI 自己使用。绑定证据仅取元数据/有效 ACL、
显式 account alias、受控 binding generation、制品/capability 摘要，不回退 default。
profile 元数据或制品变化则旧预览失效、旧输入不自动复用；不自动改账号。

CLI 版本是有界审计文本，不是版本白名单；语义由批准 capability、原始结果和 CSV 校验决定。
启动前仅可做本地文件/元数据/工具版本预检，不调用 config test、业务计数或 catalog 来试权限。
没有查询返回时不能把“配置存在”显示成“已登录/有权限”。

## 11. HTTP/API 契约

统一前缀 `/api/v1/local-validation`，请求拒绝未知字段；标准 safe error + correlation_id。
所有列表分页，上限 100。安全摘要不包含绝对路径、原始 stdout/stderr、凭据或完整命令。

| 方法/路径 | 行为 |
| --- | --- |
| GET /auth/status | 当前本机会话状态，无 bootstrap code/CLI 信息 |
| POST /auth/session | 严格同源表单交换一次性 bootstrap code，建立短时 cookie 会话 |
| POST /auth/logout | CSRF 校验后注销当前本机会话，不注销 SmartBI 会话 |
| GET /capabilities | local_enabled、formal_enabled=false、授权机构、固定来源/账号、策略与 Worker 状态 |
| GET /coverage | 已存在本地输入/运行/失败摘要；零来源请求 |
| GET /dimensions | 已授权 plan_id 范围的安全选项及覆盖状态，limit/offset 分页；零来源请求 |
| GET /control-requests/{request_id} | 权限内委派请求状态；不返回内部持有者或路径 |
| POST /plans | 生成 10 分钟预览和 digest；零来源请求 |
| POST /jobs | plan_id+digest+confirmation+Idempotency-Key，返回 202 和 job_id |
| GET /jobs、GET /jobs/{id} | 权限内任务/阶段/单元/计数/安全错误 |
| POST /jobs/{id}/cancel | 幂等请求取消，不假装立即终止 |
| POST /attempts/{id}/retry-plans | 管理员原因+确认关联旧 attempt；创建新的单元计划，不立即查询 |
| POST /attempts/{id}/reconcile-local | 管理员触发本机进程/容纳证据核对，记录服务端生成的 cleanup proof，不执行 CLI |
| POST /jobs/{id}/resume-offline | 仅已有完整证据的验证/入库/构建恢复，不能来源执行 |
| GET /reports/{snapshot_id} | 明确 local envelope 的 JSON 模型 |
| GET /reports/{snapshot_id}/html | 认证授权、审计、固定本地标记 HTML 下载 |

筛选变化通过 POST /plans→POST /jobs 创建 report-only 任务，无额外来源执行。
收到 mode=managed/formal 或试图调用正式执行策略时，在入队前 409 FORMAL_COLLECTION_DISABLED；
不是仅隐藏按钮。正式 CLI/P0 程序未接到这些 Web 路由。

## 12. 本机认证和写入安全

独立进程仅监听 127.0.0.1:8091，Host/Origin 精确匹配，拒绝 DNS rebinding 和跨源写入。
启动时在本机终端提供一次性随机 bootstrap code，用户在登录表单提交；不放 URL/query/log，
不向浏览器发送 CLI 凭据。此 code 换取 HttpOnly、SameSite=Strict 的短时会话。
本地 HTTP cookie 仅限 loopback，迁移到非本机网络必须先设计 TLS/受信身份，不扩大监听地址。
会话 idle 30 分钟/最长 8 小时，重启失效；CSRF token、Origin 和 Fetch Metadata 共同保护写接口。
首版只给当前批准的本机操作者 administrator Principal，机构由服务端白名单赋予，不接受客户端角色声明。
沿用角色/机构授权语义；所有读任务、维度、报告、下载也检查 actor/scope，不提供匿名回环管理员。
身份模块单独装配，不修改既有 HMAC 代理身份或将 HMAC secret 下发到 JS。

页面 CSP/转义/错误脱敏沿用既有机制；允许的 UI 值不能成为任意路径/资源 ID/命令或 SQL 标识符。
只返回闭合错误类别：权限、认证、超时、清理未知、数据不完整、模式漂移、质量失败、提交未知等。
没有权威计数返回 null，不返回 0；完整零行数据可以形成真实零，但成功率零分母仍不可用。

## 13. 验收标准

1. 首次无报告/无数据也能登录、查看控制台和提交合成任务；正式入口前后端均拒绝。
2. 预览/筛选/轮询/刷新/HTML 下载绝不启动来源；只有确认后的缺失单元有一次预算。
3. 7 天/14 单元、冻结范围、未知机构、今天/未来、比较期错误、筛选越权均在来源前拒绝。
4. 同请求双击、两个任务抢同单位、双 Worker、崩溃/lease 过期不重复启动来源。
5. cardbi-v220 显式传递，无 default 回退；日志/API 不泄露密码、token、服务器、卡号或本机路径。
6. 全量假来源执行相等计数，29 列/编码/机构日期/卡数据/金额/状态/去重门禁全部有负向覆盖。
7. 超时即使退出码 0、晚响应完整或文件存在也不是自动成功；未确认进程树归零时禁止续跑。
8. 中途某天失败不发布缺日期报告；之前确认输入保留；离线恢复不发源请求。
9. 重新选支付通道/所属渠道/商户/币种等基于固定输入，只新建本地快照；筛选后真零与缺数据不同。
10. 页面/API/HTML 共用相同本地快照和 view model；八章、不可用原因、非正式标记完整可见。
11. 本地 mode 被所有正式 build/read/write/publication 边界拒绝，旧 V1/V2 与 formal/synthetic 回归通过。
12. MySQL 8.4 实测迁移、约束/权限、事务中断恢复、查询计划；浏览器验证登录、筛选、任务与移动端。
13. 自动测试只用合成 fake CLI，不访问真实 SmartBI。真实验收需另列单机构单日确认，
    本设计/开发审批不授权重跑历史失败单元；UI 上的独立确认才授予明示单元的新预算。

## 14. 实施与部署授权边界

按配套计划分轮实现、每轮独立评审与证据；先契约/隔离，再后台可靠性，再 API/页面，最后统一验收。
不修改项目 skill 内容，不拿它来容纳例外；以本 ADR 和明确 local mode 表达用户批准的新增能力。
设计批准不授权自动建库、修改授权/ACL、读取敏感配置正文或真实来源查询。
部署时列出确切目标、权限和备份/回滚，取得所需授权后再执行，其他项目实例保持不变。
退回旧程序时禁用本地入口、停止领取、确认子进程关闭，保留账本和数据，不删除有数据的 schema。
