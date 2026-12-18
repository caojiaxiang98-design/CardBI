# Dashboard options 首页面批量读取（设计待 parent review）

2026-10-28。**只读设计；尚未实施。** 推荐 batch first pages，保留旧 query/options/More API、页面外观及安全边界。没有 SQL/source/config/native 执行，不依赖尚未接线的 B001/B002。

## 现状与选择

实际路径：`dashboard.js:141–156` 在 query 成功后 `Promise.all` 七次 `loadOptions`；`query.py.options` 每次单独 `Reader.hold`；`query_core.query_options` 每次调用 `prepare_query`，包含 dataset 深校验、scope/selection 校验。每轮是 query + 七次 options，共八次 hold。Reader 本身 entry/exit 的真实性、权限、时间检查不可省略。

| 方案 | 判断 |
|---|---|
| **单独 options-batch 首页面** | 推荐。query 不变，之后一次 batch；八次 hold 降为两次，options 内只一次 prepare；风险与接口变化较小。 |
| query + 全部 options bundle | 可再少一次 hold，但耦合大 view、全部 options 的失败/响应与接受时序；不作为第一步。 |
| 保留七次并行 | 兼容路径保留，但不解决重复加载、校验及瞬时并发资源消耗。 |

本轮不承诺一次 cell scan、固定 SQL 条数、3s/P95 或 RSS 达标；即使保留七个维度的集合投影，也不应重复七次深校验。

## 精确闭合契约

新增 `POST /api/v1/local-validation/dashboard/options-batch`。
请求必填且仅 `query`，可选且仅 `limit`；`query` 沿用旧 DTO，limit 默认50、实际整数1..100（不接受 bool）。禁止 dimensions、after、每维 limit、未知/重复键，沿用现有 body/嵌套/selection 限额。

响应恰为 `{batch, correlation_id}`。batch 恰含：

```text
version = "cardbi.dashboard-options-batch.v1"
snapshot_id, dataset_sha256, query_sha256
pages = {payment_channel_id, owning_channel_id, merchant, currency,
         card_type, payment_type_id, three_ds_tag}
```

pages 恰七键、无缺失/重复/额外维度；每个值保持旧 `_page` 的八字段：`version,snapshot_id,dataset_sha256,query_sha256,dimension,options,selected,next_cursor`，page.version 仍为 `cardbi.dashboard-options.v1`，dimension 与外层键相同。所有 page 身份三元组必须等于 batch，也等于本次已接受 query/view 的 pin。Python 建议独立 frozen `DashboardOptionsBatch`，内部七页按既有 DIMENSIONS 固定顺序，wire 才映射为上述 singular names。

每页 options≤limit、selected≤100；总计至多700 options +700 selected，保持当前 option/复合 merchant/label/cursor 长度约束。不提高 JS `copyBounded` 的100000 nodes、24层、2MiB string budget；超限整批拒绝，不截断。UI 固定 limit50；API 客户端若用其他 limit，后续单维 More 必须携带同一 limit。

## 一次 hold / 一次 options 输入准备

service 先执行现有 actor/query 授权与请求边界，再只进入 **一次**真实 `DatasetReads.hold(snapshot,actor)`。在 hold 内只调用 **一次 `prepare_query` 级别的完整 options 输入准备**，产生 request-local context；之后七页使用同一 context 的私有投影 helper，禁止循环调用现有 `query_options(dataset,query,...)` 导致七次 prepare。缓存本请求的 query SHA 用于七页和 cursor framing，不逐页重复计算它。

先把现有 `query_options` 拆成“完整 prepare + 私有 prepared-context 页面投影”，旧单维入口继续走原 prepare 与同一投影 helper；batch 调用 prepare 一次、投影七次。这里的一次是 **service/core options preparation**；不取消 JSON/DTO 边界检查、前置授权，尤其不把 Reader entry/exit 自身的完整验证伪报为一次。不得引入 public `validated=True`、caller hash 或可跨请求复用的可信 context/token 来绕过验证。

所有页完成、DTO 校验通过、hold 正常退出后才返回；exit revocation/expiry、任一维度/限额/serialization 错误均整批失败。不得分段输出、部分成功列表或改走七次请求。每页 cursor 沿用旧 HMAC/context：actor + snapshot + querySHA + internal dimension + limit + datasetSHA，保持旧 `digest~sealed_position` 格式；不是七个不同 query 或省略自身过滤后的 querySHA。

语义必须逐维等价于旧 `options(query,dim,None,actor,limit)`：仅省略自身过滤条件，保留所有其他条件；范围含 comparison 与机构；selection 先按 full scope 校验。已知选项的空交集合法，未知选项仍报错；空交集不意味着每维列表必空。selected 保留已选项，哪怕不在第一页/交叉筛选结果中；真实零 coverage 的选项可为空，不伪造选项/零。保留 merchant 的 institution+MID 复合键与 unknown merchant 不可选规则、旧排序/标签/边界与下一页行为。

## 兼容、安全及前端接受

用 **静态 server composition 能力**，不是运行时 endpoint 探测或按错误 fallback：新增显式 `dashboard_options_batch=False` 参数贯穿 app/router/pages；真实 compose_web 明确启用。服务容器的能力字段有 false 默认值；CLI 对旧 FakeServices/旧替身缺字段按 false 处理，不能新增必填方法或探测数据库/CLI。旧 direct app 构造默认保持原路由/行为；cap=false 时 UI 保留七次旧调用。cap=true 且失败时不自动降级重发七次。

页面单独输出闭合 `dashboard-read-capabilities` JSON：`{options_batch:boolean}`，由 `local-validation.js` 注入 bridge；旧页面/bridge 缺少时 false。**不要扩展现有 dashboard-actions-capabilities**：`dashboard-actions.js` 当前严格只接收 analysis_build/archives 两键。

batch 是 read service/READ aggregate 数据路径，不增加 CONTROL/WORKER/RAW 权限；HTTP 仍为 POST，保持 session/cookie、Origin/header/body、CSRF 和现有 `canWrite()` 内存凭据门控。该名字表示 POST 凭据，并非允许 SQL 写。刷新后的 readonly 状态仍可 GET status，但不能发 analysis/options POST；不影响其他既有只读 GET，不自动登录/取 token。不增加 collect/build/Runner 依赖或预算，source calls 必须0。

frontend：controller 新增 `optionsBatch` 与独立整批 validator/abort record；只绑定已接受 query 的 snapshot/selection/SHA 和本轮 sequence。query/reset/新 snapshot/新批次使旧响应失效；destroy/401 保持旧撤销行为。全七页身份/字段/selected 校验完成后一次 `onOptionsBatch` 接受，先准备七组 DOM/cursors 再统一提交，不逐页边验边 apply。失败保留旧 dropdown DOM，清除/禁用旧 query 的 More cursors；已成功接受的主 view 不因后续 batch 失败被回滚。原 `options()`/More 仍可单维追加，原 UI 布局/样式不变。

## 后续实施拆分与最小测试

**Backend 先行**：`dashboard/query.py`（batch DTO/service）、`query_core.py`（一次 prepare 的共用投影）、`request_models.py`、`api.py`；静态能力接线涉及 `runtime_web.py`、`cli.py`、`app.py`、`pages.py` 和 `web/templates/dashboard/index.html`。不改 DatasetReads/Reader/SQL/metrics/source。

最小 TDD：新增 batch unit/contract tests；逐维与原七页输出/cursor完全相等；0/1/50/100/101 与 bool limit、复合 merchant/Unicode/selected 不在第一页、同过滤/own-filter omission/有效空交集/真实零、missing/extra/duplicate page。Spy 证明1 hold、1 prepare/核心深校验，且 unauthorized 在 hold 前拒绝；任一页/hold-exit 失败无结果，source0。ASGI 覆盖闭合 JSON、401/CSRF/Origin/scope/429、READ-only服务不越权、cap=false旧 FakeServices 不调用新方法。保留现有 `test_query.py/test_query_service.py`、`test_local_dashboard_api.py` 回归。

**Frontend 后行**：`web/static/dashboard-controller.js`、`dashboard.js`、`local-validation.js`；仅接 batch，不改 renderer。扩展 `test_dashboard_controller.py/test_dashboard_javascript.py` 及 pages/runtime compatibility tests：enabled 一次 query+一次 batch、无七次首屏请求；More 旧接口/cursor；七页原子校验、不完整/混合SHA拒绝；乱序/abort/reset/新query/401/destroy 无陈旧写入；batch失败不 fallback，旧 cap=false 路径与 readonly 门控不变。新增成本只做离线假 transport/held-data tests；性能证据另测，不推定达标。

本 memo 可供 parent review；**本轮仅提交设计，后端、前端、测试均未改；parent review 后再实施。**
