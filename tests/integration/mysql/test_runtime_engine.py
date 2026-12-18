"""Runtime engine/session settings against the dedicated MySQL 8.4 test database."""

import pytest

from cardbi.config.database import DatabaseRole, DatabaseSettings, create_mysql_engine


@pytest.mark.parametrize(
    ("role", "expected_identity"),
    [
        (DatabaseRole.TEST, "cardbi_test@%"),
        (DatabaseRole.INGESTION, "cardbi_ingestion@%"),
    ],
)
def test_runtime_engine_enforces_session_and_timeout_contract(
    role: DatabaseRole, expected_identity: str
) -> None:
    settings = DatabaseSettings.from_env(role)
    engine = create_mysql_engine(settings)
    try:
        with engine.connect() as connection:
            row = connection.exec_driver_sql(
                "SELECT CURRENT_USER(), @@transaction_isolation, @@session.time_zone, "
                "@@session.innodb_lock_wait_timeout, @@session.max_execution_time, "
                "@@session.sql_mode"
            ).one()
    finally:
        engine.dispose()

    assert row[0] == expected_identity
    assert row[1] == "READ-COMMITTED"
    assert row[2] == "+00:00"
    assert row[3] == settings.lock_wait_timeout_seconds
    assert row[4] == settings.statement_timeout_ms
    assert set(row[5].split(",")) >= {
        "STRICT_ALL_TABLES",
        "ERROR_FOR_DIVISION_BY_ZERO",
        "NO_ZERO_DATE",
        "NO_ZERO_IN_DATE",
        "NO_ENGINE_SUBSTITUTION",
    }
