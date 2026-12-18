"""Inactive B003 actual-library tests: fake MySQL DBAPI only, no server."""

from pathlib import Path

import pytest
from sqlalchemy import event

from tests.helpers.root_read_dbapi import BASELINE, fake_engine


@pytest.fixture(autouse=True)
def forbid_live_driver(monkeypatch):
    import pymysql

    def forbidden(*args, **kwargs):
        pytest.fail("live DBAPI connect is forbidden")

    monkeypatch.setattr(pymysql, "connect", forbidden)
    monkeypatch.setattr(pymysql.connections.Connection, "connect", forbidden)


def api():
    path = Path("src/cardbi/local_validation/dashboard/root_read_sessions.py")
    assert path.exists(), "B003 inactive session adapter is not implemented"
    from cardbi.local_validation.dashboard.root_read_sessions import RootReadSessions, RootReadError

    return RootReadSessions, RootReadError


@pytest.fixture
def environment():
    engine, handles = fake_engine()
    cls, error = api()
    sessions = cls(engine, baseline=BASELINE)
    yield sessions, error, engine, handles
    for raw in handles:
        raw.fault = ""
        raw.late = False
        raw.open = False
    sessions.request_stop()
    sessions.close()
    engine.dispose()  # host/test owns engine, never the component


def test_constructor_inert_and_rr_exit_rc_fresh_calls(environment):
    sessions, _, engine, handles = environment
    assert handles == []
    for method in (sessions.entry_rr, sessions.read_exit_rr, sessions.final_rc):
        assert method(lambda read: read.execute("SELECT 1", max_rows=1)[0]["value"]) == 1
    assert len(handles) == 1  # same socket, distinct explicit START transactions
    assert handles[0].starts == [
        "START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY",
        "START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY",
        "START TRANSACTION READ ONLY",
    ]
    assert handles[0].session == BASELINE


@pytest.mark.parametrize(
    "mode",
    ["rollback", "finalizer", "checkin_before", "checkin_after", "physical_close", "unknown_close"],
)
def test_library_faults_reject_even_nonthrowing_close(environment, mode):
    sessions, error, engine, handles = environment

    def fault(*_):
        raise RuntimeError("SECRET_CHECKIN")

    if mode == "checkin_before":
        event.listen(engine.pool, "checkin", fault, insert=True)
    if mode == "checkin_after":
        event.listen(engine.pool, "checkin", fault)

    def consume(read):
        raw = handles[0]
        raw.fault = mode
        # Set after the explicit restore/rollback, using a final diagnostic hook below.
        return read.execute("SELECT 1", max_rows=1)

    # Faults are armed after explicit restore, before default pool rollback.
    event.listen(engine.pool, "reset", lambda *_: setattr(handles[0], "late", True))
    try:
        with pytest.raises(error):
            sessions.entry_rr(consume)
        if mode in (
            "physical_close",
            "unknown_close",
            "finalizer",
            "checkin_before",
            "checkin_after",
        ):
            with pytest.raises(error, match="PENDING"):
                sessions.close()
    finally:
        if mode.startswith("checkin"):
            event.remove(engine.pool, "checkin", fault)


def test_consumer_error_identity_stop_and_no_dispose(environment, monkeypatch):
    sessions, error, engine, handles = environment
    monkeypatch.setattr(engine, "dispose", lambda: pytest.fail("component disposed shared engine"))
    original = RuntimeError("CONSUMER_PRIVATE")

    def consume(read):
        sessions.request_stop()
        with pytest.raises(error, match="PENDING"):
            sessions.close()
        raise original

    with pytest.raises(RuntimeError) as caught:
        sessions.entry_rr(consume)
    assert caught.value is original
    with pytest.raises(error):
        sessions.final_rc(lambda _: None)
    sessions.close()
    monkeypatch.undo()


def test_warning_and_row_sentinel_reject(environment):
    sessions, error, _, handles = environment

    def overflow(read):
        handles[0].row_count = 2
        return read.execute("SELECT 1", max_rows=1)

    with pytest.raises(error):
        sessions.entry_rr(overflow)


def test_read_port_expires_and_reentrant_admission_is_refused(environment):
    sessions, error, _, handles = environment
    saved = []

    def consume(read):
        saved.append(read)
        with pytest.raises(error, match="NOT_ADMITTED"):
            sessions.final_rc(lambda _: None)
        return read.execute("SELECT 1", max_rows=1)

    sessions.entry_rr(consume)
    before = list(handles[0].commands)
    with pytest.raises(error):
        saved[0].execute("SELECT 1", max_rows=1)
    assert handles[0].commands == before


def test_warning_rejects_before_materialized_value_and_discard_is_not_success(environment):
    sessions, error, _, handles = environment

    def consume(read):
        handles[0].warnings = 1
        return read.execute("SELECT 1", max_rows=1)

    with pytest.raises(error):
        sessions.entry_rr(consume)
    assert handles[0].open is False
    with pytest.raises(error):
        sessions.entry_rr(lambda _: "must not return")


def test_pool_fault_logger_scrubs_driver_exception_text(environment, caplog):
    sessions, error, engine, handles = environment
    event.listen(engine.pool, "reset", lambda *_: setattr(handles[0], "late", True))

    def consume(read):
        handles[0].fault = "rollback"
        return read.execute("SELECT 1", max_rows=1)

    with pytest.raises(error):
        sessions.entry_rr(consume)
    assert "ROOT_READ_POOL_EVENT" in caplog.text
    assert "SECRET" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_request_stop_and_close_never_issue_sql_or_connect(environment):
    sessions, error, _, handles = environment
    sessions.request_stop()
    sessions.close(timeout=0)
    sessions.close(timeout=0)
    assert handles == []
    with pytest.raises(error):
        sessions.entry_rr(lambda _: None)
    assert handles == []


def test_restore_failure_preserves_consumer_error_and_retains_actual_handle(environment):
    sessions, error, _, handles = environment
    original = RuntimeError("PRIVATE_CONSUMER")

    def consume(read):
        handles[0].session["timezone"] = "unsafe"
        handles[0].fault = "physical_close"
        raise original

    with pytest.raises(RuntimeError) as caught:
        sessions.entry_rr(consume)
    assert caught.value is original
    assert "ROOT_READ_CLEANUP_FAILED" in original.__notes__
    commands = list(handles[0].commands)
    with pytest.raises(error, match="PENDING"):
        sessions.close(timeout=0)
    assert handles[0].commands == commands
    handles[0].fault = ""
    handles[0].close()  # explicit fake host acknowledgement, not component retry
    sessions.close(timeout=0)


def test_session_diagnostic_hook_runs_immediately_after_each_producer():
    engine, handles = fake_engine()
    cls, _ = api()
    seen = []

    def diagnostic(connection):
        seen.append(handles[0].commands[-1])

    sessions = cls(engine, baseline=BASELINE, diagnostics=diagnostic)
    try:
        sessions.entry_rr(lambda read: read.execute("SELECT 1", max_rows=1))
        assert seen == [
            next(sql for sql in seen if "ROOT_READ_BASELINE" in sql),
            "SET SESSION group_concat_max_len=262144",
            "START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY",
            "SELECT 1",
            "SET SESSION group_concat_max_len=1024",
            next(sql for sql in seen if "ROOT_READ_BASELINE" in sql),
        ]
    finally:
        sessions.close()
        engine.dispose()


def test_baseline_mismatch_rejects_before_consumer(environment):
    sessions, error, engine, handles = environment
    event.listen(engine.pool, "connect", lambda raw, _: raw.session.update(timezone="unsafe"))
    with pytest.raises(error):
        sessions.entry_rr(lambda _: pytest.fail("unsafe session reached consumer"))
    assert handles[0].open is False


def test_lost_connect_ack_retains_original_checkout_without_reacquisition(environment):
    sessions, error, engine, handles = environment

    def lost_ack(connection):
        raise RuntimeError("SECRET_CONNECT_ACK")

    event.listen(engine, "engine_connect", lost_ack)
    try:
        with pytest.raises(error):
            sessions.entry_rr(lambda _: pytest.fail("lost ACK admitted"))
        assert len(handles) == 1 and handles[0].open is True
        with pytest.raises(error, match="PENDING"):
            sessions.close()
        assert len(handles) == 1
    finally:
        event.remove(engine, "engine_connect", lost_ack)
        handles[0].close()


def test_soft_invalidation_is_sticky_and_rejects_value(environment):
    sessions, error, engine, handles = environment
    entries = []
    event.listen(engine.pool, "checkout", lambda raw, entry, proxy: entries.append(entry))

    def consume(read):
        entries[0].invalidate(soft=True)
        return "must not return"

    with pytest.raises(error):
        sessions.entry_rr(consume)
    with pytest.raises(error):
        sessions.final_rc(lambda _: None)
    assert len(handles) == 1


def test_producing_statement_budget_cannot_busy_loop(environment):
    sessions, error, _, handles = environment

    def consume(read):
        for _ in range(257):
            read.execute("SELECT 1", max_rows=1)
        return "must not return"

    with pytest.raises(error):
        sessions.entry_rr(consume)
    assert sum(sql == "SELECT 1" for sql in handles[0].commands) < 192


def test_stop_during_checkout_admits_no_baseline_or_start_sql(environment):
    sessions, error, engine, handles = environment
    event.listen(engine, "engine_connect", lambda connection: sessions.request_stop())
    with pytest.raises(error):
        sessions.entry_rr(lambda _: pytest.fail("stopped acquisition reached consumer"))
    assert handles[0].commands == []


def test_detach_is_not_clean_return(environment):
    sessions, error, engine, handles = environment
    saved = []
    event.listen(engine, "engine_connect", lambda connection: saved.append(connection))

    def consume(read):
        saved[0].detach()
        return "must not return"

    with pytest.raises(error):
        sessions.entry_rr(consume)
    assert len(handles) == 1


def test_hook_registration_failure_is_safe_and_restores_logger(monkeypatch):
    engine, handles = fake_engine()
    cls, error = api()
    logger = engine.pool.logger
    actual_listen = event.listen

    def broken(target, name, callback):
        if name == "reset":
            raise RuntimeError("SECRET_EVENT")
        actual_listen(target, name, callback)

    monkeypatch.setattr(event, "listen", broken)
    with pytest.raises(error, match="^ROOT_READ_EVENT_REGISTRATION$"):
        cls(engine, baseline=BASELINE)
    assert engine.pool.logger is logger and handles == []


def test_consumer_precedence_does_not_dispatch_exception_add_note(environment):
    sessions, error, _, handles = environment

    class Consumer(RuntimeError):
        def add_note(self, note):
            raise AssertionError("arbitrary method must not replace consumer")

    original = Consumer("PRIVATE_CONSUMER")

    def consume(read):
        handles[0].session["timezone"] = "unsafe"
        raise original

    with pytest.raises(Consumer) as caught:
        sessions.entry_rr(consume)
    assert caught.value is original


def test_expiry_after_consumer_never_releases_value():
    engine, handles = fake_engine()
    cls, error = api()
    now = [0.0]
    sessions = cls(engine, baseline=BASELINE, clock=lambda: now[0])

    def consume(read):
        read.execute("SELECT 1", max_rows=1)
        now[0] = 4.0
        return "expired private value"

    try:
        with pytest.raises(error):
            sessions.entry_rr(consume)
        assert handles[0].session == BASELINE
    finally:
        sessions.close()
        engine.dispose()


def test_unknown_server_version_cannot_reach_consumer(environment):
    sessions, error, engine, handles = environment
    engine.dialect.server_version_info = None
    with pytest.raises(error):
        sessions.entry_rr(lambda _: pytest.fail("unknown MySQL version accepted"))
    assert handles[0].commands == []


def test_unexpected_generation_cannot_erase_original_raw_ownership(environment):
    from tests.helpers.root_read_dbapi import FakeDBAPI

    sessions, error, engine, handles = environment
    extra = FakeDBAPI()
    extra.close()

    def consume(read):
        # Metadata fault only: simulate a second generation observed in the same
        # acquisition context; no second connect or physical resource is created.
        handles[0].fault = "physical_close"
        engine.pool.dispatch.connect(extra, object())
        return None

    with pytest.raises(error):
        sessions.entry_rr(consume)
    assert handles[0].open is True
    with pytest.raises(error, match="PENDING"):
        sessions.close()


@pytest.mark.parametrize("failure", ["overflow", "statements", "diagnostic", "driver", "query"])
def test_caught_internal_read_failure_cannot_release_value(environment, monkeypatch, failure):
    import pymysql

    sessions, error, _, handles = environment
    from tests.helpers.root_read_dbapi import Cursor

    original = Cursor.execute

    def diagnostic_failure(cursor, sql, params=None):
        if failure == "driver" and sql == "SELECT 1":
            raise pymysql.err.ProgrammingError(1064, "PRIVATE_DRIVER")
        if (
            failure == "diagnostic"
            and sql == "SHOW COUNT(*) WARNINGS"
            and cursor.db.commands[-1] == "SELECT 1"
        ):
            raise RuntimeError("PRIVATE_DIAGNOSTIC")
        return original(cursor, sql, params)

    monkeypatch.setattr(Cursor, "execute", diagnostic_failure)

    def consume(read):
        try:
            if failure == "overflow":
                handles[0].row_count = 2
            for _ in range(257 if failure == "statements" else 1):
                read.execute(
                    "DELETE FROM forbidden" if failure == "query" else "SELECT 1", max_rows=1
                )
        except Exception:
            handles[0].row_count = 1
        return "VALUE_AFTER_INTERNAL_FAILURE"

    with pytest.raises(error):
        sessions.entry_rr(consume)
    assert handles[0].session == BASELINE
    assert handles[0].open is True  # clean pool return cannot redeem failed observation


@pytest.mark.parametrize("kind", ["driver", "runtime"])
def test_body_execution_error_is_safe_not_a_consumer_error(environment, monkeypatch, kind):
    import pymysql
    import traceback
    from tests.helpers.root_read_dbapi import Cursor

    sessions, error, _, _ = environment
    original = Cursor.execute

    def fail(cursor, sql, params=None):
        if sql == "SELECT 1":
            if kind == "driver":
                raise pymysql.err.ProgrammingError(1064, "SYNTHETIC_PRIVATE_DRIVER_TEXT")
            raise RuntimeError("SYNTHETIC_PRIVATE_DRIVER_TEXT")
        return original(cursor, sql, params)

    monkeypatch.setattr(Cursor, "execute", fail)
    with pytest.raises(error) as caught:
        sessions.entry_rr(lambda read: read.execute("SELECT 1", max_rows=1))
    assert str(caught.value) == "ROOT_READ_FAILED"
    assert "SYNTHETIC_PRIVATE_DRIVER_TEXT" not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize("stage", ["fetch", "close"])
def test_materialization_and_swallowed_cursor_close_fail_closed(
    environment, monkeypatch, caplog, stage
):
    from tests.helpers.root_read_dbapi import Cursor

    sessions, error, _, _ = environment
    method = "fetchmany" if stage == "fetch" else "close"
    original = getattr(Cursor, method)

    def fail(cursor, *args):
        if cursor.db.commands[-1] == "SELECT 1":
            raise RuntimeError("SYNTHETIC_PRIVATE_CURSOR_TEXT")
        return original(cursor, *args)

    monkeypatch.setattr(Cursor, method, fail)
    with pytest.raises(error) as caught:
        sessions.entry_rr(lambda read: read.execute("SELECT 1", max_rows=1))
    assert str(caught.value) == "ROOT_READ_FAILED"
    assert "SYNTHETIC_PRIVATE_CURSOR_TEXT" not in str(caught.value) + caplog.text


def test_caught_cumulative_row_failure_is_sticky(environment):
    sessions, error, _, handles = environment

    def consume(read):
        handles[0].row_count = 50001
        try:
            read.execute("SELECT 1", max_rows=50001)
            read.execute("SELECT 1", max_rows=50001)
        except error:
            handles[0].row_count = 1
        return "partial rows must not escape"

    with pytest.raises(error):
        sessions.entry_rr(consume)


def test_trusted_diagnostic_hook_exception_is_safe_and_sticky():
    import traceback

    engine, handles = fake_engine()
    cls, error = api()

    def diagnostics(connection):
        if handles[0].commands[-1] == "SELECT 1":
            raise RuntimeError("SYNTHETIC_PRIVATE_HOOK")

    sessions = cls(engine, baseline=BASELINE, diagnostics=diagnostics)
    try:
        with pytest.raises(error) as caught:
            sessions.entry_rr(lambda read: read.execute("SELECT 1", max_rows=1))
        assert str(caught.value) == "ROOT_READ_FAILED"
        assert "SYNTHETIC_PRIVATE_HOOK" not in "".join(traceback.format_exception(caught.value))
        with pytest.raises(error):
            sessions.entry_rr(lambda _: "must not retry")
    finally:
        sessions.close()
        engine.dispose()


def test_true_consumer_exception_after_caught_port_failure_keeps_identity(environment):
    sessions, error, _, handles = environment
    original = RuntimeError("PRIVATE_CONSUMER")

    def consume(read):
        handles[0].row_count = 2
        try:
            read.execute("SELECT 1", max_rows=1)
        except error:
            raise original

    with pytest.raises(RuntimeError) as caught:
        sessions.entry_rr(consume)
    assert caught.value is original
    assert "ROOT_READ_OBSERVATION_FAILED" in original.__notes__


@pytest.mark.parametrize("stage", ["baseline", "start", "restore"])
def test_setup_start_and_restore_faults_are_safe_and_cannot_release_value(
    environment, monkeypatch, stage
):
    import traceback
    from tests.helpers.root_read_dbapi import Cursor

    sessions, error, _, handles = environment
    original = Cursor.execute
    consumer_calls = []

    def fail(cursor, sql, params=None):
        bad = (
            (stage == "baseline" and "ROOT_READ_BASELINE" in sql)
            or (stage == "start" and sql.startswith("START TRANSACTION"))
            or (stage == "restore" and sql == "SET SESSION group_concat_max_len=1024")
        )
        if bad:
            raise RuntimeError("SYNTHETIC_PRIVATE_SETUP")
        return original(cursor, sql, params)

    def consume(read):
        consumer_calls.append(True)
        return read.execute("SELECT 1", max_rows=1)

    monkeypatch.setattr(Cursor, "execute", fail)
    with pytest.raises(error) as caught:
        sessions.entry_rr(consume)
    assert consumer_calls == ([True] if stage == "restore" else [])
    assert str(caught.value) == "ROOT_READ_FAILED"
    assert "SYNTHETIC_PRIVATE_SETUP" not in "".join(traceback.format_exception(caught.value))
    with pytest.raises(error):
        sessions.final_rc(lambda _: "must not retry")
