# 本机非正式控制台运维（软件验证与部署边界）

本文件记录已经实现的接口与部署前置条件，不是部署批准或真实采集成功证明。
当前准确门禁见[验收记录](../evidence/local-nonformal-console-acceptance.md)。
设计和范围以[已批准方案](../superpowers/specs/2026-10-19-local-nonformal-console-design.md)为准。

功能开发与基线/增量软件验证已收尾。2026-10-21 经用户批准，独立本机 Web
运行数据库、三个新运行身份及专属根 ACL 已部署，登录和页面通过真实数据库浏览器验收。
采集 Worker 未启动、来源绑定未验收，未调用 SmartBI 或读取其登录配置。
HTML 下载先认证冻结字节，再持久记录 `html_download_authorized`，确认审计成功后才释放附件。
该事件表示授权释放，不证明客户端收取完成；预览保持只读，审计失败不会触发采集或重新构建。

## 本机 Web 部署状态（2026-10-21）

以下独立 schema、三个不存在的账号和新根已在本次批准范围内创建；没有修改既有账号或其他数据库。
账号 Host 限制为部署时验证的 Docker 转发客户端精确 IP，不使用 `%`。
若 Docker 网络改变导致登录失败，应重新核对，不扩宽 Host 或重置既有身份。
原始部署范围表保留如下，Worker 与来源绑定仍未部署验收。

| 对象 | 建议范围 |
| --- | --- |
| 实例 | 既有 CardBI 专属 MySQL 8.4，`127.0.0.1:3307`，不操作其他项目实例 |
| 独立 schema | `cardbi_local_validation`；若已存在，先核对，不覆盖或清空 |
| 运行身份 | `cardbi_local_control`、`cardbi_local_read`、`cardbi_local_worker`；只创建缺失的专属身份，不能修改同名既有账号 |
| 受限目录候选 | `D:\Projects\CardBI\raw\local-validation\console-runtime` 及固定子目录；若已存在数据则停止核对 |
| ACL 范围 | 仅批准的新专属根及其子目录，不修改个人 home、现有 CLI profile 或其他目录 |
| 本机入口 | `127.0.0.1:8091`；只在端口无未知占用、身份/配置验证完成后启动 |
| 来源绑定 | 既有 `cardbi-v220`，具体工具/能力摘要和 profile 根须核实；不复制、读取、解密或创建 CLI 配置 |
| Worker | 需另行明确批准启动，先核对新运行队列为空；开发者不发送真实采集确认 |

数据库迁移已完成（17 张业务表及独立版本表），随机凭据仅保存为当前 Windows 用户范围的
DPAPI 密文 `runtime.dpapi`，位于受限根下且被 Git 忽略。应用运行账号没有全局权限或 GRANT OPTION。
Web 启动器只向子进程注入 CONTROL、READ 和存储根，不注入 Worker/profile/工具配置。

### 现在如何打开页面

在部署所用的 Windows 账号的交互式 PowerShell 运行：

```powershell
cd D:\Projects\CardBI
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\ops\local-validation\start-console.ps1
```

`-ExecutionPolicy Bypass` 仅用于该子进程，不修改机器或用户的持久执行策略。
终端显示新的单次登录码后，打开 `http://127.0.0.1:8091/local-validation/login` 并输入。
终端必须保持打开；正常退出按 Ctrl+C。启动器仅启动 Web，不会启动 Worker。
不要再直接运行未注入配置的 `cardbi-local-console.exe`。密文不能直接用于另一台电脑或另一个 Windows 用户。

本次浏览器验收使用临时 Web 进程，验收结束已正常停止；不保留或复用测试会话、登录码。
验证了登录、空任务工作台、新建表单、日期/机构选择、对比期切换和正式按钮禁用；
桌面 1440×1000、Edge 无页面/控制台错误，无外部请求。浏览器只 POST 登录，未提交预览或任务。
验收前后 job/control/source-unit/source-attempt/launch-event 均为零。
另以新运行身份验证 8 项越权操作被拒绝（零行 SQL），未修改业务数据。
启动器通过 PowerShell 语法检查；本次未验证受管来源、采集、报告生成或备份恢复。

由于没有 Worker，预览及维度查询不能完成；当前仅验收登录与页面，不是可采集状态。
实际来源仍需另行批准和绑定验收，不自动查询或重跑。

## 运行边界

- 仅 `local_nonformal`，固定账号别名 `cardbi-v220`、来源 `card_order2.v1`。
- 控制台固定 `127.0.0.1:8091`，不是 LAN 服务；不能修改 Host/Origin 规则来实现远程访问。
- 正式采集保持禁用；本机入口不赋予正式来源资格或正式报告发布权限。
- 预览、覆盖、维度、刷新、轮询及下载不启动来源；确认任务后才可能消耗明确的单元预算。
- 来源失败即停止后续单元，不自动重采。已经提交的完整输入与已发布报告分别保留。
- 已安装 CLI、个人 profile 和真实历史数据不作为软件测试夹具。

## 部署前必须另行批准

运行数据库、运行账号、目录 ACL 与真实来源验收不是开发测试批准的延伸。
先前测试批准只覆盖临时权限对象；本次运行对象由 2026-10-21 的独立部署批准创建，未复用测试账号。
以下要求继续适用于 Worker、来源绑定及后续部署变更，不能把本次 Web 批准扩大为采集批准。

1. 明确独立本地域 schema、实例端点、迁移身份及 CONTROL/READ/Worker 运行身份。
2. 明确受限存储根、Windows 用户、备份位置及 ACL；不得顺便修改个人 home/profile 权限。
3. 确认迁移、权限、存储、回滚和应用版本清单，并在停机窗口内执行。
4. 完成实际身份的正向准入与反向权限验收，确认个人 CLI 文件未被 Web 读取。
5. 用户在页面确认新的机构日期范围与单次预算，才进入真实来源验收。

## 配置注入与职责

产品配置从进程环境读取，不自动加载 `.env`。不要将密码、DSN、bootstrap 或完整命令写入日志。
如果使用受限环境文件，必须由获批启动器向对应进程注入，文件不能提交仓库。

| 变量 | 用途 |
| --- | --- |
| `CARDBI_LOCAL_CONTROL_DSN` | Web 控制元数据读写 |
| `CARDBI_LOCAL_READ_DSN` | 已授权聚合报告与制品元数据读取 |
| `CARDBI_LOCAL_WORKER_DSN` | Worker 本地账本、输入和报告必要 DML |
| `CARDBI_LOCAL_STORAGE_ROOT` | 本地受限存储根；聚合报告子目录固定为 `reports` |
| `CARDBI_LOCAL_EXECUTABLE` / `EXECUTABLE_SHA256` | 显式工具路径及批准的制品摘要，后者同样带 `CARDBI_LOCAL_` 前缀 |
| `CARDBI_LOCAL_CAPABILITY_PROFILE` / `CAPABILITY_SHA256` | 经过批准的能力契约及摘要，后者同样带上述前缀 |
| `CARDBI_LOCAL_PROFILE_ROOT` | 既有个人 profile 根；不复制、解析、解密其内容 |
| `CARDBI_LOCAL_BINDING_GENERATION` | 本机来源绑定版本；改变后不得静默复用旧预览 |
| `CARDBI_LOCAL_SOURCE_TIMEOUT_SECONDS` | 默认 1800 秒，允许 60–3600 秒 |
| `CARDBI_LOCAL_PROFILE_MODE` | 首版本机模式为 `personal-nonformal` |

当前配置接受 `mysql+pymysql`、显式 loopback IP/端口、`cardbi_local_` 开头的独立数据库名，
并分别校验用户名 `cardbi_local_control`、`cardbi_local_read`、`cardbi_local_worker`。
不得因此在现有实例自动创建这些对象；同名账号是否存在、授权目标、备份均需先核对。
首版本机 DSN 不接受查询参数；不能据此声称已支持远程数据库 TLS 部署。

Web 使用 `LocalWebSettings` 和独立 `LocalReportReadSettings`；不向 Web 注入 Worker/profile/工具配置。
完整 Worker 设置仍在 Worker 进程内验证；运行身份只允许本地必要操作，无 DDL/GRANT/正式权限。
表级权限与应用 actor/机构校验共同生效，不声称数据库具备 row-kind 级行安全策略。

## 迁移、文件与备份

本地迁移使用 `local_migrations` 和独立 `local_alembic_version`，不接入正式迁移历史。
迁移环境仅接受经过验证并显式注入的 MySQL 连接；没有自动读取 DSN 的普通 Alembic 命令捷径。
迁移账号仅用于批准窗口，应用启动不会自动建库、建账号、迁移或改 ACL。
MySQL DDL 会隐式提交，不能把迁移与报告发布 DML 当成一个可回滚事务。

本地 schema 当前包含 17 个业务表；两张新增控制表独立保存类型化请求和选项，不把核心字段塞进审计 JSON。
存储根分别保存 evidence、staging、temp、reports、backups。检查 owner、有效 ACL、对象身份、
链接/reparse point 和容量；任何无法证明的身份或持有期变化都拒绝准入，不自动修复证据。

单来源文件上限 256 MiB、总存储 10 GiB、单 HTML 20 MiB。RAW/ODS/报告默认保留 30 天，
metadata/脱敏审计 180 天；清理必须遵循 snapshot→input→RAW 依赖闭包。
未决控制链与来源防重 tombstone 不因普通保留期到期而被清零。超限先停止新任务。
备份同样敏感，默认 30 天；同时保留账本、输入、报告及原始依赖。未完成实际恢复演练前，不声明 RPO/RTO。

## 经部署验收后的手工启动

以下是产品入口说明，不表示本轮开发已经执行这些命令。
先核对端口无其他进程占用，不停止或接管未知进程。每个入口必须使用获批进程环境和显式操作者范围。

```text
cardbi-local-console --actor-ref <批准的操作者标识> --institution-id 100570000001
cardbi-local-worker --actor-ref <同一操作者标识> --institution-id 100570000001 --worker-id <独立Worker标识>
```

第二个机构通过重复 `--institution-id` 显式授权。不要把 CLI 登录用户名或密码作为 actor_ref。
控制台在真实本机终端显示一次性 bootstrap；不重定向到日志、不放入 URL。
在 `/local-validation/login` 输入该码，获得 HttpOnly、SameSite=Strict 的独立会话。
会话闲置 30 分钟或最长 8 小时过期，进程重启失效；不会注销 SmartBI 自己的会话。
Worker 启动可能执行已经确认的排队任务，因此未批准真实来源窗口前不得启动真实 Worker。

预览的 10 分钟有效期约束确认提交，而不是所有已确认任务的启动截止时间。
过期预览必须重做；已在有效期内确认的原任务排队不重置计划、重试票据或来源预算。
Worker 真正执行前仍重新验证授权、覆盖和绑定等全部条件，不能把排队状态当作来源已就绪。

## 故障处理与停止

| 现象 | 安全处置 |
| --- | --- |
| `CONTROL_PENDING` | 读取同一 request_id，保留原幂等键，不换键重复排队 |
| `PLAN_STALE` / 过期 | 检查绑定/范围变化，重新人工预览；不延长旧确认 |
| `failed` / `timed_out` | 看安全原因和已提交输入；不按通用“重跑”按钮再次查询 |
| `unknown` / 清理未知 | 先只读核对本机效应；不能直接重试或删除账本 |
| 输入已提交、报告未完成 | 仅在证据完整时申请离线恢复；此路径没有 Runner |
| 取消后报告已发布 | 保留已确认发布结果；取消不撤销输入和既有快照 |
| CLI 升级或 profile 改绑 | 核对批准制品/能力与绑定；版本不是强制白名单，不回退 default |

停止维护时先停止接收新任务，读取并记录已确认队列和来源效应；正常停止只针对本次拥有的进程。
不强杀机器上的 Python/CLI 进程，不丢弃 UNKNOWN，不靠重启清零来源预算。
### 非执行式运维预检

`ops/local-validation/operations_checks.py` 提供 `backup-check`、`start-check`、
`stop-check`，只检查显式目标声明和目录元数据，不执行备份、启动、停止、迁移或 ACL 操作。
脚本不读取环境文件、秘密、CLI profile 或目录文件内容。

三个动作均需显式提供以下参数，不接受 DSN 或密码：

```text
--listen-host 127.0.0.1 --listen-port 8091
--database-host <批准的loopback地址> --database-port <批准端口>
--schema <批准的cardbi_local_数据库名>
--control-user cardbi_local_control --read-user cardbi_local_read --worker-user cardbi_local_worker
--owner-ref <批准的操作者标识>
--storage-root <既有受限根> --backup-root <既有备份根> --allowed-root <准确允许根>
```

`--allowed-root` 可重复一次，不能使用磁盘根、项目根或个人 home。存储根必须准确匹配一个允许根；
备份根只能是其固定 `backups` 子目录或另一个明确允许且不重叠的根。
`stop-check` 还需 `--process-role console|worker --pid <明确PID> --started-ns <创建时间纳秒>`。
这些值只是声明，不是进程身份或部署批准的证明。

脚本输出闭合 JSON，不回显目标。参数错误退出 2；拒绝或缺证据退出 1。
当前 CLI 没有原生进程证据采集器，因此其他声明正确时仍返回
`PROCESS_EVIDENCE_REQUIRED`，不能把它解读为环境准备就绪。
即使纯测试注入声明得到 `passed_declared_checks`，`execution_permitted` 也始终为 `false`。
真实身份、端口、队列/未知来源效应、ACL/容量、数据库权限及一致备份/恢复仍需另行受控核对。

本次只交付非执行预检；实际运行启停、备份/恢复演练及完整运维验收尚未完成。

## 回滚

回滚前停用入口并备份该本地域的 schema、账本和文件依赖。已有证据时不得执行删除表式降级；
本地迁移会拒绝有证据的降级，MySQL 隐式 DDL 提交也不会被 Python 异常撤销。
优先回退到兼容代码并保持维护停止状态；需要恢复时只恢复获批的独立备份，不覆盖其他项目实例。
移除两个入口或页面不等于可以删除数据。销毁数据域及防重 tombstone 需独立、明确的批准。
