# Windows CLI 原生 query 计数模块

2026-11-19 交付。实现为 [native_query_count.py](../../ops/local-validation/native_query_count.py)，合成测试为 [test_native_query_count.py](../../tests/unit/test_native_query_count.py)。完整静态根因和历史方案边界见 [CLI 完成证明复审](cli-completion-review-20261119.md)。

当前规则已加固为 schema v2，组件 live 验收正在进行。下文七天真实采集与九个缺口的恢复结果属于已完成的 v1 验收，原始 v1 证据保留，未改写为 v2，也没有据此声明 v2 已重新采集七天。

## 解决的问题与证据来源

当前 CLI 的 SinkGrid 只在原生总数大于返回行数时向文件结果赋 totalRows。真实总数为 1、预览也返回 1 行时，JSON 可以不输出 totalRows。CLI 缺字段与服务端缺计数是不同情况。

本模块启动自己的未修改 CLI 子进程，以单行 query 观察 ClientReportService.getTotalRows 的原始 RPC 数值及错误标志。观察点属于 base.TotalDataRows 内对 transport.Client.Call 的唯一受校验调用返回位置，JSON 中缺失的 totalRows 保持原样。另存的原生数值经验证后，来源依据标记为 `cli.native_getTotalRows`。

export 的 getTotalRowsCountWithFuture / getTotalRowsCount 曾返回 Long.MAX_VALUE，CLI 继而使用默认 1,000,000；这些值不能替代有限源计数。CSV/XLSX 一致性推断没有被用作本模块的完成证明。

## 接口

```python
observe_query(args, timeout, evidence) -> subprocess.CompletedProcess[bytes]
validated_native_total(args, evidence, result, executable) -> tuple[int, str]
locate_count_return(image_bytes) -> int
strict_native_total(value) -> int
```

args 是包含 executable 的完整参数列表，命令必须为 businessView query，并且显式且仅一次传入 `--limit 1`。v2 拒绝 `--limit=...` 写法及 `--` 分隔符，避免与已检查的 limit 参数混用。evidence 是本次调用独享的文件前缀，不能复用已有证据文件。executable 为调用方当前使用的 CLI 路径，验证器重新读取实际工件摘要进行绑定。

```python
result = observe_query(query_args, timeout=90, evidence=count_prefix)
total, count_basis = validated_native_total(
    query_args, count_prefix, result, executable=current_cli
)
```

CompletedProcess 的 stdout、stderr 为原始 bytes。方法执行计数预览，不包含完整 export 或入库。计数验证失败时不能继续导出或入库。调用方接到超时状态后按现有故障规则处理，不能自动重试或据此宣称服务端查询已结束。

## 能力检查与调试边界

- 仅支持当前已实现能力的 Windows amd64 PE/Go 工件，使用标准库 ctypes、struct 等，不引入 Capstone 或第三方运行时依赖。
- 动态校验 DOS/PE 头、amd64/PE32+、节边界、Go pclntab 及函数边界，精确寻找 TotalDataRows 和 Client.Call 符号。
- PE pclntab 的 textStart 为 0 时，使用唯一 .text 节 RVA；非零时必须等于 image base 加该节 RVA。其他值拒绝。
- 检查调用前 ClientReportService/getTotalRows 字符串、参数长度、已审阅的寄存器布局、调用目标，以及返回后的 `test rcx,rcx`。必须唯一匹配，否则停止。
- CLI SHA-256 用于审计与本次 proof 绑定，没有固定版本、固定地址或摘要白名单。运行时使用进程实际 image base 加动态解析的返回 RVA。
- 以 DEBUG_ONLY_THIS_PROCESS 创建自有 CLI 子进程，初始线程与新建线程安装 DR0 单一执行断点。v2 的 resume_count 保留 DR0/DR7，通过 EFLAGS.RF 越过当前指令一次，继续观察同一线程后续是否重复命中。RIP 与业务寄存器保持原值，EXE、程序指令和登录配置保持原样。
- 读取范围为错误标志和原生数值接口的类型、标量；字符串最多读取 20 字节。读取线程上下文涉及地址控制信息，但不会在元数据中 dump 其他业务寄存器、栈、账号、路径或单元格。
- stdout/stderr 直接落文件，避免管道回压。异常或超时清理本次子进程、调试事件与句柄，不附加或终止其他进程。

本工件的只读动态定位结果为 RVA `0x37076a`。该值仅记录一次验收结果，不参与运行时兼容判断。

## 数值门控

接受严格非负整数 `0 <= total < 10**12`。标量解码支持已实现的 Go 整数、字符串及有限整数值 float64。kind=24 表示底层字符串种类，不能仅凭它宣称具体命名类型就是 json.Number。对字符串执行 ASCII 十进制严格校验；布尔值、小数、科学计数法、负数、非数字、超长文本、NaN/Infinity、Long.MAX_VALUE 哨兵、未知类型均拒绝。

本模块只观察原始 RPC 返回位置，不设置 helper 有效返回位置的第二个断点。完成依据是原始严格数值、RPC error=false、唯一捕获、query 成功退出，以及 JSON 一致性。它不依赖 asInt 把小数截断后的 helper 值，也不把 helper error/invalid 路径产生的 0 当空集证明。

验证器同时要求 schema/method、CLI 摘要、完整参数摘要、成功进程状态、一次捕获、无观察错误、原始 stdout/stderr 及其摘要一致。v2 还要求 process.json 与 native proof 的 PID、CLI SHA-256、参数摘要交叉一致。data.totalRows 若存在，必须与观察值相同；单行预览的 rowCount 必须等于 min(1,total)，缺 rowCount 时可使用实际 inline rows 数量。矛盾、缺捕获或证据缺失均拒绝。同线程的第二次捕获也属于重复观察，不能用最后一次结果覆盖前一次。

原生 0 只有在 RPC 成功且原始数值明确为 0、JSON/预览也一致时才可接纳。合成测试覆盖严格零值；不能把另一路计数接口返回的未知哨兵或错误零值转成权威零。

## 证据文件

每次独立调用写入四个文件。

| 后缀 | 内容 |
|---|---|
| .stdout.bin | CLI 原始 stdout |
| .stderr.bin | CLI 原始 stderr |
| .process.json | pid、cli_sha256、arg_digest、exit_code、timed_out、stdout/stderr SHA-256 |
| .native-count.json | schema、cli_sha256、arg_digest、pid、exit、timedout、rpc_error、native_total、method、capture_count、observation_error、stdout/stderr SHA-256 |

新生成证据的 schema 为 `cardbi.cli.native-query-count.v2`，method 为 `ClientReportService.getTotalRows`。arg_digest 是完整参数列表的摘要，元数据不写账号、EXE 路径、命令明文或业务单元格。原始 stdout/stderr 仍按项目 RAW 证据规则保管，不把它们当作普通公开日志。已有 v1 证据继续保留原始 schema 与内容，新验证器按 v2 规则验收新证据，不将历史 v1 文件自动升级。

验证时读取调用方指定的 evidence，核对 CompletedProcess 的参数、退出状态和原始输出。文件前缀具有本次调用唯一性，文件已存在则拒绝覆盖。

## 主线程集成后的流程

主线程已在统一采集入口集成 `run(..., native_count=True)` 和 native_count_total()，钱包来源 wallet_daily 的 count_method 配置为 `cli_native_scalar`。

1. 按原配置生成准确来源及日期/机构/通道/商户参数，以 query --limit 1 获取计数预览和原生数值证据。
2. 验证原生 proof。collector 还会核对已出现的 data/meta 总数字段，矛盾不放行。
3. 总数为 0 时记录权威无记录，空值计数不伪填；总数超过配置 max_source_rows 时停止。
4. 对正数执行同范围正常 businessView export。query 与 export 是两个调用，分别保存参数与结果证据。
5. 导入器核对原生源总数与完整 CSV 解析行数，再按来源真实粒度校验、去重/冲突处理、事务入库及查库对账。

native query 计数与 export 不属于同一个服务器事务快照。来源在两次调用间变化时，行数不符即停止；即使行数相同，也不能声称有服务器快照 ID。该边界继续记录在批次证据中。

交易主事实可按已验证订单键核对唯一性，汇总事实不能强制要求 parsed=unique_content_hash。商户汇总仍使用限定支付类型多重集佐证，辅助 3DS/事件度量的独立验收状态不因原生计数接入而变化。

## 验收状态

v1 模块先观察到缺实现导致测试失败，再实现并通过 56 项本模块合成测试，Ruff 和该模块 mypy 检查通过。覆盖 PE 与 Go 元数据边界、textStart=0、未知非零 textStart、错误服务字符串/调用目标/下一指令、有限数/零/一、哨兵、非法类型、小数、proof 绑定、JSON 矛盾、缺捕获、超时证据，以及 v1 当时的断点解除行为。v2 的恢复行为改为保留断点并使用 RF，不能沿用 v1“只写 debug 寄存器”的描述。

主线程随后报告 104 项 native/scoped/projection/report 相关测试、Ruff 及 src 八文件 mypy 检查通过。此为主线程整体验收结果，本轮文档更新没有再次运行这些测试。

复审后，主线程按 TDD 加固到 v2，并报告 70 项相关测试、mypy 和 Ruff 通过。两组测试数字对应不同阶段和测试范围，不能相加。v2 的组件 live 正在进行，以下保留的是 v1 已完成的真实数据验收结果。

此前只读核对的 v1 证据为 `raw/source-gap-diagnosis-20261119/native-module-live/wallet-20261016-query.native-count.json`，实际记录 method 正确、capture_count=1、native_total=1、rpc_error=false、exit=0、timedout=false、observation_error=null。原始 JSON 省略 totalRows 的状态由主线程验证，未改写。该证据继续归属 v1。

读取文档时，主线程的 `wallet-recovery/collector.stdout.jsonl` 已记录七日全部 committed，较此前“完成五天、两天进行中”的消息更新。下表是现有采集日志中的结果，本轮未重新查库。

| 日期 | 批次 | 原生源行数 | scoped_rows | database_rows | 新增 |
|---|---:|---:|---:|---:|---:|
| 2026-10-16 | 124 | 1 | 1 | 1 | 1 |
| 2026-10-17 | 125 | 1 | 1 | 1 | 1 |
| 2026-10-18 | 126 | 1 | 1 | 1 | 1 |
| 2026-10-19 | 127 | 1 | 1 | 1 | 1 |
| 2026-10-20 | 128 | 1 | 1 | 1 | 1 |
| 2026-10-21 | 129 | 1 | 1 | 1 | 1 |
| 2026-10-22 | 130 | 1 | 1 | 1 | 1 |

七个单元的 source_count_basis 都为 `cli.native_getTotalRows`。wallet-recovery/process.json 记录 exit_code=0，cleanup.json 记录 temporary_account_removed=true。

主线程另已报告 1388 的 10/16 原生数 14,403、完整文件/库行数及唯一键数均 14,403，沿用 batch95，同文件复跑新增 0；香港订单2的 10/21 为 5,693 行，batch123，同文件复跑新增 0。这两组实际恢复由主线程执行，本轮文档工作没有重新采集。

至此，原有九个计数缺口已完成恢复，即 1388 一个单日 14,403 行、香港订单2一个单日 5,693 行，以及钱包七个单日各 1 行。主线程报告恢复后的相关基期覆盖如下，三项均覆盖 10/16–22 全部七天。

| 来源／范围 | 七天覆盖 | 已验收记录行数 |
|---|---:|---:|
| 海外交易主事实 Westward 1388 | 7/7 | 88,006 |
| 香港订单2／1261 | 7/7 | 40,129 |
| 本次恢复的钱包商户七日范围 | 7/7 | 7 |

这些是不同来源的数据行数，各来源粒度与业务范围不同，不相加作为交易笔数。上述恢复属于 v1 实际验收的保留结果，不能表述为 v2 七天重采或 v2 全量 live 已完成。

## v2 复审加固与历史证据边界

v1 复审发现三项缺口，主线程已在 v2 中加固。

- PID 交叉绑定。process.json 同步保存 PID、CLI SHA-256、参数摘要，验证时与 native proof 比较，拒绝同参数、同预览输出但 PID 或工件/参数身份不一致的证据混用。
- 混合 limit。拒绝 `--limit=...` 与 `--` 分隔符，保留仅一次显式 `--limit 1` 的受限预览形式。
- 同线程重复观察。resume_count 保留执行断点，通过 RF 跨过当前指令一次；同线程后续再到计数点仍会被观察，多次捕获按异常拒绝。RIP 与业务寄存器保持原值。

v2组件live随后已完成：`native-module-live/v2-wallet-20261016-query.native-count.json`记录计数1、单次捕获、正常退出，PID与独立进程记录一致；没有为此重新导出或入库七天。新增合成事件循环验证同线程第二次调用被捕获、拒绝并清理进程。每次调用仍必须新建唯一evidence前缀，历史v1 RAW、proof和已验收入库数据按原版本保留。

钱包配置优先使用动态识别的本机原生计数能力。若升级后的CLI布局不支持该补充能力，统一入口仍可使用其明确返回的标准totalRows；只有标准计数也缺失时才停止。不按CLI版本号或摘要白名单放行。

当前交付包含模块、合成测试和本文。collector/reconcile/config 的接入与真实 Windows 采集由主线程完成；本轮仅更新文档，未改变正在运行的代码，也没有新增源请求。
