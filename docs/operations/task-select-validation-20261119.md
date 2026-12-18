# 任务脚本只读 SELECT 实测

日期：2026-11-19。当前 Windows SmartBI CLI v2.2.0，账号别名 `cardbi-v220`。

## 结论

本轮未验证成功 `DataSourceService.getDataByQuerySql(...)`。已定位当前 CLI 任务试运行入口的执行身份传递缺陷，保持“不可用”，不接入正式采集或报表。

## 实际操作与结果

1. 在当前账号个人任务目录创建一个专用 SELFDEFINE 临时任务，没有建立调度计划。
2. 脚本仅调用 `getDataByQuerySql("DS.payment_hw", "SELECT 1 AS cardbi_select_probe", 0, 1)`，期望一行一列，值为 `1`。不读取业务表，没有 DML、导出、通知或 BI 视图操作。
3. 回读保存后的任务脚本，与本地脚本逐字节一致后，试运行一次。
4. CLI 退出码为 0、外层 `ok=true`，但内层 `testLog` 为：

   ```json
   ["false", "5", "连接服务器异常:用户&quot;&quot;登录应用服务器失败"]
   ```

   内层 `false` 才是任务失败标志；不能把退出码、外层 `ok` 或非空日志当作 SQL 执行成功。没有取得 SELECT 结果，也没有验证业务表的 SELECT 权限。
5. 已删除本次新建任务，服务器返回 `deleted=true`。未修改现有任务、任何 BI 视图、调度计划、登录配置、业务数据库或项目运行服务。

## 原因核对

内嵌接口文档的签名：

```text
String[] ScheduleSDK.testSelfDefineTask(
    String name, String alias, String desc,
    String script, String createUser, String taskId
)
```

其中 `createUser` 是执行身份用户名。当前可执行文件静态代码在 `taskTestCmd.func1` 构造六个参数时，第五个参数为固定空字符串：

- 参数数组每个 interface 占 16 字节，第五项的类型及值分别位于 `+0x40`、`+0x48`。
- `0x1403d5d74` 写入 string 类型，`0x1403d5d78..0x1403d5d7f` 写入指向零长度字符串描述符的静态地址。
- `0x1403d5df3..0x1403d5e0c` 调用 `ScheduleSDK.testSelfDefineTask`，参数数为六。

这与服务器返回的空用户名错误一致。`task test --help` 仅有 `--id`，没有传执行用户名或脚本文件的选项。该结论只针对本次核验的构建，不是版本白名单，也不能推出所有 v2.2.0 工件均相同。

可执行文件 SHA256：`9f450502b69ea9e778d1321714d926b921491d45bfebfc24228be73c1ef5d942`。仅离线分析，没有补丁、注入、改写命令或绕过 CLI 直接调用服务器接口。

## 接入项与边界

任务 SDK 文档表明 `testSelfDefineTask` 返回的是 `[成功, 耗时, 消息]`。现有 CLI 原样包装为 `testLog`，没有已验证的业务结果集传输契约；不能假设脚本最后一个表达式或 logger 输出必然作为数据集返回。

要成为项目可用能力，至少需要：

- 正确传递并验证当前账号的任务执行身份，禁止空字符串及身份猜测。
- 有明确且经过实测的结果集返回方式，不能仅凭“任务执行成功”入库。
- 只开放配置登记的 SELECT 模板；日期、机构、通道及分页有确定约束，不能开放任意 SQL/脚本执行接口。
- 外层错误和内层任务状态均检查，保留空值、零值、无记录及不可用状态。
- SQL 的总量、分页、去重与入库对账继续遵守现有采集契约。行数上限本身不保证源 SQL 不会全表扫描。

当前没有满足首两项，不新增可用数据源、不切换现有采集路径、不宣称补齐任何字段。

## 证据

私有 RAW：`raw/task-select-probe-20261119/`。包括探针脚本、回读脚本、create/meta/test/delete 响应和逐步 SHA256 回执、内嵌接口文档、任务试运行静态指令。该目录被 Git 忽略。

任务删除时 CLI 自动生成的本地撤销存档只含本次探针，未读取或改动其他存档。临时离线分析依赖在核对后移除，没有改动系统 Python 依赖。
