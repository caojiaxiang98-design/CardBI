"""Deterministic row classification for card-order batches."""

from collections import defaultdict
from dataclasses import dataclass, field
from enum import StrEnum

from cardbi.contracts import BatchIdentity
from cardbi.ingestion.card_order2.models import CardOrder2Record, RowIssue, RowIssueCode


class RowClassification(StrEnum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    CONFLICT = "conflict"
    QUARANTINED = "quarantined"


@dataclass(frozen=True, slots=True)
class ClassifiedRow:
    row_number: int
    classification: RowClassification
    canonical_digest: str | None
    issue_code: RowIssueCode | None


@dataclass(frozen=True, slots=True)
class ClassificationResult:
    rows: tuple[ClassifiedRow, ...]
    parsed_records: tuple[CardOrder2Record, ...] = field(repr=False)
    accepted_records: tuple[CardOrder2Record, ...] = field(repr=False)
    accepted_count: int
    duplicate_count: int
    conflict_count: int
    quarantined_count: int

    @property
    def is_committable(self) -> bool:
        return self.conflict_count == 0 and self.quarantined_count == 0


def classify_rows(
    batch: BatchIdentity, rows: tuple[CardOrder2Record | RowIssue, ...]
) -> ClassificationResult:
    groups: dict[tuple[str, str, str], list[CardOrder2Record]] = defaultdict(list)
    parsed_records: list[CardOrder2Record] = []
    classified: list[ClassifiedRow] = []
    for row in rows:
        if isinstance(row, RowIssue):
            classified.append(
                ClassifiedRow(row.row_number, RowClassification.QUARANTINED, None, row.code)
            )
        else:
            parsed_records.append(row)
            groups[(batch.source_resource_id, batch.institution_id, row.system_trace_no)].append(
                row
            )
    accepted: list[CardOrder2Record] = []
    for records in groups.values():
        ordered = sorted(records, key=lambda item: item.row_number)
        if len({item.canonical_digest for item in ordered}) > 1:
            classified.extend(
                ClassifiedRow(
                    item.row_number, RowClassification.CONFLICT, item.canonical_digest, None
                )
                for item in ordered
            )
        else:
            accepted.append(ordered[0])
            classified.append(
                ClassifiedRow(
                    ordered[0].row_number,
                    RowClassification.ACCEPTED,
                    ordered[0].canonical_digest,
                    None,
                )
            )
            classified.extend(
                ClassifiedRow(
                    item.row_number, RowClassification.DUPLICATE, item.canonical_digest, None
                )
                for item in ordered[1:]
            )
    output = tuple(sorted(classified, key=lambda item: item.row_number))
    accepted_output = tuple(
        sorted(
            accepted,
            key=lambda item: (item.system_trace_no, item.canonical_digest, item.row_number),
        )
    )
    return ClassificationResult(
        rows=output,
        parsed_records=tuple(sorted(parsed_records, key=lambda item: item.row_number)),
        accepted_records=accepted_output,
        accepted_count=sum(item.classification is RowClassification.ACCEPTED for item in output),
        duplicate_count=sum(item.classification is RowClassification.DUPLICATE for item in output),
        conflict_count=sum(item.classification is RowClassification.CONFLICT for item in output),
        quarantined_count=sum(
            item.classification is RowClassification.QUARANTINED for item in output
        ),
    )
