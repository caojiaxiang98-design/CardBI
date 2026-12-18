"""Offline orchestration from verified RAW package to input candidate."""

from dataclasses import dataclass

from cardbi.contracts import BatchIdentity
from cardbi.ingestion.card_order2.controls import SourceRowControls, read_source_row_controls
from cardbi.ingestion.card_order2.deduplication import ClassificationResult, classify_rows
from cardbi.ingestion.card_order2.input_version import (
    InputVersionCandidate,
    build_input_version_candidate,
)
from cardbi.ingestion.card_order2.models import CardOrder2Record
from cardbi.ingestion.card_order2.parsing import parse_card_order2_row
from cardbi.ingestion.card_order2.schema import CardOrder2SchemaError, validate_card_order2_columns
from cardbi.ingestion.card_order2.validation import (
    BatchRejectionCode,
    CardOrder2BatchRejected,
    read_card_order2_csv,
    validate_batch_coverage,
    validate_no_prohibited_pan,
    validate_raw_batch_hard_gates,
    validate_row_controls,
)
from cardbi.ingestion.raw_verifier import VerifiedRawPackage


@dataclass(frozen=True, slots=True, repr=False)
class CardOrder2IngestionResult:
    batch_identity: BatchIdentity
    controls: SourceRowControls
    classification: ClassificationResult
    candidate: InputVersionCandidate | None

    def __repr__(self) -> str:
        candidate_id = self.candidate.input_version_id if self.candidate is not None else None
        return (
            "CardOrder2IngestionResult("
            f"accepted_count={self.classification.accepted_count}, "
            f"duplicate_count={self.classification.duplicate_count}, "
            f"conflict_count={self.classification.conflict_count}, "
            f"quarantined_count={self.classification.quarantined_count}, "
            f"candidate_id={candidate_id!r})"
        )


def ingest_verified_card_order2(package: VerifiedRawPackage) -> CardOrder2IngestionResult:
    """Classify one complete offline card-order batch without external access."""
    try:
        validate_card_order2_columns(package.manifest.columns)
    except CardOrder2SchemaError as error:
        raise CardOrder2BatchRejected(BatchRejectionCode.SCHEMA_DRIFT) from error
    controls = read_source_row_controls(package.paths.cli_result)
    validate_row_controls(controls, package.manifest.raw_row_count, package.parsed_row_count)
    header, rows = read_card_order2_csv(package.paths.data)
    validate_card_order2_columns(header)
    validate_raw_batch_hard_gates(package.manifest.batch_identity, rows)
    parsed = tuple(parse_card_order2_row(index, row) for index, row in enumerate(rows, start=2))
    records = tuple(item for item in parsed if isinstance(item, CardOrder2Record))
    validate_batch_coverage(package.manifest.batch_identity, records)
    validate_no_prohibited_pan(records)
    classification = classify_rows(package.manifest.batch_identity, parsed)
    candidate = (
        build_input_version_candidate(package, classification)
        if classification.is_committable
        else None
    )
    return CardOrder2IngestionResult(
        package.manifest.batch_identity, controls, classification, candidate
    )
