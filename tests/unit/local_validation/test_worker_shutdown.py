"""Shutdown never disposes resources beneath a running synthetic thread."""

from threading import Event, Thread
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests.helpers.local_validation import NOW
from tests.unit.local_validation.test_worker import pump_environment, worker, Coordinator


def test_resume_deferral_retains_blocked_control_renewal_until_runtime_shutdown():
    from cardbi.local_validation.cli import WorkerRuntime
    from cardbi.local_validation.worker import _ControlLease
    from cardbi.local_validation.control_contracts import (
        LocalControlClaim,
        LocalControlWork,
        ResumePayload,
    )
    from tests.helpers.local_validation import principal

    env, _, pending = pump_environment()
    instance = worker(env, Coordinator(env[1]))
    claim = LocalControlClaim("request", "claim", "worker", NOW + timedelta(seconds=30))
    pending.append(claim)
    work = LocalControlWork(
        "request", principal().actor_ref, ResumePayload("job"), NOW, NOW + timedelta(minutes=10)
    )
    env[2].load_control = lambda actual: work
    env[0].peek_queued_for_preflight = lambda now: None
    entered, release, source_release = Event(), Event(), Event()
    leases, disposed = [], []

    def renew(actual, now):
        entered.set()
        assert release.wait(8)
        return actual

    env[2].renew_control = renew

    def enter(lease):
        leases.append(lease)
        lease._thread = Thread(target=lease._renew_claim, daemon=True)
        return lease

    class SourceThread(Thread):
        triggered = False

        def is_alive(self):
            if leases and not self.triggered:
                self.triggered = True
                leases[0]._thread.start()
                assert entered.wait(1)
            return super().is_alive()

    source = SourceThread(target=lambda: source_release.wait(8), daemon=True)
    source.start()
    instance._active = source
    runtime = WorkerRuntime(instance, (SimpleNamespace(dispose=lambda: disposed.append(True)),))
    try:
        with patch.object(_ControlLease, "__enter__", enter):
            instance.tick(NOW)
        source_release.set()
        source.join(1)
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            runtime.close()
        assert disposed == [] and leases[0]._thread.is_alive()
    finally:
        release.set()
        source_release.set()
        source.join(1)
        for lease in leases:
            lease._thread.join(1)
    runtime.close()
    assert disposed == [True]


def test_close_prevents_any_future_discovery_without_touching_source():
    env, order, _ = pump_environment()
    instance = worker(env, Coordinator(env[1]))
    instance.close(timeout=0.1)
    assert instance.tick(NOW) is False
    assert order == []
    instance.close(timeout=0.1)


def test_close_refuses_active_thread_and_can_be_called_again_after_it_finishes():
    env, order, _ = pump_environment()
    instance = worker(env, Coordinator(env[1]))
    release = Event()
    thread = Thread(target=lambda: release.wait(3), daemon=True)
    instance._active = thread
    thread.start()
    try:
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            instance.close(timeout=0.01)
        assert thread.is_alive()
        assert instance.tick(NOW) is False
        assert order == []
    finally:
        release.set()
        thread.join(1)
    instance.close(timeout=0.1)


def test_close_waits_for_inflight_tick_before_allowing_resource_disposal():
    env, _, _ = pump_environment()
    instance = worker(env, Coordinator(env[1]))
    instance._tick_lock.acquire()
    try:
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            instance.close(timeout=0.01)
    finally:
        instance._tick_lock.release()
    instance.close(timeout=0.1)
