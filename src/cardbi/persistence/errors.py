"""Safe, deterministic classification of MySQL persistence failures."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Never

from pymysql.err import MySQLError  # type: ignore[import-untyped]
from sqlalchemy.exc import DBAPIError


class PersistenceErrorCode(StrEnum):
    """Allowlisted persistence failure classes safe for logs and API boundaries."""

    DEADLOCK = "deadlock"
    LOCK_TIMEOUT = "lock_timeout"
    CONNECTION_LOST = "connection_lost"
    AUTHENTICATION = "authentication"
    PERMISSION = "permission"
    SCHEMA = "schema"
    INTEGRITY = "integrity"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class RetryDecision:
    """The only retry information callers may derive from a database error."""

    retryable: bool
    code: PersistenceErrorCode


class SafePersistenceError(RuntimeError):
    """Persistence error that deliberately does not retain driver diagnostic text."""

    def __init__(self, code: PersistenceErrorCode) -> None:
        self.code = code
        super().__init__(f"persistence.{code.value}")

    def __repr__(self) -> str:
        return f"SafePersistenceError(code={self.code!r})"


_RETRYABLE_CODES = {
    1205: PersistenceErrorCode.LOCK_TIMEOUT,
    1213: PersistenceErrorCode.DEADLOCK,
    2003: PersistenceErrorCode.CONNECTION_LOST,
    2006: PersistenceErrorCode.CONNECTION_LOST,
    2013: PersistenceErrorCode.CONNECTION_LOST,
    2055: PersistenceErrorCode.CONNECTION_LOST,
}
_NONRETRYABLE_CODES = {
    1044: PersistenceErrorCode.PERMISSION,
    1045: PersistenceErrorCode.AUTHENTICATION,
    1049: PersistenceErrorCode.SCHEMA,
    1054: PersistenceErrorCode.SCHEMA,
    1062: PersistenceErrorCode.INTEGRITY,
    1064: PersistenceErrorCode.SCHEMA,
    1142: PersistenceErrorCode.PERMISSION,
    1143: PersistenceErrorCode.PERMISSION,
    1146: PersistenceErrorCode.SCHEMA,
    1216: PersistenceErrorCode.INTEGRITY,
    1217: PersistenceErrorCode.INTEGRITY,
    1227: PersistenceErrorCode.PERMISSION,
    1364: PersistenceErrorCode.INTEGRITY,
    1451: PersistenceErrorCode.INTEGRITY,
    1452: PersistenceErrorCode.INTEGRITY,
    3819: PersistenceErrorCode.INTEGRITY,
}


def classify_mysql_error(error: BaseException) -> RetryDecision:
    """Classify only MySQL numeric codes and connection exceptions, never error text."""
    number = _mysql_error_number(error)
    if number is None:
        return RetryDecision(False, PersistenceErrorCode.UNKNOWN)
    if number in _RETRYABLE_CODES:
        return RetryDecision(True, _RETRYABLE_CODES[number])
    if number in _NONRETRYABLE_CODES:
        return RetryDecision(False, _NONRETRYABLE_CODES[number])
    return RetryDecision(False, PersistenceErrorCode.UNKNOWN)


def raise_safe_persistence_error(error: BaseException) -> Never:
    """Raise a safe translated error without preserving driver traceback context."""
    raise SafePersistenceError(classify_mysql_error(error).code) from None


def _mysql_error_number(error: BaseException) -> int | None:
    """Extract an approved numeric code only from a PyMySQL-backed SQLAlchemy error."""
    if not isinstance(error, DBAPIError) or not isinstance(error.orig, MySQLError):
        return None
    for value in error.orig.args:
        if type(value) is int:
            return value
    return None
