"""Deterministic input-version candidates for later persistence."""

from dataclasses import dataclass
import hashlib
import json

from cardbi.contracts import BatchIdentity
from cardbi.ingestion.card_order2.deduplication import ClassificationResult
from cardbi.ingestion.card_order2.schema import (
    CARD_ORDER2_DEDUP_VERSION,
    CARD_ORDER2_PARSER_VERSION,
    CARD_ORDER2_SCHEMA_VERSION,
)
from cardbi.ingestion.raw_verifier import VerifiedRawPackage


class InputVersionUnavailable(ValueError):
    """Raised when row classification cannot be committed."""


@dataclass(frozen=True, slots=True, repr=False)
class InputVersionCandidate:
    input_version_id: str
    batch_identity: BatchIdentity
    run_id: str
    raw_sha256: str
    schema_version: str
    parser_version: str
    dedup_version: str
    accepted_content_sha256: str
    raw_count: int
    parsed_count: int
    accepted_count: int
    duplicate_count: int
    conflict_count: int
    quarantined_count: int

    def __repr__(self) -> str:
        return (
            "InputVersionCandidate("
            f"input_version_id={self.input_version_id!r}, raw_count={self.raw_count}, "
            f"accepted_count={self.accepted_count}, duplicate_count={self.duplicate_count}, "
            f"conflict_count={self.conflict_count}, quarantined_count={self.quarantined_count})"
        )


def _digest(value: object) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def build_input_version_candidate(
    package: VerifiedRawPackage, classification: ClassificationResult
) -> InputVersionCandidate:
    if not classification.is_committable:
        raise InputVersionUnavailable("classification is not committable")
    accepted_digest = _digest(
        sorted(record.canonical_digest for record in classification.accepted_records)
    )
    fields = {
        "batch_identity": package.manifest.batch_identity,
        "run_id": package.manifest.run_id,
        "raw_sha256": package.actual_sha256,
        "schema_version": CARD_ORDER2_SCHEMA_VERSION,
        "parser_version": CARD_ORDER2_PARSER_VERSION,
        "dedup_version": CARD_ORDER2_DEDUP_VERSION,
        "accepted_content_sha256": accepted_digest,
        "raw_count": package.manifest.raw_row_count,
        "parsed_count": package.parsed_row_count,
        "accepted_count": classification.accepted_count,
        "duplicate_count": classification.duplicate_count,
        "conflict_count": classification.conflict_count,
        "quarantined_count": classification.quarantined_count,
    }
    serializable = dict(fields)
    serializable["batch_identity"] = {
        "source_resource_id": package.manifest.batch_identity.source_resource_id,
        "institution_id": package.manifest.batch_identity.institution_id,
        "business_date": package.manifest.batch_identity.business_date.isoformat(),
    }
    return InputVersionCandidate(
        input_version_id=_digest(serializable),
        batch_identity=package.manifest.batch_identity,
        run_id=package.manifest.run_id,
        raw_sha256=package.actual_sha256,
        schema_version=CARD_ORDER2_SCHEMA_VERSION,
        parser_version=CARD_ORDER2_PARSER_VERSION,
        dedup_version=CARD_ORDER2_DEDUP_VERSION,
        accepted_content_sha256=accepted_digest,
        raw_count=package.manifest.raw_row_count,
        parsed_count=package.parsed_row_count,
        accepted_count=classification.accepted_count,
        duplicate_count=classification.duplicate_count,
        conflict_count=classification.conflict_count,
        quarantined_count=classification.quarantined_count,
    )
