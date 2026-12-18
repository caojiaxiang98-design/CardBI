"""Bounded Worker/control pump and genuine synthetic Windows mutex contention."""

from dataclasses import replace
from datetime import timedelta
from importlib import import_module
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from uuid import uuid4
import os
import subprocess
import sys

import pytest

from cardbi.local_validation.contracts import LocalJobState, LocalErrorCode, LocalPolicy
from cardbi.local_validation.control_contracts import (
    LocalControlClaim,
    LocalControlWork,
    PreviewPayload,
    ResumePayload,
    LocalQueuedPreflight,
)
from cardbi.local_validation.repository import LocalRepositoryError
from tests.helpers.local_validation import NOW, principal
from tests.unit.local_validation.test_planning import planning, queued
from tests.unit.local_validation.test_recovery import Actors, environment


def module():
    return import_module("cardbi.local_validation.worker")


def pump_environment():
    env = environment()
    query, jobs, controls, _, _, _, _ = env
    plan = next(iter(query.plans.values()))
    jobs.job = replace(queued(plan), created_at_utc=NOW)
    order, pending = [], []

    def maintain(now):
        order.append("maintenance")
        return False

    def claim_control(worker, now):
        order.append("control")
        return pending.pop(0) if pending else None

    def peek(now):
        order.append("peek")
        return (
            LocalQueuedPreflight(jobs.job, plan, "f" * 64)
            if jobs.job.state is LocalJobState.QUEUED
            else None
        )

    def claim(job_id, worker, now, digest, coverage):
        assert digest == plan.plan_sha256 and coverage == "f" * 64
        order.append("claim")
        jobs.job = replace(
            jobs.job,
            state=LocalJobState.RUNNING,
            owner_token="owner",
            fencing_token=1,
            worker_id=worker,
            lease_expires_at_utc=NOW + timedelta(seconds=30),
        )
        return jobs.job

    controls.claim_control, query.peek_queued_for_preflight, jobs.claim_prechecked = (
        claim_control,
        peek,
        claim,
    )
    jobs.maintain_expired_owners = maintain
    return env, order, pending


class Coordinator:
    def __init__(self, jobs, entered=None, release=None):
        self.jobs, self.entered, self.release, self.sources = jobs, entered, release, 0

    def run_claimed(self, job):
        self.sources += 1
        if self.entered:
            self.entered.set()
        if self.release:
            assert self.release.wait(5)
        self.jobs.job = replace(self.jobs.job, state=LocalJobState.FAILED)
        return self.jobs.job


def worker(env, coordinator, **kwargs):
    query, jobs, controls, _, _, _, _ = env
    return module().LocalWorker(
        "worker",
        jobs,
        query,
        controls,
        planning(query),
        coordinator,
        object(),
        actor_authority=kwargs.pop("actor_authority", Actors()),
        native_inspector=object(),
        data_domain=kwargs.pop("data_domain", "synthetic-" + uuid4().hex),
        clock=lambda: NOW,
        **kwargs,
    )


def join(worker):
    if worker._active:
        worker._active.join(3)
        assert not worker._active.is_alive()


def test_one_bounded_control_precedes_source_discovery_and_claim():
    env, order, _ = pump_environment()
    runner = Coordinator(env[1])
    instance = worker(env, runner)
    assert instance.tick(NOW) is True
    join(instance)
    assert order == ["maintenance", "control", "peek", "peek", "claim"]
    assert runner.sources == 1


def test_metadata_maintenance_runs_before_control_even_without_any_queued_job():
    env, order, _ = pump_environment()
    coordinator = Coordinator(env[1])
    instance = worker(env, coordinator)
    env[1].job = replace(env[1].job, state=LocalJobState.UNKNOWN)
    env[1].maintain_expired_owners = lambda now: order.append("maintenance-changed") or True
    assert instance.tick(NOW) is True
    assert order == ["maintenance-changed", "control", "peek"]
    assert coordinator.sources == 0


def test_reserved_expired_owner_maintenance_never_reaches_source_or_claim():
    env, order, _ = pump_environment()
    coordinator = Coordinator(env[1])
    instance = worker(env, coordinator)
    env[1].job = replace(env[1].job, state=LocalJobState.RUNNING)

    def maintain(now):
        order.append("reserved-to-unknown")
        env[1].job = replace(
            env[1].job, state=LocalJobState.UNKNOWN, safe_error=LocalErrorCode.LEASE_LOST
        )
        return True

    env[1].maintain_expired_owners = maintain
    assert instance.tick(NOW)
    assert order == ["reserved-to-unknown", "control", "peek"]
    assert coordinator.sources == 0 and env[1].job.state is LocalJobState.UNKNOWN


def test_unreserved_owner_crash_reclaims_same_attempts_with_no_other_queued_job():
    from tests.unit.local_validation.test_planning import recovered_job

    env, order, _ = pump_environment()
    query, jobs = env[0], env[1]
    plan = next(iter(query.plans.values()))
    recovered = recovered_job(query, plan)
    old_ids = tuple(unit.attempt.attempt_id for unit in recovered.units)
    jobs.job = replace(
        recovered,
        state=LocalJobState.RUNNING,
        owner_token="lost-owner",
        worker_id="lost",
        lease_expires_at_utc=NOW - timedelta(seconds=1),
    )

    def maintain(now):
        order.append("maintenance-recovered")
        assert jobs.job.state is LocalJobState.RUNNING
        jobs.job = recovered
        return True

    def claim(job_id, worker_id, now, digest, stamp):
        order.append("claim-same-attempts")
        assert tuple(unit.attempt.attempt_id for unit in jobs.job.units) == old_ids
        assert digest == plan.plan_sha256 and stamp == "f" * 64
        jobs.job = replace(
            jobs.job,
            state=LocalJobState.RUNNING,
            owner_token="new-owner",
            worker_id=worker_id,
            fencing_token=2,
            lease_expires_at_utc=NOW + timedelta(seconds=30),
        )
        return jobs.job

    jobs.maintain_expired_owners, jobs.claim_prechecked = maintain, claim
    coordinator = Coordinator(jobs)
    instance = worker(env, coordinator)
    assert instance.tick(NOW)
    join(instance)
    assert coordinator.sources == 1 and jobs.job.owner_token == "new-owner"
    assert tuple(unit.attempt.attempt_id for unit in jobs.job.units) == old_ids
    assert query.plans[plan.plan_id] == plan and plan.coverage_generation == "coverage"
    assert order == ["maintenance-recovered", "control", "peek", "peek", "claim-same-attempts"]


def test_preview_control_pump_continues_while_source_job_blocks():
    env, order, pending = pump_environment()
    entered, release = Event(), Event()
    coordinator = Coordinator(env[1], entered, release)
    instance = worker(env, coordinator)
    assert instance.tick(NOW)
    try:
        assert entered.wait(2)
        claim = LocalControlClaim("request", "claim", "worker", NOW + timedelta(seconds=30))
        work = LocalControlWork(
            "request",
            principal().actor_ref,
            PreviewPayload(env[1].job.request),
            NOW,
            NOW + timedelta(minutes=10),
        )
        pending.append(claim)
        finished = []
        env[2].load_control = lambda actual: work
        env[2].finish_plan = lambda actual, plan, options: finished.append((actual, plan, options))
        assert instance.tick(NOW)
        assert len(finished) == 1 and finished[0][0] == claim
        assert finished[0][1].actor_ref == principal().actor_ref
        assert coordinator.sources == 1
        assert order.count("peek") == 2  # foreground and under-mutex checks only
    finally:
        release.set()
        join(instance)


def test_revoked_actor_uses_independent_worker_rejection_without_forged_principal():
    env, order, _ = pump_environment()

    class Revoked:
        def current_principal(self, actor):
            raise LocalRepositoryError(LocalErrorCode.UNAUTHORIZED)

    def reject(job_id, digest, now):
        order.append("reject-unavailable")
        env[1].job = replace(env[1].job, state=LocalJobState.FAILED)
        return env[1].job

    env[2].reject_unavailable_actor = reject
    coordinator = Coordinator(env[1])
    instance = worker(env, coordinator, actor_authority=Revoked())
    assert instance.tick(NOW)
    assert coordinator.sources == 0 and "claim" not in order
    assert order[-1] == "reject-unavailable"


def test_failed_fresh_metadata_uses_no_allocation_rejection():
    env, order, _ = pump_environment()
    instance = worker(env, Coordinator(env[1]))
    env[0].generation = "drift"

    def reject(job_id, actor, digest, error, now):
        assert actor == principal() and error is LocalErrorCode.PLAN_STALE
        order.append("reject-stale")
        env[1].job = replace(env[1].job, state=LocalJobState.FAILED)
        return env[1].job

    env[1].reject_queued_preflight = reject
    assert instance.tick(NOW)
    assert order[-1] == "reject-stale" and "claim" not in order


@pytest.mark.skipif(os.name != "nt", reason="actual Windows named mutex")
def test_native_mutex_contends_between_threads_and_releases_on_owner_thread():
    api, domain = module(), "synthetic-" + uuid4().hex
    mutex = api._NativeDomainMutex(domain, "card_order2.v1")
    assert mutex.acquire()
    results = []

    def competing():
        second = api._NativeDomainMutex(domain, "card_order2.v1")
        acquired = second.acquire()
        results.append(acquired)
        if acquired:
            second.release()

    thread = Thread(target=competing)
    thread.start()
    thread.join(2)
    assert not thread.is_alive() and results == [False]
    mutex.release()
    competing()
    assert results == [False, True]


@pytest.mark.skipif(os.name != "nt", reason="actual Windows process mutex contention")
def test_native_mutex_contends_with_bounded_synthetic_python_process():
    api, domain = module(), "synthetic-" + uuid4().hex
    code = (
        "import sys;sys.path.insert(0,sys.argv[1]);"
        "from cardbi.local_validation.worker import _NativeDomainMutex;"
        "m=_NativeDomainMutex(sys.argv[2],'card_order2.v1');"
        "print('held' if m.acquire() else 'refused',flush=True);"
        "sys.stdin.readline();m.release()"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code, str(Path(__file__).resolve().parents[3] / "src"), domain],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # Reader handshake is bounded independently of child startup.
        line, ready = [], Event()

        def read():
            line.append(child.stdout.readline())
            ready.set()

        thread = Thread(target=read, daemon=True)
        thread.start()
        assert ready.wait(10) and line == ["held\n"]
        mutex = api._NativeDomainMutex(domain, "card_order2.v1")
        assert not mutex.acquire()
        child.communicate("release\n", timeout=4)
        assert child.returncode == 0
        assert mutex.acquire()
        mutex.release()
    finally:
        if child.poll() is None:
            child.kill()  # this exact synthetic child only
            child.communicate(timeout=3)


@pytest.mark.skipif(os.name != "nt", reason="actual Windows named mutex")
def test_mutex_contention_prevents_attempt_claim_and_source_work():
    env, order, _ = pump_environment()
    domain = "synthetic-" + uuid4().hex
    mutex = module()._NativeDomainMutex(domain, "card_order2.v1")
    assert mutex.acquire()
    try:
        coordinator = Coordinator(env[1])
        instance = worker(env, coordinator, data_domain=domain)
        assert instance.tick(NOW)
        join(instance)
        assert coordinator.sources == 0 and "claim" not in order
        assert env[1].job.state is LocalJobState.QUEUED
    finally:
        mutex.release()


@pytest.mark.skipif(os.name != "nt", reason="actual Windows owner-thread release")
def test_wrong_thread_cannot_release_source_mutex_or_close_owner_handle():
    mutex = module()._NativeDomainMutex("synthetic-" + uuid4().hex, "card_order2.v1")
    assert mutex.acquire()
    failures = []

    def release():
        try:
            mutex.release()
        except LocalRepositoryError as error:
            failures.append(error.code)

    thread = Thread(target=release)
    thread.start()
    thread.join(2)
    assert not thread.is_alive() and failures == [LocalErrorCode.LEASE_LOST]
    mutex.release()


def test_long_preview_renews_exact_control_claim_before_atomic_promotion():
    env, order, pending = pump_environment()
    instance = worker(env, Coordinator(env[1]))
    env[0].peek_queued_for_preflight = lambda now: None
    claim = LocalControlClaim("request", "claim", "worker", NOW + timedelta(seconds=30))
    pending.append(claim)
    work = LocalControlWork(
        "request",
        principal().actor_ref,
        PreviewPayload(env[1].job.request),
        NOW,
        NOW + timedelta(minutes=10),
    )
    renewed, completed, beat = [], [], Event()

    def renew(actual, now):
        assert actual == claim
        latest = replace(actual, lease_expires_at_utc=NOW + timedelta(seconds=35))
        renewed.append(latest)
        beat.set()
        return latest

    inputs = instance._planning._inputs
    original = inputs.dimension_options

    def options(scope, actor):
        assert beat.wait(7)
        return original(scope, actor)

    inputs.dimension_options = options
    env[2].load_control = lambda actual: work
    env[2].renew_control = renew
    env[2].finish_plan = lambda actual, plan, options: completed.append(actual)
    assert instance.tick(NOW)
    assert len(renewed) == 1 and completed == renewed


def test_drift_after_mutex_acquisition_is_rejected_before_attempt_allocation(monkeypatch):
    env, order, _ = pump_environment()
    api = module()
    original = api._NativeDomainMutex.acquire

    def acquire(mutex):
        result = original(mutex)
        if result:
            env[0].generation = "changed-after-preflight"
        return result

    def reject(job_id, actor, digest, error, now):
        assert error is LocalErrorCode.PLAN_STALE
        order.append("reject-stale")
        env[1].job = replace(env[1].job, state=LocalJobState.FAILED)
        return env[1].job

    env[1].reject_queued_preflight = reject
    monkeypatch.setattr(api._NativeDomainMutex, "acquire", acquire)
    coordinator = Coordinator(env[1])
    instance = worker(env, coordinator)
    assert instance.tick(NOW)
    join(instance)
    assert coordinator.sources == 0 and "claim" not in order
    assert order[-1] == "reject-stale"


def test_tick_processes_only_one_control_of_two_pending_requests():
    env, _, pending = pump_environment()
    instance = worker(env, Coordinator(env[1]))
    env[0].peek_queued_for_preflight = lambda now: None
    pending.extend(
        LocalControlClaim(f"request{i}", f"claim{i}", "worker", NOW + timedelta(seconds=30))
        for i in range(2)
    )
    env[2].load_control = lambda claim: LocalControlWork(
        claim.request_id,
        principal().actor_ref,
        PreviewPayload(env[1].job.request),
        NOW,
        NOW + timedelta(minutes=10),
    )
    finished = []
    env[2].finish_plan = lambda claim, plan, options: finished.append(claim.request_id)
    assert instance.tick(NOW)
    assert finished == ["request0"] and len(pending) == 1


@pytest.mark.skipif(os.name != "nt", reason="actual Windows mutex handle cleanup")
def test_native_mutex_wait_verification_exception_closes_exact_created_handle(monkeypatch):
    import ctypes
    from types import SimpleNamespace

    api = module()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    created, closed = [], []

    class BrokenWait:
        def __call__(self, handle, timeout):
            created.append(handle)
            raise OSError("synthetic native verification failure")

    class Close:
        def __call__(self, handle):
            closed.append(handle)
            return kernel.CloseHandle(handle)

    # Real creation/close; only the native verification boundary faults.
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.CloseHandle.restype = ctypes.c_int
    proxy = SimpleNamespace(
        CreateMutexW=kernel.CreateMutexW,
        WaitForSingleObject=BrokenWait(),
        ReleaseMutex=kernel.ReleaseMutex,
        CloseHandle=Close(),
    )
    monkeypatch.setattr(api.ctypes, "WinDLL", lambda *a, **k: proxy)
    mutex = api._NativeDomainMutex("synthetic-" + uuid4().hex, "card_order2.v1")
    assert mutex.acquire() is False
    assert len(created) == 1 and closed == created


def test_unreserved_crash_metadata_cannot_be_invented_as_a_fresh_authorized_candidate():
    from tests.unit.local_validation.test_coordinator import claimed

    env, order, _ = pump_environment()
    # Structural recovered data is permitted, but current coverage must still
    # authenticate that same allocation. Discarding attempts is never authority.
    crashed = claimed(env)
    crashed = replace(
        crashed,
        state=LocalJobState.QUEUED,
        owner_token=None,
        worker_id=None,
        lease_expires_at_utc=None,
    )
    plan = next(iter(env[0].plans.values()))
    # This fixture's original queued plan has no attempts; make the prior claim's
    # actual immutable attempt metadata explicit, as C leaves it after expiry.
    from cardbi.local_validation.contracts import LocalAttempt, LocalAttemptState

    crashed = replace(
        crashed,
        units=tuple(
            replace(
                unit,
                attempt=LocalAttempt(
                    f"crashed{i}",
                    crashed.job_id,
                    unit.reuse_key,
                    1,
                    LocalAttemptState.PLANNED,
                    crashed.policy.timeout_seconds,
                    crashed.actor_ref,
                    crashed.created_at_utc,
                ),
            )
            for i, unit in enumerate(crashed.units)
        ),
    )
    candidate = LocalQueuedPreflight(crashed, plan, "f" * 64)
    with pytest.raises(LocalRepositoryError):
        planning(env[0]).check_queued(candidate, principal())
    assert "claim" not in order


@pytest.mark.parametrize(("options", "budget"), [({}, 105), ({"unit_count": 2}, 165)])
def test_pipeline_join_timeout_dumps_safe_stacks_without_hiding_live_thread(capfd, options, budget):
    pipeline = import_module("tests.integration.local_validation.test_pipeline")
    entered, release = Event(), Event()
    joins = []
    synthetic_local = "synthetic-local-value-must-not-be-rendered"

    def waiting_for_test_release():
        private_value = synthetic_local
        entered.set()
        assert release.wait(3), private_value

    thread = Thread(target=waiting_for_test_release, name="synthetic-join-diagnostic")

    class BoundedActive:
        def join(self, timeout):
            joins.append(timeout)
            thread.join(0.01)  # Exercise the deadline branch without the full budget.

        def is_alive(self):
            return thread.is_alive()

    thread.start()
    try:
        assert entered.wait(1)
        with pytest.raises(AssertionError, match="bounded synthetic job did not stop"):
            pipeline.finish_thread(
                SimpleNamespace(_active=BoundedActive(), last_error=None),
                policy=LocalPolicy(timeout_seconds=60),
                **options,
            )
        dump = capfd.readouterr().err
        assert "waiting_for_test_release" in dump and "test_worker.py" in dump
        assert synthetic_local not in dump
        assert joins == [budget] and thread.is_alive()
    finally:
        release.set()
        thread.join(1)
    assert not thread.is_alive()


def test_pipeline_finished_thread_does_not_dump_or_suppress_worker_error(capfd):
    pipeline = import_module("tests.integration.local_validation.test_pipeline")
    active = SimpleNamespace(join=lambda timeout: None, is_alive=lambda: False)
    pipeline.finish_thread(
        SimpleNamespace(_active=active, last_error=None), policy=LocalPolicy(timeout_seconds=60)
    )
    with pytest.raises(AssertionError):
        pipeline.finish_thread(
            SimpleNamespace(_active=active, last_error=LocalErrorCode.LEASE_LOST),
            policy=LocalPolicy(timeout_seconds=60),
        )
    assert capfd.readouterr().err == ""


def test_pipeline_two_unit_wait_allows_serial_progress_with_fixed_upper_bound(capfd):
    pipeline = import_module("tests.integration.local_validation.test_pipeline")
    budgets = []

    class SerialJob:
        finished = False

        def join(self, timeout):
            budgets.append(timeout)
            # Controlled model, not measured SQL time: two allowed60s source
            # phases plus20s closing work must fit the explicit165s envelope.
            self.finished = timeout >= 140

        def is_alive(self):
            return not self.finished

    active = SerialJob()
    pipeline.finish_thread(
        SimpleNamespace(_active=active, last_error=None),
        policy=LocalPolicy(timeout_seconds=60),
        unit_count=2,
    )
    assert active.finished and budgets == [165]
    assert capfd.readouterr().err == ""


@pytest.mark.parametrize("count", [0, -1, 3, True, 1.5])
def test_pipeline_wait_refuses_unbounded_or_invalid_unit_counts(count):
    pipeline = import_module("tests.integration.local_validation.test_pipeline")
    with pytest.raises(ValueError, match="unit_count"):
        pipeline.finish_thread(object(), policy=LocalPolicy(timeout_seconds=60), unit_count=count)


def test_pipeline_wait_refuses_source_policy_drift_before_any_join():
    pipeline = import_module("tests.integration.local_validation.test_pipeline")
    with pytest.raises(ValueError, match="60"):
        pipeline.finish_thread(object(), policy=LocalPolicy(timeout_seconds=61))


@pytest.mark.parametrize("body_fails", [False, True])
def test_worker_fault_patch_remains_while_worker_alive_and_never_claims_success(body_fails):
    pipeline = import_module("tests.integration.local_validation.test_pipeline")
    target = SimpleNamespace(value="original")
    entered, release = Event(), Event()
    patch = None

    def wait_for_release():
        entered.set()
        assert release.wait(3)

    thread = Thread(target=wait_for_release, name="synthetic-fault-patch-lifetime")
    thread.start()
    try:
        assert entered.wait(1)
        expected = RuntimeError if body_fails else AssertionError
        message = "synthetic failed test" if body_fails else "FAULT_PATCH_RETAINED"
        with pytest.raises(expected, match=message):
            with pipeline.worker_fault_patch(SimpleNamespace(_active=thread)) as patch:
                patch.setattr(target, "value", "injected")
                if body_fails:
                    raise RuntimeError("synthetic failed test")
        assert thread.is_alive() and target.value == "injected"
        assert patch in pipeline._retained_fault_patches
    finally:
        release.set()
        thread.join(1)
        assert not thread.is_alive()
        # Only this test's synthetic thread/patch, after it has stopped. Actual
        # failed SQL cases retain the patch for the isolated process lifetime.
        if patch is not None:
            patch.undo()
            pipeline._retained_fault_patches.remove(patch)
    assert target.value == "original"


@pytest.mark.parametrize("body_fails", [False, True])
def test_worker_fault_patch_undoes_only_after_stopped_worker(body_fails):
    pipeline = import_module("tests.integration.local_validation.test_pipeline")
    target = SimpleNamespace(value="original")
    entered, release = Event(), Event()

    def wait_for_release():
        entered.set()
        assert release.wait(3)

    thread = Thread(target=wait_for_release, name="synthetic-normal-patch-lifetime")
    worker = SimpleNamespace(_active=thread)

    def use_patch():
        with pipeline.worker_fault_patch(worker) as patch:
            patch.setattr(target, "value", "injected")
            assert target.value == "injected"
            release.set()
            thread.join(1)
            assert not thread.is_alive()
            if body_fails:
                raise RuntimeError("synthetic failure after stop")

    thread.start()
    try:
        assert entered.wait(1)
        if body_fails:
            with pytest.raises(RuntimeError, match="after stop"):
                use_patch()
        else:
            use_patch()
    finally:
        release.set()
        thread.join(1)
    assert not thread.is_alive()
    assert target.value == "original"


@pytest.mark.parametrize("resume", [False, True])
def test_control_load_and_resume_claim_use_exact_latest_renewal(monkeypatch, resume):
    from tests.unit.local_validation.test_recovery import require_exact_control_claim

    env, _, pending = pump_environment()
    instance = worker(env, Coordinator(env[1]))
    env[0].peek_queued_for_preflight = lambda now: None
    claim = LocalControlClaim("request", "claim", "worker", NOW + timedelta(seconds=30))
    latest, loaded, promoted, owned = [claim], [], [], []
    pending.append(claim)
    payload = ResumePayload("job") if resume else PreviewPayload(env[1].job.request)
    work = LocalControlWork(
        "request", principal().actor_ref, payload, NOW, NOW + timedelta(minutes=10)
    )

    def renew(actual, now):
        require_exact_control_claim(actual, latest[0])
        latest[0] = replace(actual, lease_expires_at_utc=NOW + timedelta(seconds=35))
        return latest[0]

    def load(actual):
        require_exact_control_claim(actual, latest[0])
        loaded.append(actual)
        return work

    def recover(job_id, actor, *, claim, closing_claim, claim_operation):
        def take(actual):
            require_exact_control_claim(actual, latest[0])
            owned.append(actual)
            return env[1].job

        claim_operation(take)
        assert closing_claim() == latest[0]

    def finish(actual, *args):
        require_exact_control_claim(actual, latest[0])
        promoted.append(actual)

    original_enter = module()._ControlLease.__enter__

    def enter(lease):
        original_enter(lease)
        # Controlled renewal before load_control, with the same real lease lock.
        with lease._lock:
            lease._claim = renew(lease._claim, NOW)
        return lease

    env[2].renew_control, env[2].load_control = renew, load
    env[2].finish_plan, env[2].finish_control = finish, finish
    instance._recovery = SimpleNamespace(resume=recover)
    monkeypatch.setattr(module()._ControlLease, "__enter__", enter)
    assert instance.tick(NOW)
    assert instance.last_error is None and loaded == latest
    assert owned == latest if resume else promoted == latest


def test_claim_operation_serializes_with_actual_renewal_until_adapter_returns():
    from threading import Lock, get_ident
    from tests.unit.local_validation.test_recovery import require_exact_control_claim

    claim = LocalControlClaim("request", "claim", "worker", NOW + timedelta(seconds=30))
    latest = [claim]
    attempted, completed = Event(), Event()
    renewal_thread = None

    def renew(actual, now):
        require_exact_control_claim(actual, latest[0])
        latest[0] = replace(actual, lease_expires_at_utc=NOW + timedelta(seconds=35))
        return latest[0]

    lease = module()._ControlLease(SimpleNamespace(renew_control=renew), claim, lambda: NOW)

    class ObservedLock:
        def __init__(self):
            self.lock = Lock()
            self.owner = None

        def __enter__(self):
            if renewal_thread is not None and get_ident() == renewal_thread.ident:
                attempted.set()
            self.lock.acquire()
            self.owner = get_ident()

        def __exit__(self, *args):
            self.owner = None
            self.lock.release()

    lease._lock = ObservedLock()

    def renewal():
        lease._renew_claim()
        completed.set()

    def operation(actual):
        nonlocal renewal_thread
        renewal_thread = Thread(target=renewal, name="synthetic-control-renewal")
        renewal_thread.start()
        assert attempted.wait(1)
        assert not completed.is_set()
        assert lease._lock.owner == get_ident()
        require_exact_control_claim(actual, latest[0])
        return "adapter-result"

    try:
        assert lease.call(operation) == "adapter-result"
    finally:
        if renewal_thread is not None:
            renewal_thread.join(1)
            assert not renewal_thread.is_alive()
        lease.closing_claim()
    assert completed.is_set() and latest[0].lease_expires_at_utc == NOW + timedelta(seconds=35)


@pytest.mark.parametrize("invalid", ["failed", "expired", "closing"])
def test_guarded_nonterminal_call_never_runs_after_lease_refusal(invalid):
    claim = LocalControlClaim("request", "claim", "worker", NOW + timedelta(seconds=30))
    now, effects = [NOW], []
    lease = module()._ControlLease(object(), claim, lambda: now[0])
    if invalid == "failed":
        lease._failed = True
    elif invalid == "expired":
        now[0] += timedelta(seconds=30)
    else:
        lease.closing_claim()
    with pytest.raises(LocalRepositoryError) as failure:
        lease.call(lambda actual: effects.append(actual))
    assert failure.value.code is LocalErrorCode.LEASE_LOST and effects == []
