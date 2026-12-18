"""Offline ingestion contracts for the card-order source."""

from cardbi.ingestion.card_order2.controls import (
    SourceRowControls,
    SourceRowControlsError,
    read_source_row_controls,
)
from cardbi.ingestion.card_order2.deduplication import (
    ClassificationResult,
    ClassifiedRow,
    RowClassification,
    classify_rows,
)
from cardbi.ingestion.card_order2.input_version import (
    InputVersionCandidate,
    InputVersionUnavailable,
    build_input_version_candidate,
)
from cardbi.ingestion.card_order2.models import (
    CardOrder2Record,
    RowIssue,
    RowIssueCode,
    TimePrecision,
    TransactionStatus,
)
from cardbi.ingestion.card_order2.parsing import canonical_row_digest, parse_card_order2_row
from cardbi.ingestion.card_order2.pipeline import (
    CardOrder2IngestionResult,
    ingest_verified_card_order2,
)
from cardbi.ingestion.card_order2.schema import (
    CARD_ORDER2_COLUMNS,
    CARD_ORDER2_DEDUP_VERSION,
    CARD_ORDER2_PARSER_VERSION,
    CARD_ORDER2_SCHEMA_VERSION,
    CardOrder2SchemaError,
    validate_card_order2_columns,
)
from cardbi.ingestion.card_order2.validation import (
    BatchRejectionCode,
    CardOrder2BatchRejected,
    read_card_order2_csv,
    validate_batch_coverage,
    validate_no_prohibited_pan,
    validate_raw_batch_hard_gates,
    validate_row_controls,
)

__all__ = [
    "CARD_ORDER2_COLUMNS",
    "CARD_ORDER2_DEDUP_VERSION",
    "CARD_ORDER2_PARSER_VERSION",
    "CARD_ORDER2_SCHEMA_VERSION",
    "CardOrder2SchemaError",
    "ClassificationResult",
    "ClassifiedRow",
    "CardOrder2Record",
    "CardOrder2IngestionResult",
    "CardOrder2BatchRejected",
    "BatchRejectionCode",
    "InputVersionCandidate",
    "InputVersionUnavailable",
    "RowIssue",
    "RowIssueCode",
    "RowClassification",
    "SourceRowControls",
    "SourceRowControlsError",
    "TimePrecision",
    "TransactionStatus",
    "canonical_row_digest",
    "build_input_version_candidate",
    "classify_rows",
    "ingest_verified_card_order2",
    "parse_card_order2_row",
    "read_card_order2_csv",
    "read_source_row_controls",
    "validate_card_order2_columns",
    "validate_batch_coverage",
    "validate_no_prohibited_pan",
    "validate_raw_batch_hard_gates",
    "validate_row_controls",
]
