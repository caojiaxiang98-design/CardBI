# 商户汇总 2026-10-18 重复行只读审阅

2026-11-19 完成。结论为业务粒度仍待确认，现有证据不足以安全删除相同输出行后入库。保留原失败状态，不重采、不入库。

## 范围与证据

来源为「刷卡交易商户统计_hwsd」，准确视图 ID 为 `Iff808081019fb209b209418501a083f2e6472e33`，类型为 `RAWSQL_BUSINESS_VIEW`。

本次只读基期 coverage.json、reconciliation.json、原始响应与现有 CSV，并读取现有采集映射、导入器和表结构定义。通过 cardbi-v220 对同一准确 ID 读取 catalog meta 和 businessView meta 的 SQL 定义。后者读取的是视图已有定义文本，没有执行该 SQL，没有 query/export、原生 SQL 或数据库访问。只新增本审阅文档。

完整 CSV 位于 `raw/local-validation/console-runtime/evidence/scoped-merchant_summary-8469160bb04a44da978efb12fa724bb8/2026-10-18_2026-10-18.csv`，SHA-256 为 `62c27d130fc03ddfffb9625802c12b9a51eea92b5c60b33c5393bca3f25d86e9`。基期元数据目录为 `raw/comparison-baseline-20261016-22`。表结构参照 `migrations/versions/20261118_11_source_facts.py`，导入契约参照 `ops/local-validation/import-scoped-source-facts.py`。

读取到的 SQL 是审阅时的当前视图定义。本轮没有取得底层三张汇总表的主键、唯一约束和生成 SQL，不能证明目标两行在底层的实际来源身份。

## 文件核查

| 核查项 | 结果 |
|---|---:|
| CSV 数据行数（不含表头） | 5,483 |
| 输出字段数 | 32 |
| 全部字段完全相等去重后的完整文件行数 | 5,481 |
| 完全重复组数／多出行数 | 2／2 |
| 目标日且 in_period_flag=1 的原始行数 | 91 |
| 目标日全部字段去重后的行数 | 90 |
| 目标日完全重复组数／多出行数 | 1／1 |

目标组位于第 1,639、1,880 个数据记录，表头不计入记录号。两条物理记录字节相等（去掉行结束符），CSV 解析后的全部 32 个字段也逐字段相等。比较覆盖未配置入库的字段，包含各 3DS 金额、拒付/欺诈补充度量和日期派生列，不只是现有映射字段相等。此文件共 5,484 个物理行，记录号不存在多行单元格歧义。

目标重复行按现有导入器相同算法计算的 row_hash 为 `d4c64e7ea8fa317a14b23fb6dd1e9423d96f35d7e8e91d9526939f2aa255e8e4`。另一组重复位于 2026-08-22，in_period_flag=0，第 2,088、2,741 个数据记录，位于源视图回溯范围，不属于本次目标日入库范围。

目标重复组可公开的汇总维度为业务日 2026-10-18、支付通道 1261、所属渠道 119570000001、币种 HKD、卡组织 MasterCard、成功交易。每行 order_count=1、order_amount=250.00；threeds/refuse/fake/risk 的已输出本侧数值度量为 0；order_amount_chb、order_count_chb、threeds_amount_chb、threeds_count_chb、order_amount_fk、order_count_fk 为空。没有逐笔订单或卡号作为可核查身份。

同一目标日按通道和币种汇总的删行影响如下。金额只在同币种内相加，表内金额包含该日汇总源输出的交易类型范围，不直接等同于报表消费成功金额。

| 通道／币种 | 原始输出行→去重行 | order_count 合计前→后 | order_amount 合计前→后 |
|---|---:|---:|---:|
| 1261／HKD | 3→2 | 5→4 | 1,100.00→850.00 |
| 1261／USD | 46→46 | 6,388→6,388 | 864,509.23→864,509.23 |
| 1388／USD | 32→32 | 11,743→11,743 | 284,349.48→284,349.48 |
| 1389／TRY | 6→6 | 9→9 | 8,227.22→8,227.22 |
| 1377／RUB | 4→4 | 16→16 | 32,861.00→32,861.00 |

## 视图粒度与 SQL 证据

视图从以下三张已汇总表读取，通过两个 FULL JOIN 组合。当前最外层 SELECT 没有 GROUP BY、DISTINCT、UNION 或二次 SUM。

```sql
FROM haiwai.dws_card_pay_merchant_statistic a
FULL JOIN haiwai.dws_card_pay_chargeback_statistic b
  ON a.trade_time = b.chargeback_time
 AND a.pay_center_id = b.pay_center_id
 AND a.pay_center_name = b.pay_center_name
 AND a.pay_type_id = b.pay_type_id
 AND a.pay_type_name = b.pay_type_name
 -- 还匹配渠道、商户、原始交易类型、卡组织、状态与币种
FULL JOIN haiwai.dws_card_pay_fake_statistic c
  ON a.trade_time = c.fake_report_time
 AND a.pay_center_id = c.pay_center_id
 AND a.pay_center_name = c.pay_center_name
 AND a.pay_type_id = c.pay_type_id
 AND a.pay_type_name = c.pay_type_name
 -- 继续匹配同一组维度
```

上述省略注释仅用于文档缩写，不是原定义的全部内容。实际两组 ON 同时匹配 channel_id/channel_name、merchant_id/merchant_name、trade_method、card_type、trade_state、local_currency。

确定存在两种投影损失。

1. `pay_type_id` 和 `pay_type_name` 参与两个 JOIN 的粒度匹配，但最终输出完全没有这两个字段。两个底层汇总行可以在支付类型不同、其他已输出维度及度量恰好相同时，成为相同的 CSV 行。当前文件无法检验目标两行的隐藏支付类型是否相同。
2. 最终 trade_method 是对 coalesce(a.trade_method,b.trade_method,c.trade_method) 做 decode 后的值，不是原始分组值。定义将两个原始交易类型映射成相同的展示类型，外层没有重新 GROUP BY/SUM。原始交易类型不同的两个分组，也可能在最终投影中变成相同行。

此外，第二次 FULL JOIN 只与 a 的字段匹配，没有使用第一次关联结果的 coalesce(a,b) 维度。第一次只存在于 b 的分组与同维度 c 分组，无法通过 a 的空键再次匹配，可能输出多条同展示维度的事件来源行。第一组 JOIN 中的维度如果含 NULL，SQL 等值关联也不会把两侧 NULL 匹配起来。这些是定义允许的粒度分裂风险，不能据此断言本次目标重复组就是 JOIN 放大造成。

现有视图读取三张汇总表，未提供其内部 GROUP BY 或唯一性约束。不能证明底层不存在多对多 JOIN 放大，也不能证明本次是导出分页重复。两行字节相等只证明输出相等，不证明它们是同一业务汇总记录被传输了两遍。

## 自然键候选核查

在已输出字段中，测试了以下候选组合。

```text
trade_time + channel_id + merchant_type + pay_center_id + merchant_id
+ trade_method + card_type + trade_state + local_currency + in_period_flag
```

目标日有 90 个候选键组合，91 行中仅一组重复，且该组全部输出内容相同。完整回溯文件有 5,361 个候选键组合，共多出 122 行；其中 120 个组合包含不相等的完整行。可见这组投影维度不能作为完整源的唯一业务键。merchant_type 与 in_period_flag 是派生维度，增加它们不能补回隐藏的支付类型或原始交易类型。

应优先核验的源粒度候选为日期、pay_center_id、pay_type_id、channel_id、merchant_id、原始 trade_method、card_type、trade_state、local_currency，以及独立的交易/拒付/欺诈来源侧身份。名称字段也被现有 JOIN 用作等值条件，因此名称版本和空值会影响关联结果。上述只是按 SQL 提取的候选，需要各底表真实唯一约束或聚合定义支持，尚不是已确认自然键。

## 现有代码契约与判定

导入器在遍历完整 CSV 时累计解析行数，按目标日和 in_period_flag=1 筛选，对筛选后的完整 raw 字典（全部 CSV 列）计算 SHA-256。遍历完成后先核对 parsed 与 source_total，再判断 duplicates。遇到相同 digest 会统计 duplicates，并以 `exact duplicate rows require source grain verification` 拒绝入库。它没有把重复等同于已证明的传输重复。

当前事实表使用 row_version_id 作为主键，保存 row_hash、source_row_number，未对商户汇总定义经验证的自然唯一键。既有批次一致性检查使用 Counter(row_hash) 比较多重集合，本身保留重复次数的语义。这里的 row_hash 是内容指纹，不能补偿未输出的源维度。

因此，当前不能安全地把目标日 91 行去成 90 行后直接入库。合法的两个不同支付类型分组可能各代表 1 笔 HKD 250.00 的业务，删掉一条会少计 1 笔和 250.00 HKD。当前阻止入库有明确的粒度风险依据。也不应简单把两个相同行认定为两个有效业务分组后强行放行，底表唯一性和 JOIN 基数仍未确认。

## 后续方案与测试建议

现有证据支持优先补充缺失粒度字段，不能支持现在直接采用全字段 DISTINCT。

1. 元数据层确认三张底表的唯一键和内部聚合定义。视图输出补上 pay_type_id/pay_type_name、原始 trade_method，必要时提供源侧标记和稳定汇总记录键。然后判断这两行是不同业务分组，还是同键同内容的重复传输。
2. 若确认是不同业务分组，按完整粒度保留。若选择汇总到当前展示粒度，需明确各来源度量的可加性、事件日期口径及 FULL JOIN 基数，按该粒度聚合可加度量，不能用 DISTINCT 丢掉一条有数值贡献的分组。
3. 只有证明是同一稳定源键的相同内容重复，才可制定有版本的去重规则，继续保留原 CSV、原始 91 行、重复 1 行及合格唯一 90 行的质量计数。完整导出仍核对 source_total=5,483 与 parsed=5,483，去重后的 90 不能替代源端总行数。
4. 回归用例应覆盖同键同内容、相同投影但 pay_type_id 不同、原始交易类型不同但 decode 后相同、同键不同度量、NULL JOIN 键以及 FULL JOIN 多对多放大。尤其验证不同隐藏维度不会被误删。
5. 保存本次 CSV 为只读回归输入后，核验全文件 5,483 行、目标日 91 行、重复组数据记录 1,639/1,880、其他日期重复不影响目标日。另验证相同投影且不同度量不会被按候选键直接覆盖。
6. 在正式确认去重规则后，测试入库事务、相同输入复跑不增行、行序改变不改变结果、冲突整体回滚，以及各币种 order_count/order_amount 与独立来源对账。需要先明确预期计数与金额，不能用删行后的数字自证正确。

以上均为建议。本次没有修改导入器、配置、schema 或数据库，没有重新采集失败日，也没有执行这些尚待规则确认的入库测试。
