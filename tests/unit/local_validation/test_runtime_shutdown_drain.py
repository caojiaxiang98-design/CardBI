"""Shutdown-only host tests: fake ports, clocks and engines; no configured runtime."""

from datetime import UTC, datetime
from importlib import import_module
from types import SimpleNamespace

import pytest


def test_runtime_broadcasts_stop_and_joins_all_authorities_despite_pending():
    cli = import_module("cardbi.local_validation.cli")
    calls = []

    def pending():
        calls.append("scheduler-close")
        raise RuntimeError("synthetic-secret")

    scheduler = SimpleNamespace(request_stop=lambda: calls.append("scheduler-stop"), close=pending)
    worker = SimpleNamespace(
        request_stop=lambda: calls.append("worker-stop"), close=lambda: calls.append("worker-close")
    )
    child = SimpleNamespace(
        request_stop=lambda: calls.append("child-stop"), close=lambda: calls.append("child-close")
    )
    engine = SimpleNamespace(dispose=lambda: calls.append("dispose"))
    runtime = cli.WorkerRuntime(worker, (engine,), scheduler, shutdown_owners=(child,))
    with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING") as error:
        runtime.close()
    assert "secret" not in str(error.value)
    assert calls == [
        "scheduler-stop",
        "worker-stop",
        "child-stop",
        "scheduler-close",
        "worker-close",
        "child-close",
    ]
    scheduler.close = lambda: calls.append("scheduler-close")
    runtime.close()
    assert calls[-1] == "dispose"


def test_stop_failure_cannot_skip_other_stop_or_close_ports():
    cli = import_module("cardbi.local_validation.cli")
    calls = []

    def fail():
        calls.append("scheduler-stop")
        raise KeyboardInterrupt("secret")

    scheduler = SimpleNamespace(request_stop=fail, close=lambda: calls.append("scheduler-close"))
    worker = SimpleNamespace(
        request_stop=lambda: calls.append("worker-stop"), close=lambda: calls.append("worker-close")
    )
    runtime = cli.WorkerRuntime(
        worker, (SimpleNamespace(dispose=lambda: calls.append("dispose")),), scheduler
    )
    with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
        runtime.close()
    assert calls == ["scheduler-stop", "worker-stop", "scheduler-close", "worker-close"]


def test_drain_survives_grace_and_interrupts_without_tick_or_early_disposal():
    cli = import_module("cardbi.local_validation.cli")
    now, calls, codes = [0.0], [], []
    attempts = [0]

    def stop():
        calls.append("stop")

    def close():
        attempts[0] += 1
        if attempts[0] < 44:
            if attempts[0] % 3 == 0:
                raise KeyboardInterrupt("secret-interrupt")
            raise RuntimeError("synthetic-secret-pending")
        calls.append("dispose-confirmed")

    def wait(seconds):
        assert seconds == 0.25
        now[0] += seconds
        if now[0] in (1.0, 10.0):
            raise KeyboardInterrupt("secret-wait")

    runtime = SimpleNamespace(
        request_stop=stop,
        close=close,
        tick=lambda *a: pytest.fail("new work during drain"),
        start=lambda: pytest.fail("requalification during drain"),
    )
    cli._drain_worker(runtime, clock=lambda: now[0], wait=wait, emit=codes.append)
    assert attempts == [44] and calls[-1] == "dispose-confirmed" and now[0] >= 10
    assert codes == ["LOCAL_WORKER_SHUTDOWN_PENDING", "LOCAL_WORKER_SHUTDOWN_UNRESOLVED"]
    assert calls.count("stop") == 44


def test_narrow_stop_ports_do_not_join_or_perform_metadata_io(monkeypatch):
    from cardbi.local_validation.dashboard.worker_scheduler import Scheduler
    from cardbi.local_validation.recovery import _JobLeaseOwner
    from tests.unit.local_validation.test_worker import pump_environment, worker, Coordinator
    from threading import Thread

    monkeypatch.setattr(Thread, "join", lambda *a, **k: pytest.fail("join during stop"))
    owner = _JobLeaseOwner()
    monkeypatch.setattr(owner, "close", lambda *a, **k: pytest.fail("join owner during stop"))
    env, order, _ = pump_environment()
    instance = worker(env, Coordinator(env[1]), lease_owner=owner)
    scheduler = Scheduler(
        lambda: pytest.fail("qualification"),
        lambda: pytest.fail("heartbeat"),
        lambda now: None,
        lambda now: None,
        lambda: None,
        lambda: None,
        clock=lambda: datetime.now(UTC),
    )
    scheduler.request_stop()
    instance.request_stop()
    assert order == [] and scheduler.shutdown_complete
    with pytest.raises(RuntimeError):
        scheduler.start()
    assert instance.tick(datetime.now(UTC)) is False


@pytest.mark.parametrize("pending_lane", ["scheduler", "worker", "child"])
def test_every_pending_authority_vetoes_disposal_without_skipping_peers(pending_lane):
    cli = import_module("cardbi.local_validation.cli")
    stops, closes, disposed = [], [], []

    def authority(name):
        def close():
            closes.append(name)
            if name == pending_lane:
                raise RuntimeError("synthetic-secret")

        return SimpleNamespace(request_stop=lambda: stops.append(name), close=close)

    runtime = cli.WorkerRuntime(
        authority("worker"),
        (SimpleNamespace(dispose=lambda: disposed.append(True)),),
        authority("scheduler"),
        shutdown_owners=(authority("child"),),
    )
    with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
        runtime.close()
    assert stops == closes == ["scheduler", "worker", "child"] and disposed == []


def test_job_owner_stop_only_revokes_active_lease_without_join(monkeypatch):
    from threading import Thread
    from tests.unit.local_validation.test_job_lease_shutdown import case

    m, owner, _, job, actor, actors = case()
    lease = m._JobLease(
        SimpleNamespace(inspect_job=lambda *a: job, heartbeat=lambda *a: None),
        job,
        actor,
        actors,
        lambda: datetime.now(UTC),
    )
    # Use the fixture's fixed UTC time, never real source/clock configuration.
    from tests.helpers.local_validation import NOW

    lease._clock = lambda: NOW
    try:
        with owner.hold(lease):
            with monkeypatch.context() as local:
                local.setattr(Thread, "join", lambda *a, **k: pytest.fail("join during signal"))
                owner.request_stop()
                assert not lease.valid() and lease.cancelled()
    finally:
        owner.close(timeout=1)
