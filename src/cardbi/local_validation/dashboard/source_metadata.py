"""Bounded live metadata gate over a previously authenticated immutable input.

No input-member/ODS population scan, parsing, conversion or receipt reconstruction
from facts. Frozen header metadata is combined with bounded current membership
endpoints captured from trusted full SQL verification before entering the gate.
"""

from datetime import timedelta
from dataclasses import dataclass
from collections.abc import Sequence
from sqlalchemy import Connection, select
from cardbi.contracts.report_input import SafeCode, _reject, _utc
from cardbi.local_validation.contracts import LocalInputReceipt, LocalPolicy
from cardbi.local_validation.input_repository import MySqlLocalInputRepository
from cardbi.local_validation.validation_contracts import LocalValidationCandidate
from cardbi.contracts.report_facts import FixedInputRow
from cardbi.local_validation import schema as s
from cardbi.local_validation.repository import _reuse, _source_id


@dataclass(frozen=True, slots=True)
class _VerifiedMembership:
    """Private retained SQL boundary; issued only after trusted _read_one succeeds.

    Assumes qualified unsigned/unique/FK shape and effective member/ODS INSERT-only
    writers. Native pins protect bytes independently. Not a public publish input.
    """

    input_id: str
    count: int
    last_identity: str | None

    def check(self, connection: Connection) -> None:
        member = s.local_input_member
        prefix = select(member.c.sequence, member.c.row_version_id).where(
            member.c.input_version_id == self.input_id
        )
        if self.count == 0:
            if connection.execute(prefix.limit(1).with_for_update(read=True)).all():
                _reject(SafeCode.MEMBER_MISMATCH)
            return
        if connection.execute(
            prefix.where(member.c.sequence == 0).limit(1).with_for_update(read=True)
        ).all():
            _reject(SafeCode.MEMBER_MISMATCH)
        tail = connection.execute(
            prefix.where(member.c.sequence >= self.count)
            .order_by(member.c.sequence)
            .limit(2)
            .with_for_update(read=True)
        ).all()
        if [tuple(row) for row in tail] != [(self.count, self.last_identity)]:
            _reject(SafeCode.MEMBER_MISMATCH)


def _capture_membership(
    receipt: LocalInputReceipt, verified: Sequence[FixedInputRow]
) -> _VerifiedMembership:
    # Called immediately on _read_one's verified SQL sequence-order result,
    # before _assemble_bundle sorts by row identity. Never derive this from DTO
    # hash/order or native source order. _read_one proves exact sequences 1..N.
    if len(verified) != receipt.accepted_count:
        _reject(SafeCode.MEMBER_MISMATCH)
    return _VerifiedMembership(
        receipt.input_version_id,
        len(verified),
        verified[-1].record.row_version_id if verified else None,
    )


def check_current(
    repository: MySqlLocalInputRepository,
    receipt: LocalInputReceipt,
    actual: LocalValidationCandidate,
) -> None:
    now = repository._clock()
    _utc(now)
    if (
        repository._current(receipt.reuse_key.launch_key) != receipt.reuse_key
        or actual.evidence.reuse_key != receipt.reuse_key
        or actual.evidence.attempt_id != receipt.attempt_id
    ):
        _reject(SafeCode.INPUT_MISMATCH)
    if (
        not receipt.committed_at_utc
        <= now
        < min(receipt.committed_at_utc, actual.evidence.finished_at_utc)
        + timedelta(days=LocalPolicy().data_retention_days)
    ):
        _reject(SafeCode.INVALID_TIME)


def attest_metadata(
    repository: MySqlLocalInputRepository,
    connection: Connection,
    receipt: LocalInputReceipt,
    actual: LocalValidationCandidate,
    membership: _VerifiedMembership,
) -> None:
    check_current(repository, receipt, actual)
    attempt = repository._ledger._attempt(connection, receipt.attempt_id)
    # Lock only bounded lifecycle/header rows. Exclusive input-header locks fence
    # valid FK-linked membership changes while completing this publication gate.
    queries = (
        select(s.local_job).where(s.local_job.c.job_id == attempt.job_id).limit(2),
        select(s.local_source_unit)
        .where(s.local_source_unit.c.source_unit_id == _source_id(attempt.reuse_key.launch_key))
        .limit(2),
        select(s.local_source_attempt)
        .where(s.local_source_attempt.c.attempt_id == receipt.attempt_id)
        .limit(2),
        select(s.local_job_unit)
        .where(s.local_job_unit.c.attempt_id == receipt.attempt_id)
        .limit(2),
        select(s.local_plan)
        .join(s.local_job, s.local_plan.c.plan_id == s.local_job.c.plan_id)
        .where(s.local_job.c.job_id == attempt.job_id)
        .limit(2),
        select(s.local_launch_event)
        .where(s.local_launch_event.c.attempt_id == receipt.attempt_id)
        .limit(5),
    )
    for query in queries:
        connection.execute(query.with_for_update(read=True)).all()
    row = (
        connection.execute(
            select(s.local_input_version)
            .where(s.local_input_version.c.input_version_id == receipt.input_version_id)
            .with_for_update()
        )
        .mappings()
        .one()
    )
    current = LocalInputReceipt(
        row["receipt_id"],
        row["input_version_id"],
        row["attempt_id"],
        _reuse(row),
        row["raw_sha256"],
        row["accepted_content_sha256"],
        row["member_sha256"],
        row["committed_at_utc"],
        row["raw_count"],
        row["accepted_count"],
        row["duplicate_count"],
    )
    if (
        current != receipt
        or row["complete"] != 1
        or row["conflict_count"]
        or row["quarantined_count"]
    ):
        _reject(SafeCode.MEMBER_MISMATCH)
    if (
        membership.input_id != receipt.input_version_id
        or membership.count != receipt.accepted_count
    ):
        _reject(SafeCode.MEMBER_MISMATCH)
    membership.check(connection)  # current locking reads AFTER exclusive parent fence
    repository._lifecycle(connection, actual, None, committing=False)
