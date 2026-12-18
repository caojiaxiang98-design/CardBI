"""Fake pinned-driver handshake/session SQL for native-probe preparation only."""

from typing import Any

import pymysql  # type: ignore[import-untyped]

from tests.helpers.root_read_dbapi import Cursor, FakeDBAPI


class SessionCursor(Cursor):
    def execute(self, statement: str, params: object = None) -> int:
        db = self.db
        assert isinstance(db, SessionDBAPI)
        keys: list[str]
        rows: list[tuple[Any, ...]]
        if statement == "SELECT 1 AS value" and db.mode == "driver":
            raise pymysql.err.ProgrammingError(1064, "PRIVATE_LITERAL_DRIVER")
        if statement == "SELECT VERSION()":
            keys, rows = ["version"], [("8.4.1",)]
        elif statement == "SELECT DATABASE()":
            keys, rows = ["db"], [("cardbi_test",)]
        elif statement == "SELECT @@transaction_isolation":
            keys, rows = ["isolation"], [(db.session["isolation"],)]
        elif statement == "SELECT @@sql_mode":
            keys, rows = ["mode"], [(db.session["sql_mode"],)]
        elif statement == "SELECT @@lower_case_table_names":
            keys, rows = ["case"], [(0,)]
        elif statement.startswith("SELECT CONNECTION_ID()"):
            keys = ["socket", "db", "version", "actual_user", "role"]
            rows = [(17, "cardbi_test", "8.4.1", "root@localhost", "NONE")]
        else:
            if " FROM " in statement.upper() or statement.upper().startswith(
                ("INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "GRANT", "ALTER")
            ):
                raise AssertionError("business/table SQL forbidden")
            return super().execute(statement, params)
        db.commands.append(statement)
        self.rows = rows
        self.description = [(key, None, None, None, None, None, None) for key in keys]
        return len(rows)

    def close(self) -> None:
        db = self.db
        assert isinstance(db, SessionDBAPI)
        if db.mode == "cursor_and_close" and db.commands[-1] == "SELECT 1 AS value":
            raise RuntimeError("PRIVATE_CURSOR_CLOSE")


class SessionDBAPI(FakeDBAPI):
    def __init__(self, mode: str = "") -> None:
        super().__init__()
        self.mode = mode
        if mode == "warning":
            self.warnings = 1
        if mode == "baseline":
            self.session["timezone"] = "unsafe"

    def cursor(self) -> SessionCursor:
        return SessionCursor(self)

    def character_set_name(self) -> str:
        return "utf8mb4"

    def get_autocommit(self) -> bool:
        return bool(self.session["autocommit"])

    def close(self) -> None:
        if self.mode in ("dispose_open", "cursor_and_close"):
            raise RuntimeError("PRIVATE_PHYSICAL_CLOSE")
        if self.mode == "unknown_close":
            self.open = None
        else:
            super().close()


def connector(handles: list[SessionDBAPI], mode: str = "") -> Any:
    def connect(*args: object, **kwargs: object) -> SessionDBAPI:
        if mode == "lost_ack":
            raise pymysql.err.OperationalError(2003, "PRIVATE_CONNECT_ACK")
        raw = SessionDBAPI(mode)
        handles.append(raw)
        return raw

    return connect
