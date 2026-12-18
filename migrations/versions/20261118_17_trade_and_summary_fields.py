"""Add confirmed transaction and merchant summary fields."""
from alembic import op
import sqlalchemy as sa

revision = "20261118_17"
down_revision = "20261118_15"
branch_labels = None
depends_on = None

TRADE = "ods_card_transaction_version"
SUMMARY = "ods_card_merchant_summary_version"
TRADE_TEXT = ("channel_product_type", "trade_scenario", "upstream_card_processor")
TRADE_AMOUNTS = ("surcharge_amount", "tip_amount", "vat_amount", "withholding_tax_amount")
SUMMARY_TEXT = ("merchant_type", "channel_name")


def upgrade() -> None:
    for name in TRADE_TEXT:
        op.add_column(TRADE, sa.Column(name, sa.String(128)))
    for name in TRADE_AMOUNTS:
        op.add_column(TRADE, sa.Column(name, sa.Numeric(24, 2)))
    for name in SUMMARY_TEXT:
        op.add_column(SUMMARY, sa.Column(name, sa.String(256)))


def downgrade() -> None:
    for name in reversed(SUMMARY_TEXT):
        op.drop_column(SUMMARY, name)
    for name in reversed(TRADE_TEXT + TRADE_AMOUNTS):
        op.drop_column(TRADE, name)
