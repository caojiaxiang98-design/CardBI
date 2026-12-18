"""Persist immutable results of the scoped CardBI analysis."""
from alembic import op
import sqlalchemy as sa

revision = "20261118_21"
down_revision = "20261118_19"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "collection_report_snapshot",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        mysql_engine="InnoDB", mysql_charset="utf8mb4",
    )


def downgrade() -> None:
    op.drop_table("collection_report_snapshot")
