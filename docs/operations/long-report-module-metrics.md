# 长图模块、总结与指标公式

本版保留八章，当前共65个模块，组件缺数据时仍展示表头和缺口。模块与公式绑定随报告快照保存，前端和PNG使用相同结果。新增WP商户汇总拒付／欺诈的本期基期表、逐日表和说明，使用`merchant_summary_events`公式，按通道、日期和原币种累加非空字段，并分别记录空值、零值与日期覆盖；不与独立事件相加或自动计算拒付率。最新补齐与验收见[source-completion-20261119.md](source-completion-20261119.md)。

## 环比与基础口径

- 本期默认2026-10-22至2026-10-29，含首尾8天；基期默认2026-10-16至2026-10-22，含首尾7天。用户可分别配置日期，允许参考图中的10月22日重叠。
- 日均笔数=本期消费笔数÷本期自然日数；笔数环比=(本期日均÷基期日均−1)×100%。日均成功金额按相同规则计算，始终分币种。
- 成功率=成功消费笔数÷同口径全部消费笔数×100%；成功率变化=本期成功率−基期成功率，单位为百分点。其他源状态保留独立项。
- 商户比较以机构、通道、商户号和币种为键；不能根据商户名称合并。卡组使用原始卡组织，MADA与产品等级等字典未核对时保留缺口。
- 两期覆盖完整且基期分母大于0才生成环比。未覆盖日期不算零；成功金额存在空值时不显示完整成功金额或金额环比。
- 金额档使用每笔源金额，边界为<10、[10,25)、[25,50)、[50,100)、≥100，分别按币种统计。

## 总结配置

拒付月份、拒付笔数和成功交易分母属于人工配置，比例由后端计算并保留三位小数。例如22÷136030×100%=0.016%。未确认原订单和通道归属前，不将全部来源拒付事件自动代入MPGS的拒付率。

用户指定的固定判定文案以人工说明保存，模板采用{{chargeback_month}}、{{chargeback_count}}、{{chargeback_success_count}}、{{chargeback_rate}}。其他总结可按模块ID修改固定文字，用该模块支持的变量引用后端计算值。人工配置与自动计算结果在快照中保留来源，前端安全输出纯文本。

## 模块清单与绑定

| 章节 | 模块ID | 模块 | 对应指标 |
|---|---|---|---|
| qr | qr-daily | 重点商户每日交易明细 | consumption_count, success_rate, volume_change |
| qr | qr-volume | 交易量分析 | consumption_count, daily_count, volume_change, merchant_comparison |
| qr | qr-success | 重点商户成功率说明 | success_rate, success_rate_change, hourly_success |
| qr | qr-merchants | 商户分布 | merchant_comparison |
| qr | qr-history | 重点商户历史对比 | consumption_count, success_rate, volume_change |
| qr | qr-status | 状态结构 | unpaid |
| qr | qr-unpaid | 未支付转化分析 | unpaid, unpaid_amount_share, unpaid_amount_bands |
| mpgs | mpgs-brands | 卡组细分（源卡组织） | card_brand, success_rate_change |
| mpgs | mpgs-merchants | 商户维度环比（日均笔数） | merchant_comparison |
| mpgs | mpgs-merchant-analysis | 商户结构变化说明 | consumption_count, daily_count, volume_change, merchant_comparison |
| mpgs | mpgs-wallet | 手机钱包 | wallet_success |
| mpgs | mpgs-wallet-card | 钱包 × 卡组交叉成功率 | wallet_card_rate |
| mpgs | mpgs-wallet-analysis | 钱包环比说明 | wallet_success, card_brand, success_rate_change |
| mpgs | mpgs-daily | 每日交易明细 | consumption_count, success_rate, success_amount |
| mpgs | mpgs-daily-analysis | 每日变化说明 | success_rate, success_rate_change |
| mpgs-quality | mpgs-failure-categories | 失败原因大类分布 | failure_categories, failure_share |
| mpgs-quality | mpgs-three-ds | 3DS 认证流失子类细分 | pending_analysis |
| mpgs-quality | mpgs-pending | PENDING 原因分析 | pending_analysis, amount_band_failure, failure_recovery |
| mpgs-quality | mpgs-amount-bands | 金额档失败率 | amount_band_failure |
| mpgs-quality | mpgs-anomaly | 小时异常与商户事件分析 | hourly_success |
| mpgs-quality | mpgs-bin | 交易卡号（BIN6）分析 | bin_share |
| mpgs-quality | mpgs-recovery | 失败挽回空间与拦截建议 | failure_recovery, high_frequency_failure, pending_analysis |
| mpgs-quality | mpgs-raw-responses | 原始失败响应 | failure_share |
| events | chargeback-details | 本期新增拒付商户明细 | chargeback_structure |
| events | chargeback-structure | 拒付结构 | chargeback_structure |
| events | chargeback-card-analysis | 拒付卡分析与处理建议 | chargeback_structure, cross_merchant_cards |
| events | chargeback-bin-analysis | 新增 BIN6 观察 | bin_share, chargeback_structure |
| events | chargeback-assessment | 拒付率判定 | chargeback_rate |
| events | chargeback-events | 独立拒付事件（已验收来源范围） | chargeback_structure |
| events | fraud-events | 独立欺诈事件（已验收来源范围） | chargeback_structure |
| wp | wp-merchants | 商户维度环比（日均笔数） | merchant_comparison |
| wp | wp-merchant-analysis | 商户变化说明 | consumption_count, daily_count, volume_change, merchant_comparison |
| wp | wp-average-amount | 笔均金额变化 | average_success_amount, daily_amount_change |
| wp | wp-daily | 每日交易明细 | consumption_count, success_rate, success_amount |
| wp | wp-daily-analysis | 每日变化说明 | success_rate, success_rate_change |
| wp | wp-three-ds | 3DS 维度 | three_ds_tag |
| wp | wp-three-ds-analysis | 3DS 结构说明 | three_ds_tag, success_rate_change |
| wp-quality | wp-merchant-risk | 重点商户成功率分析 | merchant_comparison, failure_share |
| wp-quality | wp-bin | 交易卡号（BIN6）分析 · 按笔数 Top 5 | bin_share |
| wp-quality | wp-high-failure-bin | 失败率偏高 BIN6（样本≥100笔） | bin_share, amount_band_failure |
| wp-quality | wp-bin-advice | 处理建议 | bin_share, failure_share |
| wp-quality | wp-failures | 失败原因分布（原始响应） | failure_share |
| wp-quality | wp-amount-bands | 金额档失败率 | amount_band_failure |
| wp-quality | wp-rdr | RDR 退款（Visa 自动争议解决） | rdr |
| wp-quality | wp-rdr-analysis | RDR 变化说明 | rdr, daily_amount_change |
| cards | cards-mpgs-summary | MPGS（巴林）· 同卡跨商户 | cross_merchant_cards, cross_merchant_share |
| cards | cards-mpgs-distribution | 卡号关联商户数分布 | cross_merchant_cards, cross_merchant_share |
| cards | cards-mpgs-top | 典型卡在各商户的交易分布（Top 5） | cross_merchant_cards, cross_merchant_share |
| cards | cards-mpgs-analysis | MPGS 跨商户说明 | cross_merchant_cards, cross_merchant_share |
| cards | cards-wp-summary | WP（香港）· 同卡跨商户 | cross_merchant_cards, cross_merchant_share |
| cards | cards-wp-top | 典型卡在各商户的交易分布（Top 5） | cross_merchant_cards, cross_merchant_share |
| cards | cards-wp-analysis | WP 跨商户说明 | cross_merchant_cards, cross_merchant_share |
| cards | cards-mpgs-share | MPGS 跨商户卡交易占比 | cross_merchant_cards, cross_merchant_share |
| cards | cards-share-analysis | 跨商户结构变化 | cross_merchant_cards, cross_merchant_share |
| trial | trial-brands | Sipay 土耳其卡 · 卡组细分 | card_brand, success_rate_change |
| trial | trial-daily | 每日交易明细 | consumption_count, success_rate, success_amount |
| trial | trial-volume | 放量验证 | consumption_count, daily_count, volume_change, merchant_comparison |
| trial | trial-mts | MTS 俄罗斯卡 | consumption_count, success_rate |
| trial | trial-merchants | 商户维度 | merchant_comparison |
| trial | trial-failures | 失败原因分布（原始响应） | failure_share |
| trial | trial-async | 异步状态不一致分析 | async_mismatch |
| trial | trial-merchant-analysis | 重点商户分析 | merchant_comparison, failure_share |

## 后端公式

| 指标ID | 公式 | 必要字段或约束 |
|---|---|---|
| consumption_count | COUNT(consumption rows) | trade_type, system_trace_no  |
| daily_count | consumption_count / inclusive_calendar_days | business_date, trade_type, system_trace_no  |
| volume_change | ((current_count/current_days)/(base_count/base_days)-1)*100 | business_date, trade_type, system_trace_no complete current and comparison coverage, base_count>0 |
| success_rate | successful_consumption_count / consumption_count * 100 | trade_status  |
| success_rate_change | current_success_rate - base_success_rate | business_date, trade_type, trade_status  |
| success_amount | SUM(trade_amount WHERE successful consumption) | trade_amount, currency all successful amounts known; currency separated |
| daily_amount_change | ((current_success_amount/current_days)/(base_success_amount/base_days)-1)*100 | business_date, trade_type, trade_status, trade_amount, currency  |
| average_success_amount | success_amount / success_count | trade_type, trade_status, trade_amount, currency success_count>0, all amounts known |
| merchant_comparison | group consumption by institution, channel, merchant_id, currency; compare daily_count and success_rate | merchant_id  |
| card_brand | group by raw card_type, currency; count, success, failure, success_rate, success_amount | card_type  |
| three_ds_tag | group verified order2 by three_ds_tag_raw and currency; successes/attempts*100 |  complete order2 coverage for comparison |
| amount_band_failure | failed_count_in_band / consumption_count_in_band * 100 | trade_amount, currency  |
| failure_share | failures_for_raw_response / all_failures_same_currency * 100 | payment_response_code  |
| failure_categories | mapped_category_failures / all_failures_same_currency *100 | institution_id, payment_channel_id, card_type, payment_response_code, reason_category approved versioned response-code dictionary; keep unmapped category visible |
| bin_share | consumption_for_BIN6 / known_BIN6_consumption_same_currency * 100 |  disclose order2 coverage and unknown BIN6 |
| hourly_success | successful_consumption_in_hour / consumption_in_hour * 100 | trade_hour date/hour cells with at least 100 consumption attempts; verified business timezone |
| wallet_success | SUM(success_count), SUM(success_amount) | wallet_type, success_count, success_amount, currency, business_date wallet sample scope; never divide sample by whole-channel attempts |
| wallet_card_rate | successes_in_wallet_card_group / attempts_in_same_wallet_card_group *100 | original_order_id, wallet_type, card_type, trade_status, currency verified wallet and card type on the same complete transaction population |
| chargeback_rate | configured_chargeback_count / configured_success_count * 100 | configured_chargeback_count, configured_success_count, configured_month  |
| chargeback_structure | verified events by BIN6/card_type/currency | original_order_id, chargeback_case_id, payment_channel_id, retrieval_reference_no, original_trade_time, bin6, card_type, currency, amount, merchant_id, wallet_type original order id, event id, channel mapping |
| pending_analysis | PENDING_count / failed_consumption * 100 | authentication_result, original_order_id, trade_status verified authentication outcome and order key |
| failure_recovery | failed card groups with later success / failed card groups | stable_card_token, original_order_id, trade_time, trade_status stable card token, chronological order and fixed observation cutoff |
| high_frequency_failure | failures from card tokens with >=10 same-day attempts / all_failures *100 | stable_card_token, original_order_id, trade_time, trade_status, merchant_id complete same-day card population and approved retry threshold |
| rdr | RDR_refunds / all_refunds * 100; compare counts and amounts | rdr_flag, refund_order_id, refund_amount, currency, business_date explicit RDR identifier, refund coverage |
| cross_merchant_cards | COUNT(DISTINCT stable_card_token WHERE distinct merchant_id>=2) | stable_card_token, merchant_id, business_date stable card token; no masked-PAN unique-card inference |
| cross_merchant_share | consumption of cross-merchant card tokens / all channel consumption *100 | stable_card_token, merchant_id, business_date, trade_type  |
| async_mismatch | COUNT(order_id WHERE local_final_status != mapped_upstream_final_status) | original_order_id, local_final_status, upstream_final_status same original order id and verified final-state map |
| unpaid | COUNT(consumption WHERE verified unpaid status) | source_status_code, trade_status, trade_amount, business_date 1371 source and verified unpaid-state mapping |
| unpaid_amount_share | SUM(unpaid_amount) / SUM(success_amount) *100 | trade_status, trade_amount, currency verified unpaid-state mapping and full currency scope |
| unpaid_amount_bands | SUM(unpaid_amount_in_band) / SUM(all_unpaid_amount) *100 | trade_status, trade_amount, currency same unpaid population and currency in each band |

## 真实页面验收

2026-11-19 使用真实 MySQL 的已验收批次创建报告，核对八章62个模块、每行表格列数、公式绑定及同ID快照回读一致性。配置10月、22笔和136030笔成功，后端输出0.016%，并以人工说明标记固定文案。桌面1440px、移动375px验证通过，PNG下载成功。

原图与实际页面已对照章节顺序、左右两栏、蓝白配色、指标卡与表格以及蓝/红说明框。缺字段模块采用明确空态，金额按币种显示，新增公式与变量详情可展开。

基期补采结果见comparison-baseline-20261016-22.md。主交易1261/1389/1377覆盖7/7，1388覆盖6/7且缺10/16，所以MPGS环比仍显示待补。订单2、商户汇总、钱包亦保留各自字段覆盖缺口。

样图成功金额与现有来源仍存在差异。本期USD消费的MPGS成功金额为1,961,177.30，香港WP为2,843,398.43；独立SELECT核对交易金额和商品金额合计相同。尚无证据解释样图金额差异。当前页面使用已验收库内值，保留后续逐笔对账入口。

临时报告服务使用只读事实权限，专供报告验收；实际运行仍使用项目的任务与入库专用连接。

本轮回归共18项后端测试、10项前端测试通过，类型及代码检查通过。真实数据联调与回归覆盖小时整数到模板文本的规范化、卡组百分点单位及3DS空标签完整性门控。
