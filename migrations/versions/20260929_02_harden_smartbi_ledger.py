"""Harden the applied SmartBI ledger without rewriting revision 20260923_01."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


revision = "20260929_02"
down_revision = "20260923_01"
branch_labels = None
depends_on = None

_COLLATION = "utf8mb4_0900_bin"


def _text(name: str, length: int, *, nullable: bool = True) -> sa.Column[object]:
    return sa.Column(name, mysql.VARCHAR(length, collation=_COLLATION), nullable=nullable)


def _time(name: str, *, nullable: bool = True) -> sa.Column[object]:
    return sa.Column(name, mysql.DATETIME(fsp=6), nullable=nullable)


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    target_columns = {"source_resource_id", "institution_id", "business_date", "unit_id"}
    unique_sets = {
        frozenset(item["column_names"])
        for item in inspector.get_unique_constraints("smartbi_extraction_unit")
    }
    if frozenset(target_columns) not in unique_sets:
        op.create_unique_constraint(
            "uq_smartbi_unit_checkpoint_target",
            "smartbi_extraction_unit",
            ["source_resource_id", "institution_id", "business_date", "unit_id"],
        )
    columns = {item["name"] for item in inspector.get_columns("smartbi_extraction_attempt")}
    legacy_orphan = "orphan_identity" in columns
    with op.batch_alter_table("smartbi_extraction_attempt") as batch:
        additions = (
            _text("package_candidate_identity", 255),
            sa.Column("package_candidate_sha256", mysql.BINARY(32), nullable=True),
            _text("orphan_candidate_name", 255),
            sa.Column("orphan_volume_id", mysql.BIGINT(unsigned=True), nullable=True),
            _text("orphan_state", 16),
            _text("orphan_claim_owner", 128),
            _text("orphan_claim_token", 64),
            _time("orphan_claim_expires_at_utc"),
            _text("orphan_failure_code", 64),
            _time("orphan_updated_at_utc"),
        )
        for column in additions:
            if column.name not in columns:
                batch.add_column(column)
        if legacy_orphan:
            batch.add_column(sa.Column("orphan_object_id_v2", mysql.BIGINT(unsigned=True)))
    if legacy_orphan:
        connection.exec_driver_sql(
            "UPDATE smartbi_extraction_attempt SET "
            "orphan_candidate_name=orphan_identity,"
            "orphan_volume_id=CAST(SUBSTRING_INDEX(orphan_object_id, ':', 1) AS UNSIGNED),"
            "orphan_object_id_v2=CAST(SUBSTRING_INDEX(orphan_object_id, ':', -1) AS UNSIGNED),"
            "orphan_state='pending',orphan_updated_at_utc=COALESCE(finished_at_utc,started_at_utc) "
            "WHERE orphan_identity IS NOT NULL"
        )
    else:
        connection.exec_driver_sql(
            "UPDATE smartbi_extraction_attempt SET orphan_state='pending',"
            "orphan_updated_at_utc=COALESCE(finished_at_utc,started_at_utc) "
            "WHERE orphan_candidate_name IS NOT NULL AND orphan_state IS NULL"
        )
    with op.batch_alter_table("smartbi_extraction_attempt") as batch:
        if legacy_orphan:
            batch.drop_column("orphan_identity")
            batch.drop_column("orphan_object_id")
            batch.alter_column(
                "orphan_object_id_v2",
                new_column_name="orphan_object_id",
                existing_type=mysql.BIGINT(unsigned=True),
                existing_nullable=True,
            )
        checks = {
            item["name"] for item in inspector.get_check_constraints("smartbi_extraction_attempt")
        }
        if "ck_smartbi_orphan_state" not in checks and "ck_ck_smartbi_orphan_state" not in checks:
            batch.create_check_constraint(
                "ck_smartbi_orphan_state",
                "orphan_state IS NULL OR orphan_state IN ('pending','claimed','deleting','reclaimed','failed')",
            )
        indexes = {item["name"] for item in inspector.get_indexes("smartbi_extraction_attempt")}
        if "ix_smartbi_orphan_due" not in indexes:
            batch.create_index(
                "ix_smartbi_orphan_due",
                ["orphan_state", "orphan_claim_expires_at_utc", "attempt_id"],
            )
    foreign_keys = inspector.get_foreign_keys("smartbi_extraction_checkpoint")
    composite = next(
        (
            item
            for item in foreign_keys
            if set(item["constrained_columns"])
            == {"source_resource_id", "institution_id", "confirmed_business_date", "unit_id"}
        ),
        None,
    )
    if composite is None:
        for item in foreign_keys:
            op.drop_constraint(
                str(item["name"]), "smartbi_extraction_checkpoint", type_="foreignkey"
            )
        op.create_foreign_key(
            "fk_smartbi_checkpoint_unit_identity",
            "smartbi_extraction_checkpoint",
            "smartbi_extraction_unit",
            ["source_resource_id", "institution_id", "confirmed_business_date", "unit_id"],
            ["source_resource_id", "institution_id", "business_date", "unit_id"],
        )


def downgrade() -> None:
    connection = op.get_bind()
    unsupported = connection.exec_driver_sql(
        "SELECT COUNT(*) FROM smartbi_extraction_attempt WHERE "
        "package_candidate_identity IS NOT NULL OR orphan_state IN "
        "('claimed','deleting','reclaimed','failed')"
    ).scalar_one()
    if unsupported:
        raise RuntimeError("smartbi hardening downgrade refused: v2 operational evidence exists")
    op.drop_constraint(
        "fk_smartbi_checkpoint_unit_identity",
        "smartbi_extraction_checkpoint",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_smartbi_checkpoint_unit",
        "smartbi_extraction_checkpoint",
        "smartbi_extraction_unit",
        ["unit_id"],
        ["unit_id"],
    )
    with op.batch_alter_table("smartbi_extraction_attempt") as batch:
        batch.add_column(_text("orphan_identity", 255))
        batch.add_column(_text("orphan_object_id_v1", 128))
    connection.exec_driver_sql(
        "UPDATE smartbi_extraction_attempt SET orphan_identity=orphan_candidate_name,"
        "orphan_object_id_v1=CONCAT(orphan_volume_id, ':', orphan_object_id) "
        "WHERE orphan_candidate_name IS NOT NULL"
    )
    with op.batch_alter_table("smartbi_extraction_attempt") as batch:
        batch.drop_index("ix_smartbi_orphan_due")
        batch.drop_constraint("ck_smartbi_orphan_state", type_="check")
        for name in (
            "package_candidate_identity",
            "package_candidate_sha256",
            "orphan_candidate_name",
            "orphan_volume_id",
            "orphan_object_id",
            "orphan_state",
            "orphan_claim_owner",
            "orphan_claim_token",
            "orphan_claim_expires_at_utc",
            "orphan_failure_code",
            "orphan_updated_at_utc",
        ):
            batch.drop_column(name)
        batch.alter_column(
            "orphan_object_id_v1",
            new_column_name="orphan_object_id",
            existing_type=mysql.VARCHAR(128, collation=_COLLATION),
            existing_nullable=True,
        )
    op.drop_constraint(
        "uq_smartbi_unit_checkpoint_target", "smartbi_extraction_unit", type_="unique"
    )
