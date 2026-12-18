"""Add an operator-only immutable source-effect resolution audit."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


revision = "20261007_05"
down_revision = "20261007_04"
branch_labels = None
depends_on = None

_COLLATION = "utf8mb4_0900_bin"


def upgrade() -> None:
    # This repair belongs in 05: an installation already stamped at the old 04
    # will never execute the corrected 04 body. No legacy stop is proven.
    op.add_column(
        "smartbi_extraction_attempt",
        sa.Column(
            "source_effect_generation",
            mysql.BIGINT(unsigned=True),
            nullable=False,
            server_default="0",
        ),
    )
    op.get_bind().exec_driver_sql(
        "UPDATE smartbi_extraction_attempt SET source_effect_state='unknown', "
        "source_effect_generation=1, source_effect_started_at_utc=started_at_utc, "
        "source_effect_stopped_at_utc=NULL, source_effect_resolved_at_utc=NULL, "
        "source_effect_resolution=NULL"
    )
    op.create_table(
        "smartbi_source_effect_resolution",
        sa.Column(
            "resolution_id", mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True
        ),
        sa.Column("attempt_id", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("unit_id", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("source_effect_generation", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("source_resource_id", mysql.VARCHAR(255, collation=_COLLATION), nullable=False),
        sa.Column("institution_id", mysql.VARCHAR(255, collation=_COLLATION), nullable=False),
        sa.Column("business_date", sa.Date(), nullable=False),
        sa.Column("operator_identity", mysql.VARCHAR(128, collation=_COLLATION), nullable=False),
        sa.Column("database_actor", mysql.VARCHAR(128, collation=_COLLATION), nullable=False),
        sa.Column("evidence_reference", mysql.VARCHAR(128, collation=_COLLATION), nullable=False),
        sa.Column("evidence_sha256", mysql.CHAR(64, collation=_COLLATION), nullable=False),
        sa.Column("observed_at_utc", mysql.DATETIME(fsp=6), nullable=False),
        sa.Column("reason", mysql.VARCHAR(32, collation=_COLLATION), nullable=False),
        sa.Column("created_at_utc", mysql.DATETIME(fsp=6), nullable=False),
        sa.UniqueConstraint(
            "attempt_id", "source_effect_generation", name="uq_smartbi_effect_resolution_attempt"
        ),
        sa.CheckConstraint("source_effect_generation>0", name="ck_smartbi_resolution_generation"),
        sa.CheckConstraint(
            "reason='process_absence_verified'", name="ck_smartbi_effect_resolution_reason"
        ),
        sa.CheckConstraint(
            "evidence_sha256 REGEXP '^[0-9a-f]{64}$'",
            name="ck_smartbi_effect_resolution_sha256",
        ),
        sa.CheckConstraint(
            "operator_identity REGEXP '^[A-Za-z0-9][A-Za-z0-9.@_-]{2,127}$'",
            name="ck_smartbi_effect_resolution_operator",
        ),
        sa.CheckConstraint(
            "evidence_reference REGEXP "
            "'^urn:cardbi:process-absence:[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-"
            "[89ab][0-9a-f]{3}-[0-9a-f]{12}$'",
            name="ck_smartbi_effect_resolution_reference",
        ),
        sa.CheckConstraint(
            "observed_at_utc<=created_at_utc AND observed_at_utc>=created_at_utc-INTERVAL 1 DAY",
            name="ck_smartbi_effect_resolution_observation_window",
        ),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate=_COLLATION,
    )
    op.create_index(
        "ix_smartbi_effect_resolution_binding",
        "smartbi_source_effect_resolution",
        ["unit_id", "attempt_id", "source_effect_generation", "reason"],
    )
    # Operator receives EXECUTE, never direct INSERT. The definer's ledger
    # locking-read and audit INSERT grants are reconciled after migration.
    # Lock order matches activation/acquisition: unit, then attempt. USER() is
    # the authenticated connection identity; CURRENT_USER() here is the definer.
    op.execute("""
        CREATE PROCEDURE record_smartbi_source_effect_resolution(
            IN p_attempt BIGINT UNSIGNED, IN p_unit BIGINT UNSIGNED,
            IN p_generation BIGINT UNSIGNED,
            IN p_source VARCHAR(255), IN p_institution VARCHAR(255), IN p_date DATE,
            IN p_operator VARCHAR(128), IN p_reference VARCHAR(128), IN p_hash CHAR(64),
            IN p_observed DATETIME(6), IN p_reason VARCHAR(32), IN p_created DATETIME(6)
        ) SQL SECURITY DEFINER MODIFIES SQL DATA
        BEGIN
            DECLARE v_unit BIGINT UNSIGNED DEFAULT NULL;
            DECLARE v_generation BIGINT UNSIGNED DEFAULT NULL;
            DECLARE v_state VARCHAR(16) DEFAULT NULL;
            DECLARE v_started DATETIME(6) DEFAULT NULL;
            SELECT unit_id INTO v_unit FROM smartbi_extraction_unit
            WHERE unit_id=p_unit AND BINARY source_resource_id=BINARY p_source
                AND BINARY institution_id=BINARY p_institution AND business_date=p_date
            FOR UPDATE;
            IF v_unit IS NULL THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='unresolved source effect required';
            END IF;
            SELECT source_effect_generation,source_effect_state,source_effect_started_at_utc
            INTO v_generation,v_state,v_started FROM smartbi_extraction_attempt
            WHERE attempt_id=p_attempt AND unit_id=p_unit FOR UPDATE;
            IF v_generation IS NULL OR p_generation IS NULL OR p_generation<1
                OR v_generation<>p_generation OR v_state NOT IN ('active','unknown')
                OR v_started IS NULL OR p_observed IS NULL OR p_observed<v_started THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='unresolved source effect required';
            END IF;
            INSERT INTO smartbi_source_effect_resolution
                (attempt_id,unit_id,source_effect_generation,source_resource_id,institution_id,
                 business_date,operator_identity,database_actor,evidence_reference,evidence_sha256,
                 observed_at_utc,reason,created_at_utc)
            VALUES (p_attempt,p_unit,p_generation,p_source,p_institution,p_date,p_operator,
                    USER(),p_reference,p_hash,p_observed,p_reason,p_created);
        END
    """)


def downgrade() -> None:
    connection = op.get_bind()
    evidence = connection.exec_driver_sql(
        "SELECT COUNT(*) FROM smartbi_source_effect_resolution"
    ).scalar_one()
    if evidence:
        raise RuntimeError("source effect resolution audit exists; downgrade refused")
    if connection.exec_driver_sql(
        "SELECT COUNT(*) FROM smartbi_extraction_attempt WHERE source_effect_generation<>0"
    ).scalar_one():
        raise RuntimeError("source effect evidence exists; downgrade refused")
    op.execute("DROP PROCEDURE record_smartbi_source_effect_resolution")
    op.drop_table("smartbi_source_effect_resolution")
    op.drop_column("smartbi_extraction_attempt", "source_effect_generation")
