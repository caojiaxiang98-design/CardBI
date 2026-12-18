> GitHub 源码快照：2026-12-18。当前前后端分离入口为 React/Vite 前端（本机 5173）和 FastAPI 后端（本机 8092）。
> 前端启动见 [frontend/README.md](frontend/README.md)，当前采集与报告流程见 [重构说明](docs/operations/cardbi-collection-report-refactor.md)。
> 本仓库包含当前工作区源码及未提交的开发成果，采用全新的 Git 历史。本机凭据、原始采集文件、运行日志、依赖目录和临时智能体工作目录未上传。
> 已有数据来源缺口和采集恢复问题见 docs/operations 内对应核对记录；这不是完成全量业务验收的生产发布。
> 后端默认包含进程内采集执行器，启动前需核对当前账号、数据库配置及积压任务。下文保留项目早期架构和运行记录。

# CardBI

CardBI 是一个面向收单交易分析的可信批处理与报告应用。数据消费边界是可审计、可复现的
RAW 数据包，生产设计不依赖开发者电脑或个人 SmartBI CLI 会话。

**本机流程更新（2026-11-05）**：已接通看板一键提交、机构日进度、显式失败重试和当前页内嵌八章报告，支持币种/支付通道筛选。无权威总行数的文件只能生成“非正式 / 全天完整性未核实”报告。专属运行库已升级 l06，Worker 已更新；旧 Web 需在原终端 Ctrl+C 后重启 `ops/local-validation/start-dashboard.ps1` 并重新登录。详见[最新运行手册](docs/operations/local-runs-v1/runbook.zh-CN.md)。下文较早日期记录保留历史语境，不代表当前服务状态。

**界面更新（2026-10-30）**：本机看板新增八章侧栏导航、紧凑筛选、搜索多选、独立采集抽屉及移动端菜单。
本轮只改界面，不会自动采集。更新后关闭原 Web 终端，执行
`powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\ops\local-validation\start-dashboard.ps1`，
再访问 `http://127.0.0.1:8091/local-validation/login`，使用新终端登录码登录；Worker 不需要因界面更新而重启。
新增静态组件及许可证见[依赖说明](docs/依赖说明.md)。

本轮正在完成样品 HTML 风格的本机交互看板：八章报告、币种/通道等筛选、显式一键采集、
已有数据离线构建及筛选结果 HTML 归档。启动接线已加入 `--dashboard`，详见
[本机看板说明](docs/operations/sample-dashboard-local.md)和[本轮验收记录](docs/evidence/sample-dashboard-acceptance.md)。
新看板运行库迁移、既有账号授权和真实 Worker 尚未执行；完整规模性能仍未通过。
下面 2026-10-21 的部署记录描述既有控制台，不表示新看板已部署完成。

> 当前状态（2026-10-21）：本机非正式验证控制台功能开发及基线/增量软件验证已收尾；
> 经用户批准，独立本机 Web 数据库、运行账号和受限目录已部署，真实数据库登录与页面验收通过。
> 启动命令：`powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\ops\local-validation\start-console.ps1`。
> 随后访问 `http://127.0.0.1:8091/local-validation/login`，输入终端单次登录码。启动器只启动 Web。
> 已实现任务预览、筛选、确认、取消、恢复及冻结报告预览/审计下载，合成浏览器与专属 SQL 验证通过；
> 采集 Worker 未启动，来源绑定、采集/报告生成及备份恢复尚未验收。参见[控制台验收记录](docs/evidence/local-nonformal-console-acceptance.md)
> 和[本机运维说明](docs/operations/local-nonformal-console.md)。正式采集保持禁用，没有自动发起真实采集。
>
> 既有正式 SmartBI capability contract 迁移状态：
> 集成验证后续执行；不能据此宣称最终软件完成或正式 P0 通过。受管节点、服务身份、CLI 创建的
> 加密服务 profile 及更新后的 readiness/审批前提尚未满足。2026-10-13 个人会话的一行探针
> 仅是非正式功能观察，不证明全日完整性，也不能导入正式 P0。此前 Round 0–6 的
> [历史验收记录](docs/evidence/round-6-unified-acceptance.md)不证明本次迁移已验收，
> 也不证明真实业务报告已发布。

## 当前能力

- RAW Package Contract v1：固定文件结构、严格清单和版本约束。
- RAW 数据包校验：完成标记、路径、文件大小、SHA-256、CSV 表头、行数、版本化 producer-result 查询/健康/实际尝试证据和状态一致性校验。
- 安全路径处理：拒绝绝对路径、目录穿越、符号链接和 Windows reparse point。
- 可替换的数据源接口：`SourceExtractor`、`ExtractionRequest` 和 `ExtractionResult`。
- 安全可观测事件：只允许经过约束的字段和值，避免路径、凭据和敏感交易数据进入日志。
- MySQL 8.4 持久化：最小权限账户、Alembic 迁移、不可变 ODS/input version、精确成员关系和安全 finding。
- 原子提交与恢复：固定锁序、批量 DML、幂等重放、跨批冲突、连续 checkpoint、有界重试和完整证据核验。
- 全部测试使用合成数据；MySQL 集成测试只连接 CardBI 专用 `cardbi_test`，不访问 SmartBI。
- `card_order2.v1` 离线摄取：严格验证29列表头、CLI行数控制、时间/金额/状态，完成重复、冲突和隔离分类，并生成确定性输入版本候选。
- 托管 SmartBI 采集目标契约：既有加密服务 profile、无 shell 有界子进程、闭合 capability/来源注册表、MySQL ledger 与失败恢复；迁移后的最终集成验收待执行。
- 固定输入 DWD/DWS/ADS：版本化指标、金额按币种、覆盖/能力状态、八章报告模型和精确对账。
- 可信发布：候选构建、阶段恢复、验证、冻结、短事务发布及上一版本保留。
- 四页应用：经营总览、动态八章报告、交易与脱敏卡组观察、数据与报告中心。
- 服务端授权：领导、分析员、管理员三类角色，HMAC 代理身份和机构范围约束。
- 固定快照导出：HTML、CSV、PDF 异步队列，字节/行数/容量/保留限制、摘要和审计。
- 内网部署：非 root 只读容器、独立导出卷、健康检查、备份/PITR、回滚和 CLI 到期手册。

详细边界见 [ADR-0001](docs/adr/0001-managed-extraction-and-raw-boundary.md) 和 [RAW Package Contract v1](docs/contracts/raw-package-v1.md)。ADR-0001 已于 2026-09-22 由项目负责人接受。

SmartBI 升级按 [ADR-0002](docs/adr/0002-version-independent-smartbi-cli-capability-contract.md)
使用闭合 capability ID，不以 CLI 版本白名单分支。版本仅为有界、不透明审计文本；正式部署仍须
批准精确可执行路径/SHA-256 和 capability profile 的规范 SHA-256。首个 profile 为
`smartbi-native-query-v1`，具体 ID、审批、轮换与回滚见 [Round 2 手册](docs/operations/round-2-smartbi-collector.md)。
CardBI 只绑定既有 CLI 创建的加密 profile 和显式 account 引用，不读取、复制、解密或创建配置。
正式全量显式使用 `--limit 0`，权威总行数须与解析及封包行数相等；默认预览不能发布。
严格 UTF-8、UTF-8 BOM、GB18030 经精确有序 29 列表头检测，原始字节不变，canonical CSV
为无 BOM UTF-8。新包使用 SourceEvidenceV2，历史 V1 只读验证/重放，不改写或降级。

既有个人 `personal-nonformal` **探针命令**只允许另行批准的冻结 P0 范围外有界单元，不能发布 RAW、
注册/消费 P0、访问 MySQL、写 ODS、推进 checkpoint 或构建/发布报告。冻结 P0 每单元只准
一次正式来源启动、无自动来源重试；禁止用来源查询探索兼容性或解释差异。
此次迁移保留样例八章及同一快照的 API/HTML/PDF/CSV 语义、按币种金额与能力状态。

新本机控制台是 [ADR-0003](docs/adr/0003-local-nonformal-task-console.md) 定义的独立
`local_nonformal` 数据域，固定账号别名 `cardbi-v220`，只监听 `127.0.0.1:8091`。
它与上述无数据库探针不同，可在明确确认后把完整输入和八章 HTML 报告提交到独立本地域；
不写正式 RAW/ODS/P0 或正式发布指针。Web、Worker 和报告读取使用分离身份。
当前代码存在两个入口 `cardbi-local-console`、`cardbi-local-worker`；本机 Web 运行数据库、账号和目录
ACL 已按独立批准部署。请使用上述 Web 启动器注入配置；采集 Worker 仍需另行批准，不得复用临时测试身份。

## 环境要求

- Python `>=3.14,<3.15`
- Windows PowerShell（当前主要验证环境）；代码同时保留 POSIX 校验路径
- Git

当前运行、开发和构建依赖及其用途见 [依赖说明](docs/依赖说明.md)。
本轮实现取舍、依据及失误成本见[开发裁定记录](docs/evidence/local-nonformal-console-rulings.md)。

## 本地安装

建议使用项目专用虚拟环境：

```powershell
cd D:\Projects\CardBI
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

不要提交 `.venv`、`.env`、SmartBI 登录信息、数据库 DSN 或任何真实交易文件。

## 配置

仓库只提交无凭据的 [.env.example](.env.example)。当前代码直接从进程环境读取配置，不会自动加载 `.env` 文件。

PowerShell 示例：

```powershell
$env:CARDBI_RAW_INBOX = "D:\CardBI\raw\inbox"
$env:CARDBI_RAW_ARCHIVE = "D:\CardBI\raw\archive"
$env:CARDBI_RAW_CONTRACT_VERSION = "1"
$env:CARDBI_MAX_PACKAGE_BYTES = "1073741824"
```

约束：

- `CARDBI_RAW_INBOX` 和 `CARDBI_RAW_ARCHIVE` 必须是不同的绝对路径。
- `CARDBI_RAW_CONTRACT_VERSION` 必须是整数；当前契约版本为 `1`。
- `CARDBI_MAX_PACKAGE_BYTES` 必须是正整数。

MySQL 配置、Compose 启停、迁移和故障恢复流程见 [Round 1B 本地 MySQL 运维](docs/operations/round-1b-local-mysql.md)。应用容器使用未跟踪的 `.env.app`，模板为 [.env.app.example](.env.app.example)；生产秘密必须由获批秘密系统注入。部署、授权、导出和恢复见 [Round 6 手册](docs/operations/round-6-deployment-and-recovery.md)。离线摄取只消费已经通过 RAW Package Contract v1 校验的 UTF-8 数据包。

## 统一验证

在项目根目录运行：

```powershell
python -m pytest -v
python -m ruff format --check src tests
python -m ruff check src tests
python -m mypy src
```

2026-10-10 的命令与结果见[历史统一验收记录](docs/evidence/round-6-unified-acceptance.md)。
这些记录不能证明当前并行修改后的最终软件状态。本次文档切片只执行限定文档的敏感信息扫描与
diff 检查，不运行代码测试。Task9 集成及后续最终验收须另行记录合成 native CLI、历史 V1 重放、
V2、迁移与一次启动恢复证据。集成测试只允许连接 CardBI 专用 `cardbi_test`，不得访问真实
SmartBI 或其他项目实例；合成结果不证明当前安装 CLI 的真实字段或受管 readiness。

### 普通测试基线与临时迁移窗口

`cardbi_test` 的普通基线是仅有 `cardbi_test.*` 的 schema 权限（无 GRANT OPTION），
以及迁移所需的 `mysql.procs_priv` 六列只读权限；不得有全局 SET_ANY_DEFINER。
初始化不授予测试委派权限。先在无临时授权时检查普通账户身份与 definer 隔离；
不要在临时迁移窗口内运行或放宽这些否定授权断言。

Revision10 过程替换及授权恢复的集成测试需要另行批准的管理员临时窗口。
管理员仅对专用测试库执行
`GRANT EXECUTE, ALTER ROUTINE ON cardbi_test.* TO 'cardbi_test'@'%' WITH GRANT OPTION;`，
在 `try` 内执行获批的迁移测试，并在 `finally` 中无条件以管理员执行
`REVOKE GRANT OPTION ON cardbi_test.* FROM 'cardbi_test'@'%';`，随后用 SHOW GRANTS
确认全部委派权限已关闭。该账户已有 ALL PRIVILEGES；schema 级 GRANT OPTION
实际上可委派全部已有测试库权限，并非只可委派 EXECUTE/ALTER ROUTINE。
窗口需独占、限定时间和测试目标，失败也必须撤销；清理失败时停止测试并保持维护状态。
撤销后重新运行普通身份、无委派权限和隔离检查；窗口中的结果不能代替普通基线证据。
详见[测试依赖与窗口约束](docs/依赖说明.md#mysql-测试授权窗口)。

部署仍按 existing preflight → bootstrap → Alembic → final preflight/runtime grants
顺序执行。bootstrap 保留空库安装、过程正文和 grant journal 恢复所需的临时权限；
post 收敛到登记与三个维护过程 EXECUTE 的既有边界，关闭委派、journal DML 和迁移
metadata 权限。下一次升级重新进入批准的窗口。既有开发账户密码未获授权时不得执行
开发库收敛验证，应明确记录 skip；一次性空库验证仅证明空库路径。回滚恢复此前获批
脚本并保持维护停止状态，任何情况下不得以保留未授权权限作为回滚办法。

## 项目结构

```text
src/cardbi/
├── config/          # 环境配置与校验
├── connector/       # 与具体来源无关的数据提取接口
├── contracts/       # 跨模块值对象
├── ingestion/       # RAW 清单、路径和数据包校验
├── observability/   # 安全结构化事件
├── persistence/     # MySQL schema、映射、仓储、重试与恢复
├── warehouse/       # 固定输入、DWD/DWS/ADS
├── metrics/         # 版本化指标与金额桶定义
├── reporting/       # 快照构建、冻结、发布和读取
├── web/             # FastAPI、Jinja2 四页和 JSON API
├── exporting/       # 有界 HTML/CSV/PDF 导出队列与 Worker
└── security/        # 安全路径与证据边界

tests/
├── contract/        # RAW Package Contract 验收
├── fixtures/        # 合成 RAW 数据包
└── unit/            # 单元与平台专项测试
```

## 安全与数据边界

- SmartBI CLI 只能作为只读批量来源，生产采集不得依赖个人电脑或个人登录会话。
- 凭据只能来自进程环境或获批的密钥系统，不得写入仓库、RAW 清单、日志或异常信息。
- RAW 生产端必须最后写入 `COMPLETE`，之后停止修改数据包；存储 ACL 和所有权负责维持完成后的不可变性。
- 测试夹具中的掩码卡号为明确的合成值，不是生产数据。
- MySQL 基线是独立的 MySQL 8.4 / InnoDB / `utf8mb4`，位置由经验证的 DSN 注入，不假定与应用同机或位于容器。仅本地隔离验证使用 `127.0.0.1:3307`，不操作其他项目数据库。

## 相关文档

- [数据源稳定化与可信发布架构方案](docs/CardBI-数据源稳定化与可信发布架构方案.md)
- [Round 0 实施计划](docs/superpowers/plans/2026-09-21-round-0-source-stability.md)
- [ADR-0001：托管采集与 RAW 消费边界](docs/adr/0001-managed-extraction-and-raw-boundary.md)
- [RAW Package Contract v1](docs/contracts/raw-package-v1.md)
- [依赖说明](docs/依赖说明.md)
- [Round 1B 本地 MySQL 运维](docs/operations/round-1b-local-mysql.md)
- [Round 2 SmartBI 托管采集器运维](docs/operations/round-2-smartbi-collector.md)
- [可信快照运行边界](docs/operations/round-4-trusted-snapshots.md)
- [应用读取与导出契约 v1](docs/contracts/application-read-and-export-v1.md)
- [Round 6 内网部署、备份与恢复](docs/operations/round-6-deployment-and-recovery.md)
