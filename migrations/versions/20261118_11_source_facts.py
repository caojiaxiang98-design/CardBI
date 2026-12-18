"""Create the five CardBI source fact tables."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = "20261118_11"
down_revision = "20261009_09"
branch_labels = None
depends_on = None


def _columns(lengths):
    return [sa.Column(name, sa.String(length)) for name, length in lengths.items()]


def upgrade() -> None:
    op.create_table(
        "ods_card_transaction_version",
        sa.Column("row_version_id", mysql.BIGINT(unsigned=True), primary_key=True),
        sa.Column("batch_id", mysql.BIGINT(unsigned=True), sa.ForeignKey("ingestion_batch.batch_id"), nullable=False),
        sa.Column("row_hash", sa.BINARY(32), nullable=False),
        sa.Column("source_row_number", mysql.BIGINT(unsigned=True)),
        *_columns({
            "institution_id": 64,
            "payment_channel_id": 64,
            "payment_channel_id_raw": 64,
            "payment_channel_name": 256,
            "payment_type_id": 64,
            "payment_type_name": 256,
            "channel_id": 64,
            "channel_name": 256,
            "institution_name": 256,
            "trade_time_source": 64,
            "system_trace_no": 128,
            "system_reference_no": 128,
            "third_party_order_no": 256,
            "original_system_reference_no": 128,
            "acquirer_reference_no": 128,
            "retrieval_reference_no": 128,
            "merchant_id": 128,
            "merchant_name": 512,
            "trade_type_raw": 64,
            "trade_type": 64,
            "card_type_raw": 64,
            "card_type": 64,
            "currency_raw": 32,
            "currency": 16,
            "trade_status_raw": 64,
            "trade_status": 32,
            "source_status_code": 64,
            "bin6": 6,
            "amount_band_source": 128,
            "three_ds_tag_raw": 64,
            "payment_response_code": 64,
            "risk_response_code": 64,
            "reversal_flag_raw": 32,
        }),
        sa.Column("business_date", sa.Date(), nullable=False),
        sa.Column("trade_time_utc", mysql.DATETIME(fsp=6)),
        sa.Column("trade_hour", mysql.TINYINT(unsigned=True)),
        sa.Column("trade_amount", sa.Numeric(24, 2)),
        sa.Column("merchandise_amount", sa.Numeric(24, 2)),
        sa.Column("three_ds_fee", sa.Numeric(24, 2)),
        sa.Column("payment_response_description", sa.Text()),
        sa.Column("risk_response_description", sa.Text()),
        sa.Index("ix_card_transaction_scope", "institution_id", "payment_channel_id", "business_date"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_as_cs",
    )
    op.create_table(
        "ods_card_merchant_summary_version",
        sa.Column("row_version_id", mysql.BIGINT(unsigned=True), primary_key=True),
        sa.Column("batch_id", mysql.BIGINT(unsigned=True), sa.ForeignKey("ingestion_batch.batch_id"), nullable=False),
        sa.Column("row_hash", sa.BINARY(32), nullable=False),
        sa.Column("source_row_number", mysql.BIGINT(unsigned=True)),
        *_columns({
            "institution_id": 64,
            "payment_channel_id": 64,
            "payment_channel_name": 256,
            "channel_id": 64,
            "merchant_id": 128,
            "merchant_name": 512,
            "trade_type": 64,
            "trade_status": 64,
            "card_type": 64,
            "currency": 16,
        }),
        sa.Column("business_date", sa.Date(), nullable=False),
        sa.Column("in_period_flag", mysql.TINYINT(unsigned=True)),
        sa.Column("order_count", mysql.BIGINT(unsigned=True)),
        sa.Column("order_amount", sa.Numeric(24, 2)),
        sa.Column("three_ds_count", mysql.BIGINT(unsigned=True)),
        sa.Column("chargeback_count", mysql.BIGINT(unsigned=True)),
        sa.Column("chargeback_amount", sa.Numeric(24, 2)),
        sa.Column("fraud_count", mysql.BIGINT(unsigned=True)),
        sa.Column("fraud_amount", sa.Numeric(24, 2)),
        sa.Column("risk_count", mysql.BIGINT(unsigned=True)),
        sa.Column("risk_amount", sa.Numeric(24, 2)),
        sa.Index("ix_card_merchant_summary_scope", "payment_channel_id", "business_date"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_as_cs",
    )
    op.create_table(
        "ods_card_chargeback_event_version",
        sa.Column("row_version_id", mysql.BIGINT(unsigned=True), primary_key=True),
        sa.Column("batch_id", mysql.BIGINT(unsigned=True), sa.ForeignKey("ingestion_batch.batch_id"), nullable=False),
        sa.Column("row_hash", sa.BINARY(32), nullable=False),
        sa.Column("source_row_number", mysql.BIGINT(unsigned=True)),
        *_columns({
            "event_time_source": 64,
            "original_trade_time_source": 64,
            "channel_id": 64,
            "channel_name": 256,
            "merchant_id": 128,
            "merchant_name": 512,
            "bin6": 6,
            "card_type": 64,
            "reason_code": 64,
            "fraud_flag": 64,
            "currency": 16,
            "status": 64,
            "three_ds_tag_raw": 64,
        }),
        sa.Column("event_date", sa.Date(), nullable=False),
        sa.Column("event_time_utc", mysql.DATETIME(fsp=6)),
        sa.Column("original_trade_time_utc", mysql.DATETIME(fsp=6)),
        sa.Column("reason", sa.Text()),
        sa.Column("amount", sa.Numeric(24, 2)),
        sa.Column("three_ds_fee", sa.Numeric(24, 2)),
        sa.Index("ix_card_chargeback_event_scope", "event_date"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_as_cs",
    )
    op.create_table(
        "ods_card_fraud_event_version",
        sa.Column("row_version_id", mysql.BIGINT(unsigned=True), primary_key=True),
        sa.Column("batch_id", mysql.BIGINT(unsigned=True), sa.ForeignKey("ingestion_batch.batch_id"), nullable=False),
        sa.Column("row_hash", sa.BINARY(32), nullable=False),
        sa.Column("source_row_number", mysql.BIGINT(unsigned=True)),
        *_columns({
            "event_time_source": 64,
            "original_trade_time_source": 64,
            "institution_id": 64,
            "channel_id": 64,
            "merchant_id": 128,
            "merchant_name": 512,
            "bin6": 6,
            "card_type": 64,
            "currency": 16,
            "fraud_code": 64,
            "fraud_type": 256,
            "three_ds_tag_raw": 64,
        }),
        sa.Column("event_date", sa.Date(), nullable=False),
        sa.Column("event_time_utc", mysql.DATETIME(fsp=6)),
        sa.Column("original_trade_time_utc", mysql.DATETIME(fsp=6)),
        sa.Column("amount", sa.Numeric(24, 2)),
        sa.Column("three_ds_fee", sa.Numeric(24, 2)),
        sa.Index("ix_card_fraud_event_scope", "event_date", "institution_id"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_as_cs",
    )
    op.create_table(
        "ods_card_wallet_daily_version",
        sa.Column("row_version_id", mysql.BIGINT(unsigned=True), primary_key=True),
        sa.Column("batch_id", mysql.BIGINT(unsigned=True), sa.ForeignKey("ingestion_batch.batch_id"), nullable=False),
        sa.Column("row_hash", sa.BINARY(32), nullable=False),
        sa.Column("source_row_number", mysql.BIGINT(unsigned=True)),
        *_columns({
            "merchant_id": 128,
            "institution_id": 64,
            "institution_name": 256,
            "payment_channel_id": 64,
            "payment_channel_name": 256,
            "wallet_type": 128,
            "wallet_type_secondary": 128,
            "currency": 16,
        }),
        sa.Column("business_date", sa.Date(), nullable=False),
        sa.Column("success_count", mysql.BIGINT(unsigned=True)),
        sa.Column("refund_count", mysql.BIGINT(unsigned=True)),
        sa.Column("refund_amount", sa.Numeric(24, 2)),
        sa.Index("ix_card_wallet_daily_scope", "business_date", "payment_channel_id"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_as_cs",
    )


def downgrade() -> None:
    op.drop_table("ods_card_wallet_daily_version")
    op.drop_table("ods_card_fraud_event_version")
    op.drop_table("ods_card_chargeback_event_version")
    op.drop_table("ods_card_merchant_summary_version")
    op.drop_table("ods_card_transaction_version")
