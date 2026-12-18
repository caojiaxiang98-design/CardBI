from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from cardbi.contracts import BatchIdentity
from cardbi.ingestion.card_order2.controls import SourceRowControls
from cardbi.ingestion.card_order2.models import CardOrder2Record, TimePrecision, TransactionStatus
from cardbi.ingestion.card_order2.validation import (
    BatchRejectionCode,
    CardOrder2BatchRejected,
    contains_prohibited_pan,
    read_card_order2_csv,
    validate_batch_coverage,
    validate_no_prohibited_pan,
    validate_row_controls,
)


def record() -> CardOrder2Record:
    values = tuple("" for _ in range(29))
    return CardOrder2Record(
        2,
        values,
        "2026/8/1 0:46",
        datetime(2026, 7, 31, 16, 46, tzinfo=timezone.utc),
        TimePrecision.MINUTE,
        "trace",
        "inst",
        "PHP",
        "1.00",
        Decimal("1.00"),
        TransactionStatus.SUCCESS,
        "0",
        Decimal("0.00"),
        "a" * 64,
    )


def test_rejects_truncated_counts() -> None:
    with pytest.raises(CardOrder2BatchRejected) as exc:
        validate_row_controls(SourceRowControls(1000, 37069), 1000, 1000)
    assert exc.value.code is BatchRejectionCode.TRUNCATED_BATCH


def test_zero_counts_are_valid() -> None:
    validate_row_controls(SourceRowControls(0, 0), 0, 0)


def test_rejects_institution_and_date_mismatch() -> None:
    batch = BatchIdentity("source", "inst", date(2026, 8, 1))
    for item in (
        replace(record(), institution_id="other"),
        replace(record(), transaction_time_utc=datetime(2026, 8, 1, 16, tzinfo=timezone.utc)),
    ):
        with pytest.raises(CardOrder2BatchRejected):
            validate_batch_coverage(batch, (item,))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("411111" + "1111111111", True),
        ("4111 1111 " + "1111 1111", True),
        ("4111-1111-" + "1111-1111", True),
        ("411111******1111", False),
        ("411111111111111x", False),
        ("41111111111111111111", False),
        ("", False),
    ],
)
def test_detects_only_full_pan(value: str, expected: bool) -> None:
    assert contains_prohibited_pan(value) is expected


def test_pan_rejection_does_not_echo_value() -> None:
    values = list(record().raw_values)
    values[21] = "411111" + "1111111111"
    with pytest.raises(CardOrder2BatchRejected) as exc:
        validate_no_prohibited_pan((replace(record(), raw_values=tuple(values)),))
    assert str(exc.value) == "PROHIBITED_CARD_DATA"


def test_csv_width_mismatch_is_rejected_without_path(tmp_path: Path) -> None:
    path = tmp_path / "secret.csv"
    path.write_text("a,b\n1\n", encoding="utf-8")
    with pytest.raises(CardOrder2BatchRejected) as exc:
        read_card_order2_csv(path)
    assert str(path) not in str(exc.value)
