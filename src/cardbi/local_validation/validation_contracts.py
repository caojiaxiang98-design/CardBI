"""Dependency-light precommit candidates; structural validity is not authority.

Trusted validation must authenticate held source bytes and response evidence.
The input repository must reauthenticate candidates and assign actual durable
commit metadata transactionally. Candidate digest domains are not receipt
digest domains; structural checks here do not verify their content.
"""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from cardbi.contracts.card_order2 import (
    CARD_ORDER2_DEDUP_VERSION,
    CARD_ORDER2_PARSER_VERSION,
    CARD_ORDER2_SCHEMA_VERSION,
)
from cardbi.contracts.report_facts import _record
from cardbi.contracts.report_input import SafeCode, _Contract, _count, _digest, _reject
from cardbi.local_validation.contracts import LocalSourceEvidence

if TYPE_CHECKING:
    from cardbi.persistence.mapping import PersistedCardOrderVersion


@dataclass(frozen=True, slots=True, repr=False)
class LocalValidationCandidate(_Contract):
    """Immutable analytical candidates, never committed rows or a receipt.

    Hashes are checked for shape, not authenticity or durable membership.
    Source state and well-formed hashes cannot prove that source bytes exist.
    No committed_at, input-version or batch identity is invented here.
    """

    evidence: LocalSourceEvidence
    rows: tuple[PersistedCardOrderVersion, ...]
    source_encoding: Literal["utf-8", "utf-8-sig", "gb18030"]
    canonical_sha256: str
    canonical_size_bytes: int
    raw_count: int
    parsed_count: int
    accepted_count: int
    duplicate_count: int
    accepted_content_sha256: str
    member_sha256: str
    conflict_count: int = field(default=0, init=False)
    quarantined_count: int = field(default=0, init=False)
    schema_version: str = field(default=CARD_ORDER2_SCHEMA_VERSION, init=False)
    parser_version: str = field(default=CARD_ORDER2_PARSER_VERSION, init=False)
    dedup_version: str = field(default=CARD_ORDER2_DEDUP_VERSION, init=False)
    source_time_interpretation: str = field(default="Asia/Shanghai", init=False)
    qualification_proven: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        for value in (
            self.canonical_size_bytes,
            self.raw_count,
            self.parsed_count,
            self.accepted_count,
            self.duplicate_count,
        ):
            _count(value)
        for digest in (self.canonical_sha256, self.accepted_content_sha256, self.member_sha256):
            _digest(digest)
        # No annotation evaluation: the row type deliberately exists only under
        # TYPE_CHECKING. Shared record validation also avoids infrastructure imports.
        _Contract.__post_init__(self)
        if not isinstance(self.evidence, LocalSourceEvidence):
            _reject()
        if type(self.rows) is not tuple:
            _reject(SafeCode.MUTABLE_VALUE)
        if self.source_encoding not in ("utf-8", "utf-8-sig", "gb18030"):
            _reject()
        if (
            self.raw_count != self.parsed_count
            or self.parsed_count != self.accepted_count + self.duplicate_count
            or self.accepted_count != len(self.rows)
            or self.evidence.authoritative_count != self.raw_count
        ):
            _reject(SafeCode.INVALID_COUNT)
        launch = self.evidence.reuse_key.launch_key
        for row in self.rows:
            _record(row)
            if (
                row.source_resource_id != launch.source
                or row.institution_id != launch.institution_id
                or row.first_observed_run_id != self.evidence.attempt_id
                or row.raw_sha256 != self.evidence.raw_sha256
            ):
                _reject(SafeCode.INPUT_MISMATCH)
        if len({row.row_version_id for row in self.rows}) != len(self.rows) or len(
            {row.candidate_key_digest for row in self.rows}
        ) != len(self.rows):
            _reject(SafeCode.CONFLICTING_VERSION)
