"""Least-privilege integration tests against the healthy CardBI MySQL instance."""

import pytest
from sqlalchemy import Connection, Engine
from sqlalchemy.exc import DBAPIError

from cardbi.config.database import DatabaseRole
from cardbi.persistence.schema import metadata
from tests.integration.mysql.conftest import mysql_test_url


pytestmark = pytest.mark.integration


_IMMUTABLE_INPUT_TABLES = (
    "ods_card_order_version",
    "ods_card_order_conflict_version",
    "input_version",
    "input_version_member",
)


def _table_privileges(grants: tuple[str, ...], table: str) -> set[str]:
    target = f" ON `cardbi_dev`.`{table}` TO "
    matching = [grant for grant in grants if target in grant]
    assert len(matching) == 1
    prefix = matching[0].split(" ON ", maxsplit=1)[0]
    return set(prefix.removeprefix("GRANT ").split(", "))


def test_converged_readiness_operator_has_execute_without_business_or_version_select(
    mysql_engine: Engine,
    migrated_schema: None,
) -> None:
    from tests.integration.mysql.test_p0_current_authorization import (
        _converged_test_roles,
        _test_admin_sql,
    )
    from tests.integration.p0.test_readiness_sql_projection import _read_projection10

    with _converged_test_roles(mysql_engine) as roles:
        with roles["operator"].connect() as connection:
            rendered = "\n".join(connection.exec_driver_sql("SHOW GRANTS").scalars())
            assert "EXECUTE ON PROCEDURE `cardbi_test`.`inspect_p0_readiness`" in rendered
            assert (
                "EXECUTE ON PROCEDURE `cardbi_test`.`inspect_p0_readiness_definition`" in rendered
            )
            definition = connection.exec_driver_sql("CALL inspect_p0_readiness_definition()")
            try:
                row = definition.mappings().one()
                from cardbi.p0.readiness_inventory import READINESS_BODY_SHA256

                assert row["readiness_body_sha256"] == READINESS_BODY_SHA256
                assert row["definition_metadata_exact"] == 1
            finally:
                definition.close()
            for table in (
                "alembic_version",
                "p0_campaign",
                "p0_campaign_unit",
                "p0_managed_node_approval",
                "p0_execution_intent",
                "smartbi_extraction_unit",
                "smartbi_extraction_attempt",
                "smartbi_package",
                "input_version",
                "ingestion_batch",
            ):
                with pytest.raises(DBAPIError) as error:
                    connection.exec_driver_sql(f"SELECT * FROM `{table}` LIMIT 1")
                assert error.value.orig.args[0] == 1142
                connection.rollback()
            projection = _read_projection10(connection)
            assert projection["schema_revision"] == "20261013_10"
            assert projection["schema_exact"] == 1
        grants = _test_admin_sql("SHOW GRANTS FOR 'cardbi_s1_definer'@'%';")
        assert "GRANT SELECT ON `cardbi_test`.`alembic_version`" in grants
        assert " ON `cardbi_test`.*" not in grants
        assert not any(
            "alembic_version" in line
            and any(action in line for action in ("INSERT", "UPDATE", "DELETE"))
            for line in grants.splitlines()
        )


def test_provisioning_checks_existing_schema_before_any_revoke() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    preflight = (root / "docker/mysql/post-migration/00-cardbi-schema-preflight.sh").read_text(
        encoding="utf-8"
    )
    provision = (root / "docker/mysql/provision-cardbi.ps1").read_text(encoding="utf-8")
    grants = (root / "docker/mysql/post-migration/02-cardbi-runtime-grants.sh").read_text(
        encoding="utf-8"
    )
    assert provision.index("00-cardbi-schema-preflight.sh existing") < provision.index(
        "01-cardbi-init.sh"
    )
    assert grants.index("00-cardbi-schema-preflight.sh final") < grants.index(
        "REVOKE ALL PRIVILEGES"
    )
    assert "ix_p0_campaign_unit_batch" in preflight
    assert "validate_p0_current_authorization" in preflight
    assert "validate_p0_source_start" in preflight
    assert "20261008_08|20261009_09|20261013_10) ;;" in preflight
    assert "[ \"$MODE\" = 'final' ] && [ \"$installed_revision\" != '20261013_10' ]" in preflight
    assert "final cardbi schema preflight failed" in preflight


def test_converged_source_start_exposes_only_the_narrow_runtime_gate(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    from cardbi.p0.contract import build_round3_manifest
    from cardbi.p0.repository import P0CampaignRepository
    from tests.integration.mysql.test_p0_current_authorization import _converged_test_roles

    manifest = build_round3_manifest()
    P0CampaignRepository(mysql_engine).register(manifest)
    try:
        with _converged_test_roles(mysql_engine) as roles:
            for role, engine in roles.items():
                with engine.connect() as connection:
                    for statement in (
                        "CALL lock_p0_authorization_scope('x')",
                        "CALL validate_p0_current_authorization('x',REPEAT('a',64),1,UTC_TIMESTAMP(6),@safe)",
                    ):
                        with pytest.raises(DBAPIError) as error:
                            connection.exec_driver_sql(statement)
                        assert error.value.orig.args[0] == 1370
                        connection.rollback()
                    statement = "CALL validate_p0_source_start(%s,1,%s)"
                    parameters = (manifest.campaign_id, "f" * 64)
                    if role == "collector":
                        # A permitted caller still cannot self-authorize a token.
                        assert connection.exec_driver_sql(statement, parameters).scalar_one() == 0
                    else:
                        with pytest.raises(DBAPIError) as error:
                            connection.exec_driver_sql(statement, parameters)
                        assert error.value.orig.args[0] == 1370
                    connection.rollback()
    finally:
        from tests.integration.mysql.test_p0_campaign import _delete_p0_evidence

        with mysql_engine.begin() as connection:
            _delete_p0_evidence(connection)


def test_converged_downgrade_gate_has_only_migration_execute(
    mysql_engine: Engine,
    migrated_schema: None,
) -> None:
    """Convergence cannot expose audit SELECT or the maintenance gate to runtime roles."""
    from tests.integration.mysql.test_p0_current_authorization import (
        _converged_test_roles,
        _test_admin_sql,
    )

    with _converged_test_roles(mysql_engine) as roles:
        assert (
            _test_admin_sql(
                "SELECT account_locked FROM mysql.user WHERE User='cardbi_s1_definer' AND Host='%';"
            ).splitlines()[-1]
            == "Y"
        )
        with roles["migration"].connect() as connection:
            grants = "\n".join(connection.exec_driver_sql("SHOW GRANTS").scalars())
            assert "EXECUTE ON PROCEDURE `cardbi_test`.`assert_p0_downgrade_safe`" in grants
            assert "p0_managed_node_approval" not in grants
            assert "p0_continuation_audit" not in grants
            assert "SET_ANY_DEFINER" not in grants
            assert "GRANT OPTION" not in grants
            for table in ("p0_managed_node_approval", "p0_continuation_audit"):
                with pytest.raises(DBAPIError) as error:
                    connection.exec_driver_sql(f"SELECT * FROM `{table}` LIMIT 1")
                assert error.value.orig.args[0] == 1142
                connection.rollback()
            connection.exec_driver_sql("CALL assert_p0_downgrade_safe()")
            connection.commit()
        for role in ("collector", "ingestion", "operator"):
            with roles[role].connect() as connection:
                with pytest.raises(DBAPIError) as error:
                    connection.exec_driver_sql("CALL assert_p0_downgrade_safe()")
                assert error.value.orig.args[0] == 1370
                connection.rollback()


def test_test_helper_refuses_a_non_test_database_role() -> None:
    """A helper regression cannot aim a destructive migration test at cardbi_dev."""
    with pytest.raises(RuntimeError, match="exact isolated test endpoint"):
        mysql_test_url(DatabaseRole.INGESTION)


def test_test_account_identity_is_exact(mysql_admin_connection: Connection) -> None:
    """Test DDL must use the isolated account without a global definer escape."""
    assert (
        mysql_admin_connection.exec_driver_sql("SELECT CURRENT_USER()").scalar_one()
        == "cardbi_test@%"
    )
    grants = tuple(mysql_admin_connection.exec_driver_sql("SHOW GRANTS").scalars())
    assert all(" ON *.* " not in grant or "USAGE ON *.*" in grant for grant in grants)
    assert all("`cardbi_dev`" not in grant and "GRANT OPTION" not in grant for grant in grants)


def test_ingestion_account_cannot_create_or_drop_tables(ingestion_connection: Connection) -> None:
    """An ingestion grant change cannot allow schema DDL on the development database."""
    with pytest.raises(DBAPIError) as create_error:
        ingestion_connection.exec_driver_sql("CREATE TABLE forbidden_ddl (id BIGINT PRIMARY KEY)")
    assert create_error.value.orig.args[0] == 1142
    ingestion_connection.rollback()

    with pytest.raises(DBAPIError) as drop_error:
        ingestion_connection.exec_driver_sql("DROP TABLE forbidden_ddl")
    assert drop_error.value.orig.args[0] == 1142
    ingestion_connection.rollback()


def test_migration_account_is_limited_to_campaign_registration(
    migration_connection: Connection,
) -> None:
    grants = tuple(migration_connection.exec_driver_sql("SHOW GRANTS").scalars())
    rendered = "\n".join(grants)
    for table in (
        "ingestion_batch",
        "ingestion_attempt",
        "input_version",
        "p0_campaign",
        "p0_campaign_unit",
    ):
        assert f"`cardbi_dev`.`{table}`" in rendered
    assert any("INSERT" in grant and "`cardbi_dev`.`p0_campaign`" in grant for grant in grants)
    assert any("INSERT" in grant and "`cardbi_dev`.`p0_campaign_unit`" in grant for grant in grants)
    assert not any("UPDATE" in grant and "p0_campaign_unit" in grant for grant in grants)
    assert not any("p0_managed_node_approval" in grant for grant in grants)
    assert not any("p0_continuation_audit" in grant for grant in grants)
    for statement, expected_code in (
        ("SELECT * FROM ods_card_order_current LIMIT 1", 1142),
        ("DELETE FROM ingestion_batch WHERE 1 = 0", 1142),
        ("INSERT INTO p0_execution_intent SELECT * FROM p0_execution_intent WHERE 1=0", 1142),
        (
            "UPDATE p0_campaign_unit SET source_resource_id=source_resource_id WHERE 1=0",
            1142,
        ),
        ("UPDATE p0_campaign_unit SET control_state=control_state WHERE 1=0", 1142),
        (
            "INSERT INTO p0_managed_node_approval SELECT * FROM p0_managed_node_approval WHERE 1=0",
            1142,
        ),
        ("DELETE FROM p0_continuation_audit WHERE 1=0", 1142),
    ):
        with pytest.raises(DBAPIError) as error:
            migration_connection.exec_driver_sql(statement)
        assert error.value.orig.args[0] == expected_code
        migration_connection.rollback()


def test_ingestion_account_cannot_delete_immutable_smartbi_packages(
    ingestion_connection: Connection,
) -> None:
    with pytest.raises(DBAPIError) as error:
        ingestion_connection.exec_driver_sql("DELETE FROM smartbi_package WHERE 1 = 0")
    assert error.value.orig.args[0] == 1142
    ingestion_connection.rollback()


def test_ingestion_immutable_input_evidence_is_append_only(
    ingestion_connection: Connection,
) -> None:
    """The runtime may append/read evidence but cannot rewrite historical facts."""
    grants = tuple(ingestion_connection.exec_driver_sql("SHOW GRANTS").scalars())
    for table in _IMMUTABLE_INPUT_TABLES:
        identity_column = next(iter(metadata.tables[table].c)).name
        assert _table_privileges(grants, table) == {"SELECT", "INSERT"}
        ingestion_connection.exec_driver_sql(f"SELECT * FROM `{table}` LIMIT 0")
        ingestion_connection.exec_driver_sql(
            f"INSERT INTO `{table}` SELECT * FROM `{table}` WHERE 1=0"
        )
        ingestion_connection.rollback()
        for statement in (
            f"UPDATE `{table}` SET `{identity_column}`=`{identity_column}` WHERE 1=0",
            f"DELETE FROM `{table}` WHERE 1=0",
        ):
            with pytest.raises(DBAPIError) as error:
                ingestion_connection.exec_driver_sql(statement)
            assert error.value.orig.args[0] in {1142, 1143}
            ingestion_connection.rollback()


def test_ingestion_mutable_commit_state_keeps_existing_dml_privileges(
    ingestion_connection: Connection,
) -> None:
    """Append-only evidence grants cannot break mutable commit/checkpoint updates."""
    grants = tuple(ingestion_connection.exec_driver_sql("SHOW GRANTS").scalars())
    for table in (
        "ingestion_batch",
        "ingestion_attempt",
        "ods_card_order_current",
        "ingestion_row_finding",
        "ingestion_checkpoint",
    ):
        assert _table_privileges(grants, table) == {
            "SELECT",
            "INSERT",
            "UPDATE",
            "DELETE",
        }


def test_runtime_accounts_have_no_global_privileges(
    ingestion_connection: Connection,
    migration_connection: Connection,
    collector_connection: Connection,
    operator_connection: Connection,
) -> None:
    for connection in (
        ingestion_connection,
        migration_connection,
        collector_connection,
        operator_connection,
    ):
        grants = tuple(connection.exec_driver_sql("SHOW GRANTS").scalars())
        assert all(" ON *.* " not in grant or "USAGE ON *.*" in grant for grant in grants)


def test_collector_has_only_exact_smartbi_runtime_grants(
    collector_connection: Connection,
) -> None:
    grants = tuple(collector_connection.exec_driver_sql("SHOW GRANTS").scalars())
    rendered = "\n".join(grants)
    for table in (
        "smartbi_extraction_unit",
        "smartbi_extraction_attempt",
        "smartbi_package",
        "smartbi_extraction_checkpoint",
        "smartbi_source_effect_resolution",
        "p0_campaign",
        "p0_campaign_unit",
        "p0_execution_intent",
    ):
        assert f"`cardbi_dev`.`{table}`" in rendered
    assert "GRANT OPTION" not in rendered
    assert " ON `cardbi_dev`.*" not in rendered
    assert "INSERT ON `cardbi_dev`.`p0_execution_intent`" not in rendered
    assert not any("UPDATE" in grant and "p0_campaign_unit" in grant for grant in grants)
    for procedure in (
        "create_p0_execution_intent",
        "attach_p0_source_evidence",
    ):
        assert procedure in rendered


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT * FROM ods_card_order_current LIMIT 1",
        "UPDATE input_version SET status=status WHERE 1=0",
        "CREATE TABLE collector_forbidden_ddl (id BIGINT PRIMARY KEY)",
        "SELECT * FROM cardbi_test.alembic_version LIMIT 1",
        "GRANT SELECT ON cardbi_dev.smartbi_package TO 'cardbi_collector'@'%%'",
        "DELETE FROM cardbi_dev.p0_execution_intent WHERE 1=0",
        "INSERT INTO cardbi_dev.p0_execution_intent SELECT * FROM cardbi_dev.p0_execution_intent WHERE 1=0",
        "UPDATE cardbi_dev.p0_campaign_unit SET control_state=control_state WHERE 1=0",
        "UPDATE cardbi_dev.p0_campaign_unit SET input_version_id=input_version_id WHERE 1=0",
        "SELECT * FROM mysql.user LIMIT 1",
        "UPDATE cardbi_dev.alembic_version SET version_num=version_num",
    ],
)
def test_collector_cannot_cross_raw_boundary_or_escalate_grants(
    collector_connection: Connection, statement: str
) -> None:
    with pytest.raises(DBAPIError) as error:
        collector_connection.exec_driver_sql(statement)
    assert error.value.orig.args[0] in {1044, 1142, 1143, 1227}
    collector_connection.rollback()


def test_collector_cannot_mutate_operator_resolution_audit(
    collector_connection: Connection,
) -> None:
    for statement in (
        "CALL record_smartbi_source_effect_resolution "
        "(1,1,1,'x','x','2026-09-23','ops.user','x',REPEAT('a',64),"
        "UTC_TIMESTAMP(6),'process_absence_verified',UTC_TIMESTAMP(6))",
        "INSERT INTO smartbi_source_effect_resolution "
        "(attempt_id,unit_id,source_resource_id,institution_id,business_date,operator_identity,"
        "database_actor,evidence_reference,evidence_sha256,observed_at_utc,reason,created_at_utc) "
        "VALUES (1,1,'x','x','2026-09-23','x',CURRENT_USER(),'x',REPEAT('a',64),"
        "UTC_TIMESTAMP(6),'process_absence_verified',UTC_TIMESTAMP(6))",
        "UPDATE smartbi_source_effect_resolution SET evidence_sha256=evidence_sha256",
        "DELETE FROM smartbi_source_effect_resolution WHERE 1=0",
        "UPDATE smartbi_extraction_attempt "
        "SET source_effect_resolution='process_absence_verified' WHERE 1=0",
    ):
        with pytest.raises(DBAPIError) as error:
            collector_connection.exec_driver_sql(statement)
        assert error.value.orig.args[0] in {1142, 1143, 1370}
        collector_connection.rollback()


def test_operator_has_only_append_and_inspect_audit_privileges(
    operator_connection: Connection,
) -> None:
    rendered = "\n".join(operator_connection.exec_driver_sql("SHOW GRANTS").scalars())
    assert "EXECUTE ON PROCEDURE" in rendered
    assert "INSERT" not in rendered
    assert "`cardbi_dev`.`smartbi_source_effect_resolution`" in rendered
    assert "GRANT OPTION" not in rendered
    assert " ON `cardbi_dev`.*" not in rendered
    for procedure in (
        "record_p0_managed_node_approval",
        "record_p0_continuation",
        "inspect_p0_continuation_decision",
        "inspect_p0_readiness",
        "inspect_p0_readiness_definition",
        "inspect_p0_campaign_status",
        "inspect_p0_campaign_report",
    ):
        assert procedure in rendered
    for statement in (
        "INSERT INTO smartbi_source_effect_resolution SELECT * FROM smartbi_source_effect_resolution WHERE 1=0",
        "SELECT * FROM smartbi_extraction_attempt LIMIT 1",
        "SELECT * FROM ods_card_order_current LIMIT 1",
        "UPDATE smartbi_source_effect_resolution SET evidence_sha256=evidence_sha256",
        "DELETE FROM smartbi_source_effect_resolution WHERE 1=0",
        "CREATE TABLE forbidden_operator_ddl (id BIGINT PRIMARY KEY)",
        "GRANT SELECT ON cardbi_dev.smartbi_package TO 'cardbi_operator'@'%%'",
        "INSERT INTO p0_managed_node_approval SELECT * FROM p0_managed_node_approval WHERE 1=0",
        "UPDATE p0_continuation_audit SET actor=actor WHERE 1=0",
        "DELETE FROM p0_continuation_audit WHERE 1=0",
        "SELECT * FROM p0_campaign_unit LIMIT 1",
        "SELECT * FROM p0_continuation_audit LIMIT 1",
        "SELECT * FROM p0_managed_node_approval LIMIT 1",
        "SELECT * FROM cardbi_test.alembic_version LIMIT 1",
        "UPDATE alembic_version SET version_num=version_num",
    ):
        with pytest.raises(DBAPIError) as error:
            operator_connection.exec_driver_sql(statement)
        assert error.value.orig.args[0] in {1044, 1142, 1143, 1227}
        operator_connection.rollback()


def test_ingestion_can_attach_only_input_evidence(ingestion_connection: Connection) -> None:
    grants = tuple(ingestion_connection.exec_driver_sql("SHOW GRANTS").scalars())
    rendered = "\n".join(grants)
    assert "`cardbi_dev`.`p0_campaign`" in rendered
    assert "`cardbi_dev`.`p0_campaign_unit`" in rendered
    assert not any("UPDATE" in grant and "p0_campaign_unit" in grant for grant in grants)
    assert "attach_p0_input_evidence" in rendered
    assert "INSERT ON `cardbi_dev`.`p0_execution_intent`" not in rendered

    for statement in (
        "DELETE FROM p0_campaign_unit WHERE 1=0",
        "UPDATE p0_campaign_unit SET input_version_id=input_version_id WHERE 1=0",
        "INSERT INTO p0_execution_intent SELECT * FROM p0_execution_intent WHERE 1=0",
        "UPDATE p0_managed_node_approval SET operator_identity=operator_identity WHERE 1=0",
        "CREATE TABLE ingestion_forbidden_p0_ddl (id BIGINT PRIMARY KEY)",
        "SELECT * FROM cardbi_test.alembic_version LIMIT 1",
        "GRANT SELECT ON cardbi_dev.p0_campaign TO 'cardbi_ingestion'@'%%'",
    ):
        with pytest.raises(DBAPIError) as error:
            ingestion_connection.exec_driver_sql(statement)
        assert error.value.orig.args[0] in {1044, 1142, 1143, 1227}
        ingestion_connection.rollback()
