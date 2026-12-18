"""Durable archive protocol on disjoint READ/CONTROL/WORKER transaction stores."""

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TypeVar
from uuid import uuid4

from sqlalchemy import Connection
from cardbi.contracts.report_input import SafeCode, _digest, _reject, _utc
from cardbi.local_validation.contracts import LocalErrorCode
from cardbi.local_validation.ports import LocalActorAuthority
from .archive_artifacts import PreparedArchive
from .archive_authority import HeldArchiveDataset
from .archive_contracts import (
    ArchiveRecord,
    ArchiveReceiptRef,
    ArchiveClaim,
    ArchiveAudit,
    ArchiveCommitUnknown,
    authorize,
)
from .archive_ports import ArchiveStore, ArchiveTransaction
from .archive_mapping import encode_request

T = TypeVar("T")


def _write(
    store: ArchiveStore,
    operation: Callable[[ArchiveTransaction], T],
    recovery: Callable[[ArchiveTransaction], T | None],
) -> T:
    try:
        with store.transaction(write=True) as tx:
            result = operation(tx)
        return result
    except ArchiveCommitUnknown:
        with store.transaction() as tx:
            recovered = recovery(tx)
        if recovered is None:
            _reject(SafeCode.COMMIT_UNKNOWN)
        return recovered


class ArchiveRepository:
    def __init__(
        self,
        reads: ArchiveStore,
        control: ArchiveStore | None,
        worker: ArchiveStore | None = None,
        *,
        actors: LocalActorAuthority,
        clock: Callable[[], datetime],
    ) -> None:
        self._reads, self._control, self._worker = reads, control, worker
        self._actors, self._clock = actors, clock

    @property
    def worker_configured(self) -> bool:
        return self._worker is not None

    def current(self, row: ArchiveRecord) -> None:
        authorize(self._actors.current_principal(row.actor_ref), row.query, row.actor_ref)
        now = self._clock()
        _utc(now)
        if not row.created_at_utc <= now < row.expires_at_utc:
            _reject(SafeCode.INVALID_TIME)

    def get(self, identity: str, actor_ref: str) -> ArchiveRecord:
        _digest(identity)
        with self._reads.transaction() as tx:
            row = tx.load(identity, actor_ref)
        if row is None:
            _reject(SafeCode.NOT_PUBLISHED)
        row.__post_init__()
        authorize(self._actors.current_principal(actor_ref), row.query, row.actor_ref)
        return row

    def create(self, row: ArchiveRecord, parent: HeldArchiveDataset) -> ArchiveRecord:
        row.__post_init__()
        if self._control is None:
            _reject(SafeCode.UNAUTHORIZED)
        if type(parent) is not HeldArchiveDataset or parent.query != row.query:
            _reject(SafeCode.MISSING_EVIDENCE)
        encoded = encode_request(row)  # all normalized key hashing/serialization BEFORE DML

        def recover(tx: ArchiveTransaction) -> ArchiveRecord | None:
            old = tx.load(row.archive_id, row.actor_ref)
            if old is not None and (
                old.query != row.query
                or old.dataset_sha256 != row.dataset_sha256
                or old.key_sha256 != row.key_sha256
            ):
                _reject(SafeCode.INPUT_MISMATCH)
            return old

        def operation(tx: ArchiveTransaction) -> ArchiveRecord:
            self.current(row)
            parent.assert_current(tx.native)
            if (
                parent.binding.header.dataset_sha256 != row.dataset_sha256
                or row.expires_at_utc > parent.binding.header.expires_at_utc
            ):
                _reject(SafeCode.INPUT_MISMATCH)
            old = recover(tx)
            if old is not None:
                return old
            tx.insert(row, encoded)
            parent.assert_current(tx.native)
            self.current(row)
            return row

        result = _write(self._control, operation, recover)
        self.current(result)
        parent.assert_current()
        return result

    def claim(self, now: datetime) -> ArchiveClaim | None:
        _utc(now)
        if self._worker is None:
            _reject(SafeCode.UNAUTHORIZED)
        chosen: list[ArchiveClaim] = []

        def operation(tx: ArchiveTransaction) -> ArchiveClaim | None:
            stamp = self._clock()
            _utc(stamp)
            row = tx.next_claimable(stamp)
            if row is None:
                return None
            row.__post_init__()
            if stamp >= row.expires_at_utc:
                tx.save(
                    replace(
                        row,
                        state="expired",
                        owner=None,
                        lease_expires_at=None,
                        safe_error=LocalErrorCode.PLAN_EXPIRED,
                    ),
                    ArchiveClaim(row, row.owner, row.fence),
                )
                return None
            authorize(self._actors.current_principal(row.actor_ref), row.query, row.actor_ref)
            claimed = replace(
                row,
                state="building",
                owner=uuid4().hex,
                fence=row.fence + 1,
                lease_expires_at=min(stamp + timedelta(seconds=30), row.expires_at_utc),
            )
            claim = ArchiveClaim(claimed, claimed.owner, claimed.fence)
            tx.save(claimed, ArchiveClaim(row, row.owner, row.fence))
            chosen[:] = [claim]
            return claim

        def recover(tx: ArchiveTransaction) -> ArchiveClaim | None:
            if not chosen:
                return None
            claim = chosen[0]
            return (
                claim
                if tx.load(claim.record.archive_id, claim.record.actor_ref) == claim.record
                else None
            )

        return _write(self._worker, operation, recover)

    def _locked(self, tx: ArchiveTransaction, claim: ArchiveClaim) -> ArchiveRecord:
        row = tx.load(claim.record.archive_id, claim.record.actor_ref, lock=True)
        if (
            row is None
            or row.owner != claim.owner
            or row.fence != claim.fence
            or row.state != "building"
            or row.payload_sha256 != claim.record.payload_sha256
            or row.query != claim.record.query
            or row.render_spec != claim.record.render_spec
            or row.created_at_utc != claim.record.created_at_utc
            or row.expires_at_utc != claim.record.expires_at_utc
            or row.key_sha256 != claim.record.key_sha256
        ):
            _reject(SafeCode.PUBLICATION_CONFLICT)
        self.current(row)
        stamp = self._clock()
        if row.lease_expires_at is None or stamp >= row.lease_expires_at:
            _reject(SafeCode.PUBLICATION_CONFLICT)
        return row

    def finish(self, claim: ArchiveClaim, candidate: PreparedArchive) -> ArchiveRecord:
        if self._worker is None or type(candidate) is not PreparedArchive:
            _reject(SafeCode.MISSING_EVIDENCE)
        expected = replace(
            claim.record,
            state="ready",
            owner=None,
            lease_expires_at=None,
            html=candidate.html,
            receipt=ArchiveReceiptRef(
                candidate.receipt.artifact_id, candidate.receipt.content_sha256
            ),
            view_sha256=candidate.proof.view_sha256,
            safe_error=None,
        )
        expected.__post_init__()

        def recover(tx: ArchiveTransaction) -> ArchiveRecord | None:
            old = tx.load(expected.archive_id, expected.actor_ref)
            return old if old == expected else None

        def operation(tx: ArchiveTransaction) -> ArchiveRecord:
            row = self._locked(tx, claim)
            candidate.attest(row, tx.native)
            tx.save(expected, claim)
            candidate.attest(expected, tx.native)
            if (
                claim.record.lease_expires_at is None
                or self._clock() >= claim.record.lease_expires_at
            ):
                _reject(SafeCode.PUBLICATION_CONFLICT)
            self.current(expected)
            return expected

        result = _write(self._worker, operation, recover)
        candidate.attest(result)
        self.current(result)
        return result

    def fail(self, claim: ArchiveClaim, unknown: bool = False) -> None:
        if self._worker is None:
            _reject(SafeCode.UNAUTHORIZED)

        def operation(tx: ArchiveTransaction) -> bool:
            row = tx.load(claim.record.archive_id, claim.record.actor_ref, lock=True)
            if (
                row is None
                or row.owner != claim.owner
                or row.fence != claim.fence
                or row.state != "building"
            ):
                return False  # Already committed ready or a newer owner must remain untouched.
            tx.save(
                replace(
                    row,
                    state="unknown" if unknown else "failed",
                    owner=None,
                    lease_expires_at=None,
                    safe_error=LocalErrorCode.COMMIT_UNKNOWN
                    if unknown
                    else LocalErrorCode.QUALITY_FAILED,
                ),
                claim,
            )
            return True

        _write(self._worker, operation, lambda tx: False)

    def audit(
        self, row: ArchiveRecord, event: ArchiveAudit, guard: Callable[[Connection | None], None]
    ) -> None:
        event.__post_init__()
        if self._control is None:
            _reject(SafeCode.UNAUTHORIZED)

        def recover(tx: ArchiveTransaction) -> ArchiveAudit | None:
            old = tx.event(event.event_id)
            if old is not None and (
                old.archive_id,
                old.actor_ref,
                old.snapshot_id,
                old.query_sha256,
                old.correlation_id,
                old.expires_at_utc,
            ) != (
                event.archive_id,
                event.actor_ref,
                event.snapshot_id,
                event.query_sha256,
                event.correlation_id,
                event.expires_at_utc,
            ):
                _reject(SafeCode.INPUT_MISMATCH)
            return old

        def operation(tx: ArchiveTransaction) -> ArchiveAudit:
            current = tx.load(row.archive_id, row.actor_ref, lock=True)
            if current != row or current.state != "ready":
                _reject(SafeCode.INPUT_MISMATCH)
            self.current(current)
            guard(tx.native)
            old = recover(tx)
            if old is None:
                tx.append_event(event)
            guard(tx.native)
            self.current(current)
            return event if old is None else old

        _write(self._control, operation, recover)
        guard(None)
        self.current(row)
