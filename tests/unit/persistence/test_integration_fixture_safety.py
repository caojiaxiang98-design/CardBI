"""The destructive MySQL fixture accepts only the dedicated local endpoint."""

from dataclasses import replace

import pytest

from cardbi.config.database import DatabaseRole, DatabaseSettings, TlsMode
from tests.integration.mysql.conftest import mysql_test_url


SYNTHETIC_CREDENTIAL = "synthetic-test-password"


def _settings(*, host: str = "127.0.0.1", port: int = 3307) -> DatabaseSettings:
    return DatabaseSettings(
        profile="local",
        host=host,
        port=port,
        database="cardbi_test",
        username="cardbi_test",
        password=SYNTHETIC_CREDENTIAL,
        tls_mode=TlsMode.OFF,
        tls_ca_path=None,
        pool_size=1,
        pool_max_overflow=0,
        pool_wait_seconds=1,
        pool_recycle_seconds=60,
        connect_timeout_seconds=1,
        read_timeout_seconds=1,
        write_timeout_seconds=1,
        statement_timeout_ms=1_000,
        lock_wait_timeout_seconds=1,
        retry_count=0,
        retry_backoff_ms=0,
    )


@pytest.mark.parametrize(
    "settings",
    (
        _settings(host="mysql.example.invalid"),
        _settings(port=3306),
        replace(_settings(), profile="production"),
    ),
)
def test_mysql_test_url_rejects_any_endpoint_drift(monkeypatch, settings) -> None:
    monkeypatch.setattr(
        DatabaseSettings,
        "from_env",
        classmethod(lambda _cls, _role: settings),
    )
    with pytest.raises(RuntimeError, match="exact isolated test endpoint"):
        mysql_test_url(DatabaseRole.TEST)


def test_mysql_test_url_accepts_only_the_exact_local_endpoint(monkeypatch) -> None:
    settings = _settings()
    monkeypatch.setattr(
        DatabaseSettings,
        "from_env",
        classmethod(lambda _cls, _role: settings),
    )
    url = mysql_test_url(DatabaseRole.TEST)
    assert (url.host, url.port, url.database, url.username) == (
        "127.0.0.1",
        3307,
        "cardbi_test",
        "cardbi_test",
    )
