"""Parent-only actual session gate for the shared runtime engine factory.

Author/collect only in the Task8 worker. Parent provisions temporary identities
and runs these nodes; no schema fixture, grants, source or protected files used.
Environment values are read only inside execution, never during collection.
"""

from collections.abc import Iterator
from contextlib import contextmanager
import os

import pytest
from sqlalchemy import Engine
from sqlalchemy.engine import make_url

from cardbi.local_validation.cli import _engine

pytestmark = pytest.mark.integration


def _require(condition: bool, code: str) -> None:
    if not condition:
        # No driver traceback, actual identity, URL or supplied value in output.
        pytest.fail(code, pytrace=False)


@contextmanager
def _runtime_role_engine(role: str) -> Iterator[Engine]:
    _require(role in {"WEB", "READ", "WORKER"}, "RUNTIME_ROLE_REFUSED")
    raw = os.environ.get(f"CARDBI_LOCAL_TEST_{role}_URL")
    _require(isinstance(raw, str) and bool(raw), "PREREQUISITE_RUNTIME_ROLE_URL_REQUIRED")
    assert isinstance(raw, str)
    valid = False
    try:
        url = make_url(raw)
        valid = (
            url.drivername == "mysql+pymysql"
            and (url.host, url.port, url.database, url.username)
            == ("127.0.0.1", 3307, "cardbi_test", f"cardbi_local_{role.lower()}_test")
            and bool(url.password)
            and not url.query
        )
    except Exception:
        pass
    _require(valid, "RUNTIME_ROLE_ENDPOINT_REFUSED")
    assert raw is not None
    engine: Engine | None = None
    failed = False
    try:
        engine = _engine(raw)  # Exact production factory, not the older bare role helper.
        yield engine
    except Exception:
        failed = True
    finally:
        if engine is not None:
            try:
                engine.dispose()
            except Exception:
                failed = True
    # Raise outside the driver handler, without retaining its DSN-bearing context.
    _require(not failed, "RUNTIME_SESSION_GATE_FAILED")


@pytest.mark.parametrize("role", ["WEB", "READ", "WORKER"])
def test_runtime_role_session_invariants(role: str) -> None:
    """Verify real identity/options on initial checkout and pooled re-checkout."""
    with _runtime_role_engine(role) as engine:
        for _ in range(2):
            with engine.connect() as connection:
                row = connection.exec_driver_sql(
                    "SELECT DATABASE(), CURRENT_USER(), @@SESSION.time_zone, "
                    "@@SESSION.sql_mode, @@SESSION.innodb_lock_wait_timeout, "
                    "@@SESSION.max_execution_time, @@SESSION.transaction_isolation, VERSION()"
                ).one()
                _require(
                    row[0] == "cardbi_test" and row[1] == f"cardbi_local_{role.lower()}_test@%",
                    "RUNTIME_SESSION_IDENTITY_REFUSED",
                )
                _require(
                    isinstance(row[7], str) and row[7].startswith("8.4."),
                    "RUNTIME_SESSION_MYSQL_VERSION_REFUSED",
                )
                _require(row[2] == "+00:00", "RUNTIME_SESSION_UTC_MISMATCH")
                modes = set(row[3].split(",")) if isinstance(row[3], str) else set()
                _require(
                    {
                        "STRICT_TRANS_TABLES",
                        "ERROR_FOR_DIVISION_BY_ZERO",
                        "NO_ZERO_DATE",
                        "NO_ZERO_IN_DATE",
                        "NO_ENGINE_SUBSTITUTION",
                    }
                    <= modes,
                    "RUNTIME_SESSION_STRICT_MODE_MISMATCH",
                )
                _require(row[4] == 2, "RUNTIME_SESSION_LOCK_WAIT_MISMATCH")
                _require(row[5] == 1800, "RUNTIME_SESSION_SELECT_LIMIT_MISMATCH")
                _require(row[6] == "READ-COMMITTED", "RUNTIME_SESSION_ISOLATION_MISMATCH")
                _require(
                    connection.get_isolation_level() == "READ COMMITTED",
                    "RUNTIME_DIALECT_ISOLATION_MISMATCH",
                )
