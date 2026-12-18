"""Local queue/ledger/input/snapshot domain, independent of formal revision10."""

from datetime import UTC, datetime
import re

from alembic import op
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Connection,
    String,
    Table,
    UniqueConstraint,
    inspect,
    select,
)
from sqlalchemy.schema import AddConstraint, DropConstraint

from cardbi.local_validation.schema import QUEUE_GATE_ID, local_l01_metadata as local_metadata

# Explicit historical inventory freeze; l02 alone owns additive control DDL.
local_event = local_metadata.tables["local_event"]

revision = "20261019_l01"
down_revision = None
branch_labels = None
depends_on = None


def _assert_existing_table(
    connection: Connection, table: Table, *, allow_deferred: bool = False
) -> None:
    """A restart accepts authored DDL only; checkfirst alone masks drift."""
    catalog = inspect(connection)
    options = catalog.get_table_options(table.name)
    if (
        options.get("mysql_engine", "").lower() != "innodb"
        or options.get("mysql_collate") != "utf8mb4_0900_bin"
        or options.get("mysql_default_charset", "utf8mb4").lower() != "utf8mb4"
        or options.get("mysql_charset", "utf8mb4").lower() != "utf8mb4"
    ):
        raise RuntimeError("Local migration restart found incompatible authored table")
    columns = {column["name"]: column for column in catalog.get_columns(table.name)}
    if set(columns) != set(table.c.keys()):
        raise RuntimeError("Local migration restart found incompatible authored table")
    for column in table.c:
        actual = columns[column.name]
        expected_type = column.type.compile(dialect=connection.dialect).upper()
        actual_type = actual["type"].compile(dialect=connection.dialect).upper()
        expected_collation = getattr(column.type, "collation", None)
        actual_collation = getattr(actual["type"], "collation", None) or options["mysql_collate"]
        if expected_collation and expected_collation != actual_collation:
            raise RuntimeError(
                "Local migration restart found incompatible authored column collation"
            )
        if isinstance(column.type, String):
            # SHOW CREATE reflection may spell the same inherited charset as
            # VARCHAR(...) CHARACTER SET UTF8MB4. Verify charset independently
            # before removing its redundant spelling from the type comparison.
            reflected_charset = getattr(actual["type"], "charset", None)
            compiled_charset = re.search(r" CHARACTER SET (\w+)", actual_type)
            effective_charset = reflected_charset or (
                compiled_charset.group(1)
                if compiled_charset
                else options.get("mysql_default_charset", options.get("mysql_charset", "utf8mb4"))
            )
            if (
                effective_charset.lower() != "utf8mb4"
                or compiled_charset is not None
                and compiled_charset.group(1).lower() != "utf8mb4"
                or actual_collation != "utf8mb4_0900_bin"
            ):
                raise RuntimeError(
                    "Local migration restart found incompatible authored column charset"
                )
            expected_type = re.sub(r" CHARACTER SET \w+", "", expected_type)
            actual_type = re.sub(r" CHARACTER SET \w+", "", actual_type)
        expected_type = re.sub(r" COLLATE \S+", "", expected_type)
        actual_type = re.sub(r" COLLATE \S+", "", actual_type)
        if isinstance(column.type, Boolean):
            expected_type = "TINYINT(1)"
        if actual_type != expected_type or actual["nullable"] != column.nullable:
            raise RuntimeError("Local migration restart found incompatible authored column")
    if tuple(catalog.get_pk_constraint(table.name)["constrained_columns"]) != tuple(
        table.primary_key.columns.keys()
    ):
        raise RuntimeError("Local migration restart found incompatible authored primary key")
    unique = {tuple(item["column_names"]) for item in catalog.get_unique_constraints(table.name)}
    expected_unique = {
        tuple(item.columns.keys())
        for item in table.constraints
        if isinstance(item, UniqueConstraint)
    }
    if unique != expected_unique:
        raise RuntimeError("Local migration restart found incompatible authored unique keys")
    foreign = {
        (
            tuple(item["constrained_columns"]),
            item["referred_table"],
            tuple(item["referred_columns"]),
        )
        for item in catalog.get_foreign_keys(table.name)
    }
    expected_foreign = {
        (
            tuple(fk.parent.name for fk in item.elements),
            item.elements[0].column.table.name,
            tuple(fk.column.name for fk in item.elements),
        )
        for item in table.foreign_key_constraints
        if not (allow_deferred and item.use_alter)
    }
    if allow_deferred:
        foreign = {item for item in foreign if item[0] != ("source_unit_id", "active_attempt_id")}
    if foreign != expected_foreign:
        raise RuntimeError("Local migration restart found incompatible authored foreign keys")

    # MySQL adds parentheses/backticks and lowercases SQL operators in SHOW CREATE.
    def normalize(sql: str) -> str:
        return re.sub(r"[\s`()]+", "", sql.replace("_utf8mb4", "")).casefold()

    expected_checks = {
        normalize(
            str(
                item.sqltext.compile(
                    dialect=connection.dialect,
                    compile_kwargs={"literal_binds": True, "include_table": False},
                )
            )
        )
        for item in table.constraints
        if isinstance(item, CheckConstraint)
    }
    actual_checks = {
        normalize(item["sqltext"]) for item in catalog.get_check_constraints(table.name)
    }
    if actual_checks != expected_checks:
        raise RuntimeError("Local migration restart found incompatible authored checks")


def upgrade() -> None:
    connection = op.get_bind()
    # MySQL DDL implicitly commits. checkfirst supports interruption between
    # CREATE statements; verify existing tables before accepting a restart.
    existing = set(inspect(connection).get_table_names())
    for table in local_metadata.sorted_tables:
        if table.name in existing:
            _assert_existing_table(connection, table, allow_deferred=True)
        else:
            table.create(connection)
    active = next(
        fk
        for fk in local_metadata.tables["local_source_unit"].foreign_key_constraints
        if fk.use_alter
    )
    foreign_keys = inspect(connection).get_foreign_keys("local_source_unit")
    if active.name not in {fk["name"] for fk in foreign_keys}:
        connection.execute(AddConstraint(active))
    for table in local_metadata.sorted_tables:
        _assert_existing_table(connection, table)
    if (
        connection.execute(
            select(local_event.c.event_id).where(local_event.c.event_id == QUEUE_GATE_ID)
        ).first()
        is None
    ):
        connection.execute(
            local_event.insert().values(
                event_id=QUEUE_GATE_ID,
                actor_ref="system",
                action="queue_gate",
                object_ref="local",
                safe_code=None,
                correlation_id=QUEUE_GATE_ID,
                occurred_at_utc=datetime.now(UTC),
            )
        )


def downgrade() -> None:
    connection = op.get_bind()
    # Refuse before the first DROP, including plans and permanent tombstones.
    for table in local_metadata.sorted_tables:
        query = select(table).limit(1)
        if table is local_event:
            query = query.where(table.c.event_id != QUEUE_GATE_ID)
        if connection.execute(query).first() is not None:
            raise RuntimeError("Local evidence exists; downgrade refused")
    active = next(
        fk
        for fk in local_metadata.tables["local_source_unit"].foreign_key_constraints
        if fk.use_alter
    )
    connection.execute(DropConstraint(active))
    for table in reversed(local_metadata.sorted_tables):
        table.drop(connection)
