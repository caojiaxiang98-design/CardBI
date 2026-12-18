"""Shared consumption metrics and daily-average comparison formulas."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

PAY_TYPES = {"PAY", "消费"}
SUCCESS = {"成功", "SUCCESS"}
FAILURE = {"失败", "FAILED"}


@dataclass(frozen=True)
class PaymentGroup:
    day: date
    channel: str
    currency: str
    kind: str | None
    status: str | None
    n: int
    amount: Decimal | None
    known_amounts: int
    merchant_id: str | None = None
    merchant_name: str | None = None
    response: str | None = None
    three_ds: str | None = None
    bin6: str | None = None
    card_type: str | None = None
    trade_hour: str | None = None
    amount_bucket: str | None = None


@dataclass
class Totals:
    total: int = 0
    success: int = 0
    failure: int = 0
    amount: Decimal = Decimal("0")
    known_amounts: int = 0

    @property
    def other(self) -> int:
        return self.total - self.success - self.failure

    @property
    def rate(self) -> Decimal | None:
        return Decimal(self.success) * 100 / self.total if self.total else None


def summarize_payments(rows: Iterable[PaymentGroup]) -> dict[str, Totals]:
    totals: dict[str, Totals] = {}
    for row in rows:
        if row.kind not in PAY_TYPES:
            continue
        slot = totals.setdefault(row.currency, Totals())
        slot.total += row.n
        if row.status in SUCCESS:
            slot.success += row.n
            if row.amount is not None:
                slot.amount += row.amount
            slot.known_amounts += row.known_amounts
        elif row.status in FAILURE:
            slot.failure += row.n
    return totals


def money(value: Any) -> str:
    return "—" if value is None else f"{Decimal(str(value)):,.2f}"


def percentage(value: Decimal | None) -> str:
    return "—" if value is None else f"{value:.2f}%"


def result_cells(s: Totals) -> list[str]:
    amount = money(s.amount) if s.known_amounts == s.success else "—"
    return [f"{s.total:,}", f"{s.success:,}", f"{s.failure:,}", f"{s.other:,}",
            percentage(s.rate), amount]


def ratio(numerator: int | Decimal | None, denominator: int | Decimal | None) -> Decimal | None:
    if numerator is None or denominator is None or denominator <= 0:
        return None
    return Decimal(numerator) * 100 / Decimal(denominator)


def daily_change(current: int | Decimal, current_days: int, baseline: int | Decimal,
                 baseline_days: int, complete: bool) -> Decimal | None:
    if not complete or current_days <= 0 or baseline_days <= 0 or baseline <= 0:
        return None
    return (Decimal(current) / current_days / (Decimal(baseline) / baseline_days) - 1) * 100


def percentage_points(current: Decimal | None, baseline: Decimal | None) -> Decimal | None:
    return None if current is None or baseline is None else current - baseline


@dataclass(frozen=True)
class SummaryEventTotal:
    """A source-projected measure, never an order-linked event or a cohort rate."""

    currency: str
    kind: str
    source_rows: int
    known_count: int | None
    known_amount: Decimal | None
    count_null_rows: int
    amount_null_rows: int
    count_zero_rows: int
    amount_zero_rows: int

    @property
    def complete(self) -> bool:
        return (self.currency != '币种缺失' and self.count_null_rows == 0
                and self.amount_null_rows == 0)


def summarize_merchant_events(rows: Iterable[Mapping[str, Any]]) -> list[SummaryEventTotal]:
    """Sum accepted source rows as a multiset, retaining null/zero field quality."""
    grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for row in rows:
        for kind in ('chargeback', 'fraud'):
            grouped.setdefault((row['currency'] or '币种缺失', kind), []).append(row)
    result = []
    for (currency, kind), items in sorted(grouped.items()):
        counts = [int(r[kind+'_count']) for r in items if r[kind+'_count'] is not None]
        amounts = [Decimal(str(r[kind+'_amount'])) for r in items if r[kind+'_amount'] is not None]
        result.append(SummaryEventTotal(currency, kind, len(items),
            sum(counts) if counts else None, sum(amounts, Decimal('0')) if amounts else None,
            len(items)-len(counts), len(items)-len(amounts), counts.count(0), amounts.count(Decimal('0'))))
    return result


