"""Create the immutable Round 1B MySQL input-commit schema.

This historical revision is intentionally self-contained.  Do not import the
application metadata here: later model changes must not rewrite this schema.
"""

from collections.abc import Iterable

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


# revision identifiers, used by Alembic.
revision = "20260922_01"
down_revision = None
branch_labels = None
depends_on = None


_COLLATION = "utf8mb4_0900_bin"
_TABLE_OPTIONS = {
    "mysql_engine": "InnoDB",
    "mysql_charset": "utf8mb4",
    "mysql_collate": _COLLATION,
}


def _identity(name: str, length: int = 255, *, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(name, mysql.VARCHAR(length, collation=_COLLATION), nullable=nullable)


def _digest(name: str, *, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(name, mysql.BINARY(32), nullable=nullable)


def _timestamp(name: str, *, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(name, mysql.DATETIME(fsp=6), nullable=nullable)


def _unsigned_id(name: str, *, primary_key: bool = False) -> sa.Column[object]:
    return sa.Column(
        name,
        mysql.BIGINT(unsigned=True),
        primary_key=primary_key,
        autoincrement=primary_key,
    )


def _analytics_columns() -> Iterable[sa.Column[object]]:
    yield _identity("transaction_time_source_text", 64)
    yield _timestamp("transaction_time_utc")
    yield _identity("transaction_time_precision", 16)
    yield _identity("institution_id", 128)
    yield _identity("institution_name", 255)
    yield _identity("payment_channel_id", 128)
    yield _identity("payment_channel_name", 255)
    yield _identity("payment_type_id", 128)
    yield _identity("payment_type_name", 255)
    yield _identity("owning_channel_id", 128)
    yield _identity("owning_channel_name", 255)
    yield _identity("merchant_id", 255)
    yield _identity("merchant_name", 255)
    yield _identity("transaction_type", 128)
    yield _identity("card_type", 128)
    yield _identity("currency", 3)
    yield _identity("amount_text", 128)
    yield sa.Column("amount", mysql.DECIMAL(65, 2), nullable=False)
    yield _identity("status", 32)
    yield _identity("bin6", 6)
    yield _identity("masked_card_group", 128)
    yield _identity("amount_band", 128)
    yield _identity("three_ds_fee_text", 128)
    yield sa.Column("three_ds_fee", mysql.DECIMAL(65, 2), nullable=False)
    yield _identity("three_ds_fee_tag", 128)
    yield _identity("payment_response_code", 128)
    yield _identity("payment_response_description", 255)
    yield _identity("risk_response_code", 128)
    yield _identity("risk_response_description", 255)


def upgrade() -> None:
    """Create the frozen nine-table InnoDB utf8mb4 binary-collated schema."""
    op.create_table(
        "ingestion_batch",
        _unsigned_id("batch_id", primary_key=True),
        _identity("source_resource_id"),
        _identity("institution_id", 128),
        sa.Column("business_date", sa.Date(), nullable=False),
        _identity("status", 32),
        _timestamp("created_at_utc"),
        _timestamp("updated_at_utc"),
        sa.UniqueConstraint(
            "source_resource_id",
            "institution_id",
            "business_date",
            name=op.f("uq_ingestion_batch_identity"),
        ),
        sa.CheckConstraint(
            "status IN ('running', 'rejected', 'committed', 'failed')",
            name=op.f("ck_ingestion_batch_status"),
        ),
        **_TABLE_OPTIONS,
    )
    op.create_table(
        "ingestion_attempt",
        _unsigned_id("attempt_id", primary_key=True),
        sa.Column("batch_id", mysql.BIGINT(unsigned=True), nullable=False),
        _identity("run_id", 64),
        sa.Column("attempt_number", mysql.BIGINT(unsigned=True), nullable=False),
        _identity("stage", 32),
        _identity("status", 32),
        _timestamp("started_at_utc"),
        _timestamp("finished_at_utc", nullable=True),
        _digest("raw_sha256"),
        sa.Column("raw_size_bytes", mysql.BIGINT(unsigned=True), nullable=False),
        _identity("schema_version", 64),
        _identity("parser_version", 64),
        _identity("dedup_version", 64),
        sa.Column("raw_count", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("parsed_count", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("accepted_count", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("duplicate_count", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("conflict_count", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("quarantined_count", mysql.BIGINT(unsigned=True), nullable=False),
        _identity("safe_error_code", 64, nullable=True),
        _digest("committed_input_version_id", nullable=True),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["ingestion_batch.batch_id"],
            name=op.f("fk_ingestion_attempt_batch_id_ingestion_batch"),
        ),
        sa.UniqueConstraint(
            "batch_id", "run_id", "attempt_number", name=op.f("uq_ingestion_attempt_identity")
        ),
        sa.CheckConstraint(
            "status IN ('running', 'rejected', 'committed', 'failed')",
            name=op.f("ck_ingestion_attempt_status"),
        ),
        **_TABLE_OPTIONS,
    )
    op.create_table(
        "ods_card_order_version",
        _digest("row_version_id"),
        sa.PrimaryKeyConstraint("row_version_id", name="pk_ods_card_order_version"),
        _digest("candidate_key_digest"),
        _digest("canonical_digest"),
        _identity("source_resource_id"),
        sa.Column("first_observed_batch_id", mysql.BIGINT(unsigned=True), nullable=False),
        _identity("first_observed_run_id", 64),
        _digest("raw_sha256"),
        _timestamp("observed_at_utc"),
        _timestamp("committed_at_utc"),
        *_analytics_columns(),
        sa.ForeignKeyConstraint(
            ["first_observed_batch_id"],
            ["ingestion_batch.batch_id"],
            name=op.f("fk_ods_card_order_version_first_observed_batch_id_ingest_2157"),
        ),
        sa.UniqueConstraint(
            "candidate_key_digest",
            "canonical_digest",
            name=op.f("uq_ods_card_order_version_identity"),
        ),
        sa.UniqueConstraint(
            "candidate_key_digest",
            "row_version_id",
            name=op.f("uq_ods_card_order_version_current_target"),
        ),
        sa.CheckConstraint(
            "status IN ('成功', '失败')", name=op.f("ck_ods_card_order_version_status")
        ),
        **_TABLE_OPTIONS,
    )
    op.create_table(
        "ods_card_order_conflict_version",
        _digest("conflict_version_id"),
        sa.PrimaryKeyConstraint("conflict_version_id", name="pk_ods_card_order_conflict_version"),
        sa.Column("attempt_id", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("first_observed_batch_id", mysql.BIGINT(unsigned=True), nullable=False),
        _identity("first_observed_run_id", 64),
        _digest("candidate_key_digest"),
        _digest("canonical_digest"),
        _identity("source_resource_id"),
        _digest("raw_sha256"),
        _timestamp("observed_at_utc"),
        _timestamp("committed_at_utc"),
        *_analytics_columns(),
        sa.ForeignKeyConstraint(
            ["attempt_id"],
            ["ingestion_attempt.attempt_id"],
            name=op.f("fk_ods_card_order_conflict_version_attempt_id_ingestion_attempt"),
        ),
        sa.ForeignKeyConstraint(
            ["first_observed_batch_id"],
            ["ingestion_batch.batch_id"],
            name=op.f("fk_ods_card_order_conflict_version_first_observed_batch__9569"),
        ),
        sa.UniqueConstraint(
            "attempt_id",
            "candidate_key_digest",
            "canonical_digest",
            name=op.f("uq_ods_card_order_conflict_identity"),
        ),
        sa.CheckConstraint(
            "status IN ('成功', '失败')", name=op.f("ck_ods_card_order_conflict_version_status")
        ),
        **_TABLE_OPTIONS,
    )
    op.create_table(
        "ods_card_order_current",
        _digest("candidate_key_digest"),
        sa.PrimaryKeyConstraint("candidate_key_digest", name="pk_ods_card_order_current"),
        sa.Column("row_version_id", mysql.BINARY(32), nullable=False),
        _timestamp("created_at_utc"),
        _timestamp("updated_at_utc"),
        sa.ForeignKeyConstraint(
            ["candidate_key_digest", "row_version_id"],
            [
                "ods_card_order_version.candidate_key_digest",
                "ods_card_order_version.row_version_id",
            ],
            name=op.f("ods_card_order_current_version"),
        ),
        **_TABLE_OPTIONS,
    )
    op.create_table(
        "ingestion_row_finding",
        _unsigned_id("finding_id", primary_key=True),
        sa.Column("attempt_id", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("row_number", mysql.BIGINT(unsigned=True), nullable=False),
        _identity("classification", 16),
        _identity("issue_code", 64, nullable=True),
        _digest("candidate_key_digest", nullable=True),
        _digest("canonical_digest", nullable=True),
        _timestamp("created_at_utc"),
        sa.ForeignKeyConstraint(
            ["attempt_id"],
            ["ingestion_attempt.attempt_id"],
            name=op.f("fk_ingestion_row_finding_attempt_id_ingestion_attempt"),
        ),
        sa.UniqueConstraint(
            "attempt_id", "row_number", name=op.f("uq_ingestion_row_finding_identity")
        ),
        sa.CheckConstraint(
            "classification IN ('duplicate', 'conflict', 'quarantined')",
            name=op.f("ck_ingestion_row_finding_classification"),
        ),
        **_TABLE_OPTIONS,
    )
    op.create_table(
        "input_version",
        _digest("input_version_id"),
        sa.PrimaryKeyConstraint("input_version_id", name="pk_input_version"),
        sa.Column("batch_id", mysql.BIGINT(unsigned=True), nullable=False),
        _identity("run_id", 64),
        sa.Column("attempt_number", mysql.BIGINT(unsigned=True), nullable=False),
        _digest("raw_sha256"),
        _identity("schema_version", 64),
        _identity("parser_version", 64),
        _identity("dedup_version", 64),
        _digest("accepted_content_sha256"),
        sa.Column("raw_count", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("parsed_count", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("accepted_count", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("duplicate_count", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("conflict_count", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("quarantined_count", mysql.BIGINT(unsigned=True), nullable=False),
        _timestamp("committed_at_utc"),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["ingestion_batch.batch_id"],
            name=op.f("fk_input_version_batch_id_ingestion_batch"),
        ),
        sa.UniqueConstraint(
            "batch_id",
            "run_id",
            "attempt_number",
            "input_version_id",
            name=op.f("uq_input_version_attempt_identity"),
        ),
        **_TABLE_OPTIONS,
    )
    op.create_table(
        "input_version_member",
        sa.Column("input_version_id", mysql.BINARY(32), nullable=False),
        sa.Column("row_version_id", mysql.BINARY(32), nullable=False),
        _timestamp("created_at_utc"),
        sa.PrimaryKeyConstraint(
            "input_version_id", "row_version_id", name="pk_input_version_member"
        ),
        sa.ForeignKeyConstraint(
            ["input_version_id"],
            ["input_version.input_version_id"],
            name=op.f("fk_input_version_member_input_version_id_input_version"),
        ),
        sa.ForeignKeyConstraint(
            ["row_version_id"],
            ["ods_card_order_version.row_version_id"],
            name=op.f("fk_input_version_member_row_version_id_ods_card_order_version"),
        ),
        **_TABLE_OPTIONS,
    )
    op.create_table(
        "ingestion_checkpoint",
        _unsigned_id("checkpoint_id", primary_key=True),
        _identity("source_resource_id"),
        _identity("institution_id", 128),
        sa.Column("confirmed_business_date", sa.Date(), nullable=False),
        sa.Column("revision", mysql.BIGINT(unsigned=True), nullable=False),
        _timestamp("updated_at_utc"),
        sa.UniqueConstraint(
            "source_resource_id", "institution_id", name=op.f("uq_ingestion_checkpoint_identity")
        ),
        **_TABLE_OPTIONS,
    )
    op.create_foreign_key(
        op.f("ingestion_attempt_committed_input_identity"),
        "ingestion_attempt",
        "input_version",
        ["batch_id", "run_id", "attempt_number", "committed_input_version_id"],
        ["batch_id", "run_id", "attempt_number", "input_version_id"],
    )
    op.create_foreign_key(
        op.f("input_version_attempt_identity"),
        "input_version",
        "ingestion_attempt",
        ["batch_id", "run_id", "attempt_number"],
        ["batch_id", "run_id", "attempt_number"],
    )


def downgrade() -> None:
    """Drop only the frozen nine tables in explicit reverse dependency order."""
    op.drop_constraint(op.f("input_version_attempt_identity"), "input_version", type_="foreignkey")
    op.drop_constraint(
        op.f("ingestion_attempt_committed_input_identity"), "ingestion_attempt", type_="foreignkey"
    )
    op.drop_table("ingestion_checkpoint")
    op.drop_table("input_version_member")
    op.drop_table("input_version")
    op.drop_table("ingestion_row_finding")
    op.drop_table("ods_card_order_current")
    op.drop_table("ods_card_order_conflict_version")
    op.drop_table("ods_card_order_version")
    op.drop_table("ingestion_attempt")
    op.drop_table("ingestion_batch")
