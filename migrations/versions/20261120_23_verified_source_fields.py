"""Persist allowlisted issuer fields and unconverted merchant activation text."""
from alembic import op

revision = "20261120_23"
down_revision = "20261118_21"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE ods_card_transaction_version "
               "ADD COLUMN issuer_name VARCHAR(256) NULL, "
               "ADD COLUMN issuer_country_code VARCHAR(16) NULL, ALGORITHM=INSTANT")
    op.execute("ALTER TABLE ods_card_merchant_version "
               "ADD COLUMN activate_time_source VARCHAR(64) NULL, ALGORITHM=INSTANT")


def downgrade() -> None:
    op.drop_column("ods_card_merchant_version", "activate_time_source")
    op.drop_column("ods_card_transaction_version", "issuer_country_code")
    op.drop_column("ods_card_transaction_version", "issuer_name")
