"""Add the managed SmartBI unit ledger, attempts, packages, and checkpoints."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


revision = "20260923_01"
down_revision = "20260922_01"
branch_labels = None
depends_on = None

_COLLATION = "utf8mb4_0900_bin"
_OPTIONS = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": _COLLATION}


def _text(name: str, length: int, *, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(name, mysql.VARCHAR(length, collation=_COLLATION), nullable=nullable)


def _time(name: str, *, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(name, mysql.DATETIME(fsp=6), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "smartbi_extraction_unit",
        sa.Column("unit_id", mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True),
        _text("source_resource_id", 255),
        _text("institution_id", 128),
        sa.Column("business_date", sa.Date(), nullable=False),
        _text("status", 16),
        _text("lease_owner", 128, nullable=True),
        _time("lease_expires_at_utc", nullable=True),
        sa.Column("fencing_token", mysql.BIGINT(unsigned=True), nullable=False),
        _time("created_at_utc"),
        _time("updated_at_utc"),
        sa.UniqueConstraint(
            "source_resource_id", "institution_id", "business_date", name="uq_smartbi_unit_identity"
        ),
        sa.CheckConstraint(
            "status IN ('pending','running','extracted','packaged','delivered','acknowledged')",
            name="ck_smartbi_unit_status",
        ),
        **_OPTIONS,
    )
    op.create_index(
        "ix_smartbi_unit_due",
        "smartbi_extraction_unit",
        ["status", "lease_expires_at_utc", "business_date", "unit_id"],
    )
    op.create_table(
        "smartbi_extraction_attempt",
        sa.Column("attempt_id", mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True),
        sa.Column("unit_id", mysql.BIGINT(unsigned=True), nullable=False),
        _text("run_id", 64),
        sa.Column("fencing_token", mysql.BIGINT(unsigned=True), nullable=False),
        _text("status", 16),
        _text("safe_error_code", 64, nullable=True),
        _text("orphan_identity", 255, nullable=True),
        _text("orphan_object_id", 128, nullable=True),
        _time("started_at_utc"),
        _time("finished_at_utc", nullable=True),
        sa.ForeignKeyConstraint(
            ["unit_id"], ["smartbi_extraction_unit.unit_id"], name="fk_smartbi_attempt_unit"
        ),
        sa.UniqueConstraint("unit_id", "run_id", name="uq_smartbi_attempt_identity"),
        sa.UniqueConstraint("unit_id", "attempt_id", name="uq_smartbi_attempt_unit_target"),
        sa.CheckConstraint(
            "status IN ('running','extracted','failed')", name="ck_smartbi_attempt_status"
        ),
        **_OPTIONS,
    )
    op.create_index(
        "ix_smartbi_attempt_unit_status",
        "smartbi_extraction_attempt",
        ["unit_id", "status", "attempt_id"],
    )
    op.create_table(
        "smartbi_package",
        sa.Column("package_id", mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True),
        sa.Column("unit_id", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("attempt_id", mysql.BIGINT(unsigned=True), nullable=False),
        _text("relative_identity", 255),
        sa.Column("package_sha256", mysql.BINARY(32), nullable=False),
        _time("verified_at_utc"),
        _time("confirmed_at_utc"),
        sa.ForeignKeyConstraint(
            ["unit_id"], ["smartbi_extraction_unit.unit_id"], name="fk_smartbi_package_unit"
        ),
        sa.ForeignKeyConstraint(
            ["unit_id", "attempt_id"],
            ["smartbi_extraction_attempt.unit_id", "smartbi_extraction_attempt.attempt_id"],
            name="fk_smartbi_package_attempt_unit",
        ),
        sa.UniqueConstraint("unit_id", name="uq_smartbi_package_unit"),
        sa.UniqueConstraint("relative_identity", name="uq_smartbi_package_identity"),
        **_OPTIONS,
    )
    op.create_table(
        "smartbi_extraction_checkpoint",
        sa.Column(
            "checkpoint_id", mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True
        ),
        _text("source_resource_id", 255),
        _text("institution_id", 128),
        sa.Column("confirmed_business_date", sa.Date(), nullable=False),
        sa.Column("unit_id", mysql.BIGINT(unsigned=True), nullable=False),
        _time("updated_at_utc"),
        sa.ForeignKeyConstraint(
            ["unit_id"], ["smartbi_extraction_unit.unit_id"], name="fk_smartbi_checkpoint_unit"
        ),
        sa.UniqueConstraint(
            "source_resource_id", "institution_id", name="uq_smartbi_checkpoint_identity"
        ),
        **_OPTIONS,
    )


def downgrade() -> None:
    connection = op.get_bind()
    evidence = sum(
        connection.exec_driver_sql(f"SELECT COUNT(*) FROM `{table}`").scalar_one()
        for table in (
            "smartbi_extraction_unit",
            "smartbi_extraction_attempt",
            "smartbi_package",
            "smartbi_extraction_checkpoint",
        )
    )
    if evidence:
        raise RuntimeError("smartbi ledger downgrade refused: operational evidence exists")
    op.drop_table("smartbi_extraction_checkpoint")
    op.drop_table("smartbi_package")
    op.drop_table("smartbi_extraction_attempt")
    op.drop_index("ix_smartbi_unit_due", table_name="smartbi_extraction_unit")
    op.drop_table("smartbi_extraction_unit")
