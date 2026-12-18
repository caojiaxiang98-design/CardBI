"""Persist contained process launch before source execution is released."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = "20261007_07"
down_revision = "20261007_06"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("smartbi_extraction_attempt") as batch:
        batch.add_column(
            sa.Column("source_launch_id", mysql.CHAR(32, collation="utf8mb4_0900_bin"))
        )
        batch.add_column(sa.Column("source_launch_pid", mysql.BIGINT(unsigned=True)))
        batch.add_column(sa.Column("source_launched_at_utc", mysql.DATETIME(fsp=6)))
        batch.drop_constraint("ck_smartbi_source_effect_state", type_="check")
        batch.create_check_constraint(
            "ck_smartbi_source_effect_state",
            "source_effect_state IN ('none','active','launched','unknown','stopped')",
        )
        batch.create_check_constraint(
            op.f("ck_smartbi_launch_identity"),
            "(source_launch_id IS NULL AND source_launch_pid IS NULL AND source_launched_at_utc IS NULL "
            "AND source_effect_state<>'launched') OR "
            "(source_launch_id IS NOT NULL AND source_launch_pid IS NOT NULL "
            "AND source_launch_pid>0 AND source_launch_pid<4294967296 "
            "AND source_launched_at_utc IS NOT NULL)",
        )


def downgrade() -> None:
    if (
        op.get_bind()
        .exec_driver_sql(
            "SELECT COUNT(*) FROM smartbi_extraction_attempt WHERE source_launch_id IS NOT NULL"
        )
        .scalar_one()
    ):
        raise RuntimeError("source launch evidence exists; downgrade refused")
    with op.batch_alter_table("smartbi_extraction_attempt") as batch:
        batch.drop_constraint(op.f("ck_smartbi_launch_identity"), type_="check")
        batch.drop_constraint("ck_smartbi_source_effect_state", type_="check")
        batch.create_check_constraint(
            "ck_smartbi_source_effect_state",
            "source_effect_state IN ('none','active','unknown','stopped')",
        )
        batch.drop_column("source_launched_at_utc")
        batch.drop_column("source_launch_pid")
        batch.drop_column("source_launch_id")
