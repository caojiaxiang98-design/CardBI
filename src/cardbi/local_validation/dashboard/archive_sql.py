"""DML-only archive stores: inject separate minimal-role engines, never DDL/grants."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Literal

from sqlalchemy import Connection, Engine, select, or_
from sqlalchemy.exc import SQLAlchemyError, DBAPIError, IntegrityError
from cardbi.contracts.report_input import SafeCode, _reject
from .archive_contracts import ArchiveRecord, ArchiveClaim, ArchiveAudit, ArchiveCommitUnknown
from .archive_mapping import ArchiveEncoded, decode_record, mutable_values
from .archive_ports import ArchiveTransaction
from .archive_schema import (
    local_dashboard_archive as requests,
    local_dashboard_archive_filter as filters,
    local_dashboard_archive_institution as institutions,
    local_dashboard_archive_audit as audits,
)
from .dataset_mapping import text, instant, decode_header, decode_receipt
from .publication_contracts import DatasetHeader, DashboardDatasetReceipt
from .schema import (
    local_dashboard_dataset as dataset,
    local_dashboard_input as inputs,
    local_dashboard_publication as publication,
)

Role = Literal["read", "control", "worker"]


class SqlArchiveTransaction:
    def __init__(self, native: Connection, role: Role, write: bool) -> None:
        self.native, self._role, self._write = native, role, write

    def _require(self, role: Role) -> None:
        if self._role != role or not self._write:
            _reject(SafeCode.UNAUTHORIZED)

    def load(
        self, identity: str, actor_ref: str | None = None, *, lock: bool = False
    ) -> ArchiveRecord | None:
        statement = select(requests).where(requests.c.archive_id == identity)
        if actor_ref is not None:
            statement = statement.where(requests.c.actor_ref == actor_ref)
        if lock:
            if not self._write or self._role not in ("control", "worker"):
                _reject(SafeCode.UNAUTHORIZED)
            # CONTROL audit needs SELECT-only current-read exclusion; Worker
            # claim/ready transitions retain their exclusive fencing lock.
            statement = statement.with_for_update(read=self._role == "control")
        raw = self.native.execute(statement).mappings().first()
        if raw is None:
            return None  # ownership filtered BEFORE reading normalized scope/filter rows
        inst = (
            self.native.execute(
                select(institutions).where(institutions.c.archive_id == identity).limit(3)
            )
            .mappings()
            .all()
        )
        selected = (
            self.native.execute(select(filters).where(filters.c.archive_id == identity).limit(701))
            .mappings()
            .all()
        )
        return decode_record(
            dict(raw), tuple(dict(r) for r in inst), tuple(dict(r) for r in selected)
        )

    def insert(self, row: ArchiveRecord, encoded: ArchiveEncoded) -> None:
        self._require("control")
        self.native.execute(requests.insert().values(**encoded.header))
        self.native.execute(institutions.insert(), list(encoded.institutions))
        if encoded.filters:
            self.native.execute(filters.insert(), list(encoded.filters))

    def save(self, row: ArchiveRecord, claim: ArchiveClaim) -> None:
        self._require("worker")
        changed = self.native.execute(
            requests.update()
            .where(
                requests.c.archive_id == claim.record.archive_id,
                requests.c.actor_ref == claim.record.actor_ref,
                requests.c.lease_owner == claim.owner,
                requests.c.lease_generation == claim.fence,
                requests.c.state == claim.record.state,
            )
            .values(**mutable_values(row))
        )
        if changed.rowcount != 1:
            _reject(SafeCode.PUBLICATION_CONFLICT)

    def next_claimable(self, now: datetime) -> ArchiveRecord | None:
        self._require("worker")
        identity = self.native.execute(
            select(requests.c.archive_id)
            .where(
                requests.c.state.in_(("queued", "building")),
                or_(requests.c.lease_owner.is_(None), requests.c.lease_expires_at_utc <= now),
            )
            .order_by(requests.c.created_at_utc, requests.c.archive_id)
            .limit(1)
            .with_for_update(skip_locked=True)
        ).scalar_one_or_none()
        return None if identity is None else self.load(identity, lock=True)

    def event(self, identity: str) -> ArchiveAudit | None:
        raw = (
            self.native.execute(select(audits).where(audits.c.event_id == identity))
            .mappings()
            .first()
        )
        if raw is None:
            return None
        data = dict(raw)
        if (
            data["purpose"] != "current_filtered_dashboard"
            or data["kind"] != "download"
            or data["field_policy"] != "aggregate_dashboard.v1"
            or data["byte_limit"] != 20971520
        ):
            _reject(SafeCode.INPUT_MISMATCH)
        event = ArchiveAudit(
            text(data, "event_id"),
            text(data, "archive_id"),
            text(data, "actor_ref"),
            text(data, "snapshot_id"),
            text(data, "query_sha256"),
            text(data, "correlation_id"),
            instant(data, "occurred_at_utc"),
            instant(data, "expires_at_utc"),
        )
        event.__post_init__()
        return event

    def append_event(self, event: ArchiveAudit) -> None:
        self._require("control")
        self.native.execute(
            audits.insert().values(
                event_id=event.event_id,
                archive_id=event.archive_id,
                actor_ref=event.actor_ref,
                snapshot_id=event.snapshot_id,
                query_sha256=event.query_sha256,
                correlation_id=event.correlation_id,
                purpose="current_filtered_dashboard",
                kind="download",
                field_policy="aggregate_dashboard.v1",
                byte_limit=20971520,
                occurred_at_utc=event.occurred_at_utc,
                expires_at_utc=event.expires_at_utc,
            )
        )


class MySqlArchiveStore:
    def __init__(self, engine: Engine, *, role: Role) -> None:
        if engine.dialect.name != "mysql" or role not in ("read", "control", "worker"):
            _reject()
        self._engine, self._role = engine, role

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[ArchiveTransaction]:
        if write and self._role == "read":
            _reject(SafeCode.UNAUTHORIZED)
        committing = False
        try:
            with self._engine.connect() as connection:
                transaction = connection.begin() if write else None
                try:
                    yield SqlArchiveTransaction(connection, self._role, write)
                    if transaction is not None:
                        committing = True
                        transaction.commit()
                except BaseException:
                    if transaction is not None and transaction.is_active:
                        transaction.rollback()
                    raise
        except (IntegrityError, DBAPIError) as error:
            if committing or isinstance(error, IntegrityError):
                raise ArchiveCommitUnknown() from None
            _reject(SafeCode.SOURCE_UNAVAILABLE)
        except SQLAlchemyError:
            _reject(SafeCode.SOURCE_UNAVAILABLE)


class SqlArchiveParentLookup:
    """Only immutable aggregate header/input headers/publication; never cells/ODS.

    Same-connection locking reads at final ready/audit gates avoid stale repeatable
    read snapshots. The separate real DatasetReads hold retains full authority.
    """

    def __init__(self, engine: Engine) -> None:
        if engine.dialect.name != "mysql":
            _reject()
        self._engine = engine

    def _lookup(
        self, connection: Connection, identity: str
    ) -> tuple[DatasetHeader | None, DashboardDatasetReceipt | None]:
        raw = (
            connection.execute(
                select(dataset).where(dataset.c.snapshot_id == identity).with_for_update(read=True)
            )
            .mappings()
            .first()
        )
        proof = (
            connection.execute(
                select(publication)
                .where(publication.c.snapshot_id == identity)
                .with_for_update(read=True)
            )
            .mappings()
            .first()
        )
        if raw is None or proof is None:
            return None, None
        members = (
            connection.execute(
                select(inputs)
                .where(inputs.c.snapshot_id == identity)
                .limit(63)
                .with_for_update(read=True)
            )
            .mappings()
            .all()
        )
        if len(members) > 62:
            _reject(SafeCode.LIMIT_EXCEEDED)
        return decode_header(dict(raw), tuple(dict(r) for r in members)), decode_receipt(
            dict(proof)
        )

    def lookup(
        self, snapshot: str, native: Connection | None = None
    ) -> tuple[DatasetHeader | None, DashboardDatasetReceipt | None]:
        try:
            if native is not None:
                return self._lookup(native, snapshot)
            with self._engine.connect() as connection:
                return self._lookup(connection, snapshot)
        except SQLAlchemyError:
            _reject(SafeCode.SOURCE_UNAVAILABLE)
