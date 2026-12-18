"""Strict field parsing for the card-order source."""

from cardbi.contracts.source_security import parse_transaction_time as parse_transaction_time
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re

from cardbi.ingestion.card_order2.models import (
    CardOrder2Record,
    RowIssue,
    RowIssueCode,
    TimePrecision,
    TransactionStatus,
)
from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMNS, CARD_ORDER2_COLUMN_INDEX

_MONEY_PATTERN = re.compile(r"^(?:0|(?:\d{1,63}|\d{1,3}(?:,\d{3}){1,20})\.\d{2})$")
_CURRENCY_PATTERN = re.compile(r"^[A-Z]{3}$")


def canonical_row_digest(values: tuple[str, ...]) -> str:
    payload = json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _parse_money(value: str) -> Decimal | None:
    if _MONEY_PATTERN.fullmatch(value) is None:
        return None
    try:
        parsed = Decimal(value.replace(",", ""))
    except InvalidOperation:
        return None
    if not parsed.is_finite() or parsed < 0:
        return None
    if value == "0":
        return Decimal("0.00")
    if parsed.as_tuple().exponent != -2:
        return None
    return parsed


def parse_card_order2_row(row_number: int, values: tuple[str, ...]) -> CardOrder2Record | RowIssue:
    if len(values) != len(CARD_ORDER2_COLUMNS):
        return RowIssue(row_number, RowIssueCode.INVALID_ROW_WIDTH)
    time_text = values[CARD_ORDER2_COLUMN_INDEX["交易时间"]]
    transaction_time = parse_transaction_time(time_text)
    if transaction_time is None:
        return RowIssue(row_number, RowIssueCode.INVALID_TRANSACTION_TIME)
    trace = values[CARD_ORDER2_COLUMN_INDEX["系统流水号"]]
    if not trace:
        return RowIssue(row_number, RowIssueCode.MISSING_CANDIDATE_KEY)
    currency = values[CARD_ORDER2_COLUMN_INDEX["商户币种"]]
    if _CURRENCY_PATTERN.fullmatch(currency) is None:
        return RowIssue(row_number, RowIssueCode.INVALID_CURRENCY)
    amount_text = values[CARD_ORDER2_COLUMN_INDEX["交易金额"]]
    fee_text = values[CARD_ORDER2_COLUMN_INDEX["3DS费用"]]
    amount = _parse_money(amount_text)
    fee = _parse_money(fee_text)
    if amount is None or fee is None:
        return RowIssue(row_number, RowIssueCode.INVALID_MONEY)
    try:
        status = TransactionStatus(values[CARD_ORDER2_COLUMN_INDEX["交易状态"]])
    except ValueError:
        return RowIssue(row_number, RowIssueCode.UNKNOWN_TRANSACTION_STATUS)
    return CardOrder2Record(
        row_number=row_number,
        raw_values=values,
        transaction_time_text=time_text,
        transaction_time_utc=transaction_time,
        time_precision=TimePrecision.SECOND if time_text.count(":") == 2 else TimePrecision.MINUTE,
        system_trace_no=trace,
        institution_id=values[CARD_ORDER2_COLUMN_INDEX["机构编号"]],
        currency=currency,
        amount_text=amount_text,
        amount=amount,
        status=status,
        three_ds_fee_text=fee_text,
        three_ds_fee=fee,
        canonical_digest=canonical_row_digest(values),
    )
