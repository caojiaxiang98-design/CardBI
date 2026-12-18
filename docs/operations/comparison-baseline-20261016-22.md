# 2026-10-16 至 10-22 环比基期补采与覆盖查验

> 后续修复（2026-11-19）：以下原始运行结果保留为历史记录。商户汇总10/18已按逐笔佐证恢复为批次122，基期7/7天、749行。其余九个缺计数单元现也已补齐：1388基期7/7天、88,006行；香港1261订单2基期7/7天、40,129行；目标香港钱包商户7/7天、7行日结。详见 [完整恢复与验收](source-count-recovery-20261119.md)。

于 2026-11-19 完成。使用 cardbi-v220，统一入口 collect-source-facts.py，仅访问已配置 SmartBI 视图，按单日及配置支持的机构、通道、商户范围串行执行。数据写入 CardBI 专属 127.0.0.1:3307/cardbi_dev。

本轮 70 个日期/范围单元，新增完成 55 个（49 个非空、6 个目标范围无记录），复用已有 committed 输入 5 个，失败 10 个。新增入库 131,608 行。失败单元均未重试。没有启动任务后端或 Worker，开始时队列无未完成任务。

本任务仅完成补采与查库验收，未改生产代码、采集配置或 skill。1371 来源待核，未请求。

## 覆盖汇总

| 来源/范围 | 成功验证日期 | 非空日期 | 导出文件总行数合计 | 目标范围唯一行/查库行 | 缺口 |
|---|---:|---:|---:|---:|---|
| overseas_card_transactions 1388 | 6/7 | 6 | 73,603 | 73,603 / 73,603 | 2026-10-16 |
| overseas_card_transactions 1261 | 7/7 | 7 | 40,347 | 40,347 / 40,347 | 无 |
| overseas_card_transactions 1389 | 7/7 | 7 | 117 | 117 / 117 | 无 |
| overseas_card_transactions 1377 | 7/7 | 7 | 99 | 99 / 99 | 无 |
| card_orders 1261 | 6/7 | 6 | 34,436 | 34,436 / 34,436 | 2026-10-21 |
| merchant_summary | 6/7 | 6 | 33,714 | 658 / 658 | 2026-10-18 |
| chargeback_events | 7/7 | 7 | 11,426 | 392 / 392 | 无 |
| fraud_events | 7/7 | 1 | 3 | 3 / 3 | 无 |
| wallet_daily 177540000004 | 7/7 | 7 | 14 | 14 / 14 | 无 |
| wallet_daily 119560000328 | 0/7 | 0 | 未知（未获完整计数） | 0 / 0 | 2026-10-16, 2026-10-17, 2026-10-18, 2026-10-19, 2026-10-20, 2026-10-21, 2026-10-22 |

导出文件总行数只对非空已入库批次累计。主交易的完整源行数、CSV 解析行数、唯一流水号数、库内行数逐日相等。订单2先按机构导出再筛选通道，商户汇总/事件视图可能返回回溯范围，因而完整文件行数和目标日范围行数分别核对，不能把回溯文件行数当作目标日业务笔数。汇总表不同来源存在重叠，不应相加作为交易量。

## 主交易逐日对账

| 通道 | 日期 | 处理 | 批次 | 源端/文件行数 | 唯一流水/库行数 |
|---|---|---|---:|---:|---:|
| 1388 | 2026-10-16 | 失败 | — | 未知 | 0 / 0 |
| 1388 | 2026-10-17 | 成功 | 84 | 12475 | 12475 / 12475 |
| 1388 | 2026-10-18 | 成功 | 85 | 11773 | 11773 / 11773 |
| 1388 | 2026-10-19 | 成功 | 86 | 12287 | 12287 / 12287 |
| 1388 | 2026-10-20 | 成功 | 87 | 12742 | 12742 / 12742 |
| 1388 | 2026-10-21 | 成功 | 88 | 12013 | 12013 / 12013 |
| 1388 | 2026-10-22 | 复用 | 35 | 12313 | 12313 / 12313 |
| 1261 | 2026-10-16 | 成功 | 89 | 5623 | 5623 / 5623 |
| 1261 | 2026-10-17 | 成功 | 90 | 6697 | 6697 / 6697 |
| 1261 | 2026-10-18 | 成功 | 91 | 6409 | 6409 / 6409 |
| 1261 | 2026-10-19 | 成功 | 92 | 5075 | 5075 / 5075 |
| 1261 | 2026-10-20 | 成功 | 93 | 5180 | 5180 / 5180 |
| 1261 | 2026-10-21 | 成功 | 94 | 5756 | 5756 / 5756 |
| 1261 | 2026-10-22 | 复用 | 41 | 5607 | 5607 / 5607 |
| 1389 | 2026-10-16 | 成功 | 95 | 8 | 8 / 8 |
| 1389 | 2026-10-17 | 成功 | 84 | 10 | 10 / 10 |
| 1389 | 2026-10-18 | 成功 | 85 | 9 | 9 / 9 |
| 1389 | 2026-10-19 | 成功 | 86 | 20 | 20 / 20 |
| 1389 | 2026-10-20 | 成功 | 87 | 44 | 44 / 44 |
| 1389 | 2026-10-21 | 成功 | 88 | 10 | 10 / 10 |
| 1389 | 2026-10-22 | 复用 | 35 | 16 | 16 / 16 |
| 1377 | 2026-10-16 | 成功 | 95 | 27 | 27 / 27 |
| 1377 | 2026-10-17 | 成功 | 84 | 13 | 13 / 13 |
| 1377 | 2026-10-18 | 成功 | 85 | 16 | 16 / 16 |
| 1377 | 2026-10-19 | 成功 | 86 | 11 | 11 / 11 |
| 1377 | 2026-10-20 | 成功 | 87 | 9 | 9 / 9 |
| 1377 | 2026-10-21 | 成功 | 88 | 8 | 8 / 8 |
| 1377 | 2026-10-22 | 成功 | 35 | 15 | 15 / 15 |

## 失败原因

1. Westward 1388，10/16，在 count 阶段失败。原始 query 响应 `ok=true`，CLI 退出码 0，`rowCount=1`。data 只含 path、size、rowCount、columns、format，没有 totalRows 字段。现有入口要求非负整数 totalRows，因此报 `SmartBI did not return verifiable source row counts`。没有全量 export、没有入库。这是缺少全量计数证明，当前证据没有显示权限错误或超时。原始响应为 responses/0001.stdout.bin，对应元数据为 0001.json，返回的样本文件已复制为 0001.preview.csv。
2. 订单2 1261，10/21，同样返回 ok=true、rowCount=1 且缺 totalRows，停止于 count 阶段。原始响应为 responses/0089.stdout.bin。
3. 商户汇总 10/18，计数与导出完成，在目标日范围内检测到一行完全重复，入口返回 `1 exact duplicate rows require source grain verification`，停止于 import 阶段，零入库。保存完整 CSV，待查明来源粒度后处理。
4. 钱包 merchant_id=119560000328，10/16–22 七个单日查询均 ok=true、rowCount=1，但缺 totalRows，逐日停止于 count 阶段。对应 responses/0169 至 0175。不能据此视为七天零交易。

所有失败单元最终独立 SELECT 证实目标来源/范围/日期行数为 0。没有发生源请求超时，本次没有需要因未知超时状态跳过的后续来源。

## 零值、空值与无记录

overseas 四个通道无权威零行，成功日全部是非空 committed。因此无需补写 collection_job/collection_unit 的 overseas no_records 状态，也没有为补标记再次请求来源。
欺诈 10/16 源端返回 totalRows=0，属于权威无记录。10/18–22 各次源回溯文件有 3 行，但按目标事件日筛选后为 0，属于目标日范围无记录。10/17 复用原有 3 行 committed。两类分别记录。空字段不是零金额，失败不是无记录。

各个非空批次已经独立从库按字段统计 null_counts 和 zero_counts，完整计数位于 reconciliation.json。RAW 批次日志另保留导出解析时的字段质量计数；两者的字段命名随标准化前后可能不同。

| 来源/范围 | 有空值的字段及总数 | 数值零字段及总数 |
|---|---|---|
| overseas_card_transactions 1388 | acquirer_reference_no=9,741、amount_band_source=73,603、bin6=73,603、currency_raw=73,603、original_system_reference_no=73,594、payment_channel_id_raw=73,603、payment_response_code=1、payment_response_description=1、payment_type_name=73,603、retrieval_reference_no=9,697、risk_response_code=73,603、risk_response_description=73,603、third_party_order_no=1、three_ds_fee=73,603、three_ds_tag_raw=73,603 | surcharge_amount=73,603、tip_amount=73,603、vat_amount=73,603、withholding_tax_amount=73,603 |
| overseas_card_transactions 1261 | acquirer_reference_no=40,347、amount_band_source=40,347、bin6=40,347、currency_raw=40,347、original_system_reference_no=39,931、payment_channel_id_raw=40,347、payment_response_code=129、payment_response_description=104、payment_type_name=40,347、retrieval_reference_no=40,347、risk_response_code=40,347、risk_response_description=40,347、third_party_order_no=381、three_ds_fee=40,347、three_ds_tag_raw=40,347、vat_amount=277 | surcharge_amount=40,347、tip_amount=40,347、vat_amount=40,070、withholding_tax_amount=40,347 |
| overseas_card_transactions 1389 | acquirer_reference_no=117、amount_band_source=117、bin6=117、currency_raw=117、original_system_reference_no=117、payment_channel_id_raw=117、payment_type_name=117、retrieval_reference_no=117、risk_response_code=117、risk_response_description=117、third_party_order_no=13、three_ds_fee=117、three_ds_tag_raw=117 | surcharge_amount=117、tip_amount=117、vat_amount=117、withholding_tax_amount=117 |
| overseas_card_transactions 1377 | acquirer_reference_no=99、amount_band_source=99、bin6=99、card_type=13、card_type_raw=13、currency_raw=99、original_system_reference_no=99、payment_channel_id_raw=99、payment_response_code=23、payment_response_description=23、payment_type_name=99、retrieval_reference_no=23、risk_response_code=99、risk_response_description=99、three_ds_fee=99、three_ds_tag_raw=99 | surcharge_amount=99、tip_amount=99、vat_amount=99、withholding_tax_amount=99 |
| card_orders 1261 | acquirer_reference_no=34,436、channel_product_type=34,436、currency_raw=34,436、merchandise_amount=34,436、original_system_reference_no=34,436、payment_response_code=20、payment_response_description=34,436、retrieval_reference_no=34,436、reversal_flag_raw=34,436、risk_response_code=34,436、risk_response_description=34,436、source_status_code=34,436、surcharge_amount=34,436、third_party_order_no=235、tip_amount=34,436、trade_scenario=34,436、upstream_card_processor=34,436、vat_amount=34,436、withholding_tax_amount=34,436 | three_ds_fee=34,308 |
| merchant_summary  | card_type=8、chargeback_amount=3、chargeback_count=3、fraud_amount=3、fraud_count=3、institution_id=658、order_amount=3、order_count=3、risk_amount=3、risk_count=3、three_ds_count=3 | chargeback_amount=648、chargeback_count=648、fraud_amount=655、fraud_count=655、risk_amount=655、risk_count=655、three_ds_count=354 |
| chargeback_events  | reason=387、reason_code=263 | three_ds_fee=392 |
| fraud_events  | fraud_type=3、merchant_name=3、parent_merchant_id=2 | three_ds_fee=1 |
| wallet_daily 177540000004 | institution_id=14、payment_channel_id=14、wallet_type_secondary=14 | refund_amount=14、refund_count=14 |
| wallet_daily 119560000328 | 无/无可验收记录 | 无/无可验收记录 |

## 商户和 MCC 快照

已存在的 merchant 与 MCC 各 1 行，observed_date 均为 2026-11-18。它们是当前观察快照，不能证明 10/16–22 的历史商户/MCC 状态。仅查询现有覆盖，没有按历史日期补采。

## 权限、队列及清理

先使用既有本机 .env 中的管理凭证在内存建立只读核对连接。实际导入使用本次临时账号，仅授予 ingestion_batch 和八张相关事实/维表的 SELECT、INSERT、UPDATE，无 DDL/DELETE/管理权限，授权原文保存在脱敏 temporary-grants.json。
首次预检临时账号 Host=localhost 与 Docker 实际观察到的本机网桥地址不匹配，发生认证拒绝；当时尚未发起 CLI 查询或导入，账号已删除。随后仅创建本次网桥 Host 的临时账号继续采集，入库过程无权限错误。没有修改既有账号。最终 DROP USER，cleanup.json 验证 temporary_account_removed=true。
开始时 queue-at-start.json 为 []。没有创建采集队列任务，没有启动 Worker，也没有处理旧队列；55 个新增单元通过统一入口执行，5 个单元仅复用数据库输入。

## 环比使用边界

本次确认的基期为 2026-10-16 至 10-22（含首尾 7 天）。当前期 10-22 至 10-29 含首尾 8 天，10/22 同时属于两期。日均笔数/成功金额分别除以各期自然日数，日均环比=(本期值/8)/(基期值/7)-1。成功率变化使用两期成功率之差，单位百分点。金额始终按币种分开。
1388 缺 10/16，不能用现有六天数据伪装七天完整基期。订单2与商户汇总的局部字段覆盖各有一日缺口，应在相应指标中独立显示覆盖状态。拒付事件当前输出没有已验证的机构/支付通道/原订单关联键，只能认定日期范围来源完整，不等于 1388 逐笔拒付关联已完成。欺诈无记录已保留 RAW 验证证据，未伪造 ledger 非空批次。

## 机器可读证据

目录为 raw/comparison-baseline-20261016-22，包含 coverage.json（逐单元状态与导出质量）、reconciliation.json（独立 SELECT、逐字段质量和文件校验）、source-summary.json（覆盖汇总）、responses/（原始 CLI/import 输出及 query 返回文件副本）、preserved-query-files.json（样本副本校验摘要）、queue-at-start.json、temporary-grants.json、cleanup.json。
完整 export CSV 和原始 batches.jsonl 留在 raw/local-validation/console-runtime/evidence 下各 evidence_ref 目录。旧日志缺少 evidence_ref 属性时，查验器以该日志实际父目录建立引用，未修改历史日志。
