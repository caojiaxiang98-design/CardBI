"""Explicit build-renewal ownership, fake repositories and owned threads only."""

from importlib import import_module
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from cardbi.local_validation.repository import LocalRepositoryError
from tests.unit.local_validation.dashboard.test_build_core import harness
from tests.unit.local_validation.dashboard.test_runtime_owner_graph import delayed_thread_factory


def setup():
    m = import_module("cardbi.local_validation.dashboard.build_leases")
    h = harness()
    owner = m.BuildRenewalOwner()
    scopes = m.ThreadedBuildLeaseScopes(
        h.store, actors=lambda ref: h.actor.current, clock=lambda: h.clock.now, owner=owner
    )
    status = h.api.submit(h.dataset.scope, h.context.actor, "lease-owner")
    record = h.store.claim("worker")
    assert record.build_id == status.build_id
    return m, h, owner, scopes, record


def test_owner_stop_invalidates_keeper_without_sql_or_join(monkeypatch):
    _, h, owner, scopes, record = setup()
    calls = []
    renew = h.store.renew

    def renewal(*args, **kwargs):
        calls.append(1)
        return renew(*args, **kwargs)

    h.store.renew = renewal
    try:
        with pytest.raises(LocalRepositoryError):
            with scopes.hold(record) as lease:
                before = len(calls)
                with monkeypatch.context() as local:
                    local.setattr(Thread, "join", lambda *a, **k: pytest.fail("join in stop"))
                    owner.request_stop()
                    with pytest.raises(LocalRepositoryError):
                        lease.assert_valid()
                assert len(calls) == before
                with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
                    owner.close(timeout=0)
    finally:
        scopes.close(timeout=1)
    assert not h.storage.history


def test_keeper_registered_before_initial_checkpoint_and_closed_admission():
    _, h, owner, scopes, record = setup()
    entered, release = Event(), Event()
    errors = []
    renew = h.store.renew

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return renew(*args, **kwargs)

    h.store.renew = blocked

    def consume():
        try:
            with scopes.hold(record):
                pytest.fail("stopped during preparation")
        except LocalRepositoryError as error:
            errors.append(error.code)

    consumer = Thread(target=consume)
    consumer.start()
    try:
        assert entered.wait(1)
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            owner.close(timeout=0)
    finally:
        release.set()
        consumer.join(1)
        scopes.close(timeout=1)
    assert errors
    h.store.renew = lambda *a, **k: pytest.fail("renew after owner close")
    with pytest.raises(LocalRepositoryError):
        with scopes.hold(record):
            pytest.fail("new admission")


def test_task_start_unknown_before_entry_is_retained_even_without_returned_handle(monkeypatch):
    m = import_module("cardbi.local_validation.dashboard.build_leases")
    allow, entered = Event(), Event()
    launchers, created = [], []
    owner = m.BuildRenewalOwner()
    delayed = delayed_thread_factory(allow, entered, launchers)

    class Captured(delayed):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(m, "Thread", Captured)
    scheduler = m.ThreadRenewalScheduler(owner=owner)
    try:
        with pytest.raises(LocalRepositoryError):
            scheduler.start(0.001, lambda: pytest.fail("stopped target callback"))
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            owner.close(timeout=0)
    finally:
        allow.set()
        for launcher in launchers:
            launcher.join(1)
        for thread in created:
            thread.join(1)
        owner.close(timeout=1)


def test_task_factory_context_registered_before_thread_constructor(monkeypatch):
    m = import_module("cardbi.local_validation.dashboard.build_leases")
    owner = m.BuildRenewalOwner()
    entered, release = Event(), Event()
    errors, created = [], []

    def constructor(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        thread = Thread(*args, **kwargs)
        created.append(thread)
        return thread

    monkeypatch.setattr(m, "Thread", constructor)
    scheduler = m.ThreadRenewalScheduler(owner=owner)

    def start():
        try:
            scheduler.start(0.001, lambda: pytest.fail("callback after closing"))
        except LocalRepositoryError:
            errors.append("safe")

    caller = Thread(target=start)
    caller.start()
    try:
        assert entered.wait(1)
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            owner.close(timeout=0)
    finally:
        release.set()
        caller.join(1)
        owner.close(timeout=1)
    assert errors == ["safe"] and all(thread.ident is None for thread in created)


def test_known_postcommit_receipt_survives_owner_stop():
    m = import_module("cardbi.local_validation.dashboard.build_leases")
    h = harness()
    owner = m.BuildRenewalOwner()
    h.pump._leases = m.ThreadedBuildLeaseScopes(
        h.store,
        actors=lambda ref: h.actor.current,
        clock=lambda: h.clock.now,
        owner=owner,
    )
    factory = h.pump._writers

    def writers(context, inputs, *, lease):
        writer = factory(context, inputs, lease=lease)

        def publish(dataset, generation):
            receipt = writer.publish(dataset, generation)
            owner.request_stop()
            return receipt

        return SimpleNamespace(publish=publish)

    h.pump._writers = writers
    status = h.api.submit(h.dataset.scope, h.context.actor, "committed")
    try:
        assert h.pump.tick("worker")
        receipt = h.store.publication(status.build_id, h.context.actor)
        assert receipt is not None and h.storage.builds[status.build_id].state == "succeeded"
        assert h.storage.history[receipt.snapshot_id] == receipt
    finally:
        owner.close(timeout=1)


def test_standalone_scopes_expose_owned_close_and_production_parts_retain_owner(
    tmp_path, monkeypatch
):
    from sqlalchemy.engine import Engine
    from tests.helpers.local_validation import principal
    from tests.unit.local_validation.test_storage import synthetic_settings

    cli = import_module("cardbi.local_validation.cli")
    module = import_module("cardbi.local_validation.dashboard.runtime_worker")
    captured = []

    def pump(*args, **kwargs):
        captured.append(kwargs["leases"])
        return SimpleNamespace(tick=lambda owner: False)

    monkeypatch.setattr(module, "DashboardBuildPump", pump)
    monkeypatch.setattr(Engine, "connect", lambda *a, **k: pytest.fail("SQL during assembly"))
    runtime = cli.build_worker(
        synthetic_settings(tmp_path), principal(), "synthetic-worker", dashboard=True
    )
    try:
        assert len(runtime.shutdown_owners) == 1
        assert captured[0].owner is runtime.shutdown_owners[0]
    finally:
        runtime.close()


def test_default_standalone_scopes_have_a_usable_lifecycle():
    m = import_module("cardbi.local_validation.dashboard.build_leases")
    h = harness()
    h.api.submit(h.dataset.scope, h.context.actor, "standalone")
    record = h.store.claim("worker")
    scopes = m.ThreadedBuildLeaseScopes(
        h.store,
        actors=lambda ref: h.actor.current,
        clock=lambda: h.clock.now,
    )
    try:
        with pytest.raises(LocalRepositoryError):
            with scopes.hold(record) as lease:
                with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
                    scopes.close(timeout=0)
                with pytest.raises(LocalRepositoryError):
                    lease.assert_valid()
    finally:
        scopes.close(timeout=1)


def test_publication_readback_cannot_remove_another_live_owned_renewal():
    m = import_module("cardbi.local_validation.dashboard.build_leases")
    h = harness()
    owner = m.BuildRenewalOwner()
    h.pump._leases = m.ThreadedBuildLeaseScopes(
        h.store,
        actors=lambda ref: h.actor.current,
        clock=lambda: h.clock.now,
        owner=owner,
    )
    entered, release = Event(), Event()
    tasks = []
    factory = h.pump._writers

    def writers(context, inputs, *, lease):
        writer = factory(context, inputs, lease=lease)

        def publish(dataset, generation):
            receipt = writer.publish(dataset, generation)

            # Independent tracked metadata task: original receipt proves data
            # completion only, never the lifetime of other owned callbacks.
            def metadata():
                entered.set()
                assert release.wait(4)

            tasks.append(m.ThreadRenewalScheduler(owner=owner).start(0.001, metadata))
            assert entered.wait(1)
            owner.request_stop()
            return receipt

        return SimpleNamespace(publish=publish)

    h.pump._writers = writers
    status = h.api.submit(h.dataset.scope, h.context.actor, "receipt-vs-lifetime")
    try:
        assert h.pump.tick("worker")
        receipt = h.store.publication(status.build_id, h.context.actor)
        assert receipt is not None and h.storage.builds[status.build_id].state == "succeeded"
        with pytest.raises(RuntimeError, match="LOCAL_WORKER_SHUTDOWN_PENDING"):
            owner.close(timeout=0)
        assert h.store.publication(status.build_id, h.context.actor) == receipt
    finally:
        release.set()
        for task in tasks:
            task.stop()
        owner.close(timeout=1)
