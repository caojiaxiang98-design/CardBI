"""One-shot bridge tests use only synthetic settings and a fake source port."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from cardbi.local_validation.contracts import LocalAttemptState
from cardbi.local_validation.dashboard.local_runs.source import LaunchLedger, attempt_for, collect_unit
from tests.unit.local_validation.test_storage import synthetic_settings


def context():
    return {"run_id": "a" * 32, "actor_ref": "synthetic-admin", "created_at_utc": datetime.now(UTC),
            "owner": "synthetic-owner", "fence": 1}, {
        "attempt_id": "b" * 32, "unit_id": "c" * 32, "institution_id": "100570000001",
        "business_date": "2026-10-17", "ordinal": 0}


def test_source_budget_is_reserved_once_and_native_attempt_binding_is_preserved(tmp_path):
    settings = synthetic_settings(tmp_path)
    run, unit = context()
    attempt = attempt_for(settings, run, unit, binding_generation="synthetic-binding")

    class Repository:
        calls = 0

        def reserve_launch(self, attempt_id, owner):
            self.calls += 1
            if self.calls > 1:
                raise ValueError("ALREADY_RESERVED")
            return {"reserved_at_utc": datetime.now(UTC)}

    repo = Repository()
    ledger = LaunchLedger(repo, attempt)
    reserved = ledger.reserve_launch(attempt.attempt_id, run["owner"])
    assert reserved.state is LocalAttemptState.LAUNCH_RESERVED
    assert reserved.job_id == run["run_id"]
    assert reserved.confirmed_by == run["actor_ref"]
    with pytest.raises(ValueError, match="ALREADY_RESERVED"):
        ledger.reserve_launch(attempt.attempt_id, run["owner"])


def test_failed_child_never_uses_a_successful_file_fallback(tmp_path, monkeypatch):
    from cardbi.local_validation.dashboard.local_runs import source
    settings = synthetic_settings(tmp_path)
    run, unit = context()

    class Runner:
        def __init__(self, *args, **kwargs):
            pass

        def run(self, *args):
            return SimpleNamespace(exit_code=1, timed_out=False, cancel_requested=False,
                                   cleanup=SimpleNamespace(containment_verified=True,
                                                           active_process_count=0))

    monkeypatch.setattr(source, "PersonalLocalSourceRunner", Runner)
    monkeypatch.setattr(source, "profile_generation", lambda settings: "synthetic-binding")
    monkeypatch.setattr(source, "load_observed_export", lambda *a, **k: pytest.fail("used fallback"))
    with pytest.raises(ValueError, match="SOURCE_FAILED"):
        collect_unit(settings, object(), run, unit, lease_valid=lambda: True,
                     cancellation_requested=lambda: False)
