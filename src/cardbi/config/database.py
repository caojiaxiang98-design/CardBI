"""Typed, redacted MySQL settings loaded only from process environment."""

from dataclasses import dataclass, field
from enum import StrEnum
import os
from pathlib import Path
import re

from sqlalchemy import URL, create_engine, event
from sqlalchemy.engine import Engine


_DATABASE_IDENTIFIER = re.compile(r"^[A-Za-z0-9_]{1,64}$")


class DatabaseSettingsError(ValueError):
    """Raised when database environment configuration is invalid."""


class DatabaseRole(StrEnum):
    """Least-privilege CardBI database account roles."""

    MIGRATION = "migration"
    COLLECTOR = "collector"
    OPERATOR = "operator"
    INGESTION = "ingestion"
    API_READ = "api-read"
    TEST = "test"


_ROLE_IDENTITIES: dict[DatabaseRole, tuple[str, str]] = {
    DatabaseRole.MIGRATION: ("cardbi_dev", "cardbi_migration"),
    DatabaseRole.COLLECTOR: ("cardbi_dev", "cardbi_collector"),
    DatabaseRole.OPERATOR: ("cardbi_dev", "cardbi_operator"),
    DatabaseRole.INGESTION: ("cardbi_dev", "cardbi_ingestion"),
    DatabaseRole.API_READ: ("cardbi_dev", "cardbi_api_read"),
    DatabaseRole.TEST: ("cardbi_test", "cardbi_test"),
}


class TlsMode(StrEnum):
    """Approved transport modes for a database connection."""

    OFF = "off"
    VERIFY_IDENTITY = "verify_identity"


@dataclass(frozen=True, slots=True)
class DatabaseSettings:
    """Validated MySQL connection, pool, timeout, and retry settings."""

    profile: str
    host: str
    port: int
    database: str
    username: str
    password: str = field(repr=False)
    tls_mode: TlsMode
    tls_ca_path: Path | None
    pool_size: int
    pool_max_overflow: int
    pool_wait_seconds: int
    pool_recycle_seconds: int
    connect_timeout_seconds: int
    read_timeout_seconds: int
    write_timeout_seconds: int
    statement_timeout_ms: int
    lock_wait_timeout_seconds: int
    retry_count: int
    retry_backoff_ms: int

    @classmethod
    def from_env(cls, role: DatabaseRole) -> "DatabaseSettings":
        """Load one role-specific database configuration without echoing inputs."""
        try:
            if type(role) is not DatabaseRole:
                raise DatabaseSettingsError
            profile = _profile()
            tls_mode = _tls_mode()
            tls_ca_path = _tls_ca_path(tls_mode)
            settings = cls(
                profile=profile,
                host=_required("CARDBI_MYSQL_HOST"),
                port=_bounded_integer("CARDBI_MYSQL_PORT", minimum=1, maximum=65535),
                database=_role_identity(role, "DATABASE"),
                username=_role_identity(role, "USERNAME"),
                password=_required(_role_key(role, "PASSWORD")),
                tls_mode=tls_mode,
                tls_ca_path=tls_ca_path,
                pool_size=_bounded_integer("CARDBI_MYSQL_POOL_SIZE", minimum=1, maximum=20),
                pool_max_overflow=_bounded_integer(
                    "CARDBI_MYSQL_POOL_MAX_OVERFLOW", minimum=0, maximum=20
                ),
                pool_wait_seconds=_bounded_integer(
                    "CARDBI_MYSQL_POOL_WAIT_SECONDS", minimum=1, maximum=120
                ),
                pool_recycle_seconds=_bounded_integer(
                    "CARDBI_MYSQL_POOL_RECYCLE_SECONDS", minimum=1, maximum=86400
                ),
                connect_timeout_seconds=_bounded_integer(
                    "CARDBI_MYSQL_CONNECT_TIMEOUT_SECONDS", minimum=1, maximum=60
                ),
                read_timeout_seconds=_bounded_integer(
                    "CARDBI_MYSQL_READ_TIMEOUT_SECONDS", minimum=1, maximum=300
                ),
                write_timeout_seconds=_bounded_integer(
                    "CARDBI_MYSQL_WRITE_TIMEOUT_SECONDS", minimum=1, maximum=300
                ),
                statement_timeout_ms=_bounded_integer(
                    "CARDBI_MYSQL_STATEMENT_TIMEOUT_MS", minimum=1, maximum=300000
                ),
                lock_wait_timeout_seconds=_bounded_integer(
                    "CARDBI_MYSQL_LOCK_WAIT_TIMEOUT_SECONDS", minimum=1, maximum=300
                ),
                retry_count=_bounded_integer("CARDBI_MYSQL_RETRY_COUNT", minimum=0, maximum=5),
                retry_backoff_ms=_bounded_integer(
                    "CARDBI_MYSQL_RETRY_BACKOFF_MS", minimum=0, maximum=60000
                ),
            )
            _validate_profile_transport(settings)
            return settings
        except (KeyError, TypeError, ValueError, OSError) as error:
            if isinstance(error, DatabaseSettingsError):
                raise DatabaseSettingsError("database settings are invalid") from None
            raise DatabaseSettingsError("database settings are invalid") from None


def create_mysql_url(settings: DatabaseSettings) -> URL:
    """Create a SQLAlchemy URL without formatting a secret-bearing DSN string."""
    if type(settings) is not DatabaseSettings:
        raise TypeError("settings must be DatabaseSettings")
    query = (
        {
            "ssl_ca": str(settings.tls_ca_path),
            "ssl_check_hostname": "true",
        }
        if settings.tls_mode is TlsMode.VERIFY_IDENTITY
        else {}
    )
    return URL.create(
        drivername="mysql+pymysql",
        username=settings.username,
        password=settings.password,
        host=settings.host,
        port=settings.port,
        database=settings.database,
        query=query,
    )


def create_mysql_engine(settings: DatabaseSettings) -> Engine:
    """Create the bounded runtime engine and enforce every session invariant."""
    if type(settings) is not DatabaseSettings:
        raise TypeError("settings must be DatabaseSettings")
    engine = create_engine(
        create_mysql_url(settings),
        pool_size=settings.pool_size,
        max_overflow=settings.pool_max_overflow,
        pool_timeout=settings.pool_wait_seconds,
        pool_recycle=settings.pool_recycle_seconds,
        pool_pre_ping=True,
        isolation_level="READ COMMITTED",
        connect_args={
            "connect_timeout": settings.connect_timeout_seconds,
            "read_timeout": settings.read_timeout_seconds,
            "write_timeout": settings.write_timeout_seconds,
        },
    )

    @event.listens_for(engine, "connect")
    def configure_session(dbapi_connection: object, _connection_record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        try:
            cursor.execute("SET SESSION time_zone = '+00:00'")
            cursor.execute(
                "SET SESSION innodb_lock_wait_timeout = %s",
                (settings.lock_wait_timeout_seconds,),
            )
            cursor.execute(
                "SET SESSION MAX_EXECUTION_TIME = %s",
                (settings.statement_timeout_ms,),
            )
            cursor.execute(
                "SET SESSION sql_mode = "
                "'STRICT_ALL_TABLES,ERROR_FOR_DIVISION_BY_ZERO,NO_ZERO_DATE,"
                "NO_ZERO_IN_DATE,NO_ENGINE_SUBSTITUTION'"
            )
        finally:
            cursor.close()

    return engine


def _profile() -> str:
    profile = _required("CARDBI_MYSQL_PROFILE")
    if profile not in {"local", "container-local", "production"}:
        raise ValueError
    return profile


def _tls_mode() -> TlsMode:
    try:
        return TlsMode(_required("CARDBI_MYSQL_TLS"))
    except ValueError:
        raise ValueError from None


def _tls_ca_path(tls_mode: TlsMode) -> Path | None:
    if tls_mode is TlsMode.OFF:
        return None
    path = Path(_required("CARDBI_MYSQL_TLS_CA_PATH"))
    if not path.is_absolute() or not path.is_file():
        raise ValueError
    return path.resolve()


def _role_key(role: DatabaseRole, suffix: str) -> str:
    return f"CARDBI_MYSQL_{role.name}_{suffix}"


def _role_identity(role: DatabaseRole, suffix: str) -> str:
    value = _required(_role_key(role, suffix))
    if (
        _DATABASE_IDENTIFIER.fullmatch(value) is None
        or value != _ROLE_IDENTITIES[role][0 if suffix == "DATABASE" else 1]
    ):
        raise ValueError
    return value


def _required(key: str) -> str:
    value = os.environ[key]
    if not value:
        raise ValueError
    return value


def _bounded_integer(key: str, *, minimum: int, maximum: int) -> int:
    raw_value = _required(key)
    if not raw_value.isascii() or not raw_value.isdecimal():
        raise ValueError
    value = int(raw_value)
    if not minimum <= value <= maximum:
        raise ValueError
    return value


def _validate_profile_transport(settings: DatabaseSettings) -> None:
    if settings.profile == "local":
        if (
            settings.host != "127.0.0.1"
            or settings.port != 3307
            or settings.tls_mode is not TlsMode.OFF
        ):
            raise ValueError
        return
    if settings.profile == "container-local":
        if (
            settings.host != "cardbi-mysql-84"
            or settings.port != 3306
            or settings.tls_mode is not TlsMode.OFF
        ):
            raise ValueError
        return
    if settings.tls_mode is not TlsMode.VERIFY_IDENTITY or settings.tls_ca_path is None:
        raise ValueError
