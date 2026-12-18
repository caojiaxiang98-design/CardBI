# SmartBI 视图占用与查询终态：离线实现审阅

2026-11-19。仅审阅已有反汇编、CLI 指南和当前 EXE 的静态代码/内嵌 API 定义。本轮没有执行 CLI、请求 SmartBI、访问数据库、读取登录配置、修改 EXE、关闭视图或测试任务。写入仅限本文件与 `raw/source-occupancy-review-20261119/`。

## 结论

`BUSINESSVIEW_IS_EDITING` 是业务视图编辑对象/session 状态检查失败，**不是正在运行 SQL 的直接证明**。反过来，一条有执行时长的 `EXECUTE_SQL` 历史日志，也不能证明该次 query 的所有阶段、异步子任务和视图编辑对象都已结束。本次没有得到当前视图空闲证明，不能据此恢复业务取数。

同一 HTTP session 被 CLI 多个进程复用，且曾打开视图但没有完成清理，是有实现依据的候选原因；目前不能认定本次实际占用者就是之前的 CLI，更不能认定为其他用户。内嵌文档没有完整给出服务端检查源代码，不能扩大解释为已证明的跨用户全局互斥锁。

## 证据与可靠性

- 当前 EXE SHA-256：`9f450502b69ea9e778d1321714d926b921491d45bfebfc24228be73c1ef5d942`。只作本次审计标识，不作为版本白名单。
- `occupancy-disassembly.txt`：当前 EXE 指令；原 `cli-functions.json` 的函数 entry 是相对 `.text` 的偏移，反汇编地址加 `.text` RVA。脚本逐项校验当前 EXE pclntab 的函数名与 entry，避免错误符号归属。
- `registry-methods.json`：EXE 内嵌 API 注册表的准确 bean、签名、`rmi_callable`。可调用标记不代表当前账号有权限。
- `diagnostic-methods.md`、`openBusinessViewWithCheck.md`、`closeBusinessViewById.md`、`closeBusinessView.md`：EXE 内嵌文档摘录。它们描述服务端实现，证据强度低于直接审阅当前服务器源代码；不是当前服务器现场状态。
- `fallback-close-callers.json`：静态识别业务视图包对按 ID 关闭 helper 的直接调用者。

机器可读索引中的服务归属以 `registry-methods.json` 为准；拼接进 EXE 的 Markdown 临近标题不可靠，不能据其猜服务名。

## 打开、关闭与异常路径

### 打开错误是否被统一改成 busy

没有发现这种统一映射。当前 EXE 在 `0x140389261` 调用 transport 后，`0x140389266 test rcx,rcx` 判断 **error interface 是否非空**；非空跳到 `0x1403898f9`，经 `xor eax,eax; mov rbx,rcx; mov rcx,rdi; ret` 返回原错误接口，没有读取业务 bool，也没有创建 BUSINESSVIEW_IS_EDITING 常量错误。

transport `normalize` 分别存在非 JSON 响应、会话过期、通用服务端业务错误等分支。通用错误保留服务端 retCode 与 message/detail（`0x140359b24..359d15`），retCode 写入错误结构；不是把权限或网络错误统一变成编辑占用。该字面量在当前 EXE 的离线搜索仅命中内嵌方法文档，而非专用本地分类分支。

本地采集器 `collect-source-facts.py` 的现有逻辑仅当结构化 `error.code == 'BUSINESSVIEW_IS_EDITING'` 时分类 `source_view_busy`，不是所有 error 都 busy。**只有留存的具体 CLI 响应确实具有此 code，才能采用该分类**；原生 hook 观察到 `error=true` 本身不提供错误码，不能据此单独认定编辑锁。网络/权限失败须保留其实际错误，不能用文档或邻近失败响应替代该次 RPC 的证据。

若 CLI transport 自动处理 session_expired 并重登，当前 session 可能已经变化。即使随后能读取当前 session，也必须与原执行的 session 摘要核对，不能假定仍指向原来的 BO。

| 操作 | 可核实语义 | 诊断限制 |
|---|---|---|
| `BusinessViewService.openBusinessViewWithCheck(viewId)` | 文档：从 session 检查视图正在编辑时抛 `BUSINESSVIEW_IS_EDITING`，否则调用 `openBusinessView` | 会打开资源，不是无副作用的空闲探针；没有返回编辑者/运行 SQL 的只读状态结构 |
| `openBusinessView` | 返回 `[businessViewClientId, dsId, queries, resStatus, clientConfig]` | businessViewClientId、HTTP sessionId、预览 clientId 不可互换 |
| `BusinessViewService.closeBusinessView(businessViewClientId)` | 文档：移除 session 中对应属性、关闭持有连接、归还 BO；对象已不存在可静默返回 | 不能把返回 null 当作此前确实占用、或所有 SQL 已终止的证明 |
| `closeBusinessViewById(viewId)` | 文档：遍历当前 session 属性，将所有引用该 viewId 的 BusinessViewBO 逐个关闭；支持 RedisSession，返回关闭数量 | 范围可能包含当前 session 下多个对象，不限于本次命令；属于改变服务器状态，不能强关未知对象 |

query/export 的 `openBusinessViewPreview` 在 `0x140389261` 发出检查打开调用，成功后提取 clientId，再创建预览。`0x140389de5..389df1` 的清理闭包调用 `CloseQuiet(... closeBusinessView, clientId)`。原 `disasm-5.txt` 中 query 在 open 成功后才登记退出清理；export 的公共 ExportGrid 亦使用返回的清理动作。

`CloseQuiet` 在 `0x14036f1e0` 调用 transport，错误分支仅写“释放会话失败（已忽略）”警告并返回；按 ID helper 在 `0x14038acc4` 调用接口，其失败也只警告。**因此即使主操作返回成功，也不能仅凭退出码断言清理已成功**。

若进程被强制结束，不能保证 Go defer 执行。若打开请求已到服务端，但客户端在响应返回前超时，客户端可能拿不到 clientId，无法据本地输出定位清理对象。两者都是残留候选，不能由静态代码确认这一次确实发生。

## meta 是否可能留下编辑状态

- `businessView meta --only base` 对应 BaseMeta/Catalog 读取路径。`0x14038b394..38b3a9` 精确比较 only 字符串长度 4 与 ASCII `base`，匹配后 `0x14038b3cf` 调用 BaseMeta 并在 `0x14038b4ef` 返回；不经过 `0x14038b531` 的 readBusinessViewContent。已审 `BaseMeta` 调用 `CatalogService.getCatalogElementById` 等基础元数据接口，不调用视图检查打开。主进程取得 author/created/modified、没有锁状态字段，与此一致；这些字段无法证明空闲。注意 `base,fields` 等组合不满足这个精确 base 快路，不能沿用此保证。
- 包含 SQL/字段/参数等内容的 meta 会进入 `readBusinessViewContent`。`0x140396be0` 调用 `openBusinessViewWithCheck`；成功并取得 clientId 后才登记 defer，`readBusinessViewContent.deferwrap1` 在 `0x140397606` 调用 `closeBusinessViewByIdQuiet`。
- 该 helper 的静态直接调用者是 create、update、readBusinessViewContent 的 defer；本次没有找到 query/export 对它的直接兜底调用。不能假设所有取数异常都会按 viewId 自动解锁。
- 因此完整 meta 虽不读取业务行，也有打开/关闭会话对象的副作用；超时/强杀/清理失败可能留下编辑对象。不得反复调用完整 meta 验证“是否空闲”，更不能把它当作只读占用列表。
- 正常内容 meta 的按 viewId 清理也可能关闭该 session 里引用同一 viewId 的旧 BO，不限于 meta 新建对象。**只读业务定义不等于无会话副作用**。原 query 的数据源 worker 终态未知时，尤其不能用 fields/sql/full meta 间接释放对象。打开失败发生在注册此 defer 之前；收到 BUSINESSVIEW_IS_EDITING 不会因此自动进入按 ID 清理。

## 可供主进程核实的候选接口

以下仅是离线查明的接口，没有在本轮调用；不构成新增在线调用授权。继续遵守只读、窄范围和权限边界。

| 注册 bean / 方法 | 文档语义 | 能证明什么 / 不能证明什么 |
|---|---|---|
| `SessionService.getCurrentSessionId()` | 取得当前 HTTP session ID | 可在内存与既有日志 session 摘要匹配；不能证明等于历史会话，不能输出原值 |
| `SessionService.getCurrentClientSessionId()` | 调用当前 session 获取后，再通过 SessionManager 添加/生成 client session ID | 有生成状态的语义，不选作纯读取探针 |
| `SessionService.getAllSessionMsg()` | 活跃会话列表，含 session/client/user/login/freeTime；通常要求 `MANAGE_SESSION_VIEW` | 能确认会话存在和用户归属，不是某个 view 的编辑者/SQL 列表；不是窄范围接口，未经范围确认不执行 |
| `TimeConsumingModule.loadRunning(clientId)` | 当前 session 中查找该 clientId 的耗时任务，返回阶段、异步任务、是否完成等 RunningInfo；不存在/类型不匹配返回 null | 需要已知、正确种类的历史任务 clientId；不能猜 ID。null 不能证明视图空闲或该条数据库 SQL 已结束 |
| `BusinessViewService.getBOIdByClientId(businessViewClientId)` | 当前 session 中 clientId 对应 BO 的 viewId | 只能针对已证实属于本次 CLI 的准确 ID；一个对象不存在不能排除该 view 的其他对象。不能枚举或清理未知对象 |

没有在当前业务命令 meta 的已审输出中发现可直接返回“viewId 的所有编辑者、占用对象、关联运行 statement”的状态接口。API 注册表包含更多 session/dump/管理方法，但不因此推荐读取任意 session 属性或全量 dump；可能暴露凭据/业务上下文，有些接口有严格白名单或运行时上下文副作用。`judgingEditability` 判断的是 WRITE 权限，不是运行占用。

## CLI 会话、日志关联及更正

CLI 指南与 `Store.LoadSession/SaveSession` 的静态实现显示：按 account-key 在配置根的 `sessions/<key>.json` 持久化会话；登录实现调用 SaveSession，transport 会捕获 session cookie。该文件是认证资料，本轮未读取。仅凭相同 account-key 或用户名，不能断言两次命令使用同一历史 HTTP session。

尚未在已审 query/export 的标准结果与会话存储路径中确认持久化每次 businessViewClientId 的完整审计机制。没有它时，不能凭 PID、参数摘要或资源 ID 还原历史 BO clientId。用户已有日志的 session 摘要可以参与关联，但需取得原调用对应的身份和资源证据，不能把新生成 ID 当作旧 ID。

**更正早期中间判断**：按当前 EXE 校正 `.text` 地址并校验符号后，实际 `log session --id <sessionId>` 调用 OperationLogService 的 `getAllLogBySessionId`（注册 bean 为 `operationlog`），不是 `getClientId()`。这个命令没有窄时间范围，会读该 session 整段日志；主进程已决定不执行，本轮支持该限制。另一个 `DataSourceService.getClientId()` 文档描述生成临时 UUID，不能用于取得 HTTP session。

主进程现有 4 分钟窗口的 RAWSQL_BUSINESS_VIEW_SEARCH 和 EXECUTE_SQL、同用户和同 session 摘要，可关联为一次候选执行链。但 `执行时长=30146ms` 没有提供明确的 statement 终态标志；参数名里的“结束日期”不是结束事件。本轮没有审阅到当前服务器 EXECUTE_SQL 日志落点代码，不能进一步认定它是整个 query 完成证明。

主进程另观察到 17:21:32 的 getTotalRows RPC 返回 `error=true`，随后旧 observer 立即强杀自有 CLI。这与“Go defer 未执行、同一长期 HTTP session 残留视图 BO”的候选机制相容，但没有该次 RPC 的具体 code/clientId 时，不能确认它恰为编辑错误，亦不能把同时出现的 30146ms SQL 日志当作数据源 worker 终态。

## 恢复前的最低证据

把“数据库 statement/异步查询已结束”和“同 session 中该 view 的编辑对象已释放”作为两个独立条件。需服务器运行监控/数据源历史的准确执行标识与终态，及能够覆盖该 view 当前对象的权威状态或管理员确认。历史操作日志、会话空闲时长、进程退出、本机无子进程、等待超过超时阈值，都不能替代两项证明。

现有证据尚不满足条件时，保留 `upstream_state_unknown` / 待核验，停止该来源的后续请求。不要 query/export/count 试探，不执行 task test 作为诊断，不 logout/relogin 换 session、不绕过 CLI 直接 RPC、不调用 close/remove/invalidate/disconnect/cancel 接口强行恢复。本轮没有实施任何这些操作。

## 最后离线补查：找到一个 SQL 当前状态监控候选

补查当前 EXE 的方法注册表和内嵌文档后，**找到明确包含“运行中 SQL”状态过滤的只读候选**，不仅是历史操作日志或会话列表：

```text
ManagementService.getSqlLogs(
    int page, int pageRows, boolean finish, boolean run, boolean faild,
    String sortValue, boolean isPositive
) -> SQLLogGroup
```

同签名也登记在 `LocalManagementHandler`；文档说明 ManagementService 委派 handler，所以这是一个能力的两个入口，不算两个独立证明来源。两个注册项均有 `rmi_callable=true`，没有验证当前账号权限或当前服务器接口实际可用性。

内嵌文档明确说明：分页查询被监控 SQL，`finish/run/faild` 分别控制已完成、运行中、失败状态，返回日志明细、分页计数 SQLLogCount 和最大监控阈值。**关键前提是监控已经开启**：ManagementService 文档明确写“需先 loadSQLLogData 开启监控才有数据”。本轮没有调用，也不建议自动调用 `loadSQLLogData`，它有开启/重启监控的副作用；`stopPreparedStatement`、`setMonitorHsql`、`addSqlLog` 等相邻写接口全部排除。

因此它可作为下一步只读诊断扩展的准备依据，但仅限于既有监控已经启用且范围得到确认：

- 先核实当前权限、既有监控启用情况、监控范围与阈值；不以启动监控来补足只读条件。
- 后续若获准通过现有 CLI 的 API 能力读取，应分页、小条数，优先只查看状态及最小关联标识；原始 SQL、参数、IP、会话值不直接输出。本轮没有构造 RPC 或执行命令。
- `null`、空页或运行中列表为空，可能是监控未启用、未覆盖目标数据源/节点、阈值过滤、记录已淘汰或分页未完，**不能直接证明原 statement 已结束**。
- 能否用其明细定位本次 query，需要额外核对真实返回字段和已有查询ID/session/时间关联关系；目前没有证据说明它的查询标识等同于业务视图 ID。
- 即使准确 statement 已显示完成，业务视图 BO 是否已释放仍是另一项独立条件。

搜索记录：RunningSQL、ExecutingSQL、SQLInfo、executeSQLLog、ConnectionMsg 在本工件中未命中；QueryInfo 命中的是 setQueryInfo 等视图定义操作，不是监控。扩大到 SQL 日志监控方法名后命中上述 getSqlLogs。getSqlString 只读 SQL 定义而非执行状态；getSQLResult/getSQLResultEx 会执行 SQL，不属于诊断候选。

证据新增 `raw/source-occupancy-review-20261119/sql-monitor-registry-candidates.json`、`sql-monitor-documentation.json`，保留签名、注册表偏移及文档。它们都来自 EXE 静态字节，没有网络现场证据。
