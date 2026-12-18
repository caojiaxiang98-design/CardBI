"""Tests for safe, typed MySQL connection settings."""

from pathlib import Path

import pytest
from sqlalchemy.dialects.mysql.pymysql import MySQLDialect_pymysql

from cardbi.config.database import (
    DatabaseRole,
    DatabaseSettings,
    DatabaseSettingsError,
    TlsMode,
    create_mysql_engine,
    create_mysql_url,
)
import cardbi.config.database as database_module
from tests.unit.persistence.helpers import set_database_env


SYNTHETIC_CREDENTIAL = "synthetic-password-value"


def test_local_ingestion_settings_require_loopback_and_explicit_tls_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_database_env(monkeypatch, profile="local", host="127.0.0.1", port="3307", tls="off")

    settings = DatabaseSettings.from_env(DatabaseRole.INGESTION)

    assert settings.host == "127.0.0.1"
    assert settings.port == 3307
    assert settings.tls_mode is TlsMode.OFF


def test_collector_settings_use_dedicated_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    set_database_env(monkeypatch, role=DatabaseRole.COLLECTOR)

    settings = DatabaseSettings.from_env(DatabaseRole.COLLECTOR)

    assert settings.database == "cardbi_dev"
    assert settings.username == "cardbi_collector"


def test_operator_settings_use_separate_dedicated_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_database_env(monkeypatch, role=DatabaseRole.OPERATOR)

    settings = DatabaseSettings.from_env(DatabaseRole.OPERATOR)

    assert settings.database == "cardbi_dev"
    assert settings.username == "cardbi_operator"


def test_production_rejects_tls_without_identity_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_database_env(monkeypatch, profile="production", tls="off")

    with pytest.raises(DatabaseSettingsError, match="database settings are invalid"):
        DatabaseSettings.from_env(DatabaseRole.INGESTION)


def test_local_profile_rejects_port_3306(monkeypatch: pytest.MonkeyPatch) -> None:
    set_database_env(monkeypatch, port="3306")

    with pytest.raises(DatabaseSettingsError, match="database settings are invalid"):
        DatabaseSettings.from_env(DatabaseRole.INGESTION)


@pytest.mark.parametrize(
    ("role", "suffix", "value"),
    [
        (DatabaseRole.INGESTION, "DATABASE", "cardbi_test"),
        (DatabaseRole.TEST, "DATABASE", "cardbi_dev"),
        (DatabaseRole.MIGRATION, "USERNAME", "cardbi_ingestion"),
        (DatabaseRole.INGESTION, "USERNAME", "root"),
    ],
)
def test_database_role_rejects_fixed_identity_mismatches(
    monkeypatch: pytest.MonkeyPatch,
    role: DatabaseRole,
    suffix: str,
    value: str,
) -> None:
    set_database_env(monkeypatch, role=role)
    monkeypatch.setenv(f"CARDBI_MYSQL_{role.name}_{suffix}", value)

    with pytest.raises(DatabaseSettingsError, match="database settings are invalid"):
        DatabaseSettings.from_env(role)


def test_production_url_carries_ca_and_identity_verification(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ca_path = tmp_path / "cardbi-ca.pem"
    ca_path.write_text("synthetic certificate authority", encoding="utf-8")
    set_database_env(
        monkeypatch,
        profile="production",
        host="mysql.production.internal",
        port="3306",
        tls="verify_identity",
    )
    monkeypatch.setenv("CARDBI_MYSQL_TLS_CA_PATH", str(ca_path))

    url = create_mysql_url(DatabaseSettings.from_env(DatabaseRole.INGESTION))

    assert url.host == "mysql.production.internal"
    assert dict(url.query) == {
        "ssl_ca": str(ca_path),
        "ssl_check_hostname": "true",
    }


def test_production_url_dialect_args_retain_ca_and_hostname_verification(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ca_path = tmp_path / "cardbi-ca.pem"
    ca_path.write_text("synthetic certificate authority", encoding="utf-8")
    set_database_env(
        monkeypatch,
        profile="production",
        host="mysql.production.internal",
        port="3306",
        tls="verify_identity",
    )
    monkeypatch.setenv("CARDBI_MYSQL_TLS_CA_PATH", str(ca_path))

    url = create_mysql_url(DatabaseSettings.from_env(DatabaseRole.INGESTION))
    _, driver_arguments = MySQLDialect_pymysql().create_connect_args(url)

    assert driver_arguments["ssl"] == {"ca": str(ca_path), "check_hostname": True}
    assert "ssl_verify_cert" not in driver_arguments
    assert "ssl_verify_identity" not in driver_arguments


def test_production_rejects_missing_ca_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    set_database_env(monkeypatch, profile="production", tls="verify_identity")
    monkeypatch.setenv("CARDBI_MYSQL_TLS_CA_PATH", str(tmp_path / "missing-ca.pem"))

    with pytest.raises(DatabaseSettingsError, match="database settings are invalid"):
        DatabaseSettings.from_env(DatabaseRole.INGESTION)


def test_url_repr_and_error_do_not_expose_password(monkeypatch: pytest.MonkeyPatch) -> None:
    password = SYNTHETIC_CREDENTIAL
    set_database_env(monkeypatch, password=password)

    url = create_mysql_url(DatabaseSettings.from_env(DatabaseRole.INGESTION))

    assert password not in repr(url)
    assert url.render_as_string(hide_password=True).endswith("/cardbi_dev")


def test_runtime_engine_applies_pool_driver_and_isolation_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_database_env(monkeypatch)
    settings = DatabaseSettings.from_env(DatabaseRole.INGESTION)
    captured: dict[str, object] = {}
    sentinel = object()

    def fake_create_engine(url: object, **kwargs: object) -> object:
        captured["url"] = url
        captured.update(kwargs)
        return sentinel

    def fake_listens_for(target: object, name: str) -> object:
        assert target is sentinel
        assert name == "connect"
        return lambda function: function

    monkeypatch.setattr(database_module, "create_engine", fake_create_engine)
    monkeypatch.setattr(database_module.event, "listens_for", fake_listens_for)

    engine = create_mysql_engine(settings)

    assert engine is sentinel
    assert captured["pool_size"] == settings.pool_size
    assert captured["max_overflow"] == settings.pool_max_overflow
    assert captured["pool_timeout"] == settings.pool_wait_seconds
    assert captured["pool_recycle"] == settings.pool_recycle_seconds
    assert captured["isolation_level"] == "READ COMMITTED"
    assert captured["connect_args"] == {
        "connect_timeout": settings.connect_timeout_seconds,
        "read_timeout": settings.read_timeout_seconds,
        "write_timeout": settings.write_timeout_seconds,
    }
