"""Eight-chapter public report contract; execution is deferred."""

from cardbi.reporting.view_models import CHAPTER_LAYOUT


def test_eight_chapters_preserve_sample_architecture() -> None:
    assert CHAPTER_LAYOUT == (
        (1, "总体汇总", ("overview", "daily", "card-payment")),
        (
            2,
            "历史对比",
            ("period-comparison", "fraud-trace", "chargeback-events", "business-shape"),
        ),
        (3, "卡组细分", ("card-brand", "3ds-tags", "wallet")),
        (4, "商户与脱敏卡组行为", ("merchant", "bin6", "masked-group-observation")),
        (5, "发卡行", ("issuer",)),
        (6, "失败原因", ("raw-failure-code", "confirmed-failure-category")),
        (7, "时段和金额", ("source-hour", "currency-amount-buckets")),
        (8, "数据结论", ("conclusions",)),
    )
    module_ids = tuple(module for _, _, modules in CHAPTER_LAYOUT for module in modules)
    assert len(module_ids) == len(set(module_ids))
