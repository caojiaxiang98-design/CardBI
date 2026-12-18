"""Actual MySQL SQLAlchemy dialect over fake DBAPI; no network/SQLite/SQL server."""

from typing import Any

import pymysql  # type: ignore[import-untyped]  # pinned driver has no installed stubs
from sqlalchemy.dialects.mysql.pymysql import MySQLDialect_pymysql
from sqlalchemy.engine import Engine, URL
from sqlalchemy.pool import QueuePool

BASELINE: dict[str, str | int] = {
    "isolation": "READ-COMMITTED",
    "autocommit": 0,
    "read_only": 0,
    "client_charset": "utf8mb4",
    "charset": "utf8mb4",
    "results_charset": "utf8mb4",
    "collation": "utf8mb4_0900_bin",
    "timezone": "+00:00",
    "sql_mode": "STRICT_ALL_TABLES,NO_ENGINE_SUBSTITUTION",
    "concat_limit": 1024,
    "max_errors": 64,
    "sql_notes": 1,
    "packet": 1048576,
    "select_ms": 1800,
    "lock_seconds": 2,
}


class Cursor:
    def __init__(self, db: "FakeDBAPI") -> None:
        self.db = db
        self.description: list[tuple[Any, ...]] | None = None
        self.rows: list[tuple[Any, ...]] = []
        self.rowcount = -1

    def execute(self, statement: str, params: object = None) -> int:
        self.db.commands.append(statement)
        if self.db.late and statement.startswith("SET SESSION TRANSACTION ISOLATION"):
            if self.db.fault == "finalizer":
                raise RuntimeError("SECRET_DRIVER_FINALIZER")
        if "ROOT_READ_BASELINE" in statement:
            keys = list(BASELINE)
            self.rows = [tuple(self.db.session[key] for key in keys)]
        elif statement == "SHOW COUNT(*) WARNINGS":
            keys, self.rows = ["warnings"], [(self.db.warnings,)]
        elif statement.startswith("SHOW WARNINGS"):
            keys, self.rows = ["Level", "Code", "Message"], [("Warning", 1260, "SECRET")]
        elif statement.startswith("SET SESSION TRANSACTION ISOLATION LEVEL "):
            self.db.session["isolation"] = statement.split("LEVEL ")[1].replace(" ", "-")
            keys, self.rows = [], []
        elif statement.startswith("SET SESSION group_concat_max_len="):
            self.db.session["concat_limit"] = int(statement.split("=")[1])
            keys, self.rows = [], []
        elif statement.startswith("START TRANSACTION"):
            self.db.starts.append(statement)
            keys, self.rows = [], []
        elif statement.startswith("SELECT"):
            keys, self.rows = ["value"], [(1,)] * self.db.row_count
        else:
            keys, self.rows = [], []
        self.description = [(key, None, None, None, None, None, None) for key in keys] or None
        return len(self.rows)

    def fetchone(self) -> tuple[Any, ...] | None:
        return self.rows.pop(0) if self.rows else None

    def fetchmany(self, size: int = 1) -> list[tuple[Any, ...]]:
        result, self.rows = self.rows[:size], self.rows[size:]
        return result

    def fetchall(self) -> list[tuple[Any, ...]]:
        result, self.rows = self.rows, []
        return result

    def close(self) -> None:
        pass


class FakeDBAPI:
    def __init__(self) -> None:
        self.open: bool | None = True
        self.session = dict(BASELINE)
        self.commands: list[str] = []
        self.starts: list[str] = []
        self.late = False
        self.fault = ""
        self.warnings = 0
        self.row_count = 1

    def cursor(self) -> Cursor:
        return Cursor(self)

    def autocommit(self, value: bool) -> None:
        self.session["autocommit"] = int(value)

    def rollback(self) -> None:
        if self.late and self.fault in ("rollback", "physical_close", "unknown_close"):
            raise RuntimeError("SECRET_DRIVER_ROLLBACK")

    def commit(self) -> None:
        pass

    def close(self) -> None:
        if self.fault == "physical_close":
            raise RuntimeError("SECRET_DRIVER_CLOSE")
        self.open = None if self.fault == "unknown_close" else False


def fake_engine() -> tuple[Engine, list[FakeDBAPI]]:
    dialect = MySQLDialect_pymysql(dbapi=pymysql)
    dialect.default_isolation_level = "READ COMMITTED"
    dialect.server_version_info = (8, 4, 0)
    handles: list[FakeDBAPI] = []

    def creator() -> Any:  # SQLAlchemy's DBAPI protocol boundary; concrete fake below.
        raw = FakeDBAPI()
        handles.append(raw)
        return raw

    pool = QueuePool(creator, pool_size=1, max_overflow=0, timeout=0.1, dialect=dialect)
    return Engine(pool, dialect, URL.create("mysql+pymysql"), hide_parameters=True), handles
