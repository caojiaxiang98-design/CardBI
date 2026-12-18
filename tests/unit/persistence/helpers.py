"""Synthetic environment setup shared by persistence unit tests."""

import pytest

from cardbi.config.database import DatabaseRole


SYNTHETIC_CREDENTIAL = "synthetic-password-value"


def set_database_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    profile: str = "local",
    host: str = "127.0.0.1",
    port: str = "3307",
    tls: str = "off",
    password: str = SYNTHETIC_CREDENTIAL,
    role: DatabaseRole = DatabaseRole.INGESTION,
) -> None:
    """Set a complete synthetic database environment for one CardBI role."""
    role_prefix = f"CARDBI_MYSQL_{role.name}"
    database = "cardbi_test" if role is DatabaseRole.TEST else "cardbi_dev"
    username = {
        DatabaseRole.MIGRATION: "cardbi_migration",
        DatabaseRole.INGESTION: "cardbi_ingestion",
        DatabaseRole.COLLECTOR: "cardbi_collector",
        DatabaseRole.OPERATOR: "cardbi_operator",
        DatabaseRole.TEST: "cardbi_test",
    }[role]
    values = {
        "CARDBI_MYSQL_PROFILE": profile,
        "CARDBI_MYSQL_HOST": host,
        "CARDBI_MYSQL_PORT": port,
        "CARDBI_MYSQL_TLS": tls,
        f"{role_prefix}_DATABASE": database,
        f"{role_prefix}_USERNAME": username,
        f"{role_prefix}_PASSWORD": password,
        "CARDBI_MYSQL_POOL_SIZE": "5",
        "CARDBI_MYSQL_POOL_MAX_OVERFLOW": "5",
        "CARDBI_MYSQL_POOL_WAIT_SECONDS": "30",
        "CARDBI_MYSQL_POOL_RECYCLE_SECONDS": "1800",
        "CARDBI_MYSQL_CONNECT_TIMEOUT_SECONDS": "10",
        "CARDBI_MYSQL_READ_TIMEOUT_SECONDS": "30",
        "CARDBI_MYSQL_WRITE_TIMEOUT_SECONDS": "30",
        "CARDBI_MYSQL_STATEMENT_TIMEOUT_MS": "30000",
        "CARDBI_MYSQL_LOCK_WAIT_TIMEOUT_SECONDS": "10",
        "CARDBI_MYSQL_RETRY_COUNT": "3",
        "CARDBI_MYSQL_RETRY_BACKOFF_MS": "250",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
