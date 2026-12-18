"""Read-only P0 readiness projection against disposable MySQL 8.4 only."""

from collections.abc import Iterator
from datetime import datetime
import re

import pytest
from sqlalchemy import Connection, Engine

from cardbi.p0.contract import build_round3_manifest
from cardbi.p0.readiness import MySqlP0ReadinessProbe, P0ReadinessProbeError
from cardbi.p0.repository import P0CampaignRepository
from tests.integration.mysql import conftest as _mysql_fixtures
from tests.integration.mysql.conftest import (
    alembic_config_for_test as alembic_config_for_test,
    alembic_downgrade_test as alembic_downgrade_test,
    alembic_upgrade_test as alembic_upgrade_test,
    clean_schema as clean_schema,
    mysql_admin_connection as mysql_admin_connection,
)
from tests.integration.mysql.p0_capability_fixtures import BINDING, APPROVAL_BINDING_SQL
from tests.integration.mysql.test_p0_campaign import (
    CLI_ARTIFACT_SHA256,
    CLI_VERSION,
    _attach_exact_source,
    _create_intent,
    _delete_p0_evidence,
    _insert_matching_round2_and_input_evidence,
)
from tests.integration.mysql.test_p0_current_authorization import (
    _converged_test_roles,
    _halt,
    _renewal,
)


pytestmark = pytest.mark.integration
_disposable_mysql_engine = _mysql_fixtures.mysql_engine

_FIELDS08 = {
    "campaign_id",
    "manifest_sha256",
    "frozen_unit_count",
    "unit_count",
    "formal_launch_consumed_count",
    "halted_count",
    "complete_count",
    "source_unit_count",
    "source_attempt_count",
    "source_launch_count",
    "package_count",
    "input_version_count",
    "intent_count",
    "approval_exists",
    "approval_token",
    "attestation_sha256",
    "readiness_sha256",
    "approval_created_at_utc",
    "schema_revision",
    "schema_exact",
    "schema_fingerprint_sha256",
    "renewed_evidence_exact",
    "authorized_ordinal",
    "recoverable_intent_count",
}


_APPROVAL_FIELDS10 = {
    "approval_attestation_version",
    "approval_cli_artifact_sha256",
    "approval_cli_version",
    *("approval_" + name for name in BINDING.mapping()),
}
_FIELDS10 = _FIELDS08 | _APPROVAL_FIELDS10


@pytest.fixture
def migrated_schema(
    alembic_upgrade_test,
    alembic_downgrade_test,
) -> Iterator[None]:
    """Current readiness/approval binding contract; historical08 has its own fixture."""
    alembic_upgrade_test("20261013_10")
    try:
        yield
    finally:
        alembic_downgrade_test("base")


@pytest.fixture
def mysql_engine(_disposable_mysql_engine: Engine) -> Engine:
    """Validate the complete endpoint before any dependent schema fixture runs."""
    url = _disposable_mysql_engine.url
    assert (url.host, url.port, url.database, url.username) == (
        "127.0.0.1",
        3307,
        "cardbi_test",
        "cardbi_test",
    )
    return _disposable_mysql_engine


@pytest.fixture
def projection_repository(
    mysql_engine: Engine,
    migrated_schema: None,
) -> Iterator[P0CampaignRepository]:
    yield P0CampaignRepository(mysql_engine)
    with mysql_engine.begin() as connection:
        _delete_p0_evidence(connection)


def _read_projection(
    connection: Connection, *, digest: str | None = None, expected_fields: set[str] | None = None
) -> dict[str, object]:
    manifest = build_round3_manifest()
    result = connection.exec_driver_sql(
        "CALL inspect_p0_readiness(%s,%s)",
        (manifest.campaign_id, digest or manifest.manifest_sha256),
    )
    try:
        rows = result.mappings().all()
        assert len(rows) == 1
        assert set(rows[0]) == (_FIELDS08 if expected_fields is None else expected_fields)
        return dict(rows[0])
    finally:
        result.close()


def _read_projection10(connection: Connection, *, digest: str | None = None) -> dict[str, object]:
    return _read_projection(connection, digest=digest, expected_fields=_FIELDS10)


@pytest.fixture
def historical_schema08(alembic_upgrade_test, alembic_downgrade_test) -> Iterator[None]:
    alembic_upgrade_test("20261008_08")
    try:
        yield
    finally:
        alembic_downgrade_test("base")


def test_historical08_projection_keeps_frozen_fields_and_is_not_current_readiness(
    mysql_admin_connection: Connection,
    historical_schema08: None,
) -> None:
    row = _read_projection(mysql_admin_connection)
    assert set(row) == _FIELDS08
    assert row["schema_revision"] == "20261008_08"
    assert row["schema_exact"] == 1
    result = mysql_admin_connection.exec_driver_sql("CALL inspect_p0_readiness_definition()")
    try:
        assert (
            result.mappings().one()["readiness_body_sha256"]
            == "0a29a72dd5ad9d7371f023cb5ce6b883319f5278502c5645a0448d4fd57c714d"
        )
    finally:
        result.close()
    probe = MySqlP0ReadinessProbe(
        engine=mysql_admin_connection.engine,
        expected_grants=(),
        tls_identity="approved.host",
        available_disk_bytes=lambda: 9_000_000_000,
    )
    with pytest.raises(P0ReadinessProbeError):
        probe.inspect_readiness(build_round3_manifest())


def _execute_create_program(connection: Connection, definition: str) -> None:
    # SQLAlchemy supplies an empty pyformat mapping to PyMySQL. Preserve literal
    # percent signs from SHOW CREATE (notably the test definer host).
    connection.exec_driver_sql(definition.replace("%", "%%"))


def test_independent_checker_detects_readiness_self_body_drift(
    mysql_admin_connection: Connection,
    projection_repository: P0CampaignRepository,
) -> None:
    from cardbi.p0.readiness_inventory import READINESS_BODY_SHA256

    connection = mysql_admin_connection
    original = str(
        connection.exec_driver_sql("SHOW CREATE PROCEDURE inspect_p0_readiness").one()[2]
    )

    def read_definition():
        result = connection.exec_driver_sql("CALL inspect_p0_readiness_definition()")
        try:
            return dict(result.mappings().one())
        finally:
            result.close()

    assert read_definition() == {
        "readiness_body_sha256": READINESS_BODY_SHA256,
        "definition_metadata_exact": 1,
    }
    before = _read_projection10(connection)
    changed = original.replace(
        "COALESCE(\n                 (SELECT COUNT(*)=1",
        "COALESCE(1 OR\n                 (SELECT COUNT(*)=1",
        1,
    )
    assert changed != original
    connection.exec_driver_sql("DROP PROCEDURE inspect_p0_readiness")
    try:
        _execute_create_program(connection, changed)
        # Same metadata and the old self-excluding fingerprint cannot attest
        # this altered decision. The independent definition is authoritative.
        after = _read_projection10(connection)
        assert after["schema_fingerprint_sha256"] == before["schema_fingerprint_sha256"]
        assert read_definition()["readiness_body_sha256"] != READINESS_BODY_SHA256
        probe = MySqlP0ReadinessProbe(
            engine=connection.engine,
            expected_grants=(),
            tls_identity="approved.host",
            available_disk_bytes=lambda: 9_000_000_000,
        )
        assert probe.inspect_readiness(build_round3_manifest()).schema_exact is False
    finally:
        connection.exec_driver_sql("DROP PROCEDURE IF EXISTS inspect_p0_readiness")
        _execute_create_program(connection, original)
        assert read_definition()["readiness_body_sha256"] == READINESS_BODY_SHA256


def test_empty_campaign_still_returns_one_safe_zero_count_row(
    mysql_admin_connection: Connection,
    projection_repository: P0CampaignRepository,
) -> None:
    before = tuple(
        mysql_admin_connection.exec_driver_sql(f"SELECT COUNT(*) FROM `{table}`").scalar_one()
        for table in (
            "p0_campaign",
            "p0_execution_intent",
            "smartbi_extraction_unit",
            "smartbi_extraction_attempt",
            "smartbi_package",
            "input_version",
        )
    )
    row = _read_projection10(mysql_admin_connection)
    assert row["campaign_id"] is None and row["manifest_sha256"] is None
    assert row["frozen_unit_count"] == 14
    assert all(
        row[name] == 0
        for name in (
            "unit_count",
            "formal_launch_consumed_count",
            "halted_count",
            "complete_count",
            "source_unit_count",
            "source_attempt_count",
            "source_launch_count",
            "package_count",
            "input_version_count",
            "intent_count",
            "approval_exists",
        )
    )
    assert all(
        row[name] is None
        for name in (
            "approval_token",
            "attestation_sha256",
            "readiness_sha256",
            "approval_created_at_utc",
        )
    )
    assert row["schema_revision"] == "20261013_10"
    assert row["schema_exact"] == 1
    assert all(row[name] is None for name in _APPROVAL_FIELDS10)
    assert re.fullmatch(r"[0-9a-f]{64}", str(row["schema_fingerprint_sha256"]))
    assert before == tuple(
        mysql_admin_connection.exec_driver_sql(f"SELECT COUNT(*) FROM `{table}`").scalar_one()
        for table in (
            "p0_campaign",
            "p0_execution_intent",
            "smartbi_extraction_unit",
            "smartbi_extraction_attempt",
            "smartbi_package",
            "input_version",
        )
    )


def test_registered_campaign_without_approval_has_null_approval_tuple(
    mysql_engine: Engine,
    projection_repository: P0CampaignRepository,
) -> None:
    manifest = build_round3_manifest()
    projection_repository.register(manifest)
    with mysql_engine.connect() as connection:
        row = _read_projection10(connection)
        assert (row["campaign_id"], row["manifest_sha256"], row["unit_count"]) == (
            manifest.campaign_id,
            manifest.manifest_sha256,
            14,
        )
        assert row["source_unit_count"] == 14
        assert row["approval_exists"] == 0 and row["approval_token"] is None
        wrong = _read_projection10(connection, digest="0" * 64)
        assert wrong["campaign_id"] is None and wrong["unit_count"] == 0
        assert wrong["source_unit_count"] == 14


def test_latest_approval_uses_time_then_binary_token_and_returns_exact_tuple(
    mysql_engine: Engine,
    projection_repository: P0CampaignRepository,
) -> None:
    manifest = build_round3_manifest()
    projection_repository.register(manifest)
    with mysql_engine.begin() as connection:
        for token, attestation, readiness, created in (
            ("f", "a", "b", datetime(2026, 10, 8, 0, 0)),
            ("1", "c", "d", datetime(2026, 10, 8, 0, 1)),
            ("2", "e", "f", datetime(2026, 10, 8, 0, 1)),
        ):
            connection.exec_driver_sql(
                "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
                + APPROVAL_BINDING_SQL
                + ",'ops.user',%s)",
                (
                    token * 64,
                    manifest.campaign_id,
                    manifest.manifest_sha256,
                    attestation * 64,
                    readiness * 64,
                    created,
                ),
            ).close()
    with _converged_test_roles(mysql_engine) as roles:
        with roles["operator"].connect() as connection:
            row = _read_projection10(connection)
            assert (
                row["approval_token"],
                row["attestation_sha256"],
                row["readiness_sha256"],
                row["approval_created_at_utc"],
            ) == (
                "2" * 64,
                "e" * 64,
                "f" * 64,
                datetime(2026, 10, 8, 0, 1),
            )
            assert row["approval_exists"] == 1 and row["schema_exact"] == 1
            assert row["approval_attestation_version"] == 2
            assert row["approval_cli_artifact_sha256"] == CLI_ARTIFACT_SHA256
            assert row["approval_cli_version"] == CLI_VERSION
            assert {
                name: row["approval_" + name] for name in BINDING.mapping()
            } == BINDING.mapping()


def test_census_finds_unattached_attempt_launch_package_input_and_intent(
    mysql_engine: Engine,
    projection_repository: P0CampaignRepository,
) -> None:
    manifest = build_round3_manifest()
    projection_repository.register(manifest)
    intent = _create_intent(projection_repository, manifest)
    with mysql_engine.begin() as connection:
        _, attempt, _, _ = _insert_matching_round2_and_input_evidence(
            connection,
            manifest,
            source_run_id=intent.intent_token,
            duplicate_attempt=True,
        )
        connection.exec_driver_sql(
            "UPDATE smartbi_extraction_attempt SET source_launch_id=%s,source_launch_pid=123,"
            "source_launched_at_utc=UTC_TIMESTAMP(6) WHERE attempt_id=%s",
            ("a" * 32, attempt),
        )
        # Outside-range rows must not leak into the manifest census.
        connection.exec_driver_sql(
            "INSERT INTO smartbi_extraction_unit "
            "(source_resource_id,institution_id,business_date,status,fencing_token,"
            "created_at_utc,updated_at_utc) VALUES "
            "(%s,'100570000001','2026-08-08','pending',0,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))",
            (manifest.units[0].batch_identity.source_resource_id,),
        )
    with _converged_test_roles(mysql_engine) as roles:
        with roles["operator"].connect() as connection:
            # A READ ONLY transaction is an additional guard against hidden repair.
            connection.exec_driver_sql("START TRANSACTION READ ONLY")
            row = _read_projection10(connection)
            assert tuple(
                row[name]
                for name in (
                    "source_unit_count",
                    "source_attempt_count",
                    "source_launch_count",
                    "package_count",
                    "input_version_count",
                    "intent_count",
                )
            ) == (14, 2, 1, 1, 1, 1)
            assert (
                row["formal_launch_consumed_count"],
                row["halted_count"],
                row["complete_count"],
            ) == (0, 0, 0)
            connection.rollback()
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT COUNT(*) FROM p0_campaign_unit WHERE smartbi_attempt_id IS NOT NULL "
                "OR smartbi_package_id IS NOT NULL OR input_version_id IS NOT NULL "
                "OR intent_token IS NOT NULL"
            ).scalar_one()
            == 0
        )


def test_census_before_campaign_registration_uses_the_frozen_identities(
    mysql_engine: Engine,
    projection_repository: P0CampaignRepository,
) -> None:
    with mysql_engine.begin() as connection:
        _insert_matching_round2_and_input_evidence(connection, build_round3_manifest())
    with mysql_engine.connect() as connection:
        row = _read_projection10(connection)
        assert row["campaign_id"] is None and row["unit_count"] == 0
        assert tuple(
            row[name]
            for name in (
                "source_unit_count",
                "source_attempt_count",
                "package_count",
                "input_version_count",
            )
        ) == (1, 1, 1, 1)


def test_campaign_control_counts_follow_attached_source_then_input(
    mysql_engine: Engine,
    projection_repository: P0CampaignRepository,
) -> None:
    manifest = build_round3_manifest()
    projection_repository.register(manifest)
    intent = _create_intent(projection_repository, manifest)
    with mysql_engine.begin() as connection:
        unit, attempt, package, input_id = _insert_matching_round2_and_input_evidence(
            connection,
            manifest,
            source_run_id=intent.intent_token,
        )
    _attach_exact_source(
        projection_repository,
        manifest,
        intent.intent_token,
        smartbi_unit_id=unit,
        smartbi_attempt_id=attempt,
        smartbi_package_id=package,
    )
    with mysql_engine.connect() as connection:
        halted = _read_projection10(connection)
        assert tuple(
            halted[name]
            for name in (
                "formal_launch_consumed_count",
                "halted_count",
                "complete_count",
            )
        ) == (1, 1, 0)
    assert input_id is not None
    projection_repository.attach_input_evidence(
        manifest.campaign_id,
        1,
        manifest.manifest_sha256,
        input_id.hex(),
    )
    with mysql_engine.connect() as connection:
        complete = _read_projection10(connection)
        assert tuple(
            complete[name]
            for name in (
                "formal_launch_consumed_count",
                "halted_count",
                "complete_count",
            )
        ) == (1, 0, 1)


@pytest.mark.parametrize(
    "drift", ["revision", "index", "metadata", "body", "missing", "attachment", "constraint"]
)
def test_schema_evidence_detects_live_drift(
    mysql_admin_connection: Connection,
    projection_repository: P0CampaignRepository,
    drift: str,
) -> None:
    connection = mysql_admin_connection
    before = _read_projection10(connection)
    assert before["schema_exact"] == 1
    restore: str | None = None
    if drift == "revision":
        connection.exec_driver_sql("UPDATE alembic_version SET version_num='20261007_07'")
        connection.commit()
    elif drift == "index":
        connection.exec_driver_sql(
            "ALTER TABLE p0_campaign_unit ALTER INDEX ix_p0_campaign_unit_batch INVISIBLE"
        )
    elif drift == "constraint":
        constraint = connection.exec_driver_sql(
            "SELECT CONSTRAINT_NAME FROM information_schema.TABLE_CONSTRAINTS "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='p0_campaign_unit' "
            "AND CONSTRAINT_TYPE='CHECK' ORDER BY CONSTRAINT_NAME LIMIT 1"
        ).scalar_one()
        connection.exec_driver_sql(
            f"ALTER TABLE p0_campaign_unit ALTER CHECK `{constraint}` NOT ENFORCED"
        )
    else:
        name = (
            "attach_p0_input_evidence"
            if drift == "attachment"
            else (
                "validate_p0_affected_chains" if drift == "body" else "inspect_p0_campaign_status"
            )
        )
        restore = str(connection.exec_driver_sql(f"SHOW CREATE PROCEDURE `{name}`").one()[2])
        connection.exec_driver_sql(f"DROP PROCEDURE `{name}`")
        if drift != "missing":
            # SHOW CREATE omits MySQL's default SQL SECURITY DEFINER clause.
            changed = (
                restore.replace("iv.raw_sha256=p.package_sha256", "iv.raw_sha256=iv.raw_sha256", 1)
                if drift == "attachment"
                else (
                    restore.replace("READS SQL DATA", "READS SQL DATA SQL SECURITY INVOKER", 1)
                    if drift == "metadata"
                    else restore.replace("SET p_safe=0;", "SET p_safe=1;", 1)
                )
            )
            assert changed != restore
            _execute_create_program(connection, changed)
    try:
        after = _read_projection10(connection)
        assert after["schema_exact"] == 0
        assert after["schema_fingerprint_sha256"] != before["schema_fingerprint_sha256"]
    finally:
        if restore is not None:
            connection.exec_driver_sql(f"DROP PROCEDURE IF EXISTS `{name}`")
            _execute_create_program(connection, restore)
        elif drift == "revision":
            connection.exec_driver_sql("UPDATE alembic_version SET version_num='20261013_10'")
            connection.commit()
        elif drift == "index":
            connection.exec_driver_sql(
                "ALTER TABLE p0_campaign_unit ALTER INDEX ix_p0_campaign_unit_batch VISIBLE"
            )
        elif drift == "constraint":
            connection.exec_driver_sql(
                f"ALTER TABLE p0_campaign_unit ALTER CHECK `{constraint}` ENFORCED"
            )
        assert _read_projection10(connection) == before


def test_schema_fingerprint_is_stable_with_minimum_group_concat_limit(
    mysql_admin_connection: Connection,
    projection_repository: P0CampaignRepository,
) -> None:
    connection = mysql_admin_connection
    before = _read_projection10(connection)
    connection.exec_driver_sql("SET SESSION group_concat_max_len=4")
    try:
        assert _read_projection10(connection) == before
    finally:
        connection.exec_driver_sql("SET SESSION group_concat_max_len=1024")


@pytest.mark.parametrize("predecessor", ["committed", "continued"])
def test_renewed_projection_proves_exact_predecessors_and_rejects_unattached_effects(
    mysql_engine, projection_repository, predecessor
):
    manifest, _, _, attempt, _, input_id = _halt(
        projection_repository, mysql_engine, package=predecessor == "committed"
    )
    if predecessor == "committed":
        projection_repository.attach_input_evidence(
            manifest.campaign_id, 1, manifest.manifest_sha256, input_id.hex()
        )
    else:
        with mysql_engine.connect() as connection:
            assert _read_projection10(connection)["renewed_evidence_exact"] == 0
        projection_repository.record_continuation(_renewal(mysql_engine, manifest))
    with mysql_engine.connect() as connection:
        connection.exec_driver_sql("START TRANSACTION READ ONLY")
        row = _read_projection10(connection)
        assert row["renewed_evidence_exact"] == 1
        assert row["authorized_ordinal"] == 2
        connection.rollback()
    with mysql_engine.begin() as connection:
        connection.exec_driver_sql(
            "UPDATE smartbi_extraction_attempt SET source_effect_state='unknown',"
            "source_effect_unknown_at_utc=UTC_TIMESTAMP(6) WHERE attempt_id=%s",
            (attempt,),
        )
    with mysql_engine.connect() as connection:
        assert _read_projection10(connection)["renewed_evidence_exact"] == 0


def test_projection_preserves_repeatable_read_view_across_external_commit(
    mysql_engine: Engine,
    projection_repository: P0CampaignRepository,
) -> None:
    manifest = build_round3_manifest()
    projection_repository.register(manifest)
    with mysql_engine.connect().execution_options(isolation_level="REPEATABLE READ") as reader:
        before = _read_projection10(reader)
        with mysql_engine.begin() as writer:
            _insert_matching_round2_and_input_evidence(writer, manifest)
        assert _read_projection10(reader) == before
        reader.rollback()
        after = _read_projection10(reader)
        assert (
            after["source_attempt_count"],
            after["package_count"],
            after["input_version_count"],
        ) == (1, 1, 1)


def test_python_probe_projects_operator_identity_grants_and_safe_disk_evidence(
    mysql_engine: Engine,
    projection_repository: P0CampaignRepository,
) -> None:
    manifest = build_round3_manifest()
    projection_repository.register(manifest)
    with _converged_test_roles(mysql_engine) as roles:
        with roles["operator"].connect() as connection:
            expected_grants = tuple(
                str(row[0])
                for row in connection.exec_driver_sql("SHOW GRANTS FOR CURRENT_USER()").all()
            )
        probe = MySqlP0ReadinessProbe(
            engine=roles["operator"],
            expected_grants=expected_grants,
            tls_identity="mysql.cardbi.internal",
            available_disk_bytes=lambda: 9_000_000_000,
            managed_binding=lambda: BINDING,
        )
        snapshot = probe.inspect_readiness(manifest)
        assert snapshot.campaign_id == manifest.campaign_id
        assert snapshot.database_current_user == "cardbi_s1_operator@%"
        assert snapshot.database_name == "cardbi_test"
        assert snapshot.tls_identity == "tls.unavailable"
        assert snapshot.schema_exact is True
        assert snapshot.grants_exact is True
        assert snapshot.available_disk_bytes == 9_000_000_000
        assert snapshot.census.source_units == 14
        assert snapshot.schema_revision == "20261013_10"
        assert snapshot.managed_binding == BINDING

        wrong = MySqlP0ReadinessProbe(
            engine=roles["operator"],
            expected_grants=(*expected_grants, "GRANT SELECT ON forbidden TO operator"),
            tls_identity="mysql.cardbi.internal",
            available_disk_bytes=lambda: 9_000_000_000,
        ).inspect_readiness(manifest)
        assert wrong.grants_exact is False
        assert wrong.grants_fingerprint_sha256 == snapshot.grants_fingerprint_sha256
