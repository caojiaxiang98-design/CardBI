"""MySQL DML adapter. No engines, schemas, credentials or source are created here."""

from collections.abc import Iterator
from collections.abc import Mapping
from contextlib import contextmanager

from sqlalchemy import Connection, Engine, Table, select
from sqlalchemy.exc import DBAPIError, IntegrityError

from cardbi.contracts.report_input import SafeCode, _reject
from . import schema as s
from .dataset_mapping import (
    Row,
    decode,
    decode_header,
    decode_receipt,
    instant,
    number,
    optional_text,
    receipt_values,
    scope_from_rows,
    text,
)
from .publication_contracts import (
    BuildRecord,
    CommitUnknown,
    DashboardDatasetReceipt,
    DashboardWriteContext,
    DatasetHeader,
    StoredDataset,
)
from .publication_ports import DatasetTransaction
from .read_limits import check_count, check_header, check_dataset, check_encoded, row_limit

_RELATIONS = {
    "dataset": s.local_dashboard_dataset,
    "input": s.local_dashboard_input,
    "cell": s.local_dashboard_cell,
    "member": s.local_dashboard_member,
    "dependency": s.local_dashboard_dependency,
    "bucket": s.local_dashboard_bucket,
}


class SqlDatasetTransaction:
    def __init__(self, connection: Connection) -> None:
        self.native = connection

    def _rows(self, table: Table, identity: str, *, limit: int) -> tuple[Row, ...]:
        if type(limit) is not int or limit < 1:
            _reject(SafeCode.INVALID_CONTRACT)
        if limit > row_limit(table.name.removeprefix("local_dashboard_")):
            _reject(SafeCode.LIMIT_EXCEEDED)
        rows = (
            self.native.execute(select(table).where(table.c.snapshot_id == identity).limit(limit))
            .mappings()
            .all()
        )
        return tuple({str(k): v for k, v in row.items()} for row in rows)

    def header(self, identity: str) -> DatasetHeader | None:
        rows = self._rows(s.local_dashboard_dataset, identity, limit=2)
        if not rows:
            return None
        if len(rows) != 1:
            _reject(SafeCode.INPUT_MISMATCH)
        inputs = self._rows(s.local_dashboard_input, identity, limit=row_limit("input"))
        check_count("input", len(inputs))
        return decode_header(rows[0], inputs)

    def dataset(self, header: DatasetHeader) -> StoredDataset:
        check_header(header)  # Caller has authorized; counts are vetoes, never authority.
        identity = header.snapshot_id
        headers = self._rows(s.local_dashboard_dataset, identity, limit=2)
        if len(headers) != 1:
            _reject(SafeCode.INPUT_MISMATCH)
        inputs = self._rows(
            s.local_dashboard_input, identity, limit=row_limit("input", header.input_count)
        )
        check_count("input", len(inputs), expected=header.input_count)
        if decode_header(headers[0], inputs) != header:
            _reject(SafeCode.INPUT_MISMATCH)
        relations: dict[str, tuple[Row, ...]] = {"dataset": headers, "input": inputs}
        # Metadata first: no member/cell body on any metadata resource overflow.
        for key in ("dependency", "bucket"):
            rows = self._rows(_RELATIONS[key], identity, limit=row_limit(key))
            check_count(key, len(rows))
            relations[key] = rows
        for key, expected in (("member", header.member_count), ("cell", header.cell_count)):
            rows = self._rows(_RELATIONS[key], identity, limit=row_limit(key, expected))
            check_count(key, len(rows), expected=expected)
            relations[key] = rows
        state = decode(relations)
        if state.header != header:
            _reject(SafeCode.INPUT_MISMATCH)
        return state

    def publication(self, identity: str) -> DashboardDatasetReceipt | None:
        rows = self._rows(s.local_dashboard_publication, identity, limit=2)
        if len(rows) > 1:
            _reject(SafeCode.INPUT_MISMATCH)
        return None if not rows else decode_receipt(rows[0])

    def build(self, identity: str, *, lock: bool = False) -> BuildRecord | None:
        table = s.local_dashboard_build
        query = select(table).where(table.c.build_id == identity).limit(2)
        if lock:
            query = query.with_for_update()
        raw = self.native.execute(query).mappings().first()
        if raw is None:
            return None
        row: Row = {str(k): v for k, v in raw.items()}
        institutions = tuple(
            self.native.execute(
                select(s.local_dashboard_build_institution.c.institution_id)
                .where(s.local_dashboard_build_institution.c.build_id == identity)
                .limit(3)
            ).scalars()
        )
        scope = scope_from_rows(row, tuple(sorted(str(i) for i in institutions)))
        lease = (
            None if row["lease_expires_at_utc"] is None else instant(row, "lease_expires_at_utc")
        )
        return BuildRecord(
            text(row, "build_id"),
            text(row, "actor_ref"),
            scope,
            text(row, "payload_sha256"),
            number(row, "expected_generation"),
            optional_text(row, "lease_owner"),
            number(row, "lease_generation"),
            lease,
            instant(row, "expires_at_utc"),
            text(row, "state"),
            optional_text(row, "snapshot_id"),
        )

    def verify_staged(self, header: DatasetHeader, inputs: tuple[dict[str, object], ...]) -> None:
        # Header and at most 62 frozen input headers; no cell/member population.
        check_header(header)
        headers = self._rows(s.local_dashboard_dataset, header.snapshot_id, limit=2)
        if len(headers) != 1:
            _reject(SafeCode.INPUT_MISMATCH)
        rows = (
            self.native.execute(
                select(s.local_dashboard_input)
                .where(s.local_dashboard_input.c.snapshot_id == header.snapshot_id)
                .limit(63)  # 62 legitimate inputs plus one overflow sentinel
            )
            .mappings()
            .all()
        )
        current = tuple({str(k): v for k, v in row.items()} for row in rows)
        if len(current) > 62:
            _reject(SafeCode.LIMIT_EXCEEDED)
        if decode_header(headers[0], current) != header:
            _reject(SafeCode.INPUT_MISMATCH)
        if sorted(current, key=lambda r: text(r, "input_version_id")) != sorted(
            inputs, key=lambda r: text(r, "input_version_id")
        ):
            _reject(SafeCode.MEMBER_MISMATCH)

    def stage(
        self,
        state: StoredDataset,
        context: DashboardWriteContext,
        encoded: Mapping[str, tuple[dict[str, object], ...]],
    ) -> None:
        check_header(state.header)
        check_dataset(state.dataset)
        check_encoded(encoded)  # defensive direct-call veto before the first INSERT
        # Parent first, all immutable relations insert-only. One DML transaction.
        for key, table in _RELATIONS.items():
            values = encoded[key]
            if values:
                self.native.execute(table.insert(), list(values))
        build = s.local_dashboard_build
        updated = self.native.execute(
            build.update()
            .where(
                build.c.build_id == context.build_id,
                build.c.state == "running",
                build.c.lease_owner == context.owner,
                build.c.lease_generation == context.fence,
                (build.c.snapshot_id.is_(None)) | (build.c.snapshot_id == state.header.snapshot_id),
            )
            .values(snapshot_id=state.header.snapshot_id)
        )
        if updated.rowcount != 1:
            _reject(SafeCode.PUBLICATION_CONFLICT)

    def finish(self, context: DashboardWriteContext, receipt: DashboardDatasetReceipt) -> None:
        table, build = s.local_dashboard_pointer, s.local_dashboard_build
        row = (
            self.native.execute(
                select(table)
                .where(
                    table.c.actor_ref == receipt.actor_ref,
                    table.c.scope_sha256 == receipt.scope_sha256,
                )
                .with_for_update()
            )
            .mappings()
            .first()
        )
        if (0 if row is None else row["generation"]) != receipt.expected_generation:
            _reject(SafeCode.PUBLICATION_CONFLICT)
        # This insert is commit authority only together with the pointer and build.
        self.native.execute(
            s.local_dashboard_publication.insert().values(**receipt_values(receipt))
        )
        values = dict(
            snapshot_id=receipt.snapshot_id,
            generation=receipt.generation,
            updated_at_utc=receipt.published_at_utc,
        )
        if row is None:
            try:
                self.native.execute(
                    table.insert().values(
                        actor_ref=receipt.actor_ref, scope_sha256=receipt.scope_sha256, **values
                    )
                )
            except IntegrityError:
                _reject(SafeCode.PUBLICATION_CONFLICT)
        else:
            changed = self.native.execute(
                table.update()
                .where(
                    table.c.actor_ref == receipt.actor_ref,
                    table.c.scope_sha256 == receipt.scope_sha256,
                    table.c.generation == receipt.expected_generation,
                )
                .values(**values)
            )
            if changed.rowcount != 1:
                _reject(SafeCode.PUBLICATION_CONFLICT)
        changed = self.native.execute(
            build.update()
            .where(
                build.c.build_id == context.build_id,
                build.c.actor_ref == receipt.actor_ref,
                build.c.scope_sha256 == receipt.scope_sha256,
                build.c.state == "running",
                build.c.snapshot_id == receipt.snapshot_id,
                build.c.lease_owner == context.owner,
                build.c.lease_generation == context.fence,
                build.c.lease_expires_at_utc > receipt.published_at_utc,
                build.c.expires_at_utc > receipt.published_at_utc,
                build.c.expected_generation == receipt.expected_generation,
            )
            .values(state="succeeded")
        )
        if changed.rowcount != 1:
            _reject(SafeCode.PUBLICATION_CONFLICT)


class MySqlDashboardStore:
    """Injected engine only. No SQL retries after ambiguous commit."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[DatasetTransaction]:
        with self._engine.connect() as connection:
            if connection.dialect.name != "mysql":
                _reject(SafeCode.INVALID_CONTRACT)
            transaction = connection.begin()
            try:
                yield SqlDatasetTransaction(connection)
            except BaseException:
                transaction.rollback()
                raise
            else:
                if not write:
                    transaction.rollback()
                else:
                    try:
                        transaction.commit()
                    except DBAPIError:
                        # Close first; recovery must use a fresh Connection.
                        connection.invalidate()
                        raise CommitUnknown() from None
