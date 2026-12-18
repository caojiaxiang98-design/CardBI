from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal

from cardbi.contracts import BatchIdentity
from cardbi.ingestion.card_order2.deduplication import RowClassification, classify_rows
from cardbi.ingestion.card_order2.models import (
    CardOrder2Record,
    RowIssue,
    RowIssueCode,
    TimePrecision,
    TransactionStatus,
)


SYNTHETIC_CREDENTIAL = "sensitive-" + "x" * 100_000

BATCH = BatchIdentity("source", "inst", date(2026, 8, 1))


def record(row: int = 2, trace: str = "trace", digest: str = "a" * 64) -> CardOrder2Record:
    return CardOrder2Record(
        row,
        tuple("" for _ in range(29)),
        "2026/8/1 0:46",
        datetime(2026, 7, 31, 16, 46, tzinfo=timezone.utc),
        TimePrecision.MINUTE,
        trace,
        "inst",
        "PHP",
        "1.00",
        Decimal("1.00"),
        TransactionStatus.SUCCESS,
        "0",
        Decimal("0.00"),
        digest,
    )


def test_same_key_and_content_accepts_one_then_duplicate() -> None:
    result = classify_rows(BATCH, (record(), record(3)))
    assert [item.classification for item in result.rows] == [
        RowClassification.ACCEPTED,
        RowClassification.DUPLICATE,
    ]
    assert result.accepted_count == 1
    assert result.duplicate_count == 1


def test_mixed_duplicates_and_conflict_marks_whole_group_conflict() -> None:
    result = classify_rows(BATCH, (record(), record(3), record(4, digest="b" * 64)))
    assert all(item.classification is RowClassification.CONFLICT for item in result.rows)
    assert result.conflict_count == 3
    assert result.accepted_count == result.duplicate_count == 0
    assert not result.is_committable


def test_classification_retains_every_typed_record_for_persistence() -> None:
    result = classify_rows(BATCH, (record(2, "key", "a" * 64), record(3, "key", "b" * 64)))
    assert [item.row_number for item in result.parsed_records] == [2, 3]
    assert all(item.classification is RowClassification.CONFLICT for item in result.rows)
    assert "parsed_records" not in repr(result)


def test_issue_is_quarantined_without_value() -> None:
    result = classify_rows(BATCH, (RowIssue(2, RowIssueCode.INVALID_MONEY),))
    assert result.rows[0].classification is RowClassification.QUARANTINED
    assert result.rows[0].canonical_digest is None
    assert result.quarantined_count == 1


def test_output_is_deterministic_for_reordered_independent_keys() -> None:
    first = classify_rows(BATCH, (record(5, "z"), record(2, "a")))
    second = classify_rows(BATCH, (record(2, "a"), record(5, "z")))
    assert first.rows == second.rows
    assert first.accepted_records == second.accepted_records


def test_classification_repr_does_not_recurse_into_accepted_records() -> None:
    secret = SYNTHETIC_CREDENTIAL
    result = classify_rows(BATCH, (replace(record(), raw_values=(secret,) * 29),))
    assert secret not in repr(result)
    assert "accepted_records" not in repr(result)
    assert "parsed_records" not in repr(result)


def test_ten_thousand_duplicate_rows_classify_deterministically() -> None:
    result = classify_rows(BATCH, tuple(record(row=index + 2) for index in range(10_000)))
    assert result.accepted_count == 1
    assert result.duplicate_count == 9_999


def test_ten_thousand_unique_long_keys_classify_without_collision() -> None:
    rows = tuple(
        record(row=index + 2, trace=f"trace-{index}-" + "x" * 1_000) for index in range(10_000)
    )
    result = classify_rows(BATCH, rows)
    assert result.accepted_count == 10_000
    assert result.duplicate_count == result.conflict_count == result.quarantined_count == 0
