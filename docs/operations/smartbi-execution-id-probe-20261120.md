# SmartBI执行ID查询与终止尝试

2026-11-20，北京时间20:34。用户授权尝试通过ID查询或终止我们发起的任务。本轮只做CLI能力检查、一次窄窗口操作日志读取和CardBI状态只读复核，没有新建/修改BI视图、发起业务取数、终止未知任务或修改队列。

## 能力与实际尝试

当前CLI内嵌接口说明中存在以下候选，尚未完成当前服务器在线验证：

| 接口 | 所需标识 | 语义和限制 |
| --- | --- | --- |
| TimeConsumingModule.loadRunning(String clientId) | 同一会话内对应耗时任务的clientId | 返回RunningInfo；空结果不证明旧查询已结束，业务视图clientId也不能自动等同该任务clientId |
| ManagementService.getSqlLogs(...) | 分页及状态过滤 | SQL监控记录；前提是已有监控开启且覆盖对应执行，空页不证明空闲 |
| stopPreparedStatement(String id) | SQL监控中的精确执行ID | 文档描述终止对应PreparedStatement；需要先准确确认归属，不能使用视图ID或CardBI单元ID代替 |

实际执行`api --help`及两个`api doc`检查，均在本机返回`unknown command "api" for "smartbiaic"`。这表明现有二进制没有接线该命令；内嵌文档中的通用调用示例不能当作可用命令。`task`只提供调度定义管理和试运行；业务视图命令没有执行实例的status/cancel入口。

随后通过已登录cardbi-v220对海外卡流水原请求的2026-11-19 17:11—17:15四分钟窗口执行一次RAWSQL_BUSINESS_VIEW_SEARCH日志读取。约21秒后CLI退出码4，stderr中的结构化错误为network，连接RMIServlet的TCP连接超时。不是已证实的SQL执行超时，也不是已证实的权限拒绝或登录过期。失败后停止，未重试其余日志读取。

旧订单2执行证据的stdout/stderr为空，只保存count阶段进程中断；流水旧记录也没有可用远端执行ID。因此本次没有取得可准确调用状态或终止接口的标识，没有发送终止指令。

## 队列复核与外部变化

20:34只读GET/SELECT显示：目标任务总163，排队76，执行中0，完成72，无记录7，失败7，待核验1。订单2的38个原排队单元已经成为34完成、4无记录；对应旧隔离记录resolved_at为北京时间19:17:48。该变化不是本次探测脚本造成的；本次未写队列，现有证据也不说明是谁完成了解除或其依据。

海外卡流水的旧隔离记录仍未解除，其76个单元仍排队。不把另一来源已解除当作此来源已空闲的证明。

## 结论

已找到按执行ID查询/停止的接口线索，但当前CLI调用入口不可用、原请求精确执行ID缺失，且本次在线日志读取遭遇网络连接失败。尚未验证当前账号能否实际查询或终止远端执行。没有将任何未知请求标记为已结束，没有清除剩余来源隔离。

证据位于`raw/queue-stall-20261120/execution-id-probe/`：原始CLI stdout/stderr、时间与退出码回执、`embedded-signatures.json`、`result.json`和`queue-followup.json`。CLI错误输出在stderr且可能夹带版本提醒，最初回执中ok=null表示stdout未提供JSON；最终result.json已离线解析stderr确认错误。修正了解析逻辑，没有因此重复在线请求。
