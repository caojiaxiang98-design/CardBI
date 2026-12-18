# 本机采集故障处理（2026-11-05）

原请求：`d85b9161854cacccccd72beaaec00f3b40887547a04b63c6e2d03e7883948d6c`，AUB，2026-11-01 至 2026-11-02。

## 已确认的证据

- 原尝试的本地记录：CLI 启动后返回 `lease_lost`，输出为空，进程树清理确认为零。
- 专属 MySQL 的账号错误统计：北京时间 12:02:58 出现查询超时（3024）、底层错误（1030），并于 12:02:58–12:03:03 出现连接读写错误（1158/1160）。归一化错误语句为队列闸门 `SELECT ... FOR UPDATE`。历史摘要不含足够信息进一步确定当时的阻塞来源。
- 独立无来源测试复现另一处租约竞态：迟到的旧读取会覆盖已确认的新到期时间，误报租约丢失。修复后到期时间在锁内单调推进，失败锁存、实际过期、actor/owner/fence 校验均保留。
- 补充闭合安全日志：失败阶段、原因、错误类、整数数据库错误码和耗时，不记录 SQL 参数、凭据或异常正文。
- 修复专项及恢复单元测试 24 项通过，Ruff、mypy 通过，独立静态复审无实质发现。

## 已执行的恢复

原尝试已有有效的持久化清理证明。再次只读检查原生进程树确认为零后，沿用原证明调用现有幂等恢复接口，原 job/attempt 转为 unknown 并解除来源单元占用，保留原失败请求和证据。未手工覆写业务表或伪造清理证明。

旧 Worker 已不在运行，启动修复版 Worker。日志在项目忽略目录 `.superpowers/runtime/worker-20261105-122549.*.log`。

## 当前单次补采

- 重试预览：`5c4bbdd7749d4b02a0f82ed7f63adc70aff22104e0366165e854c33823874dc6`。
- 任务：`e8a3860692b44587be0576e00c41dc86`。
- 范围：AUB 2026-11-01，仅一个单元、一次来源启动，自动来源重试为零。
- 导出已结束：北京时间 12:28:15–12:42:04，CLI 退出码 0，进程清理确认成功。
- CSV 已保留：14,006,789 字节，38,466 个解析数据行，29 个预期表头。未打印业务记录。
- 本次仍未入库：实际响应使用 `data.path`，没有契约要求的 `data.outputPath`；有 `data.rowCount`，但没有 `meta.totalRows`。现有闭合解析器返回 `SMARTBI_SCHEMA_ERROR`，来源层原先统一显示 `SOURCE_INCOMPLETE`。
- 已补充安全解析拒绝日志，只记录闭合错误码，不记录响应正文、路径或凭据。此修改不放宽完整性规则。
- 不能将 38,466 个已返回行直接当作权威总行数。完整性证据缺失，未提交 input、未生成本轮报告，未启动 2026-11-02，未再次调用来源。

## 剩余阻塞与处理边界

目录继承及租约竞态已有修复；最新失败独立于这些问题。当前 CLI 的真实导出响应与已实现的合成响应契约不兼容。

下一步需取得 CLI 的权威总行数/全量完成证明及其语义，随后新增与真实响应匹配、可版本化的适配契约，并验证文件身份、字节数和解析行数。仅把 `path` 重命名为 `outputPath` 不能补足完整性证明；不得伪造 `totalRows`，不得修改原始证据。事后另查一个总数也不能自动证明旧导出属于同一数据快照。

若上游无法提供该证明，需要由用户明确批准改变原有完整性验收口径，并将覆盖情况标为未核实；不能将其声称为满足原方案的完整批次。当前没有执行这种放宽。

## 后续本机兼容恢复（用户要求自行兼容并生成报告）

已新增与完整入库分开的 `observed` 非正式观察路径，复用原 CSV，不再调用来源，也不联系 CLI 维护方。它接受真实 `data.path/size/rowCount/columns/format` 文件响应，校验原始响应和 CSV 哈希、文件身份、字节数、行数、表头、机构、日期、进程结果及清理状态。缺少 totalRows 时明确记录 `coverage=unverified`、`authoritative_total=null`，不创建完整输入收据、不改原失败任务或正式快照。

离线进一步发现全部源时间为 `YYYY-MM-DD HH:mm:ss`；旧解析器只接受样品的斜杠分钟格式。已严格兼容两种格式，保留源文本与秒精度，共用解析，不猜时区。依用户要求按 Asia/Shanghai 解释采集日期。

实际恢复结果：38,466 行，24,027 条去重后可解析记录，14,439 条重复记录，冲突及隔离均为 0。共 PHP 一个币种、一个支付通道。观察报告使用现有版本化指标公式，金额固定两位小数；保持八章，缺少历史、钱包、BIN 字典、拒付和欺诈证据的模块明确不可用。币种和支付通道使用预计算切片筛选，不发起任何请求。

生成文件位于本机忽略目录：

`raw/local-validation/console-runtime/reports/observed-aub-2026-11-01-compat-v1/report.html`

同目录保存聚合模型 `observations.json` 和哈希清单 `manifest.json`，不包含交易明细、流水号、卡号、授权码或登录配置。HTML 内嵌本地 ECharts 5.6.0、使用 Canvas 与 richText tooltip，CSP 禁止网络连接；使用转义数据和文本 DOM 写入。报告仍是敏感业务聚合，请按原规则保管。

独立复审后已修复 BIN6 异常值泄露风险（只展示严格六位数字，其他值归 unknown）、空通道与“全部”的筛选冲突，以及没有实现的支付类型模块能力声明。新增真实交互控制器的合成 DOM 测试，覆盖空通道、`__proto__` 和 `all` 通道键。

本轮相关 Python 测试 280 项通过，Node 控制器测试 1 项通过，Ruff、mypy 和 JavaScript 语法检查通过。自动浏览器检查被工具的 `file:` URL 策略阻止，未绕过；不声称已经完成浏览器视觉验收。

### 本地重复生成观察报告（不采集）

在项目虚拟环境执行下例。目标目录必须尚不存在，父目录需存在；不会覆盖旧报告。`requested-output` 是原来源命令请求的文件身份，不是保存副本的 `original.csv` 路径。

```powershell
Set-Location D:\Projects\CardBI
.\.venv\Scripts\python.exe -m cardbi.local_validation.observed_recovery `
  --evidence-directory .\raw\local-validation\console-runtime\evidence\d2b2f9298185466ebe06d8544bbca546 `
  --requested-output D:\Projects\CardBI\raw\local-validation\console-runtime\temp\d2b2f9298185466ebe06d8544bbca546.csv `
  --destination .\raw\local-validation\console-runtime\reports\observed-aub-2026-11-01-review2
```

这是当时的独立文件报告恢复入口；后续已接入独立本机运行账本与看板内嵌报告，见[最新操作手册](local-runs-v1/runbook.zh-CN.md)。原任务仍显示失败是保留原审计状态，不代表观察报告没有生成。完整批次入库契约没有被放宽，2026-11-02 未采集。

## 新请求 68a34d… 的排查及看板入口修复

请求 `68a34d56ad9d6d001fdff4b1b7f5efa7503b38486d351374c64a5e57fb2bc5b2` 的只读数据库核对结果：AUB、2026-11-01 至 2026-11-02，状态 failed，`safe_error=RETRY_CONFIRMATION_REQUIRED`，`plan_id=null`、`job_id=null`。它在规划阶段停止，没有新增 CLI 调用；界面的授权到期时间不是本次失败原因。

已有单元尝试触发显式重试边界，普通 preview 不会把旧尝试当成新缺失单元。没有删除这些历史记录或自动重试来源。11 月 1 日可复用已保留文件，11 月 2 日尚无数据，不能把单日报告显示为两天的完整报告。

新增已登录看板的“已导出数据报告”只读面板，手动点击列出并打开已生成的 observed 报告；不依赖写入 CSRF，不会启动来源。接口为 GET `/api/v1/local-validation/dashboard/observed-reports` 和 GET `/api/v1/local-validation/dashboard/observed-reports/{report_id}/html`。report_id 为目录名的固定 SHA-256，客户端不能传文件路径。

目录服务只接受经复审的报告标记，检查私有目录链接/重解析点、文件身份与大小、模型及 HTML 哈希、机构授权和降级覆盖说明。未复审的初稿不对外列出。HTML 以 `sandbox allow-scripts` 且不允许 same-origin 的响应隔离，保留文件内的哈希脚本 CSP 和禁止网络连接规则。

前端现在为 `RETRY_CONFIRMATION_REQUIRED` 显示具体原因及观察报告入口，不再只显示没有解释的“失败，已停止”。原始 collection 状态仍保留 failed；未伪造 succeeded 或完整快照。

相关接口、页面、启动器和集成回归 55 项通过；目录及接口等专项 38 项通过；Node 控制器检查 4 项通过。集合有重叠，不应相加当作独立测试总数。Ruff、mypy 通过。实际目录读取验证仅列出已复审的 11 月 1 日报告，并成功校验读取 HTML。

### 加载新入口

已运行的 8091 Web 进程仍持有旧 Python 路由，需要在启动看板的终端 Ctrl+C，然后重新执行：

```powershell
Set-Location D:\Projects\CardBI
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\ops\local-validation\start-dashboard.ps1
```

在终端查看新的一次性本机登录码，重新登录 `http://127.0.0.1:8091/local-validation/login`，进入看板点击“查看已导出数据报告”。不在聊天或日志输出登录码，不通过隐藏后台服务绕过交互终端要求。此次未停止现有 Web 或 Worker，未重新采集，也未改动数据库状态。
