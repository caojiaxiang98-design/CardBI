# Round 6 统一验收记录

日期：2026-10-10（Asia/Shanghai）

## 验收结论

Round 0–6 软件实现已完成，并在全部开发结束后统一验证。离线逻辑、契约、类型、格式、API、
页面、导出、PDF、隔离 MySQL 代表性集成场景、Python wheel、依赖锁、容器镜像和 Compose 配置
均已通过。本记录不等价于生产数据验收：正式 P0 采集请求数仍为 0，未读取真实 SmartBI 数据，
也未发布真实业务报告。

## 已通过项目

| 范围 | 结果 |
|---|---|
| Ruff format | 全部源码/测试文件格式一致 |
| Ruff lint | 无告警 |
| mypy strict | 106 个源码文件无类型错误 |
| 非集成 pytest | 2308 passed，13 skipped；636 个集成用例按标记隔离 |
| 集成 pytest | 636 个收集节点已通过确定性分段、失败即停和按失败文件恢复的方式全部覆盖并观察为通过；该证据不是一次单体全量命令 |
| 仓库级证据扫描 | 304 个受跟踪文件，零发现；配置占位符、源码字段引用与合成攻击样例采用结构化识别，不使用路径 allowlist |
| 本轮 Web/导出测试 | HMAC 身份、角色/机构范围、固定筛选、安全响应头、队列原子容量/短写/损坏隔离/恢复/过期、HTML/CSV/PDF 均通过 |
| 隔离 MySQL 精确验收 | 6 passed；目标硬限制为 `local/127.0.0.1:3307/cardbi_test/cardbi_test/TLS off` |
| PDF | 11 页 A4；窗口、维度、指标版本、币种、状态、模块降级原因/所需字段和冻结结论可见；合法长商户维度自动换行；中文字体、分页、页码目视正常；相同快照重复生成字节一致；无脚本、表单或加密 |
| 浏览器 | 经营总览、动态八章报告、交易与行为观察、数据与报告中心均返回 200；桌面和 390px 移动端无横向溢出或控制台错误 |
| 导出交互 | 页面可创建绑定固定快照的异步导出任务并查询 pending 状态 |
| Python 构建 | `cardbi-0.1.0-py3-none-any.whl` 构建成功 |
| 依赖锁 | `pylock.toml` 可由 pip dry-run 完整解析 |
| 容器 | `cardbi:verification` 构建成功；运行用户为非 root `cardbi` |
| Compose | 使用临时合成配置完成解析；配置文件随后删除 |

## 可复现命令与代码身份

验证基线为 `c66f975eabdc9a3db8a71ddc405b853535cd8ffb`，最终软件实现提交为
`eb6ce096045a5ec7d282ae063673968913d9e30a`（`fix: close repository evidence and integration gates`）。
运行时为 Python 3.14.7。
PDF 使用本机批准字体
`C:\Windows\Fonts\simhei.ttf`，SHA-256 为
`9B1959DB3B3ABEB7EFDAEC26EDF7DFE871A6039DE8D614AF7248575207BE629E`。

静态检查和离线回归（退出码均为 0）：

```powershell
.venv\Scripts\python.exe -m ruff format --check src tests
.venv\Scripts\python.exe -m ruff check src tests
.venv\Scripts\python.exe -m mypy src
.venv\Scripts\python.exe -m pytest -m "not integration" -q
```

隔离 MySQL 验收先从 `.env.example` 装载非密码默认值、从未跟踪 `.env` 注入密码，再显式固定
`CARDBI_MYSQL_PROFILE=local`、`HOST=127.0.0.1`、`PORT=3307`、`TLS=off`。实际 pytest
命令如下，退出码 0，结果 `6 passed in 66.06s`：

```powershell
.venv\Scripts\python.exe -m pytest `
  tests/integration/mysql/test_migrations.py::test_upgrade_creates_exact_schema_and_downgrade_removes_it `
  tests/integration/mysql/test_runtime_engine.py `
  tests/integration/warehouse/test_fixed_inputs.py::test_reader_emits_only_selects_and_uses_fixed_keyset_pages `
  tests/integration/smartbi/test_adapter_end_to_end.py::test_valid_export_crosses_every_real_boundary `
  tests/integration/p0/test_review_fixes.py::test_next_action_without_approval_stops_without_side_effects -q
```

该命令覆盖 1 个迁移场景、2 个参数化运行时连接场景、1 个固定输入读取场景、1 个伪 SmartBI
全边界场景和 1 个无审批安全停止场景。第一次装载仅项目 `.env` 时因缺少非敏感默认项在连接前
失败关闭；补充 `.env.example` 后才执行上述成功验收。

构建与依赖检查（退出码均为 0）：

```powershell
uv build --wheel --out-dir .tmp\round6-wheel
.venv\Scripts\python.exe -m pip install --dry-run -r pylock.toml
docker build -t cardbi:verification .
docker image inspect cardbi:verification --format "USER={{.Config.User}} ID={{.Id}}"
```

镜像 ID 为 `sha256:a199df2ca86fe0e3cda02a77b58d0f76e8a21e0d31d24796b5d89c14ffb9e338`，
运行用户为 `cardbi`。PDF 的确定性由
`tests/unit/exporting/test_queue_and_renderers.py::test_pdf_renders_with_approved_local_cjk_font`
覆盖；另将生成结果以 `pdfinfo` 和 Poppler PNG 渲染目视检查首页、指标页、冻结结论末页。
浏览器检查使用临时合成 FastAPI 服务和捆绑 Playwright，临时脚本、截图和服务目录已删除，
因此不把该次临时命令描述为可复现的仓库证据。

数据库验收还修复并验证了以下边界：只读提交检查显式回滚；输入提交只锁定可变 current 行，
不再要求对不可变 input/version 表具有 UPDATE 权限；迁移 08/09 就绪边界失败关闭；报告例程和
六个视图使用独立 report definer，P0 例程继续使用 P0 definer；初始化账户补齐 API-read 密码和
迁移所需 `CREATE VIEW`；预检通过 stdin 传输元数据，避免超长命令行；零行批次和检查点恢复
使用正确摘要。生产迁移 SQL 未因测试账户权限而降级。

仓库级证据扫描命令（退出码 0）：

```powershell
.venv\Scripts\python.exe -m cardbi.security.evidence_scan `
  --tracked --evidence-root docs/evidence
```

输出为 `files_scanned=304`、`findings={}`。扫描器继续对真实形态的凭据、DSN、个人路径、
来源命令、授权数据、来源数据行和完整 PAN 失败关闭；新增测试覆盖数字凭据、字面量间接引用、
重绑定、词法作用域、多行 JSON/YAML、YAML 块标量及空行/注释间隔。Python 源码中的配置字段
引用与明确的合成占位符不再被当作已提交秘密。

## 尚未通过或尚未执行的门禁

- 正式 SmartBI/P0：未执行。按一次性验证约束，不能由普通软件回归自动触发。
- 生产恢复演练、PITR 证据、容量基准和性能压测未执行；这些属于部署环境验收，不以离线测试
  或本地容器结果替代。
- 生产秘密、获批 CJK 字体、导出容量/保留值、反向代理身份密钥和 `cardbi_api_read` 生产授权
  仍由部署审批提供，不写入仓库。

## 数据边界

本次所有业务样本均为合成数据；浏览器进程使用内存合成快照；PDF 和截图均生成在系统临时目录，
验收后删除。数据库测试只操作 CardBI 专用 `cardbi_test`，未连接 3306 上的其他项目实例。
