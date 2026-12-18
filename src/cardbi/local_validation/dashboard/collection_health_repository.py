"""Read-only Web health projection and separately composed Worker-only writer."""

from sqlalchemy import Connection, Engine, select
from cardbi.local_validation.repository import _fail
from cardbi.local_validation.contracts import LocalErrorCode
from .collection_contracts import HealthBinding, HealthRecord
from .collection_schema import (
    local_collection_health as health,
    local_collection_health_institution as institutions,
)

_BINDING_FIELDS = (
    "binding_generation",
    "binding_sha256",
    "schema_sha256",
    "grants_sha256",
    "artifact_sha256",
    "capability_sha256",
    "policy_sha256",
)


class MySqlHealthReads:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def _read(self, connection: Connection, identity: str, *, lock: bool) -> HealthRecord | None:
        statement = select(health).where(health.c.health_id == identity)
        row = (
            connection.execute(statement.with_for_update(read=True) if lock else statement)
            .mappings()
            .first()
        )
        if row is None:
            return None
        chosen = (
            select(institutions.c.institution_id)
            .where(institutions.c.health_id == identity)
            .order_by(institutions.c.institution_id)
        )
        ids = tuple(
            connection.execute(chosen.with_for_update(read=True) if lock else chosen).scalars()
        )
        binding = HealthBinding(
            worker_ref=row["worker_ref"],
            institution_ids=ids,
            source=row["source"],
            account_key=row["account_key"],
            **{field: row[field] for field in _BINDING_FIELDS},
        )
        if binding.health_id != identity or binding.generation_sha256 != row["generation_sha256"]:
            _fail(LocalErrorCode.SCHEMA_DRIFT)
        return HealthRecord(
            binding,
            row["verified_at_utc"],
            row["heartbeat_at_utc"],
            row["expires_at_utc"],
            row["ready"],
            LocalErrorCode(row["safe_error"]) if row["safe_error"] else None,
            row["observed_cli_version"],
        )

    def get(self, identity: str) -> HealthRecord | None:
        with self.engine.connect() as connection:
            return self._read(connection, identity, lock=False)

    def get_tx(self, connection: Connection, identity: str) -> HealthRecord | None:
        return self._read(connection, identity, lock=True)


class MySqlHealthWriter:
    """Inject Worker DML engine only; never expose this capability to Web."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def write(self, record: HealthRecord) -> None:
        record.__post_init__()
        bound = record.binding
        with self.engine.begin() as connection:
            existing = (
                connection.execute(
                    select(health).where(health.c.health_id == bound.health_id).with_for_update()
                )
                .mappings()
                .first()
            )
            values = dict(
                verified_at_utc=record.verified_at,
                heartbeat_at_utc=record.heartbeat_at,
                expires_at_utc=record.expires_at,
                ready=record.ready,
                safe_error=record.safe_error.value if record.safe_error else None,
                observed_cli_version=record.observed_cli_version,
            )
            if existing is None:
                connection.execute(
                    health.insert().values(
                        health_id=bound.health_id,
                        worker_ref=bound.worker_ref,
                        source=bound.source,
                        account_key=bound.account_key,
                        generation_sha256=bound.generation_sha256,
                        **{field: getattr(bound, field) for field in _BINDING_FIELDS},
                        **values,
                    )
                )
                connection.execute(
                    institutions.insert(),
                    [
                        dict(health_id=bound.health_id, institution_id=i)
                        for i in bound.institution_ids
                    ],
                )
            else:
                current = MySqlHealthReads(self.engine)._read(
                    connection, bound.health_id, lock=False
                )
                if (
                    current is None
                    or current.binding != bound
                    or current.heartbeat_at > record.heartbeat_at
                    or current.verified_at > record.verified_at
                ):
                    _fail(LocalErrorCode.SOURCE_INCOMPLETE)
                connection.execute(
                    health.update().where(health.c.health_id == bound.health_id).values(**values)
                )
