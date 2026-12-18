"""Deterministic long-work lease tests. No real Worker, source or SQL."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
import importlib
from types import SimpleNamespace

import pytest

from cardbi.local_validation.dashboard.publication_contracts import CommitUnknown
from cardbi.local_validation.repository import _fail
from cardbi.local_validation.contracts import LocalErrorCode
from tests.unit.local_validation.dashboard.test_build_core import harness


class ManualScheduler:
    def __init__(self, clock):
        self.clock, self.tasks = clock, []

    def start(self, interval, callback):
        task = SimpleNamespace(
            active=True,
            due=self.clock.now + timedelta(seconds=interval),
            interval=interval,
            callback=callback,
        )
        task.stop = lambda: setattr(task, "active", False)
        self.tasks.append(task)
        return task

    def advance(self, seconds):
        target = self.clock.now + timedelta(seconds=seconds)
        while True:
            due = [task for task in self.tasks if task.active and task.due <= target]
            if not due:
                break
            task = min(due, key=lambda item: item.due)
            self.clock.now = task.due
            task.due += timedelta(seconds=task.interval)
            task.callback()
        self.clock.now = target


def long_harness():
    leases = importlib.import_module("cardbi.local_validation.dashboard.build_leases")
    h = harness()
    scheduler = ManualScheduler(h.clock)
    renewals = []
    original_claim = h.store.claim

    def claim(owner):
        row = original_claim(owner)
        if row is not None:
            row = replace(row, lease_expires_at_utc=h.clock.now + timedelta(seconds=60))
            h.storage.builds[row.build_id] = row
        return row

    def renew(record, *, actor, valid_until):
        row = h.storage.builds[record.build_id]
        if (
            row.state != "running"
            or row.owner != record.owner
            or row.fence != record.fence
            or h.clock.now >= min(row.lease_expires_at_utc, row.expires_at_utc, valid_until)
        ):
            _fail(LocalErrorCode.LEASE_LOST)
        row = replace(
            row,
            expires_at_utc=min(row.expires_at_utc, valid_until),
            lease_expires_at_utc=min(
                h.clock.now + timedelta(seconds=60), row.expires_at_utc, valid_until
            ),
        )
        h.storage.builds[row.build_id] = row
        renewals.append(row)
        return row

    h.store.claim = claim
    h.store.renew = renew
    h.pump._leases = leases.ThreadedBuildLeaseScopes(
        h.store,
        clock=lambda: h.clock.now,
        actors=lambda reference: h.actor.current,
        scheduler=scheduler,
    )
    return h, scheduler, renewals


def test_default_pump_owns_a_live_lease_scope_and_long_work_keeps_same_fence(monkeypatch):
    h, scheduler, renewals = long_harness()
    started = h.clock.now
    deadline = started + timedelta(seconds=1100)
    original_select = h.pump._selection.select

    def selection(*args):
        scheduler.advance(90)
        return original_select(*args)

    h.pump._selection.select = selection
    original_hold = h.authority.hold_exact

    @contextmanager
    def hold(scope, receipts, actor, dependencies, *, lease=None):
        assert lease is not None
        lease.limit(deadline)  # native adapter reports retention bound before expensive hold work
        scheduler.advance(120)
        with original_hold(scope, receipts, actor, dependencies, lease=lease) as held:
            held.valid_until = deadline
            yield held

    h.authority.hold_exact = hold
    original_build = h.service.build_dataset

    def build(*args, **kwargs):
        scheduler.advance(323)
        return original_build(*args, **kwargs)

    monkeypatch.setattr(h.service, "build_dataset", build)
    from cardbi.local_validation.dashboard import dataset_repository

    real_rebuild = dataset_repository.build_dataset

    def rebuild(*args, **kwargs):
        scheduler.advance(180)
        return real_rebuild(*args, **kwargs)

    monkeypatch.setattr(dataset_repository, "build_dataset", rebuild)
    finish = h.storage.finish

    def atomic_finish(context, receipt):
        assert not any(task.active for task in scheduler.tasks), (
            "heartbeat must quiesce BEFORE build X lock"
        )
        finish(context, receipt)

    h.storage.finish = atomic_finish
    status = h.api.submit(h.dataset.scope, h.context.actor, "long")
    assert h.pump.tick("worker")
    assert h.api.get(status.build_id, h.context.actor).state.value == "succeeded"
    assert h.clock.now - started >= timedelta(seconds=713)
    assert len(renewals) > 20 and {row.fence for row in renewals} == {1}
    assert all(
        row.owner == "worker" and row.lease_expires_at_utc <= min(row.expires_at_utc, deadline)
        for row in renewals
    )
    assert not any(task.active for task in scheduler.tasks)
    assert h.storage.builds[status.build_id].expires_at_utc == deadline


@pytest.mark.parametrize("failure", ["unknown", "cancel", "role", "deadline"])
def test_long_cpu_finishes_but_keeper_failure_never_publishes(monkeypatch, failure):
    h, scheduler, renewals = long_harness()
    original_build = h.service.build_dataset
    calls = []

    def build(*args, **kwargs):
        scheduler.advance(30)
        if failure == "unknown":
            h.store.renew = lambda *a, **k: (_ for _ in ()).throw(CommitUnknown())
        elif failure == "cancel":
            row = next(
                row for row in h.storage.builds.values() if row.build_id.startswith("build-")
            )
            h.storage.builds[row.build_id] = replace(row, state="failed", fence=row.fence + 1)
        elif failure == "role":
            from cardbi.contracts.access import ApplicationRole

            h.actor.current = replace(h.context.actor, role=ApplicationRole.ANALYST)
        else:
            h.pump._active_lease_for_test.limit(h.clock.now + timedelta(seconds=15))
        scheduler.advance(323)
        calls.append("finished-cpu")
        return original_build(*args, **kwargs)

    if failure == "deadline":
        original_open = h.pump._leases.hold

        @contextmanager
        def capture(record):
            with original_open(record) as lease:
                h.pump._active_lease_for_test = lease
                yield lease

        h.pump._leases.hold = capture
    monkeypatch.setattr(h.service, "build_dataset", build)
    status = h.api.submit(h.dataset.scope, h.context.actor, "long")
    assert h.pump.tick("worker")
    assert calls == ["finished-cpu"] and not h.storage.history and not h.storage.pointers
    assert h.storage.builds[status.build_id].state != "succeeded"
    assert not any(task.active for task in scheduler.tasks)


def test_keeper_failure_during_real_writer_preparation_blocks_staging(monkeypatch):
    h, scheduler, _ = long_harness()
    from cardbi.local_validation.dashboard import dataset_repository

    original = dataset_repository.build_dataset

    def slow(*args, **kwargs):
        h.store.renew = lambda *a, **k: (_ for _ in ()).throw(CommitUnknown())
        scheduler.advance(120)
        return original(*args, **kwargs)

    monkeypatch.setattr(dataset_repository, "build_dataset", slow)
    h.api.submit(h.dataset.scope, h.context.actor, "publication")
    assert h.pump.tick("worker")
    assert not h.storage.headers and not h.storage.history


def test_real_default_scheduler_runs_and_stops_only_its_own_callback():
    from threading import Event
    from cardbi.local_validation.dashboard.build_leases import ThreadRenewalScheduler

    called = Event()
    count = []

    def heartbeat():
        count.append(1)
        called.set()

    task = ThreadRenewalScheduler().start(0.001, heartbeat)
    try:
        assert called.wait(0.5)
    finally:
        task.stop()
    before = len(count)
    assert before > 0
    assert not Event().wait(0.01)
    assert len(count) == before


def test_unquiesced_metadata_renewal_vetoes_publication_write_gate(monkeypatch):
    h, scheduler, _ = long_harness()
    from cardbi.local_validation.dashboard import dataset_repository

    original = dataset_repository.build_dataset

    def prepared(*args, **kwargs):
        result = original(*args, **kwargs)
        for task in scheduler.tasks:
            if task.active:

                def cannot_join(task=task):
                    task.active = False
                    _fail(LocalErrorCode.LEASE_LOST)

                task.stop = cannot_join
        return result

    monkeypatch.setattr(dataset_repository, "build_dataset", prepared)
    h.api.submit(h.dataset.scope, h.context.actor, "blocked-join")
    assert h.pump.tick("worker")
    assert not h.storage.headers and not h.storage.history
