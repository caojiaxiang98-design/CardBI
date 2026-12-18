"""Read readiness from trusted precheck + worker-written heartbeat; never probe CLI."""

from datetime import datetime, timedelta
from collections.abc import Callable
from sqlalchemy import Connection
from sqlalchemy.exc import SQLAlchemyError
from cardbi.contracts.access import Principal
from cardbi.contracts.report_input import _utc, SnapshotContractError
from cardbi.local_validation.contracts import LocalErrorCode
from cardbi.local_validation.repository import _fail, LocalRepositoryError
from .collection_contracts import HealthRecord, VerifiedBinding, authorize
from .collection_ports import CurrentHealthBinding, HealthReads, HealthWrites


class WorkerHealth:
    def __init__(self, reader: HealthReads, provider: CurrentHealthBinding | None = None) -> None:
        self._reader, self._provider = reader, provider

    def _proof(self, actor: Principal, now: datetime) -> VerifiedBinding:
        _utc(now)
        authorize(actor, ())
        proof = self._provider.current() if self._provider is not None else None
        if type(proof) is not VerifiedBinding:
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)
        proof.__post_init__()
        if proof.verified_at > now or not set(actor.institution_ids) & set(
            proof.binding.institution_ids
        ):
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)
        return proof

    def _check(
        self, row: HealthRecord | None, proof: VerifiedBinding, now: datetime
    ) -> HealthRecord:
        if row is None:
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)
        row.__post_init__()
        if (
            row.binding != proof.binding
            or row.verified_at != proof.verified_at
            or not row.ready
            or row.safe_error is not None
            or not row.heartbeat_at <= now < row.expires_at
            or now - row.heartbeat_at > timedelta(seconds=15)
        ):
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)
        return row

    def attest(self, actor: Principal, now: datetime) -> HealthRecord:
        proof = self._proof(actor, now)
        return self._check(self._reader.get(proof.binding.health_id), proof, now)

    def ready(self, actor: Principal, now: datetime) -> bool:
        """Public closed availability; private binding details never become Web output."""
        try:
            self.attest(actor, now)
            return True
        except LocalRepositoryError, SnapshotContractError, SQLAlchemyError:
            return False

    def ready_tx(self, connection: Connection, actor: Principal, now: datetime) -> HealthRecord:
        proof = self._proof(actor, now)
        return self._check(self._reader.get_tx(connection, proof.binding.health_id), proof, now)

    def locked_ready(
        self, connection: Connection, actor: Principal, clock: Callable[[Connection], datetime]
    ) -> tuple[HealthRecord, datetime]:
        # Read/lock first; a blocking lock must not preserve an earlier deadline.
        proof = self._provider.current() if self._provider is not None else None
        if proof is None:
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)
        row = self._reader.get_tx(connection, proof.binding.health_id)
        now = clock(connection)
        return self._check(row, self._proof(actor, now), now), now


class WorkerHealthPublisher:
    """Worker-only composition. Web receives WorkerHealth, never this write port."""

    def __init__(self, writer: HealthWrites, provider: CurrentHealthBinding) -> None:
        self._writer, self._provider = writer, provider

    def heartbeat(self, now: datetime) -> None:
        _utc(now)
        proof = self._provider.current()
        if proof is None:
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)
        proof.__post_init__()
        if proof.verified_at > now:
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)
        self._writer.write(
            HealthRecord(
                proof.binding, proof.verified_at, now, now + timedelta(seconds=15), True, None
            )
        )
