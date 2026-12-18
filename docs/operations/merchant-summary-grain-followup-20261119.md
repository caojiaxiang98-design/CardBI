# 商户汇总隐藏粒度与重复组后续核查

2026-11-19。承接 merchant-summary-duplicate-review-20261119.md，只读既有 CSV 和准确视图 ID 的 SQL/字段元数据。本轮发现目标组可由已有逐笔交易确认是两个不同支付类型的真实订单，支持保留两份汇总贡献。不能 DISTINCT 删除其中一行，也不能据此放开全部来源和所有日期的重复门控。

本文先保留恢复前的只读诊断过程，已完成的限定接纳与真实 MySQL 恢复结果见末节。后续恢复使用已有文件，没有再次请求源端业务数据。

## 本轮新增的直接证据

目标汇总组为 2026-10-18、通道 1261、所属渠道 119570000001、商户 119540000330、HKD、MasterCard、成功、消费。两条汇总记录各 order_count=1、order_amount=250.00，数据记录号仍为 1,639 和 1,880。

从基期 coverage.json 定位到已保存的完整海外交易 CSV，来源为海外卡交易流水查询，基期 batch91，共 6,409 行。只在本地筛选相同商户、业务日期、通道、所属渠道、币种、卡组织、成功状态及 PAY 交易类型，没有新源请求。

| 核查项 | 结果 |
|---|---|
| 匹配逐笔行数 | 2 |
| 不同平台订单号数量 | 2 |
| 不同系统流水号数量 | 2 |
| 每笔金额 | 250.00 HKD |
| 合计 | 2 笔，500.00 HKD |
| 第一支付类型 | 10002526，WP-Card Payment Online |
| 第二支付类型 | 10002571，payment.sinoPay.mobile |

没有输出订单号、流水号或卡号值。这里的不同订单计数是在内存读取实际字段后计算，绝非仅用行号代替业务身份。

同一商户当日 HKD 成功消费的完整上下文还包括 Visa 3 笔、600.00 HKD。因此该商户对应汇总为 Visa 3 笔 600.00，加两条 MasterCard 各 1 笔 250.00，合计 5 笔、1,100.00 HKD，与已有逐笔完全相符。删除其中一条 MasterCard 汇总会变成 4 笔、850.00 HKD，与独立订单事实矛盾。

现有逐笔文件为 `raw/local-validation/console-runtime/evidence/scoped-overseas_card_transactions-8cb2faea4cd64f3cb6d31bcafe652049/2026-10-18_2026-10-18.csv`。商户汇总完整文件仍为 `scoped-merchant_summary-8469160bb04a44da978efb12fa724bb8/2026-10-18_2026-10-18.csv`，完整字段与摘要沿用前一审阅文档，没有重做全量字段目录扫描。

## 目标日 91 行与四通道已有明细的离线对账

只读取基期已保存的 1388、1261、1389、1377 的 10/18 完整文件，共 18,207 条逐笔。汇总仅取 trade_time=2026-10-18 且 in_period_flag=1 的 91 行，逐行贡献全部保留。按已展示业务粒度汇总得到 90 组。

对照键包括业务日期、支付通道 ID、所属渠道 ID、商户 ID、交易类型、卡组织、交易状态、币种，以及渠道名称、商户名称、支付通道名称和按现有 SQL 明确推导的 merchant_type。月份差、日期差和本期标记是该单日固定的派生值。逐笔 PAY 对照消费，REFUND 对照退货；PREAUTH 未被擅自映射为预授权完成。

下表金额为全部已对照交易类型/状态的金额，不等同于报表的消费成功金额。始终按币种比较，没有合并币种。

| 通道／币种 | 汇总显示粒度组数 | 明细可对照组数 | 笔数金额均匹配组 | 汇总笔数／明细笔数 | 汇总金额／明细金额 |
|---|---:|---:|---:|---:|---:|
| 1388／USD | 32 | 38 | 32 | 11,743／11,773 | 284,349.48／284,647.75 |
| 1261／HKD | 2 | 2 | 2 | 5／5 | 1,100.00／1,100.00 |
| 1261／USD | 46 | 53 | 46 | 6,388／6,403 | 864,509.23／868,995.76 |
| 1389／TRY | 6 | 6 | 6 | 9／9 | 8,227.22／8,227.22 |
| 1377／RUB | 4 | 4 | 4 | 16／16 | 32,861.00／32,861.00 |

90 个汇总键均在已有逐笔中找到相同键，且 order_count/order_amount 分别相等，没有任何汇总侧已有键的金额或笔数冲突。两条重复输出按多重集合相加后得到的 MasterCard 2 笔 500.00 正是其中一个匹配组。

全日来源范围仍有以下差异，不能宣称完全对平。

- 1388/USD 明细多出 6 个“初始”状态组，共 30 笔、298.27 USD，汇总侧没有对应组。
- 1261/USD 明细多出 7 个“初始”状态组，共 15 笔、4,486.53 USD，汇总侧没有对应组。
- 1261/HKD 明细另有 1 笔 PREAUTH，因不能认定为“预授权完成”而排除在已映射范围对账之外。其金额未参与上表 HKD 的 5 笔比较。

两来源全日原始笔数相差 46，分解为上述 45 笔初始和 1 笔 PREAUTH。已读取的汇总视图顶层 SQL 未直接说明这些初始状态为何不进入其底层汇总，ETL 过滤、统计时点或其他底表口径尚未核实，不猜原因。这些差异不能用来掩盖，也不能作为删除目标重复组的依据。

## 已有字段出口核查

| 已核对视图 | 准确 ID | 隐藏粒度或稳定标识出口 |
|---|---|---|
| 刷卡交易商户统计_hwsd | Iff808081019fb209b209418501a083f2e6472e33 | 当前 32 个输出字段不含 pay_type_id/name、原始 trade_method 或稳定汇总行 ID |
| 刷卡交易商户统计 | Iff808081018497f997f9503001849de14cba1096 | 同样遗漏 pay_type_id/name，trade_method 经过相同 decode，且缺支付通道输出，不能作为粒度更全的替代 |
| 刷卡交易商户统计-商户排名 | Iff808081018fdc47dc47ec8601923cb27c6a3b59 | 直接读 merchant 汇总表并做窗口排名，没有 FULL JOIN；仍缺支付类型、稳定汇总行 ID，交易类型经过相同 decode |
| 海外卡交易流水查询 | Iff80808101a17d377d371c6c01a1bf6c45e23c1e | 已输出支付类型 ID/名称、原始 o.trade_method、platform_order_id 和 mch_order_id，可对交易主事实离线分组与核验 |

海外交易视图的关键投影为下列已有定义，读取 SQL 文本不等于执行 SQL。

```sql
o.center_id          AS pay_type_id,
pt.pay_type_name     AS pay_type_name,
o.trade_method      AS trade_method,
o.platform_order_id AS platform_order_id,
o.mch_order_id      AS mch_order_id
```

其中 pay_type_name 的导出显示名是“通道产品类型”，pay_type_id 的显示名是“支付类型ID”，因此不能因为显示名不同就误认为缺字段。platform_order_id 和 mch_order_id 是逐笔身份，不能直接冒充汇总表的稳定行 ID。o.trade_type 的显示名是“交易场景”，不能替代 o.trade_method。

businessView export 的实际 help 只列视图、参数、格式和输出路径，没有追加投影或选择隐藏 SQL 列的开关。改用 XLSX/CSV 格式不能凭此取得未 SELECT 的列。前三个汇总相关视图中未找到可直接恢复该隐藏维度的现成输出；这是限定候选的结论，不代表穷尽全平台。

另按三张底表准确名称做了小范围目录定义检索，限定 businessView/table，每次 limit=20，返回空列表。已有准确 ID 的 SQL 明确引用这些表，因此目录检索空结果不能解释成“表不存在”或“没有其他资源”。本轮没有扩大到所有视图重新扫字段。

## FULL JOIN 血缘与乘增证据

hwsd 与普通商户统计视图都从以下三表组合。

- haiwai.dws_card_pay_merchant_statistic a
- haiwai.dws_card_pay_chargeback_statistic b
- haiwai.dws_card_pay_fake_statistic c

两个 FULL JOIN 的 ON 都匹配 pay_type_id/name，但输出不含它们。trade_method 先按底表原值关联，再在输出将消费和预授权完成都 decode 成消费。视图外层没有再次 GROUP BY/SUM 或 DISTINCT。商户排名视图只有 a 及窗口函数，其定义也未输出隐藏支付类型。

目标重复组的两行都具有 a.order_amount/order_count，而所有直接来自 b/c 的六个可见度量均为空。回溯期另一组完全重复也具有同样空值形态。这不能单独证明 b/c 没有匹配，因为未取得底表列的非空约束，但没有发现目标组因多条非空拒付/欺诈匹配而乘增的正面证据。

新增逐笔对照显示，同一个目标汇总投影下确实存在两种支付类型，各自有一个不同的真实订单。这给出了目标组投影重合的直接业务依据。仍未取得三张底表的主键、唯一约束、ETL 分组定义或完整关联键对应的行数，因此不能证明 FULL JOIN 在其他分组和日期全局唯一，也不能把该组结论外推到全部重复。

第二次 FULL JOIN 只与 a 匹配而未采用 coalesce(a,b) 的键，以及 JOIN 中使用名称字段和普通 NULL 等值比较，仍是需要后续核实的关联语义风险。本轮没有运行底表 SELECT、GROUP BY 或任何原生 SQL 来验证基数。

## 明确处理建议

本次目标组已经有“不同支付类型的两笔不同订单”证据，足以否定按完整行指纹删除其中一行，也支持在交易笔数和金额层面将两条源汇总贡献全部保留。两条相同投影无法从该 CSV 逐条分配到具体支付类型，因此不要给每条汇总凭空补一个支付类型 ID。

可供主代理评估的本次限定处理为保留原始 91 行及重复次数，把它们视为输出多重集合，在同一个已展示粒度上计算得到 90 组。目标组贡献为 2 笔、500.00 HKD，原始源文件总行数仍为 5,483，目标日原始行数仍为 91。质量记录应标明投影重合 1 行，并绑定此文件 SHA-256、来源 ID、目标日期、目标重复组行指纹及独立明细验收证据。不能把 90 当作源端行数，不能伪称已修复底层 JOIN。

若实现本次例外接纳，必须明确授权和版本化其限定范围，并验证存储及重复导入保持源行多重性。现有表没有 row_hash 唯一约束，Counter 比较能表示两次出现，但当前 duplicates 拒绝门控仍生效，本轮不修改。没有必要为这组另行重采，已有文件足以承载本次验收。

全部 90 组已经独立对上的是 order_count/order_amount。3DS 金额、拒付、欺诈、风险等度量没有完成独立逐笔同口径对账，不能据此认定这些辅助指标全已验收，更不能把主交易流水当成事件表的替代。初始状态及 PREAUTH 差异应明确显示来源覆盖和交易生命周期边界。

后续更通用的方案仍是找到完整源粒度出口，或在用户同意后让来源输出 pay_type_id/name、原始 trade_method 及稳定汇总标识。对其他未有独立证据的重复继续待核，不能全局取消 duplicates 门控。

## 可复现的离线诊断

新增独立脚本 `raw/comparison-baseline-20261016-22/merchant_grain_followup.py`。运行以下参数只读已有 CSV，不调用 CLI 或数据库，并且只打印分组计数、金额和不同身份的数量，不打印身份值。

```powershell
.\.venv\Scripts\python.exe -B raw/comparison-baseline-20261016-22/merchant_grain_followup.py --offline-only
```

默认模式仅按四个准确视图 ID 读取 SQL/字段元数据、检索三张表的目录元数据，再读已有 CSV。它不会调用 businessView query/export 或执行 SQL，没有重试循环。CLI 元数据已按用户授权通过 require_escalated 执行，本轮没有真实业务取数或源端修改。

本轮已实际运行离线对账，得到目标组 2 个不同平台订单、2 个不同流水、2 种支付类型、500.00 HKD，以及上述 90 个汇总组匹配、13 个初始状态差异组、1 笔未映射 PREAUTH。后续实现的回归重点应包括两条相同投影保留两份贡献、重复导入不增行、其他同指纹但未有证据的来源继续拒绝、NULL 保持未知、各币种独立及差异状态不被合并或隐藏。

以上为恢复前的只读诊断阶段记录，该阶段仅新增此文档及独立诊断脚本，没有重试失败采集。

## 限定恢复及真实 MySQL 验收结果

2026-11-19，用户授权后已实现限定入口，主线程完成真实 MySQL 导入与同文件复跑。此次使用上述已保存的原始 5,483 行 CSV，通过 `--summary-transaction-batch 91` 引用已有 committed 海外交易输入，恢复商户汇总 2026-10-18，生成 summary batch122。

限定规则为 `summary-payment-type-multiset-v1`，参数仅适用于 merchant_summary。默认仍拒绝完全相同 rawhash 的重复；显式给定支持批次时，校验准确来源、committed 状态、日期和配置机构。明细查询以指定 batch_id、目标日期及碰撞业务范围限定，不扫描全库。验证组内平台订单/流水身份互异，且有多个独立支付类型；每个支付类型对应的笔数、Decimal 金额贡献，必须与汇总多重集合逐项相等，只有全组合计相等不足以接纳。

验收证据为 [reconciliation.json](../../raw/source-gap-diagnosis-20261119/summary-recovery/reconciliation.json)。本次文档更新实际读取并核对了该文件中的两次导入结果及 [cleanup.json](../../raw/source-gap-diagnosis-20261119/summary-recovery/cleanup.json)，没有再次连接数据库或执行导入。

| 项目 | 首次恢复 | 同文件再次导入 |
|---|---:|---:|
| 原始完整 CSV 行数 | 5,483 | 5,483 |
| 目标日范围原始行数 | 91 | 91 |
| 支持交易批次 | 91 | 91 |
| 商户汇总批次 | 122 | 122 |
| 新增行数 | 91 | 0 |
| 已存在行数 | 0 | 91 |
| 最终库内行数 | 91 | 91 |
| projection_collision_rows | 1 | 1 |
| verified_collision_groups | 1 | 1 |
| enriched_rows | 0 | 0 |

独立对账记录 content_hash_groups=90、database_rows=91，确认相同投影的两份源行贡献均已保留，未删成 90 行。HKD 汇总为 5 笔、1,100.00 HKD。两次输入文件 SHA-256 均为 `62c27d130fc03ddfffb9625802c12b9a51eea92b5c60b33c5393bca3f25d86e9`，两次均 committed，使用相同 batch122，第二次 inserted_rows=0。Counter 多重性与幂等性通过真实 MySQL 验收。

质量输出同时保留 duplicates=1，并显式记录 verification_policy、transaction_batch_id=91、projection_collision_rows=1，以及 verified_measures=[order_count, order_amount]。这些字段说明重复已按限定证据接纳，不能把 duplicates 改成 0 来隐藏来源投影重合。

空值和数值零仍分别记录。两次质量结果均为 card_type 空值 1 行，three_ds_count 数值零 48 行，chargeback/fraud/risk 的对应计数与金额数值零各 91 行。辅助度量保持源值，本次只独立核验交易笔数与金额，3DS、拒付、欺诈、风险指标没有新增独立验收声明。前文列出的 45 笔初始状态及 1 笔 PREAUTH 来源范围差异仍保留。

主线程报告 37 项相关测试及 Ruff 检查通过。真实 MySQL 验收为本节引用的独立证据，未用合成测试替代。临时账号清理文件明确 temporary_account_removed=true。此次实际恢复未修改 SmartBI，collector 参数未增加；这是复用既有文件的限定导入入口，其他未佐证重复继续拒绝。
