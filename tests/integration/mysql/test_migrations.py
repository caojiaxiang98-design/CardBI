"""Real MySQL migration tests for the Round 1B input-commit schema."""

from collections.abc import Callable, Generator
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import re

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import Connection, Engine, event, inspect, select
from sqlalchemy.exc import DBAPIError

from cardbi.persistence.schema import ingestion_batch, ods_card_order_version
from cardbi.connector.smartbi.ledger import _ExtractionLedgerRepository, UnitIdentity


EXPECTED_TABLES = {
    "ads_report_conclusion",
    "ads_report_metric",
    "ads_report_module",
    "dwd_card_order_fact",
    "dwd_fact_lineage",
    "dws_card_group_cell",
    "dws_transaction_cell",
    "ingestion_batch",
    "ingestion_attempt",
    "ods_card_order_version",
    "ods_card_order_conflict_version",
    "ods_card_order_current",
    "ingestion_row_finding",
    "input_version",
    "input_version_member",
    "ingestion_checkpoint",
    "smartbi_extraction_unit",
    "smartbi_extraction_attempt",
    "smartbi_package",
    "smartbi_extraction_checkpoint",
    "smartbi_source_effect_resolution",
    "p0_campaign",
    "p0_campaign_unit",
    "p0_execution_intent",
    "p0_routine_install_journal",
    "p0_managed_node_approval",
    "p0_continuation_audit",
    "report_build",
    "report_build_stage",
    "report_input_qualification",
    "report_manifest",
    "report_manifest_dependency",
    "report_manifest_input",
    "report_publication_audit",
    "report_publication_pointer",
    "report_qualification_input",
    "report_snapshot",
}

REVISION_09_TABLES = {
    "ads_report_conclusion",
    "ads_report_metric",
    "ads_report_module",
    "dwd_card_order_fact",
    "dwd_fact_lineage",
    "dws_card_group_cell",
    "dws_transaction_cell",
    "report_build",
    "report_build_stage",
    "report_input_qualification",
    "report_manifest",
    "report_manifest_dependency",
    "report_manifest_input",
    "report_publication_audit",
    "report_publication_pointer",
    "report_qualification_input",
    "report_snapshot",
}

P0_COLUMNS = {
    "p0_campaign": (
        ("campaign_id", "varchar(128)", "NO"),
        ("contract_version", "smallint unsigned", "NO"),
        ("manifest_sha256", "binary(32)", "NO"),
        ("timezone", "varchar(64)", "NO"),
        ("source_timestamp_semantics", "varchar(32)", "NO"),
        ("created_at_utc", "datetime(6)", "NO"),
        ("created_by", "varchar(128)", "NO"),
        ("registered_at_utc", "datetime(6)", "NO"),
    ),
    "p0_campaign_unit": (
        ("campaign_id", "varchar(128)", "NO"),
        ("ordinal", "tinyint unsigned", "NO"),
        ("source_resource_id", "varchar(255)", "NO"),
        ("source_alias", "varchar(64)", "NO"),
        ("institution_id", "varchar(128)", "NO"),
        ("institution_name", "varchar(255)", "NO"),
        ("business_date", "date", "NO"),
        ("source_limit", "bigint unsigned", "YES"),
        ("control_state", "varchar(16)", "NO"),
        ("formal_launch_consumed", "tinyint unsigned", "NO"),
        ("smartbi_unit_id", "bigint unsigned", "YES"),
        ("smartbi_attempt_id", "bigint unsigned", "YES"),
        ("smartbi_package_id", "bigint unsigned", "YES"),
        ("intent_token", "binary(32)", "YES"),
        ("cli_row_count", "bigint unsigned", "YES"),
        ("cli_total_rows", "bigint unsigned", "YES"),
        ("parsed_row_count", "bigint unsigned", "YES"),
        ("manifest_raw_row_count", "bigint unsigned", "YES"),
        ("input_version_id", "binary(32)", "YES"),
        ("created_at_utc", "datetime(6)", "NO"),
        ("updated_at_utc", "datetime(6)", "NO"),
    ),
    "p0_execution_intent": (
        ("intent_token", "binary(32)", "NO"),
        ("campaign_id", "varchar(128)", "NO"),
        ("ordinal", "tinyint unsigned", "NO"),
        ("manifest_sha256", "binary(32)", "NO"),
        ("approval_token", "binary(32)", "NO"),
        ("readiness_sha256", "binary(32)", "NO"),
        ("source_resource_id", "varchar(255)", "NO"),
        ("source_alias", "varchar(64)", "NO"),
        ("institution_id", "varchar(128)", "NO"),
        ("business_date", "date", "NO"),
        ("source_start_date", "date", "NO"),
        ("source_end_date", "date", "NO"),
        ("source_limit", "bigint unsigned", "YES"),
        ("cli_artifact_sha256", "binary(32)", "NO"),
        ("cli_version", "varchar(64)", "NO"),
        ("created_at_utc", "datetime(6)", "NO"),
    ),
    "p0_managed_node_approval": (
        ("approval_token", "binary(32)", "NO"),
        ("campaign_id", "varchar(128)", "NO"),
        ("manifest_sha256", "binary(32)", "NO"),
        ("attestation_sha256", "binary(32)", "NO"),
        ("readiness_sha256", "binary(32)", "NO"),
        ("operator_identity", "varchar(128)", "NO"),
        ("database_actor", "varchar(255)", "NO"),
        ("created_at_utc", "datetime(6)", "NO"),
    ),
    "p0_continuation_audit": (
        ("continuation_token", "binary(32)", "NO"),
        ("campaign_id", "varchar(128)", "NO"),
        ("manifest_sha256", "binary(32)", "NO"),
        ("affected_ordinal", "tinyint unsigned", "NO"),
        ("target_ordinal", "tinyint unsigned", "NO"),
        ("actor", "varchar(128)", "NO"),
        ("database_actor", "varchar(255)", "NO"),
        ("classified_cause", "varchar(32)", "NO"),
        ("evidence_sha256", "binary(32)", "NO"),
        ("scope_assessment", "varchar(16)", "NO"),
        ("renewed_readiness_sha256", "binary(32)", "NO"),
        ("approval_token", "binary(32)", "NO"),
        ("created_at_utc", "datetime(6)", "NO"),
    ),
}

P0_FOREIGN_KEYS = {
    *(
        (
            "p0_execution_intent",
            "fk_p0_intent_approval",
            position,
            column,
            "p0_managed_node_approval",
            column,
        )
        for position, column in enumerate(
            ("campaign_id", "manifest_sha256", "approval_token", "readiness_sha256"), 1
        )
    ),
    (
        "p0_continuation_audit",
        "fk_p0_continuation_approval",
        1,
        "campaign_id",
        "p0_managed_node_approval",
        "campaign_id",
    ),
    (
        "p0_continuation_audit",
        "fk_p0_continuation_approval",
        2,
        "manifest_sha256",
        "p0_managed_node_approval",
        "manifest_sha256",
    ),
    (
        "p0_continuation_audit",
        "fk_p0_continuation_approval",
        3,
        "approval_token",
        "p0_managed_node_approval",
        "approval_token",
    ),
    ("p0_campaign_unit", "fk_p0_unit_campaign", 1, "campaign_id", "p0_campaign", "campaign_id"),
    (
        "p0_campaign_unit",
        "fk_p0_unit_smartbi_unit",
        1,
        "smartbi_unit_id",
        "smartbi_extraction_unit",
        "unit_id",
    ),
    (
        "p0_campaign_unit",
        "fk_p0_unit_smartbi_attempt",
        1,
        "smartbi_unit_id",
        "smartbi_extraction_attempt",
        "unit_id",
    ),
    (
        "p0_campaign_unit",
        "fk_p0_unit_smartbi_attempt",
        2,
        "smartbi_attempt_id",
        "smartbi_extraction_attempt",
        "attempt_id",
    ),
    (
        "p0_campaign_unit",
        "fk_p0_unit_smartbi_package",
        1,
        "smartbi_unit_id",
        "smartbi_package",
        "unit_id",
    ),
    (
        "p0_campaign_unit",
        "fk_p0_unit_smartbi_package",
        2,
        "smartbi_attempt_id",
        "smartbi_package",
        "attempt_id",
    ),
    (
        "p0_campaign_unit",
        "fk_p0_unit_smartbi_package",
        3,
        "smartbi_package_id",
        "smartbi_package",
        "package_id",
    ),
    (
        "p0_campaign_unit",
        "fk_p0_unit_input_version",
        1,
        "input_version_id",
        "input_version",
        "input_version_id",
    ),
    (
        "p0_execution_intent",
        "fk_p0_intent_campaign_unit",
        1,
        "campaign_id",
        "p0_campaign_unit",
        "campaign_id",
    ),
    (
        "p0_execution_intent",
        "fk_p0_intent_campaign_unit",
        2,
        "ordinal",
        "p0_campaign_unit",
        "ordinal",
    ),
    (
        "p0_managed_node_approval",
        "fk_p0_approval_campaign",
        1,
        "campaign_id",
        "p0_campaign",
        "campaign_id",
    ),
    (
        "p0_continuation_audit",
        "fk_p0_continuation_affected_unit",
        1,
        "campaign_id",
        "p0_campaign_unit",
        "campaign_id",
    ),
    (
        "p0_continuation_audit",
        "fk_p0_continuation_affected_unit",
        2,
        "affected_ordinal",
        "p0_campaign_unit",
        "ordinal",
    ),
    (
        "p0_continuation_audit",
        "fk_p0_continuation_target_unit",
        1,
        "campaign_id",
        "p0_campaign_unit",
        "campaign_id",
    ),
    (
        "p0_continuation_audit",
        "fk_p0_continuation_target_unit",
        2,
        "target_ordinal",
        "p0_campaign_unit",
        "ordinal",
    ),
}

P0_CHECKS = {
    "ck_ck_p0_campaign_contract_version": "(contract_version = 1)",
    "ck_ck_p0_campaign_timezone": "(timezone = 'Asia/Shanghai')",
    "ck_ck_p0_campaign_timestamp_semantics": "(source_timestamp_semantics = 'timezone_unconfirmed')",
    "ck_ck_p0_unit_ordinal": "(ordinal between 1 and 14)",
    "ck_ck_p0_unit_no_limit": "(source_limit is null)",
    "ck_ck_p0_unit_control_state": "(control_state in ('registered','halted','complete'))",
    "ck_ck_p0_unit_launch_consumed": "(formal_launch_consumed in (0,1))",
    "ck_ck_p0_unit_attempt_requires_unit": "((smartbi_attempt_id is null) or (smartbi_unit_id is not null))",
    "ck_ck_p0_unit_package_requires_attempt": "((smartbi_package_id is null) or (smartbi_attempt_id is not null))",
    "ck_ck_p0_unit_input_requires_package": "((input_version_id is null) or (smartbi_package_id is not null))",
    "ck_ck_p0_unit_package_requires_intent": "((smartbi_package_id is null) or (intent_token is not null))",
    "ck_ck_p0_unit_complete_row_evidence": "(((smartbi_package_id is null) and (cli_row_count is null) "
    "and (cli_total_rows is null) and (parsed_row_count is null) "
    "and (manifest_raw_row_count is null)) or "
    "((smartbi_package_id is not null) and (cli_row_count is not null) "
    "and (cli_total_rows is not null) and (parsed_row_count is not null) "
    "and (manifest_raw_row_count is not null) and (cli_row_count = cli_total_rows) "
    "and (cli_row_count = parsed_row_count) and (cli_row_count = manifest_raw_row_count)))",
    "ck_ck_p0_unit_monotonic_launch": "(((formal_launch_consumed = 0) and (smartbi_attempt_id is null)) or "
    "((formal_launch_consumed = 1) and (smartbi_attempt_id is not null)))",
    "ck_ck_p0_unit_control_evidence": "(((control_state = 'registered') and (formal_launch_consumed = 0) "
    "and (input_version_id is null)) or ((control_state = 'halted') "
    "and (formal_launch_consumed = 1) and (input_version_id is null)) or "
    "((control_state = 'complete') and (formal_launch_consumed = 1) "
    "and (input_version_id is not null)))",
    "ck_ck_p0_intent_start_date": "(source_start_date = business_date)",
    "ck_ck_p0_intent_end_date": "(source_end_date = business_date)",
    "ck_ck_p0_intent_no_limit": "(source_limit is null)",
    "ck_ck_p0_approval_operator": "regexp_like(operator_identity,'^[A-Za-z0-9][A-Za-z0-9.@_-]{2,127}$')",
    "ck_ck_p0_continuation_later_target": "(target_ordinal > affected_ordinal)",
    "ck_ck_p0_continuation_cause": "(classified_cause in ('source_change','candidate_key_failure',"
    "'same_key_content_change','incomplete_extraction'))",
    "ck_ck_p0_continuation_scope": "(scope_assessment = 'unit_local')",
    "ck_ck_p0_continuation_actor": "regexp_like(actor,'^[A-Za-z0-9][A-Za-z0-9.@_-]{2,127}$')",
}


def _normalize_schema_sql(value: str) -> str:
    """Normalize MySQL's display syntax while retaining literals and all grouping."""
    value = value.replace("\\'", "'")
    tokens = re.findall(r"'(?:''|[^'])*'|`[^`]*`|\w+|<>|>=|<=|!=|[^\s]", value)
    return " ".join(
        token if token.startswith("'") else token.strip("`").lower()
        for token in tokens
        if token != "_utf8mb4"
    )


P0_INDEXES = {
    (
        "p0_managed_node_approval",
        "uq_uq_p0_approval_campaign_token",
        "campaign_id,manifest_sha256,approval_token",
        0,
    ),
    (
        "p0_continuation_audit",
        "ix_p0_continuation_approval",
        "campaign_id,manifest_sha256,approval_token",
        1,
    ),
    ("p0_campaign", "PRIMARY", "campaign_id", 0),
    ("p0_campaign", "uq_uq_p0_campaign_manifest", "manifest_sha256", 0),
    ("p0_campaign_unit", "PRIMARY", "campaign_id,ordinal", 0),
    (
        "p0_campaign_unit",
        "uq_uq_p0_campaign_unit_identity",
        "campaign_id,source_resource_id,institution_id,business_date",
        0,
    ),
    ("p0_campaign_unit", "ix_p0_campaign_unit_next", "campaign_id,control_state,ordinal", 1),
    (
        "p0_campaign_unit",
        "ix_p0_campaign_unit_source",
        "smartbi_unit_id,smartbi_attempt_id,smartbi_package_id",
        1,
    ),
    ("p0_campaign_unit", "ix_p0_campaign_unit_input", "input_version_id,campaign_id", 1),
    (
        "p0_campaign_unit",
        "ix_p0_campaign_unit_batch",
        "source_resource_id,institution_id,business_date,campaign_id,ordinal",
        1,
    ),
    ("p0_execution_intent", "PRIMARY", "intent_token", 0),
    (
        "p0_execution_intent",
        "ix_p0_execution_intent_approval",
        "campaign_id,manifest_sha256,approval_token,readiness_sha256",
        1,
    ),
    ("p0_execution_intent", "uq_uq_p0_execution_intent_campaign_unit", "campaign_id,ordinal", 0),
    (
        "p0_execution_intent",
        "uq_uq_p0_execution_intent_unit_token",
        "campaign_id,ordinal,intent_token",
        0,
    ),
    (
        "p0_execution_intent",
        "ix_p0_execution_intent_campaign",
        "campaign_id,ordinal,created_at_utc",
        1,
    ),
    ("p0_managed_node_approval", "PRIMARY", "approval_token", 0),
    (
        "p0_managed_node_approval",
        "uq_uq_p0_approval_readiness",
        "campaign_id,manifest_sha256,approval_token,readiness_sha256",
        0,
    ),
    (
        "p0_managed_node_approval",
        "uq_uq_p0_managed_node_approval_evidence",
        "campaign_id,attestation_sha256,readiness_sha256",
        0,
    ),
    (
        "p0_managed_node_approval",
        "ix_p0_managed_node_approval_campaign",
        "campaign_id,created_at_utc,approval_token",
        1,
    ),
    ("p0_continuation_audit", "PRIMARY", "continuation_token", 0),
    ("p0_continuation_audit", "uq_uq_p0_continuation_target", "campaign_id,target_ordinal", 0),
    (
        "p0_continuation_audit",
        "ix_p0_continuation_campaign",
        "campaign_id,affected_ordinal,target_ordinal,created_at_utc",
        1,
    ),
}


pytestmark = pytest.mark.integration


def test_upgrade_creates_exact_schema_and_downgrade_removes_it(
    mysql_admin_connection: Connection,
    alembic_upgrade_test: Callable[[str], None],
    alembic_downgrade_test: Callable[[str], None],
) -> None:
    """A missing or incomplete revision cannot leave a partial Round 1B schema."""
    alembic_upgrade_test("head")

    assert inspect(mysql_admin_connection).get_table_names() == sorted(
        EXPECTED_TABLES | {"alembic_version"}
    )

    alembic_downgrade_test("base")

    assert inspect(mysql_admin_connection).get_table_names() == []

    alembic_upgrade_test("head")

    assert inspect(mysql_admin_connection).get_table_names() == sorted(
        EXPECTED_TABLES | {"alembic_version"}
    )

    alembic_downgrade_test("base")

    assert inspect(mysql_admin_connection).get_table_names() == []


def test_migrated_tables_use_the_required_mysql_engine_charset_and_collation(
    mysql_admin_connection: Connection, migrated_schema: None
) -> None:
    """A table-option regression cannot silently change binary identifier semantics."""
    rows = mysql_admin_connection.exec_driver_sql(
        "SELECT table_name, engine, table_collation "
        "FROM information_schema.tables "
        "WHERE table_schema = DATABASE()"
    ).all()

    cardbi_rows = {
        (name, engine, collation) for name, engine, collation in rows if name in EXPECTED_TABLES
    }

    assert cardbi_rows == {(name, "InnoDB", "utf8mb4_0900_bin") for name in EXPECTED_TABLES}


def test_revision08_information_schema_is_exhaustive(
    mysql_admin_connection: Connection, migrated_schema: None
) -> None:
    _assert_revision08_schema(mysql_admin_connection)


@pytest.mark.parametrize(
    "mutation",
    [
        "ALTER TABLE p0_campaign_unit ALTER COLUMN formal_launch_consumed SET DEFAULT 1",
        "ALTER TABLE p0_campaign MODIFY timezone VARCHAR(64) "
        "CHARACTER SET latin1 COLLATE latin1_bin NOT NULL",
        "ALTER TABLE p0_campaign MODIFY registered_at_utc DATETIME(6) NOT NULL "
        "DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)",
        "ALTER TABLE p0_campaign MODIFY created_by VARCHAR(128) "
        "COLLATE utf8mb4_0900_bin NOT NULL COMMENT 'changed audit semantics'",
        "ALTER TABLE p0_campaign_unit DROP CHECK ck_ck_p0_unit_ordinal, "
        "ADD CONSTRAINT ck_ck_p0_unit_ordinal CHECK (ordinal BETWEEN 1 AND 13)",
        (
            "ALTER TABLE p0_continuation_audit DROP FOREIGN KEY fk_p0_continuation_approval",
            "ALTER TABLE p0_continuation_audit ADD CONSTRAINT fk_p0_continuation_approval "
            "FOREIGN KEY (campaign_id,manifest_sha256,approval_token) "
            "REFERENCES p0_managed_node_approval (campaign_id,manifest_sha256,approval_token) "
            "ON UPDATE CASCADE ON DELETE CASCADE",
        ),
    ],
    ids=["default", "charset_collation", "extra", "comment", "check_clause", "fk_actions"],
)
def test_revision08_schema_verifier_detects_semantic_drift(
    mysql_admin_connection: Connection, migrated_schema: None, mutation: str | tuple[str, ...]
) -> None:
    """Same-named metadata regressions must fail the actual live-schema verifier."""
    _assert_revision08_schema(mysql_admin_connection)
    for statement in (mutation,) if isinstance(mutation, str) else mutation:
        mysql_admin_connection.exec_driver_sql(statement)
    with pytest.raises(AssertionError):
        _assert_revision08_schema(mysql_admin_connection)


@pytest.mark.parametrize(
    "mutation",
    [
        *(
            f"ALTER TABLE smartbi_package MODIFY {column} BIGINT NULL"
            for column in (
                "cli_row_count",
                "cli_total_rows",
                "parsed_row_count",
                "manifest_raw_row_count",
            )
        ),
        "ALTER TABLE smartbi_package MODIFY cli_row_count BIGINT UNSIGNED NOT NULL",
        "ALTER TABLE smartbi_package ALTER COLUMN cli_total_rows SET DEFAULT 0",
        "ALTER TABLE smartbi_package MODIFY parsed_row_count BIGINT UNSIGNED NULL COMMENT 'drift'",
        "ALTER TABLE smartbi_package DROP CHECK ck_ck_smartbi_package_verified_counts, "
        "ADD CONSTRAINT ck_ck_smartbi_package_verified_counts CHECK (cli_row_count IS NULL "
        "OR cli_row_count=cli_total_rows)",
        "ALTER TABLE smartbi_package ALTER CHECK ck_ck_smartbi_package_verified_counts NOT ENFORCED",
        "ALTER TABLE p0_campaign_unit ALTER CHECK ck_ck_p0_unit_ordinal NOT ENFORCED",
        (
            "ALTER TABLE smartbi_package ADD UNIQUE KEY slice3_parent_support "
            "(unit_id,attempt_id,package_id)",
            "ALTER TABLE smartbi_package DROP INDEX uq_uq_smartbi_package_unit_attempt_target, "
            "ADD UNIQUE KEY uq_uq_smartbi_package_unit_attempt_target "
            "(attempt_id,unit_id,package_id)",
        ),
    ],
    ids=[
        "cli_signed",
        "total_signed",
        "parsed_signed",
        "manifest_signed",
        "nullable",
        "default",
        "comment",
        "count_check",
        "package_not_enforced",
        "p0_not_enforced",
        "parent_key_order",
    ],
)
def test_revision08_package_schema_verifier_detects_drift(
    mysql_admin_connection: Connection, migrated_schema: None, mutation: str | tuple[str, ...]
) -> None:
    """Owned package metadata and CHECK enforcement must reject live semantic drift."""
    _assert_revision08_schema(mysql_admin_connection)
    for statement in (mutation,) if isinstance(mutation, str) else mutation:
        mysql_admin_connection.exec_driver_sql(statement)
    with pytest.raises(AssertionError):
        _assert_revision08_schema(mysql_admin_connection)


def _assert_revision08_schema(mysql_admin_connection: Connection) -> None:
    _assert_revision08_package_schema(mysql_admin_connection)
    tables = tuple(P0_COLUMNS)
    placeholders = ",".join(["%s"] * len(tables))
    columns = mysql_admin_connection.exec_driver_sql(
        "SELECT table_name,column_name,column_type,is_nullable,column_default,"
        "character_set_name,collation_name,extra,column_comment,generation_expression "
        "FROM information_schema.columns WHERE table_schema=DATABASE() "
        f"AND table_name IN ({placeholders}) ORDER BY table_name,ordinal_position",
        tables,
    ).all()
    expected_columns = dict(P0_COLUMNS)
    revision10 = (
        mysql_admin_connection.exec_driver_sql(
            "SELECT version_num FROM alembic_version"
        ).scalar_one()
        == "20261013_10"
    )
    if revision10:
        from migrations.sql.p0_revision10 import BINDING_COLUMNS, APPROVAL_COLUMNS

        for table, additions in (
            ("p0_execution_intent", BINDING_COLUMNS),
            ("p0_managed_node_approval", APPROVAL_COLUMNS),
        ):
            expected_columns[table] += tuple(
                (name, kind, "YES") for name, kind in additions.items()
            )
    assert {
        table: tuple(
            (*row[1:4], _normalize_schema_sql(row[4]) if row[4] is not None else None, *row[5:])
            for row in columns
            if row[0] == table
        )
        for table in tables
    } == {
        table: tuple(
            (
                name,
                column_type,
                nullable,
                "0" if name == "formal_launch_consumed" else None,
                "utf8mb4" if column_type.startswith("varchar") else None,
                "utf8mb4_0900_bin" if column_type.startswith("varchar") else None,
                "",
                "",
                "",
            )
            for name, column_type, nullable in expected
        )
        for table, expected in expected_columns.items()
    }

    foreign_keys = mysql_admin_connection.exec_driver_sql(
        "SELECT k.table_name,k.constraint_name,k.ordinal_position,k.column_name,"
        "k.referenced_table_name,k.referenced_column_name,r.update_rule,r.delete_rule "
        "FROM information_schema.key_column_usage k "
        "JOIN information_schema.referential_constraints r "
        "ON r.constraint_schema=k.constraint_schema AND r.table_name=k.table_name "
        "AND r.constraint_name=k.constraint_name WHERE k.table_schema=DATABASE() "
        f"AND k.table_name IN ({placeholders}) AND k.referenced_table_name IS NOT NULL",
        tables,
    ).all()
    assert {tuple(row) for row in foreign_keys} == {
        (*row, "NO ACTION", "NO ACTION") for row in P0_FOREIGN_KEYS
    }

    checks = mysql_admin_connection.exec_driver_sql(
        "SELECT tc.constraint_name,cc.check_clause,tc.enforced "
        "FROM information_schema.table_constraints tc "
        "JOIN information_schema.check_constraints cc "
        "ON cc.constraint_schema=tc.constraint_schema "
        "AND cc.constraint_name=tc.constraint_name "
        "WHERE tc.table_schema=DATABASE() "
        f"AND tc.table_name IN ({placeholders}) AND tc.constraint_type='CHECK'",
        tables,
    ).all()
    assert {
        name: (_normalize_schema_sql(clause), enforced) for name, clause, enforced in checks
    } == {name: (_normalize_schema_sql(clause), "YES") for name, clause in P0_CHECKS.items()}

    indexes = mysql_admin_connection.exec_driver_sql(
        "SELECT table_name,index_name,GROUP_CONCAT(column_name ORDER BY seq_in_index),"
        "MIN(non_unique) FROM information_schema.statistics "
        "WHERE table_schema=DATABASE() "
        f"AND table_name IN ({placeholders}) GROUP BY table_name,index_name",
        tables,
    ).all()
    assert {tuple(row) for row in indexes} == P0_INDEXES

    _assert_p0_routines(mysql_admin_connection, revision10=revision10)


def _assert_p0_routines(mysql_admin_connection: Connection, *, revision10: bool) -> None:
    routines = mysql_admin_connection.exec_driver_sql(
        "SELECT routine_name,definer,security_type,sql_data_access "
        "FROM information_schema.routines WHERE routine_schema=DATABASE() "
        "AND (routine_name LIKE '%%p0%%' "
        "OR routine_name='record_smartbi_source_effect_resolution')"
    ).all()
    modifying = {
        "reconcile_p0_runtime_source",
        "authorize_p0_dispatch",
        "reconcile_p0_registration_evidence",
        "evaluate_p0_execution_intent",
        "recover_p0_execution_intent",
        "lock_p0_authorization_scope",
        "validate_p0_source_start",
        "record_smartbi_source_effect_resolution",
        "create_p0_execution_intent",
        "attach_p0_source_evidence",
        "attach_p0_input_evidence",
        "record_p0_managed_node_approval",
        "record_p0_continuation",
    }
    reading = {
        "validate_p0_affected_chains_read_view",
        "validate_p0_current_authorization_read_view",
        "assert_p0_downgrade_safe",
        "validate_p0_affected_chains",
        "validate_p0_current_authorization",
        "inspect_p0_continuation_decision",
        "inspect_p0_readiness",
        "inspect_p0_readiness_definition",
        "inspect_p0_campaign_status",
        "inspect_p0_campaign_report",
    }
    if revision10:
        modifying.add("rebind_p0_execution_intent")
        reading.add("inspect_p0_rebound_intent")
    assert {name for name, *_metadata in routines} == modifying | reading
    assert {(definer, security, access) for _name, definer, security, access in routines} == {
        ("cardbi_test@%", "DEFINER", "MODIFIES SQL DATA"),
        ("cardbi_test@%", "DEFINER", "READS SQL DATA"),
    }
    assert {
        name for name, *_metadata in routines if _metadata[-1] == "MODIFIES SQL DATA"
    } == modifying
    assert {name for name, *_metadata in routines if _metadata[-1] == "READS SQL DATA"} == reading
    assert (
        mysql_admin_connection.exec_driver_sql(
            "SELECT COUNT(*) FROM information_schema.parameters "
            "WHERE specific_schema=DATABASE() AND specific_name='assert_p0_downgrade_safe'"
        ).scalar_one()
        == 0
    )


def _assert_revision08_package_schema(connection: Connection) -> None:
    """Verify only revision 08's package additions; legacy columns retain their owner."""
    count_columns = (
        "cli_row_count",
        "cli_total_rows",
        "parsed_row_count",
        "manifest_raw_row_count",
    )
    columns = connection.exec_driver_sql(
        "SELECT column_name,column_type,is_nullable,column_default,character_set_name,"
        "collation_name,extra,column_comment,generation_expression "
        "FROM information_schema.columns WHERE table_schema=DATABASE() "
        "AND table_name='smartbi_package' AND column_name IN (%s,%s,%s,%s) "
        "ORDER BY ordinal_position",
        count_columns,
    ).all()
    assert [tuple(row) for row in columns] == [
        (name, "bigint unsigned", "YES", None, None, None, "", "", "") for name in count_columns
    ]
    checks = connection.exec_driver_sql(
        "SELECT tc.constraint_name,cc.check_clause,tc.enforced "
        "FROM information_schema.table_constraints tc "
        "JOIN information_schema.check_constraints cc "
        "ON cc.constraint_schema=tc.constraint_schema AND cc.constraint_name=tc.constraint_name "
        "WHERE tc.table_schema=DATABASE() AND tc.table_name='smartbi_package' "
        "AND tc.constraint_type='CHECK' "
        "AND tc.constraint_name='ck_ck_smartbi_package_verified_counts'"
    ).all()
    expected_clause = (
        "(((cli_row_count is null) and (cli_total_rows is null) and (parsed_row_count is null) "
        "and (manifest_raw_row_count is null)) or ((cli_row_count is not null) "
        "and (cli_total_rows is not null) and (parsed_row_count is not null) "
        "and (manifest_raw_row_count is not null) and (cli_row_count = cli_total_rows) "
        "and (cli_row_count = parsed_row_count) and (cli_row_count = manifest_raw_row_count)))"
    )
    assert [
        (name, _normalize_schema_sql(clause), enforced) for name, clause, enforced in checks
    ] == [("ck_ck_smartbi_package_verified_counts", _normalize_schema_sql(expected_clause), "YES")]
    parent_key = connection.exec_driver_sql(
        "SELECT seq_in_index,column_name,non_unique,sub_part,expression,is_visible,index_type "
        "FROM information_schema.statistics WHERE table_schema=DATABASE() "
        "AND table_name='smartbi_package' "
        "AND index_name='uq_uq_smartbi_package_unit_attempt_target' ORDER BY seq_in_index"
    ).all()
    assert [tuple(row) for row in parent_key] == [
        (1, "unit_id", 0, None, None, "YES", "BTREE"),
        (2, "attempt_id", 0, None, None, "YES", "BTREE"),
        (3, "package_id", 0, None, None, "YES", "BTREE"),
    ]


def test_migrated_decimal_column_has_exact_mysql_precision_and_scale(
    mysql_admin_connection: Connection, migrated_schema: None
) -> None:
    """A narrower or floating amount column cannot replace the source money contract."""
    row = mysql_admin_connection.exec_driver_sql(
        "SELECT data_type, numeric_precision, numeric_scale "
        "FROM information_schema.columns "
        "WHERE table_schema = DATABASE() "
        "AND table_name = 'ods_card_order_version' AND column_name = 'amount'"
    ).one()

    assert row == ("decimal", 65, 2)


def test_migrated_schema_preserves_case_leading_zero_chinese_and_source_time(
    mysql_admin_connection: Connection, migrated_schema: None
) -> None:
    """A collation or type change cannot normalize source identities or time evidence."""
    mysql_admin_connection.execute(
        ingestion_batch.insert(),
        [
            {
                "source_resource_id": "CaseID",
                "institution_id": "机构",
                "business_date": date(2026, 9, 22),
                "status": "running",
                "created_at_utc": datetime(2026, 9, 22, 1, 30),
                "updated_at_utc": datetime(2026, 9, 22, 1, 30),
            },
            {
                "source_resource_id": "caseid",
                "institution_id": "机构",
                "business_date": date(2026, 9, 22),
                "status": "running",
                "created_at_utc": datetime(2026, 9, 22, 1, 30),
                "updated_at_utc": datetime(2026, 9, 22, 1, 30),
            },
            {
                "source_resource_id": "000123",
                "institution_id": "机构",
                "business_date": date(2026, 9, 23),
                "status": "running",
                "created_at_utc": datetime(2026, 9, 23, 1, 30),
                "updated_at_utc": datetime(2026, 9, 23, 1, 30),
            },
        ],
    )
    batch_id = mysql_admin_connection.execute(
        select(ingestion_batch.c.batch_id).where(ingestion_batch.c.source_resource_id == "000123")
    ).scalar_one()
    mysql_admin_connection.execute(
        ods_card_order_version.insert(),
        _version_row(batch_id),
    )

    batch_rows = mysql_admin_connection.execute(
        select(ingestion_batch.c.source_resource_id).order_by(ingestion_batch.c.source_resource_id)
    ).scalars()
    row = mysql_admin_connection.execute(
        select(
            ods_card_order_version.c.transaction_time_source_text,
            ods_card_order_version.c.transaction_time_utc,
            ods_card_order_version.c.institution_name,
            ods_card_order_version.c.amount,
        )
    ).one()

    assert tuple(batch_rows) == ("000123", "CaseID", "caseid")
    assert row == (
        "2026-09-23T09:30:00.123456+08:00",
        datetime(2026, 9, 23, 1, 30, 0, 123456),
        "机构名称",
        Decimal("42.00"),
    )


def test_migrated_decimal_rejects_overflow(
    mysql_admin_connection: Connection, migrated_schema: None
) -> None:
    """A narrower amount column cannot accept a value beyond DECIMAL(65,2)'s range."""
    batch_id = _insert_batch(mysql_admin_connection, "decimal-check")

    with pytest.raises(DBAPIError):
        mysql_admin_connection.execute(
            ods_card_order_version.insert(),
            _version_row(batch_id, amount=Decimal("9" * 64 + ".00")),
        )
    mysql_admin_connection.rollback()


def test_migrated_schema_rejects_invalid_dates_under_strict_sql_mode(
    mysql_admin_connection: Connection, migrated_schema: None
) -> None:
    """A lax SQL mode cannot coerce impossible business dates into persisted batches."""
    sql_mode = mysql_admin_connection.exec_driver_sql("SELECT @@SESSION.sql_mode").scalar_one()

    assert {"STRICT_ALL_TABLES", "NO_ZERO_DATE", "NO_ZERO_IN_DATE"} <= set(sql_mode.split(","))
    with pytest.raises(DBAPIError):
        mysql_admin_connection.exec_driver_sql(
            "INSERT INTO ingestion_batch "
            "(source_resource_id, institution_id, business_date, status, created_at_utc, updated_at_utc) "
            "VALUES ('invalid-date', 'institution', '2026-02-30', 'running', "
            "'2026-02-23 00:00:00', '2026-02-23 00:00:00')"
        )
    mysql_admin_connection.rollback()


def test_ledger_downgrade_refuses_to_destroy_operational_evidence(
    mysql_admin_connection: Connection,
    alembic_upgrade_test: Callable[[str], None],
    alembic_downgrade_test: Callable[[str], None],
) -> None:
    # Exercise revision 03's own refusal, without crossing revision 08's stricter guard.
    alembic_upgrade_test("20260930_03")
    mysql_admin_connection.exec_driver_sql(
        "INSERT INTO smartbi_extraction_unit "
        "(source_resource_id,institution_id,business_date,status,fencing_token,created_at_utc,updated_at_utc) "
        "VALUES ('source','institution','2026-09-23','running',1,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))"
    )
    unit_id = mysql_admin_connection.exec_driver_sql("SELECT LAST_INSERT_ID()").scalar_one()
    mysql_admin_connection.exec_driver_sql(
        "INSERT INTO smartbi_extraction_attempt "
        "(unit_id,run_id,source_run_id,source_attempt,retry_ordinal,attempt_kind,"
        "fencing_token,status,safe_error_code,orphan_candidate_name,orphan_volume_id,"
        "orphan_object_id,orphan_kind,orphan_location,orphan_state,started_at_utc,"
        "finished_at_utc,orphan_updated_at_utc) VALUES "
        "(%s,'sbi2-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','rrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrr',"
        "2147483647,6,'cancellation',1,'failed','PUBLICATION_INDETERMINATE',"
        "'.cardbi-copy-0123456789abcdef',42,84,'retained_copy_file','managed_staging',"
        "'pending',UTC_TIMESTAMP(6),UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))",
        (unit_id,),
    )
    mysql_admin_connection.commit()

    with pytest.raises(RuntimeError, match="typed attempt evidence exists"):
        alembic_downgrade_test("20260922_01")

    assert (
        mysql_admin_connection.exec_driver_sql(
            "SELECT version_num FROM alembic_version"
        ).scalar_one()
        == "20260930_03"
    )
    columns = {
        row[0]
        for row in mysql_admin_connection.exec_driver_sql(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=DATABASE() AND table_name='smartbi_extraction_attempt'"
        )
    }
    assert {
        "source_run_id",
        "source_attempt",
        "retry_ordinal",
        "attempt_kind",
        "orphan_kind",
        "orphan_location",
    } <= columns
    row = mysql_admin_connection.exec_driver_sql(
        "SELECT source_run_id,source_attempt,retry_ordinal,attempt_kind,"
        "orphan_candidate_name,orphan_volume_id,orphan_object_id,orphan_kind,orphan_location "
        "FROM smartbi_extraction_attempt"
    ).one()
    assert row == (
        "r" * 64,
        2_147_483_647,
        6,
        "cancellation",
        ".cardbi-copy-0123456789abcdef",
        42,
        84,
        "retained_copy_file",
        "managed_staging",
    )

    mysql_admin_connection.exec_driver_sql("DELETE FROM smartbi_extraction_attempt")
    mysql_admin_connection.exec_driver_sql("DELETE FROM smartbi_extraction_unit")
    mysql_admin_connection.commit()
    alembic_downgrade_test("base")


def test_typed_evidence_revision_downgrades_safe_null_rows(
    mysql_admin_connection: Connection,
    alembic_upgrade_test: Callable[[str], None],
    alembic_downgrade_test: Callable[[str], None],
) -> None:
    alembic_upgrade_test("20260930_03")
    mysql_admin_connection.exec_driver_sql(
        "INSERT INTO smartbi_extraction_unit "
        "(source_resource_id,institution_id,business_date,status,fencing_token,created_at_utc,updated_at_utc) "
        "VALUES ('safe-source','safe-inst','2026-09-23','running',1,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))"
    )
    unit_id = mysql_admin_connection.exec_driver_sql("SELECT LAST_INSERT_ID()").scalar_one()
    mysql_admin_connection.exec_driver_sql(
        "INSERT INTO smartbi_extraction_attempt "
        "(unit_id,run_id,fencing_token,status,started_at_utc) "
        "VALUES (%s,'legacy-safe',1,'running',UTC_TIMESTAMP(6))",
        (unit_id,),
    )
    mysql_admin_connection.commit()

    alembic_downgrade_test("20260929_02")

    assert (
        mysql_admin_connection.exec_driver_sql(
            "SELECT version_num FROM alembic_version"
        ).scalar_one()
        == "20260929_02"
    )
    assert (
        mysql_admin_connection.exec_driver_sql(
            "SELECT run_id FROM smartbi_extraction_attempt"
        ).scalar_one()
        == "legacy-safe"
    )
    mysql_admin_connection.exec_driver_sql("DELETE FROM smartbi_extraction_attempt")
    mysql_admin_connection.exec_driver_sql("DELETE FROM smartbi_extraction_unit")
    mysql_admin_connection.commit()
    alembic_downgrade_test("base")


def test_typed_evidence_downgrade_retries_after_partial_ddl(
    mysql_admin_connection: Connection,
    alembic_upgrade_test: Callable[[str], None],
    alembic_downgrade_test: Callable[[str], None],
) -> None:
    alembic_upgrade_test("head")
    mysql_admin_connection.exec_driver_sql(
        "ALTER TABLE smartbi_extraction_attempt DROP COLUMN orphan_location"
    )

    alembic_downgrade_test("20260929_02")

    columns = {
        row[0]
        for row in mysql_admin_connection.exec_driver_sql(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=DATABASE() AND table_name='smartbi_extraction_attempt'"
        )
    }
    assert (
        not {
            "source_run_id",
            "source_attempt",
            "retry_ordinal",
            "attempt_kind",
            "orphan_kind",
            "orphan_location",
        }
        & columns
    )
    alembic_downgrade_test("base")


def test_checkpoint_foreign_key_binds_complete_unit_identity(
    mysql_admin_connection: Connection, migrated_schema: None
) -> None:
    mysql_admin_connection.exec_driver_sql(
        "INSERT INTO smartbi_extraction_unit "
        "(source_resource_id,institution_id,business_date,status,fencing_token,created_at_utc,updated_at_utc) "
        "VALUES ('source-a','institution','2026-09-23','running',1,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))"
    )
    unit_id = mysql_admin_connection.exec_driver_sql("SELECT LAST_INSERT_ID()").scalar_one()

    with pytest.raises(DBAPIError):
        mysql_admin_connection.exec_driver_sql(
            "INSERT INTO smartbi_extraction_checkpoint "
            "(source_resource_id,institution_id,confirmed_business_date,unit_id,updated_at_utc) "
            "VALUES ('source-b','institution','2026-09-23',%s,UTC_TIMESTAMP(6))",
            (unit_id,),
        )
    mysql_admin_connection.rollback()


def test_upgrade_from_applied_task7_head_preserves_and_hardens_legacy_evidence(
    mysql_admin_connection: Connection,
    alembic_upgrade_test: Callable[[str], None],
    alembic_downgrade_test: Callable[[str], None],
) -> None:
    alembic_upgrade_test("20260923_01")
    columns = {
        row[0]
        for row in mysql_admin_connection.exec_driver_sql(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=DATABASE() AND table_name='smartbi_extraction_attempt'"
        )
    }
    assert "orphan_identity" in columns
    assert "orphan_candidate_name" not in columns
    mysql_admin_connection.exec_driver_sql(
        "INSERT INTO smartbi_extraction_unit "
        "(source_resource_id,institution_id,business_date,status,fencing_token,created_at_utc,updated_at_utc) "
        "VALUES ('legacy-source','legacy-inst','2026-09-23','running',1,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))"
    )
    unit_id = mysql_admin_connection.exec_driver_sql("SELECT LAST_INSERT_ID()").scalar_one()
    mysql_admin_connection.exec_driver_sql(
        "INSERT INTO smartbi_extraction_attempt "
        "(unit_id,run_id,fencing_token,status,safe_error_code,orphan_identity,orphan_object_id,"
        "started_at_utc,finished_at_utc) VALUES "
        "(%s,'legacy-run',1,'failed','PACKAGE_WRITE_FAILED','legacy.partial','42:84',"
        "UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))",
        (unit_id,),
    )
    mysql_admin_connection.commit()

    alembic_upgrade_test("head")

    columns = {
        row[0]
        for row in mysql_admin_connection.exec_driver_sql(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=DATABASE() AND table_name='smartbi_extraction_attempt'"
        )
    }
    assert {
        "source_run_id",
        "source_attempt",
        "retry_ordinal",
        "attempt_kind",
        "orphan_kind",
        "orphan_location",
    } <= columns
    row = mysql_admin_connection.exec_driver_sql(
        "SELECT orphan_candidate_name,orphan_volume_id,orphan_object_id,orphan_state,"
        "source_run_id,source_attempt,retry_ordinal,attempt_kind,orphan_kind,orphan_location "
        "FROM smartbi_extraction_attempt"
    ).one()
    assert row == ("legacy.partial", 42, 84, "pending", None, None, None, None, None, None)
    assert (
        mysql_admin_connection.exec_driver_sql(
            "SELECT version_num FROM alembic_version"
        ).scalar_one()
        == "20261013_10"
    )
    mysql_admin_connection.exec_driver_sql("DELETE FROM smartbi_extraction_attempt")
    mysql_admin_connection.exec_driver_sql("DELETE FROM smartbi_extraction_unit")
    mysql_admin_connection.commit()
    alembic_downgrade_test("base")


def _insert_batch(connection: Connection, source_resource_id: str) -> int:
    result = connection.execute(
        ingestion_batch.insert().values(
            source_resource_id=source_resource_id,
            institution_id="institution",
            business_date=date(2026, 9, 23),
            status="running",
            created_at_utc=datetime(2026, 9, 23, 1, 30),
            updated_at_utc=datetime(2026, 9, 23, 1, 30),
        )
    )
    return result.inserted_primary_key[0]


def _version_row(batch_id: int, *, amount: Decimal = Decimal("42.00")) -> dict[str, object]:
    return {
        "row_version_id": b"a" * 32,
        "candidate_key_digest": b"b" * 32,
        "canonical_digest": b"c" * 32,
        "source_resource_id": "000123",
        "first_observed_batch_id": batch_id,
        "first_observed_run_id": "run-000123",
        "raw_sha256": b"d" * 32,
        "observed_at_utc": datetime(2026, 9, 23, 1, 30, 0, 123456),
        "committed_at_utc": datetime(2026, 9, 23, 1, 30, 0, 123456),
        "transaction_time_source_text": "2026-09-23T09:30:00.123456+08:00",
        "transaction_time_utc": datetime(2026, 9, 23, 1, 30, 0, 123456),
        "transaction_time_precision": "microsecond",
        "institution_id": "机构",
        "institution_name": "机构名称",
        "payment_channel_id": "channel",
        "payment_channel_name": "渠道",
        "payment_type_id": "type",
        "payment_type_name": "类型",
        "owning_channel_id": "owner",
        "owning_channel_name": "所属渠道",
        "merchant_id": "merchant",
        "merchant_name": "商户",
        "transaction_type": "消费",
        "card_type": "credit",
        "currency": "CNY",
        "amount_text": "42.00",
        "amount": amount,
        "status": "成功",
        "bin6": "000123",
        "masked_card_group": "000123******4567",
        "amount_band": "0-100",
        "three_ds_fee_text": "0.00",
        "three_ds_fee": Decimal("0.00"),
        "three_ds_fee_tag": "none",
        "payment_response_code": "00",
        "payment_response_description": "成功",
        "risk_response_code": "pass",
        "risk_response_description": "通过",
    }


def test_source_effect_revision_backfills_guards_downgrade_and_reupgrades(
    mysql_admin_connection: Connection,
    alembic_upgrade_test: Callable[[str], None],
    alembic_downgrade_test: Callable[[str], None],
) -> None:
    alembic_upgrade_test("20260930_03")
    mysql_admin_connection.exec_driver_sql(
        "INSERT INTO smartbi_extraction_unit "
        "(source_resource_id,institution_id,business_date,status,fencing_token,created_at_utc,updated_at_utc) "
        "VALUES ('source','institution','2026-09-23','running',1,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))"
    )
    unit_id = mysql_admin_connection.exec_driver_sql("SELECT LAST_INSERT_ID()").scalar_one()
    mysql_admin_connection.exec_driver_sql(
        "INSERT INTO smartbi_extraction_attempt "
        "(unit_id,run_id,fencing_token,status,started_at_utc) VALUES "
        "(%s,'running-before-upgrade',1,'running',UTC_TIMESTAMP(6)),"
        "(%s,'failed-before-upgrade',1,'failed',UTC_TIMESTAMP(6)),"
        "(%s,'extracted-before-upgrade',1,'extracted',UTC_TIMESTAMP(6))",
        (unit_id, unit_id, unit_id),
    )
    mysql_admin_connection.commit()

    # Keep the historical source-effect downgrade assertion below revision 08.
    alembic_upgrade_test("20261007_07")

    rows = mysql_admin_connection.exec_driver_sql(
        "SELECT run_id,source_effect_state FROM smartbi_extraction_attempt ORDER BY attempt_id"
    ).all()
    assert rows == [
        ("running-before-upgrade", "unknown"),
        ("failed-before-upgrade", "unknown"),
        ("extracted-before-upgrade", "unknown"),
    ]
    assert (
        _ExtractionLedgerRepository(
            mysql_admin_connection.engine, initial_checkpoint_date=date(2026, 9, 23)
        ).acquire_unit(
            UnitIdentity("source", "institution", date(2026, 9, 23)),
            "post-upgrade-worker",
            timedelta(seconds=20),
            datetime(2026, 9, 24, tzinfo=timezone.utc),
        )
        is None
    )
    indexes = {
        row[0]
        for row in mysql_admin_connection.exec_driver_sql(
            "SELECT index_name FROM information_schema.statistics "
            "WHERE table_schema=DATABASE() AND table_name='smartbi_extraction_attempt'"
        )
    }
    assert "ix_smartbi_attempt_unresolved_effect" in indexes

    with pytest.raises(RuntimeError, match="source effect evidence exists"):
        alembic_downgrade_test("20260930_03")

    mysql_admin_connection.exec_driver_sql("DELETE FROM smartbi_extraction_attempt")
    mysql_admin_connection.exec_driver_sql("DELETE FROM smartbi_extraction_unit")
    mysql_admin_connection.commit()
    alembic_downgrade_test("20260930_03")
    alembic_upgrade_test("head")
    columns = {
        row[0]
        for row in mysql_admin_connection.exec_driver_sql(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=DATABASE() AND table_name='smartbi_extraction_attempt'"
        )
    }
    assert {
        "source_effect_state",
        "source_effect_started_at_utc",
        "source_effect_stopped_at_utc",
    } <= columns
    assert "smartbi_source_effect_resolution" in {
        row[0]
        for row in mysql_admin_connection.exec_driver_sql(
            "SELECT table_name FROM information_schema.tables WHERE table_schema=DATABASE()"
        )
    }

    alembic_downgrade_test("base")


def test_resolution_audit_revision_guards_downgrade_and_reupgrades(
    mysql_admin_connection: Connection,
    alembic_upgrade_test: Callable[[str], None],
    alembic_downgrade_test: Callable[[str], None],
) -> None:
    alembic_upgrade_test("20261007_07")
    mysql_admin_connection.exec_driver_sql(
        "INSERT INTO smartbi_extraction_unit "
        "(source_resource_id,institution_id,business_date,status,fencing_token,created_at_utc,updated_at_utc) "
        "VALUES ('source','institution','2026-09-23','running',1,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))"
    )
    unit_id = mysql_admin_connection.exec_driver_sql("SELECT LAST_INSERT_ID()").scalar_one()
    mysql_admin_connection.exec_driver_sql(
        "INSERT INTO smartbi_extraction_attempt "
        "(unit_id,run_id,fencing_token,status,source_effect_state,started_at_utc) "
        "VALUES (%s,'audit-guard',1,'running','unknown',UTC_TIMESTAMP(6))",
        (unit_id,),
    )
    attempt_id = mysql_admin_connection.exec_driver_sql("SELECT LAST_INSERT_ID()").scalar_one()
    mysql_admin_connection.exec_driver_sql(
        "INSERT INTO smartbi_source_effect_resolution "
        "(attempt_id,unit_id,source_effect_generation,source_resource_id,institution_id,business_date,operator_identity,"
        "database_actor,evidence_reference,evidence_sha256,observed_at_utc,reason,created_at_utc) "
        "VALUES (%s,%s,1,'source','institution','2026-09-23','ops.user@example.internal',"
        "CURRENT_USER(),'urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614174000',"
        "%s,UTC_TIMESTAMP(6),'process_absence_verified',UTC_TIMESTAMP(6))",
        (attempt_id, unit_id, "d" * 64),
    )
    mysql_admin_connection.commit()

    with pytest.raises(RuntimeError, match="resolution audit exists"):
        alembic_downgrade_test("20261007_04")

    indexes = {
        row[0]
        for row in mysql_admin_connection.exec_driver_sql(
            "SELECT index_name FROM information_schema.statistics "
            "WHERE table_schema=DATABASE() AND table_name='smartbi_source_effect_resolution'"
        )
    }
    assert "ix_smartbi_effect_resolution_binding" in indexes
    mysql_admin_connection.exec_driver_sql("DELETE FROM smartbi_source_effect_resolution")
    mysql_admin_connection.exec_driver_sql("DELETE FROM smartbi_extraction_attempt")
    mysql_admin_connection.exec_driver_sql("DELETE FROM smartbi_extraction_unit")
    mysql_admin_connection.commit()
    alembic_downgrade_test("20261007_04")
    alembic_upgrade_test("head")
    assert (
        mysql_admin_connection.exec_driver_sql(
            "SELECT version_num FROM alembic_version"
        ).scalar_one()
        == "20261013_10"
    )
    alembic_downgrade_test("base")


@pytest.mark.parametrize("identity_only", [False, True], ids=["empty", "source_identity_only"])
def test_revision_08_upgrades_from_07_and_empty_schema_round_trips(
    mysql_admin_connection: Connection,
    alembic_upgrade_test: Callable[[str], None],
    alembic_downgrade_test: Callable[[str], None],
    identity_only: bool,
) -> None:
    alembic_upgrade_test("20261007_07")
    if identity_only:
        mysql_admin_connection.exec_driver_sql(
            "INSERT INTO smartbi_extraction_unit "
            "(source_resource_id,institution_id,business_date,status,fencing_token,created_at_utc,updated_at_utc) "
            "VALUES ('synthetic-source','synthetic-institution','2026-08-01','running',1,"
            "UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))"
        )
        mysql_admin_connection.commit()
    source_identities = mysql_admin_connection.exec_driver_sql(
        "SELECT * FROM smartbi_extraction_unit"
    ).all()
    assert (
        mysql_admin_connection.exec_driver_sql(
            "SELECT version_num FROM alembic_version"
        ).scalar_one()
        == "20261007_07"
    )

    alembic_upgrade_test("20261008_08")
    _assert_revision08_schema(mysql_admin_connection)
    from tests.integration.p0.test_readiness_sql_projection import _read_projection

    readiness_before = _read_projection(mysql_admin_connection)
    assert readiness_before["schema_exact"] == 1
    assert (
        mysql_admin_connection.exec_driver_sql("SELECT * FROM smartbi_extraction_unit").all()
        == source_identities
    )
    package_columns = {
        row[0]
        for row in mysql_admin_connection.exec_driver_sql(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=DATABASE() AND table_name='smartbi_package'"
        ).all()
    }
    assert {
        "cli_row_count",
        "cli_total_rows",
        "parsed_row_count",
        "manifest_raw_row_count",
    } <= package_columns
    assert {
        "p0_campaign",
        "p0_campaign_unit",
        "p0_execution_intent",
        "p0_managed_node_approval",
        "p0_continuation_audit",
    } <= set(inspect(mysql_admin_connection).get_table_names())

    alembic_downgrade_test("20261007_07")
    package_columns = {
        row[0]
        for row in mysql_admin_connection.exec_driver_sql(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=DATABASE() AND table_name='smartbi_package'"
        ).all()
    }
    assert (
        not {
            "cli_row_count",
            "cli_total_rows",
            "parsed_row_count",
            "manifest_raw_row_count",
        }
        & package_columns
    )
    assert not {
        "p0_campaign",
        "p0_campaign_unit",
        "p0_execution_intent",
        "p0_managed_node_approval",
        "p0_continuation_audit",
    } & set(inspect(mysql_admin_connection).get_table_names())

    alembic_upgrade_test("20261008_08")
    _assert_revision08_schema(mysql_admin_connection)
    assert _read_projection(mysql_admin_connection) == readiness_before
    assert (
        mysql_admin_connection.exec_driver_sql("SELECT * FROM smartbi_extraction_unit").all()
        == source_identities
    )
    assert (
        mysql_admin_connection.exec_driver_sql(
            "SELECT version_num FROM alembic_version"
        ).scalar_one()
        == "20261008_08"
    )
    if identity_only:
        mysql_admin_connection.exec_driver_sql("DELETE FROM smartbi_extraction_unit")
        mysql_admin_connection.commit()
    alembic_downgrade_test("base")


def test_revision_08_refuses_populated_downgrade_and_preserves_evidence(
    mysql_admin_connection: Connection,
    alembic_upgrade_test: Callable[[str], None],
    alembic_downgrade_test: Callable[[str], None],
) -> None:
    alembic_upgrade_test("20261008_08")
    mysql_admin_connection.exec_driver_sql(
        "INSERT INTO p0_campaign "
        "(campaign_id,contract_version,manifest_sha256,timezone,"
        "source_timestamp_semantics,created_at_utc,created_by,registered_at_utc) "
        "VALUES ('round3-p0-capability-validation-v1',1,UNHEX(%s),'Asia/Shanghai',"
        "'timezone_unconfirmed','2026-10-08 00:00:00.000000',"
        "'cardbi.round3.p0.contract',UTC_TIMESTAMP(6))",
        ("a" * 64,),
    )
    mysql_admin_connection.commit()

    with pytest.raises(RuntimeError, match="P0 campaign evidence exists"):
        alembic_downgrade_test("20261007_07")

    assert (
        mysql_admin_connection.exec_driver_sql("SELECT COUNT(*) FROM p0_campaign").scalar_one() == 1
    )
    assert (
        mysql_admin_connection.exec_driver_sql(
            "SELECT version_num FROM alembic_version"
        ).scalar_one()
        == "20261008_08"
    )
    mysql_admin_connection.exec_driver_sql("DELETE FROM p0_campaign")
    mysql_admin_connection.commit()
    alembic_downgrade_test("base")


@pytest.mark.parametrize(
    "evidence_kind,counts",
    [
        ("package", (9, 9, 9, 9)),
        ("package", (0, 0, 0, 0)),
        ("legacy_package", (None, None, None, None)),
        ("attempt", None),
        *(
            ("partial_package", tuple(0 if index == selected else None for index in range(4)))
            for selected in range(4)
        ),
    ],
    ids=[
        "nonzero",
        "zero",
        "legacy_all_null",
        "attempt_only",
        "cli_only",
        "total_only",
        "parsed_only",
        "manifest_only",
    ],
)
def test_revision08_source_evidence_refuses_downgrade_before_ddl(
    mysql_admin_connection: Connection,
    alembic_upgrade_test: Callable[[str], None],
    alembic_downgrade_test: Callable[[str], None],
    evidence_kind: str,
    counts: tuple[int | None, ...] | None,
) -> None:
    """A source-only downgrade must preserve even zero or legacy package evidence."""
    alembic_upgrade_test("20261007_07")
    connection = mysql_admin_connection
    connection.exec_driver_sql(
        "INSERT INTO smartbi_extraction_unit "
        "(source_resource_id,institution_id,business_date,status,fencing_token,created_at_utc,updated_at_utc) "
        "VALUES ('synthetic-source','synthetic-institution','2026-08-01','running',1,"
        "UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))"
    )
    unit = connection.exec_driver_sql("SELECT LAST_INSERT_ID()").scalar_one()
    connection.exec_driver_sql(
        "INSERT INTO smartbi_extraction_attempt "
        "(unit_id,run_id,fencing_token,status,source_effect_state,started_at_utc) "
        "VALUES (%s,'synthetic-slice3',1,'failed','stopped',UTC_TIMESTAMP(6))",
        (unit,),
    )
    attempt = connection.exec_driver_sql("SELECT LAST_INSERT_ID()").scalar_one()
    if evidence_kind != "attempt":
        connection.exec_driver_sql(
            "INSERT INTO smartbi_package "
            "(unit_id,attempt_id,relative_identity,package_sha256,verified_at_utc,confirmed_at_utc) "
            "VALUES (%s,%s,'synthetic/slice3',UNHEX(%s),UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))",
            (unit, attempt, "a" * 64),
        )
    connection.commit()
    alembic_upgrade_test("20261008_08")
    if evidence_kind == "partial_package":
        connection.exec_driver_sql(
            "ALTER TABLE smartbi_package ALTER CHECK ck_ck_smartbi_package_verified_counts "
            "NOT ENFORCED"
        )
    if counts is not None:
        connection.exec_driver_sql(
            "UPDATE smartbi_package SET cli_row_count=%s,cli_total_rows=%s,parsed_row_count=%s,"
            "manifest_raw_row_count=%s",
            counts,
        )
        connection.commit()
    assert all(
        connection.exec_driver_sql(f"SELECT COUNT(*) FROM {table}").scalar_one() == 0
        for table in P0_COLUMNS
    )
    before = _revision08_evidence_snapshot(connection)
    ddl: list[str] = []

    def capture_ddl(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: object,
    ) -> None:
        if re.match(r"\s*(ALTER|DROP|CREATE|TRUNCATE|RENAME)\b", statement, re.IGNORECASE):
            ddl.append(statement)

    event.listen(connection, "before_cursor_execute", capture_ddl)
    try:
        error = (
            "Package completeness evidence exists"
            if counts is not None and any(count is not None for count in counts)
            else "Durable source evidence exists"
        )
        with pytest.raises(RuntimeError, match=error + "; downgrade refused"):
            alembic_downgrade_test("20261007_07")
    finally:
        event.remove(connection, "before_cursor_execute", capture_ddl)
    assert ddl == []
    assert _revision08_evidence_snapshot(connection) == before
    if evidence_kind != "partial_package":
        _assert_revision08_schema(connection)
    alembic_upgrade_test("head")
    assert _revision08_evidence_snapshot(connection)[3:] == before[3:]
    # Dispose only this test's synthetic evidence before fixture teardown.
    connection.exec_driver_sql("DELETE FROM smartbi_package")
    connection.exec_driver_sql("DELETE FROM smartbi_extraction_attempt")
    connection.exec_driver_sql("DELETE FROM smartbi_extraction_unit")
    connection.commit()
    if evidence_kind == "partial_package":
        connection.exec_driver_sql(
            "ALTER TABLE smartbi_package ALTER CHECK ck_ck_smartbi_package_verified_counts ENFORCED"
        )
    _assert_revision08_schema(connection)
    alembic_downgrade_test("base")


@pytest.fixture
def revision08_test_cleanup(mysql_admin_connection: Connection) -> Generator[None]:
    """Dispose synthetic P0 objects even when a migration assertion fails."""
    yield
    connection = mysql_admin_connection
    assert connection.engine.url.database == "cardbi_test"
    connection.rollback()
    for (name,) in connection.exec_driver_sql(
        "SELECT routine_name FROM information_schema.routines "
        "WHERE routine_schema=DATABASE() AND routine_name LIKE '%%p0%%'"
    ).all():
        connection.exec_driver_sql(f"DROP PROCEDURE `{name}`")
    for table in (
        "p0_continuation_audit",
        "p0_execution_intent",
        "p0_managed_node_approval",
        "p0_campaign_unit",
        "p0_campaign",
    ):
        connection.exec_driver_sql(f"DROP TABLE IF EXISTS `{table}`")
    connection.commit()


def test_revision08_recovers_missing_source_resolution_procedure(
    mysql_admin_connection: Connection,
    alembic_upgrade_test: Callable[[str], None],
    alembic_downgrade_test: Callable[[str], None],
    revision08_test_cleanup: None,
) -> None:
    """A partial empty install may have lost the old procedure before revision 08."""
    alembic_upgrade_test("20261007_07")
    mysql_admin_connection.exec_driver_sql("DROP PROCEDURE record_smartbi_source_effect_resolution")
    alembic_upgrade_test("20261008_08")
    _assert_revision08_schema(mysql_admin_connection)
    alembic_downgrade_test("base")


def test_revision08_converged_migration_downgrades_empty_before_ddl(
    mysql_engine: Engine,
    mysql_admin_connection: Connection,
    alembic_config_for_test: Config,
    alembic_upgrade_test: Callable[[str], None],
    alembic_downgrade_test: Callable[[str], None],
    revision08_test_cleanup: None,
) -> None:
    """Audit SELECT denial must not prevent an evidence-free controlled downgrade."""
    from tests.integration.mysql.test_p0_current_authorization import _converged_test_roles

    alembic_upgrade_test("20261008_08")
    with _converged_test_roles(mysql_engine) as roles:
        with roles["migration"].connect() as connection:
            statements: list[str] = []

            def capture(*args: object) -> None:
                statements.append(str(args[2]))

            config = Config(alembic_config_for_test.config_file_name)
            config.attributes["connection"] = connection
            event.listen(connection, "before_cursor_execute", capture)
            try:
                command.downgrade(config, "20261007_07")
                connection.commit()
            finally:
                event.remove(connection, "before_cursor_execute", capture)
            call = next(
                index
                for index, sql in enumerate(statements)
                if sql.strip() == "CALL assert_p0_downgrade_safe()"
            )
            first_ddl = next(
                index
                for index, sql in enumerate(statements)
                if re.match(r"\s*(ALTER|DROP|CREATE|TRUNCATE|RENAME)\b", sql, re.IGNORECASE)
            )
            assert call < first_ddl
            assert (
                connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
                == "20261007_07"
            )
            assert (
                connection.exec_driver_sql(
                    "SELECT COUNT(*) FROM information_schema.routines "
                    "WHERE routine_schema=DATABASE() AND routine_name LIKE '%%p0%%'"
                ).scalar_one()
                == 0
            )
            assert not set(P0_COLUMNS) & set(inspect(connection).get_table_names())
    # The disposable-role helper restores procedure definitions, not schema data.
    # Remove those test-only restored definitions before rebuilding revision 08.
    for (name,) in mysql_admin_connection.exec_driver_sql(
        "SELECT routine_name FROM information_schema.routines "
        "WHERE routine_schema=DATABASE() AND routine_name LIKE '%%p0%%'"
    ).all():
        mysql_admin_connection.exec_driver_sql(f"DROP PROCEDURE `{name}`")
    alembic_upgrade_test("20261008_08")
    _assert_revision08_schema(mysql_admin_connection)
    alembic_downgrade_test("base")


@pytest.mark.parametrize(
    "evidence_kind,message",
    [
        ("p0", "P0 campaign evidence exists; downgrade refused"),
        ("package", "Package completeness evidence exists; downgrade refused"),
        ("attempt", "Durable source evidence exists; downgrade refused"),
    ],
)
def test_revision08_converged_migration_refuses_evidence_before_ddl(
    mysql_engine: Engine,
    mysql_admin_connection: Connection,
    alembic_config_for_test: Config,
    alembic_upgrade_test: Callable[[str], None],
    alembic_downgrade_test: Callable[[str], None],
    revision08_test_cleanup: None,
    evidence_kind: str,
    message: str,
) -> None:
    """The EXECUTE-only gate preserves each existing refusal and all evidence."""
    from tests.integration.mysql.test_p0_current_authorization import _converged_test_roles

    alembic_upgrade_test("20261008_08")
    admin = mysql_admin_connection
    if evidence_kind == "p0":
        admin.exec_driver_sql(
            "INSERT INTO p0_campaign "
            "(campaign_id,contract_version,manifest_sha256,timezone,source_timestamp_semantics,"
            "created_at_utc,created_by,registered_at_utc) VALUES "
            "('synthetic-downgrade',1,UNHEX(REPEAT('a',64)),'Asia/Shanghai',"
            "'timezone_unconfirmed',UTC_TIMESTAMP(6),'synthetic',UTC_TIMESTAMP(6))"
        )
    else:
        admin.exec_driver_sql(
            "INSERT INTO smartbi_extraction_unit "
            "(source_resource_id,institution_id,business_date,status,fencing_token,"
            "created_at_utc,updated_at_utc) VALUES "
            "('synthetic','synthetic','2026-08-01','running',1,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))"
        )
        unit = admin.exec_driver_sql("SELECT LAST_INSERT_ID()").scalar_one()
        admin.exec_driver_sql(
            "INSERT INTO smartbi_extraction_attempt "
            "(unit_id,run_id,fencing_token,status,source_effect_state,started_at_utc) "
            "VALUES (%s,'synthetic-downgrade',1,'failed','stopped',UTC_TIMESTAMP(6))",
            (unit,),
        )
        attempt = admin.exec_driver_sql("SELECT LAST_INSERT_ID()").scalar_one()
        if evidence_kind == "package":
            admin.exec_driver_sql(
                "INSERT INTO smartbi_package "
                "(unit_id,attempt_id,relative_identity,package_sha256,verified_at_utc,"
                "confirmed_at_utc,cli_row_count,cli_total_rows,parsed_row_count,manifest_raw_row_count) "
                "VALUES (%s,%s,'synthetic/downgrade',UNHEX(REPEAT('a',64)),"
                "UTC_TIMESTAMP(6),UTC_TIMESTAMP(6),0,0,0,0)",
                (unit, attempt),
            )
    admin.commit()
    with _converged_test_roles(mysql_engine) as roles:
        before = _revision08_evidence_snapshot(admin)
        p0_before = tuple(
            admin.exec_driver_sql(f"SELECT * FROM `{table}`").all() for table in P0_COLUMNS
        )
        admin.commit()
        with roles["migration"].connect() as connection:
            statements: list[str] = []

            def capture(*args: object) -> None:
                statements.append(str(args[2]))

            config = Config(alembic_config_for_test.config_file_name)
            config.attributes["connection"] = connection
            event.listen(connection, "before_cursor_execute", capture)
            try:
                with pytest.raises(RuntimeError) as error:
                    command.downgrade(config, "20261007_07")
                assert str(error.value) == message
            finally:
                event.remove(connection, "before_cursor_execute", capture)
                connection.rollback()
            assert "CALL assert_p0_downgrade_safe()" in statements
            assert not any(
                re.match(r"\s*(ALTER|DROP|CREATE|TRUNCATE|RENAME)\b", sql, re.IGNORECASE)
                for sql in statements
            )
        assert _revision08_evidence_snapshot(admin) == before
        assert (
            tuple(admin.exec_driver_sql(f"SELECT * FROM `{table}`").all() for table in P0_COLUMNS)
            == p0_before
        )
        admin.commit()
    admin.exec_driver_sql("DELETE FROM p0_campaign")
    admin.exec_driver_sql("DELETE FROM smartbi_package")
    admin.exec_driver_sql("DELETE FROM smartbi_extraction_attempt")
    admin.exec_driver_sql("DELETE FROM smartbi_extraction_unit")
    admin.commit()
    alembic_downgrade_test("base")


def _revision08_evidence_snapshot(connection: Connection) -> tuple[object, ...]:
    """Capture definitions and source identities/counts across a refused downgrade."""
    return (
        connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(),
        tuple(
            tuple(connection.exec_driver_sql(f"SHOW CREATE TABLE `{table}`").one())
            for table in sorted(
                EXPECTED_TABLES - REVISION_09_TABLES - {"p0_routine_install_journal"}
            )
        ),
        tuple(
            tuple(connection.exec_driver_sql(f"SHOW CREATE PROCEDURE `{name}`").one())
            for (name,) in connection.exec_driver_sql(
                "SELECT routine_name FROM information_schema.routines "
                "WHERE routine_schema=DATABASE() ORDER BY routine_name"
            ).all()
        ),
        tuple(connection.exec_driver_sql("SELECT * FROM smartbi_extraction_unit").all()),
        tuple(connection.exec_driver_sql("SELECT * FROM smartbi_extraction_attempt").all()),
        tuple(connection.exec_driver_sql("SELECT * FROM smartbi_package").all()),
    )


def test_revision10_populated09_preserves_null_history_and_blocks_new_launch(
    mysql_admin_connection,
    alembic_upgrade_test,
    alembic_downgrade_test,
) -> None:
    from cardbi.p0.contract import build_round3_manifest
    from cardbi.p0.repository import P0CampaignRepository
    from tests.integration.mysql.test_p0_campaign import _delete_p0_evidence
    from migrations.sql.p0_revision10 import BINDING_COLUMNS

    alembic_upgrade_test("20261009_09")
    connection = mysql_admin_connection
    repository = P0CampaignRepository(connection.engine)
    manifest = build_round3_manifest()
    repository.register(manifest)
    now = connection.exec_driver_sql("SELECT UTC_TIMESTAMP(6)").scalar_one()
    connection.exec_driver_sql(
        "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,%s,%s)",
        (
            "6" * 64,
            manifest.campaign_id,
            manifest.manifest_sha256,
            "7" * 64,
            "8" * 64,
            "synthetic-operator",
            now,
        ),
    ).close()
    connection.exec_driver_sql(
        "CALL create_p0_execution_intent(%s,%s,1,%s,%s,%s,%s)",
        (
            "9" * 64,
            manifest.campaign_id,
            manifest.manifest_sha256,
            "c" * 64,
            "future+historical",
            now,
        ),
    ).close()
    before = connection.exec_driver_sql(
        "SELECT intent_token,cli_version,created_at_utc FROM p0_execution_intent"
    ).one()
    connection.commit()
    alembic_upgrade_test("head")
    assert (
        connection.exec_driver_sql(
            "SELECT intent_token,cli_version,created_at_utc FROM p0_execution_intent"
        ).one()
        == before
    )
    row = connection.exec_driver_sql(
        "SELECT " + ",".join(BINDING_COLUMNS) + " FROM p0_execution_intent"
    ).one()
    assert all(value is None for value in row)
    assert repository.inspect_intent("9" * 64).managed_binding is None
    assert (
        connection.exec_driver_sql(
            "CALL validate_p0_source_start(%s,1,%s)", (manifest.campaign_id, "9" * 64)
        ).scalar_one()
        == 0
    )
    connection.commit()
    # Historical NULL evidence permits controlled downgrade and restore.
    alembic_downgrade_test("20261009_09")
    alembic_upgrade_test("head")
    assert repository.inspect_intent("9" * 64).managed_binding is None
    _delete_p0_evidence(connection)
    connection.commit()
    alembic_downgrade_test("base")


def test_revision10_downgrade_refuses_evidence_before_any_ddl(
    mysql_admin_connection,
    alembic_upgrade_test,
    alembic_downgrade_test,
) -> None:
    from cardbi.p0.contract import build_round3_manifest
    from cardbi.p0.repository import P0CampaignRepository
    from tests.integration.mysql.test_p0_campaign import _create_intent, _delete_p0_evidence

    alembic_upgrade_test("head")
    connection = mysql_admin_connection
    repository = P0CampaignRepository(connection.engine)
    manifest = build_round3_manifest()
    repository.register(manifest)
    intent = _create_intent(repository, manifest)
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(connection.engine, "before_cursor_execute", capture)
    try:
        with pytest.raises(RuntimeError, match="capability evidence exists"):
            alembic_downgrade_test("20261009_09")
    finally:
        event.remove(connection.engine, "before_cursor_execute", capture)
    assert not any(
        re.match(r"\s*(ALTER|DROP|CREATE|TRUNCATE|RENAME)\b", sql, re.I) for sql in statements
    )
    assert repository.inspect_intent(intent.intent_token) == intent
    _delete_p0_evidence(connection)
    connection.commit()
    alembic_downgrade_test("base")


def test_revision10_restart_after_empty_journal_creation_rechecks_authored_source(
    mysql_admin_connection, alembic_upgrade_test
):
    """Crash after durable CREATE, then snapshot only: no GRANT or routine DDL."""
    from migrations.sql.p0_revision10 import render_routines
    from migrations.sql.p0_routine_install import MySqlRoutineJournal

    connection = mysql_admin_connection
    alembic_upgrade_test("20261009_09")

    def catalog():
        return connection.exec_driver_sql(
            "SELECT ROUTINE_NAME,ROUTINE_DEFINITION,DEFINER,SECURITY_TYPE,SQL_DATA_ACCESS "
            "FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA=DATABASE() "
            "ORDER BY ROUTINE_NAME"
        ).all()

    before = catalog()
    connection.commit()
    observed = []

    def interrupt(conn, cursor, statement, parameters, context, executemany):
        observed.append(statement)
        if statement.startswith("CREATE TABLE IF NOT EXISTS p0_routine_install_journal"):
            raise RuntimeError("synthetic interruption after journal CREATE")

    event.listen(connection, "after_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="after journal CREATE"):
            alembic_upgrade_test("head")
    finally:
        event.remove(connection, "after_cursor_execute", interrupt)
        connection.rollback()
    assert (
        connection.exec_driver_sql("SELECT COUNT(*) FROM p0_routine_install_journal").scalar_one()
        == 0
    )
    assert (
        connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
        == "20261009_09"
    )
    assert catalog() == before
    assert not any(sql.strip().upper().startswith(("DROP PROCEDURE", "GRANT")) for sql in observed)
    connection.commit()
    old, new = render_routines(legacy=True), render_routines()
    authored = {name: [old[name], sql] if name in old else [sql] for name, sql in new.items()}

    def forbid_routine_mutation(conn, cursor, statement, parameters, context, executemany):
        assert not statement.strip().upper().startswith(("DROP PROCEDURE", "GRANT"))

    event.listen(connection, "before_cursor_execute", forbid_routine_mutation)
    try:
        MySqlRoutineJournal(connection, authored).snapshot(new, "upgrade")
    finally:
        event.remove(connection, "before_cursor_execute", forbid_routine_mutation)
    assert (
        connection.exec_driver_sql("SELECT status FROM p0_routine_install_journal").scalar_one()
        == "pending"
    )
    assert catalog() == before
    # The existing clean_schema fixture removes this deliberately interrupted
    # test schema. Do not attempt grant restoration or expand test privileges.


def test_revision10_resumes_partial_additive_ddl(
    mysql_admin_connection,
    alembic_upgrade_test,
    alembic_downgrade_test,
) -> None:
    alembic_upgrade_test("20261009_09")
    mysql_admin_connection.exec_driver_sql(
        "ALTER TABLE p0_execution_intent ADD COLUMN attestation_version TINYINT UNSIGNED NULL"
    )
    mysql_admin_connection.commit()
    alembic_upgrade_test("head")
    assert {
        column["name"]
        for column in inspect(mysql_admin_connection).get_columns("p0_execution_intent")
    } >= {
        "attestation_version",
        "capability_profile_sha256",
        "profile_root_acl_sha256",
    }
    alembic_downgrade_test("base")


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
@pytest.mark.parametrize("boundary", ["DROP PROCEDURE", "CREATE", "GRANT"])
def test_revision10_routine_phase_restart_preserves_grant_options(
    mysql_admin_connection, alembic_upgrade_test, alembic_downgrade_test, direction, boundary
):
    from tests.integration.mysql.test_p0_current_authorization import _test_admin_sql

    connection = mysql_admin_connection
    alembic_upgrade_test("20261009_09")
    if direction == "downgrade":
        alembic_upgrade_test("head")
    account = "cardbi_task8_grant_recovery"
    _test_admin_sql(
        f"CREATE USER '{account}'@'%' ACCOUNT LOCK;"
        f"GRANT EXECUTE, ALTER ROUTINE ON PROCEDURE cardbi_test.validate_p0_source_start "
        f"TO '{account}'@'%' WITH GRANT OPTION;"
    )
    original = connection.exec_driver_sql(
        "SELECT CAST(Proc_priv AS CHAR) FROM mysql.procs_priv WHERE Db=DATABASE() "
        "AND User=%s AND Routine_name='validate_p0_source_start'",
        (account,),
    ).scalar_one()
    connection.commit()
    fired = False

    def interrupt(conn, cursor, statement, parameters, context, executemany):
        nonlocal fired
        normalized = statement.strip().upper()
        if (
            not fired
            and normalized.startswith(boundary)
            and ("PROCEDURE" in normalized and "P0" in normalized)
        ):
            fired = True
            raise RuntimeError("synthetic routine-phase interruption")

    try:
        event.listen(connection, "after_cursor_execute", interrupt)
        try:
            with pytest.raises(RuntimeError, match="routine-phase interruption"):
                if direction == "upgrade":
                    alembic_upgrade_test("head")
                else:
                    alembic_downgrade_test("20261009_09")
        finally:
            event.remove(connection, "after_cursor_execute", interrupt)
            connection.rollback()
        assert fired
        assert (
            connection.exec_driver_sql("SELECT status FROM p0_routine_install_journal").scalar_one()
            == "pending"
        )
        connection.commit()
        if direction == "upgrade":
            alembic_upgrade_test("head")
        else:
            alembic_downgrade_test("20261009_09")
        assert (
            connection.exec_driver_sql(
                "SELECT CAST(Proc_priv AS CHAR) FROM mysql.procs_priv WHERE Db=DATABASE() "
                "AND User=%s AND Routine_name='validate_p0_source_start'",
                (account,),
            ).scalar_one()
            == original
        )
        connection.commit()
    finally:
        _test_admin_sql(f"DROP USER IF EXISTS '{account}'@'%';")
    alembic_downgrade_test("base")
