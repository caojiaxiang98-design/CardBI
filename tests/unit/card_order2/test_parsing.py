from decimal import Decimal

import pytest

from cardbi.ingestion.card_order2.models import (
    CardOrder2Record,
    RowIssue,
    RowIssueCode,
    TimePrecision,
    TransactionStatus,
)
from cardbi.ingestion.card_order2.parsing import parse_card_order2_row
from cardbi.ingestion.card_order2.schema import (
    CARD_ORDER2_COLUMNS,
    CARD_ORDER2_COLUMN_INDEX,
    CARD_ORDER2_PARSER_VERSION,
)


SYNTHETIC_CREDENTIAL = "sensitive-" + "x" * 100_000


def synthetic_row(**updates: str) -> tuple[str, ...]:
    values = [f"synthetic-{index}" for index in range(len(CARD_ORDER2_COLUMNS))]
    defaults = {
        "交易时间": "2026/8/1 0:46",
        "系统流水号": "synthetic-trace-0001",
        "机构编号": "institution-synthetic-a",
        "商户币种": "PHP",
        "交易金额": "4,682.88",
        "交易状态": "成功",
        "授权码": "",
        "卡号前六位": "411111",
        "卡号": "411111******1111",
        "3DS费用": "0",
    }
    defaults.update(updates)
    for name, value in defaults.items():
        values[CARD_ORDER2_COLUMN_INDEX[name]] = value
    return tuple(values)


def test_parses_confirmed_time_money_currency_and_status() -> None:
    result = parse_card_order2_row(2, synthetic_row())
    assert isinstance(result, CardOrder2Record)
    assert result.transaction_time_utc.isoformat() == "2026-07-31T16:46:00+00:00"
    assert result.time_precision is TimePrecision.MINUTE
    assert result.amount == Decimal("4682.88")
    assert result.three_ds_fee == Decimal("0.00")
    assert result.currency == "PHP"
    assert result.status is TransactionStatus.SUCCESS
    assert result.system_trace_no == "synthetic-trace-0001"


def test_money_accepts_mysql_decimal_65_2_maximum() -> None:
    value = "9" * 63 + ".99"
    result = parse_card_order2_row(2, synthetic_row(**{"交易金额": value}))
    assert isinstance(result, CardOrder2Record)
    assert result.amount == Decimal(value)


def test_money_rejects_more_than_63_integer_digits_safely() -> None:
    value = "9" * 64 + ".00"
    result = parse_card_order2_row(2, synthetic_row(**{"交易金额": value}))
    assert result == RowIssue(2, RowIssueCode.INVALID_MONEY)
    assert value not in repr(result)


def test_parser_rule_version_is_incremented_for_money_bound() -> None:
    assert CARD_ORDER2_PARSER_VERSION == "card_order2.parser.v2"


@pytest.mark.parametrize("value", ["2026/8/1 0:46:01", "2026-08-01T00:46", " 2026/8/1 0:46", ""])
def test_invalid_time_returns_safe_issue(value: str) -> None:
    result = parse_card_order2_row(2, synthetic_row(**{"交易时间": value}))
    assert result == RowIssue(2, RowIssueCode.INVALID_TRANSACTION_TIME)
    if value:
        assert value not in repr(result)


@pytest.mark.parametrize(
    "value", ["-1.00", "1.2", "1.234", "1,00.00", "NaN", "Infinity", "1E3", "", "9" * 10_000]
)
def test_invalid_money_returns_safe_issue(value: str) -> None:
    result = parse_card_order2_row(2, synthetic_row(**{"交易金额": value}))
    assert result == RowIssue(2, RowIssueCode.INVALID_MONEY)
    if value:
        assert value not in repr(result)


@pytest.mark.parametrize(
    ("column", "value", "code"),
    [
        ("商户币种", "php", RowIssueCode.INVALID_CURRENCY),
        ("交易状态", "处理中", RowIssueCode.UNKNOWN_TRANSACTION_STATUS),
        ("系统流水号", "", RowIssueCode.MISSING_CANDIDATE_KEY),
    ],
)
def test_invalid_fields_return_safe_issue(column: str, value: str, code: RowIssueCode) -> None:
    assert parse_card_order2_row(2, synthetic_row(**{column: value})) == RowIssue(2, code)


@pytest.mark.parametrize("width", [28, 30])
def test_invalid_row_width_returns_safe_issue(width: int) -> None:
    assert parse_card_order2_row(2, tuple("x" for _ in range(width))) == RowIssue(
        2, RowIssueCode.INVALID_ROW_WIDTH
    )


def test_failed_status_is_supported() -> None:
    result = parse_card_order2_row(2, synthetic_row(**{"交易状态": "失败"}))
    assert isinstance(result, CardOrder2Record)
    assert result.status is TransactionStatus.FAILED


@pytest.mark.parametrize("value", ["1991/4/14 2:30", "1991/9/15 1:30"])
def test_rejects_nonexistent_or_ambiguous_china_local_time(value: str) -> None:
    assert parse_card_order2_row(2, synthetic_row(**{"交易时间": value})) == RowIssue(
        2, RowIssueCode.INVALID_TRANSACTION_TIME
    )


def test_record_repr_never_contains_sensitive_raw_values() -> None:
    secret = SYNTHETIC_CREDENTIAL
    result = parse_card_order2_row(
        2, synthetic_row(**{"第三方订单号": secret, "商户名称": "secret-merchant"})
    )
    assert isinstance(result, CardOrder2Record)
    rendered = repr(result)
    assert secret not in rendered
    assert "secret-merchant" not in rendered
    assert "raw_values" not in rendered
