"""Gate 0: unknown-only adjudication, including already installed revision 05."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = "20261007_06"
down_revision = "20261007_05"
branch_labels = None
depends_on = None


def _procedure(unknown_only: bool) -> str:
    state_check = "v_state<>'unknown'" if unknown_only else "v_state NOT IN ('active','unknown')"
    timestamp = "source_effect_unknown_at_utc" if unknown_only else "source_effect_started_at_utc"
    return f"""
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
            DECLARE v_unknown DATETIME(6) DEFAULT NULL;
            SELECT unit_id INTO v_unit FROM smartbi_extraction_unit
            WHERE unit_id=p_unit AND BINARY source_resource_id=BINARY p_source
                AND BINARY institution_id=BINARY p_institution AND business_date=p_date
            FOR UPDATE;
            IF v_unit IS NULL THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='unresolved source effect required';
            END IF;
            SELECT source_effect_generation,source_effect_state,{timestamp}
            INTO v_generation,v_state,v_unknown FROM smartbi_extraction_attempt
            WHERE attempt_id=p_attempt AND unit_id=p_unit FOR UPDATE;
            IF v_generation IS NULL OR p_generation IS NULL OR p_generation<1
                OR v_generation<>p_generation OR {state_check}
                OR v_unknown IS NULL OR p_observed IS NULL OR p_observed<v_unknown
                OR p_created IS NULL OR p_observed>p_created
                OR p_observed>UTC_TIMESTAMP(6) OR p_created>UTC_TIMESTAMP(6) THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='unresolved source effect required';
            END IF;
            INSERT INTO smartbi_source_effect_resolution
                (attempt_id,unit_id,source_effect_generation,source_resource_id,institution_id,
                 business_date,operator_identity,database_actor,evidence_reference,evidence_sha256,
                 observed_at_utc,reason,created_at_utc)
            VALUES (p_attempt,p_unit,p_generation,p_source,p_institution,p_date,p_operator,
                    USER(),p_reference,p_hash,p_observed,p_reason,p_created);
        END
    """


def upgrade() -> None:
    op.add_column(
        "smartbi_extraction_attempt",
        sa.Column("source_effect_unknown_at_utc", mysql.DATETIME(fsp=6), nullable=True),
    )
    # Existing 05 audits may predate launch. Preserve them for audit but retire
    # their generations; no old observation can release a migrated effect.
    op.execute("""
        UPDATE smartbi_extraction_attempt SET source_effect_state='unknown',
            source_effect_generation=source_effect_generation+1,
            source_effect_unknown_at_utc=UTC_TIMESTAMP(6)
        WHERE source_effect_state IN ('active','unknown')
    """)
    op.execute("DROP PROCEDURE record_smartbi_source_effect_resolution")
    op.execute(_procedure(True))


def downgrade() -> None:
    connection = op.get_bind()
    if connection.exec_driver_sql(
        "SELECT COUNT(*) FROM smartbi_source_effect_resolution"
    ).scalar_one():
        raise RuntimeError("source effect resolution audit exists; downgrade refused")
    if connection.exec_driver_sql(
        "SELECT COUNT(*) FROM smartbi_extraction_attempt WHERE source_effect_generation<>0"
    ).scalar_one():
        raise RuntimeError("source effect evidence exists; downgrade refused")
    op.execute("DROP PROCEDURE record_smartbi_source_effect_resolution")
    op.execute(_procedure(False))
    op.drop_column("smartbi_extraction_attempt", "source_effect_unknown_at_utc")
