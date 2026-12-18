"""Authored native l05 cases. Only a controller-injected isolated root capability.

Collect-only until approved. No environment fallback, provisioning or cleanup.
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

from cardbi.local_validation.dashboard.archive_schema import (
    archive_metadata,
    local_dashboard_archive as archive,
    local_dashboard_archive_filter as filters,
    local_dashboard_archive_institution as institution,
    local_dashboard_archive_audit as audit,
)
from cardbi.local_validation.dashboard.schema import (
    dashboard_metadata,
    local_dashboard_dataset as dataset,
    local_dashboard_build as build,
    local_dashboard_publication as publication,
)
from cardbi.local_validation.dashboard.collection_schema import collection_metadata
from cardbi.local_validation.schema import local_metadata, local_version_table
from tests.integration.local_validation.dashboard.test_migrations import (
    header as dataset_header,
    build_header,
)

ROOT = Path(__file__).resolve().parents[4]
NOW = datetime(2026, 10, 27, 1, 2, 3, 456789, tzinfo=UTC)
pytestmark = pytest.mark.integration
ARCHIVE_ROOT_CONNECTION = pytest.StashKey[Connection]()


def migration():
    spec = importlib.util.spec_from_file_location(
        "archive_l05_native", ROOT / "local_migrations/versions/20261026_l05_dashboard_archive.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def archive_root_connection(request):
    if Path(request.module.__file__).resolve() != Path(__file__).resolve():
        raise RuntimeError("Archive root capability is restricted to its owning module")
    connection = request.config.stash.get(ARCHIVE_ROOT_CONNECTION, None)
    if connection is None:
        pytest.skip("UNRUN: controller must inject isolated l04 root connection; no fallback")
    if not isinstance(connection, Connection) or connection.closed:
        raise RuntimeError("Archive capability requires an open SQLAlchemy Connection")
    url = connection.engine.url
    if (url.host, url.port, url.database, url.username) != (
        "127.0.0.1",
        3307,
        "cardbi_test",
        "root",
    ):
        raise RuntimeError("Archive capability endpoint/role refused")
    if connection.dialect.name != "mysql":
        raise RuntimeError("Archive capability requires MySQL")
    db, user, mode, version = connection.exec_driver_sql(
        "SELECT DATABASE(), CURRENT_USER(), @@SESSION.sql_mode, VERSION()"
    ).one()
    if db != "cardbi_test" or user.split("@", 1)[0] != "root" or not version.startswith("8.4."):
        raise RuntimeError("Archive native server identity refused")
    if not {"STRICT_TRANS_TABLES", "STRICT_ALL_TABLES"} & set(mode.split(",")):
        raise RuntimeError("Archive native tests require strict mode")
    expected = (
        set(local_metadata.tables)
        | set(dashboard_metadata.tables)
        | set(collection_metadata.tables)
        | {"local_alembic_version"}
    )
    existing = set(inspect(connection).get_table_names())
    if not expected <= existing or set(archive_metadata.tables) & existing:
        raise RuntimeError("Controller must supply complete l04 baseline and absent l05 tables")
    if connection.execute(select(local_version_table.c.version_num)).scalar_one() != "20261026_l04":
        raise RuntimeError("Archive baseline must be exactly l04")
    validator = migration()._validation
    for metadata in (dashboard_metadata, collection_metadata):
        for table in metadata.sorted_tables:
            validator._assert_table(connection, table)
    return connection  # Controller owns approved setup/reset/transaction/cleanup.


def invoke(connection, direction="upgrade"):
    with Operations.context(MigrationContext.configure(connection)):
        getattr(migration(), direction)()
    connection.commit()


def config(connection):
    value = Config(str(ROOT / "local-alembic.ini"))
    value.attributes["connection"] = connection
    return value


def seed_publication(connection):
    connection.execute(
        dataset.insert().values(**(dataset_header() | {"window_end": date(2026, 10, 23)}))
    )
    connection.execute(build.insert().values(**build_header()))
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


def header():
    return dict(
        archive_id="synthetic-archive",
        actor_ref="synthetic-dashboard-actor",
        idempotency_key_sha256="1" * 64,
        payload_sha256="2" * 64,
        query_sha256="3" * 64,
        dataset_sha256="c" * 64,
        snapshot_id="a" * 64,
        scope_sha256="f" * 64,
        window_start=date(2026, 10, 17),
        window_end=date(2026, 10, 18),
        comparison_start=None,
        comparison_end=None,
        institution_count=2,
        filter_count=0,
        state="queued",
        created_at_utc=NOW,
        expires_at_utc=NOW + timedelta(days=1),
        lease_owner=None,
        lease_generation=0,
        lease_expires_at_utc=None,
        safe_error=None,
        renderer_version="dashboard-svg.v2",
        css_version="dashboard-css.v1",
        template_sha256=None,
        css_sha256=None,
        chart_sha256=None,
        view_sha256=None,
        artifact_id=None,
        artifact_sha256=None,
        byte_count=None,
        receipt_id=None,
        receipt_sha256=None,
    )


def ready():
    return header() | dict(
        state="ready",
        template_sha256="a" * 64,
        css_sha256="b" * 64,
        chart_sha256="c" * 64,
        view_sha256="d" * 64,
        artifact_id="synthetic-artifact",
        artifact_sha256="e" * 64,
        byte_count=20971520,
        receipt_id="synthetic-receipt",
        receipt_sha256="f" * 64,
    )


def seed_archive(connection):
    seed_publication(connection)
    connection.execute(archive.insert().values(**header()))
    for alias in ("100570000001", "101590000109"):
        connection.execute(
            institution.insert().values(archive_id="synthetic-archive", institution_id=alias)
        )
    connection.commit()


def filter_row():
    return dict(
        archive_id="synthetic-archive",
        dimension="merchant_keys",
        ordinal=0,
        key_sha256="4" * 64,
        source_value=None,
        merchant_institution_id="100570000001",
        merchant_id="000 MID 商户",
    )


def audit_row():
    return dict(
        event_id="synthetic-event",
        archive_id="synthetic-archive",
        actor_ref="synthetic-dashboard-actor",
        snapshot_id="a" * 64,
        query_sha256="3" * 64,
        correlation_id="synthetic-correlation",
        purpose="current_filtered_dashboard",
        kind="download",
        field_policy="aggregate_dashboard.v1",
        byte_limit=20971520,
        occurred_at_utc=NOW,
        expires_at_utc=NOW + timedelta(days=1),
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


def test_native_l04_to_l05_preserves_older_rows_and_empty_downgrade(archive_root_connection):
    connection = archive_root_connection
    seed_publication(connection)
    older = {**local_metadata.tables, **dashboard_metadata.tables, **collection_metadata.tables}
    before = {
        name: (
            connection.exec_driver_sql(f"SHOW CREATE TABLE {name}").one()[1],
            connection.execute(select(table)).all(),
        )
        for name, table in older.items()
    }
    command.upgrade(config(connection), "20261026_l05")
    connection.commit()
    for table in archive_metadata.sorted_tables:
        migration()._validation._assert_table(connection, table)
    assert {
        name: (
            connection.exec_driver_sql(f"SHOW CREATE TABLE {name}").one()[1],
            connection.execute(select(table)).all(),
        )
        for name, table in older.items()
    } == before
    command.downgrade(config(connection), "20261026_l04")
    connection.commit()
    assert not set(archive_metadata.tables) & set(inspect(connection).get_table_names())
    assert (
        connection.execute(select(local_version_table.c.version_num)).scalar_one() == "20261026_l04"
    )


@pytest.mark.parametrize(
    "boundary", [*sorted(archive_metadata.tables), "ix_arch_due", "ix_arch_audit_identity"]
)
def test_native_durable_ddl_restart(archive_root_connection, boundary):
    connection = archive_root_connection
    fired = False

    def interrupt(conn, cursor, statement, parameters, context, executemany):
        nonlocal fired
        if (
            not fired
            and statement.lstrip().upper().startswith(("CREATE TABLE", "CREATE INDEX"))
            and boundary in statement
        ):
            fired = True
            raise RuntimeError("synthetic durable archive interruption")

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
def test_native_corrupt_survivor_prevents_ddl(archive_root_connection, drift):
    connection = archive_root_connection
    invoke(connection)
    ddl = {
        "default": ["ALTER TABLE local_dashboard_archive ALTER COLUMN state SET DEFAULT 'queued'"],
        "collation": [
            "ALTER TABLE local_dashboard_archive_filter MODIFY source_value VARCHAR(128) COLLATE utf8mb4_general_ci NULL"
        ],
        "unenforced": [
            "ALTER TABLE local_dashboard_archive ALTER CHECK ck_arch_ready NOT ENFORCED"
        ],
        "fk-action": [
            "ALTER TABLE local_dashboard_archive_filter DROP FOREIGN KEY fk_arch_filter_header",
            "ALTER TABLE local_dashboard_archive_filter ADD CONSTRAINT fk_arch_filter_header FOREIGN KEY (archive_id) REFERENCES local_dashboard_archive(archive_id) ON DELETE CASCADE",
        ],
        "index-order": [
            "DROP INDEX ix_arch_due ON local_dashboard_archive",
            "CREATE INDEX ix_arch_due ON local_dashboard_archive(created_at_utc,state,lease_expires_at_utc)",
        ],
    }
    for statement in ddl[drift]:
        connection.exec_driver_sql(statement)
    connection.commit()

    def reject():
        with pytest.raises(RuntimeError, match="incompatible"):
            invoke(connection)

    assert capture_ddl(connection, reject) == []


@pytest.mark.parametrize(
    "patch",
    [
        {"snapshot_id": "9" * 64},
        {"scope_sha256": "G" * 64},
        {"institution_count": 3},
        {"filter_count": 701},
        {"window_end": date(2026, 11, 17)},
        {"comparison_start": date(2026, 10, 15)},
        {"comparison_start": date(2026, 10, 17), "comparison_end": date(2026, 10, 18)},
        {"state": "retry"},
        {"lease_owner": "unpaired"},
        {"state": "building"},
        {"lease_generation": -1},
        {"artifact_id": "unpaired"},
        {"receipt_id": "unpaired"},
        {"expires_at_utc": NOW},
        {"safe_error": "private-path"},
    ],
)
def test_native_header_closed_constraints(archive_root_connection, patch):
    connection = archive_root_connection
    invoke(connection)
    seed_publication(connection)
    with pytest.raises(DBAPIError):
        connection.execute(archive.insert().values(**(header() | patch)))
    connection.rollback()


@pytest.mark.parametrize(
    "patch",
    [
        {"byte_count": 20971521},
        {"byte_count": 0},
        {"artifact_sha256": None},
        {"view_sha256": None},
        {"template_sha256": None},
        {"receipt_id": None},
        {"chart_sha256": None},
        {"css_sha256": None},
    ],
)
def test_native_ready_requires_proof_group_and_20mib_cap(archive_root_connection, patch):
    connection = archive_root_connection
    invoke(connection)
    seed_publication(connection)
    with pytest.raises(DBAPIError):
        connection.execute(archive.insert().values(**(ready() | patch)))
    connection.rollback()


@pytest.mark.parametrize(
    "patch",
    [
        {"dimension": "raw_pan"},
        {"ordinal": 100},
        {"source_value": "mixed"},
        {"merchant_id": None},
        {"merchant_institution_id": "unapproved"},
        {
            "dimension": "currencies",
            "source_value": "usd",
            "merchant_institution_id": None,
            "merchant_id": None,
        },
        {
            "dimension": "currencies",
            "source_value": None,
            "merchant_institution_id": None,
            "merchant_id": None,
        },
        {"key_sha256": "not-a-digest"},
    ],
)
def test_native_filter_null_arity_enum_currency_and_scope(archive_root_connection, patch):
    connection = archive_root_connection
    invoke(connection)
    seed_archive(connection)
    with pytest.raises(DBAPIError):
        connection.execute(filters.insert().values(**(filter_row() | patch)))
    connection.rollback()


@pytest.mark.parametrize(
    "patch",
    [
        {"actor_ref": "other"},
        {"query_sha256": "9" * 64},
        {"snapshot_id": "9" * 64},
        {"purpose": "all-data"},
        {"byte_limit": 20971521},
        {"expires_at_utc": NOW},
    ],
)
def test_native_audit_identity_policy_and_expiry(archive_root_connection, patch):
    connection = archive_root_connection
    invoke(connection)
    seed_archive(connection)
    with pytest.raises(DBAPIError):
        connection.execute(audit.insert().values(**(audit_row() | patch)))
    connection.rollback()


@pytest.mark.parametrize("kind", ["header", "institution", "filter", "audit"])
def test_native_any_new_evidence_blocks_first_drop(archive_root_connection, kind):
    connection = archive_root_connection
    invoke(connection)
    seed_archive(connection)
    if kind == "filter":
        connection.execute(filters.insert().values(**filter_row()))
    elif kind == "audit":
        connection.execute(audit.insert().values(**audit_row()))
    connection.commit()

    def reject():
        with pytest.raises(RuntimeError, match="evidence"):
            invoke(connection, "downgrade")

    assert capture_ddl(connection, reject) == []


def test_native_valid_subset_ready_composite_mid_idempotency_and_audit(archive_root_connection):
    connection = archive_root_connection
    invoke(connection)
    seed_publication(connection)
    connection.execute(
        archive.insert().values(**(ready() | {"institution_count": 1, "filter_count": 1}))
    )
    connection.execute(
        institution.insert().values(archive_id="synthetic-archive", institution_id="100570000001")
    )
    connection.execute(filters.insert().values(**filter_row()))
    connection.execute(audit.insert().values(**audit_row()))
    connection.commit()
    assert connection.execute(select(filters.c.merchant_id)).scalar_one() == "000 MID 商户"
    assert connection.execute(select(archive.c.byte_count)).scalar_one() == 20971520
    with pytest.raises(DBAPIError):
        connection.execute(archive.insert().values(**(header() | {"archive_id": "duplicate-key"})))
    connection.rollback()
    with pytest.raises(DBAPIError):
        connection.execute(filters.insert().values(**(filter_row() | {"ordinal": 1})))
    connection.rollback()


@pytest.mark.parametrize(
    "patch",
    [
        {"window_start": date(2026, 10, 1), "window_end": date(2026, 10, 31)},
        {
            "window_start": date(2026, 10, 1),
            "window_end": date(2026, 10, 15),
            "comparison_start": date(2026, 9, 1),
            "comparison_end": date(2026, 9, 15),
        },
    ],
)
def test_native_exact_analysis_union_boundaries(archive_root_connection, patch):
    # Structural date scope only; snapshot-subset attestation is future service work.
    connection = archive_root_connection
    invoke(connection)
    seed_publication(connection)
    connection.execute(archive.insert().values(**(header() | patch)))
    connection.commit()


@pytest.mark.parametrize(
    "patch",
    [
        {"comparison_start": date(2026, 10, 10), "comparison_end": date(2026, 10, 12)},
        {
            "window_start": date(2026, 10, 1),
            "window_end": date(2026, 10, 16),
            "comparison_start": date(2026, 9, 1),
            "comparison_end": date(2026, 9, 16),
        },
    ],
)
def test_native_misaligned_or_32_day_comparison_rejected(archive_root_connection, patch):
    connection = archive_root_connection
    invoke(connection)
    seed_publication(connection)
    with pytest.raises(DBAPIError):
        connection.execute(archive.insert().values(**(header() | patch)))
    connection.rollback()
