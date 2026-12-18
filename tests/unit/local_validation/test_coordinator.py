"""One confirmed source per missing unit, no suffix replay or late success."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from importlib import import_module
from threading import Event, Thread
from time import monotonic
import os

import pytest

from cardbi.local_validation.contracts import (
    LocalErrorCode,
    LocalJobState,
    LocalStage,
    LocalAttemptState,
)
from cardbi.local_validation.repository import LocalRepositoryError
from tests.helpers.local_validation import NOW, source_evidence
from tests.unit.local_validation.test_recovery import environment, Actors


def coordinator(env, runner_factory, monkeypatch=None):
    query, jobs, controls, authority, fixed, publisher, _ = env
    module = import_module("cardbi.local_validation.coordinator")
    from tests.unit.local_validation.test_planning import planning

    return module.LocalCoordinator(
        jobs,
        query,
        controls,
        planning(query),
        actor_authority=Actors(),
        runner_factory=runner_factory,
        inputs_factory=lambda job: fixed,
        source_authority=authority,
        publisher_factory=lambda job: publisher,
        clock=lambda: NOW,
    )


def claimed(env):
    env[1].job = replace(
        env[1].job,
        state=LocalJobState.RUNNING,
        owner_token="owner",
        worker_id="worker",
        fencing_token=1,
        lease_expires_at_utc=NOW + timedelta(seconds=30),
        units=tuple(
            replace(u, attempt=replace(u.attempt, state=LocalAttemptState.PLANNED))
            if u.attempt
            else u
            for u in env[1].job.units
        ),
    )
    return env[1].job


class Runner:
    def __init__(self, env, cancel, lease, *, fail=False, entered=None, release=None):
        self.env, self.cancel, self.lease, self.fail = env, cancel, lease, fail
        self.entered, self.release = entered, release
        self.count = 0

    def run(self, attempt, context):
        self.count += 1
        assert self.lease() and not self.cancel()
        assert context.owner_token == "owner" and context.fencing_token == 1
        if self.entered:
            self.entered.set()
        if self.release:
            assert self.release.wait(8)
        if self.fail:
            return source_evidence()
        self.env[1].job = replace(
            self.env[1].job,
            units=tuple(
                replace(u, attempt=replace(u.attempt, state=LocalAttemptState.EXTRACTED))
                if u.attempt == attempt
                else u
                for u in self.env[1].job.units
            ),
        )
        return replace(
            source_evidence(),
            attempt_id=attempt.attempt_id,
            reuse_key=attempt.reuse_key,
            state=LocalAttemptState.EXTRACTED,
            cleanup=replace(source_evidence().cleanup, attempt_id=attempt.attempt_id),
            safe_error=None,
            exit_code=0,
            raw_sha256="c" * 64,
            response_sha256="d" * 64,
            raw_size_bytes=0,
            authoritative_count=0,
        )


def test_first_source_failure_stops_all_suffixes_and_report_build():
    env = environment()
    runner = Runner(env, lambda: False, lambda: True, fail=True)
    service = coordinator(env, lambda job, cancel, lease: runner)
    result = service.run_claimed(claimed(env))
    assert runner.count == 1
    assert result.state in (LocalJobState.FAILED, LocalJobState.UNKNOWN)
    assert env[4].commits == 0 and env[5].publications == []


def test_filter_only_reuse_has_zero_source_and_uses_authenticated_completion():
    env = environment(True)
    query, jobs, controls, authority, fixed, publisher, _ = env
    query.report_pointer = lambda request, actor: import_module(
        "cardbi.local_validation.control_contracts"
    ).LocalReportPointerCandidate("snapshot", 9)
    calls = []

    @contextmanager
    def hold(snapshot, actor):
        from types import SimpleNamespace

        yield SimpleNamespace(
            envelope=SimpleNamespace(
                request=jobs.job.request,
                provenance=SimpleNamespace(receipts=tuple(u.input_receipt for u in jobs.job.units)),
            )
        )

    publisher.hold_publication = hold

    def reused(job_id, owner, fence, snapshot, actor):
        calls.append((owner, fence, snapshot))
        jobs.job = replace(jobs.job, state=LocalJobState.SUCCEEDED, snapshot_id=snapshot)
        return jobs.job

    controls.complete_reused_report = reused
    service = coordinator(env, lambda *args: pytest.fail("no source factory for complete input"))
    result = service.run_claimed(claimed(env))
    assert result.state is LocalJobState.SUCCEEDED
    assert calls == [("owner", 1, "snapshot")]
    assert authority.reads == fixed.commits == len(publisher.publications) == 0


def test_failing_heartbeat_contains_blocking_source_and_late_exit_zero_cannot_publish():
    env = environment()
    entered, release = Event(), Event()
    runner_ref, results = [], []

    def factory(job, cancel, lease):
        runner = Runner(env, cancel, lease, entered=entered, release=release)
        runner_ref.append(runner)
        return runner

    original = env[1].heartbeat

    def heartbeat(job_id, owner, now):
        if env[1].heartbeats:
            raise LocalRepositoryError(LocalErrorCode.COMMIT_UNKNOWN)
        original(job_id, owner, now)

    env[1].heartbeat = heartbeat
    service = coordinator(env, factory)
    thread = Thread(target=lambda: results.append(service.run_claimed(claimed(env))))
    thread.start()
    try:
        assert entered.wait(3)
        deadline = monotonic() + 7
        while runner_ref[0].lease() and monotonic() < deadline:
            Event().wait(0.02)
        assert not runner_ref[0].lease() and runner_ref[0].cancel()
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()
    assert len(results) == 1 and results[0].state is not LocalJobState.SUCCEEDED
    assert env[4].commits == len(env[5].publications) == 0
    assert runner_ref[0].count == 1


def test_cancellation_during_source_prevents_commit_and_suffix():
    env = environment()
    entered, release = Event(), Event()
    runner_ref, results = [], []

    def factory(job, cancel, lease):
        runner = Runner(env, cancel, lease, entered=entered, release=release)
        runner_ref.append(runner)
        return runner

    service = coordinator(env, factory)
    thread = Thread(target=lambda: results.append(service.run_claimed(claimed(env))))
    thread.start()
    try:
        assert entered.wait(3)
        env[1].job = replace(env[1].job, cancel_requested=True)
        deadline = monotonic() + 2
        while not runner_ref[0].cancel() and monotonic() < deadline:
            Event().wait(0.02)
        assert runner_ref[0].cancel()
    finally:
        release.set()
        thread.join(3)
    assert results[0].state is not LocalJobState.SUCCEEDED
    assert env[4].commits == len(env[5].publications) == 0


def test_stage_gap_refuses_suffix_without_disguising_its_source_stage():
    env = environment()
    jobs, runner_ref = env[1], []
    original = jobs.transition

    def transition(job_id, owner, change):
        stages = tuple(LocalStage)
        if change.state is LocalJobState.RUNNING and stages.index(change.stage) not in (
            stages.index(change.expected_stage),
            stages.index(change.expected_stage) + 1,
        ):
            raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
        return original(job_id, owner, change)

    jobs.transition = transition

    def factory(job, cancel, lease):
        runner = Runner(env, cancel, lease)
        runner_ref.append(runner)
        return runner

    result = coordinator(env, factory).run_claimed(claimed(env))
    assert sum(r.count for r in runner_ref) == 1
    assert env[4].commits == 1
    assert result.state is LocalJobState.FAILED
    assert result.safe_error is LocalErrorCode.PLAN_STALE
    assert env[5].publications == []


def test_expired_or_missing_committed_prefix_stops_before_next_source():
    env = environment()
    job = claimed(env)
    from tests.unit.local_validation.test_planning import receipt

    env[1].job = replace(
        job,
        units=(
            replace(job.units[0], input_receipt=receipt(job.units[0].reuse_key.launch_key)),
            *job.units[1:],
        ),
    )
    seen = []

    def refuse(receipts):
        seen.append(receipts)
        raise LocalRepositoryError(LocalErrorCode.SOURCE_INCOMPLETE)

    env[4].read_fixed = refuse
    runner = Runner(env, lambda: False, lambda: True)
    result = coordinator(env, lambda *args: runner).run_claimed(env[1].job)
    assert len(seen) == 1 and runner.count == 0
    assert result.state is LocalJobState.FAILED


@pytest.mark.parametrize("failure", [None, LocalErrorCode.COMMIT_UNKNOWN, LocalErrorCode.CANCELLED])
def test_confirmed_single_unit_builds_once_and_never_replays_publication(monkeypatch, failure):
    env = environment()
    job = claimed(env)
    from cardbi.contracts.report_input import DateWindow

    key = job.units[0].reuse_key.launch_key
    window = DateWindow(key.business_date, key.business_date)
    request = replace(
        job.request,
        window=window,
        institution_ids=(key.institution_id,),
        filters=replace(job.request.filters, window=window, institution_ids=(key.institution_id,)),
    )
    env[0].request = request
    env[1].job = replace(job, request=request, units=(job.units[0],))
    module = import_module("cardbi.local_validation.coordinator")
    seen = []

    class Builder:
        def __init__(self, inputs):
            pass

        def build(self, receipts, spec, *, generated_at_utc):
            seen.append((len(receipts), spec, generated_at_utc))
            return "model"

    def publish(envelope, revision):
        from types import SimpleNamespace

        env[5].publications.append((envelope, revision))
        if failure:
            raise LocalRepositoryError(failure)
        return SimpleNamespace(snapshot_id="snapshot", receipt_id="proof")

    monkeypatch.setattr(module, "LocalReportBuilder", Builder)
    env[5].publish = publish
    runner = Runner(env, lambda: False, lambda: True)
    result = coordinator(env, lambda *args: runner).run_claimed(env[1].job)
    assert seen == [(1, request, NOW)]
    assert env[5].publications == [("model", 7)]
    assert runner.count == env[4].commits == 1
    assert result.units[0].input_receipt is not None
    assert result.state is (
        LocalJobState.UNKNOWN
        if failure is LocalErrorCode.COMMIT_UNKNOWN
        else LocalJobState.CANCELLED
        if failure
        else LocalJobState.SUCCEEDED
    )


@pytest.mark.skipif(os.name != "nt", reason="actual synthetic Windows Job Object child")
def test_independent_heartbeat_contains_actual_synthetic_native_child(tmp_path):
    from tests.unit.local_validation.test_process import _run

    env = environment()
    ready = tmp_path / "synthetic-source-counter"
    outcomes = []
    original = env[1].heartbeat

    def heartbeat(job_id, owner, now):
        if ready.exists():
            raise LocalRepositoryError(LocalErrorCode.COMMIT_UNKNOWN)
        original(job_id, owner, now)

    env[1].heartbeat = heartbeat

    class NativeRunner(Runner):
        def run(self, attempt, context):
            self.count += 1
            outcome = _run(
                "import sys,time;from pathlib import Path;Path(sys.argv[1]).write_text('1');time.sleep(20)",
                {
                    "SYSTEMROOT": os.environ.get("SYSTEMROOT", "C:\\Windows"),
                    "TEMP": str(tmp_path),
                    "TMP": str(tmp_path),
                    "HOME": str(tmp_path),
                    "USERPROFILE": str(tmp_path),
                },
                timeout=15,
                arguments=(str(ready),),
                cancel=self.cancel,
                lease=self.lease,
            )
            outcomes.append(outcome)
            # Even a late complete-looking response cannot erase the lease fault.
            return replace(
                source_evidence(),
                state=LocalAttemptState.EXTRACTED,
                exit_code=0,
                safe_error=None,
                authoritative_count=0,
            )

    runners = []

    def factory(job, cancelled, valid):
        runner = NativeRunner(env, cancelled, valid)
        runners.append(runner)
        return runner

    result = coordinator(env, factory).run_claimed(claimed(env))
    assert ready.read_text() == "1" and len(outcomes) == 1
    assert outcomes[0].cleanup_confirmed and outcomes[0].active_process_count == 0
    assert result.state is LocalJobState.UNKNOWN and result.safe_error is LocalErrorCode.LEASE_LOST
    assert env[4].commits == len(env[5].publications) == 0 and runners[0].count == 1
