"""Unknown source start ACK must stay owned; fake ports, no native mutex/source."""

from datetime import timedelta
from importlib import import_module
from threading import Event, Thread, current_thread, main_thread
from types import SimpleNamespace

import pytest

from cardbi.local_validation.cli import WorkerRuntime
from tests.helpers.local_validation import NOW, principal
from tests.unit.local_validation.test_worker import Coordinator, pump_environment, worker


def delayed_case(monkeypatch):
    module = import_module("cardbi.local_validation.worker")
    allow = Event()
    launchers, created, disposed, metadata, mutex_calls = [], [], [], [], []

    class Delayed(Thread):
        def start(self):
            def launch():
                assert allow.wait(8)
                Thread.start(self)

            launcher = Thread(target=launch)
            launchers.append(launcher)
            launcher.start()
            raise RuntimeError("synthetic-unknown-ACK")

    def factory(*args, **kwargs):
        first_source = kwargs.get("name") == "cardbi-local-source-job" and not any(
            t.name == "cardbi-local-source-job" for t in created
        )
        thread = (Delayed if first_source else Thread)(*args, **kwargs)
        created.append(thread)
        return thread

    env, order, pending = pump_environment()
    original = env[0].peek_queued_for_preflight

    def peek(now):
        if current_thread() is main_thread():
            return original(now)
        metadata.append(bool(disposed))
        return None

    env[0].peek_queued_for_preflight = peek
    coordinator = Coordinator(env[1])
    instance = worker(env, coordinator)
    monkeypatch.setattr(module, "Thread", factory)
    monkeypatch.setattr(
        module,
        "_NativeDomainMutex",
        lambda *a: SimpleNamespace(
            acquire=lambda: mutex_calls.append(("acquire", current_thread().ident)) or True,
            release=lambda: mutex_calls.append(("release", current_thread().ident)),
        ),
    )
    runtime = WorkerRuntime(instance, (SimpleNamespace(dispose=lambda: disposed.append(True)),))
    return SimpleNamespace(
        module=module,
        allow=allow,
        launchers=launchers,
        created=created,
        disposed=disposed,
        metadata=metadata,
        mutex_calls=mutex_calls,
        env=env,
        order=order,
        pending=pending,
        coordinator=coordinator,
        instance=instance,
        runtime=runtime,
    )


def release_case(h):
    h.allow.set()
    for launcher in h.launchers:
        launcher.join(1)
    for thread in h.created:
        if thread.ident is not None:
            thread.join(1)
    assert all(not thread.is_alive() for thread in h.launchers + h.created)


def test_uncertain_source_cannot_be_overwritten_or_access_metadata_after_disposal(monkeypatch):
    h = delayed_case(monkeypatch)
    try:
        assert h.instance.tick(NOW) is False
        first = h.instance._active
        before = h.order.count("peek")
        assert h.instance.tick(NOW) is False
        assert h.instance._active is first and len(h.created) == 1
        assert h.order.count("peek") == before and "claim" not in h.order
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            h.runtime.close()
        assert h.disposed == []
    finally:
        # Stop remains required even if an assertion fails before close.
        h.instance.request_stop()
        release_case(h)
    h.runtime.close()
    assert h.disposed == [True] and h.metadata == [] and h.mutex_calls == []
    assert h.coordinator.sources == 0


def test_resume_defers_while_source_start_is_uncertain(monkeypatch):
    from cardbi.local_validation.control_contracts import (
        LocalControlClaim,
        LocalControlWork,
        ResumePayload,
    )

    h = delayed_case(monkeypatch)
    h.instance._recovery = SimpleNamespace(
        resume=lambda *a, **k: pytest.fail("resume overlaps uncertain source")
    )
    try:
        assert h.instance.tick(NOW) is False
        h.pending.append(
            LocalControlClaim("request", "claim", "worker", NOW + timedelta(seconds=30))
        )
        h.env[2].load_control = lambda claim: LocalControlWork(
            "request",
            principal().actor_ref,
            ResumePayload("job"),
            NOW,
            NOW + timedelta(minutes=10),
        )
        before = h.order.count("peek")
        assert h.instance.tick(NOW) is True
        assert h.order.count("peek") == before and "claim" not in h.order
        assert len([t for t in h.created if t.name == "cardbi-local-source-job"]) == 1
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            h.runtime.close()
    finally:
        h.instance.request_stop()
        release_case(h)
    h.runtime.close()
    assert h.metadata == [] and h.coordinator.sources == 0


def test_request_stop_does_not_wait_for_blocked_source_start_ack(monkeypatch):
    module = import_module("cardbi.local_validation.worker")
    entered, release = Event(), Event()
    created, metadata, errors, native_entries = [], [], [], []

    class Blocked(Thread):
        def start(self):
            entered.set()
            assert release.wait(4)
            Thread.start(self)

    def factory(*args, **kwargs):
        thread = Blocked(*args, **kwargs)
        created.append(thread)
        return thread

    env, _, _ = pump_environment()
    instance = worker(env, Coordinator(env[1]))
    main_peek = env[0].peek_queued_for_preflight
    env[0].peek_queued_for_preflight = lambda now: metadata.append("peek") or main_peek(now)
    monkeypatch.setattr(module, "Thread", factory)

    def native(*args):
        native_entries.append(True)
        raise RuntimeError("unexpected-late-source-entry")

    monkeypatch.setattr(module, "_NativeDomainMutex", native)

    def tick():
        try:
            instance.tick(NOW)
        except BaseException as error:
            errors.append(type(error).__name__)

    ticker = Thread(target=tick)
    ticker.start()
    try:
        assert entered.wait(1)
        with monkeypatch.context() as local:
            local.setattr(Thread, "join", lambda *a, **k: pytest.fail("join in stop signal"))
            instance.request_stop()
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            instance.close(timeout=0.01)
    finally:
        release.set()
        ticker.join(1)
        for thread in created:
            if thread.ident is not None:
                thread.join(1)
    instance.close(timeout=0.1)
    assert metadata == ["peek"] and errors == [] and native_entries == []


@pytest.mark.parametrize(
    "kind,expected", [(RuntimeError, "SOURCE_INCOMPLETE"), (SystemExit, "SOURCE_FAILED")]
)
def test_source_target_exception_records_safe_failure_and_owned_exit(
    monkeypatch, capsys, kind, expected
):
    module = import_module("cardbi.local_validation.worker")
    env, order, _ = pump_environment()
    instance = worker(env, Coordinator(env[1]))

    def mutex(*args):
        raise kind("synthetic-secret-target")

    monkeypatch.setattr(module, "_NativeDomainMutex", mutex)
    try:
        assert instance.tick(NOW)
        instance._active.join(1)
    finally:
        instance.close(timeout=0.1)
    from cardbi.local_validation.contracts import LocalErrorCode

    assert instance.last_error is LocalErrorCode(expected)
    assert "claim" not in order and "synthetic-secret-target" not in capsys.readouterr().err


def test_known_unattempted_thread_construction_failure_does_not_pin_shutdown(monkeypatch):
    module = import_module("cardbi.local_validation.worker")
    env, order, _ = pump_environment()
    instance = worker(env, Coordinator(env[1]))

    def constructor(*args, **kwargs):
        raise RuntimeError("synthetic-construct-failed-before-start")

    monkeypatch.setattr(module, "Thread", constructor)
    assert instance.tick(NOW) is False
    instance.close(timeout=0.1)
    assert instance.tick(NOW) is False and "claim" not in order


@pytest.mark.parametrize("stop_after_acquire", [False, True])
def test_source_mutex_stays_on_owned_target_and_stop_blocks_metadata_claim(
    monkeypatch, stop_after_acquire
):
    module = import_module("cardbi.local_validation.worker")
    env, order, _ = pump_environment()
    coordinator = Coordinator(env[1])
    instance = worker(env, coordinator)
    mutex_calls = []

    class Mutex:
        def acquire(self):
            mutex_calls.append(("acquire", current_thread().ident))
            if stop_after_acquire:
                instance.request_stop()
            return True

        def release(self):
            mutex_calls.append(("release", current_thread().ident))

    monkeypatch.setattr(module, "_NativeDomainMutex", lambda *a: Mutex())
    try:
        assert instance.tick(NOW)
        instance._active.join(1)
    finally:
        instance.close(timeout=0.1)
    assert [name for name, _ in mutex_calls] == ["acquire", "release"]
    assert mutex_calls[0][1] == mutex_calls[1][1] != main_thread().ident
    assert order.count("peek") == (1 if stop_after_acquire else 2)
    assert order.count("claim") == coordinator.sources == (0 if stop_after_acquire else 1)
