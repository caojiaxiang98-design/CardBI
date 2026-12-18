"""Batch-level validation and security gates."""

from cardbi.contracts.source_security import contains_prohibited_pan as contains_prohibited_pan
import csv
from enum import StrEnum
from pathlib import Path
from zoneinfo import ZoneInfo

from cardbi.contracts import BatchIdentity
from cardbi.ingestion.card_order2.controls import SourceRowControls
from cardbi.ingestion.card_order2.models import CardOrder2Record
from cardbi.ingestion.card_order2.parsing import parse_transaction_time
from cardbi.ingestion.card_order2.schema import (
    CARD_ORDER2_COLUMNS,
    CARD_ORDER2_COLUMN_INDEX,
    CardOrder2SchemaError,
    validate_card_order2_columns,
)

_CHINA = ZoneInfo("Asia/Shanghai")


class BatchRejectionCode(StrEnum):
    SCHEMA_DRIFT = "SCHEMA_DRIFT"
    INVALID_CSV = "INVALID_CSV"
    TRUNCATED_BATCH = "TRUNCATED_BATCH"
    INSTITUTION_MISMATCH = "INSTITUTION_MISMATCH"
    BUSINESS_DATE_MISMATCH = "BUSINESS_DATE_MISMATCH"
    PROHIBITED_CARD_DATA = "PROHIBITED_CARD_DATA"


class CardOrder2BatchRejected(ValueError):
    def __init__(self, code: BatchRejectionCode) -> None:
        self.code = code
        super().__init__(code.value)


def validate_row_controls(
    controls: SourceRowControls, manifest_rows: int, parsed_rows: int
) -> None:
    if not controls.returned_rows == controls.total_rows == manifest_rows == parsed_rows:
        raise CardOrder2BatchRejected(BatchRejectionCode.TRUNCATED_BATCH)


def read_card_order2_csv(path: Path) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
    try:
        with path.open("r", encoding="utf-8", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            header = tuple(next(reader))
            validate_card_order2_columns(header)
            rows = tuple(tuple(row) for row in reader)
        if any(len(row) != len(CARD_ORDER2_COLUMNS) for row in rows):
            raise CardOrder2BatchRejected(BatchRejectionCode.INVALID_CSV)
        return header, rows
    except CardOrder2SchemaError as error:
        raise CardOrder2BatchRejected(BatchRejectionCode.SCHEMA_DRIFT) from error
    except CardOrder2BatchRejected:
        raise
    except (OSError, UnicodeError, csv.Error, StopIteration) as error:
        raise CardOrder2BatchRejected(BatchRejectionCode.INVALID_CSV) from error


def validate_batch_coverage(batch: BatchIdentity, records: tuple[CardOrder2Record, ...]) -> None:
    for record in records:
        if record.institution_id != batch.institution_id:
            raise CardOrder2BatchRejected(BatchRejectionCode.INSTITUTION_MISMATCH)
        if record.transaction_time_utc.astimezone(_CHINA).date() != batch.business_date:
            raise CardOrder2BatchRejected(BatchRejectionCode.BUSINESS_DATE_MISMATCH)


def validate_no_prohibited_pan(records: tuple[CardOrder2Record, ...]) -> None:
    index = CARD_ORDER2_COLUMN_INDEX["卡号"]
    if any(contains_prohibited_pan(record.raw_values[index]) for record in records):
        raise CardOrder2BatchRejected(BatchRejectionCode.PROHIBITED_CARD_DATA)


def validate_raw_batch_hard_gates(batch: BatchIdentity, rows: tuple[tuple[str, ...], ...]) -> None:
    """Apply security and batch identity gates before lossy row parsing."""
    pan_index = CARD_ORDER2_COLUMN_INDEX["卡号"]
    institution_index = CARD_ORDER2_COLUMN_INDEX["机构编号"]
    time_index = CARD_ORDER2_COLUMN_INDEX["交易时间"]
    if any(contains_prohibited_pan(row[pan_index]) for row in rows):
        raise CardOrder2BatchRejected(BatchRejectionCode.PROHIBITED_CARD_DATA)
    if any(row[institution_index] != batch.institution_id for row in rows):
        raise CardOrder2BatchRejected(BatchRejectionCode.INSTITUTION_MISMATCH)
    for row in rows:
        parsed_time = parse_transaction_time(row[time_index])
        if parsed_time is not None and parsed_time.astimezone(_CHINA).date() != batch.business_date:
            raise CardOrder2BatchRejected(BatchRejectionCode.BUSINESS_DATE_MISMATCH)
