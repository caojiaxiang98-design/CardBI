"""Safe MySQL persistence error classification tests."""

import traceback
from contextlib import nullcontext
from typing import Any, cast

import pytest
from pymysql.err import MySQLError, OperationalError as PyMySQLOperationalError
from sqlalchemy import Connection
from sqlalchemy.exc import DBAPIError

from cardbi.persistence.errors import (
    PersistenceErrorCode,
    SafePersistenceError,
    classify_mysql_error,
    raise_safe_persistence_error,
)
from cardbi.persistence.repository import MySqlInputCommitRepository


SYNTHETIC_CREDENTIAL = "synthetic-secret"


def _mysql_error(number: int, sensitive_text: str = "synthetic-secret") -> DBAPIError:
    return DBAPIError.instance(
        statement="SELECT 1",
        params={"password": sensitive_text},
        orig=PyMySQLOperationalError(number, sensitive_text),
        dbapi_base_err=MySQLError,
    )


@pytest.mark.parametrize(
    ("number", "code"),
    [
        (1213, PersistenceErrorCode.DEADLOCK),
        (1205, PersistenceErrorCode.LOCK_TIMEOUT),
        (2006, PersistenceErrorCode.CONNECTION_LOST),
        (2013, PersistenceErrorCode.CONNECTION_LOST),
    ],
)
def test_transient_mysql_failures_are_retryable_without_exposing_driver_text(
    number: int, code: PersistenceErrorCode
) -> None:
    decision = classify_mysql_error(_mysql_error(number))

    assert decision.retryable is True
    assert decision.code is code
    assert "synthetic-secret" not in repr(decision)


@pytest.mark.parametrize(
    ("number", "code"),
    [
        (1045, PersistenceErrorCode.AUTHENTICATION),
        (1142, PersistenceErrorCode.PERMISSION),
        (1146, PersistenceErrorCode.SCHEMA),
        (1062, PersistenceErrorCode.INTEGRITY),
        (9999, PersistenceErrorCode.UNKNOWN),
    ],
)
def test_nontransient_mysql_failures_are_nonretryable_with_safe_codes(
    number: int, code: PersistenceErrorCode
) -> None:
    decision = classify_mysql_error(_mysql_error(number))

    assert decision.retryable is False
    assert decision.code is code


@pytest.mark.parametrize(
    "error",
    [
        Exception(1213, "synthetic-secret"),
        ConnectionError("synthetic-secret"),
        TimeoutError("synthetic-secret"),
        DBAPIError.instance(
            statement="SELECT 1",
            params={"password": SYNTHETIC_CREDENTIAL},
            orig=Exception(1213, "synthetic-secret"),
            dbapi_base_err=Exception,
        ),
    ],
)
def test_non_mysql_or_non_dbapi_errors_are_never_retryable(error: BaseException) -> None:
    decision = classify_mysql_error(error)

    assert decision.retryable is False
    assert decision.code is PersistenceErrorCode.UNKNOWN


def test_safe_persistence_error_never_echoes_driver_or_secret_text() -> None:
    error = SafePersistenceError(PersistenceErrorCode.PERMISSION)

    assert str(error) == "persistence.permission"
    assert (
        repr(error) == "SafePersistenceError(code=<PersistenceErrorCode.PERMISSION: 'permission'>)"
    )
    assert "synthetic-secret" not in str(error)
    assert "synthetic-secret" not in repr(error)


def test_public_translation_suppresses_driver_context_from_complete_traceback() -> None:
    with pytest.raises(SafePersistenceError) as captured:
        try:
            raise _mysql_error(1142, "driver-secret-value")
        except DBAPIError as error:
            raise_safe_persistence_error(error)

    rendered = "".join(traceback.format_exception(captured.value))
    assert str(captured.value) == "persistence.permission"
    assert "driver-secret-value" not in rendered


class _FailingConnection:
    def begin(self) -> object:
        return nullcontext()

    def execute(self, *_args: object, **_kwargs: object) -> object:
        raise _mysql_error(1213, "synthetic-private-driver-text")


def test_repository_boundary_translates_database_error_without_sensitive_context() -> None:
    connection = cast(Connection, cast(Any, _FailingConnection()))
    repository = MySqlInputCommitRepository(connection)

    with pytest.raises(SafePersistenceError) as captured:
        repository.inspect_commit("0" * 64)

    rendered = "".join(traceback.format_exception(captured.value))
    assert captured.value.code is PersistenceErrorCode.DEADLOCK
    assert "synthetic-private" not in rendered
