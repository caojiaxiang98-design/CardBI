"""Authored real-MySQL cases, collectable without credentials or SQL execution.

Each case requires a controller-owned root migration capability and isolated l02
baseline (or absent local inventory for the explicit base-to-l03 case).
No implicit environment connection, inherited cleanup fixture or source access.
"""

from datetime import UTC, date, datetime, timedelta
import importlib.util
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import event, inspect, select
from sqlalchemy.exc import DBAPIError

from cardbi.local_validation.dashboard.schema import (
    dashboard_metadata,
    local_dashboard_dataset as dataset,
    local_dashboard_build as build,
    local_dashboard_cell as cell,
    local_dashboard_dependency as dependency,
    local_dashboard_pointer as pointer,
    local_dashboard_build_institution as institution,
    local_dashboard_publication as publication,
)
from cardbi.local_validation.schema import local_metadata
from tests.integration.local_validation.test_control_migrations import seed_plan

ROOT = Path(__file__).resolve().parents[4]
pytestmark = pytest.mark.integration
NOW = datetime(2026, 10, 27, tzinfo=UTC)


def migration():
    path = ROOT / "local_migrations/versions/20261026_l03_dashboard.py"
    spec = importlib.util.spec_from_file_location("dashboard_l03_live", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def config(connection):
    result = Config(str(ROOT / "local-alembic.ini"))
    result.attributes["connection"] = connection
    return result


def invoke(connection, direction="upgrade"):
    with Operations.context(MigrationContext.configure(connection)):
        getattr(migration(), direction)()
    connection.commit()


def header():
    return dict(
        snapshot_id="a" * 64,
        actor_ref="synthetic-dashboard-actor",
        dataset_version="cardbi.dashboard-dataset.v1",
        scope_sha256="b" * 64,
        window_start=date(2026, 10, 17),
        window_end=date(2026, 10, 18),
        comparison_start=None,
        comparison_end=None,
        dataset_sha256="c" * 64,
        manifest_sha256="d" * 64,
        dependency_sha256="e" * 64,
        input_count=0,
        member_count=0,
        cell_count=0,
        cutoff_utc=NOW,
        source_time_state="timezone_unconfirmed",
        amount_distribution_state="unavailable",
        created_at_utc=NOW,
        expires_at_utc=NOW + timedelta(days=1),
        publication_receipt_id=None,
        publication_receipt_sha256=None,
    )


def build_header():
    return dict(
        build_id="synthetic-build",
        actor_ref="synthetic-dashboard-actor",
        scope_sha256="b" * 64,
        window_start=date(2026, 10, 17),
        window_end=date(2026, 10, 18),
        comparison_start=None,
        comparison_end=None,
        state="queued",
        idempotency_key_sha256="c" * 64,
        payload_sha256="d" * 64,
        expected_generation=0,
        lease_generation=0,
        lease_owner=None,
        lease_expires_at_utc=None,
        created_at_utc=NOW,
        expires_at_utc=NOW + timedelta(days=1),
        snapshot_id=None,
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


def test_fresh_l03_upgrade_preserves_l02_rows_shape_and_formal_history(dashboard_connection):
    connection = dashboard_connection
    seed_plan(connection, "synthetic-dashboard-preserved-l02-plan")
    connection.commit()
    before = {
        name: (
            connection.exec_driver_sql(f"SHOW CREATE TABLE {name}").one()[1],
            connection.execute(select(table)).all(),
        )
        for name, table in local_metadata.tables.items()
    }
    existing = set(inspect(connection).get_table_names())
    formal_before = (
        connection.exec_driver_sql("SELECT * FROM alembic_version").all()
        if "alembic_version" in existing
        else None
    )
    command.upgrade(config(connection), "20261026_l03")
    connection.commit()
    assert (
        connection.exec_driver_sql("SELECT version_num FROM local_alembic_version").scalar_one()
        == "20261026_l03"
    )
    for name, table in local_metadata.tables.items():
        assert (
            connection.exec_driver_sql(f"SHOW CREATE TABLE {name}").one()[1],
            connection.execute(select(table)).all(),
        ) == before[name]
    if formal_before is None:
        assert "alembic_version" not in inspect(connection).get_table_names()
    else:
        assert connection.exec_driver_sql("SELECT * FROM alembic_version").all() == formal_before
    assert set(dashboard_metadata.tables) <= set(inspect(connection).get_table_names())
    module = migration()
    for table in dashboard_metadata.sorted_tables:
        module._assert_table(connection, table)
    columns = {c["name"]: c for c in inspect(connection).get_columns(cell.name)}
    assert (
        columns["attempt_amount"]["type"].precision,
        columns["attempt_amount"]["type"].scale,
    ) == (65, 2)
    assert columns["merchant_id"]["type"].length == 255
    assert "ix_dash_cell_scope" in {i["name"] for i in inspect(connection).get_indexes(cell.name)}
    # Empty new tables may downgrade even when old l02 evidence exists.
    command.downgrade(config(connection), "20261020_l02")
    connection.commit()
    assert not set(dashboard_metadata.tables) & set(inspect(connection).get_table_names())


def test_fresh_base_to_l03_uses_only_local_history(dashboard_empty_connection):
    connection = dashboard_empty_connection
    existing = set(inspect(connection).get_table_names())
    formal = (
        connection.exec_driver_sql("SELECT * FROM alembic_version").all()
        if "alembic_version" in existing
        else None
    )
    command.upgrade(config(connection), "20261026_l03")
    connection.commit()
    assert set(local_metadata.tables) | set(dashboard_metadata.tables) <= set(
        inspect(connection).get_table_names()
    )
    assert (
        connection.exec_driver_sql("SELECT version_num FROM local_alembic_version").scalar_one()
        == "20261026_l03"
    )
    if formal is None:
        assert "alembic_version" not in inspect(connection).get_table_names()
    else:
        assert connection.exec_driver_sql("SELECT * FROM alembic_version").all() == formal


@pytest.mark.parametrize("boundary", sorted(dashboard_metadata.tables))
def test_compatible_partial_create_restart_on_native_mysql(dashboard_connection, boundary):
    connection = dashboard_connection
    fired = False

    def interrupt(conn, cursor, statement, parameters, context, executemany):
        nonlocal fired
        if (
            not fired
            and statement.lstrip().upper().startswith("CREATE TABLE")
            and boundary in statement
        ):
            fired = True
            raise RuntimeError("synthetic l03 interruption after durable table creation")

    event.listen(connection, "after_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="durable table"):
            invoke(connection)
    finally:
        event.remove(connection, "after_cursor_execute", interrupt)
        connection.rollback()
    assert fired
    invoke(connection)
    assert capture_ddl(connection, lambda: invoke(connection)) == []
    for table in dashboard_metadata.sorted_tables:
        migration()._assert_table(connection, table)


@pytest.mark.parametrize(
    "drift",
    ["precision", "collation", "default", "index_order", "unenforced", "literal_case", "grouping"],
)
def test_incompatible_native_alter_refuses_before_any_ddl(dashboard_connection, drift):
    connection = dashboard_connection
    invoke(connection)
    statements = {
        "precision": [
            "ALTER TABLE local_dashboard_cell MODIFY attempt_amount DECIMAL(18,2) NOT NULL"
        ],
        "collation": [
            "ALTER TABLE local_dashboard_cell MODIFY merchant_id VARCHAR(255) COLLATE utf8mb4_general_ci NOT NULL"
        ],
        "default": ["ALTER TABLE local_dashboard_dataset ALTER COLUMN cell_count SET DEFAULT 0"],
        "index_order": [
            "DROP INDEX ix_dash_cell_scope ON local_dashboard_cell",
            "CREATE INDEX ix_dash_cell_scope ON local_dashboard_cell(snapshot_id,institution_id,business_date,currency,payment_channel_id)",
        ],
        "unenforced": [
            "ALTER TABLE local_dashboard_cell ALTER CHECK ck_dash_cell_money NOT ENFORCED"
        ],
        "literal_case": [
            "ALTER TABLE local_dashboard_dataset DROP CHECK ck_dash_dataset_distribution",
            "ALTER TABLE local_dashboard_dataset ADD CONSTRAINT ck_dash_dataset_distribution CHECK (amount_distribution_state IN ('AVAILABLE','degraded','unavailable'))",
        ],
    }
    if drift == "grouping":
        check = next(
            c for c in dataset.constraints if str(c.name) == "ck_dash_dataset_scope_comparison"
        )
        weakened = str(check.sqltext).replace(
            "(comparison_start IS NULL AND comparison_end IS NULL AND",
            "(comparison_start IS NULL OR comparison_end IS NULL AND",
        )
        statements[drift] = [
            "ALTER TABLE local_dashboard_dataset DROP CHECK ck_dash_dataset_scope_comparison",
            f"ALTER TABLE local_dashboard_dataset ADD CONSTRAINT ck_dash_dataset_scope_comparison CHECK ({weakened})",
        ]
    for statement in statements[drift]:
        connection.exec_driver_sql(statement)
    connection.commit()

    def reject():
        with pytest.raises(RuntimeError, match="incompatible"):
            invoke(connection)

    assert capture_ddl(connection, reject) == []


@pytest.mark.parametrize(
    "row_kind", ["dataset", "build", "dependency", "pointer", "build_institution", "publication"]
)
def test_populated_domain_refuses_downgrade_before_destructive_sql(dashboard_connection, row_kind):
    connection = dashboard_connection
    invoke(connection)
    if row_kind in ("dataset", "dependency", "pointer", "publication"):
        connection.execute(dataset.insert().values(**header()))
    if row_kind in ("build", "build_institution", "publication"):
        connection.execute(build.insert().values(**build_header()))
    if row_kind == "dependency":
        connection.execute(
            dependency.insert().values(
                snapshot_id="a" * 64, kind="synthetic", version="v1", sha256="d" * 64
            )
        )
    elif row_kind == "pointer":
        connection.execute(
            pointer.insert().values(
                actor_ref="synthetic-dashboard-actor",
                scope_sha256="b" * 64,
                snapshot_id="a" * 64,
                generation=1,
                updated_at_utc=NOW,
            )
        )
    elif row_kind == "build_institution":
        connection.execute(
            institution.insert().values(build_id="synthetic-build", institution_id="100570000001")
        )
    elif row_kind == "publication":
        connection.execute(
            publication.insert().values(
                snapshot_id="a" * 64,
                build_id="synthetic-build",
                actor_ref="synthetic-dashboard-actor",
                scope_sha256="b" * 64,
                expected_generation=0,
                generation=1,
                lease_generation=1,
                owner_sha256="f" * 64,
                receipt_id="synthetic-publication",
                receipt_sha256="f" * 64,
                dataset_sha256="c" * 64,
                manifest_sha256="d" * 64,
                member_sha256="f" * 64,
                dependency_sha256="e" * 64,
                input_count=0,
                member_count=0,
                cell_count=0,
                dependency_count=0,
                published_at_utc=NOW,
            )
        )
    connection.commit()

    def reject():
        with pytest.raises(RuntimeError, match="evidence"):
            invoke(connection, "downgrade")

    assert capture_ddl(connection, reject) == []
    assert set(dashboard_metadata.tables) <= set(inspect(connection).get_table_names())


@pytest.mark.parametrize(
    "patch",
    [
        dict(snapshot_id="G" * 64),
        dict(cell_count=-1),
        dict(source_time_state="confirmed"),
        dict(window_end=date(2026, 11, 30)),
        dict(publication_receipt_id="synthetic-receipt"),
    ],
)
def test_native_header_checks_reject_invalid_rows(dashboard_connection, patch):
    connection = dashboard_connection
    invoke(connection)
    with pytest.raises(DBAPIError):
        connection.execute(dataset.insert().values(**(header() | patch)))


def test_native_actor_scope_pointer_cannot_reference_another_actor(dashboard_connection):
    connection = dashboard_connection
    invoke(connection)
    connection.execute(dataset.insert().values(**header()))
    with pytest.raises(DBAPIError):
        connection.execute(
            pointer.insert().values(
                actor_ref="another-actor",
                scope_sha256="b" * 64,
                snapshot_id="a" * 64,
                generation=1,
                updated_at_utc=NOW,
            )
        )
