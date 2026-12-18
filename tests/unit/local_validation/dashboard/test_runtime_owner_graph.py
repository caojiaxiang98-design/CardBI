"""Permanent fake-port regressions: all graph owners must veto premature close."""

from datetime import UTC, datetime
from importlib import import_module
from threading import Event, Thread, current_thread
from types import SimpleNamespace

import pytest

from cardbi.local_validation.cli import WorkerRuntime
from tests.helpers.local_validation import NOW
from tests.unit.local_validation.test_worker import pump_environment, worker, Coordinator


def legacy():
    env, _, _ = pump_environment()
    return worker(env, Coordinator(env[1]))


def delayed_thread_factory(allow, entered, launchers):
    class DelayedAck(Thread):
        def start(self):
            def delayed():
                assert allow.wait(8)
                Thread.start(self)

            launcher = Thread(target=delayed)
            launchers.append(launcher)
            launcher.start()
            raise RuntimeError("synthetic-uncertain-start")

        def run(self):
            entered.set()
            super().run()

    return DelayedAck


def test_control_preentry_unknown_start_runtime_reports_closed(monkeypatch):
    module = import_module("cardbi.local_validation.worker")
    from cardbi.local_validation.control_contracts import LocalControlClaim
    from datetime import timedelta

    allow, entered = Event(), Event()
    launchers, disposed = [], []
    env, _, pending = pump_environment()
    pending.append(LocalControlClaim("request", "claim", "worker", NOW + timedelta(seconds=30)))
    instance = worker(env, Coordinator(env[1]))
    monkeypatch.setattr(module, "Thread", delayed_thread_factory(allow, entered, launchers))
    runtime = WorkerRuntime(instance, (SimpleNamespace(dispose=lambda: disposed.append(True)),))
    try:
        instance.tick(NOW)
        lease = instance._control_leases[0]
        assert lease._thread.ident is None and not entered.is_set()
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            runtime.close()
        assert disposed == [] and not entered.is_set()
    finally:
        allow.set()
        for launcher in launchers:
            launcher.join(1)
        for lease in instance._control_leases:
            lease._thread.join(1)
    assert entered.is_set()
    runtime.close()
    assert disposed == [True]


def test_scheduler_preentry_unknown_start_shutdown_complete_is_premature(monkeypatch):
    module = import_module("cardbi.local_validation.dashboard.worker_scheduler")
    allow, entered = Event(), Event()
    launchers, calls, disposed = [], [], []
    monkeypatch.setattr(module, "Thread", delayed_thread_factory(allow, entered, launchers))
    scheduler = module.Scheduler(
        lambda: None,
        lambda: calls.append("heartbeat"),
        lambda now: None,
        lambda now: None,
        lambda: None,
        lambda: None,
        clock=lambda: datetime.now(UTC),
    )
    runtime = WorkerRuntime(
        legacy(), (SimpleNamespace(dispose=lambda: disposed.append(True)),), scheduler
    )
    try:
        with pytest.raises(module.SchedulerError, match="STARTUP_FAILED"):
            scheduler.start()
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            runtime.close()
        assert not scheduler.shutdown_complete and disposed == [] and not entered.is_set()
    finally:
        allow.set()
        for launcher in launchers:
            launcher.join(1)
        for thread in scheduler._threads:
            thread.join(1)
    assert entered.is_set() and calls == []
    runtime.close()
    assert scheduler.shutdown_complete and disposed == [True]


def test_scheduler_stop_does_not_wait_for_an_unacknowledged_start(monkeypatch):
    module = import_module("cardbi.local_validation.dashboard.worker_scheduler")
    entered, release = Event(), Event()
    errors = []

    class BlockingStart(Thread):
        def start(self):
            entered.set()
            assert release.wait(3)
            super().start()

    monkeypatch.setattr(module, "Thread", BlockingStart)
    scheduler = module.Scheduler(
        lambda: None,
        lambda: pytest.fail("heartbeat after stop"),
        lambda now: None,
        lambda now: None,
        lambda: None,
        lambda: None,
        clock=lambda: datetime.now(UTC),
        join_timeout=0.01,
    )

    def start():
        try:
            scheduler.start()
        except module.SchedulerError as error:
            errors.append(error.code)

    caller = Thread(target=start)
    caller.start()
    try:
        assert entered.wait(1)
        scheduler.request_stop()  # no registry lock held over Thread.start ACK
        with pytest.raises(module.SchedulerError, match="SHUTDOWN_INCOMPLETE"):
            scheduler.close()
    finally:
        release.set()
        caller.join(1)
        scheduler.close()
    assert errors and scheduler.shutdown_complete


def test_build_renewal_outlives_pump_and_outer_scheduler_shutdown():
    from tests.unit.local_validation.dashboard.test_build_core import harness
    from cardbi.local_validation.dashboard.build_leases import (
        ThreadedBuildLeaseScopes,
        ThreadRenewalScheduler,
        BuildRenewalOwner,
    )
    from cardbi.local_validation.dashboard.worker_scheduler import Scheduler

    h = harness()
    entered, release, finished = Event(), Event(), Event()
    renew_threads, disposed = [], []
    original = h.store.renew

    def renew(*args, **kwargs):
        if current_thread().name == "cardbi-build-lease":
            renew_threads.append(current_thread())
            entered.set()
            assert release.wait(12)
        return original(*args, **kwargs)

    h.store.renew = renew
    owner = BuildRenewalOwner()
    native_scheduler = ThreadRenewalScheduler(owner=owner)  # actual default 1-second join

    class FastIntervals:
        def start(self, interval, callback):
            return native_scheduler.start(0.001, callback)

    h.pump._leases = ThreadedBuildLeaseScopes(
        h.store,
        actors=lambda ref: h.actor.current,
        clock=lambda: h.clock.now,
        scheduler=FastIntervals(),
        owner=owner,
    )
    selection = h.pump._selection.select

    def select(*args):
        assert entered.wait(1)
        return selection(*args)

    h.pump._selection.select = select
    status = h.api.submit(h.dataset.scope, h.context.actor, "owner-graph-audit")

    def tick():
        result = h.pump.tick("worker")
        finished.set()
        return result

    scheduler = Scheduler(
        lambda: None,
        lambda: None,
        lambda now: None,
        lambda now: None,
        tick,
        lambda: None,
        clock=lambda: h.clock.now,
    )
    runtime = WorkerRuntime(
        legacy(),
        (SimpleNamespace(dispose=lambda: disposed.append(True)),),
        scheduler,
        shutdown_owners=(owner,),
    )
    try:
        scheduler.start()
        assert finished.wait(5)
        assert renew_threads and renew_threads[0].is_alive()
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            runtime.close()
        assert disposed == [] and scheduler.shutdown_complete
        assert renew_threads[0].is_alive()
        assert h.storage.builds[status.build_id].state != "succeeded"
    finally:
        release.set()
        for thread in renew_threads:
            thread.join(1)
        scheduler.close()
        runtime.worker.close()
    runtime.close()
    assert disposed == [True]
