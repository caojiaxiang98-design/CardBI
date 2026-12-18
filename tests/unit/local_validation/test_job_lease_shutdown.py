"""Owned lease shutdown with fake repositories; no native source or SQL."""

from dataclasses import replace
from datetime import timedelta
from importlib import import_module
from threading import Event, Thread, current_thread
from types import SimpleNamespace

import pytest

from tests.helpers.local_validation import NOW, principal
from tests.unit.local_validation.test_worker import Coordinator, pump_environment, worker
from cardbi.local_validation.contracts import LocalJobState
from cardbi.local_validation.cli import WorkerRuntime


def case():
    m = import_module("cardbi.local_validation.recovery")
    owner = m._JobLeaseOwner()
    env, _, _ = pump_environment()
    instance = worker(env, Coordinator(env[1]), lease_owner=owner)
    actor = principal()
    job = replace(
        env[1].job,
        state=LocalJobState.RUNNING,
        owner_token="synthetic-owner",
        fencing_token=1,
        lease_expires_at_utc=NOW + timedelta(seconds=30),
    )
    actors = SimpleNamespace(current_principal=lambda ref: actor)
    return m, owner, instance, job, actor, actors


def test_genuine_blocked_monitor_source_exit_vetoes_runtime_disposal():
    m, owner, instance, job, actor, actors = case()
    entered, release = Event(), Event()
    errors, disposed = [], []

    def inspect(*args):
        if current_thread().name == "cardbi-local-lease":
            entered.set()
            assert release.wait(8)
        return job

    lease = m._JobLease(
        SimpleNamespace(inspect_job=inspect, heartbeat=lambda *a: None),
        job,
        actor,
        actors,
        lambda: NOW,
    )

    def source():
        try:
            with owner.hold(lease):
                assert entered.wait(1)
        except RuntimeError as error:
            errors.append(str(error))

    source_thread = Thread(target=source, daemon=True)
    instance._active = source_thread
    runtime = WorkerRuntime(instance, (SimpleNamespace(dispose=lambda: disposed.append(True)),))
    source_thread.start()
    try:
        assert entered.wait(1)
        source_thread.join(2)
        assert not source_thread.is_alive() and errors == ["LOCAL_WORKER_SHUTDOWN_PENDING"]
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            runtime.close()
        assert disposed == [] and lease.alive
        calls = []
        next_lease = m._JobLease(
            SimpleNamespace(inspect_job=lambda *a: calls.append(1)), job, actor, actors, lambda: NOW
        )
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            with owner.hold(next_lease):
                pytest.fail("new hold after close")
        assert calls == []
    finally:
        release.set()
        source_thread.join(1)
        lease._thread.join(1)
    runtime.close()
    assert disposed == [True]


def test_close_before_enter_retains_active_context_and_never_starts_monitor():
    m, owner, _, job, actor, actors = case()
    entered, release = Event(), Event()
    reads, errors = [], []

    def inspect(*args):
        reads.append(1)
        entered.set()
        assert release.wait(2)
        return job

    lease = m._JobLease(
        SimpleNamespace(inspect_job=inspect, heartbeat=lambda *a: None),
        job,
        actor,
        actors,
        lambda: NOW,
    )

    def consumer():
        try:
            with owner.hold(lease):
                errors.append("incorrect-yield")
        except RuntimeError as error:
            errors.append(str(error))

    thread = Thread(target=consumer)
    thread.start()
    try:
        assert entered.wait(1)
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            owner.close(timeout=0.01)
    finally:
        release.set()
        thread.join(1)
    owner.close(timeout=0.1)
    assert reads == [1] and errors == ["LOCAL_WORKER_SHUTDOWN_PENDING"]
    assert lease._thread.ident is None


def test_thread_start_lost_ack_retains_monitor_and_safe_error(monkeypatch):
    m, owner, _, job, actor, actors = case()
    entered, release = Event(), Event()

    def inspect(*args):
        if current_thread().name == "cardbi-local-lease":
            entered.set()
            assert release.wait(3)
        return job

    real_thread = Thread

    class LostAckThread(real_thread):
        def start(self):
            super().start()
            assert entered.wait(1)
            raise RuntimeError("synthetic-secret-start-ack")

    monkeypatch.setattr(m, "Thread", LostAckThread)
    lease = m._JobLease(
        SimpleNamespace(inspect_job=inspect, heartbeat=lambda *a: None),
        job,
        actor,
        actors,
        lambda: NOW,
    )
    try:
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING") as error:
            with owner.hold(lease):
                pytest.fail("start failed")
        assert "secret" not in str(error.value)
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            owner.close(timeout=0.01)
    finally:
        release.set()
        lease._thread.join(1)
    owner.close(timeout=0.1)


def test_recovery_closed_owner_refuses_before_inspection_or_claim():
    m, owner, _, job, actor, actors = case()
    calls = []
    recovery = m.LocalOfflineRecovery(
        SimpleNamespace(inspect_job=lambda *a: calls.append("inspect")),
        object(),
        SimpleNamespace(claim_offline=lambda *a: calls.append("claim")),
        actor_authority=actors,
        inputs_factory=lambda job: None,
        source_authority=object(),
        publisher_factory=lambda job: None,
        native_inspector=object(),
        clock=lambda: NOW,
        lease_owner=owner,
    )
    from cardbi.local_validation.control_contracts import LocalControlClaim

    claim = LocalControlClaim("request", "claim", "worker", NOW + timedelta(seconds=30))
    owner.close(timeout=0.1)
    with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
        recovery.resume(job.job_id, actor, claim=claim)
    assert calls == [] and recovery._lease_owner is owner


def test_production_constructor_shares_one_owner_without_io(tmp_path, monkeypatch):
    from sqlalchemy.engine import Engine
    from tests.unit.local_validation.test_storage import synthetic_settings

    cli = import_module("cardbi.local_validation.cli")
    monkeypatch.setattr(Engine, "connect", lambda *a, **k: pytest.fail("SQL"))
    runtime = cli.build_worker(synthetic_settings(tmp_path), principal(), "synthetic-worker")
    try:
        instance = runtime.worker
        assert instance._lease_owner is instance._coordinator._lease_owner
        assert instance._lease_owner is instance._recovery._lease_owner
    finally:
        runtime.close()


def test_recovery_uses_shared_owner_without_any_source_thread():
    m, owner, instance, job, actor, actors = case()
    entered, release = Event(), Event()
    errors, disposed, traces = [], [], []

    def inspect(*args):
        if current_thread().name == "cardbi-local-lease":
            entered.set()
            assert release.wait(8)
        return job

    jobs = SimpleNamespace(inspect_job=inspect, heartbeat=lambda *a: None)

    def inputs(job):
        assert entered.wait(1)
        raise RuntimeError("synthetic-consumer-failure")

    recovery = m.LocalOfflineRecovery(
        jobs,
        object(),
        object(),
        actor_authority=actors,
        inputs_factory=inputs,
        source_authority=object(),
        publisher_factory=lambda job: None,
        native_inspector=object(),
        clock=lambda: NOW,
        lease_owner=owner,
    )

    def consume():
        try:
            recovery._continue(job, actor, lambda: None)
        except RuntimeError as error:
            errors.append(str(error))
            import traceback

            traces.append("".join(traceback.format_exception(error)))

    consumer = Thread(target=consume)
    runtime = WorkerRuntime(instance, (SimpleNamespace(dispose=lambda: disposed.append(True)),))
    consumer.start()
    try:
        assert entered.wait(1)
        consumer.join(2)
        assert errors == ["LOCAL_WORKER_SHUTDOWN_PENDING"]
        assert "synthetic-consumer-failure" not in traces[0]
        assert instance._active is None
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            runtime.close()
        assert disposed == []
    finally:
        release.set()
        consumer.join(1)
        owner.close(timeout=1)
    runtime.close()
    assert disposed == [True]


def test_active_context_without_live_monitor_still_vetoes_close_and_new_hold():
    m, owner, _, job, actor, actors = case()
    entered, release = Event(), Event()
    reads, errors = [], []
    jobs = SimpleNamespace(inspect_job=lambda *a: job, heartbeat=lambda *a: None)
    lease = m._JobLease(jobs, job, actor, actors, lambda: NOW)

    def consume():
        try:
            with owner.hold(lease):
                lease.close(timeout=0.5)
                entered.set()
                assert release.wait(2)
        except RuntimeError as error:
            errors.append(str(error))

    consumer = Thread(target=consume)
    consumer.start()
    try:
        assert entered.wait(1) and not lease.alive
        another = m._JobLease(
            SimpleNamespace(inspect_job=lambda *a: reads.append(1)), job, actor, actors, lambda: NOW
        )
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            with owner.hold(another):
                pytest.fail("overlapping claim")
        assert reads == []
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            owner.close(timeout=0.01)
    finally:
        release.set()
        consumer.join(1)
    owner.close(timeout=0.1)
    assert errors == []


def test_start_ack_failure_before_monitor_entry_cannot_drop_future_thread(monkeypatch):
    m, owner, _, job, actor, actors = case()
    allow, spawned = Event(), Event()
    launchers = []
    real_thread = Thread

    class DelayedStart(real_thread):
        def start(self):
            def delayed():
                assert allow.wait(2)
                real_thread.start(self)
                spawned.set()

            launcher = real_thread(target=delayed)
            launchers.append(launcher)
            launcher.start()
            raise RuntimeError("secret-uncertain-start")

    monkeypatch.setattr(m, "Thread", DelayedStart)
    lease = m._JobLease(
        SimpleNamespace(inspect_job=lambda *a: job, heartbeat=lambda *a: None),
        job,
        actor,
        actors,
        lambda: NOW,
    )
    try:
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            with owner.hold(lease):
                pytest.fail("unknown start")
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            owner.close(timeout=0.01)
    finally:
        allow.set()
        for launcher in launchers:
            launcher.join(1)
        assert spawned.wait(1)
        lease._thread.join(1)
    owner.close(timeout=0.1)


def test_owner_stop_immediately_revokes_active_runner_callbacks():
    m, owner, _, job, actor, actors = case()
    lease = m._JobLease(
        SimpleNamespace(inspect_job=lambda *a: job, heartbeat=lambda *a: None),
        job,
        actor,
        actors,
        lambda: NOW,
    )
    with owner.hold(lease):
        assert lease.valid() and not lease.cancelled()
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            owner.close(timeout=0)
        assert not lease.valid() and lease.cancelled()
        from cardbi.local_validation.repository import LocalRepositoryError

        with pytest.raises(LocalRepositoryError):
            lease.check()
    owner.close(timeout=1)


def test_worker_close_signals_runner_before_waiting_for_its_source_thread():
    m, owner, instance, job, actor, actors = case()
    entered, stopped, release = Event(), Event(), Event()
    lease = m._JobLease(
        SimpleNamespace(inspect_job=lambda *a: job, heartbeat=lambda *a: None),
        job,
        actor,
        actors,
        lambda: NOW,
    )
    errors = []

    def source():
        try:
            with owner.hold(lease):
                entered.set()
                while not release.wait(0.005):
                    if lease.cancelled():
                        stopped.set()
                        return
        except BaseException as error:
            errors.append(type(error).__name__)

    source_thread = Thread(target=source, daemon=True)
    instance._active = source_thread
    source_thread.start()
    try:
        assert entered.wait(1)
        instance.close(timeout=0.5)
        assert stopped.is_set() and not source_thread.is_alive() and errors == []
    finally:
        release.set()
        source_thread.join(1)
        owner.close(timeout=1)
