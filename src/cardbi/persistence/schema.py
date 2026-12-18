"""MySQL-oriented SQLAlchemy Core schema for immutable input commits."""

from collections.abc import Iterable
from datetime import datetime
from typing import Any, cast

from sqlalchemy import (
    CheckConstraint,
    Column,
    Date,
    ForeignKey,
    ForeignKeyConstraint,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import BIGINT, BINARY, DATETIME, DECIMAL, VARCHAR


_BINARY_COLLATION = "utf8mb4_0900_bin"
_TABLE_OPTIONS: dict[str, Any] = {
    "mysql_engine": "InnoDB",
    "mysql_charset": "utf8mb4",
    "mysql_collate": _BINARY_COLLATION,
}
metadata = MetaData(
    naming_convention={
        "ck": "ck_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
        "ix": "ix_%(table_name)s_%(column_0_name)s",
        "pk": "pk_%(table_name)s",
        "uq": "uq_%(constraint_name)s",
    }
)


def _identity(name: str, length: int = 255, *, nullable: bool = False) -> Column[str]:
    return Column(name, VARCHAR(length, collation=_BINARY_COLLATION), nullable=nullable)


def _digest(name: str, *, nullable: bool = False) -> Column[bytes]:
    return Column(name, BINARY(32), nullable=nullable)


def _timestamp(name: str, *, nullable: bool = False) -> Column[datetime]:
    return Column(name, DATETIME(fsp=6), nullable=nullable)


def _unsigned_id(name: str, *, primary_key: bool = False) -> Column[int]:
    return Column(name, BIGINT(unsigned=True), primary_key=primary_key, autoincrement=primary_key)


def _analytics_columns() -> Iterable[Column[Any]]:
    """Yield the exact typed analytics payload shared by accepted and conflict versions."""
    yield cast(Column[Any], _identity("transaction_time_source_text", 64))
    yield cast(Column[Any], _timestamp("transaction_time_utc"))
    yield cast(Column[Any], _identity("transaction_time_precision", 16))
    yield cast(Column[Any], _identity("institution_id", 128))
    yield cast(Column[Any], _identity("institution_name", 255))
    yield cast(Column[Any], _identity("payment_channel_id", 128))
    yield cast(Column[Any], _identity("payment_channel_name", 255))
    yield cast(Column[Any], _identity("payment_type_id", 128))
    yield cast(Column[Any], _identity("payment_type_name", 255))
    yield cast(Column[Any], _identity("owning_channel_id", 128))
    yield cast(Column[Any], _identity("owning_channel_name", 255))
    yield cast(Column[Any], _identity("merchant_id", 255))
    yield cast(Column[Any], _identity("merchant_name", 255))
    yield cast(Column[Any], _identity("transaction_type", 128))
    yield cast(Column[Any], _identity("card_type", 128))
    yield cast(Column[Any], _identity("currency", 3))
    yield cast(Column[Any], _identity("amount_text", 128))
    yield Column("amount", cast(Any, DECIMAL(65, 2)), nullable=False)
    yield cast(Column[Any], _identity("status", 32))
    yield cast(Column[Any], _identity("bin6", 6))
    yield cast(Column[Any], _identity("masked_card_group", 128))
    yield cast(Column[Any], _identity("amount_band", 128))
    yield cast(Column[Any], _identity("three_ds_fee_text", 128))
    yield Column("three_ds_fee", cast(Any, DECIMAL(65, 2)), nullable=False)
    yield cast(Column[Any], _identity("three_ds_fee_tag", 128))
    yield cast(Column[Any], _identity("payment_response_code", 128))
    yield cast(Column[Any], _identity("payment_response_description", 255))
    yield cast(Column[Any], _identity("risk_response_code", 128))
    yield cast(Column[Any], _identity("risk_response_description", 255))


ingestion_batch = Table(
    "ingestion_batch",
    metadata,
    _unsigned_id("batch_id", primary_key=True),
    _identity("source_resource_id"),
    _identity("institution_id", 128),
    Column("business_date", Date, nullable=False),
    _identity("status", 32),
    _timestamp("created_at_utc"),
    _timestamp("updated_at_utc"),
    UniqueConstraint(
        "source_resource_id", "institution_id", "business_date", name="ingestion_batch_identity"
    ),
    CheckConstraint(
        "status IN ('running', 'rejected', 'committed', 'failed')", name="ingestion_batch_status"
    ),
    **_TABLE_OPTIONS,
)

ingestion_attempt = Table(
    "ingestion_attempt",
    metadata,
    _unsigned_id("attempt_id", primary_key=True),
    Column(
        "batch_id", BIGINT(unsigned=True), ForeignKey("ingestion_batch.batch_id"), nullable=False
    ),
    _identity("run_id", 64),
    Column("attempt_number", BIGINT(unsigned=True), nullable=False),
    _identity("stage", 32),
    _identity("status", 32),
    _timestamp("started_at_utc"),
    _timestamp("finished_at_utc", nullable=True),
    _digest("raw_sha256"),
    Column("raw_size_bytes", BIGINT(unsigned=True), nullable=False),
    _identity("schema_version", 64),
    _identity("parser_version", 64),
    _identity("dedup_version", 64),
    Column("raw_count", BIGINT(unsigned=True), nullable=False),
    Column("parsed_count", BIGINT(unsigned=True), nullable=False),
    Column("accepted_count", BIGINT(unsigned=True), nullable=False),
    Column("duplicate_count", BIGINT(unsigned=True), nullable=False),
    Column("conflict_count", BIGINT(unsigned=True), nullable=False),
    Column("quarantined_count", BIGINT(unsigned=True), nullable=False),
    _identity("safe_error_code", 64, nullable=True),
    _digest("committed_input_version_id", nullable=True),
    UniqueConstraint("batch_id", "run_id", "attempt_number", name="ingestion_attempt_identity"),
    ForeignKeyConstraint(
        ["batch_id", "run_id", "attempt_number", "committed_input_version_id"],
        [
            "input_version.batch_id",
            "input_version.run_id",
            "input_version.attempt_number",
            "input_version.input_version_id",
        ],
        name="ingestion_attempt_committed_input_identity",
        use_alter=True,
    ),
    CheckConstraint(
        "status IN ('running', 'rejected', 'committed', 'failed')", name="ingestion_attempt_status"
    ),
    **_TABLE_OPTIONS,
)

ods_card_order_version = Table(
    "ods_card_order_version",
    metadata,
    _digest("row_version_id"),
    PrimaryKeyConstraint("row_version_id", name="ods_card_order_version"),
    _digest("candidate_key_digest"),
    _digest("canonical_digest"),
    _identity("source_resource_id"),
    Column(
        "first_observed_batch_id",
        BIGINT(unsigned=True),
        ForeignKey("ingestion_batch.batch_id"),
        nullable=False,
    ),
    _identity("first_observed_run_id", 64),
    _digest("raw_sha256"),
    _timestamp("observed_at_utc"),
    _timestamp("committed_at_utc"),
    *_analytics_columns(),
    UniqueConstraint(
        "candidate_key_digest", "canonical_digest", name="ods_card_order_version_identity"
    ),
    UniqueConstraint(
        "candidate_key_digest", "row_version_id", name="ods_card_order_version_current_target"
    ),
    CheckConstraint("status IN ('成功', '失败')", name="ods_card_order_version_status"),
    **_TABLE_OPTIONS,
)

ods_card_order_conflict_version = Table(
    "ods_card_order_conflict_version",
    metadata,
    _digest("conflict_version_id"),
    PrimaryKeyConstraint("conflict_version_id", name="ods_card_order_conflict_version"),
    Column(
        "attempt_id",
        BIGINT(unsigned=True),
        ForeignKey("ingestion_attempt.attempt_id"),
        nullable=False,
    ),
    Column(
        "first_observed_batch_id",
        BIGINT(unsigned=True),
        ForeignKey("ingestion_batch.batch_id"),
        nullable=False,
    ),
    _identity("first_observed_run_id", 64),
    _digest("candidate_key_digest"),
    _digest("canonical_digest"),
    _identity("source_resource_id"),
    _digest("raw_sha256"),
    _timestamp("observed_at_utc"),
    _timestamp("committed_at_utc"),
    *_analytics_columns(),
    UniqueConstraint(
        "attempt_id",
        "candidate_key_digest",
        "canonical_digest",
        name="ods_card_order_conflict_identity",
    ),
    CheckConstraint("status IN ('成功', '失败')", name="ods_card_order_conflict_version_status"),
    **_TABLE_OPTIONS,
)

ods_card_order_current = Table(
    "ods_card_order_current",
    metadata,
    _digest("candidate_key_digest"),
    PrimaryKeyConstraint("candidate_key_digest", name="ods_card_order_current"),
    Column("row_version_id", BINARY(32), nullable=False),
    ForeignKeyConstraint(
        ["candidate_key_digest", "row_version_id"],
        [
            "ods_card_order_version.candidate_key_digest",
            "ods_card_order_version.row_version_id",
        ],
        name="ods_card_order_current_version",
    ),
    _timestamp("created_at_utc"),
    _timestamp("updated_at_utc"),
    **_TABLE_OPTIONS,
)

ingestion_row_finding = Table(
    "ingestion_row_finding",
    metadata,
    _unsigned_id("finding_id", primary_key=True),
    Column(
        "attempt_id",
        BIGINT(unsigned=True),
        ForeignKey("ingestion_attempt.attempt_id"),
        nullable=False,
    ),
    Column("row_number", BIGINT(unsigned=True), nullable=False),
    _identity("classification", 16),
    _identity("issue_code", 64, nullable=True),
    _digest("candidate_key_digest", nullable=True),
    _digest("canonical_digest", nullable=True),
    _timestamp("created_at_utc"),
    UniqueConstraint("attempt_id", "row_number", name="ingestion_row_finding_identity"),
    CheckConstraint(
        "classification IN ('duplicate', 'conflict', 'quarantined')",
        name="ingestion_row_finding_classification",
    ),
    **_TABLE_OPTIONS,
)

input_version = Table(
    "input_version",
    metadata,
    _digest("input_version_id"),
    PrimaryKeyConstraint("input_version_id", name="input_version"),
    Column(
        "batch_id", BIGINT(unsigned=True), ForeignKey("ingestion_batch.batch_id"), nullable=False
    ),
    _identity("run_id", 64),
    Column("attempt_number", BIGINT(unsigned=True), nullable=False),
    _digest("raw_sha256"),
    _identity("schema_version", 64),
    _identity("parser_version", 64),
    _identity("dedup_version", 64),
    _digest("accepted_content_sha256"),
    Column("raw_count", BIGINT(unsigned=True), nullable=False),
    Column("parsed_count", BIGINT(unsigned=True), nullable=False),
    Column("accepted_count", BIGINT(unsigned=True), nullable=False),
    Column("duplicate_count", BIGINT(unsigned=True), nullable=False),
    Column("conflict_count", BIGINT(unsigned=True), nullable=False),
    Column("quarantined_count", BIGINT(unsigned=True), nullable=False),
    _timestamp("committed_at_utc"),
    UniqueConstraint(
        "batch_id",
        "run_id",
        "attempt_number",
        "input_version_id",
        name="input_version_attempt_identity",
    ),
    ForeignKeyConstraint(
        ["batch_id", "run_id", "attempt_number"],
        [
            "ingestion_attempt.batch_id",
            "ingestion_attempt.run_id",
            "ingestion_attempt.attempt_number",
        ],
        name="input_version_attempt_identity",
    ),
    **_TABLE_OPTIONS,
)

input_version_member = Table(
    "input_version_member",
    metadata,
    Column("input_version_id", BINARY(32), ForeignKey("input_version.input_version_id")),
    Column("row_version_id", BINARY(32), ForeignKey("ods_card_order_version.row_version_id")),
    PrimaryKeyConstraint("input_version_id", "row_version_id", name="input_version_member"),
    _timestamp("created_at_utc"),
    **_TABLE_OPTIONS,
)

ingestion_checkpoint = Table(
    "ingestion_checkpoint",
    metadata,
    _unsigned_id("checkpoint_id", primary_key=True),
    _identity("source_resource_id"),
    _identity("institution_id", 128),
    Column("confirmed_business_date", Date, nullable=False),
    Column("revision", BIGINT(unsigned=True), nullable=False),
    _timestamp("updated_at_utc"),
    UniqueConstraint("source_resource_id", "institution_id", name="ingestion_checkpoint_identity"),
    **_TABLE_OPTIONS,
)
