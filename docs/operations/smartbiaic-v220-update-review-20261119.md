# SmartBI CLI v2.2.0 下载及 SELECT 入口核对

核对日期：2026-11-19。本次只下载说明文件、导出本机内置指引及检查命令帮助，没有执行源端 SQL、采集或 BI 资源变更。

## 下载结果

用户提供的 v2.2.0 说明链接返回 HTTP 403，服务端明确返回 `AccessDenied / Request has expired`。签名截止时间为北京时间 2026-10-29 14:10:19。因此尚未读取该链接的说明正文，也没有下载或替换安装包；需要有效的新说明或安装包链接才能继续。

本机已安装版本为 v2.2.0，Windows amd64，构建时间为 2026-09-29T05:45:04Z，gitSHA 为 4437288。工具自报有效期至 2026-11-30T23:59:59Z；这不是 SmartBI 账号登录会话的有效期。

可执行文件 SHA256：`9f450502b69ea9e778d1321714d926b921491d45bfebfc24228be73c1ef5d942`。核对期间文件未替换，登录配置未改动。

## 文档与可执行程序存在差异

本次从已安装工具导出的内置指引 `reference/02_command_reference.md` 第 124 行声明 `datasource query` 可“直连跑只读 SQL”，给出以下示例：

```text
smartbiaic datasource query --id DS.wft_payment --sql "select 1"
```

`reference/05_stance_and_guardrails.md` 第 71 行要求该入口只运行只读 SELECT，不运行 DDL/DML。以上属于内置指引声明，不能视为已读取外链说明或已执行成功。

实际本机命令核对结果：

- `datasource query --help` 返回父级 datasource 帮助，子命令列表没有 query。
- 带 `--id`、`--sql` 和 `--help` 的参数检查返回 `unknown flag: --id`，退出码 5，未执行 SQL。
- `api --help` 返回 `unknown command "api"`，退出码 5。
- 当前帮助提供 `businessView create --datasource ... --sql ... --name ...`。此入口会创建 BI 业务视图资源，不能作为直接只读 SELECT 探针，本次没有执行。

结论：内置文档声明支持直接 SELECT，但本机该构建无法通过所述入口执行。当前错误发生在 CLI 命令解析阶段，不能据此判断 SmartBI 账号没有 SELECT 权限。应先取得有效的新工件下载入口，核实所交付构建与说明的一致性，再用明确数据源上的最小只读语句验证权限。

原始下载错误和本次导出的内置指引保存在被 Git 忽略的 `raw/smartbiaic-update-review-20261119/`，不在公开文档中保存签名链接或登录信息。

后续已实测任务脚本备选入口，发现当前 CLI 的 `task test` 固定传递空执行用户名，任务失败；没有获得 SELECT 结果。专用临时任务已删除，见 [任务脚本只读 SELECT 实测](task-select-validation-20261119.md)。
