"""Build the real graph with fresh fake paths; never start or qualify it."""

from importlib import import_module
from types import SimpleNamespace

import pytest

from sqlalchemy.engine import Engine

from tests.helpers.local_validation import principal
from tests.unit.local_validation.test_storage import synthetic_settings


def test_composed_new_run_reaches_source_once_when_no_retained_file(tmp_path, monkeypatch):
    from datetime import date
    from cardbi.local_validation.cli import build_worker
    from cardbi.local_validation.dashboard.local_runs import worker as module
    from tests.unit.local_validation.test_run_worker import Repo
    from tests.unit.local_validation.test_run_report import unit
    monkeypatch.setattr(Engine, 'connect', lambda *a, **k: pytest.fail('unexpected SQL'))
    runtime = build_worker(synthetic_settings(tmp_path), principal(), 'synthetic-worker', dashboard=True)
    pump = next(owner for owner in runtime.shutdown_owners if isinstance(owner, module.LocalRunPump))
    repo, calls = Repo(), []
    pump.repo = repo
    # Use the actual composed query port, with a source-free coverage response.
    monkeypatch.setattr(pump.legacy, 'coverage', lambda *a: SimpleNamespace(units=(
        SimpleNamespace(state=SimpleNamespace(value='missing'), attempt_id=None),)))
    monkeypatch.setattr(module, 'reusable_unit', lambda *a, **k: None)
    def source(*a, **k):
        calls.append('source')
        return unit(date(2026, 11, 1), 'synthetic-one', '100570000001')
    monkeypatch.setattr(module, 'collect_unit', source)
    monkeypatch.setattr(module, 'write_run_report', lambda *a, **k: 'e' * 64)
    try:
        pump.process(repo.run)
        assert calls == ['source']
        assert repo.run['state'] == 'ready'
    finally:
        runtime.close()


def test_dashboard_worker_graph_is_inert_and_separates_engine_capacity(tmp_path, monkeypatch):
    cli = import_module("cardbi.local_validation.cli")
    module = import_module("cardbi.local_validation.dashboard.runtime_worker")
    monkeypatch.setattr(
        Engine, "connect", lambda *a, **k: (_ for _ in ()).throw(AssertionError("SQL"))
    )
    monkeypatch.setattr(
        module.DashboardQualificationWriter,
        "qualify",
        lambda *a: (_ for _ in ()).throw(AssertionError("startup")),
    )
    settings = synthetic_settings(tmp_path)
    runtime = cli.build_worker(settings, principal(), "synthetic-worker", dashboard=True)
    try:
        assert runtime.scheduler is not None
        assert runtime.scheduler.errors == ()
        assert len(runtime.engines) == 4
        assert len({id(engine) for engine in runtime.engines}) == 4
        assert {engine.url.username for engine in runtime.engines} == {"cardbi_local_worker"}
        assert [engine.pool.size() for engine in runtime.engines] == [2, 3, 2, 1]
        local_run_pump = next(owner for owner in runtime.shutdown_owners
                              if isinstance(owner, module.LocalRunPump))
        assert callable(getattr(local_run_pump.legacy, 'coverage', None))
        assert callable(getattr(local_run_pump.legacy, 'get_attempt', None))
    finally:
        runtime.close()


def test_runtime_keeps_engines_when_scheduler_or_source_has_not_stopped():
    cli = import_module("cardbi.local_validation.cli")
    calls = []

    def pending():
        raise RuntimeError("SHUTDOWN_PENDING")

    source = SimpleNamespace(close=lambda: calls.append("source"), request_stop=lambda: None)
    engine = SimpleNamespace(dispose=lambda: calls.append("dispose"))
    scheduler = SimpleNamespace(close=pending, request_stop=lambda: None)
    runtime = cli.WorkerRuntime(source, (engine,), scheduler)
    with pytest.raises(RuntimeError, match="SHUTDOWN_PENDING"):
        runtime.close()
    assert calls == ["source"]
    scheduler.close = lambda: calls.append("scheduler")
    source.close = pending
    with pytest.raises(RuntimeError, match="SHUTDOWN_PENDING"):
        runtime.close()
    assert calls == ["source", "scheduler"]
    source.close = lambda: calls.append("source")
    runtime.close()
    assert calls == ["source", "scheduler", "scheduler", "source", "dispose"]


def test_explicit_worker_flag_qualifies_before_ticks_and_closes_owned_runtime(monkeypatch):
    import sys
    from cardbi.local_validation.settings import LocalSettings

    cli = import_module("cardbi.local_validation.cli")
    marker = object()
    calls = []

    def tick(now):
        calls.append("tick")
        raise KeyboardInterrupt()

    runtime = SimpleNamespace(
        start=lambda: calls.append("start"),
        tick=tick,
        close=lambda: calls.append("close"),
        request_stop=lambda: calls.append("stop"),
    )
    monkeypatch.setattr(LocalSettings, "from_env", classmethod(lambda cls: marker))

    def build(settings, actor, worker_id, **options):
        assert settings is marker and options == {"dashboard": True}
        assert worker_id == "synthetic-worker"
        calls.append("construct")
        return runtime

    monkeypatch.setattr(cli, "build_worker", build)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "local",
            "--actor-ref",
            "admin",
            "--institution-id",
            "100570000001",
            "--worker-id",
            "synthetic-worker",
            "--dashboard",
        ],
    )
    cli.main_worker()
    assert calls == ["construct", "start", "tick", "stop", "close"]
