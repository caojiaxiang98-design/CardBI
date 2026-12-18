"""Controller-injected root capability only. Authored native cases, not auto SQL.

Docker is off in Task5a: collect only. No environment/engine/schema fallback,
automatic grant, setup or cleanup. Controller isolates/resets l03 per test.
"""

from datetime import UTC, date, datetime, timedelta
import importlib.util
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import Connection, event, inspect, select
from sqlalchemy.exc import DBAPIError

from cardbi.local_validation.dashboard.collection_schema import (
    collection_metadata,
    local_collection_health as health,
    local_collection_request as collection,
    local_collection_institution as institution,
    local_collection_health_institution as health_institution,
)
from cardbi.local_validation.dashboard.schema import dashboard_metadata
from cardbi.local_validation.schema import local_metadata, local_version_table

ROOT = Path(__file__).resolve().parents[4]
NOW = datetime(2026, 10, 27, 1, 2, 3, 456789, tzinfo=UTC)
pytestmark = pytest.mark.integration
# Controller plugin must import this exact module and set this exact StashKey.
# Three minimal application roles are never accepted as a migration capability.
COLLECTION_ROOT_CONNECTION = pytest.StashKey[Connection]()


def migration():
    path = ROOT / "local_migrations/versions/20261026_l04_collection.py"
    spec = importlib.util.spec_from_file_location("collection_l04_native", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def collection_root_connection(request):
    if Path(request.module.__file__).resolve() != Path(__file__).resolve():
        raise RuntimeError("Collection root capability is restricted to its native test module")
    connection = request.config.stash.get(COLLECTION_ROOT_CONNECTION, None)
    if connection is None:
        pytest.skip("Controller must explicitly inject isolated l03 root connection; no fallback")
    if not isinstance(connection, Connection) or connection.closed:
        raise RuntimeError("Collection root capability must be an open SQLAlchemy Connection")
    url = connection.engine.url
    if (url.host, url.port, url.database, url.username) != (
        "127.0.0.1",
        3307,
        "cardbi_test",
        "root",
    ):
        raise RuntimeError("Collection native capability endpoint/role refused")
    if connection.dialect.name != "mysql":
        raise RuntimeError("Collection native capability requires MySQL")
    db, user, mode, version = connection.exec_driver_sql(
        "SELECT DATABASE(), CURRENT_USER(), @@SESSION.sql_mode, VERSION()"
    ).one()
    if db != "cardbi_test" or user.split("@", 1)[0] != "root" or not version.startswith("8.4."):
        raise RuntimeError("Collection native server identity refused")
    if not {"STRICT_TRANS_TABLES", "STRICT_ALL_TABLES"} & set(mode.split(",")):
        raise RuntimeError("Collection native tests require strict mode")
    existing = set(inspect(connection).get_table_names())
    expected = (
        set(local_metadata.tables) | set(dashboard_metadata.tables) | {"local_alembic_version"}
    )
    if not expected <= existing or set(collection_metadata.tables) & existing:
        raise RuntimeError("Controller must supply complete l03 baseline and absent l04 tables")
    if connection.execute(select(local_version_table.c.version_num)).scalar_one() != "20261026_l03":
        raise RuntimeError("Collection native baseline must be exactly l03")
    validator = migration()._validation
    for table in dashboard_metadata.sorted_tables:
        validator._assert_table(connection, table)
    # No owned transaction lifetime, reset, teardown, delete, drop or close here.
    return connection


def invoke(connection, direction="upgrade"):
    with Operations.context(MigrationContext.configure(connection)):
        getattr(migration(), direction)()
    connection.commit()


def config(connection):
    result = Config(str(ROOT / "local-alembic.ini"))
    result.attributes["connection"] = connection
    return result


def health_row():
    return dict(
        health_id="synthetic-health",
        worker_ref="synthetic-worker",
        source="card_order2.v1",
        account_key="cardbi-v220",
        generation_sha256="a" * 64,
        binding_generation="synthetic-binding",
        binding_sha256="b" * 64,
        schema_sha256="c" * 64,
        grants_sha256="d" * 64,
        artifact_sha256="e" * 64,
        capability_sha256="f" * 64,
        policy_sha256="1" * 64,
        verified_at_utc=NOW,
        heartbeat_at_utc=NOW,
        expires_at_utc=NOW + timedelta(seconds=15),
        ready=True,
        safe_error=None,
        observed_cli_version=None,
    )


def request_row():
    return dict(
        request_id="synthetic-collection",
        actor_ref="synthetic-actor",
        version="cardbi.dashboard.v1",
        idempotency_key_sha256="2" * 64,
        payload_sha256="3" * 64,
        scope_sha256="4" * 64,
        window_start=date(2026, 10, 17),
        window_end=date(2026, 10, 23),
        institution_count=2,
        unit_count=14,
        accepted_once=True,
        submitted_at_utc=NOW,
        consent_expires_at_utc=NOW + timedelta(seconds=600),
        state="queued",
        correlation_id="synthetic-correlation",
        safe_error=None,
        source="card_order2.v1",
        account_key="cardbi-v220",
        health_id="synthetic-health",
        health_generation_sha256="a" * 64,
        binding_generation="synthetic-binding",
        binding_sha256="b" * 64,
        schema_sha256="c" * 64,
        grants_sha256="d" * 64,
        artifact_sha256="e" * 64,
        capability_sha256="f" * 64,
        policy_sha256="1" * 64,
        lease_owner=None,
        lease_generation=0,
        lease_expires_at_utc=None,
        control_request_id=None,
        plan_id=None,
        job_id=None,
        dashboard_build_id=None,
        dashboard_snapshot_id=None,
        receipt_id=None,
        receipt_sha256=None,
    )


def capture_ddl(connection, action):
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith(("CREATE", "ALTER", "DROP", "DELETE", "TRUNCATE")):
            statements.append(statement)

    event.listen(connection, "before_cursor_execute", capture)
    try:
        action()
    finally:
        event.remove(connection, "before_cursor_execute", capture)
    return statements


def test_native_l03_to_l04_reflection_and_older_rows_unchanged(collection_root_connection):
    connection = collection_root_connection
    older = {**local_metadata.tables, **dashboard_metadata.tables}
    before = {
        name: (
            connection.exec_driver_sql(f"SHOW CREATE TABLE `{name}`").one()[1],
            connection.execute(select(table)).all(),
        )
        for name, table in older.items()
    }
    command.upgrade(config(connection), "20261026_l04")
    connection.commit()
    assert (
        connection.execute(select(local_version_table.c.version_num)).scalar_one() == "20261026_l04"
    )
    for table in collection_metadata.sorted_tables:
        migration()._validation._assert_table(connection, table)
    assert {
        name: (
            connection.exec_driver_sql(f"SHOW CREATE TABLE `{name}`").one()[1],
            connection.execute(select(table)).all(),
        )
        for name, table in older.items()
    } == before
    command.downgrade(config(connection), "20261026_l03")
    connection.commit()
    assert not set(collection_metadata.tables) & set(inspect(connection).get_table_names())
    assert (
        connection.execute(select(local_version_table.c.version_num)).scalar_one() == "20261026_l03"
    )


@pytest.mark.parametrize("boundary", [*sorted(collection_metadata.tables), "ix_coll_request_due"])
def test_native_partial_ddl_restart(collection_root_connection, boundary):
    connection = collection_root_connection
    fired = False

    def interrupt(conn, cursor, statement, parameters, context, executemany):
        nonlocal fired
        if (
            not fired
            and statement.lstrip().upper().startswith(("CREATE TABLE", "CREATE INDEX"))
            and boundary in statement
        ):
            fired = True
            raise RuntimeError("synthetic durable l04 interruption")

    event.listen(connection, "after_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="interruption"):
            invoke(connection)
    finally:
        event.remove(connection, "after_cursor_execute", interrupt)
        connection.rollback()
    assert fired
    invoke(connection)
    assert capture_ddl(connection, lambda: invoke(connection)) == []


@pytest.mark.parametrize(
    "drift", ["default", "collation", "unenforced", "fk-action", "index-order"]
)
def test_native_incompatible_survivor_prevents_all_new_ddl(collection_root_connection, drift):
    connection = collection_root_connection
    invoke(connection)
    changes = {
        "default": ["ALTER TABLE local_dashboard_worker_health ALTER COLUMN ready SET DEFAULT 0"],
        "collation": [
            "ALTER TABLE local_dashboard_collection_request MODIFY correlation_id VARCHAR(128) COLLATE utf8mb4_general_ci NOT NULL"
        ],
        "unenforced": [
            "ALTER TABLE local_dashboard_collection_request ALTER CHECK ck_coll_request_days NOT ENFORCED"
        ],
        "fk-action": [
            "ALTER TABLE local_dashboard_collection_institution DROP FOREIGN KEY fk_coll_institution_request",
            "ALTER TABLE local_dashboard_collection_institution ADD CONSTRAINT fk_coll_institution_request FOREIGN KEY (request_id) REFERENCES local_dashboard_collection_request(request_id) ON DELETE CASCADE",
        ],
        "index-order": [
            "DROP INDEX ix_coll_request_due ON local_dashboard_collection_request",
            "CREATE INDEX ix_coll_request_due ON local_dashboard_collection_request(state,consent_expires_at_utc,lease_expires_at_utc)",
        ],
    }
    for statement in changes[drift]:
        connection.exec_driver_sql(statement)
    connection.commit()

    def reject():
        with pytest.raises(RuntimeError, match="incompatible"):
            invoke(connection)

    assert capture_ddl(connection, reject) == []


@pytest.mark.parametrize(
    "patch",
    [
        {"accepted_once": False},
        {"unit_count": 15},
        {"institution_count": 3},
        {"window_end": date(2026, 10, 24), "unit_count": 16},
        {"window_start": date(2026, 8, 1), "window_end": date(2026, 8, 7)},
        {"window_start": date(2026, 7, 31), "window_end": date(2026, 8, 1), "unit_count": 4},
        {"window_start": date(2026, 8, 7), "window_end": date(2026, 8, 8), "unit_count": 4},
        {"consent_expires_at_utc": NOW + timedelta(seconds=600, microseconds=1)},
        {"consent_expires_at_utc": NOW + timedelta(seconds=599, microseconds=999999)},
        {"state": "retry"},
        {"source": "other"},
        {"account_key": "other"},
        {"scope_sha256": "G" * 64},
        {"receipt_id": "unpaired"},
        {"lease_owner": "unpaired"},
        {"lease_generation": -1},
        {"health_generation_sha256": "9" * 64},
        {"job_id": "missing-job"},
    ],
)
def test_native_request_constraints_reject_invalid_rows(collection_root_connection, patch):
    connection = collection_root_connection
    invoke(connection)
    connection.execute(health.insert().values(**health_row()))
    connection.commit()
    with pytest.raises(DBAPIError):
        connection.execute(collection.insert().values(**(request_row() | patch)))
    connection.rollback()


@pytest.mark.parametrize(
    "patch",
    [
        {"expires_at_utc": NOW + timedelta(seconds=15, microseconds=1)},
        {"heartbeat_at_utc": NOW - timedelta(microseconds=1)},
        {"ready": False},
        {"safe_error": "SCHEMA_DRIFT"},
        {"schema_sha256": "invalid"},
        {"safe_error": "private-path"},
    ],
)
def test_native_health_checks(collection_root_connection, patch):
    connection = collection_root_connection
    invoke(connection)
    with pytest.raises(DBAPIError):
        connection.execute(health.insert().values(**(health_row() | patch)))
    connection.rollback()


@pytest.mark.parametrize("kind", ["health", "health-institution", "request", "institution"])
def test_native_populated_new_domain_refuses_all_drops(collection_root_connection, kind):
    connection = collection_root_connection
    invoke(connection)
    connection.execute(health.insert().values(**health_row()))
    if kind == "health-institution":
        connection.execute(
            health_institution.insert().values(
                health_id="synthetic-health", institution_id="100570000001"
            )
        )
    if kind in ("request", "institution"):
        connection.execute(collection.insert().values(**request_row()))
    if kind == "institution":
        connection.execute(
            institution.insert().values(
                request_id="synthetic-collection", institution_id="100570000001"
            )
        )
    connection.commit()

    def reject():
        with pytest.raises(RuntimeError, match="evidence"):
            invoke(connection, "downgrade")

    assert capture_ddl(connection, reject) == []


def test_native_valid_budget_boundary_idempotency_and_generation_fk(collection_root_connection):
    connection = collection_root_connection
    invoke(connection)
    connection.execute(health.insert().values(**health_row()))
    connection.execute(collection.insert().values(**request_row()))
    for institution_id in ("100570000001", "101590000109"):
        connection.execute(
            institution.insert().values(
                request_id="synthetic-collection", institution_id=institution_id
            )
        )
    connection.commit()
    with pytest.raises(DBAPIError):
        connection.execute(
            collection.insert().values(**(request_row() | {"request_id": "duplicate-key"}))
        )
    connection.rollback()
    with pytest.raises(DBAPIError):
        connection.execute(
            institution.insert().values(
                request_id="synthetic-collection", institution_id="unapproved"
            )
        )
    connection.rollback()
    with pytest.raises(DBAPIError):
        connection.execute(health.update().values(generation_sha256="9" * 64))
    connection.rollback()
