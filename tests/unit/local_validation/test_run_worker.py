"""Worker orchestration uses injected synthetic ports, not a real source."""

from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from threading import Event, Thread

from cardbi.local_validation.dashboard.local_runs import worker as module
from tests.helpers.local_validation import principal
from tests.unit.local_validation.test_storage import synthetic_settings
from tests.unit.local_validation.test_run_report import unit as observed


class Repo:
    def __init__(self):
        self.run = {"run_id": "a" * 32, "actor_ref": principal().actor_ref,
            "created_at_utc": datetime.now(UTC), "owner": "b" * 32, "fence": 1,
            "state": "running", "parent_run_id": None,
            "units": [{"unit_id": "c" * 32, "attempt_id": "d" * 32,
                       "institution_id": "100570000001", "business_date": date(2026, 11, 1),
                       "state": "pending", "source_slot": None}]}
        self.calls = []

    def renew(self, *args):
        return True

    def get(self, *args):
        return self.run

    def reuse_existing(self, *args, **kwargs):
        self.calls.append(("reuse", kwargs))
        self.run["units"][0]["state"] = "reused"

    def finish_unit(self, *args, **kwargs):
        self.calls.append(("unit", kwargs))
        self.run["units"][0]["state"] = kwargs["state"]

    def finish_run(self, *args, **kwargs):
        self.calls.append(("run", kwargs))
        self.run["state"] = kwargs["state"]


def test_reused_csv_builds_current_run_report_without_any_cli(tmp_path, monkeypatch):
    repo = Repo()
    source = observed(date(2026, 11, 1), "one", "100570000001")
    monkeypatch.setattr(module, "reusable_unit", lambda *a, **k: source)
    monkeypatch.setattr(module, "collect_unit", lambda *a, **k: pytest.fail("source launched"))
    monkeypatch.setattr(module, "write_run_report", lambda *a, **k: "e" * 64)
    pump = module.LocalRunPump(synthetic_settings(tmp_path), repo,
        actors=SimpleNamespace(current_principal=lambda ref: principal()), worker_id="synthetic",
        data_domain="synthetic", legacy_jobs=None)
    pump.process(repo.run)
    assert [kind for kind, _ in repo.calls] == ["reuse", "run"]
    assert repo.calls[-1][1]["state"] == "ready"
    assert repo.calls[-1][1]["report_id"] == "e" * 64


def test_failure_stops_without_automatic_retry_or_report(tmp_path, monkeypatch):
    repo = Repo()
    monkeypatch.setattr(module, "reusable_unit", lambda *a, **k: None)
    calls = []
    def failed(*a, **k):
        calls.append(1)
        raise ValueError("SOURCE_FAILED")
    monkeypatch.setattr(module, "collect_unit", failed)
    monkeypatch.setattr(module, "write_run_report", lambda *a: pytest.fail("failed report"))
    pump = module.LocalRunPump(synthetic_settings(tmp_path), repo,
        actors=SimpleNamespace(current_principal=lambda ref: principal()), worker_id="synthetic",
        data_domain="synthetic", legacy_jobs=None)
    pump.process(repo.run)
    assert calls == [1]
    assert repo.run["state"] == "failed"


def test_close_during_claim_keeps_resources_owned_and_never_dispatches_after_close(tmp_path, monkeypatch):
    repo = Repo()
    entered, release = Event(), Event()
    def claim(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return repo.run
    repo.claim = claim
    mutex = SimpleNamespace(acquire=lambda: True, release=lambda: None)
    monkeypatch.setattr(module, "_NativeDomainMutex", lambda *args: mutex)
    pump = module.LocalRunPump(synthetic_settings(tmp_path), repo,
        actors=SimpleNamespace(current_principal=lambda ref: principal()), worker_id="synthetic",
        data_domain="synthetic", legacy_jobs=None)
    called = []
    monkeypatch.setattr(pump, "_process", lambda run: called.append(run))
    thread = Thread(target=lambda: pump.tick(datetime.now(UTC)))
    thread.start()
    assert entered.wait(5)
    try:
        with pytest.raises(RuntimeError, match="SHUTDOWN_PENDING"):
            pump.close()
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    assert called == []
    pump.close()


def test_uncertain_lease_start_remains_owned_until_delayed_thread_finishes(tmp_path, monkeypatch):
    from tests.unit.local_validation.dashboard.test_runtime_owner_graph import delayed_thread_factory
    allow, entered = Event(), Event()
    launchers = []
    repo = Repo()
    monkeypatch.setattr(module, 'Thread', delayed_thread_factory(allow, entered, launchers))
    pump = module.LocalRunPump(synthetic_settings(tmp_path), repo,
        actors=SimpleNamespace(current_principal=lambda ref: principal()), worker_id='synthetic',
        data_domain='synthetic', legacy_jobs=None)
    try:
        with pytest.raises(RuntimeError, match='uncertain-start'):
            pump.process(repo.run)
        with pytest.raises(RuntimeError, match='SHUTDOWN_PENDING'):
            pump.close()
        assert len(pump.leases) == 1 and pump.leases[0].stop.is_set()
    finally:
        allow.set()
        for launcher in launchers:
            launcher.join(2)
        for lease in pump.leases:
            if lease.thread.ident is not None:
                lease.thread.join(2)
    assert entered.is_set()
    pump.close()
