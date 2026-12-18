"""Independent collection/health domain; only an injected online MySQL connection."""

import importlib.util
from pathlib import Path

from alembic import op
from sqlalchemy import Connection, inspect, select

from cardbi.local_validation.dashboard.collection_schema import collection_metadata

revision = "20261026_l04"
down_revision = "20261026_l03"
branch_labels = None
depends_on = None

_spec = importlib.util.spec_from_file_location(
    "_cardbi_l04_l03_validation", Path(__file__).with_name("20261026_l03_dashboard.py")
)
assert _spec is not None and _spec.loader is not None
_validation = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_validation)
_TABLES = tuple(collection_metadata.sorted_tables)


def _connection() -> Connection:
    connection = op.get_bind()
    version = connection.dialect.server_version_info
    if connection.dialect.name != "mysql" or version is None or version[:2] != (8, 4):
        raise RuntimeError("Collection migration requires validated injected MySQL 8.4 connection")
    return connection


def upgrade() -> None:
    connection = _connection()
    existing = set(inspect(connection).get_table_names())
    missing: dict[str, set[str]] = {}
    # No DDL until every surviving l04 table passes the reviewed full validator.
    # Only absent authored secondary indexes may be completed after CREATE TABLE.
    for table in _TABLES:
        if table.name in existing:
            missing[table.name] = _validation._assert_table(connection, table, partial=True)
    for table in _TABLES:
        if table.name not in existing:
            table.create(connection)
        else:
            for index in sorted(table.indexes, key=lambda i: str(i.name)):
                if index.name in missing[table.name]:
                    index.create(connection)
    for table in _TABLES:
        _validation._assert_table(connection, table)


def downgrade() -> None:
    connection = _connection()
    existing = set(inspect(connection).get_table_names())
    for table in _TABLES:
        if (
            table.name in existing
            and connection.execute(select(table).limit(1)).first() is not None
        ):
            raise RuntimeError("Collection evidence exists; downgrade refused")
    for table in _TABLES:
        if table.name in existing:
            _validation._assert_table(connection, table, partial=True)
    for table in reversed(_TABLES):
        if table.name in existing:
            table.drop(connection)
