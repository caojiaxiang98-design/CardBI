"""Add durable collection jobs and progress records."""
from alembic import op
import sqlalchemy as sa

revision = "20261118_19"
down_revision = "20261118_17"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "collection_job",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column("config_digest", sa.String(64), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("retry_of", sa.String(32), sa.ForeignKey("collection_job.id")),
        sa.Index("ix_collection_job_request_digest", "request_digest"),
        sa.Index("ix_collection_job_created_at", "created_at"),
        mysql_engine="InnoDB", mysql_charset="utf8mb4",
    )
    op.create_table(
        "collection_unit",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("job_id", sa.String(32), sa.ForeignKey("collection_job.id"), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("parameters", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("result", sa.JSON()),
        sa.Column("resolved_at", sa.DateTime()),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("job_id", "position", name="uq_collection_unit_position"),
        sa.Index("ix_collection_unit_status", "status", "resolved_at"),
        mysql_engine="InnoDB", mysql_charset="utf8mb4",
    )


def downgrade() -> None:
    op.drop_table("collection_unit")
    op.drop_table("collection_job")
