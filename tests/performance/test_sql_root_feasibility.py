"""Offline only: no Engine connection or native feasibility execution."""

from datetime import UTC, date, datetime
from contextlib import nullcontext
from decimal import Decimal, Context, Inexact, localcontext
from hashlib import sha256
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool

PATH = Path(__file__).resolve().parents[2] / (
    ".superpowers/sdd/2026-10-26-sample-dashboard/sql-root-feasibility.py"
)


def valid_session():
    return {
        "db": "cardbi_test",
        "cap": 1024,
        "charset": "utf8mb4",
        "server_version": "8.4.7",
        "actual_user": "root@localhost",
        "actual_role": "NONE",
        "time_zone": "+00:00",
        "sql_mode": "STRICT_TRANS_TABLES,NO_ZERO_DATE",
        "max_error_count": 64,
        "foreign_key_checks": 1,
    }


@pytest.fixture
def probe(monkeypatch):
    monkeypatch.setattr(Engine, "connect", lambda *a, **k: pytest.fail("native SQL forbidden"))
    assert PATH.exists(), "prepare-only experiment missing"
    spec = importlib.util.spec_from_file_location("prepared_sql_root_feasibility", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_import_and_run_block_before_any_engine_access(probe, monkeypatch):
    # Parent may open literal execution; this test exercises the closed guard explicitly.
    monkeypatch.setattr(probe, "BLOCKED", True)
    with pytest.raises(RuntimeError, match="STAGE_B_BLOCKED"):
        probe.run(object())
    with pytest.raises(RuntimeError, match="STAGE_B_BLOCKED"):
        probe.execute(object(), "session", {})


def test_nonconsumption_uses_cast_not_deprecated_binary_operator(probe):
    sql, keys = probe.STATEMENTS["sum_ineligible"]
    assert "CAST(kind AS BINARY)=CAST(:eligible AS BINARY)" in sql
    assert "BINARY kind" not in sql and "BINARY :eligible" not in sql
    assert set(keys) == {"a", "b", "kind", "eligible"}


def test_failed_case_mode_runs_only_the_failed_literal(probe, monkeypatch):
    calls = []

    def attempt(connection, name, arguments):
        calls.append(name)
        return (
            {"total": Decimal("0.00"), "rows_n": 2, "nonnull_n": 2, "result_metadata": []},
            [],
            None,
            False,
        )

    monkeypatch.setattr(probe, "attempt", attempt)
    cases = probe._literal_body(object(), failed_case="sum_nonconsumption")
    assert calls == ["sum_ineligible"]
    assert len(cases) == 1 and cases[0]["case"] == "sum_nonconsumption" and cases[0]["pass"]


def test_failed_case_selector_is_closed_before_engine_access(probe, monkeypatch):
    monkeypatch.setattr(probe, "BLOCKED", False)
    for name in ("sum_normal", "all", "sum_nonconsumption;SELECT", ""):
        with pytest.raises(ValueError, match="FAILED_CASE_NOT_ALLOWED"):
            probe.run(object(), failed_case=name)


def test_other_statement_texts_are_unchanged(probe):
    unchanged = tuple((k, v) for k, v in probe.STATEMENTS.items() if k != "sum_ineligible")
    assert sha256(repr(unchanged).encode()).hexdigest() == (
        "bcfa4a5b5705fcca6d0c174597d5b04ee13b46cc72e9d6fff981547b562ba457"
    )


def test_failed_case_keeps_diagnostic_rejection(probe, monkeypatch):
    monkeypatch.setattr(
        probe,
        "attempt",
        lambda *args: (
            {"total": Decimal("0.00"), "rows_n": 2, "nonnull_n": 2, "result_metadata": []},
            [1287],
            None,
            False,
        ),
    )
    assert probe._literal_body(object(), failed_case="sum_nonconsumption")[0]["pass"] is False


def test_run_failed_case_skips_other_expressions_but_keeps_cleanup(probe, monkeypatch):
    monkeypatch.setattr(probe, "BLOCKED", False)
    monkeypatch.setattr(probe, "validate_engine", lambda engine: None)
    calls = []
    result = SimpleNamespace()
    result.mappings = lambda: result
    result.one = valid_session
    result.fetchall = lambda: []

    def execute(connection, name, arguments):
        calls.append(name)
        return result

    def body(connection, *, failed_case):
        assert failed_case == "sum_nonconsumption"
        return [{"case": failed_case, "pass": True}]

    monkeypatch.setattr(probe, "execute", execute)
    monkeypatch.setattr(probe, "_literal_body", body)
    report = probe.run(
        SimpleNamespace(connect=lambda: nullcontext(object())), failed_case="sum_nonconsumption"
    )
    assert report["case_mode"] == "sum_nonconsumption" and len(report["cases"]) == 1
    assert report["session_restored"] and report["inventory_unchanged"] and report["pass"]
    assert calls == ["session", "tables", "columns", "set_concat", "session", "tables", "columns"]


def test_typed_frames_preserve_bytes_and_canonical_money(probe):
    assert probe.frame("S", "e\u0301 ".encode()) == b"S0000000000000004e\xcc\x81 "
    assert probe.encode_value(None) == b"N0000000000000000"
    assert probe.encode_value(date(2026, 10, 27)).endswith(b"2026-10-27")
    assert probe.encode_value(datetime(2026, 10, 27, 1, 2, 3, 123456, UTC)).endswith(
        b"2026-10-27T01:02:03.123456Z"
    )
    maximum = Decimal("9" * 63 + ".99")
    with localcontext(Context(prec=2, traps=[Inexact])):
        assert probe.encode_value(maximum).endswith(str(maximum).encode())
        assert probe.encode_value(Decimal("-0.00")) == probe.encode_value(Decimal("0.00"))
    for bad in (Decimal("NaN"), Decimal("0.001"), Decimal("1E63"), Decimal("-1.00")):
        with pytest.raises(ValueError):
            probe.encode_value(bad)


def test_statement_and_argument_allowlist_fail_before_execution(probe, monkeypatch):
    monkeypatch.setattr(probe, "BLOCKED", False)
    for name, args in (
        ("DROP TABLE x", {}),
        ("session", {"extra": 1}),
        ("set_concat", {"cap": "64; DROP TABLE x"}),
    ):
        with pytest.raises(ValueError):
            probe.execute(object(), name, args)
    assert all("local_dashboard" not in sql.lower() for sql, _ in probe.STATEMENTS.values())
    assert all(
        not sql.lstrip().upper().startswith(("CREATE", "DROP", "ALTER", "GRANT"))
        for sql, _ in probe.STATEMENTS.values()
    )


def test_exact_engine_target_and_quiet_nullpool(probe):
    engine = create_engine(
        "mysql+pymysql://root@127.0.0.1:3307/cardbi_test",
        poolclass=NullPool,
        hide_parameters=True,
        echo=False,
    )
    try:
        probe.validate_engine(engine)
        for key, bad in (("port", 3306), ("database", "cardbi"), ("username", "worker")):
            original = engine.url
            engine.url = original.set(**{key: bad})
            with pytest.raises(ValueError):
                probe.validate_engine(engine)
            engine.url = original
    finally:
        engine.dispose()


def test_concat_rejects_complete_leaf_prefix_and_warnings(probe):
    good = {
        "rows_n": 3,
        "nonnull_n": 3,
        "byte_length": 192,
        "payload": b"a" * 64 + b"b" * 64 + b"c" * 64,
    }
    assert probe.concat_valid(good, [])
    assert not probe.concat_valid(dict(good, byte_length=64, payload=b"a" * 64), [])
    assert not probe.concat_valid(dict(good, nonnull_n=2), [])
    assert not probe.concat_valid(good, [1260])
    prefix = dict(good, byte_length=64, payload=b"a" * 64)
    assert probe.concat_truncated(prefix, [1260])
    assert not probe.concat_truncated(prefix, [])
    assert not probe.concat_truncated(dict(prefix, rows_n=2), [1260])


def test_diagnostics_expose_only_numeric_codes(probe):
    assert probe.warning_codes([("Warning", 1260, "discard sensitive diagnostic text")]) == [1260]


@pytest.mark.parametrize(
    "field,bad",
    [
        ("actual_user", "worker@localhost"),
        ("actual_user", "root@"),
        ("server_version", "8.0.40"),
        ("server_version", "8.4.bad"),
        ("max_error_count", 0),
        ("max_error_count", 16),
        ("max_error_count", "64"),
        ("actual_role", "`administrator`@`%`"),
        ("time_zone", "SYSTEM"),
        ("sql_mode", "NO_ZERO_DATE"),
        ("charset", "utf8mb3"),
        ("foreign_key_checks", 0),
    ],
)
def test_actual_session_validation_fails_closed(probe, field, bad):
    with pytest.raises(ValueError, match="SESSION_REQUIREMENTS_INVALID"):
        probe.validate_session(dict(valid_session(), **{field: bad}))


def test_session_statement_and_safe_output(probe):
    sql, arguments = probe.STATEMENTS["session"]
    for expression in (
        "VERSION()",
        "CURRENT_USER()",
        "CURRENT_ROLE()",
        "@@session.time_zone",
        "@@session.sql_mode",
        "@@session.max_error_count",
    ):
        assert expression in sql
    assert arguments == ()
    safe = probe.validate_session(valid_session())
    assert safe["server_version"] == "8.4.7"
    assert safe["actual_root"] is True and safe["diagnostic_capacity"] is True
    assert "localhost" not in str(safe) and "root@" not in str(safe)


@pytest.mark.parametrize(
    "field,bad",
    [
        ("actual_user", "worker@localhost"),
        ("server_version", "8.0.40"),
        ("max_error_count", 0),
    ],
)
def test_run_rejects_actual_session_before_body_or_inventory(probe, monkeypatch, field, bad):
    monkeypatch.setattr(probe, "BLOCKED", False)
    monkeypatch.setattr(probe, "validate_engine", lambda engine: None)
    calls = []
    result = SimpleNamespace()
    result.mappings = lambda: result
    result.one = lambda: dict(valid_session(), **{field: bad})

    def execute(connection, name, arguments):
        calls.append(name)
        return result

    monkeypatch.setattr(probe, "execute", execute)
    with pytest.raises(ValueError, match="SESSION_REQUIREMENTS_INVALID"):
        probe.run(SimpleNamespace(connect=lambda: nullcontext(object())))
    assert calls == ["session"]


@pytest.mark.parametrize("failure", ["body", "reset", "tuple_drift"])
def test_body_failure_still_restores_session_checks_inventory_and_hides_text(
    probe, monkeypatch, failure
):
    monkeypatch.setattr(probe, "BLOCKED", False)
    monkeypatch.setattr(probe, "validate_engine", lambda engine: None)
    calls = []
    state = valid_session()

    class Result:
        def mappings(self):
            return self

        def one(self):
            return dict(state)

        def fetchall(self):
            return []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            calls.append("closed")

        def invalidate(self):
            calls.append("invalidated")

    class Parent:
        def connect(self):
            return Connection()

    def execute(connection, name, arguments):
        calls.append(name)
        if name == "set_concat":
            if failure == "reset":
                raise RuntimeError("discard reset diagnostic")
            state["cap"] = arguments["cap"]
        return Result()

    def body(connection):
        state["cap"] = 64
        if failure == "tuple_drift":
            state["sql_mode"] += ",ANSI_QUOTES"
        raise RuntimeError("discard diagnostic body text")

    monkeypatch.setattr(probe, "execute", execute)
    monkeypatch.setattr(probe, "_literal_body", body)
    if failure != "body":
        with pytest.raises(RuntimeError, match="^RESTORE_OR_INVENTORY_FAILED$"):
            probe.run(Parent())
        assert "invalidated" in calls and calls[-1] == "closed"
        return
    report = probe.run(Parent())
    assert report["pass"] is False
    assert report["session_restored"] and report["inventory_unchanged"]
    assert state["cap"] == 1024 and calls[-1] == "closed"
    assert "discard" not in str(report)
