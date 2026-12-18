# SmartBI CLI 数据源清单

核对日期 2026-11-11，账号别名 cardbi-v220。范围为当前账号可通过 CLI 列举的公开及个人数据集、分析报表、主题和数据源目录。
业务视图字段取自 CLI 元数据。SQL 中引用的表是血缘线索，实际取数权限需按对应资源核对。

遍历目录 92 个，业务视图 122 个，其他资源 76 个，数据源 15 个，已选表记录 0 条，SQL 引用关系 160 项。

## 业务视图

| 名称 | 资源 ID | 目录 | 类型 | 数据源 | 参数 | 输出字段 | 元数据 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| BDO-Instapay新增商户自动邮件数据查询 | Iff80808101852ae82ae83cff0185867a328455b7 | PUBLIC_DATASET / hfwlt / bigDataCenter / 2023011302 | RAWSQL_BUSINESS_VIEW | DS.jingwai |  | 渠道名称, 商户编号, 商户名称, 通道名称, 创建时间 | 已读 |
| BDO-Instapay新增商户自动邮件数据查询 | Iff8080810187026002607de501879d35c8155600 | PUBLIC_DATASET / hfwlt / bigDataCenter / 2023011302 / 私有云 | RAWSQL_BUSINESS_VIEW | DS.BDO |  | 渠道名称, 商户编号, 商户名称, 通道名称, 创建时间 | 已读 |
| BEA东亚银行-账单汇总数据 | Iff808081018fdc47dc47ec860193b37f6f326de8 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 运营对账用 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 开始日期, 结束日期 | date_value, pay_center_id, pay_center_name, mch_fee_type, benefit_rate, mch_curr_pay_net_fee, success_count, refund_count, pay_net_count, benefit_fee | 已读 |
| BEA东亚银行-账单累计汇总 | Iff808081018fdc47dc47ec860193b37fde5d6e1f | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 运营对账用 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 结束日期 | mch_fee_type, pay_net_fee_sum, pay_net_count_sum, benefit_fee_sum | 已读 |
| ads_wait_result_trip_order | Iff8080810196434843481cd3019860825a6750c9 | PUBLIC_DATASET / hfwlt / bigDataCenter / 城巴 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | end_date_yesterday | 交易月份, 总订单数, wechat订单数量, upi_qr订单数量, alipay订单数量, tng订单数量, visa订单数量, mastercard订单数量, upi订单数量, 待结果订单数量, wechat待结果订单数量, upi_qr待结果订单数量, alipay待结果订单数量, tng待结果订单数量, visa待结果订单数量, mastercard待结果订单数量, upi待结果订单数量, 总待结果率, wechat待结果率, upi_qr待结果率, alipay待结果率, tng待结果率, visa待结果率, mastercard待结果率, upi待结果率 | 已读 |
| ads_wait_result_trip_order_d | Iff80808101987ed37ed3effc019887a4818c41f7 | PUBLIC_DATASET / hfwlt / bigDataCenter / 城巴 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | end_date_yesterday | 交易日期, 总订单数, wechat订单数量, upi_qr订单数量, alipay订单数量, tng订单数量, visa订单数量, mastercard订单数量, upi订单数量, 待结果订单数量, wechat待结果订单数量, upi_qr待结果订单数量, alipay待结果订单数量, tng待结果订单数量, visa待结果订单数量, mastercard待结果订单数量, upi待结果订单数量, 总待结果率, wechat待结果率, upi_qr待结果率, alipay待结果率, tng待结果率, visa待结果率, mastercard待结果率, upi待结果率 | 已读 |
| bdo交易净额 | Iff80808101720d210d214c1201723b2ab1e1071c | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外数据监控检查 | TEXT_BUSINESS_VIEW | DS.BDO | 开始日期, 结束日期 | 受理机构编号, 受理机构名称, 交易成功笔数, 结算币种, 结算币种交易净额 | 已读 |
| dws_hw_trade_amount_statistic_202301 | Iff80808101852ae82ae83cff0185a6a638162112 | PUBLIC_DATASET / hfwlt / bigDataCenter / 2023011302 | RAWSQL_BUSINESS_VIEW | DS.payment |  | trade_time, accept_org_id, accept_org_name, wallet_type, merchant_type, mch_curr_pay_net_count, mch_curr_pay_net_fee, date_diff, cross_border, mch_curr_pay_net_count_1, mch_curr_pay_net_fee_1, mch_curr_pay_net_count_2, mch_curr_pay_net_fee_2 | 已读 |
| todelete_出入金日报-日分商户交易查询 | Iff8080810198acb5acb5f2ff01992885652d059d | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 日报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_type, trade_date_1, trade_date, channel_name, success_amount | 已读 |
| 中银卡司-账单汇总数据 | Iff8080810187026002607de5018bcd79ea750248 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 运营对账用 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 开始日期, 结束日期 | date_value, pay_accept_name, pay_center_name, bill_type, mch_fee_type, mch_curr_pay_net_fee, mch_curr_pay_net_fee1, pay_net_count, benefit_fee, benefit_fee1 | 已读 |
| 中银卡司交易净额 | Iff80808101720d210d214c1201723b251c690193 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外数据监控检查 | TEXT_BUSINESS_VIEW | DS.BOC | 开始日期, 结束日期 | 受理机构编号, 受理机构名称, 交易成功笔数, 结算币种, 结算币种交易净额 | 已读 |
| 出入金-报表统计前置任务判断 | Iff8080810195144b144b5df9019622db8e365d7c | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 | TEXT_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | exe_name, exe_name_desc, exe_start_date, exe_end_date, create_time | 已读 |
| 出入金双周报-交易汇总查询 | Iff8080810195144b144b5df90195d63d1f996f0d | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 周月报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | bank_name, trade_type, success_count, success_amount, wft_benefit, success_count_avg, success_amount_avg, wft_benefit_avg, success_count_qoq, success_amount_qoq, wft_benefit_qoq, success_count_rate, success_count_rate_qoq | 已读 |
| 出入金双周报-商户交易查询 | Iff8080810195144b144b5df90195d63fc79e6f28 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 周月报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | bank_name, trade_type, channel_name_lv2, success_count, success_amount, success_count_30k, success_amount_30k, wft_benefit, success_count_1, success_amount_1, wft_benefit_1, rk_count, success_count_qoq, success_amount_qoq, avg_qoq_up, avg_qoq_low, qoq_label | 已读 |
| 出入金双周报-商户汇总查询 | Iff8080810195144b144b5df90195d640e9136f58 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 周月报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | bank_name, channel_name_lv1, success_mch, success_sub_mch, month_sub_mch, month_mch, active_mch | 已读 |
| 出入金周报-交易汇总查询 | Iff8080810195144b144b5df90195d62f2c906d68 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 周月报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | bank_name, trade_type, success_count, success_amount, wft_benefit, success_count_avg, success_amount_avg, wft_benefit_avg, success_count_qoq, success_amount_qoq, wft_benefit_qoq, success_count_rate, success_count_rate_qoq | 已读 |
| 出入金周报-商户交易查询 | Iff8080810195144b144b5df90195d63659fd6ec1 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 周月报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | bank_name, trade_type, channel_name_lv2, success_count, success_amount, success_count_30k, success_amount_30k, wft_benefit, success_count_1, success_amount_1, wft_benefit_1, rk_count, success_count_qoq, success_amount_qoq, avg_qoq_up, avg_qoq_low, qoq_label | 已读 |
| 出入金周报-商户交易走势图 | Iff8080810195144b144b5df90195d695948277ed | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 周月报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | bank_name, trade_date, week_num, week_mark, success_count_repay, success_amount_repay, success_count_pay, success_amount_pay | 已读 |
| 出入金周报-商户汇总查询 | Iff8080810195144b144b5df90195d638675f6edd | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 周月报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | bank_name, channel_name_lv1, success_mch, success_sub_mch, month_sub_mch, month_mch, active_mch | 已读 |
| 出入金日报-日分商户交易查询 | Iff8080810195144b144b5df90195b2a991e65d93 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 日报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_type, trade_date_1, trade_date, success_amount, success_amount_starpay, success_amount_aipay, success_amount_hitok, success_amount_panny, success_amount_shunfa, success_amount_qr, success_amount_test | 已读 |
| 出入金日报-日分商户交易查询_放款 | Iff8080810198acb5acb5f2ff019936d4f80d0a9b | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 日报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_type, trade_date_1, trade_date, channel_name, success_amount | 已读 |
| 出入金日报-日分商户交易查询_还款 | Iff8080810198acb5acb5f2ff019936d4a34c0a81 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 日报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_type, trade_date_1, trade_date, channel_name, success_amount | 已读 |
| 出入金日报-日度交易查询 | Iff8080810195144b144b5df90195b19fa1c449ef | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 日报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_type, trade_date, channel_name, success_count, success_amount, wft_benefit | 已读 |
| 出入金日报-月分商户交易查询_放款 | Iff8080810198acb5acb5f2ff0199376997151691 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 日报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_type, trade_month, channel_name, success_amount | 已读 |
| 出入金日报-月分商户交易查询_还款 | Iff8080810198acb5acb5f2ff0199378144461705 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 日报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_type, trade_month, channel_name, success_amount | 已读 |
| 出入金日报-月度交易查询 | Iff8080810195144b144b5df90195b19ea5c149d9 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 日报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_type, trade_month, channel_name, success_count, success_amount, wft_benefit | 已读 |
| 出入金日报-月度分商户交易查询 | Iff8080810195144b144b5df90195b25ce2f5570a | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 日报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_type, trade_month, success_amount, success_amount_starpay, success_amount_aipay, success_amount_hitok, success_amount_panny, success_amount_shunfa, success_amount_qr, success_amount_test | 已读 |
| 出入金日报交易成功率查询 | Iff8080810195144b144b5df90195b2f2a5fe6cfb | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 日报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date_1, trade_date, count_success_rate_repay, count_success_rate_pay | 已读 |
| 出入金日报交易查询 | Iff8080810195144b144b5df90195b1872ead4623 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 日报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_type, trade_month, channel_name, success_count, success_amount, wft_benefit | 已读 |
| 出入金日报汇总查询 | Iff8080810195144b144b5df90195b181591045af | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 日报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | success_mch, success_sub_mch, examine_mch, active_mch, repay_amount_y, repay_count_y, re_wft_benefit_y, repay_amount_m, repay_count_m, re_wft_benefit_m, pay_amount_y, pay_count_y, pay_amount_m, pay_count_m | 已读 |
| 出入金月报-交易汇总查询 | Iff8080810195144b144b5df90195cc66c6630a10 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 周月报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | bank_name, trade_type, success_count, success_amount, wft_benefit, success_count_avg, success_amount_avg, wft_benefit_avg, success_count_qoq, success_amount_qoq, wft_benefit_qoq, success_count_rate, success_count_rate_qoq | 已读 |
| 出入金月报-商户交易查询 | Iff8080810195144b144b5df90195d106ead732ba | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 周月报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | bank_name, trade_type, channel_name_lv2, success_count, success_amount, success_count_30k, success_amount_30k, wft_benefit, success_count_1, success_amount_1, wft_benefit_1, rk_count, success_count_qoq, success_amount_qoq, avg_qoq_up, avg_qoq_low, qoq_label | 已读 |
| 出入金月报-商户汇总查询 | Iff8080810195144b144b5df90195cc6decea0b25 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 周月报 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | bank_name, channel_name_lv1, success_mch, success_sub_mch, month_sub_mch, month_mch, active_mch | 已读 |
| 刷卡交易商户统计 | Iff808081018497f997f9503001849de14cba1096 | PUBLIC_DATASET / hfwlt / bigDataCenter / 海外刷卡交易 | RAWSQL_BUSINESS_VIEW | DS.payment | card_trade_time_e, card_trade_time_s | 月份差, 日期差, trade_time, channel_id, merchant_type, channel_name, merchant_id, merchant_name, trade_method, card_type, trade_state, local_currency, order_amount, order_count, threeds_amount, threeds_order_amount, threeds_count, refuse_amount, refuse_count, fake_amount, fake_count, risk_amount, risk_count, order_amount_chb, order_count_chb, threeds_amount_chb, threeds_count_chb, order_amount_fk, order_count_fk, in_period_flag | 已读 |
| 刷卡交易商户统计-商户排名 | Iff808081018fdc47dc47ec8601923cb27c6a3b59 | PUBLIC_DATASET / hfwlt / bigDataCenter / 海外刷卡交易 | RAWSQL_BUSINESS_VIEW | DS.payment | card_trade_time_e, card_trade_time_s | 月份差, 日期差, trade_time, channel_id, channel_name, merchant_id, merchant_name, trade_method, card_type, trade_state, local_currency, order_amount, order_count, threeds_amount, threeds_order_amount, threeds_count, total_order_amount_day, total_order_amount_week, merchant_rank_day, merchant_rank_week | 已读 |
| 刷卡交易商户统计_hwsd | Iff808081019fb209b209418501a083f2e6472e33 | PUBLIC_DATASET / hfwlt / bigDataCenter / 海外刷卡交易 | RAWSQL_BUSINESS_VIEW | DS.payment | card_trade_time_e, card_trade_time_s | 月份差, 日期差, trade_time, channel_id, merchant_type, channel_name, pay_center_id, pay_center_name, merchant_id, merchant_name, trade_method, card_type, trade_state, local_currency, order_amount, order_count, threeds_amount, threeds_order_amount, threeds_count, refuse_amount, refuse_count, fake_amount, fake_count, risk_amount, risk_count, order_amount_chb, order_count_chb, threeds_amount_chb, threeds_count_chb, order_amount_fk, order_count_fk, in_period_flag | 已读 |
| 刷卡交易报表统计前置任务判断 | Iff808081018fdc47dc47ec860192420b1b440636 | PUBLIC_DATASET / hfwlt / bigDataCenter / 海外刷卡交易 | TEXT_BUSINESS_VIEW | DS.payment_hw | card_trade_time_e | exe_name, exe_name_desc, exe_start_date, exe_end_date, create_time | 已读 |
| 刷卡交易订单 | Iff8080810182d4c6d4c68a3101836469390929af | PUBLIC_DATASET / hfwlt / bigDataCenter / 海外刷卡交易 | RAWSQL_BUSINESS_VIEW | DS.payment | card_trade_time_e, card_trade_time_s | 日期差, 月份差, 交易时间, 系统流水号, 系统参考号, 所属渠道id, 所属渠道, 商户号, 商户名称, 卡号前六位, 卡号, 交易类型, 卡类型, 金额区间, 交易金额, 3DS费用, 交易状态, 商户币种, 3DS交易标签, 支付通道响应码, 响应信息描述, 风控响应码, 风控响应描述信息 | 已读 |
| 刷卡交易订单2 | Iff80808101836a1f6a1fe2e5018383a6702c4dc0 | PUBLIC_DATASET / hfwlt / bigDataCenter / 海外刷卡交易 | RAWSQL_BUSINESS_VIEW | DS.payment | card_trade_time_s, card_trade_time_e, 刷卡机构编号 | 交易时间, 系统流水号, 系统参考号, 第三方订单号, 机构编号, 机构名称, 支付通道id, 支付通道名称, 支付类型id, 支付类型名称, 所属渠道id, 所属渠道, 商户号, 商户名称, 交易类型, 卡类型, 商户币种, 交易金额, 交易状态, 授权码, 卡号前六位, 卡号, 金额区间, 3DS费用, 3DS交易标签, 支付通道响应码, 响应信息描述, 风控响应码, 风控响应描述信息 | 已读 |
| 刷卡失败交易新增原因统计 | Iff8080810196434843481cd30197c50541ab6742 | PUBLIC_DATASET / hfwlt / bigDataCenter / 海外刷卡交易 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | start_date_yesterday, end_date_yesterday, nday | merchant_name, merchant_id, biz_date, new_trade_msg, platform_order_id | 已读 |
| 刷卡拒付交易订单 | Iff8080810182d4c6d4c68a31018364d4606c50ec | PUBLIC_DATASET / hfwlt / bigDataCenter / 海外刷卡交易 | RAWSQL_BUSINESS_VIEW | DS.payment | card_trade_time_e, card_trade_time_s | 日期差, 月份差, 拒付时间, 交易时间, 渠道编号, 所属渠道, 商户号, 所属商户, 卡类型, 卡号前六位, 卡号, 拒付原因编码, 拒付原因, 是否欺诈行为, 商户币种, 拒付交易金额, 拒付处理状态, 3DS交易标签, 3DS费用 | 已读 |
| 刷卡欺诈交易订单 | Iff80808101836a1f6a1fe2e50183e9e088146cc4 | PUBLIC_DATASET / hfwlt / bigDataCenter / 海外刷卡交易 | RAWSQL_BUSINESS_VIEW | DS.payment | card_trade_time_e, card_trade_time_s | 日期差, 月份差, 欺诈文件时间, 交易时间, 商户号, 商户名称, 卡号前六位, 卡号, 卡类型, 交易类型, 交易状态, 欺诈交易金额, 商户币种, 3DS交易标签, 3DS费用, 渠道编号, 父商户号, 受理机构编码, 欺诈编码, 欺诈类型 | 已读 |
| 前置判断条件-海外ods同步 | Iff8080810196434843481cd3019808876e8e76e2 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 其他 | RAWSQL_BUSINESS_VIEW | DS.payment_hw |  | id, application, project, job_code, job_name, status, exe_date, exe_begin_time, exe_end_time, create_time, update_time, create_user, update_user, remarks | 已读 |
| 国内公有云境外交易净额 | Iff80808101720d210d214c1201723b3eb82f23a8 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外数据监控检查 | TEXT_BUSINESS_VIEW | DS.hw_TJZF | 开始日期, 结束日期 | 受理机构编号, 受理机构名称, 交易成功笔数, 结算币种, 结算币种交易净额 | 已读 |
| 国际汇款交易统计_数据集 | Iff808081019fb209b209418501a07b1fe62b64fc | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 国际汇款业务 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 结束日期 | trade_date, trade_type, trade_type_name, total_cnt, total_amt_usd, succ_cnt, succ_amt_usd, fail_cnt, fail_amt_usd, pending_cnt, day_diff, week_diff | 已读 |
| 境外私有云1交易净额 | Iff80808101720d210d214c1201723afe5df864ee | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外数据监控检查 | TEXT_BUSINESS_VIEW | DS.hwcloud_new | 开始日期, 结束日期 | 受理机构编号, 受理机构名称, 交易成功笔数, 结算币种, 结算币种交易净额 | 已读 |
| 境外私有云2交易净额 | Iff80808101720d210d214c1201723b2327457f1c | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外数据监控检查 | TEXT_BUSINESS_VIEW | DS.hwcloud_2 | 开始日期, 结束日期 | 受理机构编号, 受理机构名称, 交易成功笔数, 结算币种, 结算币种交易净额 | 已读 |
| 境外跨境通交易净额 | Iff80808101720d210d214c1201723b388b411d65 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外数据监控检查 | TEXT_BUSINESS_VIEW | DS.jingwai | 开始日期, 结束日期 | 受理机构编号, 受理机构名称, 交易成功笔数, 结算币种, 结算币种交易净额 | 已读 |
| 恒生交易净额 | Iff80808101720d210d214c1201723b2819240421 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外数据监控检查 | TEXT_BUSINESS_VIEW | DS.hengseng | 开始日期, 结束日期 | 受理机构编号, 受理机构名称, 交易成功笔数, 结算币种, 结算币种交易净额 | 已读 |
| 恒生银行-账单汇总数据 | Iff8080810187026002607de5018bd1c24d8e30f4 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 运营对账用 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 开始日期, 结束日期 | date_value, merchant_mame, benefit_rate, mch_type, bill_type, during_date, mch_fee_type, mch_curr_pay_net_fee, success_count, refund_count, pay_net_count, benefit_fee | 已读 |
| 报表1-放款商户明细-Payout | Iff8080810196434843481cd30196cdb6d81c3e18 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, merchant_id, merchant_name, success_count, success_amount, avg_amount, success_count_1, success_amount_1, avg_amount_1, success_count_rate, success_amount_rate, avg_amount_rate, sta_label, sta_label_v | 已读 |
| 报表1-放款汇总统计-Payout | Iff8080810196434843481cd30196cdb71f443e1b | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, success_count, success_amount, avg_amount, success_count_1, success_amount_1, avg_amount_1, success_count_rate, success_amount_rate, avg_amount_rate, avg_amount_his, avg_amount_his_rate, sta_label_avg, sta_label_count, sta_label_amount | 已读 |
| 报表10-还款表7日累计异常交易明细-Payin | Iff8080810196434843481cd30196d71c08ba3a68 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, check_type, merchant_id, merchant_name, first_trade_time, pay_count, pay_amount, pay_count_1, pay_amount_1, pay_count_rate, pay_amount_rate, sta_label, sta_label_v | 已读 |
| 报表10-还款表7日累计异常交易汇总-Payin | Iff8080810196434843481cd30196d71c76773a6c | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, check_type, pay_count, pay_amount, mch_count, pay_count_1, pay_amount_1, pay_count_rate, pay_amount_rate, mch_count_rate | 已读 |
| 报表11-放款表收款账户交易超额异常明细-Payout | Iff8080810196434843481cd30196d729571e3e0b | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, check_type, receive_acct_no, first_trade_time, pay_count, pay_amount, pay_count_1, pay_amount_1, pay_count_rate, pay_amount_rate, exceed_receive_acct_check, sta_label, sta_label_v | 已读 |
| 报表11_hour-放款表收款账户交易超额异常-Payout | Iff808081019e298e298e8629019ebfcbf6083cc5 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计_小时级（对外客户） | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 结束时间 | trade_hour, receive_acct_no, pay_count, pay_amount, exceed_pay_count, exceed_pay_amount, first_exceed_trade_time, pay_count_1, pay_amount_1, exceed_pay_count_rate, exceed_pay_amount_rate, sta_label, sta_label_v | 已读 |
| 报表12-日交易时间段分布明细-Payin | Iff8080810196434843481cd30196f0ab17eb63de | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, date_diff, trade_part, trade_part_name, merchant_id, merchant_name, success_count, success_count_1, cosine_similarity, success_count_top, success_count_1_top, date_diff_name, sta_label | 已读 |
| 报表12-日交易时间段分布汇总-Payin | Iff8080810196434843481cd30196f1778ac070ec | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, mch_count, mch_count_1, abn_mch_count, abn_mch_count_1, abn_mch_prop, abn_mch_prop_1, mch_ratio, abn_mch_ratio, abn_prop_ratio | 已读 |
| 报表13-日交易时间段分布明细-Payout | Iff8080810196434843481cd30196f1d362bd7f2e | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, date_diff, trade_part, trade_part_name, merchant_id, merchant_name, success_count, success_count_1, cosine_similarity, success_count_top, success_count_1_top, date_diff_name, sta_label | 已读 |
| 报表13-日交易时间段分布汇总-Payout | Iff8080810196434843481cd30196f1d3d6577f31 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, mch_count, mch_count_1, abn_mch_count, abn_mch_count_1, abn_mch_prop, abn_mch_prop_1, mch_ratio, abn_mch_ratio, abn_prop_ratio | 已读 |
| 报表14-还款表近7日商户交易活跃度明细-Payin | Iff8080810196434843481cd30196f5c346aa2dcd | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | start_date, end_date, merchant_id, date_part, merchant_name, success_count, success_amount, success_count_1, success_amount_1, success_count_ratio, success_amount_ratio, sta_label, sta_label_v, date_label | 已读 |
| 报表14-还款表近7日商户交易活跃度汇总-Payin | Iff8080810196434843481cd30196f60a0578344f | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | date_part, mch_count, abn_mch_count, abn_prop, mch_count_1, abn_mch_count_1, abn_prop_1, mch_count_ratio, abn_mch_count_ratio, abn_prop_ratio | 已读 |
| 报表15-放款表近7日商户交易活跃度明细-Payout | Iff8080810196434843481cd30196f693ef1b3f49 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | start_date, end_date, merchant_id, date_part, merchant_name, success_count, success_amount, success_count_1, success_amount_1, success_count_ratio, success_amount_ratio, sta_label, sta_label_v, date_label | 已读 |
| 报表15-放款表近7日商户交易活跃度汇总-Payout | Iff8080810196434843481cd30196f694e2ba4018 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | date_part, mch_count, abn_mch_count, abn_prop, mch_count_1, abn_mch_count_1, abn_prop_1, mch_count_ratio, abn_mch_count_ratio, abn_prop_ratio | 已读 |
| 报表1_hour-放款商户明细-Payout | Iff808081019e298e298e8629019eba749ec10a26 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计_小时级（对外客户） | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 结束时间 | trade_hour, merchant_id, merchant_name, success_count, success_amount, avg_amount, success_count_1, success_amount_1, avg_amount_1, success_count_rate, success_amount_rate, avg_amount_rate, sta_label, sta_label_v | 已读 |
| 报表1_hour-放款汇总统计-Payout | Iff808081019e298e298e8629019eb9beea61795f | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计_小时级（对外客户） | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 结束时间 | trade_hour, success_count, success_amount, avg_amount, success_count_1, success_amount_1, avg_amount_1, success_count_rate, success_amount_rate, avg_amount_rate, avg_amount_his, avg_amount_his_rate, sta_label_avg, sta_label_count, sta_label_amount | 已读 |
| 报表2-还款商户明细-Payin | Iff8080810196434843481cd30196cdb6003e3e13 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, merchant_id, merchant_name, success_count, success_amount, avg_amount, success_count_1, success_amount_1, avg_amount_1, success_count_rate, success_amount_rate, avg_amount_rate, sta_label, sta_label_v | 已读 |
| 报表2-还款汇总统计-Payin | Iff8080810196434843481cd30196cdb66d823e16 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, success_count, success_amount, avg_amount, success_count_1, success_amount_1, avg_amount_1, success_count_rate, success_amount_rate, avg_amount_rate, avg_amount_his, avg_amount_his_rate, sta_label_avg, sta_label_count, sta_label_amount | 已读 |
| 报表2_hour-还款商户明细-Payin | Iff808081019e298e298e8629019eba803f130ad9 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计_小时级（对外客户） | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 结束时间 | trade_hour, merchant_id, merchant_name, success_count, success_amount, avg_amount, success_count_1, success_amount_1, avg_amount_1, success_count_rate, success_amount_rate, avg_amount_rate, sta_label, sta_label_v | 已读 |
| 报表2_hour-还款汇总统计-Payin | Iff808081019e298e298e8629019eba7fc7c10ad7 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计_小时级（对外客户） | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 结束时间 | trade_hour, success_count, success_amount, avg_amount, success_count_1, success_amount_1, avg_amount_1, success_count_rate, success_amount_rate, avg_amount_rate, avg_amount_his, avg_amount_his_rate, sta_label_avg, sta_label_count, sta_label_amount | 已读 |
| 报表3-放款表商户收款账户离散度-Payout | Iff8080810196434843481cd30196cdc1c8b03ef0 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, merchant_id, merchant_name, pay_count, acct_count, pay_count_1, acct_count_1, pay_count_rate, acct_count_rate, sta_label, sta_label_v | 已读 |
| 报表3_hour-放款表商户收款账户离散度-Payout | Iff808081019e298e298e8629019eba899f1b0bf6 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计_小时级（对外客户） | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 结束时间 | trade_hour, merchant_id, merchant_name, pay_count, acct_count, pay_count_1, acct_count_1, pay_count_rate, acct_count_rate, sta_label, sta_label_v | 已读 |
| 报表4-放款表收款账户统计明细-Payout | Iff8080810196434843481cd30196d20cd39a7246 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, receive_acct_no, merchant_id, merchant_name, pay_count, pay_amount | 已读 |
| 报表4-放款表收款账户统计汇总-Payout | Iff8080810196434843481cd30196cdceb0fc407e | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, receive_acct_no, pay_count, mch_count, pay_amount, avg_amount, pay_count_1, mch_count_1, pay_amount_1, avg_amount_1, rele_mch_count, rele_pay_count, mch_count_freq, pay_count_rate, mch_count_rate, pay_amount_rate, avg_amount_rate, sta_label_v, sta_label | 已读 |
| 报表5-放款交易时段统计-Payout | Iff8080810196434843481cd30196d2f831340bdf | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, trade_part, merchant_id, merchant_name, success_count, success_amount, avg_amount, success_count_1, success_amount_1, avg_amount_1, success_count_rate, success_amount_rate, avg_amount_rate, sta_label, sta_label_v | 已读 |
| 报表6-还款交易时段统计-Payin | Iff8080810196434843481cd30196d2f972090bf8 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, trade_part, merchant_id, merchant_name, success_count, success_amount, avg_amount, success_count_1, success_amount_1, avg_amount_1, success_count_rate, success_amount_rate, avg_amount_rate, sta_label, sta_label_v | 已读 |
| 报表7-放款表单笔大额交易监控-Payout | Iff8080810196434843481cd30196d302f6600e45 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, trade_time, merchant_id, merchant_name, order_no, transaction_id, pay_amount, pay_count_mch, trade_distribution, sta_label, sta_label_v | 已读 |
| 报表7_hour-放款表单笔大额交易监控明细-Payout | Iff808081019e298e298e8629019ebfb08d3c3bdb | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计_小时级（对外客户） | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 结束时间 | trade_hour, trade_time, merchant_id, merchant_name, order_no, transaction_id, pay_amount | 已读 |
| 报表7_hour-放款表单笔大额交易监控汇总-Payout | Iff808081019e298e298e8629019ebb159389180d | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计_小时级（对外客户） | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 结束时间 | trade_hour, merchant_id, merchant_name, pay_count_mch, pay_amount_mch, max_amount, trade_distribution, sta_label, sta_label_v | 已读 |
| 报表8-还款表单笔大额交易监控-Payin | Iff8080810196434843481cd30196d35fa3201925 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, trade_time, merchant_id, merchant_name, order_no, transaction_id, pay_amount, pay_count_mch, trade_distribution, sta_label, sta_label_v | 已读 |
| 报表8_hour-还款表单笔大额交易监控明细-Payin | Iff808081019e298e298e8629019ebfbb379b3c78 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计_小时级（对外客户） | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 结束时间 | trade_hour, trade_time, merchant_id, merchant_name, order_no, transaction_id, pay_amount | 已读 |
| 报表8_hour-还款表单笔大额交易监控汇总-Payin | Iff808081019e298e298e8629019ebfb715ab3c2f | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计_小时级（对外客户） | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 结束时间 | trade_hour, merchant_id, merchant_name, pay_count_mch, pay_amount_mch, max_amount, trade_distribution, sta_label, sta_label_v | 已读 |
| 报表9-放款表7日累计异常交易明细-Payout | Iff8080810196434843481cd30196d6cb05ff2ee3 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, check_type, merchant_id, merchant_name, first_trade_time, pay_count, pay_amount, pay_count_1, pay_amount_1, pay_count_rate, pay_amount_rate, sta_label, sta_label_v | 已读 |
| 报表9-放款表7日累计异常交易汇总-Payout | Iff8080810196434843481cd30196d6cb34432ee6 | PUBLIC_DATASET / hfwlt / bigDataCenter / 出入金报表推送 / 风险统计 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | wallyt_fin_trade_time_e | trade_date, check_type, pay_count, pay_amount, mch_count, pay_count_1, pay_amount_1, pay_count_rate, pay_amount_rate, mch_count_rate | 已读 |
| 数仓海外交易净额-受理机构 | Iff80808101720d210d214c1201723aedaf0660de | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外数据监控检查 | TEXT_BUSINESS_VIEW | DS.payment | 开始日期, 结束日期 | 受理机构编号, 受理机构名称, 交易成功笔数, 结算币种, 结算币种交易净额 | 已读 |
| 新BDO交易净额 | Iff808081017bded0ded0d1e8017be3680d531dc4 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外数据监控检查 | RAWSQL_BUSINESS_VIEW | DS.BDO | 开始日期, 结束日期 | 日期, 受理机构编号, 受理机构名称, 交易成功笔数, 结算币种, 结算币种交易净额 | 已读 |
| 新中银卡司交易净额 | Iff808081017bded0ded0d1e8017be363d0391d42 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外数据监控检查 | RAWSQL_BUSINESS_VIEW | DS.BOC | 开始日期, 结束日期 | 日期, 受理机构编号, 受理机构名称, 交易成功笔数, 结算币种, 结算币种交易净额 | 已读 |
| 新境外私有云1交易净额 | Iff808081017bded0ded0d1e8017be3bcbe0b443f | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外数据监控检查 | RAWSQL_BUSINESS_VIEW | DS.hwcloud_new | 开始日期, 结束日期 | 日期, 受理机构编号, 受理机构名称, 交易成功笔数, 结算币种, 结算币种交易净额 | 已读 |
| 新境外私有云2交易净额 | Iff808081017bded0ded0d1e8017be3da2c674ee1 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外数据监控检查 | TEXT_BUSINESS_VIEW | DS.hwcloud_2 | 开始日期, 结束日期 | 日期, 受理机构编号, 受理机构名称, 交易成功笔数, 结算币种, 结算币种交易净额 | 已读 |
| 新境外跨境通交易净额 | Iff808081017bded0ded0d1e8017be75f7b605041 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外数据监控检查 | RAWSQL_BUSINESS_VIEW | DS.jingwai | 开始日期, 结束日期 | 日期, 受理机构编号, 受理机构名称, 交易成功笔数, 结算币种, 结算币种交易净额 | 已读 |
| 新恒生交易净额 | Iff808081017dc63fc63f1f22017dc70f618d5520 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外数据监控检查 | RAWSQL_BUSINESS_VIEW | DS.hengseng | 开始日期, 结束日期 | 日期, 受理机构编号, 受理机构名称, 交易成功笔数, 结算币种, 结算币种交易净额 | 已读 |
| 新数仓海外交易净额-受理机构 | Iff808081017bded0ded0d1e8017be78fb5167b20 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService | RAWSQL_BUSINESS_VIEW | DS.payment | 开始日期, 结束日期 | 日期, 受理机构编号, 受理机构名称, 交易成功笔数, 结算币种, 结算币种交易净额 | 已读 |
| 新海外分润任务监控记录表查询 | Iff808081017e46d346d39177017e516e21250151 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService | RAWSQL_BUSINESS_VIEW | DS.payment | 开始日期, 结束日期, accept_org_name, accept_org_id2, rerun_flag, record_status | id, record_date, accept_org_id, accept_org_name, rerun_flag, record_status, create_time, update_time | 已读 |
| 海外交易日结数据查询 | Iff80808101a17d377d371c6c01a1bf6c494c3c30 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外运营报表 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 开始日期, 结束日期, 受理机构号, 通道卡码属性, 商户号, 商户名称, 通道编号, 结算币种 | date_value, date_key, accept_org_id, pay_accept_name, merchant_id, merchant_name, parent_merchant, parent_merchant_name, channel_id, channel_name, channel_path, pay_center_id, pay_center_name, center_type, center_type_name, bank_type, wallet_type, mch_fee_type, merchant_mcc, mcc_code, mcc_name, mch_type, mch_type_name, category_name, region, trade_type_op, success_count, refund_count, net_count, mch_curr_success_fee, mch_curr_refund_fee, mch_curr_pay_net_fee, mch_curr_fee, bill_rate, cost_rate | 已读 |
| 海外分润为0通道 | Iff808081018de564e5643c86018eeaf88d670c91 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 其他 | RAWSQL_BUSINESS_VIEW | DS.payment_hw |  | 起始日期, 机构名称, 通道id, 通道名称, 币种, 交易净额, 分润金额 | 已读 |
| 海外卡交易流水查询 | Iff80808101a17d377d371c6c01a1bf6c45e23c1e | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外运营报表 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 开始日期, 结束日期, 商户号, 商户名称, 通道编号, 通道名称, 受理机构号, 交易状态, 交易类型 | platform_order_id, mch_order_id, third_order_id, merchant_id, merchant_name, pay_type_id, pay_center_id, center_name, pay_type_name, trade_time, trade_date, trade_hour, add_time, modify_time, trade_state, trade_state_name, trade_type, trade_method, card_type, currency, trade_amt, order_amt, surcharge, tip_fee, addition_amt, vat, withholding_tax, pay_currency, pay_amt, exchange_rate, org_id, accept_org_name, acc_org_name, channel_id, channel_name, terminal_id, auth_code, acquirer_ref_no, thi_code, thi_msg, risk_code, risk_msg, wallyt_token_id, search_refer_num, desensitized_pan, reverse_tag, original_platform_order_id, optional_info | 已读 |
| 海外受理机构（受理机构视角） | Iff808081019fb209b209418501a161bb2fe02be4 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService | RAWSQL_BUSINESS_VIEW | DS.payment_hw |  | channel_id, channel_name, channel_type, country_code, parent_channel, pay_accpet_org | 已读 |
| 海外商户基础信息及交易配置查询 | Iff80808101a17d377d371c6c01a1bf6c479b3c27 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外运营报表 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 商户号, 商户名称, 受理机构号, 所属渠道号, 审核状态, 激活状态, 开通通道ID, 商户创建开始日期, 商户创建结束日期 | merchant_id, merchant_name, merchant_short_name, merchant_type, merchant_type_name, parent_merchant, parent_merchant_name, channel_id, channel_name, accept_org_id, accept_org_name, fee_type, country_code, merchant_city, examine_status, examine_status_name, examine_time, activate_status, activate_status_name, activate_time, major_products_service, principal, tel, address, company_code, create_time, update_time, pay_center_id, center_name, center_fee_type, center_type, center_type_name, merchant_mcc, mcc_code, mcc_name, center_create_time, center_update_time | 已读 |
| 海外商户开通通道（已开通） | Iff80808101a17d377d371c6c01a18b5d7596039a | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService | RAWSQL_BUSINESS_VIEW | DS.payment_hw |  | merchant_id, pay_center_id, center_name, fee_type, create_time, update_time | 已读 |
| 海外商户日结明细_L1L4分类 | Iff808081019fb209b2094185019ff9315332602a | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外运营报表 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 开始日期, 结束日期, 商户编号 | bill_id, date_value, merchant_id, merchant_name, parent_merchant, parent_merchant_name, channel_id, channel_name, category_name, pay_accept_name, cny_pay_net_fee, pay_center_name, bank_type, wallet_type_name, success_count, net_count, refund_count, currency, mch_curr_success_fee, mch_curr_refund_fee, mch_curr_pay_net_fee, mch_type_name, merchant_mcc, create_time, agg_mid, agg_merchant_name, chain_flag, category_level_1, category_level_2, category_level_3, category_level_4 | 已读 |
| 海外威富通分润规则 | Iff8080810171740c740cc096017177b5e4e725ab | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService | TEXT_BUSINESS_VIEW | DS.payment | 受理机构名称 | 规则主键, 受理机构编号, BI机构编号, 受理机构名称, 规则描述, 是否配置, 开始生效时间, 结束生效时间, 创建时间, 更新时间, 当前时间, 分润费率计算脚本, 分润金额计算脚本, rate1, rate2, org_type, 处理方式, 分润费率计算脚本4, 分润金额计算脚本4 | 已读 |
| 海外收单交易数据统计 | Iff808081018fdc47dc47ec86019445121fa70a66 | PUBLIC_DATASET / hfwlt / bigDataCenter / 海外播报推送 | RAWSQL_BUSINESS_VIEW | DS.payment_hw |  | region, accept_org_id, accept_org_name, center_type, type_name, mch_fee_type, pay_net_fee, success_count | 已读 |
| 海外收单支付通道交易统计_周 | Iff808081018fdc47dc47ec8601944a55c208569f | PUBLIC_DATASET / hfwlt / bigDataCenter / 海外收单报表推送 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | card_trade_time_s, card_trade_time_e | type_name, start_date, end_date, sz_start_date, sz_end_date, success_count, sz_success_count | 已读 |
| 海外收单支付通道交易统计_周_hwsd | Iff808081019fb209b209418501a083ef62512dd8 | PUBLIC_DATASET / hfwlt / bigDataCenter / 海外收单报表推送 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | card_trade_time_s, card_trade_time_e | type_name, start_date, end_date, sz_start_date, sz_end_date, success_count, sz_success_count | 已读 |
| 海外收单汇总交易_周 | Iff808081018fdc47dc47ec8601944569cb7915fd | PUBLIC_DATASET / hfwlt / bigDataCenter / 海外收单报表推送 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | card_trade_time_s, card_trade_time_e | region, center_type, mch_fee_type, start_date, end_date, pay_net_fee, pay_net_fee_1, pay_net_fee_2, success_count, fee_huanbi, fee_tongbi, sz_start_date, sz_end_date, sz_pay_net_fee, sz_pay_net_fee_1, sz_pay_net_fee_2, sz_success_count, sz_fee_huanbi, sz_fee_tongbi | 已读 |
| 海外收单汇总交易饼图_周 | Iff808081018fdc47dc47ec860194457a1361174b | PUBLIC_DATASET / hfwlt / bigDataCenter / 海外收单报表推送 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | card_trade_time_s, card_trade_time_e | region, type_name, accept_org_id, accept_org_name, accept_org_name_1, center_type, mch_fee_type, start_date, end_date, pay_net_fee, pay_net_fee_1, pay_net_fee_2, success_count, sz_start_date, sz_end_date, sz_pay_net_fee, sz_pay_net_fee_1, sz_pay_net_fee_2, sz_success_count | 已读 |
| 海外日结4周趋势数据查询 | Iff808081017f6c506c508829017f72cc2a255561 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService | RAWSQL_BUSINESS_VIEW | DS.payment | hw_datekey1, hw_datekey | weekn, week_acc, pay_accept_name, org_type, success_count, pay_net_count, pay_net_fee_cny, benefit_fee_cny, pay_net_count1, pay_net_fee_cny1, benefit_fee_cny1, benefit_ratio, pay_net_count_r, pay_net_fee_r, benefit_fee_r | 已读 |
| 海外渠道分润规则配置 | Iff80808101737fb07fb01ab4017399c26c94537e | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-bisupport | TEXT_BUSINESS_VIEW | DS.payment | 机构类型, hw月份, 及支付方式, 海外机构编号, 海外机构名称, 渠道协议名称 | 机构编号, 机构名称, 机构类型, 月份, 跨境线上费率, 跨境线下费率, 本地线上费率, 本地线下费率, 支付方式, 计算方式, 分润渠道编号, 分润渠道名称, 协议渠道名称, 渠道分润费率脚本, 渠道分润脚本, 渠道分润费率脚本4, 渠道分润脚本4, 编号, 备注 | 已读 |
| 海外监控-海外财务数据任务 | Iff8080810187026002607de50187c67715f45c62 | PUBLIC_DATASET / hfwlt / bigDataCenter / 2023011302 | RAWSQL_BUSINESS_VIEW | DS.payment |  | 机构编号, 机构名称, 交易日期, 任务状态, 更新时间 | 已读 |
| 海外监控-海外财务数据任务-前日 | Iff8080810195144b144b5df901957efc5cd576f9 | PUBLIC_DATASET / hfwlt / bigDataCenter / 2023011302 | RAWSQL_BUSINESS_VIEW | DS.payment |  | 机构编号, 机构名称, 交易日期, 任务状态, 更新时间 | 已读 |
| 海外行业类别表查询 | Iff80808101a17d377d371c6c01a1bf6c4ac43c39 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外运营报表 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 行业类别码, 行业类别名称, 通道族, 行业MCC内码 | mcc_id, mcc_code, mcc_name, mcc_type, in_use_center_cnt, in_use_center_sample, in_use_merchant_cnt, thi_register_class, create_time, update_time | 已读 |
| 海外运营WPCard业务周报 | Iff8080810195144b144b5df90195f4947cbc3203 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外运营报表 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | report_yesterday | report_show | 已读 |
| 海外运营二清业务周报 | Iff808081018fdc47dc47ec8601931fdbc3696279 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外运营报表 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | report_yesterday | report_show | 已读 |
| 海外运营二清新进件商户交易 | Iff8080810195144b144b5df90195f985f2927bc7 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外运营报表 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | report_yesterday | report_show | 已读 |
| 海外运营周报分润数据 | Iff808081019bf94bf94b6bac019d1acca8144d3f | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外运营报表 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | end_date | data_source, biz_date, category_name, org_type, pay_net_count, success_count, pay_net_fee_cny, benefit_fee_cny, category_a, week_cw, week_lw, week_range, week_gap, weeka_cw, weeka_lw, weeka_range, weeka_gap | 已读 |
| 海外运营周报分润数据-二清业务 | Iff808081019d1ecc1eccec82019d1ed56471046d | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外运营报表 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 结束日期 | report_show | 已读 |
| 海外运营周报分润数据-新增商户 | Iff808081019d1ecc1eccec82019d1f050fa30ec0 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外运营报表 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | 结束日期 | report_content | 已读 |
| 海外运营周报数据 | Iff8080810187026002607de5018c9fd54b981c80 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外运营报表 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | report_yesterday | report_show | 已读 |
| 海外运营周报数据前置判断条件 | Iff8080810187026002607de5018c9fe768741f42 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外运营报表 | RAWSQL_BUSINESS_VIEW | DS.payment_hw |  | date_value, accept_org_id, accept_org_name, diff_pay_net_fee | 已读 |
| 海外运营周报数据前置判断条件-DBO码 | Iff8080810187026002607de5018cb51fb1bd3bd6 | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService / 海外运营报表 | RAWSQL_BUSINESS_VIEW | DS.payment_hw |  | count | 已读 |
| 邮件播报-A级银行KA商户周-TOP10 | Iff8080810195144b144b5df901956561b70a6f01 | PUBLIC_DATASET / hfwlt / bigDataCenter / 2023011302 | RAWSQL_BUSINESS_VIEW | DS.payment_hw | end_date_last2 | week_mark, rk, paixu, week_0, week_1, date_key, mch_type, category_name, merchant_id, merchant_name, channel_id, channel_name, pay_net_fee_cny, benefit_fee_cny, success_count, refund_count, net_fee_rate, success_count_rate | 已读 |
| 香港开关后跨境交易数据-机构监控 | Iff80808101852ae82ae83cff0185a9f2419c662b | PUBLIC_DATASET / hfwlt / bigDataCenter / 2023011302 | RAWSQL_BUSINESS_VIEW | DS.payment |  | count | 已读 |

## 主题、数据集与报表资源

| 名称 | 资源 ID | 类型 | 目录 |
| --- | --- | --- | --- |
| BDO | DS.BDO | DATASOURCE | DATASOURCES / hfwlt / 海外 |
| BDO-Instapay昨日新增商户明细 | Iff80808101852ae82ae83cff01858689029f591c | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / hfwlt-product / 20230106 |
| BOC | DS.BOC | DATASOURCE | DATASOURCES / hfwlt / 海外 |
| Risk Control Daily Report | Iff8080810196434843481cd30196d278564f77f9 | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / hfwlt-product / 海外出入金报表推送 |
| Risk Control Hour Report | Iff808081019e298e298e8629019ebff54b9d3dc9 | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / hfwlt-product / 海外出入金报表推送 |
| Risk Control Weekly Report | Iff8080810196434843481cd30196d27880a577fe | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / hfwlt-product / 海外出入金报表推送 |
| SmartbiCache | DS.SmartbiCache | SMARTBI_CACHE | DATASOURCES |
| UAT | DS.UAT | DATASOURCE | DATASOURCES / hfwlt / 海外 |
| ads_mch_benefit_bill_instapay_d | BIZOBJ.payment.haiwai_bdo_benefit.ads_mch_benefit_bill_instapay_d | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / haiwai_bdo_benefit |
| app_hwhd_pay_order_seq | BIZOBJ.payment_hw.卡交易流水.app_hwhd_pay_order_seq | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / 卡交易 / 卡交易流水 |
| cms_sys_type | BIZOBJ.payment.海外财务数据_4.cms_sys_type | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外财务数据_4 |
| cut_merchant_hw | BIZOBJ.payment.海外日结分析.cut_merchant_hw | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外日结分析 |
| cut_merchant_hw | BIZOBJ.payment.海外财务数据.cut_merchant_hw | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外财务数据 |
| cut_merchant_hw | BIZOBJ.payment.海外财务数据_4.cut_merchant_hw | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外财务数据_4 |
| cut_merchant_hw | BIZOBJ.payment_hw.海外商户信息查询.cut_merchant_hw | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外商户信息查询 |
| dim_date | BIZOBJ.payment.海外日结分析.dim_date | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外日结分析 |
| dim_date | BIZOBJ.payment.海外财务数据.dim_date | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外财务数据 |
| dwd_pay_order | BIZOBJ.payment_hw.新出入金-放款订单明细.dwd_pay_order | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / 出入金 / 新出入金-放款订单明细 |
| dwd_repay_order | BIZOBJ.payment_hw.新出入金-还款交易分润.dwd_repay_order | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / 出入金 / 新出入金-还款交易分润 |
| exchange_rate_history | BIZOBJ.payment.海外日结分析.exchange_rate_history | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外日结分析 |
| exchange_rate_history | BIZOBJ.payment.海外财务数据_4.exchange_rate_history | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外财务数据_4 |
| fact_accbill_hw | BIZOBJ.payment.海外财务数据.fact_accbill_hw | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外财务数据 |
| fact_accbill_hw0 | BIZOBJ.payment.海外日结分析.fact_accbill_hw0 | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外日结分析 |
| fact_accbill_hw_new | BIZOBJ.payment.海外日结分析.fact_accbill_hw_new | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外日结分析 |
| fact_accbill_hw_new | BIZOBJ.payment.海外财务数据_4.fact_accbill_hw_new | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外财务数据_4 |
| hengseng | DS.hengseng | DATASOURCE | DATASOURCES / hfwlt / 海外 |
| hfwlt | Iff8080810187026002607de50188aea4653b0ee2 | PUBLISH_THEME | PUBLISH_THEMES / PC_PUBLISH_THEMES |
| hspri | DS.hspri | DATASOURCE | DATASOURCES / hfwlt / 海外 |
| hw_accept_org_conf | BIZOBJ.payment.海外paymentlink订单查询.hw_accept_org_conf | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外paymentlink订单查询 |
| hw_product_bill_report_record | BIZOBJ.payment.海外财务数据监控.hw_product_bill_report_record | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外财务数据监控 |
| hwcloud | DS.hwcloud | DATASOURCE | DATASOURCES / hfwlt / 海外 |
| hwcloud_2 | DS.hwcloud_2 | DATASOURCE | DATASOURCES / hfwlt / 海外 |
| hwcloud_new | DS.hwcloud_new | DATASOURCE | DATASOURCES / hfwlt / 海外 |
| hwhd | DS.hwhd | DATASOURCE | DATASOURCES / hfwlt / 海外 |
| jingwai | DS.jingwai | DATASOURCE | DATASOURCES / hfwlt / 海外 |
| new_wallyt_finance | DS.new_wallyt_finance | DATASOURCE | DATASOURCES / hfwlt / 海外 |
| odsm_third_pay_order | BIZOBJ.payment_hw.新出入金-第三方账单放款订单明细.odsm_third_pay_order | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / 出入金 / 新出入金-第三方账单放款订单明细 |
| odsm_third_repay_order | BIZOBJ.payment_hw.新出入金-第三方还款账单明细.odsm_third_repay_order | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / 出入金 / 新出入金-第三方还款账单明细 |
| payinfo_cms_channel | BIZOBJ.payment_hw.海外商户信息（基础资料）.payinfo_cms_channel | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外商户信息（基础资料） |
| payinfo_cms_data_currency | BIZOBJ.payment.海外paymentlink订单查询.payinfo_cms_data_currency | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外paymentlink订单查询 |
| payinfo_cms_merchant | BIZOBJ.payment_hw.卡交易流水.payinfo_cms_merchant | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / 卡交易 / 卡交易流水 |
| payinfo_cms_merchant | BIZOBJ.payment_hw.海外商户信息（基础资料）.payinfo_cms_merchant | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外商户信息（基础资料） |
| payinfo_cms_merchant_detail | BIZOBJ.payment_hw.海外商户信息（基础资料）.payinfo_cms_merchant_detail | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外商户信息（基础资料） |
| payinfo_cms_order | BIZOBJ.payment.海外paymentlink订单查询.payinfo_cms_order | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外paymentlink订单查询 |
| payinfo_cms_sys_type | BIZOBJ.payment.海外财务数据_4.payinfo_cms_sys_type | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外财务数据_4 |
| payinfo_tra_pay_center | BIZOBJ.payment_hw.卡交易流水.payinfo_tra_pay_center | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / 卡交易 / 卡交易流水 |
| payinfo_tra_pay_type | BIZOBJ.payment_hw.卡交易流水.payinfo_tra_pay_type | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / 卡交易 / 卡交易流水 |
| payment_hw | DS.payment_hw | DATASOURCE | DATASOURCES / hfwlt / 数据仓库 |
| tra_pay_center | BIZOBJ.payment.海外财务数据_4.tra_pay_center | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外财务数据_4 |
| wallyt_finance_fin_pay_order | BIZOBJ.payment.海外消金平台放款订单流水.wallyt_finance_fin_pay_order | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / 出入金 / 海外消金平台放款订单流水 |
| 交易开始日期 | FILTER.payment.海外日结分析.交易开始日期 | FILTER | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外日结分析 / Filter |
| 交易结束日期 | FILTER.payment.海外日结分析.交易结束日期 | FILTER | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外日结分析 / Filter |
| 国际汇款交易统计_周报 | Iff808081019fb209b209418501a061bebe3b31c4 | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / 出入金报表 |
| 城巴tra_trip_order表 | BIZOBJ.payment_hw.城巴交易.城巴tra_trip_order表 | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / 城巴 / 城巴交易 |
| 放款订单对账汇总查询 | BIZOBJ.payment_hw.放款订单对账汇总查询.放款订单对账汇总查询 | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / 出入金 / 放款订单对账汇总查询 |
| 海外-线上线下交易统计 | BIZOBJ.payment_hw.海外-（码交易）线上线下交易统计.海外-线上线下交易统计 | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外-（码交易）线上线下交易统计 |
| 海外分润为0通道 | Iff808081018de564e5643c86018eeafb47440cb0 | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / hfwlt-product / hfwlt-others |
| 海外卡交易周报-合并（WP） | Iff808081018fdc47dc47ec860192c25451490a44 | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / hfwlt-product / 报表推送 |
| 海外卡交易周报统计 | Iff808081018fdc47dc47ec8601923d4598014d5f | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / hfwlt-product / 报表推送 |
| 海外卡交易拒付与欺诈日报 | Iff80808101836a1f6a1fe2e50183e518e47a7171 | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / hfwlt-product / 报表推送 |
| 海外卡交易拒付与欺诈月报 | Iff80808101836a1f6a1fe2e50183ea9478ce5ea4 | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / hfwlt-product / 报表推送 |
| 海外卡交易日报-合并（WP） | Iff808081018fdc47dc47ec860192c19625696965 | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / hfwlt-product / 报表推送 |
| 海外卡交易日报统计 | Iff808081018fdc47dc47ec8601923be1dbd126b6 | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / hfwlt-product / 报表推送 |
| 海外卡交易月报统计 | Iff8080810184bdb9bdb9baf20184cc5a56335f77 | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / hfwlt-product / 报表推送 |
| 海外卡交易订单明细 | Iff80808101836a1f6a1fe2e501838397104c4c15 | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / hfwlt-product / 报表推送 |
| 海外卡交易订单明细查询 | Iff8080810184bdb9bdb9baf20184e045708b6388 | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / hfwlt-product / 报表推送 |
| 海外受理机构（受理机构视角） | BIZOBJ.payment_hw.海外商户信息（基础资料）.海外受理机构（受理机构视角） | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外商户信息（基础资料） |
| 海外商户开通通道（已开通） | BIZOBJ.payment_hw.海外商户信息（基础资料）.海外商户开通通道（已开通） | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外商户信息（基础资料） |
| 海外收单交易数据统计_双周 | Iff808081018fdc47dc47ec8601944f49661d1673 | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / hfwlt-product / 海外收单报表推送 |
| 海外收单交易数据统计_周 | Iff808081018fdc47dc47ec860194457d659a1782 | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / hfwlt-product / 海外收单报表推送 |
| 海外日结4周报数据集 | Iff808081017f6c676c679db2017f72e2737e1b44 | SMARTBIX_DATASET | PUBLIC_DATASET / hfwlt / bigDataCenter / hfwlt-businessService |
| 海外渠道日结 | BIZOBJ.payment.海外财务数据.海外渠道日结 | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外财务数据 |
| 海外渠道日结_4 | BIZOBJ.payment.海外财务数据_4.海外渠道日结_4 | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / hfwlt-businessService / 海外财务数据_4 |
| 海外运营-A级银行KA商户双周交易TOP10 | Iff8080810195144b144b5df901956ae6c45c30a9 | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / hfwlt-product / 20230106 |
| 还款订单对账汇总查询 | BIZOBJ.payment_hw.还款订单对账汇总查询.还款订单对账汇总查询 | BUSINESS_OBJECT | BUSINESS_THEMES / hfwlt / bigDataCenter / 出入金 / 还款订单对账汇总查询 |
| 香港开关后跨境交易数据报表 | Iff80808101852ae82ae83cff0185a6b36d292209 | SPREADSHEET_REPORT | DEFAULT_TREENODE / hfwlt / bigDataCenter / hfwlt-product / 20230106 |

## 数据源

| 名称 | 资源 ID |
| --- | --- |
| BDO | DS.BDO |
| BOC | DS.BOC |
| DS.hw_TJZF | DS.hw_TJZF |
| DS.payment | DS.payment |
| SmartbiCache | DS.SmartbiCache |
| UAT | DS.UAT |
| hengseng | DS.hengseng |
| hspri | DS.hspri |
| hwcloud | DS.hwcloud |
| hwcloud_2 | DS.hwcloud_2 |
| hwcloud_new | DS.hwcloud_new |
| hwhd | DS.hwhd |
| jingwai | DS.jingwai |
| new_wallyt_finance | DS.new_wallyt_finance |
| payment_hw | DS.payment_hw |

## CLI 返回的已选表

| 数据源 | 数据源 ID | Schema | 表 |
| --- | --- | --- | --- |

## 视图 SQL 引用的库表及视图

| 数据源 | 引用对象 | 引用视图 |
| --- | --- | --- |
| DS.BDO | bdo.ACC_MERCHANT_DAILY_REPORT | 新BDO交易净额 |
| DS.BDO | bdo.CMS_CHANNEL | 新BDO交易净额 |
| DS.BDO | bdo.cms_channel | BDO-Instapay新增商户自动邮件数据查询 |
| DS.BDO | bdo.cms_data_currency | 新BDO交易净额 |
| DS.BDO | bdo.cms_merchant | BDO-Instapay新增商户自动邮件数据查询 |
| DS.BDO | bdo.tra_mch_pay_conf | BDO-Instapay新增商户自动邮件数据查询 |
| DS.BDO | bdo.tra_mch_pay_conf_switch | BDO-Instapay新增商户自动邮件数据查询 |
| DS.BOC | zyks.ACC_MERCHANT_DAILY_REPORT | 新中银卡司交易净额 |
| DS.BOC | zyks.CMS_CHANNEL | 新中银卡司交易净额 |
| DS.BOC | zyks.cms_data_currency | 新中银卡司交易净额 |
| DS.hengseng | app_hase.ACC_MERCHANT_DAILY_REPORT | 新恒生交易净额 |
| DS.hengseng | app_hase.CMS_CHANNEL | 新恒生交易净额 |
| DS.hengseng | app_hase.cms_data_currency | 新恒生交易净额 |
| DS.hwcloud_new | APP_PALAWAN.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | APP_PALAWAN.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | APP_PALAWAN.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | BEA.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | BEA.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | BEA.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | CMBWINGLUNG.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | CMBWINGLUNG.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | CMBWINGLUNG.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | MANDIRIDATA.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | MANDIRIDATA.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | MANDIRIDATA.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | RBANK.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | RBANK.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | RBANK.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | STARPAY.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | STARPAY.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | STARPAY.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | WESTWARD.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | WESTWARD.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | WESTWARD.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_bni.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_bni.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_bni.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_cbc.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_cbc.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_cbc.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_chbank.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_chbank.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_chbank.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_cimb.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_cimb.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_cimb.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_cmi.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_cmi.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_cmi.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_equicom.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_equicom.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_equicom.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_superpasspay.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_superpasspay.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | app_superpasspay.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | aub.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | aub.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | aub.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | banqueedel.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | banqueedel.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | banqueedel.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | bcel.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | bcel.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | bcel.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | bochkpp.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | bochkpp.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | bochkpp.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | ctrldata.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | ctrldata.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | ctrldata.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | ifx.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | ifx.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | ifx.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | luso.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | luso.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | luso.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | mcc.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | mcc.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | mcc.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | psvb.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | psvb.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | psvb.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | sandbox.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | sandbox.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | sandbox.cms_data_currency | 新境外私有云1交易净额 |
| DS.hwcloud_new | wing.ACC_MERCHANT_DAILY_REPORT | 新境外私有云1交易净额 |
| DS.hwcloud_new | wing.CMS_CHANNEL | 新境外私有云1交易净额 |
| DS.hwcloud_new | wing.cms_data_currency | 新境外私有云1交易净额 |
| DS.jingwai | payinfo.ACC_MERCHANT_DAILY_REPORT | 新境外跨境通交易净额 |
| DS.jingwai | payinfo.CMS_CHANNEL | 新境外跨境通交易净额 |
| DS.jingwai | payinfo.cms_channel | BDO-Instapay新增商户自动邮件数据查询 |
| DS.jingwai | payinfo.cms_data_currency | 新境外跨境通交易净额 |
| DS.jingwai | payinfo.cms_merchant | BDO-Instapay新增商户自动邮件数据查询 |
| DS.jingwai | payinfo.tra_mch_pay_conf | BDO-Instapay新增商户自动邮件数据查询 |
| DS.jingwai | payinfo.tra_mch_pay_conf_switch | BDO-Instapay新增商户自动邮件数据查询 |
| DS.payment | haiwai.ads_mch_benefit_bill_instapay_d | 海外日结4周趋势数据查询 |
| DS.payment | haiwai.dws_card_pay_chargeback_statistic | 刷卡交易商户统计、刷卡交易商户统计_hwsd |
| DS.payment | haiwai.dws_card_pay_fake_statistic | 刷卡交易商户统计、刷卡交易商户统计_hwsd |
| DS.payment | haiwai.dws_card_pay_merchant_statistic | 刷卡交易商户统计、刷卡交易商户统计-商户排名、刷卡交易商户统计_hwsd |
| DS.payment | haiwai.dws_hw_trade_amount_statistic_hk | dws_hw_trade_amount_statistic_202301 |
| DS.payment | haiwai.exchange_rate_history | 海外日结4周趋势数据查询 |
| DS.payment | haiwai.fact_accbill_hw_new | 新数仓海外交易净额-受理机构、海外日结4周趋势数据查询 |
| DS.payment | haiwai.hw_accept_org_conf | 海外监控-海外财务数据任务、海外监控-海外财务数据任务-前日 |
| DS.payment | haiwai.hw_product_bill_report_record_new | 新海外分润任务监控记录表查询、海外监控-海外财务数据任务、海外监控-海外财务数据任务-前日 |
| DS.payment | haiwai.tra_pay_center | dws_hw_trade_amount_statistic_202301 |
| DS.payment | ods.app_hwhd_pay_order_seq | 刷卡交易订单、刷卡交易订单2、刷卡拒付交易订单、刷卡欺诈交易订单 |
| DS.payment | ods.payinfo_cms_channel | 刷卡交易订单、刷卡交易订单2、刷卡拒付交易订单 |
| DS.payment | ods.payinfo_cms_data_currency | 刷卡交易订单、刷卡交易订单2、刷卡拒付交易订单、刷卡欺诈交易订单 |
| DS.payment | ods.payinfo_cms_error_code_msg | 刷卡交易订单、刷卡交易订单2 |
| DS.payment | ods.payinfo_cms_merchant | 刷卡交易订单、刷卡交易订单2、刷卡拒付交易订单 |
| DS.payment | ods.payinfo_tra_fake_order | 刷卡欺诈交易订单 |
| DS.payment | ods.payinfo_tra_pay_center | 刷卡交易订单2 |
| DS.payment | ods.payinfo_tra_pay_type | 刷卡交易订单2 |
| DS.payment | ods.payinfo_tra_refuse_order | 刷卡拒付交易订单 |
| DS.payment | ods.sa3hshw_t_bd_currency | dws_hw_trade_amount_statistic_202301 |
| DS.payment | ods.sa3hshw_t_bd_exchangeaux | dws_hw_trade_amount_statistic_202301 |
| DS.payment | ods.sa3hshw_t_bd_exchangerate | dws_hw_trade_amount_statistic_202301 |
| DS.payment | private.dim_date | 海外监控-海外财务数据任务、海外监控-海外财务数据任务-前日 |
| DS.payment | public.execute_monitor | 香港开关后跨境交易数据-机构监控 |
| DS.payment_hw | a.trade_time | 报表7_hour-放款表单笔大额交易监控汇总-Payout、报表8_hour-还款表单笔大额交易监控汇总-Payin |
| DS.payment_hw | f.date_value | 海外商户日结明细_L1L4分类 |
| DS.payment_hw | haiwai.ads_mch_benefit_bill_instapay_d | 海外运营周报分润数据、海外运营周报数据、邮件播报-A级银行KA商户周-TOP10 |
| DS.payment_hw | haiwai.cut_merchant_hw | 海外运营周报数据、邮件播报-A级银行KA商户周-TOP10 |
| DS.payment_hw | haiwai.cut_merchant_shengming | 海外运营二清新进件商户交易 |
| DS.payment_hw | haiwai.dws_hw_trade_amount_statistic_hk | 海外收单交易数据统计、海外收单支付通道交易统计_周、海外收单支付通道交易统计_周_hwsd、海外收单汇总交易_周、海外收单汇总交易饼图_周 |
| DS.payment_hw | haiwai.exchange_rate_history | 中银卡司-账单汇总数据、海外商户日结明细_L1L4分类、海外收单汇总交易_周、海外收单汇总交易饼图_周、海外运营二清业务周报、海外运营二清新进件商户交易、海外运营周报分润数据、海外运营周报分润数据-二清业务、海外运营周报数据、邮件播报-A级银行KA商户周-TOP10 |
| DS.payment_hw | haiwai.fact_accbill_hw_by_day | 海外运营周报数据前置判断条件 |
| DS.payment_hw | haiwai.fact_accbill_hw_ch_new | 海外运营二清业务周报、海外运营周报分润数据-二清业务 |
| DS.payment_hw | haiwai.fact_accbill_hw_new | BEA东亚银行-账单汇总数据、BEA东亚银行-账单累计汇总、中银卡司-账单汇总数据、恒生银行-账单汇总数据、海外交易日结数据查询、海外分润为0通道、海外商户日结明细_L1L4分类、海外运营WPCard业务周报、海外运营二清业务周报、海外运营二清新进件商户交易、海外运营周报分润数据、海外运营周报分润数据-二清业务、海外运营周报数据、邮件播报-A级银行KA商户周-TOP10 |
| DS.payment_hw | haiwai.hw_accept_org_conf | 海外收单交易数据统计、海外收单支付通道交易统计_周、海外收单支付通道交易统计_周_hwsd、海外收单汇总交易_周、海外收单汇总交易饼图_周 |
| DS.payment_hw | haiwai.hw_product_bill_report_record_new | 海外运营周报数据前置判断条件 |
| DS.payment_hw | haiwai.odsm_trans_analyse_category_rel | 海外商户日结明细_L1L4分类 |
| DS.payment_hw | haiwai.tra_pay_center | 中银卡司-账单汇总数据、海外收单交易数据统计、海外收单支付通道交易统计_周、海外收单支付通道交易统计_周_hwsd、海外收单汇总交易_周、海外收单汇总交易饼图_周、海外运营周报数据 |
| DS.payment_hw | o.trade_time | 海外卡交易流水查询 |
| DS.payment_hw | ods.app_hwhd_pay_order_seq | 刷卡失败交易新增原因统计、海外卡交易流水查询 |
| DS.payment_hw | ods.new_wallyt_finance_cms_channel | todelete_出入金日报-日分商户交易查询、出入金双周报-商户交易查询、出入金双周报-商户汇总查询、出入金周报-商户交易查询、出入金周报-商户汇总查询、出入金日报-日分商户交易查询_放款、出入金日报-日分商户交易查询_还款、出入金日报-月分商户交易查询_放款、出入金日报-月分商户交易查询_还款、出入金月报-商户交易查询、出入金月报-商户汇总查询 |
| DS.payment_hw | ods.new_wallyt_finance_cms_merchant | todelete_出入金日报-日分商户交易查询、出入金双周报-商户汇总查询、出入金周报-商户汇总查询、出入金日报-日分商户交易查询_放款、出入金日报-日分商户交易查询_还款、出入金日报-月分商户交易查询_放款、出入金日报-月分商户交易查询_还款、出入金日报汇总查询、出入金月报-商户汇总查询 |
| DS.payment_hw | ods.new_wallyt_finance_fin_pay_order | 国际汇款交易统计_数据集、报表11_hour-放款表收款账户交易超额异常-Payout、报表1_hour-放款商户明细-Payout、报表1_hour-放款汇总统计-Payout、报表3_hour-放款表商户收款账户离散度-Payout、报表7_hour-放款表单笔大额交易监控明细-Payout、报表7_hour-放款表单笔大额交易监控汇总-Payout |
| DS.payment_hw | ods.new_wallyt_finance_fin_repay_order | 报表2_hour-还款商户明细-Payin、报表2_hour-还款汇总统计-Payin、报表8_hour-还款表单笔大额交易监控明细-Payin、报表8_hour-还款表单笔大额交易监控汇总-Payin |
| DS.payment_hw | ods.new_wallyt_finance_tra_mch_pay_conf_switch | 报表1-放款商户明细-Payout、报表10-还款表7日累计异常交易明细-Payin、报表10-还款表7日累计异常交易汇总-Payin、报表11-放款表收款账户交易超额异常明细-Payout、报表12-日交易时间段分布明细-Payin、报表12-日交易时间段分布汇总-Payin、报表13-日交易时间段分布明细-Payout、报表13-日交易时间段分布汇总-Payout、报表14-还款表近7日商户交易活跃度明细-Payin、报表14-还款表近7日商户交易活跃度汇总-Payin、报表15-放款表近7日商户交易活跃度明细-Payout、报表15-放款表近7日商户交易活跃度汇总-Payout、报表2-还款商户明细-Payin、报表3-放款表商户收款账户离散度-Payout、报表4-放款表收款账户统计明细-Payout、报表4-放款表收款账户统计汇总-Payout、报表5-放款交易时段统计-Payout、报表6-还款交易时段统计-Payin、报表7-放款表单笔大额交易监控-Payout、报表8-还款表单笔大额交易监控-Payin、报表9-放款表7日累计异常交易明细-Payout、报表9-放款表7日累计异常交易汇总-Payout |
| DS.payment_hw | ods.payinfo_cms_channel | 海外卡交易流水查询、海外受理机构（受理机构视角）、海外商户基础信息及交易配置查询 |
| DS.payment_hw | ods.payinfo_cms_data_currency | 海外卡交易流水查询 |
| DS.payment_hw | ods.payinfo_cms_mcc | 海外交易日结数据查询、海外商户基础信息及交易配置查询、海外商户日结明细_L1L4分类、海外行业类别表查询 |
| DS.payment_hw | ods.payinfo_cms_merchant | 刷卡失败交易新增原因统计、海外卡交易流水查询、海外商户基础信息及交易配置查询、海外商户日结明细_L1L4分类、海外运营周报分润数据-新增商户 |
| DS.payment_hw | ods.payinfo_cms_merchant_detail | 海外商户基础信息及交易配置查询 |
| DS.payment_hw | ods.payinfo_cms_sys_type | 中银卡司-账单汇总数据、海外卡交易流水查询、海外商户基础信息及交易配置查询、海外收单交易数据统计、海外收单支付通道交易统计_周、海外收单支付通道交易统计_周_hwsd、海外收单汇总交易_周、海外收单汇总交易饼图_周 |
| DS.payment_hw | ods.payinfo_tra_mch_pay_conf_switch | 海外商户基础信息及交易配置查询、海外商户开通通道（已开通）、海外商户日结明细_L1L4分类、海外行业类别表查询、海外运营周报数据 |
| DS.payment_hw | ods.payinfo_tra_pay_center | 海外交易日结数据查询、海外卡交易流水查询、海外商户基础信息及交易配置查询、海外商户开通通道（已开通）、海外行业类别表查询 |
| DS.payment_hw | ods.payinfo_tra_pay_type | 海外卡交易流水查询 |
| DS.payment_hw | ods.tng_citybus_tra_trip_order | ads_wait_result_trip_order、ads_wait_result_trip_order_d |
| DS.payment_hw | ops.record_execute_monitor_job | 前置判断条件-海外ods同步 |
| DS.payment_hw | public.execute_monitor | 海外运营周报数据前置判断条件-DBO码 |
| DS.payment_hw | wallyt_finance.ads_mch_pay_order_d | 出入金双周报-交易汇总查询、出入金双周报-商户交易查询、出入金双周报-商户汇总查询、出入金周报-交易汇总查询、出入金周报-商户交易查询、出入金周报-商户交易走势图、出入金周报-商户汇总查询、出入金日报-日分商户交易查询、出入金日报-日分商户交易查询_放款、出入金日报-日度交易查询、出入金日报-月分商户交易查询_放款、出入金日报-月度交易查询、出入金日报-月度分商户交易查询、出入金日报交易查询、出入金日报汇总查询、出入金月报-交易汇总查询、出入金月报-商户交易查询、出入金月报-商户汇总查询 |
| DS.payment_hw | wallyt_finance.ads_mch_pay_order_hour | 报表1-放款商户明细-Payout、报表1-放款汇总统计-Payout、报表13-日交易时间段分布明细-Payout、报表13-日交易时间段分布汇总-Payout、报表15-放款表近7日商户交易活跃度明细-Payout、报表15-放款表近7日商户交易活跃度汇总-Payout、报表5-放款交易时段统计-Payout |
| DS.payment_hw | wallyt_finance.ads_mch_repay_order_d | todelete_出入金日报-日分商户交易查询、出入金双周报-交易汇总查询、出入金双周报-商户交易查询、出入金双周报-商户汇总查询、出入金周报-交易汇总查询、出入金周报-商户交易查询、出入金周报-商户交易走势图、出入金周报-商户汇总查询、出入金日报-日分商户交易查询、出入金日报-日分商户交易查询_还款、出入金日报-日度交易查询、出入金日报-月分商户交易查询_还款、出入金日报-月度交易查询、出入金日报-月度分商户交易查询、出入金日报交易查询、出入金日报汇总查询、出入金月报-交易汇总查询、出入金月报-商户交易查询、出入金月报-商户汇总查询 |
| DS.payment_hw | wallyt_finance.ads_mch_repay_order_hour | 报表12-日交易时间段分布明细-Payin、报表12-日交易时间段分布汇总-Payin、报表14-还款表近7日商户交易活跃度明细-Payin、报表14-还款表近7日商户交易活跃度汇总-Payin、报表2-还款商户明细-Payin、报表2-还款汇总统计-Payin、报表6-还款交易时段统计-Payin |
| DS.payment_hw | wallyt_finance.ads_order_success_rate_d | 出入金双周报-交易汇总查询、出入金周报-交易汇总查询、出入金日报交易成功率查询、出入金月报-交易汇总查询 |
| DS.payment_hw | wallyt_finance.dwd_pay_order | 报表11-放款表收款账户交易超额异常明细-Payout、报表3-放款表商户收款账户离散度-Payout、报表4-放款表收款账户统计明细-Payout、报表4-放款表收款账户统计汇总-Payout、报表7-放款表单笔大额交易监控-Payout、报表9-放款表7日累计异常交易明细-Payout、报表9-放款表7日累计异常交易汇总-Payout |
| DS.payment_hw | wallyt_finance.dwd_repay_order | 报表10-还款表7日累计异常交易明细-Payin、报表10-还款表7日累计异常交易汇总-Payin、报表8-还款表单笔大额交易监控-Payin |
| DS.payment_hw | wallyt_finance.odsm_mch_type | 出入金日报-日分商户交易查询、出入金日报-日度交易查询、出入金日报-月度交易查询、出入金日报-月度分商户交易查询、出入金日报交易查询、出入金日报汇总查询 |

## 未取得的元数据

| 操作及资源 | CLI 错误 |
| --- | --- |
| datasource table list --id DS.BDO | NO_PERMISSION |
| datasource table list --id DS.BOC | NO_PERMISSION |
| datasource table list --id DS.payment | NO_PERMISSION |
| datasource table list --id DS.SmartbiCache | NO_PERMISSION |
| datasource table list --id DS.UAT | NO_PERMISSION |
| datasource table list --id DS.hengseng | NO_PERMISSION |
| datasource table list --id DS.hspri | NO_PERMISSION |
| datasource table list --id DS.hwcloud | NO_PERMISSION |
| datasource table list --id DS.hwcloud_new | NO_PERMISSION |
| datasource table list --id DS.hwhd | NO_PERMISSION |
| datasource table list --id DS.jingwai | NO_PERMISSION |
| datasource table list --id DS.payment_hw | NO_PERMISSION |
