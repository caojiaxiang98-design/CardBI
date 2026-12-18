"""Versioned source schema for ``刷卡交易订单2``."""

from types import MappingProxyType
from typing import Final, Mapping

CARD_ORDER2_COLUMNS: Final[tuple[str, ...]] = (
    "交易时间",
    "系统流水号",
    "系统参考号",
    "第三方订单号",
    "机构编号",
    "机构名称",
    "支付通道id",
    "支付通道名称",
    "支付类型id",
    "支付类型名称",
    "所属渠道id",
    "所属渠道",
    "商户号",
    "商户名称",
    "交易类型",
    "卡类型",
    "商户币种",
    "交易金额",
    "交易状态",
    "授权码",
    "卡号前六位",
    "卡号",
    "金额区间",
    "3DS费用",
    "3DS交易标签",
    "支付通道响应码",
    "响应信息描述",
    "风控响应码",
    "风控响应描述信息",
)
CARD_ORDER2_COLUMN_INDEX: Final[Mapping[str, int]] = MappingProxyType(
    {name: index for index, name in enumerate(CARD_ORDER2_COLUMNS)}
)
CARD_ORDER2_SCHEMA_VERSION: Final = "card_order2.v1"
CARD_ORDER2_PARSER_VERSION: Final = "card_order2.parser.v2"
CARD_ORDER2_DEDUP_VERSION: Final = "card_order2.dedup.v1"


class CardOrder2SchemaError(ValueError):
    """Raised without echoing rejected source columns."""


def validate_card_order2_columns(columns: tuple[str, ...]) -> None:
    """Require the exact version-one column names and order."""
    if type(columns) is not tuple or columns != CARD_ORDER2_COLUMNS:
        raise CardOrder2SchemaError("card_order2.v1 columns do not match")
