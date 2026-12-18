"""Persist fail-closed SmartBI source-effect lifecycle evidence."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


revision = "20261007_04"
down_revision = "20260930_03"
branch_labels = None
depends_on = None

_COLLATION = "utf8mb4_0900_bin"


def upgrade() -> None:
    connection = op.get_bind()
    columns = {
        item["name"] for item in sa.inspect(connection).get_columns("smartbi_extraction_attempt")
    }
    with op.batch_alter_table("smartbi_extraction_attempt") as batch:
        if "source_effect_state" not in columns:
            batch.add_column(
                sa.Column(
                    "source_effect_state",
                    mysql.VARCHAR(16, collation=_COLLATION),
                    nullable=False,
                    server_default="none",
                )
            )
        for name in (
            "source_effect_started_at_utc",
            "source_effect_stopped_at_utc",
            "source_effect_resolved_at_utc",
        ):
            if name not in columns:
                batch.add_column(sa.Column(name, mysql.DATETIME(fsp=6), nullable=True))
        if "source_effect_resolution" not in columns:
            batch.add_column(
                sa.Column(
                    "source_effect_resolution",
                    mysql.VARCHAR(32, collation=_COLLATION),
                    nullable=True,
                )
            )
    connection.exec_driver_sql(
        "UPDATE smartbi_extraction_attempt SET source_effect_state='unknown', "
        "source_effect_started_at_utc=started_at_utc, "
        "source_effect_stopped_at_utc=NULL"
    )
    checks = {
        item["name"]
        for item in sa.inspect(connection).get_check_constraints("smartbi_extraction_attempt")
    }
    indexes = {
        item["name"] for item in sa.inspect(connection).get_indexes("smartbi_extraction_attempt")
    }
    with op.batch_alter_table("smartbi_extraction_attempt") as batch:
        if "ck_smartbi_source_effect_state" not in checks:
            batch.create_check_constraint(
                "ck_smartbi_source_effect_state",
                "source_effect_state IN ('none','active','unknown','stopped')",
            )
        if "ck_smartbi_source_effect_resolution" not in checks:
            batch.create_check_constraint(
                "ck_smartbi_source_effect_resolution",
                "source_effect_resolution IS NULL OR "
                "source_effect_resolution='process_absence_verified'",
            )
        if "ix_smartbi_attempt_unresolved_effect" not in indexes:
            batch.create_index(
                "ix_smartbi_attempt_unresolved_effect",
                ["unit_id", "source_effect_state", "attempt_id"],
            )


def downgrade() -> None:
    connection = op.get_bind()
    columns = {
        item["name"] for item in sa.inspect(connection).get_columns("smartbi_extraction_attempt")
    }
    if "source_effect_state" in columns:
        evidence = connection.exec_driver_sql(
            "SELECT COUNT(*) FROM smartbi_extraction_attempt WHERE source_effect_state<>'none' "
            "OR source_effect_started_at_utc IS NOT NULL OR source_effect_stopped_at_utc IS NOT NULL "
            "OR source_effect_resolution IS NOT NULL OR source_effect_resolved_at_utc IS NOT NULL"
        ).scalar_one()
        if evidence:
            raise RuntimeError("source effect evidence exists; downgrade refused")
    checks = {
        item["name"]
        for item in sa.inspect(connection).get_check_constraints("smartbi_extraction_attempt")
    }
    indexes = {
        item["name"] for item in sa.inspect(connection).get_indexes("smartbi_extraction_attempt")
    }
    with op.batch_alter_table("smartbi_extraction_attempt") as batch:
        if "ix_smartbi_attempt_unresolved_effect" in indexes:
            batch.drop_index("ix_smartbi_attempt_unresolved_effect")
        for name in (
            "ck_smartbi_source_effect_resolution",
            "ck_smartbi_source_effect_state",
        ):
            if name in checks:
                batch.drop_constraint(name, type_="check")
        for name in (
            "source_effect_resolved_at_utc",
            "source_effect_resolution",
            "source_effect_stopped_at_utc",
            "source_effect_started_at_utc",
            "source_effect_state",
        ):
            if name in columns:
                batch.drop_column(name)
