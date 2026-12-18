# CLI 计数与完成证明独立复审

2026-11-19。仅审阅已有反汇编、原 EXE 的只读静态结构和拟议诊断方案。本轮没有运行 CLI 业务查询或导出，没有连接数据库、访问登录配置或修改 CLI。仅新增本文。没有执行新的恢复或启用新的接纳规则。

## 结论与适用范围

最新结论以末节“原生 query 计数实测及最终复审”为准。主线程已在钱包单日验证 TotalDataRows 的 getTotalRows RPC 返回真实有限数 1，且 helper 返回 1。export 的计数接口返回 Long.MAX_VALUE 哨兵，不能充当有限总数。停止推进 CSV/XLSX 独立推断完成规则，推荐有限原生 query 计数与同范围正常 export 对账；反汇编根因及下文历史方案边界继续保留。

总数遗漏的 SinkGrid 条件赋值根因得到汇编支持，但遗漏 totalRows 不能单独说明本次取得了全部数据。原 query 大 limit 方案有结构容错、位置式汇总行处理和分页重复风险，且主线程报告已知 12,313 行的正对照在客户端 90 秒超时，不能作为现阶段通用完成证明，不重跑该 query。

CSV/XLSX 两份导出一致可以作补充核验，仍共享服务器导出逻辑和截断上限。直接 POST 路径忽略 io.ReadAll 的 error，是目前发现的确定传输缺口。因此不能仅凭 ExportGrid 成功和两个文件行数一致认定严格全量。

最新拟议的自有 CLI 子进程硬件断点方案原则上可用作限定的同次原生计数证据。必须确认命中原生计数专用返回路径而非 fallback，绑定实际进程工件、唯一 export 操作和参数，并继续验证进程成功、文件格式/完整性、数字与范围。当前结论是方案可进行小原型验证，不代表诊断适配器已经通过验收。

## 工件与审阅依据

实际只读原 EXE SHA-256 为 `9f450502b69ea9e778d1321714d926b921491d45bfebfc24228be73c1ef5d942`，与既有证据绑定同一工件。主依据为 `raw/source-gap-diagnosis-20261119/disasm-5.txt`、`disasm-4.txt`，补充 `disasm-3.txt`。

使用 disassemble_cli.py 中读取 PE/Go pclntab 的现有前置逻辑，在内存中补审 CombinedReportPage、rowsFromArrays、asInt、ExportGrid、exportBusinessView、postServletOnce、getServlet 和 WriteBytes。没有执行该脚本末尾的写反汇编文件分支，也没有修改 EXE 指令。临时 Capstone 未成为项目依赖。

以下虚拟地址仅标识本次工件的静态证据。运行时必须按实际 image base、Go 符号和指令结构重新定位，不能把这些绝对地址硬编码成兼容条件。

## SinkGrid 与 TotalDataRows

SinkGrid 文件分支在 WriteCSV 成功后执行如下逻辑。

```text
0x140370399  取传入 total
0x1403703a1  比较已输出 rows 长度与 total
0x1403703a4  rows >= total 时跳过赋值
0x1403703a6  仅 total > rows 时写 FileResult.TotalRows
```

因此，已知原生总数恰好等于完整输出行数时，文件结果也可以不带非零 TotalRows。它既可表示计数正常但没有被赋到文件结果，也可表示总数未知或异常转为 0。前一轮仅凭缺字段一律判为 source_count_missing 是接口观测分类，不能进一步解释为服务端总数接口一定失败。

TotalDataRows 在 `0x140370765` 调用 ClientReportService.getTotalRows，`0x14037076a–76d` 识别调用错误，错误路径返回 0。正常值再由 asInt 转换并做正数和上界检查；越界、非法或非正值也回落 0。其错误态和真正零无法从返回的单个整数区分。

asInt 存在浮点转整数，以及部分文本数值解析后转整数的路径。不能把这个内部整数一概描述成未经转换、严格原样的服务器计数。

## DrainGrid 的分页、汇总行与错误边界

### 页长与停止条件

CombinedReportPage 从头部元数据读取 `rowsPerPage`。DrainGrid 使用其正值；缺失或非正时采用默认 1,000。page index 每次加 1，返回页通过 append 累积。

- `0x14036ff0e–ff3b` 按用户 limit 裁切当前追加行数。
- `0x14036ffe1–fff1` 先判断已达用户 limit，达到则正常返回。
- `0x14037000d–0017` 在总数为正时，已累积达到总数则正常返回；尚未达到则继续分页。
- `0x14037001d–002b` 在总数未知时，用实际追加页行数与有效页长比较，短页结束，满页继续。
- `0x14036fea9–feac` 空页直接结束，正数总数情况下也没有自动产生“尚缺若干行”的错误。

所以“成功返回”本身不保证达到原生总数。已知总数时仍必须核对文件记录数。未知时如果 rowsPerPage 无效、实际短页并非终页，或页索引在服务端被忽略，都存在提前结束或重复累积风险。没有分页去重、循环页指纹检测或可靠的稳定排序/快照证明。设 limit=M+1 可以识别触顶，但不能自行解决这些问题。

当原生总数偏大，非空短页在总数为正的分支不会触发未知计数的短页停止条件，可能继续请求。重复页可能一直累积至原生总数或用户 limit。不能仅凭本次 90 秒超时断言具体是哪一种，本轮没有请求历史或逐页时长证据。

### 汇总行处理是页首位置规则

`0x14036fec7–ff04` 的移除条件为已知正 total，页长度恰好为 `min(rowsPerPage, total - accumulated) + 1`。触发时缩短切片并将指针向后移动一个元素，效果是跳过页首记录，不是识别并删除页尾 footer。

它没有检查该记录内容是否真为合计。未知 total 时不走该修剪分支。故不能在适配契约里写成“CLI 一定识别并去除 footer”。需要按具体视图/导出形式校验结构，不能在 CardBI 再无条件删除首行或末行。原始文件应完整保留。

### 回调错误会外传，结构异常可以静默变空

DrainGrid 调用页获取回调后在 `0x14036fdd2–fdd5` 检查 error，非空走 `0x140370135` 向外返回。queryBusinessView 在 `0x140389f08–f0b` 检查 DrainGrid 的 error，仅成功分支调用 SinkGrid。该段错误传播推断正确。

但 CombinedReportPage 对外层类型不符、空数组或某些预期成员类型不符，会在 `0x14037092f` 等路径返回空结果，不提供独立解析错误。rowsFromArrays 在 `0x140372c49–c6e` 对不符合预期类型的行跳过。这些异常未必成为回调 error，可能减少页长、触发短页或空页结束。只审查传输 error 不足以涵盖解析错误。

## ExportGrid 与传输完整性

exportBusinessView.func1 先打开同参数 preview，调用 getReportDataWithFuturePreview，然后在 `0x14038a4f7` 进入 TotalRows，参数对应 ClientReportService.getTotalRowsCountWithFuture。计数字符串随后进入 ExportSpec 的 TotalRows，gridExportForm 用作 `maxRow`；导出模式为 pageByPage。

TotalRows 的原生成功分支在 `0x140371ebf` 执行浮点转整数，`0x140371ec9` 调用 strconv.FormatInt，返回后 `0x140371ece` 进入函数尾声。fallback 在 `0x140371ed4` 装载字符串 1000000。fallback 不能视作真实总数；真实总数恰为 1,000,000 时，也不能仅依据字符串数值认定是 fallback，必须看实际控制路径。

原生成功路径接受正浮点值且有上界检查，但没有整数性检查，`cvttsd2si` 会截去小数部分。硬件断点捕获的应称为“CLI 在原生路径转换后的计数”。如协议本身保证计数为整数，能力契约应明确这项服务器接口前提；仅捕获 FormatInt 结果不能独立证明原始响应没有小数。

ExportGrid 明确检查 callback、PostServlet、ServletErrorHint 和 WriteBytes 返回错误。WriteBytes 的 os.WriteFile 错误会返回；磁盘写入成功证明收到的字节已经落盘，不证明这些字节包含服务器全部业务记录。preview 预取 getReportDataWithFuturePreview 的调用返回值未在 exportBusinessView.func1 中直接用作失败门控，不能宣称每一个预取错误都必然阻止导出。

确定的传输缺口如下。

```text
postServletOnce 0x140354294 call io.ReadAll
               0x140354299 读取 HTTP response
               0x1403542a1 比较 HTTP status >= 400
               0x140354449 保存 bytes 并构造成功结果
```

这条直接响应路径没有检查 ReadAll 的 error 返回。HTTP 成功状态下，部分已读 body 可以进入成功分支。相比之下，重定向下载的 getServlet 在 `0x140354be0` 调用 ReadAll 后立即 `test rdi,rdi`，有明确读取错误门控。因此不能把两条传输路径描述成完全相同的完成保证。

CSV 在完整记录边界被截断时仍可能是可解析的文件。XLSX 必须完整验证 ZIP 目录、成员 CRC、工作表结构和全部数据工作表，不能只读到部分 sheet 或使用 reported dimensions 代替解析计数。两种格式共享服务端导出逻辑和 maxRow，文件相等增强一致性但不是独立源端总数。未知服务器上限或有效 XLSX 中已经截断的业务数据仍不能由双格式一致排除。

导出结束会调用清理回调，但该回调返回值未形成额外验收门控。进程终止、超时或发出 close 都不能替代源查询已空闲的确认。主线程已将 1388 query 标为 needs_review，本轮没有对该 view 发出新业务请求。

## 最新硬件断点原生计数方案复审

该方案仍调用现有 export API，不改磁盘 EXE、不注入替代指令，且只调试自己新建的 CLI 子进程，原则上符合本次限定需求。以下条件需写入实现与测试。

1. 用实际进程启动事件提供的 image base 加函数相对地址定位，匹配 Go pclntab 中准确的 base.TotalRows 与 strconv.FormatInt，并检查原生调用、调用后返回点及独立 fallback 基本块的指令结构。符号有同名包装、调用被内联、ABI/架构不符或存在多义匹配时停止。摘要绑定审阅工件，不用版本号推定结构兼容。
2. 断点落在 TotalRows 内这一个 FormatInt 调用返回后的专用位置，而不是全局 FormatInt 入口。否则可能捕获其他整数或业务字段，既无法绑定原生总数，也超出数据最小读取范围。不要把 stdout 中已有的 1000000 与 fallback 路径混为一谈。
3. 处理初始线程与所有 CREATE_THREAD_DEBUG_EVENT。Go goroutine 可以迁移 OS 线程，不能只给初始线程设断点，也不能假设函数进入和返回一定由同一 OS 线程执行。SetThreadContext 必须在目标线程暂停时使用，CONTEXT 结构大小、对齐和 flags 按目标架构核对。[Microsoft 调试线程事件](https://learn.microsoft.com/en-us/windows/win32/api/minwinbase/ns-minwinbase-create_thread_debug_info)、[线程调试函数](https://learn.microsoft.com/en-us/windows/win32/debug/thread-functions-for-debugging)
4. DEBUG_ONLY_THIS_PROCESS 限定调试范围，所有句柄和事件 PID/TID 必须归属本次子进程，不能附加既有 CLI、浏览器或其他项目进程。创建者的调试句柄通常已具有所需权限，不应默认要求或启用全机调试特权；确有系统权限失败就中止本次能力验证。
5. 在命中指令执行断点时，寄存器反映该指令执行前状态。本工件在专用返回点的 RAX/RBX 对应 Go 字符串指针/长度，但这项 ABI 对未来工件需要重新检查。长度只允许 1–20，精确读取这些字节并匹配十进制正整数字符串，任何异常长度、内存读失败、非数字或越界都失败；不 dump 其他通用寄存器、栈、会话或业务内存。
6. 执行断点恢复要避免重复命中同一指令。CPU 为此提供 RF 语义，但“只设置 debug 寄存器”的约束下，不应暗中改 EFLAGS、RIP、设置单步或临时软件断点。可验证一次命中后撤销该线程对应硬件断点，并采用已审阅的单次 export/计数调用结构。若原型依赖设置 RF 或单步，应明确披露，不能宣称只改 debug 寄存器。[Intel 指令断点与 Resume Flag](https://cdrdv2-public.intel.com/843857/253669-sdm-vol-3b-dec-24.pdf)
7. 用状态机区分 native_return、fallback、missing、ambiguous、exception、timeout。同一子进程只有预期的一个原生计数观察才允许继续；fallback、矛盾或未知额外命中不能被后一次数字覆盖。仅有 native 观察但 export 失败仍是失败，不能提前提交输入。
8. stdin/stdout/stderr 管道与调试事件循环均要持续处理，避免子进程因管道回压停住。超时处理只清理本次子进程和句柄，不自动重试，也不宣称远端 SQL 已结束。调试 API 失败不能吞掉后降级成 exit=0 接纳。

## 同次计数完成契约的建议门控

可先在用户指定的钱包单日原型验证下列组合，未通过前继续拒绝缺证明输入。

- 绝对 EXE 路径、实际加载工件 SHA-256、进程 PID、命令类型 export、准确视图 ID、profile、日期、机构/通道/商户参数摘要及新生成文件身份一一绑定。落盘前后工件摘要变化、产物复用旧文件或进程来源不符均停止。
- 记录 native_count_origin 为同次 TotalRows 原生分支，保留原始 stdout 中 totalRows 缺失状态，额外证据独立存储 native_count，不回写或伪造 data.totalRows。fallback 与值为 1,000,000 的原生成功路径按控制流区分。
- CLI 成功退出且 ok=true，原生计数观察成功；全部文件字节读取和格式校验完成，文件本地字节数与返回 size 一致，N_native=N_parsed。直接 POST 读取错误可能被吞掉时，单靠 size 不够，但严格原生计数与完整文件解析提供了额外拒绝条件。
- 本地明确配置的 M 行上限继续生效，N_native/N_parsed 都必须在范围内。若 native 超限，应停止本次入库；不能修改计数以适配本地上限，也不能默认认为 fallback 1M 是无限导出。
- 所有输出记录符合具体来源的日期/机构/通道范围契约。汇总视图有固定回溯窗口，需核对完整回溯导出的 N_native=N_parsed，再单列目标日 scoped_rows，不能拿目标日行数与完整文件原生数比较。
- 对交易主事实，N_parsed=N_unique_business_key，并校验所有订单身份、币种、金额及范围。对合法存在投影碰撞的汇总来源，不能强行要求 parsed=unique_content_hash；先核对原始多重集合，再按已有独立佐证策略验证碰撞，否则仍拒绝。钱包等汇总来源的自然键也不能仅凭 row_hash 假定。
- 原生总数和文件属于同一 preview/export 操作仍不等于服务器事务快照保证。源端在 count 与 export 之间变化时，数量不符立即拒绝；数量恰好不变但内容变化，缺少服务器快照 ID 时无法从计数独立排除，应记录观察时点和这项边界。CSV/XLSX 多重集比较可作附加一致性证据。

不要把同次原生计数绑定直接推广到其他 CLI 命令、未审阅工件、其他 native 函数、未知布局或未知来源粒度。本工件绑定、调用路径和小范围源契约是接纳条件，不能只依靠版本字符串。

## 原型最低验证清单

先用离线合成子进程/事件夹具验证 native 正数、原生 1M 与 fallback 1M 区分、missing hit、新线程、ASLR、错误布局、异常长度、非数字、句柄权限失败、超时、重复命中、断点反复触发与管道回压。严格整数性需要协议前提，夹具应覆盖浮点截断问题，不能把格式化后的数字当作原始数值类型证据。

真实钱包单日原型需先确认不会与未结束查询并发。验收应保留同一调用的数字观察、参数摘要、PID、CLIsha、stdout/stderr、产物 SHA/字节数、解析计数、唯一性或自然粒度结果，以及 fallback=false。原型实测结果由主线程另行提供，本轮不替代动态验收。

本次确定的关键发现为 SinkGrid 条件丢 totalRows、页首位置式合计行修剪、结构异常静默空页、直接 POST 忽略 ReadAll error，以及 TotalRows 原生浮点转整数。当前不启用任何新规则，原 query 超时缺口和其他尚未验证来源继续保留。

## 嵌入 API 定义与 Long.MAX_VALUE 实测

直接只读原 EXE 内的嵌入方法文档和结构定义，按准确方法标题提取，没有调用远端 API。嵌入文档与 CLI 实际 help 存在入口差异，因此本文仅把静态签名/语义当作元数据依据，不假定某个文档命令可运行。

| 方法 | 嵌入定义与限制 |
|---|---|
| ClientReportService.getTotalRows(clientId) | 返回 SimpleReportBO 缓存的当前报表总行数，返回类型 long；与后面的 Count 接口语义不同 |
| getReportDataWithFuturePreview(clientId, pageNum, bizViewClientId) | pageNum 从 0 开始，第三参数是 BusinessView 会话 ID 字符串；先触发业务视图 BO 解析，再取报表数据，没有 isGetTotalRowsCount 参数 |
| getTotalRowsCountWithFuture(clientId, curPage) | 优先从异步 Job 取得总数，否则同步计算；嵌入既有验证记录本身出现过 9223372036854775807 |
| getTotalRowsCount(clientId, curPage) | 受取数设置和过滤链影响；嵌入说明明确“不限制时返回 Long.MAX_VALUE” |
| Query 服务 getTotalRows(clientId) | 未开启统计时返回 Long.MAX_VALUE；其 clientId 是 InsightBO 会话，不可与 ClientReportView 会话直接混用 |
| refreshDataWithDefaultEx(clientId, replaceParamValue, isGetTotalRowsCount) | true 的 isGetTotalRowsCount 会追加总数统计；replaceParamValue=true 会以默认值替换当前参数，并重新执行刷新流程，不是无副作用的查询开关 |

对应嵌入文档方法标题的本次工件文件偏移分别包括 0x80adb6、0x80c9cc、0x8289a9、0x828be1、0x7133b6、0x8700b2。只提取签名及描述，没有输出文档内的示例会话参数或任何真实会话。

主线程报告钱包 10/17 的硬件诊断观察到 Count RPC 值为字符串形式 9223372036854775807，底层 Go kind=24，文件实际 1 行。该值是 Long.MAX_VALUE，不是业务总数、不是零、也不是一百万条记录。即使未来扩充 json.Number 的转换支持，也必须显式拒绝此哨兵，不能解决不了有限计数就把它纳入完整性等式。

kind=24 单独只表明 Go 底层字符串种类，不能单凭它确认命名类型就是 json.Number。若计数证明要记录具体类型，应绑定该工件的类型元数据或准确类型身份；字符串的十进制值则仍需独立严格校验。

还有一个断点归属修正。TotalRows 在 future 调用后 0x140371de0–de3 检查 error，无错误直接跳到 0x140371e8c；同步 Count 调用指令在 0x140371e87，完成后也汇入 0x140371e8c。因此在 0x140371e8c 捕获到值不能单独证明同步 fallback RPC 被调用，它也可能是 future 成功结果在共同出口的第二次观察。需要单独证明进入了同步调用基本块，才能记录为第二个独立 RPC。本文不据“两个返回点都命中”宣称确有两次成功服务调用。

上述文档足以解释 Count 接口可成功返回哨兵，不足以认定当前服务器一定禁用了某个优化开关。也不能把第三个 Preview 参数 0/空字符串解释成启用/禁用计数。刷新开关可能改变日期、机构、通道参数并再次执行查询，当前未调用，更不建议在未知超时查询尚未确认空闲时尝试。

## 原生 query 计数实测及最终复审

主线程随后报告相同钱包 10/17 使用 query --limit 1，TotalDataRows 调用 ClientReportService.getTotalRows 的 RPC 返回有限值 1，类型报告为 json.Number，helper 亦返回 1。这说明该来源存在可取得有限数字的现成计数路径。SinkGrid 因 total=returned_rows=1 不向文件结果写 totalRows，与前文条件赋值分析一致。

此实测由主线程提供，本轮独立复审确认的是以下静态控制流及证据条件，没有重复查询该日，也没有重新运行原型。

| 本工件静态位置 | 含义 | 接纳要求 |
|---|---|---|
| 0x14037076a | getTotalRows RPC 调用返回、检查 error 之前 | 先判断 RPC error 是否为空，再精确解码被允许的数值类型；观察到任意值不等于成功 |
| 0x14037078f | asInt 转换后通过正数/上界检查的 helper 有效返回基本块 | 与原始 RPC 严格解析的数字完全相等 |
| 0x140370787 | 非法、非正或超上界的 helper 返回 0 基本块 | 失败闭锁，不能视作权威零 |
| 0x140370795 | RPC error 的 helper 返回 0 基本块 | 失败闭锁，不能借已出现的暂存寄存器数字放行 |

在此工件中，有效 helper 数值范围是 1 至 999,999,999,999。原始 RPC 需要严格的十进制整数字面量校验与本地范围校验，Long.MAX_VALUE、负数、浮点小数、科学计数法、非法类型、超长文本、错误态和未知类型均拒绝。不能仅凭 helper 有效命中，因为 asInt 的部分路径会把小数截断。原始值为 1.9、helper 为 1 的情况必须拒绝。

推荐采用这条有限数字路径，而非 export TotalRows 的无界 Count 路径。原生计数的证据来源应写成“同次 query 的 getTotalRows RPC 与 TotalDataRows helper 一致”，随后关联另一次同参数 export。不能称为“同次 export 的 native count”，也不能声称两次调用共享服务器事务快照。该边界与既有 count→export 对账流程一致，数字不符就拒绝。

query 的 --limit 1 仅用于小预览；适配器不得把预览行数当总数。静态原生计数函数没有 limit 参数。有限计数大于 1 的已知正对照仍有价值，但应使用单行预览路径验证，不能重新执行已经超时的大 limit 取全量 query，也不能在 1388 视图未确认空闲时触发该来源查询。

最终建议的接纳条件为全部同时满足。

1. 动态 Go 符号、实际加载 base、代码布局与调用位置均验证，绑定 CLI 工件摘要、PID、参数摘要和观察类型；未知布局立即停止。当前 raw 原型中的固定 RVA 和 EXPECTED_CLI 仅能作为当前工件的诊断夹具，模块化实现尚须独立验收，不能把固定地址当通用能力。
2. 同一个 query 进程得到一次可信的 RPC 有限数字及一次匹配的 helper 有效分支，未出现 error/invalid/fallback/歧义事件；query 最终成功退出且 ok=true。只捕获数字但后续页面读取失败或超时，不进行 export 或入库。
3. query 与 export 的来源 ID、profile、日期、机构、通道/商户等实际参数精确一致；保留两次调用和文件的独立身份。只在配置的小范围和上限内运行。
4. export 成功、文件存在且格式/字节校验通过、完整 CSV 解析行数等于有限原生总数，再执行既有类型、范围、金额和唯一性规则。交易主事实按已验证业务键去重及冲突检查；汇总仍保存源多重性，并继续限定碰撞佐证，不套用内容 hash 唯一要求。
5. 原始 JSON 中的 totalRows 缺失保持原样。另记 rpc_native_total、helper_native_total、count_basis、query/export 参数摘要、CLIsha、PID、stdout/stderr 及 CSVsha，不把观察数字伪装成 CLI JSON 已输出的字段。
6. 原生 0 或任何哨兵都不能通过当前 helper 有效分支证明空集。如需支持真正零行，应另有明确原生零成功证据的能力规则，当前不得把 invalid/error 产生的 0 合并进去。

此路径若通过主线程模块化和小范围验收，可作为限定有限原生计数完成契约。它不需要 CSV/XLSX 推断替代权威计数，也不需要修改 SmartBI 或 CLI 文件。原始接口语义、跨调用一致性和当前未知超时来源状态仍如实记录，不借此自动升级旧失败批次。
