"""Persist observed merchant and MCC rows and confirmed fraud source fields."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = "20261118_15"
down_revision = "20261118_13"
branch_labels = None
depends_on = None

FRAUD_TABLE = "ods_card_fraud_event_version"
MERCHANT_TABLE = "ods_card_merchant_version"
MCC_TABLE = "ods_card_mcc_version"
TABLE_OPTIONS = {
    "mysql_engine": "InnoDB",
    "mysql_charset": "utf8mb4",
    "mysql_collate": "utf8mb4_0900_as_cs",
}


def _batch_columns():
    return (
        sa.Column("row_version_id", mysql.BIGINT(unsigned=True), primary_key=True),
        sa.Column("batch_id", mysql.BIGINT(unsigned=True),
                  sa.ForeignKey("ingestion_batch.batch_id"), nullable=False),
        sa.Column("observed_date", sa.Date(), nullable=False),
        sa.Column("row_hash", sa.BINARY(32), nullable=False),
        sa.Column("source_row_number", mysql.BIGINT(unsigned=True), nullable=False),
    )


def upgrade() -> None:
    op.create_table(
        MERCHANT_TABLE, *_batch_columns(),
        sa.Column("institution_id", sa.String(64), nullable=False),
        sa.Column("merchant_id", sa.String(128), nullable=False),
        sa.Column("payment_channel_id", sa.String(64), nullable=False),
        sa.Column("merchant_name", sa.String(512)),
        sa.Column("parent_merchant_id", sa.String(128)),
        sa.Column("country_code", sa.String(16)),
        sa.Column("merchant_city", sa.String(128)),
        sa.Column("mcc_id", sa.String(64)),
        sa.Column("mcc_code", sa.String(32)),
        sa.Index("ix_card_merchant_lookup", "institution_id", "merchant_id",
                 "payment_channel_id", "observed_date"),
        **TABLE_OPTIONS,
    )
    op.create_table(
        MCC_TABLE, *_batch_columns(),
        sa.Column("mcc_id", sa.String(64), nullable=False),
        sa.Column("mcc_code", sa.String(32)),
        sa.Column("mcc_name", sa.String(256)),
        sa.Column("channel_family", sa.String(128)),
        sa.Index("ix_card_mcc_lookup", "mcc_id", "observed_date"),
        **TABLE_OPTIONS,
    )
    op.add_column(FRAUD_TABLE, sa.Column("original_trade_type", sa.String(64)))
    op.add_column(FRAUD_TABLE, sa.Column("original_trade_status", sa.String(64)))
    op.add_column(FRAUD_TABLE, sa.Column("parent_merchant_id", sa.String(128)))


def downgrade() -> None:
    for name in ("parent_merchant_id", "original_trade_status", "original_trade_type"):
        op.drop_column(FRAUD_TABLE, name)
    op.drop_table(MCC_TABLE)
    op.drop_table(MERCHANT_TABLE)
