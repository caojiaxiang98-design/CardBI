"""Pure aggregate observations; never extraction, commit or coverage authority.

The trusted caller supplies only accepted, deduplicated records after privacy
and source-unit validation. Original failed-attempt evidence remains untouched.
"""

from collections import defaultdict
from decimal import Decimal
import re
from typing import Any

from cardbi.contracts import BatchIdentity
from cardbi.contracts.report_additive import AdditiveMoneyTotals, AdditiveTotals
from cardbi.ingestion.card_order2.models import CardOrder2Record, TransactionStatus
from cardbi.contracts.source_security import parse_transaction_wall_time
from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMN_INDEX
from cardbi.metrics.calculations import CONSUMPTION_TYPE, evaluate_additive, sum_money
from cardbi.reporting.view_models import CHAPTER_LAYOUT

_IDS = (
    "consumption.terminal_count", "consumption.success_count", "consumption.failed_count",
    "consumption.terminal_success_rate", "consumption.failed_rate",
    "consumption.attempt_amount", "consumption.success_amount",
)
_EXPLANATION = (
    "NONFORMAL / degraded: accepted deduplicated downloaded-record observations only. "
    "Authoritative totalRows is absent; full coverage is unverified. Counts, rates and "
    "amounts describe this subset only. Source hours are unconfirmed source wall time. "
    "Original extraction failure evidence is retained; no commit or publication is claimed."
)


def _field(row: CardOrder2Record, name: str) -> str:
    return row.raw_values[CARD_ORDER2_COLUMN_INDEX[name]]


def _metrics(rows: tuple[CardOrder2Record, ...], currency: str) -> dict[str, Any]:
    eligible = tuple(r for r in rows if _field(r, "交易类型") == CONSUMPTION_TYPE)
    success = tuple(r for r in eligible if r.status is TransactionStatus.SUCCESS)
    totals = AdditiveTotals(
        (currency,), len(success), len(eligible) - len(success),
        (AdditiveMoneyTotals(currency, sum_money(tuple(r.amount for r in eligible)),
                             sum_money(tuple(r.amount for r in success))),),
    )
    values = evaluate_additive(
        totals, tuple((name, currency if name.endswith("amount") else None) for name in _IDS)
    )
    return {
        metric.metric_id: {
            "version": metric.version,
            "value": (format(metric.value, ".2f") if metric.currency else str(metric.value))
            if isinstance(metric.value, Decimal) else metric.value,
            "numerator": str(metric.numerator) if isinstance(metric.numerator, Decimal)
            else metric.numerator,
            "denominator": metric.denominator,
            "currency": metric.currency,
            "state": "unavailable" if metric.value is None else "degraded",
            "reason_codes": list(metric.reason_codes) + ["COVERAGE_UNVERIFIED"],
        }
        for metric in values
    }


def _summary(rows: tuple[CardOrder2Record, ...], currency: str) -> dict[str, Any]:
    groups: dict[str, Any] = {}
    fields = {
        "payment_channel": "支付通道id", "card_type": "卡类型", "3ds_tag": "3DS交易标签",
        "raw_failure_code": "支付通道响应码", "BIN6": "卡号前六位", "merchant": "商户号",
        "source_hour": None,
    }
    for dimension, field in fields.items():
        members: dict[str, list[CardOrder2Record]] = defaultdict(list)
        for row in rows:
            if _field(row, "交易类型") != CONSUMPTION_TYPE:
                continue
            if dimension == "raw_failure_code" and row.status is not TransactionStatus.FAILED:
                continue
            wall = parse_transaction_wall_time(row.transaction_time_text)
            assert wall is not None  # Validated before aggregation.
            key = str(wall.hour) \
                if field is None else _field(row, field)
            if dimension == "BIN6" and re.fullmatch(r"[0-9]{6}", key) is None:
                key = "unknown"
            if dimension == "merchant" and (not key.strip() or key == "unknown"):
                continue
            members[key or "unknown"].append(row)
        groups[dimension] = [
            {"key": key, "name": key, "metrics": _metrics(tuple(members[key]), currency)}
            for key in sorted(members)
        ]
    return {"state": "degraded", "metrics": _metrics(rows, currency), "groups": groups}


def build_observed_report(
    records: tuple[CardOrder2Record, ...], batch: BatchIdentity, *,
    raw_sha256: str, attempt_id: str, raw_count: int, duplicate_count: int,
    conflict_count: int, quarantined_count: int,
) -> dict[str, Any]:
    """Return JSON-safe observations and precomputed currency/channel slices.

    Classification counts describe all file records, including excluded records.
    They never attest an authoritative source total. No files or services accessed.
    """
    counts = (raw_count, duplicate_count, conflict_count, quarantined_count)
    if (type(records) is not tuple or any(type(n) is not int or n < 0 for n in counts)
            or raw_count != len(records) + sum(counts[1:])
            or not isinstance(raw_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", raw_sha256) is None
            or not isinstance(attempt_id, str)
            or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", attempt_id) is None):
        raise ValueError("INVALID_OBSERVED_REPORT_INPUT")
    seen: set[str] = set()
    for row in records:
        wall = parse_transaction_wall_time(row.transaction_time_text)
        if (not isinstance(row, CardOrder2Record) or not row.system_trace_no.strip()
                or row.system_trace_no in seen or row.institution_id != batch.institution_id
                or wall is None or wall.date() != batch.business_date
                or row.status not in (TransactionStatus.SUCCESS, TransactionStatus.FAILED)):
            raise ValueError("INVALID_OBSERVED_REPORT_INPUT")
        seen.add(row.system_trace_no)
    by_currency: dict[str, Any] = {}
    slices: dict[str, Any] = {}
    for currency in sorted({row.currency for row in records}):
        rows = tuple(row for row in records if row.currency == currency)
        by_currency[currency] = _summary(rows, currency)
        slices[currency] = {
            channel: _summary(tuple(r for r in rows if _field(r, "支付通道id") == channel), currency)
            for channel in sorted({_field(r, "支付通道id") for r in rows})
        }
    supported = {"overview", "card-brand", "3ds-tags", "merchant",
                 "bin6", "raw-failure-code", "source-hour"}
    return {
        "schema": "cardbi.observed-report", "version": "v1", "nonformal": True,
        "state": "degraded", "coverage": "unverified", "authoritative_total": None,
        "explanation": _EXPLANATION,
        "provenance": {"raw_sha256": raw_sha256, "attempt_id": attempt_id,
                       "source": batch.source_resource_id, "institution_id": batch.institution_id,
                       "business_date": batch.business_date.isoformat()},
        "quality": {"raw_count": raw_count, "accepted_count": len(records),
                    "duplicate_count": duplicate_count, "conflict_count": conflict_count,
                    "quarantined_count": quarantined_count},
        "by_currency": by_currency, "slices": slices,
        "chapters": [{"number": n, "title": title, "modules": list(modules)}
                     for n, title, modules in CHAPTER_LAYOUT],
        "modules": {module: {"state": "degraded" if module in supported else "unavailable",
                             "reason": "OBSERVED_SUBSET_ONLY" if module in supported
                             else "REQUIRED_EVIDENCE_UNAVAILABLE"}
                    for _, _, modules in CHAPTER_LAYOUT for module in modules},
    }
