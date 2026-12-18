"""Fail-closed fixtures for the dedicated CardBI MySQL integration database."""

from collections.abc import Callable, Generator
from pathlib import Path
import re
from typing import Any

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import Connection, Engine, URL, create_engine, event, inspect
from sqlalchemy.pool import NullPool

from cardbi.config.database import DatabaseRole, DatabaseSettings, TlsMode, create_mysql_url
from migrations.sql.round4_revision09 import PUBLISHED_VIEWS, REPORT_ROUTINES


pytestmark = pytest.mark.integration

_TEST_DATABASE = "cardbi_test"
_ROOT = Path(__file__).resolve().parents[3]
_PRODUCTION_CREATE_DEFINER = re.compile(
    r"\A(\s*CREATE\s+)DEFINER\s*=\s*'cardbi_(?:p0|report)_definer'\s*@\s*'%+'(?=\s)",
    re.IGNORECASE,
)


def mysql_test_url(role: DatabaseRole) -> URL:
    """Return only the exact isolated local CardBI test endpoint."""
    settings = DatabaseSettings.from_env(role)
    url = create_mysql_url(settings)
    if (
        role is not DatabaseRole.TEST
        or settings.profile != "local"
        or url.host != "127.0.0.1"
        or url.port != 3307
        or url.database != _TEST_DATABASE
        or url.username != "cardbi_test"
        or settings.tls_mode is not TlsMode.OFF
    ):
        raise RuntimeError("MySQL integration helpers require the exact isolated test endpoint")
    return url


def _drop_round_1b_tables(connection: Connection) -> None:
    """Drop all objects only from the already-validated dedicated test database."""
    url = connection.engine.url
    if (
        url.host != "127.0.0.1"
        or url.port != 3307
        or url.database != _TEST_DATABASE
        or url.username != "cardbi_test"
    ):
        raise RuntimeError("cleanup requires the exact isolated test endpoint")
    database, identity = connection.exec_driver_sql("SELECT DATABASE(),CURRENT_USER()").one()
    if (database, identity) != (_TEST_DATABASE, "cardbi_test@%"):
        raise RuntimeError("cleanup requires cardbi_test@% on cardbi_test")
    for view in reversed(PUBLISHED_VIEWS):
        connection.exec_driver_sql(f"DROP VIEW IF EXISTS `{view}`")
    for procedure in reversed(REPORT_ROUTINES):
        connection.exec_driver_sql(f"DROP PROCEDURE IF EXISTS `{procedure}`")
    for procedure in (
        "assert_p0_downgrade_safe",
        "reconcile_p0_registration_evidence",
        "recover_p0_execution_intent",
        "evaluate_p0_execution_intent",
        "inspect_p0_continuation_decision",
        "validate_p0_affected_chains",
        "validate_p0_affected_chains_read_view",
        "validate_p0_current_authorization_read_view",
        "validate_p0_current_authorization",
        "validate_p0_source_start",
        "lock_p0_authorization_scope",
        "inspect_p0_campaign_report",
        "inspect_p0_campaign_status",
        "inspect_p0_readiness",
        "inspect_p0_readiness_definition",
        "reconcile_p0_runtime_source",
        "authorize_p0_dispatch",
        "record_p0_continuation",
        "record_p0_managed_node_approval",
        "attach_p0_input_evidence",
        "attach_p0_source_evidence",
        "create_p0_execution_intent",
        "rebind_p0_execution_intent",
        "inspect_p0_rebound_intent",
    ):
        connection.exec_driver_sql(f"DROP PROCEDURE IF EXISTS `{procedure}`")
    connection.exec_driver_sql("DROP PROCEDURE IF EXISTS record_smartbi_source_effect_resolution")
    connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS=0")
    try:
        for table in inspect(connection).get_table_names():
            connection.exec_driver_sql(f"DROP TABLE IF EXISTS `{table}`")
    finally:
        connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS=1")


@pytest.fixture(scope="session")
def mysql_engine() -> Generator[Engine]:
    """Provide a non-root engine restricted to the dedicated test database."""
    engine = create_engine(mysql_test_url(DatabaseRole.TEST), poolclass=NullPool)
    try:
        with engine.connect() as connection:
            identity = connection.exec_driver_sql("SELECT CURRENT_USER()").scalar_one()
            if identity != "cardbi_test@%":
                raise RuntimeError("MySQL integration identity is not the CardBI test account")
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def mysql_admin_connection(mysql_engine: Engine) -> Generator[Connection]:
    """Open a test-account connection with schema DDL limited to cardbi_test."""
    with mysql_engine.connect() as connection:
        yield connection


@pytest.fixture
def ingestion_connection() -> Generator[Connection]:
    """Open the existing ingestion account for a negative DDL authorization check."""
    engine = create_engine(
        create_mysql_url(DatabaseSettings.from_env(DatabaseRole.INGESTION)), poolclass=NullPool
    )
    try:
        with engine.connect() as connection:
            yield connection
    finally:
        engine.dispose()


@pytest.fixture
def collector_connection() -> Generator[Connection]:
    """Open the dedicated collector identity for exact privilege checks."""
    engine = create_engine(
        create_mysql_url(DatabaseSettings.from_env(DatabaseRole.COLLECTOR)), poolclass=NullPool
    )
    try:
        with engine.connect() as connection:
            yield connection
    finally:
        engine.dispose()


@pytest.fixture
def operator_connection() -> Generator[Connection]:
    """Open the independent source-effect adjudication identity."""
    engine = create_engine(
        create_mysql_url(DatabaseSettings.from_env(DatabaseRole.OPERATOR)), poolclass=NullPool
    )
    try:
        with engine.connect() as connection:
            yield connection
    finally:
        engine.dispose()


@pytest.fixture
def migration_connection() -> Generator[Connection]:
    """Open the migration identity for least-privilege negative checks."""
    engine = create_engine(
        create_mysql_url(DatabaseSettings.from_env(DatabaseRole.MIGRATION)), poolclass=NullPool
    )
    try:
        with engine.connect() as connection:
            yield connection
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def clean_schema(mysql_admin_connection: Connection) -> Generator[None]:
    """Isolate each test by removing only CardBI objects from cardbi_test."""
    _drop_round_1b_tables(mysql_admin_connection)
    yield
    _drop_round_1b_tables(mysql_admin_connection)


@pytest.fixture
def alembic_config_for_test(mysql_admin_connection: Connection) -> Generator[Config]:
    """Bind Alembic to a verified test connection and test-only CREATE DEFINER."""
    database, identity = mysql_admin_connection.exec_driver_sql(
        "SELECT DATABASE(),CURRENT_USER()"
    ).one()
    if (database, identity) != (_TEST_DATABASE, "cardbi_test@%"):
        raise RuntimeError("Alembic test connection must use cardbi_test@% on cardbi_test")

    def test_definer(
        connection: Connection,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> tuple[str, Any]:
        # Only this supplied connection is intercepted. Keep routine bodies,
        # SQL SECURITY, and production migration files byte-for-byte intact.
        return (
            _PRODUCTION_CREATE_DEFINER.sub(r"\1DEFINER=CURRENT_USER", statement, count=1),
            parameters,
        )

    event.listen(mysql_admin_connection, "before_cursor_execute", test_definer, retval=True)
    config = Config(str(_ROOT / "alembic.ini"))
    config.attributes["connection"] = mysql_admin_connection
    try:
        yield config
    finally:
        event.remove(mysql_admin_connection, "before_cursor_execute", test_definer)


@pytest.fixture
def alembic_upgrade_test(
    alembic_config_for_test: Config, mysql_admin_connection: Connection
) -> Callable[[str], None]:
    """Upgrade only the dedicated test database through the fail-closed config."""

    def upgrade(revision: str) -> None:
        command.upgrade(alembic_config_for_test, revision)
        # MySQL DDL is durable already. Keep the final version stamp out of
        # subsequent test DML transactions, which may intentionally roll back.
        mysql_admin_connection.commit()

    return upgrade


@pytest.fixture
def alembic_downgrade_test(
    alembic_config_for_test: Config, mysql_admin_connection: Connection
) -> Callable[[str], None]:
    """Downgrade only the dedicated test database and clear Alembic's test version table."""

    def downgrade(revision: str) -> None:
        command.downgrade(alembic_config_for_test, revision)
        if revision == "base":
            mysql_admin_connection.exec_driver_sql("DROP TABLE IF EXISTS alembic_version")
        mysql_admin_connection.commit()

    return downgrade


@pytest.fixture
def migrated_schema(
    alembic_upgrade_test: Callable[[str], None],
    alembic_downgrade_test: Callable[[str], None],
    mysql_admin_connection: Connection,
) -> Generator[None]:
    """Provide the head schema and return it to a no-table test state afterward."""
    alembic_upgrade_test("head")
    try:
        yield
    finally:
        for table in (
            "p0_continuation_audit",
            "p0_execution_intent",
            "p0_managed_node_approval",
            "p0_campaign_unit",
            "p0_campaign",
            "smartbi_source_effect_resolution",
            "smartbi_extraction_checkpoint",
            "smartbi_package",
            "smartbi_extraction_attempt",
            "smartbi_extraction_unit",
        ):
            mysql_admin_connection.exec_driver_sql(f"DELETE FROM `{table}`")
        mysql_admin_connection.commit()
        alembic_downgrade_test("base")
