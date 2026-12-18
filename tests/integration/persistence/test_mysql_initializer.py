"""Controlled integration checks for the MySQL initializer shell boundary."""

from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import secrets
import shutil
import subprocess
import time
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import URL, create_engine
from sqlalchemy.pool import NullPool

from cardbi.connector.smartbi.ledger import (
    _ExtractionLedgerRepository,
    ExtractionLedgerService,
    UnitIdentity,
)
from cardbi.connector.smartbi.operator import (
    ProcessAbsenceEvidence,
    ResolutionReason,
    SourceEffectResolutionOperator,
)
from cardbi.connector.smartbi.launch import LaunchIdentity


pytestmark = pytest.mark.integration

_CONTAINER = "cardbi-mysql-84"
_SCRIPT = "/docker-entrypoint-initdb.d/01-cardbi-init.sh"
_RUNTIME_GRANTS = "/cardbi-post-migration/02-cardbi-runtime-grants.sh"
_PASSWORDS = {
    "CARDBI_MYSQL_ROOT_PASSWORD": "A" * 32,
    "CARDBI_MYSQL_MIGRATION_PASSWORD": "B" * 32,
    "CARDBI_MYSQL_INGESTION_PASSWORD": "C" * 32,
    "CARDBI_MYSQL_COLLECTOR_PASSWORD": "E" * 32,
    "CARDBI_MYSQL_OPERATOR_PASSWORD": "F" * 32,
    "CARDBI_MYSQL_API_READ_PASSWORD": "G" * 32,
    "CARDBI_MYSQL_TEST_PASSWORD": "D" * 32,
}
_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def docker_exec() -> Callable[[list[str]], subprocess.CompletedProcess[str]]:
    """Run a read-only command only when the approved test container is healthy."""
    if shutil.which("docker") is None:
        pytest.skip("Docker CLI is unavailable")
    health = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.Health.Status}}", _CONTAINER],
        capture_output=True,
        check=False,
        encoding="utf-8",
    )
    if health.returncode != 0 or health.stdout.strip() != "healthy":
        pytest.skip("CardBI MySQL integration container is unavailable")

    def run(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["docker", "exec", *arguments],
            capture_output=True,
            check=False,
            encoding="utf-8",
        )

    return run


def _password_environment(ingestion_password: str) -> list[str]:
    passwords = _PASSWORDS | {"CARDBI_MYSQL_INGESTION_PASSWORD": ingestion_password}
    return [item for key, value in passwords.items() for item in ("--env", f"{key}={value}")]


def test_initializer_accepts_a_complete_allowed_password(
    docker_exec: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> None:
    result = docker_exec(
        [*_password_environment("E" * 32), _CONTAINER, "/bin/sh", _SCRIPT, "--validate"]
    )

    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""


def test_initializer_rejects_allowed_prefix_followed_by_newline_sql_payload(
    docker_exec: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> None:
    SYNTHETIC_CREDENTIAL = "E" * 32 + "\nDROP DATABASE cardbi_dev;"
    result = docker_exec(
        [
            *_password_environment(SYNTHETIC_CREDENTIAL),
            _CONTAINER,
            "/bin/sh",
            _SCRIPT,
            "--validate",
        ]
    )

    assert result.returncode != 0
    assert SYNTHETIC_CREDENTIAL not in result.stdout
    assert SYNTHETIC_CREDENTIAL not in result.stderr


def test_initializer_passes_root_password_outside_mysql_client_argv(
    docker_exec: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> None:
    client_guard = (
        'mysql() { for argument in "$@"; do case "$argument" in '
        "--password|--password=*) exit 71 ;; esac; done; cat >/dev/null; }; "
        f". {_SCRIPT}"
    )
    result = docker_exec(
        [*_password_environment("E" * 32), _CONTAINER, "/bin/sh", "-c", client_guard]
    )

    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""


def test_compose_healthcheck_uses_environment_not_password_argv(
    docker_exec: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> None:
    del docker_exec
    result = subprocess.run(
        ["docker", "compose", "config", "--no-interpolate"],
        capture_output=True,
        check=False,
        encoding="utf-8",
    )

    assert result.returncode == 0
    assert 'MYSQL_PWD="$$MYSQL_ROOT_PASSWORD" mysqladmin' in result.stdout
    assert "--password" not in result.stdout


def test_compose_injects_every_password_required_by_initializer() -> None:
    compose = (_ROOT / "compose.yaml").read_text(encoding="utf-8")
    initializer = (_ROOT / "docker/mysql/init/01-cardbi-init.sh").read_text(encoding="utf-8")
    required = {name for name in _PASSWORDS if f'password_is_valid "${{{name}-}}"' in initializer}

    assert required == set(_PASSWORDS)
    for name in required:
        assert f"{name}: ${{{name}:?required}}" in compose


def test_bootstrap_succeeds_without_runtime_tables(
    docker_exec: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> None:
    client_guard = (
        'mysql() { payload=$(cat); case "$payload" in '
        "*smartbi_extraction_unit*) exit 72 ;; esac; }; "
        f". {_SCRIPT}"
    )
    result = docker_exec(
        [*_password_environment("E" * 32), _CONTAINER, "/bin/sh", "-c", client_guard]
    )

    assert result.returncode == 0


def test_bootstrap_preserves_only_the_existing_revision08_downgrade_gate() -> None:
    initializer = (_ROOT / "docker/mysql/init/01-cardbi-init.sh").read_text(encoding="utf-8")

    assert "SELECT, UPDATE, CREATE VIEW, CREATE ROUTINE" in initializer
    revoke = "REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$MIGRATION_ACCOUNT'@'%';"
    census = "ROUTINE_NAME='assert_p0_downgrade_safe'"
    exact_grant = "GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.assert_p0_downgrade_safe"
    assert initializer.index(revoke) < initializer.index(census) < initializer.index(exact_grant)
    assert "TO ''$MIGRATION_ACCOUNT''@''%''" in initializer
    assert (
        "GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.assert_p0_downgrade_safe "
        "TO ''$P0_DEFINER_ACCOUNT''@''%''"
    ) in initializer
    assert "information_schema.ROUTINES" in initializer
    for table in (
        "p0_continuation_audit",
        "p0_managed_node_approval",
        "p0_execution_intent",
        "p0_campaign_unit",
        "p0_campaign",
        "smartbi_package",
        "smartbi_extraction_attempt",
    ):
        assert f"GRANT SELECT ON $CARD_BI_DEV_DATABASE.{table}" in initializer
    assert "GRANT SELECT ON $CARD_BI_DEV_DATABASE.*" not in initializer
    assert "PREPARE cardbi_downgrade_gate_grant" in initializer
    assert "DEALLOCATE PREPARE cardbi_downgrade_gate_grant" in initializer


def test_initializer_provisions_a_locked_nonlogin_p0_definer(
    docker_exec: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> None:
    result = docker_exec(
        [
            _CONTAINER,
            "/bin/sh",
            "-c",
            'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql --protocol=socket --user=root '
            "--batch --skip-column-names -e \"SELECT CONCAT(user,'@',host,':',account_locked) "
            "FROM mysql.user WHERE user='cardbi_p0_definer'\"",
        ]
    )

    assert result.returncode == 0
    assert result.stdout.strip() == "cardbi_p0_definer@%:Y"


@pytest.mark.skip(
    reason="Existing cardbi_dev runtime-role/password changes are unavailable under test-only "
    "authority; test_true_empty_install_reaches_head_and_runtime_ledger_operation covers "
    "runtime grants in a disposable container."
)
def test_post_migration_runtime_grants_execute_only_after_tables_exist(
    docker_exec: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> None:
    head = docker_exec(
        [
            _CONTAINER,
            "/bin/sh",
            "-c",
            'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql --protocol=socket --user=root '
            "--batch --skip-column-names cardbi_dev "
            "-e 'SELECT version_num FROM alembic_version'",
        ]
    )
    if head.returncode != 0 or head.stdout.strip() != "20261013_10":
        pytest.skip("existing development volume has not been migrated to the current head")
    result = docker_exec(
        [
            "--env",
            f"CARDBI_MYSQL_OPERATOR_PASSWORD={_PASSWORDS['CARDBI_MYSQL_OPERATOR_PASSWORD']}",
            "--env",
            f"CARDBI_MYSQL_API_READ_PASSWORD={_PASSWORDS['CARDBI_MYSQL_API_READ_PASSWORD']}",
            _CONTAINER,
            "/bin/sh",
            _RUNTIME_GRANTS,
        ]
    )

    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""


def test_runtime_grants_are_not_in_automatic_entrypoint_directory(
    docker_exec: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> None:
    result = docker_exec(
        [
            _CONTAINER,
            "/bin/sh",
            "-c",
            "test ! -e /docker-entrypoint-initdb.d/02-cardbi-runtime-grants.sh "
            "&& test -f /cardbi-post-migration/02-cardbi-runtime-grants.sh",
        ]
    )

    assert result.returncode == 0


def test_true_empty_install_reaches_head_and_runtime_ledger_operation() -> None:
    if shutil.which("docker") is None:
        pytest.skip("Docker CLI is unavailable")
    suffix = uuid4().hex[:12]
    container = f"cardbi-empty-{suffix}"
    volume = f"cardbi-empty-{suffix}-data"
    root_password = secrets.token_urlsafe(32)
    migration_password = secrets.token_urlsafe(32)
    ingestion_password = secrets.token_urlsafe(32)
    collector_password = secrets.token_urlsafe(32)
    operator_password = secrets.token_urlsafe(32)
    api_read_password = secrets.token_urlsafe(32)
    test_password = secrets.token_urlsafe(32)

    def checked(arguments: list[str], error: str) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(arguments, capture_output=True, check=False, encoding="utf-8")
        if result.returncode != 0:
            raise AssertionError(error)
        return result

    checked(["docker", "volume", "create", volume], "ephemeral volume creation failed")
    try:
        checked(
            [
                "docker",
                "run",
                "--pull=never",
                "--detach",
                "--name",
                container,
                "--publish",
                "127.0.0.1::3306",
                "--mount",
                f"source={volume},target=/var/lib/mysql",
                "--mount",
                f"type=bind,source={_ROOT / 'docker/mysql/init'},target=/docker-entrypoint-initdb.d,readonly",
                "--mount",
                f"type=bind,source={_ROOT / 'docker/mysql/post-migration'},target=/cardbi-post-migration,readonly",
                "--env",
                f"MYSQL_ROOT_PASSWORD={root_password}",
                "--env",
                f"CARDBI_MYSQL_ROOT_PASSWORD={root_password}",
                "--env",
                f"CARDBI_MYSQL_MIGRATION_PASSWORD={migration_password}",
                "--env",
                f"CARDBI_MYSQL_INGESTION_PASSWORD={ingestion_password}",
                "--env",
                f"CARDBI_MYSQL_COLLECTOR_PASSWORD={collector_password}",
                "--env",
                f"CARDBI_MYSQL_OPERATOR_PASSWORD={operator_password}",
                "--env",
                f"CARDBI_MYSQL_API_READ_PASSWORD={api_read_password}",
                "--env",
                f"CARDBI_MYSQL_TEST_PASSWORD={test_password}",
                "mysql:8.4",
                "--character-set-server=utf8mb4",
                "--collation-server=utf8mb4_0900_as_cs",
                "--sql-mode=STRICT_ALL_TABLES,ERROR_FOR_DIVISION_BY_ZERO,NO_ZERO_DATE,NO_ZERO_IN_DATE,NO_ENGINE_SUBSTITUTION",
            ],
            "ephemeral MySQL start failed",
        )
        for _ in range(60):
            health = subprocess.run(
                [
                    "docker",
                    "exec",
                    container,
                    "/bin/sh",
                    "-c",
                    'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysqladmin ping --host=127.0.0.1 '
                    "--user=root --silent",
                ],
                capture_output=True,
                check=False,
                encoding="utf-8",
            )
            if health.returncode == 0:
                break
            time.sleep(1)
        else:
            raise AssertionError("ephemeral MySQL did not become healthy")
        port_output = checked(
            ["docker", "port", container, "3306/tcp"], "ephemeral port lookup failed"
        ).stdout.strip()
        port = int(port_output.rsplit(":", 1)[1])
        for _ in range(60):
            try:
                probe = create_engine(
                    URL.create(
                        "mysql+pymysql",
                        username="cardbi_migration",
                        password=migration_password,
                        host="127.0.0.1",
                        port=port,
                        database="cardbi_dev",
                    ),
                    poolclass=NullPool,
                )
                with probe.connect() as connection:
                    connection.exec_driver_sql("SELECT 1")
                probe.dispose()
                break
            except Exception:
                time.sleep(1)
        else:
            raise AssertionError("ephemeral migration account did not become ready")
        migration_engine = create_engine(
            URL.create(
                "mysql+pymysql",
                username="cardbi_migration",
                password=migration_password,
                host="127.0.0.1",
                port=port,
                database="cardbi_dev",
            ),
            poolclass=NullPool,
        )
        with migration_engine.connect() as connection:
            config = Config(str(_ROOT / "alembic.ini"))
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
        checked(
            [
                "docker",
                "exec",
                "--env",
                f"CARDBI_MYSQL_OPERATOR_PASSWORD={operator_password}",
                "--env",
                f"CARDBI_MYSQL_API_READ_PASSWORD={api_read_password}",
                container,
                "/bin/sh",
                _RUNTIME_GRANTS,
            ],
            "ephemeral post-migration grants failed",
        )
        with migration_engine.connect() as connection:
            assert (
                connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
                == "20261013_10"
            )
        migration_engine.dispose()
        engine = create_engine(
            URL.create(
                "mysql+pymysql",
                username="cardbi_collector",
                password=collector_password,
                host="127.0.0.1",
                port=port,
                database="cardbi_dev",
            ),
            poolclass=NullPool,
        )
        operator_engine = create_engine(
            URL.create(
                "mysql+pymysql",
                username="cardbi_operator",
                password=operator_password,
                host="127.0.0.1",
                port=port,
                database="cardbi_dev",
            ),
            poolclass=NullPool,
        )
        try:
            service = ExtractionLedgerService(
                lambda: _ExtractionLedgerRepository(
                    engine, initial_checkpoint_date=date(2026, 9, 23)
                ),
                max_attempts=2,
                backoff_seconds=0,
                sleeper=lambda _: None,
            )
            lease = service.acquire_unit(
                UnitIdentity("card_order2.v1", "empty-install", date(2026, 9, 23)),
                "runtime-worker",
                timedelta(minutes=5),
                datetime(2026, 9, 23, tzinfo=timezone.utc),
            )
            assert lease is not None
            attempt = service.start_attempt(
                lease, "collector-effect-lifecycle", datetime(2026, 9, 23, tzinfo=timezone.utc)
            )
            generation = service.mark_source_effect_active(
                lease, attempt, datetime(2026, 9, 23, 0, 0, 1, tzinfo=timezone.utc)
            )
            with service.source_launch_guard(
                lease,
                attempt,
                generation,
                lambda: datetime(2026, 9, 23, 0, 0, 1, tzinfo=timezone.utc),
            ) as record:
                record(LaunchIdentity("a" * 32, 12345))
            with engine.connect() as connection:
                assert connection.exec_driver_sql(
                    "SELECT source_effect_state,source_launch_id,source_launch_pid "
                    "FROM smartbi_extraction_attempt WHERE attempt_id=%s",
                    (attempt,),
                ).one() == ("launched", "a" * 32, 12345)
            service.mark_source_effect_stopped(
                lease, attempt, datetime(2026, 9, 23, 0, 0, 2, tzinfo=timezone.utc)
            )
            unresolved_identity = UnitIdentity(
                "card_order2.v1", "operator-boundary", date(2026, 9, 23)
            )
            unresolved_lease = service.acquire_unit(
                unresolved_identity,
                "runtime-worker",
                timedelta(seconds=20),
                datetime(2026, 9, 23, tzinfo=timezone.utc),
            )
            assert unresolved_lease is not None
            unresolved_attempt = service.start_attempt(
                unresolved_lease,
                "operator-resolution",
                datetime(2026, 9, 23, tzinfo=timezone.utc),
            )
            service.mark_source_effect_active(
                unresolved_lease,
                unresolved_attempt,
                datetime(2026, 9, 23, 0, 0, 1, tzinfo=timezone.utc),
            )
            with engine.connect() as connection:
                with pytest.raises(Exception):
                    connection.exec_driver_sql(
                        "CALL record_smartbi_source_effect_resolution "
                        "(1,1,1,'x','x','2026-09-23','ops.user','x',REPEAT('a',64),"
                        "UTC_TIMESTAMP(6),'process_absence_verified',UTC_TIMESTAMP(6))"
                    )
                connection.rollback()
                with pytest.raises(Exception):
                    connection.exec_driver_sql("SELECT * FROM ods_card_order_current LIMIT 1")
                connection.rollback()
                with pytest.raises(Exception):
                    connection.exec_driver_sql("CREATE TABLE forbidden_collector_ddl (id INT)")
                connection.rollback()
                with pytest.raises(Exception):
                    connection.exec_driver_sql(
                        "INSERT INTO smartbi_source_effect_resolution "
                        "(attempt_id,unit_id,source_resource_id,institution_id,business_date,"
                        "operator_identity,database_actor,evidence_reference,evidence_sha256,"
                        "observed_at_utc,reason,created_at_utc) VALUES "
                        "(1,1,'x','x','2026-09-23','x',CURRENT_USER(),'x',REPEAT('a',64),"
                        "UTC_TIMESTAMP(6),'process_absence_verified',UTC_TIMESTAMP(6))"
                    )
                connection.rollback()
                with pytest.raises(Exception):
                    connection.exec_driver_sql(
                        "UPDATE smartbi_extraction_attempt "
                        "SET source_effect_resolution='process_absence_verified' "
                        "WHERE attempt_id=%s",
                        (unresolved_attempt,),
                    )
            assert (
                service.acquire_unit(
                    unresolved_identity,
                    "recovery-worker",
                    timedelta(seconds=20),
                    datetime(2026, 9, 23, 0, 0, 20, tzinfo=timezone.utc),
                )
                is None
            )
            SourceEffectResolutionOperator(operator_engine).record(
                ProcessAbsenceEvidence(
                    identity=unresolved_identity,
                    unit_id=unresolved_lease.unit_id,
                    attempt_id=unresolved_attempt,
                    source_effect_generation=1,
                    operator_identity="ops.user@example.internal",
                    evidence_reference=(
                        "urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614174000"
                    ),
                    evidence_sha256="a" * 64,
                    observed_at_utc=datetime(2026, 9, 23, 0, 0, 20, tzinfo=timezone.utc),
                    reason=ResolutionReason.PROCESS_ABSENCE_VERIFIED,
                ),
                datetime(2026, 9, 23, 0, 0, 21, tzinfo=timezone.utc),
            )
            with operator_engine.connect() as connection:
                assert (
                    connection.exec_driver_sql(
                        "SELECT database_actor FROM smartbi_source_effect_resolution "
                        "WHERE attempt_id=%s",
                        (unresolved_attempt,),
                    ).scalar_one()
                    == connection.exec_driver_sql("SELECT USER()").scalar_one()
                )
                for statement in (
                    "INSERT INTO smartbi_source_effect_resolution SELECT * FROM smartbi_source_effect_resolution WHERE 1=0",
                    "UPDATE smartbi_source_effect_resolution SET evidence_sha256=evidence_sha256",
                    "DELETE FROM smartbi_source_effect_resolution WHERE 1=0",
                    "SELECT * FROM smartbi_extraction_attempt LIMIT 1",
                    "SELECT * FROM ods_card_order_current LIMIT 1",
                    "CREATE TABLE forbidden_operator_ddl (id INT)",
                    "GRANT SELECT ON cardbi_dev.smartbi_package TO 'cardbi_operator'@'%'",
                ):
                    with pytest.raises(Exception):
                        connection.exec_driver_sql(statement)
                    connection.rollback()
                # Execute permission is the only append path and binds the current effect.
                with pytest.raises(Exception):
                    SourceEffectResolutionOperator(operator_engine).record(
                        ProcessAbsenceEvidence(
                            identity=lease.identity,
                            unit_id=lease.unit_id,
                            attempt_id=attempt,
                            source_effect_generation=1,
                            operator_identity="ops.user@example.internal",
                            evidence_reference="urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614174000",
                            evidence_sha256="a" * 64,
                            observed_at_utc=datetime(2026, 9, 23, 0, 0, 20, tzinfo=timezone.utc),
                            reason=ResolutionReason.PROCESS_ABSENCE_VERIFIED,
                        ),
                        datetime(2026, 9, 23, 0, 0, 21, tzinfo=timezone.utc),
                    )
            assert (
                service.acquire_unit(
                    unresolved_identity,
                    "runtime-worker-b",
                    timedelta(seconds=20),
                    datetime(2026, 9, 23, 0, 0, 22, tzinfo=timezone.utc),
                )
                is not None
            )
        finally:
            engine.dispose()
            operator_engine.dispose()
    finally:
        subprocess.run(
            ["docker", "rm", "--force", container],
            capture_output=True,
            check=False,
            encoding="utf-8",
        )
        subprocess.run(
            ["docker", "volume", "rm", volume],
            capture_output=True,
            check=False,
            encoding="utf-8",
        )
