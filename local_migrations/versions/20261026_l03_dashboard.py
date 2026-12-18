"""Independent dashboard tables; restart safely across MySQL implicit DDL commits.

Requires the existing online, validated injected MySQL connection boundary.
No configuration/DSN fallback, baseline DDL, pointer publication or evidence purge.
"""

import importlib.util
from pathlib import Path

from alembic import op
from sqlalchemy import CheckConstraint, Connection, Table, UniqueConstraint, inspect, select, text

from cardbi.local_validation.dashboard.schema import dashboard_metadata

revision = "20261026_l03"
down_revision = "20261020_l02"
branch_labels = None
depends_on = None

# Historical validators remain unchanged. Reuse their precise type/collation and
# precedence-preserving CHECK grammar, with l03-specific index/enforcement checks.
_spec = importlib.util.spec_from_file_location(
    "_cardbi_l03_l02_checks", Path(__file__).with_name("20261020_l02_controls.py")
)
assert _spec is not None and _spec.loader is not None
_checks = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_checks)
_baseline = _checks._baseline
_TABLES = tuple(dashboard_metadata.sorted_tables)


def _connection() -> Connection:
    connection = op.get_bind()
    version = connection.dialect.server_version_info
    if connection.dialect.name != "mysql" or version is None or version[:2] != (8, 4):
        raise RuntimeError("Dashboard migration requires validated injected MySQL 8.4 connection")
    return connection


def _foreign_action(value: str | None) -> str:
    """MySQL NO ACTION and an omitted action both mean restrictive behavior."""
    action = (value or "RESTRICT").upper()
    return "RESTRICT" if action == "NO ACTION" else action


def _assert_table(connection: Connection, table: Table, *, partial: bool = False) -> set[str]:
    """Validate a survivor fully before accepting it; return missing authored indexes.

    A CREATE TABLE commits before SQLAlchemy's separate CREATE INDEX statements.
    Only absent explicit secondary indexes can be completed on upgrade restart.
    Existing incompatible objects are never repaired or silently stamped.
    """
    _baseline._assert_existing_table(connection, table)
    catalog = inspect(connection)
    for column in catalog.get_columns(table.name):
        if column.get("default") is not None or column.get("computed") or column.get("identity"):
            raise RuntimeError("Dashboard restart found incompatible column defaults")
    default_schema = connection.dialect.default_schema_name
    expected_foreign = {
        str(fk.name): (
            tuple(link.parent.name for link in fk.elements),
            fk.referred_table.schema or default_schema,
            fk.referred_table.name,
            tuple(link.column.name for link in fk.elements),
            _foreign_action(fk.ondelete),
            _foreign_action(fk.onupdate),
        )
        for fk in table.foreign_key_constraints
    }
    reflected_foreign = catalog.get_foreign_keys(table.name)
    actual_foreign = {
        str(fk["name"]): (
            tuple(fk["constrained_columns"]),
            fk.get("referred_schema") or default_schema,
            fk["referred_table"],
            tuple(fk["referred_columns"]),
            _foreign_action(fk.get("options", {}).get("ondelete")),
            _foreign_action(fk.get("options", {}).get("onupdate")),
        )
        for fk in reflected_foreign
    }
    if actual_foreign != expected_foreign or len(actual_foreign) != len(reflected_foreign):
        raise RuntimeError("Dashboard restart found incompatible named foreign definition")
    expected_checks = {
        str(c.name): _checks._check_shape(
            str(
                c.sqltext.compile(
                    dialect=connection.dialect,
                    compile_kwargs={"literal_binds": True, "include_table": False},
                )
            )
        )
        for c in table.constraints
        if isinstance(c, CheckConstraint)
    }
    actual_checks = {
        str(c["name"]): _checks._check_shape(c["sqltext"])
        for c in catalog.get_check_constraints(table.name)
    }
    if actual_checks != expected_checks:
        raise RuntimeError("Dashboard restart found incompatible CHECK expression")
    enforced = {
        str(row[0]): str(row[1])
        for row in connection.execute(
            text(
                "SELECT CONSTRAINT_NAME, ENFORCED FROM information_schema.TABLE_CONSTRAINTS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=:table_name AND CONSTRAINT_TYPE='CHECK'"
            ),
            {"table_name": table.name},
        ).all()
    }
    if set(enforced) != set(expected_checks) or any(v != "YES" for v in enforced.values()):
        raise RuntimeError("Dashboard restart found incompatible CHECK enforcement")
    unique = {
        str(c.name): tuple(c.columns.keys())
        for c in table.constraints
        if isinstance(c, UniqueConstraint)
    }
    if {
        str(c["name"]): tuple(c["column_names"]) for c in catalog.get_unique_constraints(table.name)
    } != unique:
        raise RuntimeError("Dashboard restart found incompatible unique identity")
    expected_indexes = {
        str(i.name): (tuple(i.columns.keys()), bool(i.unique)) for i in table.indexes
    }
    expected_indexes.update({name: (columns, True) for name, columns in unique.items()})
    actual_indexes = {}
    for index in catalog.get_indexes(table.name):
        if index.get("dialect_options", {}).get("mysql_length") or index.get("column_sorting"):
            raise RuntimeError("Dashboard restart found incompatible index options")
        actual_indexes[str(index["name"])] = (
            tuple(index["column_names"]),
            bool(index.get("unique")),
        )
    missing = set(expected_indexes) - set(actual_indexes)
    supporting = {
        str(fk.name): tuple(link.parent.name for link in fk.elements)
        for fk in table.foreign_key_constraints
    }
    for name, shape in actual_indexes.items():
        if expected_indexes.get(name) == shape:
            continue
        # InnoDB creates a required FK support index during CREATE TABLE, before
        # separate authored CREATE INDEX DDL. It drops that implicit index when
        # the authored covering index is created. Accept only that restart state.
        if (
            partial
            and name in supporting
            and shape == (supporting[name], False)
            and any(
                authored_name in missing and columns[: len(shape[0])] == shape[0]
                for authored_name, (columns, _) in expected_indexes.items()
            )
        ):
            continue
        raise RuntimeError("Dashboard restart found incompatible index")
    if missing and (not partial or missing & set(unique)):
        raise RuntimeError("Dashboard restart found incompatible missing index")
    return missing


def upgrade() -> None:
    connection = _connection()
    existing = set(inspect(connection).get_table_names())
    missing: dict[str, set[str]] = {}
    # All surviving tables must pass before the first DDL; no baseline DDL occurs.
    for table in _TABLES:
        if table.name in existing:
            missing[table.name] = _assert_table(connection, table, partial=True)
    for table in _TABLES:
        if table.name not in existing:
            table.create(connection)
        else:
            for index in sorted(table.indexes, key=lambda i: str(i.name)):
                if index.name in missing[table.name]:
                    index.create(connection)
    for table in _TABLES:
        _assert_table(connection, table)


def downgrade() -> None:
    connection = _connection()
    existing = set(inspect(connection).get_table_names())
    # Check the entire new business domain before any destructive DDL. No deletes,
    # no l01/l02 budget changes. A prior empty downgrade may have dropped tables.
    for table in _TABLES:
        if (
            table.name in existing
            and connection.execute(select(table).limit(1)).first() is not None
        ):
            raise RuntimeError("Dashboard evidence exists; downgrade refused")
    for table in _TABLES:
        if table.name in existing:
            _assert_table(connection, table, partial=True)
    for table in reversed(_TABLES):
        if table.name in existing:
            table.drop(connection)
