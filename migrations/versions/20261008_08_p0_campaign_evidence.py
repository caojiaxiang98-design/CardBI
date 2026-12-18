"""Persist immutable Round 3 P0 campaign controls and evidence references."""

from alembic import op
import hashlib
import re
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


revision = "20261008_08"
down_revision = "20261007_07"
branch_labels = None
depends_on = None

_COLLATION = "utf8mb4_0900_bin"
_OPTIONS = {
    "mysql_engine": "InnoDB",
    "mysql_charset": "utf8mb4",
    "mysql_collate": _COLLATION,
}
_AUTHORED_BODY_DIGESTS: dict[str, str] = {}


def _execute(sql: str) -> None:
    """Pin authored bodies rather than adopting whatever the live catalog contains."""
    match = re.search(
        r"PROCEDURE (\w+)\([\s\S]*?\)\s+SQL SECURITY DEFINER "
        r"(?:READS SQL DATA|MODIFIES SQL DATA)\s+([\s\S]+)",
        sql,
    )
    if match:
        body = match[2].replace("\r\n", "\n").strip()
        # MySQL's stored predicate text elides utf8mb4 introducers on ASCII literals.
        body = re.sub(r"_utf8mb4(?='[\x20-\x7e]*?')", "", body)
        _AUTHORED_BODY_DIGESTS[match[1]] = hashlib.sha256(body.encode("utf-8")).hexdigest()
    op.execute(sql)


def _text(name: str, length: int, *, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(name, mysql.VARCHAR(length, collation=_COLLATION), nullable=nullable)


def _digest(name: str, *, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(name, mysql.BINARY(32), nullable=nullable)


def _time(name: str, *, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(name, mysql.DATETIME(fsp=6), nullable=nullable)


def _source_effect_resolution_procedure(*, stable_definer: bool) -> str:
    definer = "DEFINER='cardbi_p0_definer'@'%' " if stable_definer else ""
    return f"""
        CREATE {definer}PROCEDURE record_smartbi_source_effect_resolution(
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
            FOR SHARE;
            IF v_unit IS NULL THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='unresolved source effect required';
            END IF;
            SELECT source_effect_generation,source_effect_state,source_effect_unknown_at_utc
            INTO v_generation,v_state,v_unknown FROM smartbi_extraction_attempt
            WHERE attempt_id=p_attempt AND unit_id=p_unit FOR SHARE;
            IF v_generation IS NULL OR p_generation IS NULL OR p_generation<1
                OR v_generation<>p_generation OR v_state<>'unknown'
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
    """Create P0 definitions, immutable intent/audit rows, and safe procedures."""
    for column_name in (
        "cli_row_count",
        "cli_total_rows",
        "parsed_row_count",
        "manifest_raw_row_count",
    ):
        op.add_column(
            "smartbi_package",
            sa.Column(column_name, mysql.BIGINT(unsigned=True), nullable=True),
        )
    op.create_check_constraint(
        "ck_smartbi_package_verified_counts",
        "smartbi_package",
        "(cli_row_count IS NULL AND cli_total_rows IS NULL "
        "AND parsed_row_count IS NULL AND manifest_raw_row_count IS NULL) OR "
        "(cli_row_count IS NOT NULL AND cli_total_rows IS NOT NULL "
        "AND parsed_row_count IS NOT NULL AND manifest_raw_row_count IS NOT NULL "
        "AND cli_row_count=cli_total_rows AND cli_row_count=parsed_row_count "
        "AND cli_row_count=manifest_raw_row_count)",
    )
    op.create_unique_constraint(
        "uq_smartbi_package_unit_attempt_target",
        "smartbi_package",
        ["unit_id", "attempt_id", "package_id"],
    )
    if any(
        index["name"] == "ix_smartbi_package_attempt_restore"
        for index in sa.inspect(op.get_bind()).get_indexes("smartbi_package")
    ):
        op.drop_index("ix_smartbi_package_attempt_restore", table_name="smartbi_package")
    op.create_table(
        "p0_campaign",
        _text("campaign_id", 128),
        sa.Column("contract_version", mysql.SMALLINT(unsigned=True), nullable=False),
        _digest("manifest_sha256"),
        _text("timezone", 64),
        _text("source_timestamp_semantics", 32),
        _time("created_at_utc"),
        _text("created_by", 128),
        _time("registered_at_utc"),
        sa.PrimaryKeyConstraint("campaign_id", name="pk_p0_campaign"),
        sa.UniqueConstraint("manifest_sha256", name="uq_p0_campaign_manifest"),
        sa.CheckConstraint("contract_version=1", name="ck_p0_campaign_contract_version"),
        sa.CheckConstraint("timezone='Asia/Shanghai'", name="ck_p0_campaign_timezone"),
        sa.CheckConstraint(
            "source_timestamp_semantics='timezone_unconfirmed'",
            name="ck_p0_campaign_timestamp_semantics",
        ),
        **_OPTIONS,
    )
    op.create_table(
        "p0_campaign_unit",
        _text("campaign_id", 128),
        sa.Column("ordinal", mysql.TINYINT(unsigned=True), nullable=False),
        _text("source_resource_id", 255),
        _text("source_alias", 64),
        _text("institution_id", 128),
        _text("institution_name", 255),
        sa.Column("business_date", sa.Date(), nullable=False),
        sa.Column("source_limit", mysql.BIGINT(unsigned=True), nullable=True),
        _text("control_state", 16),
        sa.Column(
            "formal_launch_consumed",
            mysql.TINYINT(unsigned=True),
            nullable=False,
            server_default="0",
        ),
        sa.Column("smartbi_unit_id", mysql.BIGINT(unsigned=True), nullable=True),
        sa.Column("smartbi_attempt_id", mysql.BIGINT(unsigned=True), nullable=True),
        sa.Column("smartbi_package_id", mysql.BIGINT(unsigned=True), nullable=True),
        _digest("intent_token", nullable=True),
        sa.Column("cli_row_count", mysql.BIGINT(unsigned=True), nullable=True),
        sa.Column("cli_total_rows", mysql.BIGINT(unsigned=True), nullable=True),
        sa.Column("parsed_row_count", mysql.BIGINT(unsigned=True), nullable=True),
        sa.Column("manifest_raw_row_count", mysql.BIGINT(unsigned=True), nullable=True),
        _digest("input_version_id", nullable=True),
        _time("created_at_utc"),
        _time("updated_at_utc"),
        sa.PrimaryKeyConstraint("campaign_id", "ordinal", name="pk_p0_campaign_unit"),
        sa.UniqueConstraint(
            "campaign_id",
            "source_resource_id",
            "institution_id",
            "business_date",
            name="uq_p0_campaign_unit_identity",
        ),
        sa.ForeignKeyConstraint(
            ["campaign_id"], ["p0_campaign.campaign_id"], name="fk_p0_unit_campaign"
        ),
        sa.ForeignKeyConstraint(
            ["smartbi_unit_id"],
            ["smartbi_extraction_unit.unit_id"],
            name="fk_p0_unit_smartbi_unit",
        ),
        sa.ForeignKeyConstraint(
            ["smartbi_unit_id", "smartbi_attempt_id"],
            ["smartbi_extraction_attempt.unit_id", "smartbi_extraction_attempt.attempt_id"],
            name="fk_p0_unit_smartbi_attempt",
        ),
        sa.ForeignKeyConstraint(
            ["smartbi_unit_id", "smartbi_attempt_id", "smartbi_package_id"],
            ["smartbi_package.unit_id", "smartbi_package.attempt_id", "smartbi_package.package_id"],
            name="fk_p0_unit_smartbi_package",
        ),
        sa.ForeignKeyConstraint(
            ["input_version_id"],
            ["input_version.input_version_id"],
            name="fk_p0_unit_input_version",
        ),
        sa.CheckConstraint("ordinal BETWEEN 1 AND 14", name="ck_p0_unit_ordinal"),
        sa.CheckConstraint("source_limit IS NULL", name="ck_p0_unit_no_limit"),
        sa.CheckConstraint(
            "control_state IN ('registered','halted','complete')",
            name="ck_p0_unit_control_state",
        ),
        sa.CheckConstraint("formal_launch_consumed IN (0,1)", name="ck_p0_unit_launch_consumed"),
        sa.CheckConstraint(
            "smartbi_attempt_id IS NULL OR smartbi_unit_id IS NOT NULL",
            name="ck_p0_unit_attempt_requires_unit",
        ),
        sa.CheckConstraint(
            "smartbi_package_id IS NULL OR smartbi_attempt_id IS NOT NULL",
            name="ck_p0_unit_package_requires_attempt",
        ),
        sa.CheckConstraint(
            "input_version_id IS NULL OR smartbi_package_id IS NOT NULL",
            name="ck_p0_unit_input_requires_package",
        ),
        sa.CheckConstraint(
            "smartbi_package_id IS NULL OR intent_token IS NOT NULL",
            name="ck_p0_unit_package_requires_intent",
        ),
        sa.CheckConstraint(
            "(smartbi_package_id IS NULL AND cli_row_count IS NULL "
            "AND cli_total_rows IS NULL AND parsed_row_count IS NULL "
            "AND manifest_raw_row_count IS NULL) OR "
            "(smartbi_package_id IS NOT NULL AND cli_row_count IS NOT NULL "
            "AND cli_total_rows IS NOT NULL AND parsed_row_count IS NOT NULL "
            "AND manifest_raw_row_count IS NOT NULL "
            "AND cli_row_count=cli_total_rows AND cli_row_count=parsed_row_count "
            "AND cli_row_count=manifest_raw_row_count)",
            name="ck_p0_unit_complete_row_evidence",
        ),
        sa.CheckConstraint(
            "(formal_launch_consumed=0 AND smartbi_attempt_id IS NULL) OR "
            "(formal_launch_consumed=1 AND smartbi_attempt_id IS NOT NULL)",
            name="ck_p0_unit_monotonic_launch",
        ),
        sa.CheckConstraint(
            "(control_state='registered' AND formal_launch_consumed=0 "
            "AND input_version_id IS NULL) OR "
            "(control_state='halted' AND formal_launch_consumed=1 "
            "AND input_version_id IS NULL) OR "
            "(control_state='complete' AND formal_launch_consumed=1 "
            "AND input_version_id IS NOT NULL)",
            name="ck_p0_unit_control_evidence",
        ),
        **_OPTIONS,
    )
    op.create_index(
        "ix_p0_campaign_unit_next",
        "p0_campaign_unit",
        ["campaign_id", "control_state", "ordinal"],
    )
    op.create_index(
        "ix_p0_campaign_unit_source",
        "p0_campaign_unit",
        ["smartbi_unit_id", "smartbi_attempt_id", "smartbi_package_id"],
    )
    op.create_index(
        "ix_p0_campaign_unit_input", "p0_campaign_unit", ["input_version_id", "campaign_id"]
    )
    op.create_index(
        "ix_p0_campaign_unit_batch",
        "p0_campaign_unit",
        ["source_resource_id", "institution_id", "business_date", "campaign_id", "ordinal"],
    )
    op.create_table(
        "p0_managed_node_approval",
        _digest("approval_token"),
        _text("campaign_id", 128),
        _digest("manifest_sha256"),
        _digest("attestation_sha256"),
        _digest("readiness_sha256"),
        _text("operator_identity", 128),
        _text("database_actor", 255),
        _time("created_at_utc"),
        sa.PrimaryKeyConstraint("approval_token", name="pk_p0_managed_node_approval"),
        sa.UniqueConstraint(
            "campaign_id",
            "manifest_sha256",
            "approval_token",
            name="uq_p0_approval_campaign_token",
        ),
        sa.UniqueConstraint(
            "campaign_id",
            "manifest_sha256",
            "approval_token",
            "readiness_sha256",
            name="uq_p0_approval_readiness",
        ),
        sa.UniqueConstraint(
            "campaign_id",
            "attestation_sha256",
            "readiness_sha256",
            name="uq_p0_managed_node_approval_evidence",
        ),
        sa.ForeignKeyConstraint(
            ["campaign_id"], ["p0_campaign.campaign_id"], name="fk_p0_approval_campaign"
        ),
        sa.CheckConstraint(
            "operator_identity REGEXP '^[A-Za-z0-9][A-Za-z0-9.@_-]{2,127}$'",
            name="ck_p0_approval_operator",
        ),
        **_OPTIONS,
    )
    op.create_index(
        "ix_p0_managed_node_approval_campaign",
        "p0_managed_node_approval",
        ["campaign_id", "created_at_utc", "approval_token"],
    )
    op.create_table(
        "p0_execution_intent",
        _digest("intent_token"),
        _text("campaign_id", 128),
        sa.Column("ordinal", mysql.TINYINT(unsigned=True), nullable=False),
        _digest("manifest_sha256"),
        _digest("approval_token"),
        _digest("readiness_sha256"),
        _text("source_resource_id", 255),
        _text("source_alias", 64),
        _text("institution_id", 128),
        sa.Column("business_date", sa.Date(), nullable=False),
        sa.Column("source_start_date", sa.Date(), nullable=False),
        sa.Column("source_end_date", sa.Date(), nullable=False),
        sa.Column("source_limit", mysql.BIGINT(unsigned=True), nullable=True),
        _digest("cli_artifact_sha256"),
        _text("cli_version", 64),
        _time("created_at_utc"),
        sa.PrimaryKeyConstraint("intent_token", name="pk_p0_execution_intent"),
        sa.UniqueConstraint("campaign_id", "ordinal", name="uq_p0_execution_intent_campaign_unit"),
        sa.UniqueConstraint(
            "campaign_id", "ordinal", "intent_token", name="uq_p0_execution_intent_unit_token"
        ),
        sa.ForeignKeyConstraint(
            ["campaign_id", "ordinal"],
            ["p0_campaign_unit.campaign_id", "p0_campaign_unit.ordinal"],
            name="fk_p0_intent_campaign_unit",
        ),
        sa.ForeignKeyConstraint(
            ["campaign_id", "manifest_sha256", "approval_token", "readiness_sha256"],
            [
                "p0_managed_node_approval.campaign_id",
                "p0_managed_node_approval.manifest_sha256",
                "p0_managed_node_approval.approval_token",
                "p0_managed_node_approval.readiness_sha256",
            ],
            name="fk_p0_intent_approval",
        ),
        sa.CheckConstraint("source_start_date=business_date", name="ck_p0_intent_start_date"),
        sa.CheckConstraint("source_end_date=business_date", name="ck_p0_intent_end_date"),
        sa.CheckConstraint("source_limit IS NULL", name="ck_p0_intent_no_limit"),
        **_OPTIONS,
    )
    op.create_index(
        "ix_p0_execution_intent_campaign",
        "p0_execution_intent",
        ["campaign_id", "ordinal", "created_at_utc"],
    )
    op.create_index(
        "ix_p0_execution_intent_approval",
        "p0_execution_intent",
        ["campaign_id", "manifest_sha256", "approval_token", "readiness_sha256"],
    )
    op.create_table(
        "p0_continuation_audit",
        _digest("continuation_token"),
        _text("campaign_id", 128),
        _digest("manifest_sha256"),
        sa.Column("affected_ordinal", mysql.TINYINT(unsigned=True), nullable=False),
        sa.Column("target_ordinal", mysql.TINYINT(unsigned=True), nullable=False),
        _text("actor", 128),
        _text("database_actor", 255),
        _text("classified_cause", 32),
        _digest("evidence_sha256"),
        _text("scope_assessment", 16),
        _digest("renewed_readiness_sha256"),
        _digest("approval_token"),
        _time("created_at_utc"),
        sa.PrimaryKeyConstraint("continuation_token", name="pk_p0_continuation_audit"),
        sa.UniqueConstraint("campaign_id", "target_ordinal", name="uq_p0_continuation_target"),
        sa.ForeignKeyConstraint(
            ["campaign_id", "manifest_sha256", "approval_token"],
            [
                "p0_managed_node_approval.campaign_id",
                "p0_managed_node_approval.manifest_sha256",
                "p0_managed_node_approval.approval_token",
            ],
            name="fk_p0_continuation_approval",
        ),
        sa.ForeignKeyConstraint(
            ["campaign_id", "affected_ordinal"],
            ["p0_campaign_unit.campaign_id", "p0_campaign_unit.ordinal"],
            name="fk_p0_continuation_affected_unit",
        ),
        sa.ForeignKeyConstraint(
            ["campaign_id", "target_ordinal"],
            ["p0_campaign_unit.campaign_id", "p0_campaign_unit.ordinal"],
            name="fk_p0_continuation_target_unit",
        ),
        sa.CheckConstraint(
            "target_ordinal>affected_ordinal", name="ck_p0_continuation_later_target"
        ),
        sa.CheckConstraint(
            "classified_cause IN "
            "('source_change','candidate_key_failure','same_key_content_change',"
            "'incomplete_extraction')",
            name="ck_p0_continuation_cause",
        ),
        sa.CheckConstraint("scope_assessment='unit_local'", name="ck_p0_continuation_scope"),
        sa.CheckConstraint(
            "actor REGEXP '^[A-Za-z0-9][A-Za-z0-9.@_-]{2,127}$'",
            name="ck_p0_continuation_actor",
        ),
        **_OPTIONS,
    )
    op.create_index(
        "ix_p0_continuation_approval",
        "p0_continuation_audit",
        ["campaign_id", "manifest_sha256", "approval_token"],
    )
    op.create_index(
        "ix_p0_continuation_campaign",
        "p0_continuation_audit",
        ["campaign_id", "affected_ordinal", "target_ordinal", "created_at_utc"],
    )
    _execute("DROP PROCEDURE IF EXISTS record_smartbi_source_effect_resolution")
    _execute(_source_effect_resolution_procedure(stable_definer=True))
    _create_procedures()
    _execute(
        """
        CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE assert_p0_downgrade_safe()
        SQL SECURITY DEFINER READS SQL DATA
        BEGIN
            IF EXISTS(SELECT 1 FROM p0_continuation_audit)
                OR EXISTS(SELECT 1 FROM p0_managed_node_approval)
                OR EXISTS(SELECT 1 FROM p0_execution_intent)
                OR EXISTS(SELECT 1 FROM p0_campaign_unit)
                OR EXISTS(SELECT 1 FROM p0_campaign) THEN
                SIGNAL SQLSTATE '45000'
                    SET MESSAGE_TEXT='P0 campaign evidence exists; downgrade refused';
            END IF;
            IF EXISTS(SELECT 1 FROM smartbi_package WHERE cli_row_count IS NOT NULL
                OR cli_total_rows IS NOT NULL OR parsed_row_count IS NOT NULL
                OR manifest_raw_row_count IS NOT NULL) THEN
                SIGNAL SQLSTATE '45000'
                    SET MESSAGE_TEXT='Package completeness evidence exists; downgrade refused';
            END IF;
            IF EXISTS(SELECT 1 FROM smartbi_extraction_attempt)
                OR EXISTS(SELECT 1 FROM smartbi_package) THEN
                SIGNAL SQLSTATE '45000'
                    SET MESSAGE_TEXT='Durable source evidence exists; downgrade refused';
            END IF;
        END
        """
    )
    _create_readiness_definition_projection()
    _create_readiness_projection()


def _create_authorization_procedures() -> None:
    """Internal gates; only the locked definer may execute these routines."""

    def install_with_read_view(sql: str) -> None:
        """Identical predicates for read-only readiness and serialized authority."""
        _execute(sql)
        for name in ("validate_p0_affected_chains", "validate_p0_current_authorization"):
            if f"PROCEDURE {name}(" in sql:
                projection = sql.replace(name, name + "_read_view")
                projection = projection.replace(
                    "CALL validate_p0_affected_chains(",
                    "CALL validate_p0_affected_chains_read_view(",
                )
                _execute(projection.replace(" FOR SHARE", ""))

    _execute(
        """
        CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE lock_p0_authorization_scope(
            IN p_campaign VARCHAR(128)
        ) SQL SECURITY DEFINER MODIFIES SQL DATA
        proc: BEGIN
            DECLARE v_done TINYINT DEFAULT 0;
            DECLARE v_count TINYINT UNSIGNED DEFAULT 0;
            DECLARE v_source VARCHAR(255);
            DECLARE v_institution VARCHAR(128);
            DECLARE v_date DATE;
            DECLARE v_unit BIGINT UNSIGNED;
            DECLARE v_ordinal TINYINT UNSIGNED;
            DECLARE v_campaign VARCHAR(128) DEFAULT NULL;
            -- These fields are immutable. A snapshot can discover scope, never
            -- authorize it. An old snapshot missing the full scope fails closed.
            DECLARE sources CURSOR FOR
                SELECT source_resource_id,institution_id,business_date
                FROM p0_campaign_unit
                WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin
                ORDER BY source_resource_id,institution_id,business_date;
            DECLARE units CURSOR FOR
                SELECT ordinal FROM p0_campaign_unit
                WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin
                ORDER BY ordinal FOR UPDATE;
            DECLARE CONTINUE HANDLER FOR NOT FOUND SET v_done=1;
            OPEN sources;
            source_loop: LOOP
                FETCH sources INTO v_source,v_institution,v_date;
                IF v_done=1 THEN LEAVE source_loop; END IF;
                SET v_unit=NULL;
                SELECT unit_id INTO v_unit FROM smartbi_extraction_unit
                WHERE source_resource_id=v_source COLLATE utf8mb4_0900_bin
                  AND institution_id=v_institution COLLATE utf8mb4_0900_bin
                  AND business_date=v_date FOR UPDATE;
                IF v_unit IS NULL THEN
                    INSERT IGNORE INTO smartbi_extraction_unit
                        (source_resource_id,institution_id,business_date,status,lease_owner,
                         lease_expires_at_utc,fencing_token,created_at_utc,updated_at_utc)
                    VALUES (v_source,v_institution,v_date,'pending',NULL,NULL,0,
                            UTC_TIMESTAMP(6),UTC_TIMESTAMP(6));
                    SELECT unit_id INTO v_unit FROM smartbi_extraction_unit
                    WHERE source_resource_id=v_source COLLATE utf8mb4_0900_bin
                      AND institution_id=v_institution COLLATE utf8mb4_0900_bin
                      AND business_date=v_date FOR UPDATE;
                END IF;
                SET v_done=0;
                SET v_count=v_count+1;
            END LOOP;
            CLOSE sources;
            IF v_count<>14 THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 frozen scope is not visible';
            END IF;
            SET v_done=0;
            SET v_count=0;
            OPEN units;
            unit_loop: LOOP
                FETCH units INTO v_ordinal;
                IF v_done=1 THEN LEAVE unit_loop; END IF;
                SET v_count=v_count+1;
            END LOOP;
            CLOSE units;
            IF v_count<>14 THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 frozen scope mismatch';
            END IF;
            SELECT campaign_id INTO v_campaign FROM p0_campaign
            WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin FOR SHARE;
            IF v_campaign IS NULL THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 campaign is missing';
            END IF;
        END
        """
    )
    install_with_read_view(
        """
        CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE validate_p0_affected_chains(
            IN p_campaign VARCHAR(128), IN p_manifest CHAR(64),
            IN p_target TINYINT UNSIGNED, OUT p_safe TINYINT
        ) SQL SECURITY DEFINER READS SQL DATA
        proc: BEGIN
            DECLARE v_done TINYINT DEFAULT 0;
            DECLARE v_ordinal TINYINT UNSIGNED;
            DECLARE v_unit BIGINT UNSIGNED;
            DECLARE v_attempt BIGINT UNSIGNED;
            DECLARE v_package BIGINT UNSIGNED;
            DECLARE v_input BINARY(32);
            DECLARE v_intent BINARY(32);
            DECLARE v_state VARCHAR(16);
            DECLARE v_consumed TINYINT;
            DECLARE v_count BIGINT;
            DECLARE v_exact BIGINT;
            DECLARE v_first BIGINT UNSIGNED;
            DECLARE prior_units CURSOR FOR
                SELECT ordinal,smartbi_unit_id,smartbi_attempt_id,smartbi_package_id,
                       intent_token,control_state,formal_launch_consumed,input_version_id
                FROM p0_campaign_unit
                WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND ordinal<p_target
                ORDER BY ordinal FOR SHARE;
            DECLARE CONTINUE HANDLER FOR NOT FOUND SET v_done=1;
            -- Caller must own lock_p0_authorization_scope first. Every mutable
            -- census/detail read is locking/current, even with an old RR snapshot.
            SET p_safe=0;
            OPEN prior_units;
            prior_loop: LOOP
                FETCH prior_units INTO v_ordinal,v_unit,v_attempt,v_package,
                                       v_intent,v_state,v_consumed,v_input;
                IF v_done=1 THEN LEAVE prior_loop; END IF;
                IF v_state NOT IN ('halted','complete') OR v_consumed<>1
                    OR v_unit IS NULL OR v_attempt IS NULL OR v_intent IS NULL THEN
                    LEAVE proc;
                END IF;
                SELECT COUNT(*),MIN(attempt_id) INTO v_count,v_first
                FROM smartbi_extraction_attempt WHERE unit_id=v_unit FOR SHARE;
                IF v_count<>1 OR v_first<>v_attempt THEN LEAVE proc; END IF;
                SELECT COUNT(*) INTO v_exact
                FROM p0_campaign_unit u
                JOIN smartbi_extraction_unit s ON s.unit_id=v_unit
                  AND BINARY s.source_resource_id=BINARY u.source_resource_id
                  AND BINARY s.institution_id=BINARY u.institution_id
                  AND s.business_date=u.business_date
                JOIN smartbi_extraction_attempt a ON a.unit_id=s.unit_id
                  AND a.attempt_id=v_attempt
                JOIN p0_execution_intent i ON i.intent_token=v_intent
                  AND i.campaign_id=u.campaign_id AND i.ordinal=u.ordinal
                  AND i.manifest_sha256=UNHEX(p_manifest)
                  AND BINARY i.source_resource_id=BINARY u.source_resource_id
                  AND BINARY i.source_alias=BINARY u.source_alias
                  AND BINARY i.institution_id=BINARY u.institution_id
                  AND i.business_date=u.business_date AND i.source_start_date=u.business_date
                  AND i.source_end_date=u.business_date AND i.source_limit IS NULL
                WHERE u.campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND u.ordinal=v_ordinal
                  AND a.attempt_kind='source' AND a.source_attempt=1 AND a.retry_ordinal=1
                  AND BINARY a.source_run_id=BINARY LOWER(HEX(v_intent))
                  AND a.source_effect_state IN ('none','stopped')
                  AND a.source_effect_unknown_at_utc IS NULL
                  AND a.source_effect_resolution IS NULL AND a.source_effect_resolved_at_utc IS NULL
                  -- Operator cause cannot make an unknown or security-boundary
                  -- failure unit-local. Only contract-proven transient/incomplete
                  -- source outcomes are eligible for continuation.
                  AND ((a.status='extracted' AND a.safe_error_code IS NULL)
                    OR (a.status='failed' AND a.safe_error_code IN (
                      'SMARTBI_TIMEOUT','SMARTBI_CONNECTION_RESET',
                      'SMARTBI_SOURCE_UNAVAILABLE','SMARTBI_ROW_COUNT_MISMATCH')))
                  AND a.source_effect_generation<=1 FOR SHARE;
                IF v_exact<>1 THEN LEAVE proc; END IF;
                SELECT COUNT(*) INTO v_count FROM smartbi_source_effect_resolution
                WHERE unit_id=v_unit FOR SHARE;
                IF v_count<>0 THEN LEAVE proc; END IF;
                SELECT COUNT(*),MIN(package_id) INTO v_count,v_first FROM smartbi_package
                WHERE unit_id=v_unit FOR SHARE;
                IF v_count>1 OR (v_count=0 AND v_package IS NOT NULL)
                    OR (v_count=1 AND (v_package IS NULL OR v_first<>v_package)) THEN
                    LEAVE proc;
                END IF;
                IF v_count=1 THEN
                    SELECT COUNT(*) INTO v_exact FROM smartbi_package p
                    JOIN smartbi_extraction_attempt a ON a.attempt_id=p.attempt_id
                      AND a.unit_id=p.unit_id
                    JOIN p0_campaign_unit u ON u.smartbi_package_id=p.package_id
                    WHERE p.package_id=v_package AND p.unit_id=v_unit AND p.attempt_id=v_attempt
                      AND u.campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND u.ordinal=v_ordinal
                      AND BINARY p.relative_identity=BINARY CONCAT(u.source_alias,'/',
                          u.institution_id,'/',DATE_FORMAT(u.business_date,'%Y-%m-%d'),'/',
                          LOWER(HEX(v_intent)))
                      AND p.verified_at_utc IS NOT NULL AND p.confirmed_at_utc IS NOT NULL
                      AND BINARY p.relative_identity=BINARY a.package_candidate_identity
                      AND p.package_sha256=a.package_candidate_sha256
                      AND p.cli_row_count=u.cli_row_count AND p.cli_total_rows=u.cli_total_rows
                      AND p.parsed_row_count=u.parsed_row_count
                      AND p.manifest_raw_row_count=u.manifest_raw_row_count FOR SHARE;
                    IF v_exact<>1 THEN LEAVE proc; END IF;
                END IF;
                IF v_state='complete' THEN
                    IF v_input IS NULL OR v_package IS NULL THEN LEAVE proc; END IF;
                    SELECT COUNT(*) INTO v_exact FROM input_version iv
                    JOIN ingestion_batch ib ON ib.batch_id=iv.batch_id
                    JOIN ingestion_attempt ia ON ia.batch_id=iv.batch_id
                      AND ia.run_id=iv.run_id AND ia.attempt_number=iv.attempt_number
                    JOIN smartbi_package p ON p.package_id=v_package
                      AND p.unit_id=v_unit AND p.attempt_id=v_attempt
                    JOIN smartbi_extraction_attempt a ON a.attempt_id=p.attempt_id
                      AND a.unit_id=p.unit_id
                    JOIN p0_campaign_unit u ON u.campaign_id=p_campaign COLLATE utf8mb4_0900_bin
                      AND u.ordinal=v_ordinal AND u.input_version_id=iv.input_version_id
                    WHERE iv.input_version_id=v_input
                      AND BINARY ib.source_resource_id=BINARY u.source_resource_id
                      AND BINARY ib.institution_id=BINARY u.institution_id
                      AND ib.business_date=u.business_date
                      AND ib.status='committed' AND ia.status='committed'
                      AND ia.committed_input_version_id=iv.input_version_id
                      AND iv.raw_sha256=p.package_sha256
                      AND BINARY iv.run_id=BINARY a.source_run_id
                      AND BINARY iv.run_id=BINARY LOWER(HEX(v_intent)) FOR SHARE;
                    IF v_exact<>1 THEN LEAVE proc; END IF;
                ELSEIF v_input IS NOT NULL THEN
                    LEAVE proc;
                END IF;
            END LOOP;
            CLOSE prior_units;
            SET p_safe=1;
        END
        """
    )
    install_with_read_view(
        """
        CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE validate_p0_current_authorization(
            IN p_campaign VARCHAR(128), IN p_manifest CHAR(64),
            IN p_target TINYINT UNSIGNED, IN p_intent CHAR(64),
            IN p_checked_at DATETIME(6), OUT p_safe TINYINT
        ) SQL SECURITY DEFINER READS SQL DATA
        proc: BEGIN
            DECLARE v_manifest CHAR(64) DEFAULT NULL;
            DECLARE v_control_state VARCHAR(16) DEFAULT NULL;
            DECLARE v_consumed TINYINT DEFAULT NULL;
            DECLARE v_current_ordinal TINYINT UNSIGNED DEFAULT NULL;
            DECLARE v_blocking_ordinal TINYINT UNSIGNED DEFAULT NULL;
            DECLARE v_halted_updated DATETIME(6) DEFAULT NULL;
            DECLARE v_prior_count BIGINT DEFAULT 0;
            DECLARE v_continuation_approval BINARY(32) DEFAULT NULL;
            DECLARE v_continuation_readiness CHAR(64) DEFAULT NULL;
            DECLARE v_continuation_created DATETIME(6) DEFAULT NULL;
            DECLARE v_latest_approval BINARY(32) DEFAULT NULL;
            DECLARE v_latest_readiness CHAR(64) DEFAULT NULL;
            DECLARE v_approval_readiness CHAR(64) DEFAULT NULL;
            DECLARE v_approval_created DATETIME(6) DEFAULT NULL;
            DECLARE v_bound_approval BINARY(32) DEFAULT NULL;
            DECLARE v_bound_readiness CHAR(64) DEFAULT NULL;
            DECLARE v_intent_count BIGINT DEFAULT 0;
            DECLARE v_approval_count BIGINT DEFAULT 0;
            -- Caller holds source identities -> ordered P0 units -> campaign.
            -- The same current-read authority governs intent issuance and start.
            SET p_safe=0;
            SELECT control_state,formal_launch_consumed INTO v_control_state,v_consumed
            FROM p0_campaign_unit
            WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND ordinal=p_target FOR SHARE;
            SELECT LOWER(HEX(manifest_sha256)) INTO v_manifest FROM p0_campaign
            WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin FOR SHARE;
            IF v_manifest IS NULL OR v_manifest<>p_manifest
                OR v_control_state IS NULL OR v_control_state<>'registered'
                OR v_consumed IS NULL OR v_consumed<>0 OR p_checked_at IS NULL
                OR p_intent NOT REGEXP '^[0-9a-f]{64}$' THEN
                LEAVE proc;
            END IF;
            SELECT ordinal,updated_at_utc INTO v_blocking_ordinal,v_halted_updated
            FROM p0_campaign_unit
            WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND ordinal<p_target
              AND control_state='halted' AND formal_launch_consumed=1
            ORDER BY ordinal DESC LIMIT 1 FOR SHARE;
            SELECT ordinal INTO v_current_ordinal FROM p0_campaign_unit
            WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin
              AND control_state='registered' ORDER BY ordinal LIMIT 1 FOR SHARE;
            CALL validate_p0_affected_chains(p_campaign,p_manifest,p_target,p_safe);
            IF v_current_ordinal<>p_target OR p_safe<>1 THEN
                SET p_safe=0;
                LEAVE proc;
            END IF;
            SELECT COUNT(*) INTO v_approval_count FROM p0_managed_node_approval
            WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin
              AND manifest_sha256=UNHEX(p_manifest) FOR SHARE;
            IF v_approval_count=0 THEN SET p_safe=0; LEAVE proc; END IF;
            SELECT approval_token,LOWER(HEX(readiness_sha256)),created_at_utc
            INTO v_latest_approval,v_latest_readiness,v_approval_created
            FROM p0_managed_node_approval
            WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin
              AND manifest_sha256=UNHEX(p_manifest)
            ORDER BY created_at_utc DESC,approval_token DESC LIMIT 1 FOR SHARE;
            SELECT COUNT(*) INTO v_intent_count FROM p0_execution_intent
            WHERE intent_token=UNHEX(p_intent) FOR SHARE;
            IF v_intent_count=1 THEN
                SELECT approval_token,LOWER(HEX(readiness_sha256))
                INTO v_bound_approval,v_bound_readiness FROM p0_execution_intent
                WHERE intent_token=UNHEX(p_intent)
                  AND campaign_id=p_campaign COLLATE utf8mb4_0900_bin
                  AND ordinal=p_target AND manifest_sha256=UNHEX(p_manifest) FOR SHARE;
            ELSEIF v_intent_count=0 THEN
                -- Intent issuance binds this locked latest tuple immediately after
                -- this check. Source start first proves the intent row exists.
                SET v_bound_approval=v_latest_approval;
                SET v_bound_readiness=v_latest_readiness;
            END IF;
            IF v_intent_count>1 OR v_latest_approval IS NULL OR v_latest_readiness IS NULL
                OR v_approval_created IS NULL OR v_approval_created>p_checked_at
                OR v_bound_approval IS NULL OR v_bound_readiness IS NULL
                OR v_bound_approval<>v_latest_approval
                OR v_bound_readiness<>v_latest_readiness THEN
                SET p_safe=0;
                LEAVE proc;
            END IF;
            SELECT COUNT(*) INTO v_prior_count FROM p0_campaign_unit
            WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND ordinal<p_target
              AND control_state<>'complete' FOR SHARE;
            IF v_prior_count>0 THEN
                SELECT k.approval_token,LOWER(HEX(k.renewed_readiness_sha256)),
                       k.created_at_utc,LOWER(HEX(a.readiness_sha256)),
                       a.created_at_utc
                INTO v_continuation_approval,v_continuation_readiness,
                     v_continuation_created,v_approval_readiness,
                     v_approval_created
                FROM p0_continuation_audit k
                JOIN p0_managed_node_approval a
                  ON a.approval_token=k.approval_token AND a.campaign_id=k.campaign_id
                    AND a.manifest_sha256=k.manifest_sha256
                WHERE k.campaign_id=p_campaign COLLATE utf8mb4_0900_bin
                  AND k.manifest_sha256=UNHEX(p_manifest)
                  AND k.affected_ordinal=v_blocking_ordinal AND k.target_ordinal=p_target
                  AND k.scope_assessment='unit_local' FOR SHARE;
                IF v_blocking_ordinal IS NULL OR v_continuation_readiness IS NULL
                    OR v_continuation_approval IS NULL OR v_latest_approval IS NULL
                    OR v_continuation_approval<>v_latest_approval
                    OR v_approval_readiness IS NULL
                    OR v_continuation_readiness<>v_approval_readiness
                    OR v_approval_created IS NULL OR v_halted_updated IS NULL
                    OR v_approval_created<=v_halted_updated
                    OR v_approval_created>v_continuation_created
                    OR v_continuation_created>p_checked_at THEN
                    SET p_safe=0;
                    LEAVE proc;
                END IF;
            END IF;
            SET p_safe=1;
        END
        """
    )
    _execute(
        """
        CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE validate_p0_source_start(
            IN p_campaign VARCHAR(128), IN p_ordinal TINYINT UNSIGNED, IN p_token VARCHAR(128)
        ) SQL SECURITY DEFINER MODIFIES SQL DATA
        proc: BEGIN
            DECLARE v_manifest CHAR(64) DEFAULT NULL;
            DECLARE v_safe TINYINT DEFAULT 0;
            -- Called before the target source lease lock. Frozen discovery is
            -- never authority: lock the full scope, then validate current facts.
            CALL lock_p0_authorization_scope(p_campaign);
            SELECT LOWER(HEX(i.manifest_sha256)) INTO v_manifest
            FROM p0_execution_intent i
            JOIN p0_campaign_unit u ON u.campaign_id=i.campaign_id AND u.ordinal=i.ordinal
            JOIN p0_campaign c ON c.campaign_id=u.campaign_id
            WHERE i.campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND i.ordinal=p_ordinal
              AND BINARY LOWER(HEX(i.intent_token))=BINARY p_token
              AND i.manifest_sha256=c.manifest_sha256
              AND BINARY i.source_resource_id=BINARY u.source_resource_id
              AND BINARY i.source_alias=BINARY u.source_alias
              AND BINARY i.institution_id=BINARY u.institution_id
              AND i.business_date=u.business_date AND i.source_start_date=u.business_date
              AND i.source_end_date=u.business_date AND i.source_limit IS NULL FOR SHARE;
            IF v_manifest IS NOT NULL THEN
                CALL validate_p0_current_authorization(
                    p_campaign,v_manifest,p_ordinal,p_token,UTC_TIMESTAMP(6),v_safe);
            END IF;
            SELECT v_safe authorized;
        END
        """
    )
    _execute(
        """
        CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE inspect_p0_continuation_decision(
            IN p_campaign VARCHAR(128), IN p_manifest CHAR(64), IN p_token CHAR(64)
        ) SQL SECURITY DEFINER READS SQL DATA
        SELECT LOWER(HEX(continuation_token)) continuation_token,campaign_id,
               LOWER(HEX(manifest_sha256)) manifest_sha256,affected_ordinal,target_ordinal,
               actor,classified_cause,LOWER(HEX(evidence_sha256)) evidence_sha256,
               scope_assessment,LOWER(HEX(renewed_readiness_sha256)) readiness_sha256,
               LOWER(HEX(approval_token)) approval_token,created_at_utc
        FROM p0_continuation_audit
        WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin
          AND manifest_sha256=UNHEX(p_manifest) AND continuation_token=UNHEX(p_token) FOR SHARE
        """
    )


def _create_runtime_procedures() -> None:
    """Role-specific recovery and current dispatch; no runtime input attachment."""
    _execute("""
        CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE reconcile_p0_runtime_source(
            IN p_campaign VARCHAR(128), IN p_manifest CHAR(64)
        ) SQL SECURITY DEFINER MODIFIES SQL DATA
        proc: BEGIN
            DECLARE v_done TINYINT DEFAULT 0;
            DECLARE v_ordinal TINYINT UNSIGNED;
            DECLARE v_unit BIGINT UNSIGNED;
            DECLARE v_attempt BIGINT UNSIGNED;
            DECLARE v_package BIGINT UNSIGNED;
            DECLARE v_count BIGINT;
            DECLARE v_exact BIGINT;
            DECLARE v_token CHAR(64);
            DECLARE v_cli CHAR(64);
            DECLARE v_version VARCHAR(64);
            DECLARE v_effect VARCHAR(16);
            DECLARE v_rows BIGINT UNSIGNED;
            DECLARE v_total BIGINT UNSIGNED;
            DECLARE v_parsed BIGINT UNSIGNED;
            DECLARE v_raw BIGINT UNSIGNED;
            DECLARE units CURSOR FOR
                SELECT ordinal FROM p0_campaign_unit
                WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin ORDER BY ordinal;
            DECLARE CONTINUE HANDLER FOR NOT FOUND SET v_done=1;
            CALL lock_p0_authorization_scope(p_campaign);
            IF NOT EXISTS(SELECT 1 FROM p0_campaign
                WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin
                  AND manifest_sha256=UNHEX(p_manifest) FOR SHARE) THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 runtime manifest mismatch';
            END IF;
            OPEN units;
            unit_loop: LOOP
                SET v_done=0;
                FETCH units INTO v_ordinal;
                IF v_done=1 THEN LEAVE unit_loop; END IF;
                SELECT s.unit_id INTO v_unit FROM smartbi_extraction_unit s
                JOIN p0_campaign_unit u ON s.source_resource_id=u.source_resource_id
                  AND s.institution_id=u.institution_id AND s.business_date=u.business_date
                WHERE u.campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND u.ordinal=v_ordinal
                FOR SHARE;
                SELECT COUNT(*),MIN(attempt_id) INTO v_count,v_attempt
                FROM smartbi_extraction_attempt WHERE unit_id=v_unit FOR SHARE;
                IF v_count=0 THEN ITERATE unit_loop; END IF;
                IF v_count<>1 THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 runtime multiple attempts';
                END IF;
                SET v_token=NULL;
                SELECT LOWER(HEX(intent_token)),LOWER(HEX(cli_artifact_sha256)),cli_version
                INTO v_token,v_cli,v_version FROM p0_execution_intent
                WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND ordinal=v_ordinal
                  AND manifest_sha256=UNHEX(p_manifest) FOR SHARE;
                SELECT COUNT(*) INTO v_exact FROM smartbi_extraction_attempt
                WHERE unit_id=v_unit AND attempt_id=v_attempt AND attempt_kind='source'
                  AND source_attempt=1 AND retry_ordinal=1
                  AND BINARY source_run_id=BINARY v_token FOR SHARE;
                IF v_token IS NULL OR v_exact<>1 THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 runtime unattached source chain';
                END IF;
                SELECT source_effect_state INTO v_effect FROM smartbi_extraction_attempt
                WHERE attempt_id=v_attempt FOR SHARE;
                IF v_effect NOT IN ('none','stopped') THEN
                    -- Uncertain effects consume allowance, but never adopt RAW/input.
                    UPDATE p0_campaign_unit SET formal_launch_consumed=1,control_state='halted',
                        smartbi_unit_id=v_unit,smartbi_attempt_id=v_attempt,intent_token=UNHEX(v_token),
                        updated_at_utc=IF(formal_launch_consumed=0,UTC_TIMESTAMP(6),updated_at_utc)
                    WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND ordinal=v_ordinal;
                    ITERATE unit_loop;
                END IF;
                SELECT COUNT(*),MIN(package_id) INTO v_count,v_package
                FROM smartbi_package WHERE unit_id=v_unit FOR SHARE;
                IF v_count>1 THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 runtime multiple packages';
                END IF;
                SET v_rows=NULL; SET v_total=NULL; SET v_parsed=NULL; SET v_raw=NULL;
                IF v_package IS NOT NULL THEN
                    SELECT cli_row_count,cli_total_rows,parsed_row_count,manifest_raw_row_count
                    INTO v_rows,v_total,v_parsed,v_raw FROM smartbi_package
                    WHERE package_id=v_package FOR SHARE;
                END IF;
                CALL attach_p0_source_evidence(p_campaign,v_ordinal,p_manifest,v_token,
                    v_unit,v_attempt,v_package,v_cli,v_version,v_rows,v_total,v_parsed,v_raw,NULL);
            END LOOP;
            CLOSE units;
        END
    """)
    _execute("""
        CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE authorize_p0_dispatch(
            IN p_campaign VARCHAR(128), IN p_manifest CHAR(64)
        ) SQL SECURITY DEFINER MODIFIES SQL DATA
        BEGIN
            DECLARE v_ordinal TINYINT UNSIGNED DEFAULT NULL;
            DECLARE v_token CHAR(64) DEFAULT NULL;
            DECLARE v_safe TINYINT DEFAULT 0;
            DECLARE v_approval_token CHAR(64) DEFAULT NULL;
            DECLARE v_attestation CHAR(64) DEFAULT NULL;
            DECLARE v_readiness CHAR(64) DEFAULT NULL;
            CALL lock_p0_authorization_scope(p_campaign);
            SELECT ordinal INTO v_ordinal FROM p0_campaign_unit
            WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND control_state='registered'
            ORDER BY ordinal LIMIT 1 FOR SHARE;
            SELECT LOWER(HEX(intent_token)) INTO v_token FROM p0_execution_intent
            WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND ordinal=v_ordinal FOR SHARE;
            CALL validate_p0_current_authorization(p_campaign,p_manifest,v_ordinal,
                COALESCE(v_token,REPEAT('0',64)),UTC_TIMESTAMP(6),v_safe);
            SELECT LOWER(HEX(approval_token)),LOWER(HEX(attestation_sha256)),
                   LOWER(HEX(readiness_sha256))
            INTO v_approval_token,v_attestation,v_readiness
            FROM p0_managed_node_approval
            WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND manifest_sha256=UNHEX(p_manifest)
            ORDER BY created_at_utc DESC,approval_token DESC LIMIT 1;
            SELECT v_safe authorized,v_ordinal ordinal,v_approval_token approval_token,
                   v_attestation attestation_sha256,v_readiness readiness_sha256;
        END
    """)


def _create_registration_procedure() -> None:
    _execute(
        """
        CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE reconcile_p0_registration_evidence(
            IN p_campaign VARCHAR(128), IN p_manifest CHAR(64)
        ) SQL SECURITY DEFINER MODIFIES SQL DATA
        proc: BEGIN
            DECLARE v_done TINYINT DEFAULT 0;
            DECLARE v_institution VARCHAR(128);
            DECLARE v_date DATE;
            DECLARE v_unit BIGINT UNSIGNED;
            DECLARE v_ordinal TINYINT UNSIGNED;
            DECLARE v_units TINYINT UNSIGNED DEFAULT 0;
            DECLARE v_manifest CHAR(64) DEFAULT NULL;
            DECLARE v_attempt BIGINT UNSIGNED;
            DECLARE v_package BIGINT UNSIGNED;
            DECLARE v_input CHAR(64);
            DECLARE v_intent CHAR(64);
            DECLARE v_cli CHAR(64);
            DECLARE v_version VARCHAR(64);
            DECLARE v_count BIGINT;
            DECLARE v_inputs BIGINT;
            DECLARE v_rows BIGINT UNSIGNED;
            DECLARE v_total BIGINT UNSIGNED;
            DECLARE v_parsed BIGINT UNSIGNED;
            DECLARE v_raw BIGINT UNSIGNED;
            DECLARE v_safe TINYINT;
            -- Registration v1 has exactly this closed source scope. Pre-lock it
            -- even before the campaign parent/FK rows exist. Caller selects no
            -- attempt, package, input, intent, state or chronology.
            DECLARE sources CURSOR FOR
                SELECT institution_id,DATE_ADD('2026-08-01',INTERVAL n DAY)
                FROM (SELECT '100570000001' institution_id UNION ALL SELECT '101590000109') i
                CROSS JOIN (SELECT 0 n UNION ALL SELECT 1 UNION ALL SELECT 2 UNION ALL
                            SELECT 3 UNION ALL SELECT 4 UNION ALL SELECT 5 UNION ALL SELECT 6) d
                ORDER BY institution_id,n;
            DECLARE units CURSOR FOR
                SELECT ordinal FROM p0_campaign_unit
                WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin
                ORDER BY ordinal FOR UPDATE;
            DECLARE CONTINUE HANDLER FOR NOT FOUND SET v_done=1;
            IF p_campaign IS NULL OR p_campaign='' OR p_manifest IS NULL
                OR p_manifest NOT REGEXP '^[0-9a-f]{64}$' THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid P0 registration identity';
            END IF;
            OPEN sources;
            source_loop: LOOP
                SET v_done=0;
                FETCH sources INTO v_institution,v_date;
                IF v_done=1 THEN LEAVE source_loop; END IF;
                SET v_unit=NULL;
                SELECT unit_id INTO v_unit FROM smartbi_extraction_unit
                WHERE source_resource_id=_utf8mb4'Iff80808101836a1f6a1fe2e5018383a6702c4dc0'
                  COLLATE utf8mb4_0900_bin
                  AND institution_id=v_institution COLLATE utf8mb4_0900_bin
                  AND business_date=v_date FOR SHARE;
                IF v_unit IS NULL THEN
                    INSERT IGNORE INTO smartbi_extraction_unit
                        (source_resource_id,institution_id,business_date,status,lease_owner,
                         lease_expires_at_utc,fencing_token,created_at_utc,updated_at_utc)
                    VALUES ('Iff80808101836a1f6a1fe2e5018383a6702c4dc0',v_institution,v_date,
                            'pending',NULL,NULL,0,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6));
                    SELECT unit_id INTO v_unit FROM smartbi_extraction_unit
                    WHERE source_resource_id=_utf8mb4'Iff80808101836a1f6a1fe2e5018383a6702c4dc0'
                      COLLATE utf8mb4_0900_bin
                      AND institution_id=v_institution COLLATE utf8mb4_0900_bin
                      AND business_date=v_date FOR SHARE;
                END IF;
            END LOOP;
            CLOSE sources;
            OPEN units;
            lock_units: LOOP
                SET v_done=0;
                FETCH units INTO v_ordinal;
                IF v_done=1 THEN LEAVE lock_units; END IF;
                SET v_units=v_units+1;
            END LOOP;
            CLOSE units;
            SELECT LOWER(HEX(manifest_sha256)) INTO v_manifest FROM p0_campaign
            WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin FOR SHARE;
            IF v_manifest IS NULL AND v_units=0 THEN LEAVE proc; END IF;
            IF v_manifest IS NULL OR v_manifest<>p_manifest OR v_units<>14 THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 registration manifest mismatch';
            END IF;
            SELECT COUNT(*) INTO v_count FROM p0_campaign_unit
            WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin
              AND source_resource_id=_utf8mb4'Iff80808101836a1f6a1fe2e5018383a6702c4dc0'
                COLLATE utf8mb4_0900_bin AND source_alias=_utf8mb4'card_order2.v1' COLLATE utf8mb4_0900_bin
              AND institution_id IN ('100570000001','101590000109')
              AND business_date BETWEEN '2026-08-01' AND '2026-08-07' AND source_limit IS NULL
              AND ordinal=DATEDIFF(business_date,'2026-08-01')*2+
                  IF(institution_id='100570000001',1,2) FOR SHARE;
            IF v_count<>14 THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 registration frozen scope mismatch';
            END IF;
            OPEN units;
            evidence_loop: LOOP
                SET v_done=0;
                FETCH units INTO v_ordinal;
                IF v_done=1 THEN LEAVE evidence_loop; END IF;
                SELECT s.unit_id,u.institution_id,u.business_date
                INTO v_unit,v_institution,v_date FROM smartbi_extraction_unit s
                JOIN p0_campaign_unit u ON s.source_resource_id=u.source_resource_id
                  AND s.institution_id=u.institution_id AND s.business_date=u.business_date
                WHERE u.campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND u.ordinal=v_ordinal
                FOR SHARE;
                SELECT COUNT(*),MIN(attempt_id) INTO v_count,v_attempt
                FROM smartbi_extraction_attempt WHERE unit_id=v_unit FOR SHARE;
                SELECT COUNT(*),MIN(LOWER(HEX(iv.input_version_id))) INTO v_inputs,v_input
                FROM input_version iv JOIN ingestion_batch ib ON ib.batch_id=iv.batch_id
                WHERE ib.source_resource_id=_utf8mb4'Iff80808101836a1f6a1fe2e5018383a6702c4dc0'
                  COLLATE utf8mb4_0900_bin
                  AND ib.institution_id=v_institution COLLATE utf8mb4_0900_bin
                  AND ib.business_date=v_date FOR SHARE;
                IF v_count=0 THEN
                    SELECT COUNT(*) INTO v_count FROM p0_campaign_unit
                    WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND ordinal=v_ordinal
                      AND (formal_launch_consumed<>0 OR smartbi_unit_id IS NOT NULL
                           OR smartbi_attempt_id IS NOT NULL OR smartbi_package_id IS NOT NULL
                           OR intent_token IS NOT NULL OR input_version_id IS NOT NULL) FOR SHARE;
                    IF v_count<>0 OR v_inputs<>0 OR
                        (SELECT COUNT(*) FROM smartbi_package WHERE unit_id=v_unit FOR SHARE)<>0 THEN
                        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 registration dangling evidence';
                    END IF;
                    ITERATE evidence_loop;
                END IF;
                IF v_count<>1 OR v_inputs>1 THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 registration multiple evidence';
                END IF;
                SET v_intent=NULL;
                SELECT LOWER(HEX(intent_token)),LOWER(HEX(cli_artifact_sha256)),cli_version
                INTO v_intent,v_cli,v_version FROM p0_execution_intent
                WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND ordinal=v_ordinal
                  AND manifest_sha256=UNHEX(p_manifest) FOR SHARE;
                IF v_intent IS NULL THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 registration intent missing';
                END IF;
                SELECT COUNT(*),MIN(package_id) INTO v_count,v_package FROM smartbi_package
                WHERE unit_id=v_unit FOR SHARE;
                IF v_count>1 THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 registration multiple packages';
                END IF;
                SET v_rows=NULL; SET v_total=NULL; SET v_parsed=NULL; SET v_raw=NULL;
                IF v_package IS NOT NULL THEN
                    SELECT cli_row_count,cli_total_rows,parsed_row_count,manifest_raw_row_count
                    INTO v_rows,v_total,v_parsed,v_raw FROM smartbi_package
                    WHERE package_id=v_package FOR SHARE;
                END IF;
                -- Existing attachment validators enforce exact null-to-value
                -- adoption, immutable package hash/counts and server chronology.
                CALL attach_p0_source_evidence(p_campaign,v_ordinal,p_manifest,v_intent,
                    v_unit,v_attempt,v_package,v_cli,v_version,v_rows,v_total,v_parsed,v_raw,NULL);
                IF v_inputs=1 THEN
                    CALL attach_p0_input_evidence(p_campaign,v_ordinal,p_manifest,v_input,NULL);
                END IF;
                CALL validate_p0_affected_chains(p_campaign,p_manifest,v_ordinal+1,v_safe);
                IF v_safe<>1 THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 registration unsafe source chain';
                END IF;
            END LOOP;
            CLOSE units;
        END
        """
    )


def _create_procedures() -> None:
    _create_authorization_procedures()
    _execute(
        """
        CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE evaluate_p0_execution_intent(
            IN p_token CHAR(64), IN p_campaign VARCHAR(128),
            IN p_ordinal TINYINT UNSIGNED, IN p_manifest CHAR(64),
            IN p_cli_artifact CHAR(64), IN p_cli_version VARCHAR(64),
            IN p_created DATETIME(6), IN p_recovery TINYINT
        ) SQL SECURITY DEFINER MODIFIES SQL DATA
        proc: BEGIN
            DECLARE v_ordinal TINYINT UNSIGNED DEFAULT NULL;
            DECLARE v_manifest CHAR(64) DEFAULT NULL;
            DECLARE v_attempts BIGINT DEFAULT 0;
            DECLARE v_source_unit BIGINT UNSIGNED DEFAULT NULL;
            DECLARE v_attempt BIGINT UNSIGNED DEFAULT NULL;
            DECLARE v_source_resource VARCHAR(255) DEFAULT NULL;
            DECLARE v_institution VARCHAR(128) DEFAULT NULL;
            DECLARE v_business_date DATE DEFAULT NULL;
            DECLARE v_control_state VARCHAR(16) DEFAULT NULL;
            DECLARE v_source_run VARCHAR(128) DEFAULT NULL;
            DECLARE v_source_attempt INT UNSIGNED DEFAULT NULL;
            DECLARE v_retry_ordinal INT UNSIGNED DEFAULT NULL;
            DECLARE v_attempt_kind VARCHAR(16) DEFAULT NULL;
            DECLARE v_effect_state VARCHAR(16) DEFAULT NULL;
            DECLARE v_existing_token CHAR(64) DEFAULT NULL;
            DECLARE v_existing_cli CHAR(64) DEFAULT NULL;
            DECLARE v_existing_version VARCHAR(64) DEFAULT NULL;
            DECLARE v_blocking_ordinal TINYINT UNSIGNED DEFAULT NULL;
            DECLARE v_continuation_readiness CHAR(64) DEFAULT NULL;
            DECLARE v_continuation_approval BINARY(32) DEFAULT NULL;
            DECLARE v_latest_approval BINARY(32) DEFAULT NULL;
            DECLARE v_latest_readiness BINARY(32) DEFAULT NULL;
            DECLARE v_approval_readiness CHAR(64) DEFAULT NULL;
            DECLARE v_approval_created DATETIME(6) DEFAULT NULL;
            DECLARE v_continuation_created DATETIME(6) DEFAULT NULL;
            DECLARE v_halted_updated DATETIME(6) DEFAULT NULL;
            DECLARE v_safe TINYINT DEFAULT 0;
            DECLARE v_prior_count BIGINT DEFAULT 0;
            DECLARE v_current_ordinal TINYINT UNSIGNED DEFAULT NULL;
            DECLARE v_fact_count BIGINT DEFAULT 0;
            IF p_token NOT REGEXP '^[0-9a-f]{64}$'
                OR p_ordinal IS NULL OR p_ordinal<1
                OR p_manifest NOT REGEXP '^[0-9a-f]{64}$'
                OR p_cli_artifact NOT REGEXP '^[0-9a-f]{64}$'
                OR p_cli_version IS NULL OR p_cli_version=''
                OR p_created IS NULL THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid P0 intent evidence';
            END IF;
            IF p_recovery=1 THEN
                -- Discovery of immutable scope only; current payload validation
                -- follows serialization. Never choose a later unit on recovery.
                SELECT ordinal,source_resource_id,institution_id,business_date
                INTO v_ordinal,v_source_resource,v_institution,v_business_date
                FROM p0_execution_intent WHERE intent_token=UNHEX(p_token)
                  AND campaign_id=p_campaign COLLATE utf8mb4_0900_bin;
            ELSE
                SELECT ordinal,source_resource_id,institution_id,business_date
            INTO v_ordinal,v_source_resource,v_institution,v_business_date
            FROM p0_campaign_unit
            WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND control_state='registered'
            ORDER BY ordinal LIMIT 1;
            END IF;
            IF v_ordinal IS NULL OR v_ordinal<>p_ordinal THEN
                SELECT 'stopped' outcome,NULL intent_token,NULL campaign_id,
                       NULL ordinal,NULL manifest_sha256,NULL approval_token,
                       NULL readiness_sha256,NULL source_resource_id,
                       NULL source_alias,NULL institution_id,NULL business_date,
                       NULL source_start_date,NULL source_end_date,NULL source_limit,
                       NULL cli_artifact_sha256,NULL cli_version,NULL created_at_utc;
                LEAVE proc;
            END IF;
            -- Frozen scope is discovery only. All authorization reads below are
            -- current reads after source identities -> ordered units -> campaign.
            CALL lock_p0_authorization_scope(p_campaign);
            SELECT unit_id INTO v_source_unit FROM smartbi_extraction_unit
            WHERE BINARY source_resource_id=BINARY v_source_resource
              AND BINARY institution_id=BINARY v_institution
              AND business_date=v_business_date FOR SHARE;
            -- Scope locks are already held. Re-read halt evidence and immutable
            -- approvals as current reads, even under REPEATABLE READ.
            SELECT ordinal,updated_at_utc INTO v_blocking_ordinal,v_halted_updated
            FROM p0_campaign_unit
            WHERE BINARY campaign_id=BINARY p_campaign AND ordinal<v_ordinal
              AND control_state='halted' AND formal_launch_consumed=1
            ORDER BY ordinal DESC LIMIT 1 FOR UPDATE;
            SELECT control_state INTO v_control_state FROM p0_campaign_unit
            WHERE BINARY campaign_id=BINARY p_campaign AND ordinal=v_ordinal FOR UPDATE;
            SELECT LOWER(HEX(manifest_sha256)) INTO v_manifest FROM p0_campaign
            WHERE BINARY campaign_id=BINARY p_campaign FOR SHARE;
            IF v_manifest IS NULL OR v_manifest<>p_manifest THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 manifest mismatch';
            END IF;
            IF p_recovery=1 THEN
                SELECT COUNT(*) INTO v_fact_count FROM p0_execution_intent i
                JOIN p0_campaign_unit u ON u.campaign_id=i.campaign_id AND u.ordinal=i.ordinal
                WHERE i.intent_token=UNHEX(p_token)
                  AND i.campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND i.ordinal=v_ordinal
                  AND i.manifest_sha256=UNHEX(p_manifest)
                  AND i.cli_artifact_sha256=UNHEX(p_cli_artifact)
                  AND BINARY i.cli_version=BINARY p_cli_version AND i.created_at_utc=p_created
                  AND BINARY i.source_resource_id=BINARY u.source_resource_id
                  AND BINARY i.source_alias=BINARY u.source_alias
                  AND BINARY i.institution_id=BINARY u.institution_id
                  AND i.business_date=u.business_date AND i.source_start_date=u.business_date
                  AND i.source_end_date=u.business_date AND i.source_limit IS NULL FOR SHARE;
                IF v_fact_count<>1 THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 recovered intent payload conflict';
                END IF;
            END IF;
            IF v_control_state<>'registered' THEN
                SELECT 'stopped' outcome,NULL intent_token,NULL campaign_id,
                       NULL ordinal,NULL manifest_sha256,NULL approval_token,
                       NULL readiness_sha256,NULL source_resource_id,
                       NULL source_alias,NULL institution_id,NULL business_date,
                       NULL source_start_date,NULL source_end_date,NULL source_limit,
                       NULL cli_artifact_sha256,NULL cli_version,NULL created_at_utc;
                LEAVE proc;
            END IF;
            SELECT LOWER(HEX(intent_token)),LOWER(HEX(cli_artifact_sha256)),cli_version
            INTO v_existing_token,v_existing_cli,v_existing_version
            FROM p0_execution_intent
            WHERE BINARY campaign_id=BINARY p_campaign AND ordinal=v_ordinal FOR SHARE;
            CALL validate_p0_current_authorization(
                p_campaign,p_manifest,v_ordinal,
                COALESCE(v_existing_token,p_token),p_created,v_safe);
            IF v_safe<>1 THEN
                SELECT 'stopped' outcome,NULL intent_token,NULL campaign_id,
                       NULL ordinal,NULL manifest_sha256,NULL approval_token,
                       NULL readiness_sha256,NULL source_resource_id,
                       NULL source_alias,NULL institution_id,NULL business_date,
                       NULL source_start_date,NULL source_end_date,NULL source_limit,
                       NULL cli_artifact_sha256,NULL cli_version,NULL created_at_utc;
                LEAVE proc;
            END IF;
            SELECT COUNT(*),MIN(a.attempt_id)
            INTO v_attempts,v_attempt
            FROM smartbi_extraction_attempt a WHERE a.unit_id=v_source_unit FOR SHARE;
            IF v_attempts>0 THEN
                IF v_attempts=1 THEN
                    SELECT source_run_id,source_attempt,retry_ordinal,attempt_kind,
                           source_effect_state
                    INTO v_source_run,v_source_attempt,v_retry_ordinal,v_attempt_kind,
                         v_effect_state
                    FROM smartbi_extraction_attempt
                    WHERE unit_id=v_source_unit AND attempt_id=v_attempt FOR SHARE;
                END IF;
                UPDATE p0_campaign_unit
                SET smartbi_unit_id=v_source_unit,smartbi_attempt_id=v_attempt,
                    intent_token=CASE
                      WHEN v_attempts=1 AND v_existing_token IS NOT NULL
                       AND BINARY v_source_run=BINARY v_existing_token
                       AND v_source_attempt=1 AND v_retry_ordinal=1
                       AND v_attempt_kind='source' AND v_effect_state IN ('none','stopped')
                      THEN UNHEX(v_existing_token) ELSE intent_token END,
                    formal_launch_consumed=1,control_state='halted',
                    updated_at_utc=UTC_TIMESTAMP(6)
                WHERE BINARY campaign_id=BINARY p_campaign AND ordinal=v_ordinal;
                SELECT 'stopped' outcome,NULL intent_token,NULL campaign_id,
                       NULL ordinal,NULL manifest_sha256,NULL approval_token,
                       NULL readiness_sha256,NULL source_resource_id,
                       NULL source_alias,NULL institution_id,NULL business_date,
                       NULL source_start_date,NULL source_end_date,NULL source_limit,
                       NULL cli_artifact_sha256,NULL cli_version,NULL created_at_utc;
                LEAVE proc;
            END IF;
            IF v_existing_token IS NOT NULL THEN
                IF v_existing_cli<>p_cli_artifact
                    OR BINARY v_existing_version<>BINARY p_cli_version THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 intent token payload conflict';
                END IF;
            ELSE
                IF p_recovery=1 THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 recovered intent is missing';
                END IF;
                IF p_created>UTC_TIMESTAMP(6)+INTERVAL 5 MINUTE THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid P0 intent timestamp';
                END IF;
                SELECT approval_token,readiness_sha256
                INTO v_latest_approval,v_latest_readiness
                FROM p0_managed_node_approval
                WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin
                  AND manifest_sha256=UNHEX(p_manifest)
                ORDER BY created_at_utc DESC,approval_token DESC LIMIT 1 FOR SHARE;
                IF v_latest_approval IS NULL OR v_latest_readiness IS NULL THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='current P0 approval required';
                END IF;
                INSERT INTO p0_execution_intent
                    (intent_token,campaign_id,ordinal,manifest_sha256,
                     approval_token,readiness_sha256,source_resource_id,
                     source_alias,institution_id,business_date,source_start_date,
                     source_end_date,source_limit,cli_artifact_sha256,cli_version,created_at_utc)
                SELECT UNHEX(p_token),campaign_id,ordinal,UNHEX(p_manifest),
                       v_latest_approval,v_latest_readiness,source_resource_id,
                       source_alias,institution_id,business_date,business_date,business_date,
                       NULL,UNHEX(p_cli_artifact),p_cli_version,p_created
                FROM p0_campaign_unit
                WHERE BINARY campaign_id=BINARY p_campaign AND ordinal=v_ordinal;
                SET v_existing_token=p_token;
            END IF;
            SELECT 'ready' outcome,LOWER(HEX(i.intent_token)) intent_token,i.campaign_id,
                   i.ordinal,LOWER(HEX(i.manifest_sha256)) manifest_sha256,
                   LOWER(HEX(i.approval_token)) approval_token,
                   LOWER(HEX(i.readiness_sha256)) readiness_sha256,
                   i.source_resource_id,i.source_alias,i.institution_id,i.business_date,
                   i.source_start_date,i.source_end_date,i.source_limit,
                   LOWER(HEX(i.cli_artifact_sha256)) cli_artifact_sha256,
                   i.cli_version,i.created_at_utc
            FROM p0_execution_intent i WHERE i.intent_token=UNHEX(v_existing_token) FOR SHARE;
        END
        """
    )
    for routine, recovery in (
        ("create_p0_execution_intent", 0),
        ("recover_p0_execution_intent", 1),
    ):
        _execute(
            f"""
            CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE {routine}(
                IN p_token CHAR(64), IN p_campaign VARCHAR(128),
                IN p_ordinal TINYINT UNSIGNED, IN p_manifest CHAR(64),
                IN p_cli_artifact CHAR(64), IN p_cli_version VARCHAR(64),
                IN p_created DATETIME(6)
            ) SQL SECURITY DEFINER MODIFIES SQL DATA
            CALL evaluate_p0_execution_intent(p_token,p_campaign,p_ordinal,p_manifest,
                                            p_cli_artifact,p_cli_version,p_created,{recovery})
            """
        )
    _execute(
        """
        CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE attach_p0_source_evidence(
            IN p_campaign VARCHAR(128), IN p_ordinal TINYINT UNSIGNED,
            IN p_manifest CHAR(64), IN p_intent CHAR(64),
            IN p_source_unit BIGINT UNSIGNED, IN p_attempt BIGINT UNSIGNED,
            IN p_package BIGINT UNSIGNED, IN p_cli_artifact CHAR(64),
            IN p_cli_version VARCHAR(64), IN p_cli_rows BIGINT UNSIGNED,
            IN p_cli_total BIGINT UNSIGNED, IN p_parsed BIGINT UNSIGNED,
            IN p_manifest_rows BIGINT UNSIGNED, IN p_updated DATETIME(6)
        ) SQL SECURITY DEFINER MODIFIES SQL DATA
        proc: BEGIN
            DECLARE v_count BIGINT DEFAULT 0;
            DECLARE v_manifest CHAR(64) DEFAULT NULL;
            DECLARE v_expected_identity VARCHAR(255) DEFAULT NULL;
            DECLARE v_existing_unit BIGINT UNSIGNED DEFAULT NULL;
            DECLARE v_existing_attempt BIGINT UNSIGNED DEFAULT NULL;
            DECLARE v_existing_package BIGINT UNSIGNED DEFAULT NULL;
            DECLARE v_existing_intent CHAR(64) DEFAULT NULL;
            DECLARE v_source_resource VARCHAR(255) DEFAULT NULL;
            DECLARE v_institution VARCHAR(128) DEFAULT NULL;
            DECLARE v_business_date DATE DEFAULT NULL;
            DECLARE v_locked_source BIGINT UNSIGNED DEFAULT NULL;
            DECLARE v_cli_rows BIGINT UNSIGNED DEFAULT NULL;
            DECLARE v_cli_total BIGINT UNSIGNED DEFAULT NULL;
            DECLARE v_parsed BIGINT UNSIGNED DEFAULT NULL;
            DECLARE v_manifest_rows BIGINT UNSIGNED DEFAULT NULL;
            SELECT source_resource_id,institution_id,business_date
            INTO v_source_resource,v_institution,v_business_date
            FROM p0_campaign_unit
            WHERE BINARY campaign_id=BINARY p_campaign AND ordinal=p_ordinal;
            SELECT unit_id INTO v_locked_source FROM smartbi_extraction_unit
            WHERE unit_id=p_source_unit
              AND BINARY source_resource_id=BINARY v_source_resource
              AND BINARY institution_id=BINARY v_institution
              AND business_date=v_business_date FOR SHARE;
            SELECT smartbi_unit_id,smartbi_attempt_id,smartbi_package_id,
                   LOWER(HEX(intent_token))
            INTO v_existing_unit,v_existing_attempt,v_existing_package,v_existing_intent
            FROM p0_campaign_unit
            WHERE BINARY campaign_id=BINARY p_campaign AND ordinal=p_ordinal FOR UPDATE;
            SELECT LOWER(HEX(manifest_sha256)) INTO v_manifest FROM p0_campaign
            WHERE BINARY campaign_id=BINARY p_campaign FOR SHARE;
            IF v_manifest IS NULL OR v_manifest<>p_manifest THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 manifest mismatch';
            END IF;
            IF v_locked_source IS NULL THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 source identity mismatch';
            END IF;
            IF (v_existing_unit IS NOT NULL AND v_existing_unit<>p_source_unit)
                OR (v_existing_attempt IS NOT NULL
                    AND NOT (v_existing_attempt<=>p_attempt))
                OR (v_existing_package IS NOT NULL
                    AND NOT (v_existing_package<=>p_package))
                OR (v_existing_intent IS NOT NULL AND v_existing_intent<>p_intent) THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 source evidence is immutable';
            END IF;
            SELECT COUNT(*) INTO v_count
            FROM p0_execution_intent i JOIN p0_campaign_unit u
              ON u.campaign_id=i.campaign_id AND u.ordinal=i.ordinal
            WHERE i.intent_token=UNHEX(p_intent) AND BINARY i.campaign_id=BINARY p_campaign
              AND i.ordinal=p_ordinal AND i.manifest_sha256=UNHEX(p_manifest)
              AND i.cli_artifact_sha256=UNHEX(p_cli_artifact)
              AND BINARY i.cli_version=BINARY p_cli_version
              AND BINARY i.source_resource_id=BINARY u.source_resource_id
              AND BINARY i.source_alias=BINARY u.source_alias
              AND BINARY i.institution_id=BINARY u.institution_id
              AND i.business_date=u.business_date AND i.source_start_date=u.business_date
              AND i.source_end_date=u.business_date AND i.source_limit IS NULL FOR SHARE;
            IF v_count<>1 THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 intent or CLI binding mismatch';
            END IF;
            SELECT COUNT(*) INTO v_count
            FROM p0_campaign_unit u
            JOIN smartbi_extraction_unit su ON su.unit_id=p_source_unit
              AND BINARY su.source_resource_id=BINARY u.source_resource_id
              AND BINARY su.institution_id=BINARY u.institution_id
              AND su.business_date=u.business_date
            JOIN smartbi_extraction_attempt a ON a.unit_id=su.unit_id AND a.attempt_id=p_attempt
            WHERE BINARY u.campaign_id=BINARY p_campaign AND u.ordinal=p_ordinal
              AND a.attempt_kind='source' AND a.source_attempt=1 AND a.retry_ordinal=1
              AND BINARY a.source_run_id=BINARY p_intent
              AND a.source_effect_state IN ('none','stopped') FOR SHARE;
            IF v_count<>1 OR (SELECT COUNT(*) FROM smartbi_extraction_attempt
                              WHERE unit_id=p_source_unit FOR SHARE)<>1 THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 exact source attempt mismatch';
            END IF;
            IF p_package IS NULL THEN
                IF p_cli_rows IS NOT NULL OR p_cli_total IS NOT NULL OR p_parsed IS NOT NULL
                    OR p_manifest_rows IS NOT NULL
                    OR (SELECT COUNT(*) FROM smartbi_package WHERE unit_id=p_source_unit FOR SHARE)<>0 THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 completeness mismatch';
                END IF;
            ELSE
                IF p_cli_rows IS NULL OR p_cli_total IS NULL OR p_parsed IS NULL
                    OR p_manifest_rows IS NULL OR p_cli_rows<>p_cli_total
                    OR p_cli_rows<>p_parsed OR p_cli_rows<>p_manifest_rows THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 completeness mismatch';
                END IF;
                SELECT CONCAT(u.source_alias,'/',u.institution_id,'/',
                              DATE_FORMAT(u.business_date,'%Y-%m-%d'),'/',p_intent)
                INTO v_expected_identity FROM p0_campaign_unit u
                WHERE BINARY u.campaign_id=BINARY p_campaign AND u.ordinal=p_ordinal;
                SELECT COUNT(*) INTO v_count
                FROM smartbi_package p JOIN smartbi_extraction_attempt a
                  ON a.unit_id=p.unit_id AND a.attempt_id=p.attempt_id
                WHERE p.package_id=p_package AND p.unit_id=p_source_unit
                  AND p.attempt_id=p_attempt
                  AND BINARY p.relative_identity=BINARY v_expected_identity
                  AND p.verified_at_utc IS NOT NULL AND p.confirmed_at_utc IS NOT NULL
                  AND BINARY a.package_candidate_identity=BINARY p.relative_identity
                  AND a.package_candidate_sha256=p.package_sha256 FOR SHARE;
                IF v_count<>1 OR (SELECT COUNT(*) FROM smartbi_package
                                  WHERE unit_id=p_source_unit FOR SHARE)<>1 THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 exact package mismatch';
                END IF;
                SELECT cli_row_count,cli_total_rows,parsed_row_count,
                       manifest_raw_row_count
                INTO v_cli_rows,v_cli_total,v_parsed,v_manifest_rows
                FROM smartbi_package WHERE package_id=p_package
                  AND unit_id=p_source_unit AND attempt_id=p_attempt FOR SHARE;
                IF v_cli_rows IS NULL OR v_cli_total IS NULL OR v_parsed IS NULL
                    OR v_manifest_rows IS NULL OR v_cli_rows<>v_cli_total
                    OR v_cli_rows<>v_parsed OR v_cli_rows<>v_manifest_rows
                    OR p_cli_rows<>v_cli_rows OR p_cli_total<>v_cli_total
                    OR p_parsed<>v_parsed OR p_manifest_rows<>v_manifest_rows THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 completeness mismatch';
                END IF;
            END IF;
            -- Validate the immutable tuple first, then preserve exact replays,
            -- including a source replay after ingestion has completed the unit.
            IF v_existing_unit=p_source_unit AND v_existing_attempt=p_attempt
                AND (v_existing_package<=>p_package) AND v_existing_intent=p_intent THEN
                LEAVE proc;
            END IF;
            UPDATE p0_campaign_unit
            SET smartbi_unit_id=p_source_unit,smartbi_attempt_id=p_attempt,
                smartbi_package_id=p_package,intent_token=UNHEX(p_intent),
                cli_row_count=v_cli_rows,cli_total_rows=v_cli_total,
                parsed_row_count=v_parsed,manifest_raw_row_count=v_manifest_rows,
                formal_launch_consumed=1,control_state='halted',updated_at_utc=UTC_TIMESTAMP(6)
            WHERE BINARY campaign_id=BINARY p_campaign AND ordinal=p_ordinal;
        END
        """
    )
    _execute(
        """
        CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE attach_p0_input_evidence(
            IN p_campaign VARCHAR(128), IN p_ordinal TINYINT UNSIGNED,
            IN p_manifest CHAR(64), IN p_input CHAR(64), IN p_updated DATETIME(6)
        ) SQL SECURITY DEFINER MODIFIES SQL DATA
        proc: BEGIN
            DECLARE v_manifest CHAR(64) DEFAULT NULL;
            DECLARE v_existing CHAR(64) DEFAULT NULL;
            DECLARE v_count BIGINT DEFAULT 0;
            SELECT LOWER(HEX(input_version_id)) INTO v_existing FROM p0_campaign_unit
            WHERE BINARY campaign_id=BINARY p_campaign AND ordinal=p_ordinal FOR UPDATE;
            SELECT LOWER(HEX(manifest_sha256)) INTO v_manifest FROM p0_campaign
            WHERE BINARY campaign_id=BINARY p_campaign FOR SHARE;
            IF v_manifest IS NULL OR v_manifest<>p_manifest THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 manifest mismatch';
            END IF;
            IF v_existing IS NOT NULL AND v_existing<>p_input THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 input evidence is immutable';
            END IF;
            SELECT COUNT(*) INTO v_count
            FROM p0_campaign_unit u
            JOIN smartbi_package p ON p.package_id=u.smartbi_package_id
              AND p.unit_id=u.smartbi_unit_id AND p.attempt_id=u.smartbi_attempt_id
            JOIN smartbi_extraction_attempt a ON a.attempt_id=u.smartbi_attempt_id
              AND a.unit_id=u.smartbi_unit_id
            JOIN input_version iv ON iv.input_version_id=UNHEX(p_input)
            JOIN ingestion_batch ib ON ib.batch_id=iv.batch_id
            JOIN ingestion_attempt ia ON ia.batch_id=iv.batch_id
              AND ia.run_id=iv.run_id AND ia.attempt_number=iv.attempt_number
            WHERE BINARY u.campaign_id=BINARY p_campaign AND u.ordinal=p_ordinal
              AND u.intent_token IS NOT NULL AND u.formal_launch_consumed=1
              AND BINARY ib.source_resource_id=BINARY u.source_resource_id
              AND BINARY ib.institution_id=BINARY u.institution_id
              AND ib.business_date=u.business_date
              AND ib.status='committed' AND ia.status='committed'
              AND ia.committed_input_version_id=iv.input_version_id
              AND iv.raw_sha256=p.package_sha256
              AND BINARY iv.run_id=BINARY a.source_run_id
              AND BINARY iv.run_id=BINARY LOWER(HEX(u.intent_token)) FOR SHARE;
            IF v_count<>1 THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 input lineage mismatch';
            END IF;
            IF v_existing=p_input THEN
                LEAVE proc;
            END IF;
            UPDATE p0_campaign_unit SET input_version_id=UNHEX(p_input),
                control_state='complete',updated_at_utc=UTC_TIMESTAMP(6)
            WHERE BINARY campaign_id=BINARY p_campaign AND ordinal=p_ordinal;
        END
        """
    )
    _create_registration_procedure()
    _execute(
        """
        CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE record_p0_managed_node_approval(
            IN p_token CHAR(64), IN p_campaign VARCHAR(128), IN p_manifest CHAR(64),
            IN p_attestation CHAR(64), IN p_readiness CHAR(64),
            IN p_operator VARCHAR(128), IN p_created DATETIME(6)
        ) SQL SECURITY DEFINER MODIFIES SQL DATA
        proc: BEGIN
            DECLARE v_manifest CHAR(64) DEFAULT NULL;
            DECLARE v_existing BIGINT DEFAULT 0;
            DECLARE v_matching BIGINT DEFAULT 0;
            IF p_token NOT REGEXP '^[0-9a-f]{64}$'
                OR p_manifest NOT REGEXP '^[0-9a-f]{64}$'
                OR p_attestation NOT REGEXP '^[0-9a-f]{64}$'
                OR p_readiness NOT REGEXP '^[0-9a-f]{64}$'
                OR p_created IS NULL OR p_created>UTC_TIMESTAMP(6) THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid P0 approval evidence';
            END IF;
            CALL lock_p0_authorization_scope(p_campaign);
            SELECT LOWER(HEX(manifest_sha256)) INTO v_manifest FROM p0_campaign
            WHERE BINARY campaign_id=BINARY p_campaign FOR SHARE;
            IF v_manifest IS NULL OR v_manifest<>p_manifest THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 manifest mismatch';
            END IF;
            SELECT COUNT(*) INTO v_existing FROM p0_managed_node_approval
            WHERE approval_token=UNHEX(p_token) FOR SHARE;
            IF v_existing=1 THEN
                SELECT COUNT(*) INTO v_matching FROM p0_managed_node_approval
                WHERE approval_token=UNHEX(p_token)
                  AND BINARY campaign_id=BINARY p_campaign
                  AND manifest_sha256=UNHEX(p_manifest)
                  AND attestation_sha256=UNHEX(p_attestation)
                  AND readiness_sha256=UNHEX(p_readiness)
                  AND BINARY operator_identity=BINARY p_operator
                  AND created_at_utc=p_created FOR SHARE;
                IF v_matching<>1 THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 approval token conflict';
                END IF;
                LEAVE proc;
            END IF;
            INSERT INTO p0_managed_node_approval
                (approval_token,campaign_id,manifest_sha256,attestation_sha256,
                 readiness_sha256,operator_identity,database_actor,created_at_utc)
            VALUES (UNHEX(p_token),p_campaign,UNHEX(p_manifest),UNHEX(p_attestation),
                    UNHEX(p_readiness),p_operator,USER(),p_created);
        END
        """
    )
    _execute(
        """
        CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE record_p0_continuation(
            IN p_token CHAR(64), IN p_campaign VARCHAR(128), IN p_manifest CHAR(64),
            IN p_affected TINYINT UNSIGNED, IN p_target TINYINT UNSIGNED,
            IN p_actor VARCHAR(128), IN p_cause VARCHAR(32), IN p_evidence CHAR(64),
            IN p_scope VARCHAR(16), IN p_readiness CHAR(64), IN p_approval CHAR(64),
            IN p_created DATETIME(6)
        ) SQL SECURITY DEFINER MODIFIES SQL DATA
        proc: BEGIN
            DECLARE v_affected_state VARCHAR(16) DEFAULT NULL;
            DECLARE v_affected_consumed TINYINT DEFAULT NULL;
            DECLARE v_affected_updated DATETIME(6) DEFAULT NULL;
            DECLARE v_target_state VARCHAR(16) DEFAULT NULL;
            DECLARE v_target_consumed TINYINT DEFAULT NULL;
            DECLARE v_manifest CHAR(64) DEFAULT NULL;
            DECLARE v_existing BIGINT DEFAULT 0;
            DECLARE v_matching BIGINT DEFAULT 0;
            DECLARE v_next_ordinal TINYINT UNSIGNED DEFAULT NULL;
            DECLARE v_blocking_ordinal TINYINT UNSIGNED DEFAULT NULL;
            DECLARE v_latest_readiness CHAR(64) DEFAULT NULL;
            DECLARE v_latest_approval BINARY(32) DEFAULT NULL;
            DECLARE v_approval_created DATETIME(6) DEFAULT NULL;
            DECLARE v_safe TINYINT DEFAULT 0;
            DECLARE v_target_source BIGINT UNSIGNED DEFAULT NULL;
            DECLARE v_target_attempts BIGINT DEFAULT 0;
            IF p_token NOT REGEXP '^[0-9a-f]{64}$'
                OR p_manifest NOT REGEXP '^[0-9a-f]{64}$'
                OR p_evidence NOT REGEXP '^[0-9a-f]{64}$'
                OR p_readiness NOT REGEXP '^[0-9a-f]{64}$'
                OR p_approval IS NULL OR p_approval NOT REGEXP '^[0-9a-f]{64}$'
                OR p_scope<>'unit_local' OR p_target<=p_affected
                OR p_created IS NULL OR p_created>UTC_TIMESTAMP(6) THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid P0 continuation evidence';
            END IF;
            CALL lock_p0_authorization_scope(p_campaign);
            SELECT control_state,formal_launch_consumed,updated_at_utc
            INTO v_affected_state,v_affected_consumed,v_affected_updated FROM p0_campaign_unit
            WHERE BINARY campaign_id=BINARY p_campaign AND ordinal=p_affected FOR UPDATE;
            SELECT control_state,formal_launch_consumed
            INTO v_target_state,v_target_consumed FROM p0_campaign_unit
            WHERE BINARY campaign_id=BINARY p_campaign AND ordinal=p_target FOR UPDATE;
            SELECT LOWER(HEX(manifest_sha256)) INTO v_manifest FROM p0_campaign
            WHERE BINARY campaign_id=BINARY p_campaign FOR SHARE;
            SELECT COUNT(*) INTO v_existing FROM p0_continuation_audit
            WHERE continuation_token=UNHEX(p_token) FOR SHARE;
            IF v_existing=1 THEN
                SELECT COUNT(*) INTO v_matching FROM p0_continuation_audit
                WHERE continuation_token=UNHEX(p_token)
                  AND BINARY campaign_id=BINARY p_campaign
                  AND manifest_sha256=UNHEX(p_manifest)
                  AND affected_ordinal=p_affected AND target_ordinal=p_target
                  AND BINARY actor=BINARY p_actor
                  AND BINARY classified_cause=BINARY p_cause
                  AND evidence_sha256=UNHEX(p_evidence)
                  AND BINARY scope_assessment=BINARY p_scope
                  AND renewed_readiness_sha256=UNHEX(p_readiness)
                  AND approval_token=UNHEX(p_approval)
                  AND created_at_utc=p_created FOR SHARE;
                IF v_matching<>1 THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 continuation token conflict';
                END IF;
                CALL inspect_p0_continuation_decision(p_campaign,p_manifest,p_token);
                LEAVE proc;
            END IF;
            SELECT ordinal INTO v_next_ordinal FROM p0_campaign_unit
            WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND control_state='registered'
            ORDER BY ordinal LIMIT 1 FOR SHARE;
            SELECT ordinal INTO v_blocking_ordinal FROM p0_campaign_unit
            WHERE BINARY campaign_id=BINARY p_campaign AND ordinal<p_target
              AND control_state='halted' AND formal_launch_consumed=1
            ORDER BY ordinal DESC LIMIT 1 FOR SHARE;
            CALL validate_p0_affected_chains(p_campaign,p_manifest,p_target,v_safe);
            SELECT s.unit_id INTO v_target_source FROM smartbi_extraction_unit s
            JOIN p0_campaign_unit u ON s.source_resource_id=u.source_resource_id
              AND s.institution_id=u.institution_id AND s.business_date=u.business_date
            WHERE u.campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND u.ordinal=p_target
            FOR SHARE;
            SELECT COUNT(*) INTO v_target_attempts FROM smartbi_extraction_attempt
            WHERE unit_id=v_target_source FOR SHARE;
            SELECT approval_token,LOWER(HEX(readiness_sha256)),created_at_utc
            INTO v_latest_approval,v_latest_readiness,v_approval_created
            FROM p0_managed_node_approval
            WHERE BINARY campaign_id=BINARY p_campaign
              AND manifest_sha256=UNHEX(p_manifest)
            ORDER BY created_at_utc DESC,approval_token DESC LIMIT 1 FOR SHARE;
            IF v_manifest IS NULL OR v_manifest<>p_manifest
                OR v_safe<>1 OR v_target_source IS NULL OR v_target_attempts<>0
                OR v_next_ordinal IS NULL OR v_blocking_ordinal IS NULL
                OR v_affected_state IS NULL OR v_target_state IS NULL
                OR v_affected_state<>'halted' OR v_affected_consumed<>1
                OR v_target_state<>'registered' OR v_target_consumed<>0
                OR v_next_ordinal<>p_target OR v_blocking_ordinal<>p_affected
                OR v_latest_readiness IS NULL OR v_latest_readiness<>p_readiness
                OR v_latest_approval IS NULL OR v_latest_approval<>UNHEX(p_approval)
                OR v_affected_updated IS NULL OR v_approval_created IS NULL
                OR v_approval_created<=v_affected_updated OR v_approval_created>p_created THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='P0 continuation is not eligible';
            END IF;
            INSERT INTO p0_continuation_audit
                (continuation_token,campaign_id,manifest_sha256,affected_ordinal,
                 target_ordinal,actor,database_actor,classified_cause,evidence_sha256,
                 scope_assessment,renewed_readiness_sha256,approval_token,created_at_utc)
            VALUES (UNHEX(p_token),p_campaign,UNHEX(p_manifest),p_affected,p_target,
                    p_actor,USER(),p_cause,UNHEX(p_evidence),p_scope,
                    UNHEX(p_readiness),UNHEX(p_approval),p_created);
            CALL inspect_p0_continuation_decision(p_campaign,p_manifest,p_token);
        END
        """
    )
    _create_runtime_procedures()
    _execute(
        """
        CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE inspect_p0_campaign_status(
            IN p_campaign VARCHAR(128), IN p_manifest CHAR(64)
        ) SQL SECURITY DEFINER READS SQL DATA
        WITH evidence AS (
          SELECT u.ordinal,u.source_resource_id,u.institution_id,u.business_date,
                 u.control_state,u.formal_launch_consumed,
                 CASE
                   WHEN a.attempt_id IS NULL THEN 'not_attempted'
                   WHEN a.status='failed' THEN 'failed'
                   WHEN a.source_effect_state IN ('active','unknown','launched') THEN 'unknown'
                   ELSE 'attempted'
                 END source_effect,
                 CASE
                   WHEN p.package_id IS NOT NULL THEN 'complete'
                   WHEN a.status='failed' THEN 'failed'
                   WHEN a.source_effect_state IN ('active','unknown','launched') THEN 'unknown'
                   ELSE 'absent'
                 END raw_state,
                 CASE
                   WHEN iv.input_version_id IS NOT NULL THEN 'committed'
                   WHEN ia.status IN ('failed','rejected') THEN 'failed'
                   WHEN ia.status='running' THEN 'unknown'
                   ELSE 'absent'
                 END input_state,
                 (SELECT COUNT(*) FROM smartbi_extraction_attempt ax
                    WHERE ax.unit_id=u.smartbi_unit_id) source_attempt_count,
                 (SELECT COUNT(*) FROM smartbi_extraction_attempt ax
                    WHERE ax.unit_id=u.smartbi_unit_id
                      AND ax.source_launch_id IS NOT NULL) contained_child_launch_count,
                 p.cli_row_count,p.cli_total_rows,p.parsed_row_count,
                 p.manifest_raw_row_count,COALESCE(iv.raw_count,ia.raw_count) input_raw_count,
                 COALESCE(iv.parsed_count,ia.parsed_count) input_parsed_count,
                 COALESCE(iv.accepted_count,ia.accepted_count) accepted_count,
                 COALESCE(iv.duplicate_count,ia.duplicate_count) duplicate_count,
                 COALESCE(iv.conflict_count,ia.conflict_count) conflict_count,
                 COALESCE(iv.quarantined_count,ia.quarantined_count) quarantined_count,
                 LOWER(HEX(p.package_sha256)) raw_identity,
                 LOWER(HEX(iv.input_version_id)) input_identity,
                 LOWER(HEX(i.intent_token)) run_identity,
                 LOWER(HEX(i.cli_artifact_sha256)) cli_artifact_sha256,i.cli_version
          FROM p0_campaign c JOIN p0_campaign_unit u ON u.campaign_id=c.campaign_id
          LEFT JOIN smartbi_extraction_attempt a
            ON a.attempt_id=u.smartbi_attempt_id AND a.unit_id=u.smartbi_unit_id
          LEFT JOIN smartbi_package p
            ON p.package_id=u.smartbi_package_id AND p.attempt_id=u.smartbi_attempt_id
              AND p.unit_id=u.smartbi_unit_id
          LEFT JOIN p0_execution_intent i
            ON i.intent_token=u.intent_token AND i.campaign_id=u.campaign_id
              AND i.ordinal=u.ordinal
          LEFT JOIN ingestion_batch b
            ON BINARY b.source_resource_id=BINARY u.source_resource_id
              AND BINARY b.institution_id=BINARY u.institution_id
              AND b.business_date=u.business_date
          LEFT JOIN ingestion_attempt ia
            ON ia.batch_id=b.batch_id AND BINARY ia.run_id=BINARY LOWER(HEX(u.intent_token))
              AND ia.attempt_number=1
          LEFT JOIN input_version iv
            ON iv.input_version_id=COALESCE(u.input_version_id,ia.committed_input_version_id)
              AND iv.batch_id=b.batch_id AND BINARY iv.run_id=BINARY ia.run_id
              AND iv.attempt_number=ia.attempt_number
          WHERE BINARY c.campaign_id=BINARY p_campaign
            AND c.manifest_sha256=UNHEX(p_manifest)
        )
        SELECT ordinal,source_resource_id,institution_id,business_date,control_state,
               formal_launch_consumed,source_effect,raw_state,input_state,
               CASE
                 WHEN input_state='committed' THEN 'input_committed'
                 WHEN raw_state='complete' THEN 'raw_complete'
                 WHEN source_effect='failed' OR raw_state='failed' OR input_state='failed'
                   THEN 'failed'
                 WHEN source_effect='attempted' THEN 'source_attempted'
                 WHEN source_effect='unknown' OR raw_state='unknown' OR input_state='unknown'
                   THEN 'unresolved'
                 ELSE 'not_attempted'
               END derived_state,source_attempt_count,contained_child_launch_count,
               cli_row_count,cli_total_rows,parsed_row_count,manifest_raw_row_count,
               input_raw_count,input_parsed_count,accepted_count,duplicate_count,
               conflict_count,quarantined_count,raw_identity,input_identity,run_identity,
               cli_artifact_sha256,cli_version
        FROM evidence ORDER BY ordinal
        """
    )
    _execute(
        """
        CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE inspect_p0_campaign_report(
            IN p_campaign VARCHAR(128), IN p_manifest CHAR(64)
        ) SQL SECURITY DEFINER READS SQL DATA
        SELECT COUNT(DISTINCT u.ordinal) unit_count,
               COUNT(DISTINCT CASE WHEN u.formal_launch_consumed=1
                              THEN u.ordinal END) formal_launch_consumed_count,
               COUNT(DISTINCT CASE WHEN u.smartbi_package_id IS NOT NULL
                              THEN u.ordinal END) raw_complete_count,
               COUNT(DISTINCT CASE WHEN iv.input_version_id IS NOT NULL
                              THEN u.ordinal END) input_committed_count,
               COUNT(DISTINCT CASE WHEN u.control_state='halted'
                              THEN u.ordinal END) halted_count,
               COUNT(DISTINCT i.intent_token) intent_count,
               COUNT(DISTINCT k.continuation_token) continuation_count
        FROM p0_campaign c JOIN p0_campaign_unit u ON u.campaign_id=c.campaign_id
        LEFT JOIN p0_execution_intent i
          ON i.campaign_id=u.campaign_id AND i.ordinal=u.ordinal
        LEFT JOIN ingestion_batch b
          ON BINARY b.source_resource_id=BINARY u.source_resource_id
            AND BINARY b.institution_id=BINARY u.institution_id
            AND b.business_date=u.business_date
        LEFT JOIN ingestion_attempt ia
          ON ia.batch_id=b.batch_id AND BINARY ia.run_id=BINARY LOWER(HEX(u.intent_token))
            AND ia.attempt_number=1
        LEFT JOIN input_version iv
          ON iv.input_version_id=COALESCE(u.input_version_id,ia.committed_input_version_id)
            AND iv.batch_id=b.batch_id AND BINARY iv.run_id=BINARY ia.run_id
            AND iv.attempt_number=ia.attempt_number
        LEFT JOIN p0_continuation_audit k ON k.campaign_id=c.campaign_id
        WHERE BINARY c.campaign_id=BINARY p_campaign
          AND c.manifest_sha256=UNHEX(p_manifest)
        """
    )


_STRUCTURAL_SCHEMA_CTE = """
        safety_tables AS (
            SELECT 'p0_campaign' name UNION ALL SELECT 'p0_campaign_unit'
            UNION ALL SELECT 'p0_execution_intent' UNION ALL SELECT 'p0_managed_node_approval'
            UNION ALL SELECT 'p0_continuation_audit' UNION ALL SELECT 'smartbi_extraction_unit'
            UNION ALL SELECT 'smartbi_extraction_attempt' UNION ALL SELECT 'smartbi_package'
            UNION ALL SELECT 'smartbi_extraction_checkpoint' UNION ALL SELECT 'smartbi_source_effect_resolution'
            UNION ALL SELECT 'ingestion_batch' UNION ALL SELECT 'ingestion_attempt'
            UNION ALL SELECT 'input_version' UNION ALL SELECT 'input_version_member'
        ),
        structural_rows AS (
            SELECT 'table' kind,t.TABLE_NAME name,0 position,
                SHA2(CONVERT(JSON_ARRAY(t.TABLE_NAME,t.ENGINE,t.ROW_FORMAT,t.TABLE_COLLATION)
                    USING utf8mb4),256) row_sha256
            FROM information_schema.TABLES t JOIN safety_tables s ON s.name=t.TABLE_NAME
            WHERE t.TABLE_SCHEMA=DATABASE()
            UNION ALL
            SELECT 'column',CONCAT(c.TABLE_NAME,'.',c.COLUMN_NAME),c.ORDINAL_POSITION,
                SHA2(CONVERT(JSON_ARRAY(c.TABLE_NAME,c.COLUMN_NAME,c.ORDINAL_POSITION,
                    c.COLUMN_TYPE,c.IS_NULLABLE,c.COLUMN_DEFAULT,c.EXTRA,c.COLLATION_NAME,
                    c.GENERATION_EXPRESSION) USING utf8mb4),256)
            FROM information_schema.COLUMNS c JOIN safety_tables s ON s.name=c.TABLE_NAME
            WHERE c.TABLE_SCHEMA=DATABASE()
            UNION ALL
            SELECT 'constraint',CONCAT(t.TABLE_NAME,'.',t.CONSTRAINT_NAME),0,
                SHA2(CONVERT(JSON_ARRAY(t.TABLE_NAME,t.CONSTRAINT_NAME,t.CONSTRAINT_TYPE,
                    t.ENFORCED,c.CHECK_CLAUSE,r.UNIQUE_CONSTRAINT_NAME,r.MATCH_OPTION,
                    r.UPDATE_RULE,r.DELETE_RULE,
                    IF(r.UNIQUE_CONSTRAINT_SCHEMA IS NULL,NULL,r.UNIQUE_CONSTRAINT_SCHEMA=DATABASE())) USING utf8mb4),256)
            FROM information_schema.TABLE_CONSTRAINTS t JOIN safety_tables s ON s.name=t.TABLE_NAME
            LEFT JOIN information_schema.CHECK_CONSTRAINTS c ON c.CONSTRAINT_SCHEMA=t.CONSTRAINT_SCHEMA
                AND c.CONSTRAINT_NAME=t.CONSTRAINT_NAME
            LEFT JOIN information_schema.REFERENTIAL_CONSTRAINTS r ON r.CONSTRAINT_SCHEMA=t.CONSTRAINT_SCHEMA
                AND r.CONSTRAINT_NAME=t.CONSTRAINT_NAME AND r.TABLE_NAME=t.TABLE_NAME
            WHERE t.TABLE_SCHEMA=DATABASE()
            UNION ALL
            SELECT 'key',CONCAT(k.TABLE_NAME,'.',k.CONSTRAINT_NAME),k.ORDINAL_POSITION,
                SHA2(CONVERT(JSON_ARRAY(k.TABLE_NAME,k.CONSTRAINT_NAME,k.COLUMN_NAME,
                    k.ORDINAL_POSITION,k.POSITION_IN_UNIQUE_CONSTRAINT,k.REFERENCED_TABLE_NAME,
                    k.REFERENCED_COLUMN_NAME,
                    IF(k.REFERENCED_TABLE_SCHEMA IS NULL,NULL,k.REFERENCED_TABLE_SCHEMA=DATABASE())) USING utf8mb4),256)
            FROM information_schema.KEY_COLUMN_USAGE k JOIN safety_tables s ON s.name=k.TABLE_NAME
            WHERE k.TABLE_SCHEMA=DATABASE()
            UNION ALL
            SELECT 'index',CONCAT(i.TABLE_NAME,'.',i.INDEX_NAME),i.SEQ_IN_INDEX,
                SHA2(CONVERT(JSON_ARRAY(i.TABLE_NAME,i.INDEX_NAME,i.SEQ_IN_INDEX,i.COLUMN_NAME,
                    i.NON_UNIQUE,i.SUB_PART,i.EXPRESSION,i.COLLATION,i.INDEX_TYPE,i.IS_VISIBLE)
                    USING utf8mb4),256)
            FROM information_schema.STATISTICS i JOIN safety_tables s ON s.name=i.TABLE_NAME
            WHERE i.TABLE_SCHEMA=DATABASE()
        ),
        structural_ordered AS (
            SELECT ROW_NUMBER() OVER (ORDER BY BINARY kind,BINARY name,position) n,row_sha256
            FROM structural_rows
        ),
        structural_fingerprint AS (
            SELECT 0 n,CAST(SHA2('cardbi.p0.structure.v1',256) AS CHAR(64)) digest
            UNION ALL
            SELECT f.n+1,CAST(SHA2(CONCAT(f.digest,s.row_sha256),256) AS CHAR(64))
            FROM structural_fingerprint f JOIN structural_ordered s ON s.n=f.n+1
        )
"""

# Approved clean 07 -> 08 catalog, confined to the execution/lineage contract.
_STRUCTURAL_SCHEMA_SHA256 = "c7d29aca8a1d4c8dbee64b12e407dfce9875da2b71e24cd4f9fa546338c89bf4"


def _create_readiness_definition_projection() -> None:
    """Expose only the complete definition digest through narrow EXECUTE rights.

    This query runs outside inspect_p0_readiness, avoiding self-referential
    expected hashes. Consumers pin its authored result, deployment preflight
    independently pins both procedure bodies. No SHOW_ROUTINE/global SELECT
    or business-table access is granted to the operator.
    """
    _execute(
        """
        CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE inspect_p0_readiness_definition()
        SQL SECURITY DEFINER READS SQL DATA
        SELECT (
            SELECT SHA2(CONVERT(TRIM(REPLACE(r.ROUTINE_DEFINITION,
                CONCAT(CHAR(13),CHAR(10)),CHAR(10))) USING utf8mb4),256)
            FROM information_schema.ROUTINES r
            WHERE r.ROUTINE_SCHEMA=DATABASE() AND BINARY r.ROUTINE_NAME=BINARY 'inspect_p0_readiness'
        ) readiness_body_sha256,
        COALESCE((
            SELECT r.ROUTINE_TYPE='PROCEDURE' AND r.SECURITY_TYPE='DEFINER'
                AND BINARY r.DEFINER=BINARY CURRENT_USER() AND r.SQL_DATA_ACCESS='READS SQL DATA'
                AND r.ROUTINE_DEFINITION IS NOT NULL
            FROM information_schema.ROUTINES r
            WHERE r.ROUTINE_SCHEMA=DATABASE() AND BINARY r.ROUTINE_NAME=BINARY 'inspect_p0_readiness'
        ),0) definition_metadata_exact
        """
    )


def _create_readiness_projection() -> None:
    """Read-view projection; no probe DML, locks or session changes.

    Pin 23 routine metadata rows, the 22 non-self routine bodies, and the full
    structural contract of the 14 execution/lineage tables (533 catalog rows).
    The actual definer enters the fingerprint; routine ownership must agree with
    this procedure's execution identity. Deployments still pin the approved
    definer through preflight; consumers independently pin this procedure's
    complete body via inspect_p0_readiness_definition and combine both digests.
    DDL writers must be stopped during attestation: MySQL catalog metadata is
    not an InnoDB MVCC snapshot. Business/approval census shares one read view.
    """
    indexes = (
        ("p0_campaign_unit", "PRIMARY", "campaign_id,ordinal", 0),
        (
            "p0_campaign_unit",
            "ix_p0_campaign_unit_batch",
            "source_resource_id,institution_id,business_date,campaign_id,ordinal",
            1,
        ),
        (
            "p0_managed_node_approval",
            "ix_p0_managed_node_approval_campaign",
            "campaign_id,created_at_utc,approval_token",
            1,
        ),
        (
            "p0_execution_intent",
            "uq_uq_p0_execution_intent_campaign_unit",
            "campaign_id,ordinal",
            0,
        ),
        (
            "smartbi_extraction_unit",
            "uq_uq_smartbi_unit_identity",
            "source_resource_id,institution_id,business_date",
            0,
        ),
        (
            "smartbi_extraction_attempt",
            "ix_smartbi_attempt_unit_status",
            "unit_id,status,attempt_id",
            1,
        ),
        ("smartbi_package", "uq_uq_smartbi_package_unit", "unit_id", 0),
        (
            "ingestion_batch",
            "uq_ingestion_batch_identity",
            "source_resource_id,institution_id,business_date",
            0,
        ),
        (
            "input_version",
            "uq_input_version_attempt_identity",
            "batch_id,run_id,attempt_number,input_version_id",
            0,
        ),
    )
    index_rows = " UNION ALL ".join(
        f"SELECT '{table}' table_name,'{name}' index_name,{position} seq_in_index,"
        f"'{column}' column_name,{non_unique} non_unique"
        for table, name, columns, non_unique in indexes
        for position, column in enumerate(columns.split(","), 1)
    )
    reading = (
        "assert_p0_downgrade_safe",
        "validate_p0_affected_chains",
        "validate_p0_current_authorization",
        "validate_p0_affected_chains_read_view",
        "validate_p0_current_authorization_read_view",
        "inspect_p0_continuation_decision",
        "inspect_p0_readiness",
        "inspect_p0_readiness_definition",
        "inspect_p0_campaign_status",
        "inspect_p0_campaign_report",
    )
    modifying = (
        "lock_p0_authorization_scope",
        "validate_p0_source_start",
        "reconcile_p0_registration_evidence",
        "reconcile_p0_runtime_source",
        "authorize_p0_dispatch",
        "evaluate_p0_execution_intent",
        "recover_p0_execution_intent",
        "record_smartbi_source_effect_resolution",
        "create_p0_execution_intent",
        "attach_p0_source_evidence",
        "attach_p0_input_evidence",
        "record_p0_managed_node_approval",
        "record_p0_continuation",
    )
    pinned = {
        name: _AUTHORED_BODY_DIGESTS[name]
        for name in (*reading, *modifying)
        if name != "inspect_p0_readiness"
    }
    routine_rows = " UNION ALL ".join(
        f"SELECT '{name}' routine_name,'{access}' sql_data_access,"
        + (f"'{pinned[name]}'" if name in pinned else "NULL")
        + " body_sha256"
        for names, access in ((reading, "READS SQL DATA"), (modifying, "MODIFIES SQL DATA"))
        for name in names
    )
    _execute(
        f"""
        CREATE DEFINER='cardbi_p0_definer'@'%' PROCEDURE inspect_p0_readiness(
            IN p_campaign VARCHAR(128), IN p_manifest CHAR(64)
        ) SQL SECURITY DEFINER READS SQL DATA
        BEGIN
        DECLARE v_target TINYINT UNSIGNED DEFAULT NULL;
        DECLARE v_token CHAR(64) DEFAULT NULL;
        DECLARE v_safe TINYINT DEFAULT 0;
        DECLARE v_structural_sha256 CHAR(64) DEFAULT NULL;
        SELECT ordinal INTO v_target FROM p0_campaign_unit
        WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND control_state='registered'
        ORDER BY ordinal LIMIT 1;
        SELECT LOWER(HEX(intent_token)) INTO v_token FROM p0_execution_intent
        WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin AND ordinal=v_target;
        CALL validate_p0_current_authorization_read_view(p_campaign,p_manifest,v_target,
            COALESCE(v_token,REPEAT('0',64)),UTC_TIMESTAMP(6),v_safe);
        WITH RECURSIVE
        {_STRUCTURAL_SCHEMA_CTE}
        SELECT digest INTO v_structural_sha256
        FROM structural_fingerprint ORDER BY n DESC LIMIT 1;
        WITH RECURSIVE
        days AS (SELECT 0 n UNION ALL SELECT n+1 FROM days WHERE n<6),
        institutions AS (
            SELECT _utf8mb4'100570000001' institution_id,_utf8mb4'AUB' institution_name,1 slot
            UNION ALL SELECT _utf8mb4'101590000109',_utf8mb4'SwiftPass(HongKong)',2
        ),
        frozen AS (
            SELECT _utf8mb4'Iff80808101836a1f6a1fe2e5018383a6702c4dc0' source_resource_id,
                   i.institution_id,i.institution_name,
                   DATE_ADD('2026-08-01',INTERVAL d.n DAY) business_date,d.n*2+i.slot ordinal
            FROM days d CROSS JOIN institutions i
        ),
        campaign AS (
            SELECT campaign_id,manifest_sha256 FROM p0_campaign
            WHERE campaign_id=p_campaign COLLATE utf8mb4_0900_bin
              AND manifest_sha256=UNHEX(p_manifest)
        ),
        units AS (
            SELECT u.*
            FROM campaign c JOIN p0_campaign_unit u ON u.campaign_id=c.campaign_id
            JOIN frozen f ON u.source_resource_id=f.source_resource_id COLLATE utf8mb4_0900_bin
              AND u.institution_id=f.institution_id COLLATE utf8mb4_0900_bin
              AND u.business_date=f.business_date AND u.ordinal=f.ordinal
              AND u.source_alias=_utf8mb4'card_order2.v1' COLLATE utf8mb4_0900_bin
              AND u.institution_name=f.institution_name COLLATE utf8mb4_0900_bin
              AND u.source_limit IS NULL
        ),
        sources AS (
            SELECT s.unit_id FROM frozen f JOIN smartbi_extraction_unit s
              ON s.source_resource_id=f.source_resource_id COLLATE utf8mb4_0900_bin
              AND s.institution_id=f.institution_id COLLATE utf8mb4_0900_bin
              AND s.business_date=f.business_date
        ),
        approval AS (
            SELECT a.approval_token,a.attestation_sha256,a.readiness_sha256,a.created_at_utc
            FROM campaign c JOIN p0_managed_node_approval a ON a.campaign_id=c.campaign_id
              AND a.manifest_sha256=c.manifest_sha256
            ORDER BY a.created_at_utc DESC,a.approval_token DESC LIMIT 1
        ),
        expected_indexes AS ({index_rows}),
        index_objects AS (SELECT DISTINCT table_name,index_name FROM expected_indexes),
        actual_indexes AS (
            SELECT s.table_name,s.index_name,s.seq_in_index,s.column_name,s.non_unique,
                   s.sub_part,s.expression,s.collation,s.index_type,s.is_visible
            FROM information_schema.STATISTICS s JOIN index_objects e
              ON s.table_name=e.table_name AND s.index_name=e.index_name
            WHERE s.table_schema=DATABASE()
        ),
        expected_routines AS ({routine_rows}),
        actual_routines AS (
            SELECT r.routine_name,r.routine_type,r.security_type,r.definer,r.sql_data_access,
                   CASE WHEN e.body_sha256 IS NOT NULL THEN
                     SHA2(CONVERT(TRIM(REPLACE(r.ROUTINE_DEFINITION,
                       CONCAT(CHAR(13),CHAR(10)),CHAR(10))) USING utf8mb4),256)
                   END body_sha256
            FROM information_schema.ROUTINES r
            LEFT JOIN expected_routines e ON e.routine_name=r.routine_name
            WHERE r.routine_schema=DATABASE()
              AND (LOCATE('p0',r.routine_name)>0
                   OR r.routine_name='record_smartbi_source_effect_resolution')
        ),
        revision_rows AS (SELECT version_num FROM alembic_version),
        schema_rows AS (
            SELECT 'index' kind,CONCAT(table_name,'.',index_name) name,seq_in_index position,
                   SHA2(CONVERT(JSON_ARRAY(table_name,index_name,seq_in_index,column_name,
                       non_unique,sub_part,expression,collation,index_type,is_visible)
                       USING utf8mb4),256) row_sha256 FROM actual_indexes
            UNION ALL
            SELECT 'routine',routine_name,0,
                   SHA2(CONVERT(JSON_ARRAY(routine_name,routine_type,security_type,definer,
                       sql_data_access,body_sha256) USING utf8mb4),256) FROM actual_routines
            UNION ALL
            SELECT 'revision',version_num,0,SHA2(CONVERT(JSON_ARRAY(version_num)
                       USING utf8mb4),256) FROM revision_rows
            UNION ALL
            SELECT 'structure','execution-lineage',0,v_structural_sha256
        ),
        ordered_schema AS (
            SELECT ROW_NUMBER() OVER (ORDER BY BINARY kind,BINARY name,position) n,row_sha256
            FROM schema_rows
        ),
        fingerprint AS (
            SELECT 0 n,CAST(SHA2('cardbi.p0.readiness-schema.v1',256) AS CHAR(64)) digest
            UNION ALL
            SELECT f.n+1,CAST(SHA2(CONCAT(f.digest,s.row_sha256),256) AS CHAR(64))
            FROM fingerprint f JOIN ordered_schema s ON s.n=f.n+1
        )
        SELECT (SELECT campaign_id FROM campaign) campaign_id,
               v_target authorized_ordinal,
               IF(v_token IS NOT NULL,1,0) recoverable_intent_count,
               COALESCE(v_safe=1
                 AND NOT EXISTS(SELECT 1 FROM units u JOIN smartbi_extraction_unit s
                     ON s.source_resource_id=u.source_resource_id
                     AND s.institution_id=u.institution_id AND s.business_date=u.business_date
                     JOIN smartbi_extraction_attempt a ON a.unit_id=s.unit_id
                     WHERE u.ordinal>=v_target)
                 AND (SELECT COUNT(*) FROM sources s JOIN smartbi_extraction_attempt a
                     ON a.unit_id=s.unit_id)=(SELECT COUNT(smartbi_attempt_id) FROM units)
                 AND (SELECT COUNT(*) FROM sources s JOIN smartbi_package p
                     ON p.unit_id=s.unit_id)=(SELECT COUNT(smartbi_package_id) FROM units)
                 AND (SELECT COUNT(*) FROM frozen f JOIN ingestion_batch b
                     ON b.source_resource_id=f.source_resource_id COLLATE utf8mb4_0900_bin
                     AND b.institution_id=f.institution_id COLLATE utf8mb4_0900_bin
                     AND b.business_date=f.business_date JOIN input_version iv
                     ON iv.batch_id=b.batch_id)=(SELECT COUNT(input_version_id) FROM units)
                 AND NOT EXISTS(SELECT 1 FROM p0_execution_intent i JOIN frozen f
                     ON i.source_resource_id=f.source_resource_id COLLATE utf8mb4_0900_bin
                     AND i.institution_id=f.institution_id COLLATE utf8mb4_0900_bin
                     AND i.business_date=f.business_date
                     WHERE i.campaign_id<>p_campaign COLLATE utf8mb4_0900_bin
                       OR i.ordinal>v_target),0) renewed_evidence_exact,
               (SELECT LOWER(HEX(manifest_sha256)) FROM campaign) manifest_sha256,
               (SELECT COUNT(*) FROM frozen) frozen_unit_count,
               (SELECT COUNT(*) FROM units) unit_count,
               (SELECT COALESCE(SUM(formal_launch_consumed),0) FROM units) formal_launch_consumed_count,
               (SELECT COUNT(*) FROM units WHERE control_state='halted') halted_count,
               (SELECT COUNT(*) FROM units WHERE control_state='complete') complete_count,
               (SELECT COUNT(*) FROM sources) source_unit_count,
               (SELECT COUNT(*) FROM sources s JOIN smartbi_extraction_attempt a
                  ON a.unit_id=s.unit_id) source_attempt_count,
               (SELECT COUNT(*) FROM sources s JOIN smartbi_extraction_attempt a
                  ON a.unit_id=s.unit_id WHERE a.source_launch_id IS NOT NULL) source_launch_count,
               (SELECT COUNT(*) FROM sources s JOIN smartbi_package p
                  ON p.unit_id=s.unit_id) package_count,
               (SELECT COUNT(*) FROM frozen f JOIN ingestion_batch b
                  ON b.source_resource_id=f.source_resource_id COLLATE utf8mb4_0900_bin
                  AND b.institution_id=f.institution_id COLLATE utf8mb4_0900_bin
                  AND b.business_date=f.business_date JOIN input_version v
                  ON v.batch_id=b.batch_id) input_version_count,
               (SELECT COUNT(*) FROM frozen f JOIN p0_execution_intent i
                  ON i.source_resource_id=f.source_resource_id COLLATE utf8mb4_0900_bin
                  AND i.institution_id=f.institution_id COLLATE utf8mb4_0900_bin
                  AND i.business_date=f.business_date
                  WHERE i.campaign_id=p_campaign COLLATE utf8mb4_0900_bin) intent_count,
               EXISTS(SELECT 1 FROM approval) approval_exists,
               (SELECT LOWER(HEX(approval_token)) FROM approval) approval_token,
               (SELECT LOWER(HEX(attestation_sha256)) FROM approval) attestation_sha256,
               (SELECT LOWER(HEX(readiness_sha256)) FROM approval) readiness_sha256,
               (SELECT created_at_utc FROM approval) approval_created_at_utc,
               (SELECT MAX(version_num) FROM revision_rows) schema_revision,
               COALESCE(
                 (SELECT COUNT(*)=1 AND MIN(version_num)='20261008_08' FROM revision_rows)
                  AND v_structural_sha256='{_STRUCTURAL_SCHEMA_SHA256}'
                 AND (SELECT COUNT(*) FROM actual_indexes)=(SELECT COUNT(*) FROM expected_indexes)
                 AND (SELECT COUNT(*) FROM expected_indexes e JOIN actual_indexes a
                   ON a.table_name=e.table_name AND a.index_name=e.index_name
                     AND a.seq_in_index=e.seq_in_index AND BINARY a.column_name=BINARY e.column_name
                     AND a.non_unique=e.non_unique AND a.sub_part IS NULL AND a.expression IS NULL
                     AND a.collation='A' AND a.index_type='BTREE' AND a.is_visible='YES')
                     =(SELECT COUNT(*) FROM expected_indexes)
                 AND (SELECT COUNT(*) FROM actual_routines)=23
                 AND (SELECT COUNT(*) FROM expected_routines e JOIN actual_routines a
                   ON a.routine_name=e.routine_name AND a.routine_type='PROCEDURE'
                     AND a.security_type='DEFINER' AND BINARY a.definer=BINARY CURRENT_USER()
                     AND a.sql_data_access=e.sql_data_access
                     AND (e.body_sha256 IS NULL OR BINARY a.body_sha256=BINARY e.body_sha256))=23,
                 0) schema_exact,
               (SELECT digest FROM fingerprint ORDER BY n DESC LIMIT 1) schema_fingerprint_sha256;
        END
        """
    )


def downgrade() -> None:
    """Refuse evidence loss before DDL; runtime writers must be stopped."""
    connection = op.get_bind()
    try:
        # Audit access stays behind the locked definer, even after grant convergence.
        connection.exec_driver_sql("CALL assert_p0_downgrade_safe()")
    except sa.exc.DBAPIError as error:
        arguments = error.orig.args
        if (
            len(arguments) == 2
            and arguments[0] == 1644
            and arguments[1]
            in {
                "P0 campaign evidence exists; downgrade refused",
                "Package completeness evidence exists; downgrade refused",
                "Durable source evidence exists; downgrade refused",
            }
        ):
            raise RuntimeError(arguments[1]) from error
        raise
    for procedure in (
        "assert_p0_downgrade_safe",
        "validate_p0_affected_chains_read_view",
        "validate_p0_current_authorization_read_view",
        "reconcile_p0_runtime_source",
        "authorize_p0_dispatch",
        "reconcile_p0_registration_evidence",
        "recover_p0_execution_intent",
        "evaluate_p0_execution_intent",
        "inspect_p0_continuation_decision",
        "validate_p0_affected_chains",
        "validate_p0_current_authorization",
        "validate_p0_source_start",
        "lock_p0_authorization_scope",
        "inspect_p0_campaign_report",
        "inspect_p0_campaign_status",
        "inspect_p0_readiness",
        "inspect_p0_readiness_definition",
        "record_p0_continuation",
        "record_p0_managed_node_approval",
        "attach_p0_input_evidence",
        "attach_p0_source_evidence",
        "create_p0_execution_intent",
    ):
        _execute(f"DROP PROCEDURE IF EXISTS {procedure}")
    _execute("DROP PROCEDURE record_smartbi_source_effect_resolution")
    _execute(_source_effect_resolution_procedure(stable_definer=False))
    op.drop_table("p0_continuation_audit")
    op.drop_table("p0_execution_intent")
    op.drop_table("p0_managed_node_approval")
    op.drop_table("p0_campaign_unit")
    op.drop_table("p0_campaign")
    package_indexes = sa.inspect(connection).get_indexes("smartbi_package")
    if not any(
        index["name"] != "uq_uq_smartbi_package_unit_attempt_target"
        and index["column_names"][:2] == ["unit_id", "attempt_id"]
        for index in package_indexes
    ):
        op.create_index(
            "ix_smartbi_package_attempt_restore",
            "smartbi_package",
            ["unit_id", "attempt_id"],
        )
    op.drop_constraint("uq_smartbi_package_unit_attempt_target", "smartbi_package", type_="unique")
    op.drop_constraint("ck_smartbi_package_verified_counts", "smartbi_package", type_="check")
    for column_name in (
        "manifest_raw_row_count",
        "parsed_row_count",
        "cli_total_rows",
        "cli_row_count",
    ):
        op.drop_column("smartbi_package", column_name)
