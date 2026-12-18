"""Fixed presentation names; never definitions, mappings, or metric arithmetic."""

CHART_LABELS = {
    "chartDay": "日度交易趋势",
    "chartHistAmt": "历史成功金额对比",
    "chartHistRate": "历史成功率对比",
    "chartGrpAmt": "卡类型成功金额",
    "chartGrpPie": "卡类型占比",
    "chartGrpRate": "卡类型成功率",
    "chartMerch": "商户交易排名",
    "chartCountry": "BIN6 排名（非国家）",
    "chartIssuer": "发卡行交易排名",
    "chartIssuerAvg": "发卡行平均金额",
    "chartIssuerHour": "发卡行交易时段",
    "chartFailPie": "原始失败响应码占比",
    "chartFailBar": "失败响应码 TopN",
    "chartHour": "24小时交易分布",
    "chartAmtBucket": "分币种成功金额区间",
}
MODULE_LABELS = {
    "overview": "整体交易概览",
    "daily": "每日交易",
    "card-payment": "卡类型与原始支付类型",
    "period-comparison": "历史同期对比",
    "fraud-trace": "欺诈事件追溯",
    "chargeback-events": "独立拒付事件",
    "business-shape": "交易结构对比",
    "card-brand": "卡类型分析",
    "3ds-tags": "3DS 标签分析",
    "wallet": "钱包分析",
    "merchant": "商户交易排名（最多10项）",
    "bin6": "BIN6 排名（最多10项）",
    "masked-group-observation": "脱敏卡组观察",
    "issuer": "发卡行分析",
    "raw-failure-code": "原始失败响应码（最多10项）",
    "confirmed-failure-category": "失败原因分类",
    "source-hour": "交易时段",
    "currency-amount-buckets": "分币种金额区间",
    "conclusions": "统计结论",
}
METRIC_LABELS = {
    "consumption.terminal_count": "消费交易笔数",
    "consumption.success_count": "成功交易笔数",
    "consumption.failed_count": "失败交易笔数",
    "consumption.terminal_success_rate": "消费成功率",
    "consumption.failed_rate": "消费失败率",
    "consumption.attempt_amount": "交易尝试金额",
    "consumption.success_amount": "成功金额",
    "source.raw_count": "来源原始行数",
    "source.parsed_count": "解析行数",
    "source.accepted_count": "已验证去重行数",
    "source.duplicate_ratio": "来源重复比例",
    "source.conflict_count": "冲突行数",
    "source.quarantined_count": "隔离行数",
    "source.field_completeness": "字段完整度",
    "dimension.share": "消费交易占比",
    "response.description_coverage": "响应描述覆盖率",
    "card_group.observed_count": "观察到的脱敏卡组数",
}
FIELD_LABELS = {
    "business_date": "业务日期",
    "institution_id": "机构编号",
    "merchant_id": "商户号",
    "card_type": "卡类型",
    "payment_type_id": "原始支付类型编号",
    "three_ds_tag": "3DS 标签",
    "bin6": "BIN6",
    "response_code": "原始响应码",
    "source_hour": "交易小时",
    "currency": "币种",
    "bucket_label": "金额区间",
    "period": "统计期间",
    "payment_channel_id": "支付通道编号",
    "owning_channel_id": "所属渠道编号",
}


def chart_label(value: str) -> str:
    return CHART_LABELS.get(value, "统计图表")


def module_label(value: str) -> str:
    return MODULE_LABELS.get(value, "统计模块")


def metric_label(value: str) -> str:
    return METRIC_LABELS.get(value, "未命名指标")


def field_label(value: str) -> str:
    return FIELD_LABELS.get(value, "统计维度")
