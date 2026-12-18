"""Parent-owned native fake-source gate. No SQL fixtures or live CLI are requested.

Authored for controller execution after Task2 acceptance. The ledger here is an
explicit protocol fixture; this file is not evidence of MySQL behavior.
"""

import os
from pathlib import Path

import pytest

from cardbi.local_validation.contracts import LocalAttemptState, LocalErrorCode
from tests.unit.local_validation.test_source import api, setup

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.name != "nt", reason="actual Windows Job/fake-source integration"),
]


def test_native_source_once_and_restart_never_increase_counter(tmp_path: Path) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    evidence = runner.run(attempt, context)
    assert evidence.state is LocalAttemptState.EXTRACTED
    with store.hold(attempt, evidence) as held:
        assert held.original.read() == b"synthetic,original\n"
    for _ in range(2):
        with pytest.raises(api().LocalSourceError) as failure:
            runner.run(attempt, context)
        assert failure.value.code is LocalErrorCode.RETRY_CONFIRMATION_REQUIRED
    assert child.counter.read_text() == "1" and ledger.reservations == 1
    proof = runner.inspect_local_cleanup(attempt)
    assert proof.active_process_count == 0 and proof.containment_verified is True
    assert proof.remote_effect_unknown is True


@pytest.mark.parametrize("failure_at", ["reserve", "contained", "resumed", "cleanup"])
def test_uncertain_budget_or_recording_never_replays_source(
    tmp_path: Path, failure_at: str
) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    ledger.failure = failure_at
    with pytest.raises(api().LocalSourceError) as failure:
        runner.run(attempt, context)
    assert failure.value.code is LocalErrorCode.COMMIT_UNKNOWN
    ledger.failure = None
    with pytest.raises(api().LocalSourceError):
        runner.run(attempt, context)
    assert ledger.reservations == 1
    assert (child.counter.read_text() if child.counter.exists() else "0") == (
        "1" if failure_at == "cleanup" else "0"
    )
    if failure_at == "cleanup":
        assert runner.inspect_local_cleanup(attempt).active_process_count == 0


@pytest.mark.parametrize("scenario", ["timeout", "late", "descendant"])
def test_native_abort_or_parent_exit_never_admits_candidate(tmp_path: Path, scenario: str) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path, scenario)
    evidence = runner.run(attempt, context)
    assert evidence.state is not LocalAttemptState.EXTRACTED
    assert evidence.authoritative_count is None and child.counter.read_text() == "1"
    assert evidence.cleanup.active_process_count == 0
    assert evidence.cleanup.containment_verified is True
    if scenario == "late":
        assert evidence.exit_code == 0 and evidence.timed_out is True
        assert (settings.temp_root / "synthetic-attempt.csv").exists()
    with pytest.raises(api().LocalSourceError):
        with store.hold(attempt, evidence):
            pytest.fail("aborted source admitted")


def test_crash_window_after_local_claim_stays_closed(tmp_path: Path) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    # Process dies after durable local claim, before invoking the budget port.
    with store._begin(attempt):
        pass
    with pytest.raises(api().LocalSourceError):
        runner.run(attempt, context)
    assert ledger.reservations == 0 and not child.counter.exists()
    proof = runner.inspect_local_cleanup(attempt)
    assert proof.active_process_count is None and proof.containment_verified is False
