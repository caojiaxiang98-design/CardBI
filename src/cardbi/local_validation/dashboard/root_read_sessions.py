"""Inactive B003 sessions. No runtime wiring, authority, engine creation or disposal.

Hosts qualify the pinned engine/hook chain and its I/O bounds before use. Values
returned here still require fresh actual authorization and UTC time at the caller.
"""

from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
import logging
from math import isfinite
from threading import RLock
from time import monotonic
from types import MappingProxyType
from typing import Any, TypeVar

import sqlalchemy
from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.pool import ConnectionPoolEntry

T = TypeVar("T")
Value = str | int
Rows = tuple[Mapping[str, Any], ...]

BASELINE_SQL = (
    "SELECT /*ROOT_READ_BASELINE*/ @@session.transaction_isolation AS isolation,"
    "@@session.autocommit AS autocommit,@@session.transaction_read_only AS read_only,"
    "@@session.character_set_client AS client_charset,"
    "@@session.character_set_connection AS charset,"
    "@@session.character_set_results AS results_charset,"
    "@@session.collation_connection AS collation,@@session.time_zone AS timezone,"
    "@@session.sql_mode AS sql_mode,@@session.group_concat_max_len AS concat_limit,"
    "@@session.max_error_count AS max_errors,@@session.sql_notes AS sql_notes,"
    "@@session.max_allowed_packet AS packet,@@session.max_execution_time AS select_ms,"
    "@@session.innodb_lock_wait_timeout AS lock_seconds"
)
BASELINE_KEYS = frozenset(
    "isolation autocommit read_only client_charset charset results_charset collation "
    "timezone sql_mode concat_limit max_errors sql_notes packet select_ms lock_seconds".split()
)


class RootReadError(RuntimeError):
    def __init__(self, code: str = "ROOT_READ_FAILED") -> None:
        # Only component-owned fixed strings are passed here.
        super().__init__(code)


class _ReadPortFailure(RootReadError):
    """Private provenance: internal failure, never a consumer-origin exception."""


class _PoolLogger(logging.Logger):
    """Per-pool replacement; never formats driver arguments or traceback text."""

    def __init__(self, on_error: Callable[[], None]) -> None:
        super().__init__("cardbi.root_read.owned_pool", logging.WARNING)
        self._on_error = on_error

    def handle(self, record: logging.LogRecord) -> None:
        if record.levelno >= logging.ERROR:
            self._on_error()  # metadata only, including swallowed cursor.close errors
        logging.getLogger("cardbi.root_read.pool").log(record.levelno, "ROOT_READ_POOL_EVENT")


@dataclass(eq=False)
class _Checkout:
    generation: int
    raw: Any = None
    entry: ConnectionPoolEntry | None = None
    wrapper: Connection | None = None
    active: bool = True
    reset: int = 0
    checkin: int = 0
    failed: bool = False
    rejected: bool = False
    detached: bool = False
    close_returned: bool = False
    commands: int = 0
    rows: int = 0
    cleaning: bool = False
    extra_raw: list[Any] = field(default_factory=list)


def _closed(raw: Any) -> bool:
    try:
        # Explicit approved LOCAL PyMySQL discard acknowledgement, not remote proof.
        return raw is not None and raw.open is False
    except BaseException:
        return False


def _discarded(scope: _Checkout) -> bool:
    return _closed(scope.raw) and all(_closed(raw) for raw in scope.extra_raw)


def warning_diagnostics(connection: Connection) -> None:
    """Immediate bounded diagnostic hook; no messages or result values escape."""
    result = connection.exec_driver_sql("SHOW COUNT(*) WARNINGS")
    try:
        count = result.scalar_one()
    finally:
        result.close()
    if type(count) is not int or count < 0:
        raise RootReadError("ROOT_READ_DIAGNOSTIC")
    if count:
        result = connection.exec_driver_sql("SHOW WARNINGS LIMIT 16")
        try:
            result.fetchmany(17)
        finally:
            result.close()
        raise RootReadError("ROOT_READ_DIAGNOSTIC")


class RootReadSession:
    """Short-lived bounded materialized-read port; never expose a Connection."""

    def __init__(
        self, owner: "RootReadSessions", scope: _Checkout, connection: Connection, deadline: float
    ) -> None:
        self._owner, self._scope = owner, scope
        self._connection, self._deadline = connection, deadline

    def execute(
        self, sql: str, *, max_rows: int, parameters: tuple[object, ...] | Mapping[str, object] = ()
    ) -> Rows:
        try:
            return self._read(sql, max_rows=max_rows, parameters=parameters)
        except BaseException:
            # Latch BEFORE the callback can catch the translated error. Neither
            # callback recovery nor a later healthy pool return clears failure.
            with self._owner._lock:
                self._scope.rejected = True
            raise _ReadPortFailure() from None

    def _read(
        self, sql: str, *, max_rows: int, parameters: tuple[object, ...] | Mapping[str, object]
    ) -> Rows:
        self._owner._admit(self._scope, self._deadline)
        if (
            type(sql) is not str
            or not sql.lstrip().upper().startswith(("SELECT ", "WITH "))
            or ";" in sql
            or type(max_rows) is not int
            or not 1 <= max_rows <= 100000
        ):
            raise RootReadError("ROOT_READ_QUERY_BOUND")
        rows = self._owner._execute(self._connection, sql, self._deadline, max_rows, parameters)
        self._scope.rows += len(rows)
        if self._scope.rows > 100000:
            raise RootReadError("ROOT_READ_RESULT_BOUND")
        return rows


class RootReadSessions:
    """One active call per component; explicit strong ownership, no worker threads.

    The supplied baseline is trusted qualification input, not learned from a
    possibly contaminated socket. Engine timeouts and known hooks are host duties.
    Hooks remain installed until host-coordinated close with no external pool
    dispatch in flight. This component never disposes the shared engine.
    """

    def __init__(
        self,
        engine: Engine,
        *,
        baseline: Mapping[str, Value],
        diagnostics: Callable[[Connection], None] = warning_diagnostics,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if (
            sqlalchemy.__version__ != "2.0.54"
            or engine.dialect.name != "mysql"
            or engine.dialect.driver != "pymysql"
            or engine.echo
            or engine.pool.echo
            or not engine.hide_parameters
            or engine.get_execution_options().get("stream_results", False)
            or engine.get_execution_options().get("yield_per") is not None
        ):
            raise RootReadError("ROOT_READ_UNQUALIFIED")
        values = dict(baseline)
        if (
            set(values) != BASELINE_KEYS
            or values["isolation"] != "READ-COMMITTED"
            or values["autocommit"] != 0
            or values["read_only"] != 0
            or values["timezone"] != "+00:00"
            or any(values[k] != "utf8mb4" for k in ("client_charset", "charset", "results_charset"))
            or type(values["sql_mode"]) is not str
            or "STRICT_ALL_TABLES" not in str(values["sql_mode"]).split(",")
            or any(
                type(values[k]) is not int
                for k in (
                    "concat_limit",
                    "max_errors",
                    "sql_notes",
                    "packet",
                    "select_ms",
                    "lock_seconds",
                )
            )
        ):
            raise RootReadError("ROOT_READ_BASELINE")
        if (
            int(values["max_errors"]) < 17
            or int(values["packet"]) < 262269
            or not 0 < int(values["select_ms"]) <= 1800
            or not 0 < int(values["lock_seconds"]) <= 2
            or int(values["concat_limit"]) < 4
            or values["sql_notes"] != 1
        ):
            raise RootReadError("ROOT_READ_BASELINE")
        self._engine, self._baseline = engine, values
        self._diagnostics, self._clock = diagnostics, clock
        self._lock = RLock()
        self._stopped = self._closed = False
        self._generation = 0
        self._owned: list[_Checkout] = []
        self._entries: dict[int, _Checkout] = {}
        self._current: ContextVar[_Checkout | None] = ContextVar("root_read_checkout", default=None)
        self._listeners: list[tuple[str, Callable[..., None]]] = []
        self._original_logger = engine.pool.logger
        self._logger = _PoolLogger(self._pool_error)
        engine.pool.logger = self._logger
        try:
            for name in (
                "connect",
                "checkout",
                "reset",
                "invalidate",
                "soft_invalidate",
                "checkin",
                "detach",
                "close",
                "close_detached",
            ):
                callback = self._listener(name)
                event.listen(engine.pool, name, callback)
                self._listeners.append((name, callback))
        except BaseException:
            for name, callback in self._listeners:
                event.remove(engine.pool, name, callback)
            engine.pool.logger = self._original_logger
            raise RootReadError("ROOT_READ_EVENT_REGISTRATION") from None

    def _pool_error(self) -> None:
        with self._lock:
            scope = self._current.get()
            if scope is not None:
                scope.failed = True

    def _listener(self, name: str) -> Callable[..., None]:
        def observe(*args: Any) -> None:
            # All event callbacks are metadata-only, never raise or perform I/O.
            try:
                with self._lock:
                    raw = args[0]
                    entry = args[1] if name != "close_detached" else None
                    scope = self._current.get()
                    if scope is None and entry is not None:
                        scope = self._entries.get(id(entry))
                    if scope is None:
                        return
                    if name in ("connect", "checkout"):
                        if scope.raw is not None and scope.raw is not raw:
                            scope.failed = True
                            if not any(held is raw for held in scope.extra_raw):
                                scope.extra_raw.append(raw)
                        else:
                            scope.raw, scope.entry = raw, entry
                        self._entries[id(entry)] = scope
                    elif name == "reset":
                        scope.reset += 1
                        if not args[2].asyncio_safe or args[2].terminate_only:
                            scope.failed = True
                    elif name == "checkin":
                        if raw is None or raw is not scope.raw:
                            scope.failed = True
                        scope.checkin += 1
                    else:
                        scope.failed = True
                        scope.detached |= name in ("detach", "close_detached")
            except BaseException:
                scope = self._current.get()
                if scope is not None:
                    scope.failed = True

        return observe

    def request_stop(self) -> None:
        with self._lock:
            self._stopped = True

    def close(self, timeout: float = 0) -> None:
        if not isfinite(timeout) or timeout < 0:
            raise RootReadError("ROOT_READ_CLOSE_BOUND")
        self.request_stop()
        with self._lock:
            self._owned[:] = [s for s in self._owned if s.active or not _discarded(s)]
            if self._owned:
                raise RootReadError("ROOT_READ_SHUTDOWN_PENDING")
            if self._closed:
                return
            for name, callback in self._listeners:
                event.remove(self._engine.pool, name, callback)
            if self._engine.pool.logger is self._logger:
                self._engine.pool.logger = self._original_logger
            self._entries.clear()
            self._closed = True

    def _admit(self, scope: _Checkout, deadline: float) -> None:
        with self._lock:
            if (
                self._stopped
                or scope.failed
                or scope.rejected
                or not scope.active
                or self._clock() >= deadline
            ):
                raise RootReadError("ROOT_READ_STOPPED_OR_EXPIRED")

    def _execute(
        self,
        connection: Connection,
        sql: str,
        deadline: float,
        cap: int = 1,
        parameters: tuple[object, ...] | Mapping[str, object] = (),
    ) -> Rows:
        scope = self._current.get()
        try:
            return self._produce(connection, sql, deadline, cap, parameters)
        except BaseException:
            with self._lock:
                if scope is not None:
                    scope.rejected = True
            raise RootReadError() from None

    def _produce(
        self,
        connection: Connection,
        sql: str,
        deadline: float,
        cap: int = 1,
        parameters: tuple[object, ...] | Mapping[str, object] = (),
    ) -> Rows:
        scope = self._current.get()
        if scope is None:
            raise RootReadError("ROOT_READ_NOT_ADMITTED")
        # One producer plus <=2 diagnostic commands per qualified hook. Reserve
        # 48 cleanup commands and 16 pinned isolation/rollback commands out of256.
        scope.commands += 3
        if scope.commands > (240 if scope.cleaning else 192):
            raise RootReadError("ROOT_READ_STATEMENT_BOUND")
        if self._clock() >= deadline or connection.invalidated:
            raise RootReadError("ROOT_READ_EXPIRED_OR_INVALIDATED")
        result = connection.exec_driver_sql(sql, parameters)
        try:
            rows = (
                tuple(MappingProxyType(dict(row)) for row in result.mappings().fetchmany(cap + 1))
                if result.returns_rows
                else ()
            )
        finally:
            result.close()
        if scope.failed:
            raise RootReadError("ROOT_READ_FAILED")
        self._diagnostics(connection)
        if scope.failed or len(rows) > cap or self._clock() >= deadline:
            raise RootReadError("ROOT_READ_RESULT_BOUND")
        return rows

    def _verify(self, connection: Connection, deadline: float) -> None:
        rows = self._execute(connection, BASELINE_SQL, deadline)
        if len(rows) != 1 or dict(rows[0]) != self._baseline:
            raise RootReadError("ROOT_READ_SESSION_BASELINE")

    def entry_rr(self, read: Callable[[RootReadSession], T], *, timeout: float = 3) -> T:
        return self._run("REPEATABLE READ", read, timeout)

    def read_exit_rr(self, read: Callable[[RootReadSession], T], *, timeout: float = 3) -> T:
        return self._run("REPEATABLE READ", read, timeout)

    def final_rc(self, read: Callable[[RootReadSession], T], *, timeout: float = 3) -> T:
        return self._run("READ COMMITTED", read, timeout)

    def _run(self, isolation: str, read: Callable[[RootReadSession], T], timeout: float) -> T:
        if not isfinite(timeout) or not 0 < timeout <= 3:
            raise RootReadError("ROOT_READ_TIME_BOUND")
        with self._lock:
            if self._stopped or self._owned:
                raise RootReadError("ROOT_READ_NOT_ADMITTED")
            self._generation += 1
            scope = _Checkout(self._generation)
            self._owned.append(scope)  # BEFORE engine.connect, including lost acknowledgement
        token = self._current.set(scope)
        connection = None
        primary: BaseException | None = None
        consumer: BaseException | None = None
        restored = False
        mutated = False
        qualified = False
        try:
            deadline = self._clock() + timeout
            self._admit(scope, deadline)
            connection = self._engine.connect()
            scope.wrapper = connection
            if (
                scope.raw is None
                or connection.invalidated
                or scope.failed
                or self._engine.dialect.server_version_info is None
                or self._engine.dialect.server_version_info[:2] != (8, 4)
            ):
                raise RootReadError("ROOT_READ_CHECKOUT_UNCERTAIN")
            self._admit(scope, deadline)
            self._verify(connection, deadline)
            qualified = True
            connection.rollback()
            self._admit(scope, deadline)
            mutated = True  # BEFORE isolation/SET acknowledgement
            connection.execution_options(isolation_level=isolation)
            self._execute(connection, "SET SESSION group_concat_max_len=262144", deadline)
            connection.rollback()
            connection.begin()  # pinned mysql+pymysql logical begin only
            self._execute(
                connection,
                "START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY"
                if isolation == "REPEATABLE READ"
                else "START TRANSACTION READ ONLY",
                deadline,
            )
            self._admit(scope, deadline)
            try:
                value = read(RootReadSession(self, scope, connection, deadline))
            except BaseException as error:
                if not isinstance(error, _ReadPortFailure):
                    consumer = error
                raise
            self._admit(scope, deadline)
        except BaseException as error:
            primary = error
            if consumer is None:
                scope.rejected = True
        finally:
            scope.cleaning = True
            cleanup_deadline = self._clock() + 2
            if connection is not None:
                try:
                    if connection.invalidated or scope.failed:
                        raise RootReadError()
                    if not qualified:
                        raise RootReadError("ROOT_READ_UNQUALIFIED")
                    connection.rollback()
                    if mutated:
                        self._execute(
                            connection,
                            f"SET SESSION group_concat_max_len={self._baseline['concat_limit']}",
                            cleanup_deadline,
                        )
                        connection.rollback()
                        connection.execution_options(isolation_level="READ COMMITTED")
                    if mutated:
                        self._verify(connection, cleanup_deadline)
                    connection.rollback()
                    restored = True
                except BaseException:
                    scope.failed = True
                    try:
                        connection.invalidate()
                    except BaseException:
                        pass
                try:
                    connection.close()
                    scope.close_returned = True
                except BaseException:
                    scope.failed = True
            clean = (
                restored
                and scope.close_returned
                and not scope.failed
                and not scope.detached
                and scope.reset == 1
                and scope.checkin == 1
            )
            with self._lock:
                scope.active = False
                if clean or _discarded(scope):
                    self._owned.remove(scope)
                    if scope.entry is not None and self._entries.get(id(scope.entry)) is scope:
                        del self._entries[id(scope.entry)]
                if not clean or scope.rejected:
                    self._stopped = True
            self._current.reset(token)
        if consumer is not None:
            if not clean or scope.rejected:
                try:
                    BaseException.add_note(
                        consumer,
                        "ROOT_READ_CLEANUP_FAILED" if not clean else "ROOT_READ_OBSERVATION_FAILED",
                    )
                except BaseException:
                    pass
            raise consumer
        if primary is not None or not clean or scope.rejected:
            raise RootReadError("ROOT_READ_FAILED") from None
        return value
