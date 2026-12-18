"""Type SmartBI attempt identities and orphan recovery evidence."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


revision = "20260930_03"
down_revision = "20260929_02"
branch_labels = None
depends_on = None

_COLLATION = "utf8mb4_0900_bin"


def _text(name: str, length: int, *, nullable: bool = True) -> sa.Column[object]:
    return sa.Column(name, mysql.VARCHAR(length, collation=_COLLATION), nullable=nullable)


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    columns = {item["name"] for item in inspector.get_columns("smartbi_extraction_attempt")}
    with op.batch_alter_table("smartbi_extraction_attempt") as batch:
        additions = (
            _text("source_run_id", 64),
            sa.Column("source_attempt", mysql.INTEGER(unsigned=True)),
            sa.Column("retry_ordinal", mysql.TINYINT(unsigned=True)),
            _text("attempt_kind", 16),
            _text("orphan_kind", 32),
            _text("orphan_location", 32),
        )
        for column in additions:
            if column.name not in columns:
                batch.add_column(column)
    checks = {
        item["name"]
        for item in sa.inspect(connection).get_check_constraints("smartbi_extraction_attempt")
    }
    with op.batch_alter_table("smartbi_extraction_attempt") as batch:
        if "ck_smartbi_attempt_kind" not in checks:
            batch.create_check_constraint(
                "ck_smartbi_attempt_kind",
                "attempt_kind IS NULL OR attempt_kind IN ('source','cancellation')",
            )
        if "ck_smartbi_retry_ordinal" not in checks:
            batch.create_check_constraint(
                "ck_smartbi_retry_ordinal",
                "retry_ordinal IS NULL OR retry_ordinal BETWEEN 1 AND 6",
            )
        if "ck_smartbi_orphan_kind" not in checks:
            batch.create_check_constraint(
                "ck_smartbi_orphan_kind",
                "orphan_kind IS NULL OR orphan_kind IN ('retained_copy_file','raw_package_directory')",
            )
        if "ck_smartbi_orphan_location" not in checks:
            batch.create_check_constraint(
                "ck_smartbi_orphan_location",
                "orphan_location IS NULL OR orphan_location='managed_staging'",
            )


def downgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    columns = {item["name"] for item in inspector.get_columns("smartbi_extraction_attempt")}
    typed_columns = tuple(
        name
        for name in (
            "source_run_id",
            "source_attempt",
            "retry_ordinal",
            "attempt_kind",
            "orphan_kind",
            "orphan_location",
        )
        if name in columns
    )
    if typed_columns:
        predicate = " OR ".join(f"{name} IS NOT NULL" for name in typed_columns)
        unsupported = connection.exec_driver_sql(
            f"SELECT COUNT(*) FROM smartbi_extraction_attempt WHERE {predicate}"
        ).scalar_one()
        if unsupported:
            raise RuntimeError(
                "smartbi typed attempt evidence downgrade refused: typed attempt evidence exists"
            )
    checks = {
        item["name"]
        for item in sa.inspect(connection).get_check_constraints("smartbi_extraction_attempt")
    }
    with op.batch_alter_table("smartbi_extraction_attempt") as batch:
        for name in (
            "ck_smartbi_orphan_location",
            "ck_smartbi_orphan_kind",
            "ck_smartbi_retry_ordinal",
            "ck_smartbi_attempt_kind",
        ):
            if name in checks:
                batch.drop_constraint(name, type_="check")
        for name in (
            "orphan_location",
            "orphan_kind",
            "attempt_kind",
            "retry_ordinal",
            "source_attempt",
            "source_run_id",
        ):
            if name in columns:
                batch.drop_column(name)
