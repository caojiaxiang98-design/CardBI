"""Add confirmed SmartBI wallet bill and transaction measures."""
from alembic import op
import sqlalchemy as sa

revision = "20261118_13"
down_revision = "20261118_11"
branch_labels = None
depends_on = None

TABLE = "ods_card_wallet_daily_version"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("bill_id", sa.String(128)))
    op.add_column(TABLE, sa.Column("success_amount", sa.Numeric(24, 2)))
    op.add_column(TABLE, sa.Column("net_amount", sa.Numeric(24, 2)))
    op.add_column(TABLE, sa.Column("net_count", sa.BigInteger()))


def downgrade() -> None:
    for name in ("net_count", "net_amount", "success_amount", "bill_id"):
        op.drop_column(TABLE, name)
