"""Immutable values emitted by card-order parsing."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum


class TransactionStatus(StrEnum):
    SUCCESS = "成功"
    FAILED = "失败"


class TimePrecision(StrEnum):
    MINUTE = "minute"
    SECOND = "second"


class RowIssueCode(StrEnum):
    INVALID_ROW_WIDTH = "INVALID_ROW_WIDTH"
    INVALID_TRANSACTION_TIME = "INVALID_TRANSACTION_TIME"
    INVALID_MONEY = "INVALID_MONEY"
    INVALID_CURRENCY = "INVALID_CURRENCY"
    UNKNOWN_TRANSACTION_STATUS = "UNKNOWN_TRANSACTION_STATUS"
    MISSING_CANDIDATE_KEY = "MISSING_CANDIDATE_KEY"


@dataclass(frozen=True, slots=True)
class RowIssue:
    row_number: int
    code: RowIssueCode


@dataclass(frozen=True, slots=True, repr=False)
class CardOrder2Record:
    row_number: int
    raw_values: tuple[str, ...]
    transaction_time_text: str
    transaction_time_utc: datetime
    time_precision: TimePrecision
    system_trace_no: str
    institution_id: str
    currency: str
    amount_text: str
    amount: Decimal
    status: TransactionStatus
    three_ds_fee_text: str
    three_ds_fee: Decimal
    canonical_digest: str

    def __repr__(self) -> str:
        return (
            "CardOrder2Record("
            f"row_number={self.row_number}, status={self.status!r}, "
            f"currency={self.currency!r}, time_precision={self.time_precision!r})"
        )
