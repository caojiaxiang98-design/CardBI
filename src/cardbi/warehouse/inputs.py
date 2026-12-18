"""Validate exact historical memberships without consulting mutable ingestion state."""

from dataclasses import replace
from datetime import datetime
import hashlib
from typing import TYPE_CHECKING

from cardbi.contracts.report_facts import FixedInputBundle, FixedInputRow
from cardbi.contracts.report_input import SafeCode, _canonical, _reject

if TYPE_CHECKING:
    from collections.abc import Iterable
    from cardbi.persistence.mapping import PersistedCardOrderVersion


def _accepted_digest(records: Iterable[PersistedCardOrderVersion]) -> str:
    # Exactly the existing ODS candidate encoding, including successful empty input.
    return hashlib.sha256(_canonical(sorted(r.canonical_digest for r in records))).hexdigest()


def _member_digest(input_id: str, row_ids: Iterable[str]) -> str:
    payload = {
        "domain": "cardbi.report-members.v1",
        "input_version_id": input_id,
        "row_version_ids": sorted(row_ids),
    }
    return hashlib.sha256(_canonical(payload)).hexdigest()


def _version_identity(candidate: str, content: str) -> str:
    digest = hashlib.sha256()
    for value in ("cardbi.card-order2.row-version.v1", candidate, content):
        encoded = value.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()


def validate_fixed_inputs(bundle: FixedInputBundle) -> None:
    """Check immutable receipts, content identities and overlapping member versions.

    DB authenticity is established by the reader, never by current pointers or
    CommitEvidence. This check also applies to explicitly synthetic offline bundles.
    A row's read ordinal is not source content; all other original provenance must
    agree when the same immutable version is selected by more than one input.
    """
    if not isinstance(bundle, FixedInputBundle):
        _reject()
    bundle.__post_init__()
    by_input: dict[str, list[FixedInputRow]] = {
        e.selection.input_version_id: [] for e in bundle.evidence
    }
    by_candidate: dict[str, PersistedCardOrderVersion] = {}
    provenance: dict[str, tuple[int, datetime, datetime]] = {}
    for row in bundle.rows:
        row.__post_init__()
        record = row.record
        if record.row_version_id != _version_identity(
            record.candidate_key_digest, record.canonical_digest
        ):
            _reject(SafeCode.MEMBER_MISMATCH)
        previous = by_candidate.setdefault(record.candidate_key_digest, record)
        if replace(previous, row_number=record.row_number) != record:
            _reject(SafeCode.CONFLICTING_VERSION)
        original = (row.batch_id, row.observed_at_utc, row.committed_at_utc)
        if provenance.setdefault(record.row_version_id, original) != original:
            _reject(SafeCode.MEMBER_MISMATCH)
        by_input[row.selection.input_version_id].append(row)
    for evidence in bundle.evidence:
        evidence.__post_init__()
        if not evidence.complete or evidence.raw_count != evidence.parsed_count:
            _reject(SafeCode.COVERAGE_INCOMPLETE)
        members = by_input[evidence.selection.input_version_id]
        if any(row.committed_at_utc > evidence.committed_at_utc for row in members):
            _reject(SafeCode.INVALID_TIME)
        if evidence.member_sha256 != _member_digest(
            evidence.selection.input_version_id,
            (r.record.row_version_id for r in members),
        ):
            _reject(SafeCode.MEMBER_MISMATCH)
        if evidence.selection.accepted_content_sha256 != _accepted_digest(
            r.record for r in members
        ):
            _reject(SafeCode.DIGEST_MISMATCH)
