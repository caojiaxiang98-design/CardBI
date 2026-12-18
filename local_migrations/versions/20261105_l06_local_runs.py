"""NONFORMAL observed-file ledger; injected MySQL 8.4 only, no baseline DDL."""

import importlib.util
from pathlib import Path

from alembic import op
from sqlalchemy import Connection, inspect, select

from cardbi.local_validation.dashboard.archive_schema import archive_metadata
from cardbi.local_validation.dashboard.collection_schema import collection_metadata
from cardbi.local_validation.dashboard.local_runs.schema import metadata
from cardbi.local_validation.dashboard.schema import dashboard_metadata
from cardbi.local_validation.schema import local_metadata, local_version_table

revision = "20261105_l06"
down_revision = "20261026_l05"
branch_labels = None
depends_on = None

_spec = importlib.util.spec_from_file_location(
    "_cardbi_l06_l03_validation", Path(__file__).with_name("20261026_l03_dashboard.py")
)
assert _spec is not None and _spec.loader is not None
_validation = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_validation)
_TABLES = tuple(metadata.sorted_tables)
_BASELINE = tuple(table for domain in (
    local_metadata, dashboard_metadata, collection_metadata, archive_metadata
) for table in domain.sorted_tables)


def _connection() -> Connection:
    connection = op.get_bind()
    version = connection.dialect.server_version_info
    if connection.dialect.name != "mysql" or version is None or version[:2] != (8, 4):
        raise RuntimeError("Local run migration requires validated injected MySQL 8.4 connection")
    return connection


def _assert_head(connection: Connection, expected: str) -> None:
    if tuple(connection.execute(select(local_version_table.c.version_num)).scalars()) != (expected,):
        raise RuntimeError("Local run migration requires exact local baseline head")


def _assert_baseline(connection: Connection, existing: set[str], expected: str) -> None:
    if not {table.name for table in _BASELINE} <= existing:
        raise RuntimeError("Local run migration requires complete local baseline")
    _assert_head(connection, expected)
    for table in _BASELINE:
        if table.name in local_metadata.tables:
            # Preserve l01/l02's historical grammar (including authored BETWEEN).
            _validation._baseline._assert_existing_table(connection, table)
        else:
            _validation._assert_table(connection, table)


def upgrade() -> None:
    connection = _connection()
    existing = set(inspect(connection).get_table_names())
    _assert_baseline(connection, existing, down_revision)
    missing: dict[str, set[str]] = {}
    # Validate every survivor before any implicitly committed DDL, as in l05.
    for table in _TABLES:
        if table.name in existing:
            missing[table.name] = _validation._assert_table(connection, table, partial=True)
    for table in _TABLES:
        if table.name not in existing:
            table.create(connection)
        else:
            for index in sorted(table.indexes, key=lambda item: str(item.name)):
                if index.name in missing[table.name]:
                    index.create(connection)
    for table in _TABLES:
        _validation._assert_table(connection, table)


def downgrade() -> None:
    connection = _connection()
    existing = set(inspect(connection).get_table_names())
    _assert_baseline(connection, existing, revision)
    # Any row in any new table vetoes every drop. Never delete audit/tombstones.
    for table in _TABLES:
        if table.name in existing and connection.execute(select(table).limit(1)).first() is not None:
            raise RuntimeError("Local run evidence exists; downgrade refused")
    for table in _TABLES:
        if table.name in existing:
            _validation._assert_table(connection, table, partial=True)
    for table in reversed(_TABLES):
        if table.name in existing:
            table.drop(connection)
