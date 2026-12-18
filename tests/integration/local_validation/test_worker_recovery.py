"""Parent-only SQL/native recovery gates; collection is not execution evidence."""

from datetime import UTC, datetime, timedelta
import os

import pytest
from sqlalchemy import func, select

from cardbi.local_validation.contracts import LocalErrorCode, LocalJobState
from cardbi.local_validation.control_contracts import ControlState
from cardbi.local_validation.repository import LocalRepositoryError
from cardbi.local_validation.schema import (
    local_event,
    local_job,
    local_source_attempt,
    local_report_snapshot,
)
from cardbi.local_validation.serialization import local_report_envelope_to_json
from cardbi.local_validation.snapshot_repository import MySqlLocalSnapshotRepository
from cardbi.local_validation.source import PersonalLocalSourceRunner
from tests.helpers.local_validation import principal
from tests.integration.local_validation.test_pipeline import (
    confirm,
    finish_thread,
    source_count,
    worker_fault_patch,
    services_case as _services_case,
)

services_case = _services_case  # Explicit fixture registration; no body runs at collection.

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.name != "nt", reason="synthetic Windows source/OS mutex"),
]


def resume(case, job_id):
    request = case.controls.submit_resume(job_id, principal(), "resume-" + job_id, "trace")
    worker = case.worker("offline-worker")
    assert worker.tick(datetime.now(UTC))
    return case.controls.get_control(request.request_id, principal())


def test_offline_terminal_observation_has_permanent_source_zero(services_case, monkeypatch):
    case = services_case
    job, worker = confirm(case)
    worker.tick(datetime.now(UTC))
    finish_thread(worker, policy=case.settings.policy)
    baseline = source_count(case)
    assert baseline == 1
    monkeypatch.setattr(
        PersonalLocalSourceRunner, "run", lambda *a, **k: pytest.fail("offline source")
    )
    result = resume(case, job.job_id)
    assert result.state is ControlState.COMPLETED and result.completion_recorded
    assert source_count(case) - baseline == 0
    assert case.jobs.inspect_job(job.job_id, principal()).state is LocalJobState.SUCCEEDED


def test_offline_after_input_commit_uses_original_build_generation(services_case, monkeypatch):
    case = services_case
    publish = MySqlLocalSnapshotRepository.publish
    attempted = []

    def fail_before_cas(self, envelope, revision):
        attempted.append(local_report_envelope_to_json(envelope))
        raise LocalRepositoryError(LocalErrorCode.COMMIT_UNKNOWN)

    job, worker = confirm(case)
    with worker_fault_patch(worker) as patch:
        patch.setattr(MySqlLocalSnapshotRepository, "publish", fail_before_cas)
        worker.tick(datetime.now(UTC))
        finish_thread(worker, policy=case.settings.policy)
    failed = case.jobs.inspect_job(job.job_id, principal())
    assert failed.state is LocalJobState.UNKNOWN
    assert all(u.input_receipt is not None for u in failed.units)
    baseline = source_count(case)
    assert baseline == 1
    monkeypatch.setattr(
        PersonalLocalSourceRunner, "run", lambda *a, **k: pytest.fail("offline source")
    )
    seen = []

    def recovered(self, envelope, revision):
        seen.append(local_report_envelope_to_json(envelope))
        return publish(self, envelope, revision)

    monkeypatch.setattr(MySqlLocalSnapshotRepository, "publish", recovered)
    status = resume(case, job.job_id)
    assert status.state is ControlState.COMPLETED
    assert seen == attempted and len(seen) == 1
    assert source_count(case) - baseline == 0
    with case.engine.connect() as connection:
        assert (
            connection.scalar(
                select(func.count())
                .select_from(local_event)
                .where(
                    local_event.c.correlation_id == status.request_id,
                    local_event.c.action == "control_completed",
                )
            )
            == 1
        )


def test_offline_published_before_closure_never_rebuilds_frozen_bytes(services_case, monkeypatch):
    case = services_case
    transition = case.jobs.transition

    def lose_job_close(job_id, owner, change):
        if change.state is LocalJobState.SUCCEEDED:
            raise LocalRepositoryError(LocalErrorCode.COMMIT_UNKNOWN)
        return transition(job_id, owner, change)

    job, worker = confirm(case)
    with worker_fault_patch(worker) as patch:
        patch.setattr(case.jobs, "transition", lose_job_close)
        worker.tick(datetime.now(UTC))
        finish_thread(worker, policy=case.settings.policy)
    failed = case.jobs.inspect_job(job.job_id, principal())
    assert failed.state is LocalJobState.UNKNOWN
    baseline = source_count(case)
    monkeypatch.setattr(
        PersonalLocalSourceRunner, "run", lambda *a, **k: pytest.fail("offline source")
    )
    monkeypatch.setattr(
        "cardbi.local_validation.recovery.LocalReportBuilder",
        lambda *a, **k: pytest.fail("published bytes must remain frozen"),
    )
    status = resume(case, job.job_id)
    assert status.state is ControlState.COMPLETED
    assert case.jobs.inspect_job(job.job_id, principal()).state is LocalJobState.SUCCEEDED
    assert source_count(case) - baseline == 0


def test_failed_build_job_reuses_other_jobs_same_input_publication_atomically(
    services_case, monkeypatch
):
    case = services_case

    def fail_build(*args, **kwargs):
        raise LocalRepositoryError(LocalErrorCode.QUALITY_FAILED)

    # A actually commits its input, then fails only the report build. Keep this
    # injected fault installed if its bounded source-job wait ever expires.
    job_a, worker_a = confirm(case)
    with worker_fault_patch(worker_a) as patch:
        patch.setattr("cardbi.local_validation.coordinator.LocalReportBuilder.build", fail_build)
        assert worker_a.tick(datetime.now(UTC))
        finish_thread(worker_a, policy=case.settings.policy)
    failed_a = case.jobs.inspect_job(job_a.job_id, principal())
    assert failed_a.state is LocalJobState.FAILED
    assert failed_a.safe_error is LocalErrorCode.QUALITY_FAILED
    receipts = tuple(unit.input_receipt for unit in failed_a.units)
    assert receipts and all(receipt is not None for receipt in receipts)
    baseline = source_count(case)
    assert baseline == 1
    assert case.controls.report_pointer(case.request, principal()).snapshot_id is None

    def forbid_source(*args, **kwargs):
        pytest.fail("same-input B and offline A must not invoke any source")

    # B has a distinct actual job/plan but exactly A's committed inputs. It is
    # the real creator of the one frozen publication, not synthetic SQL success.
    job_b, worker_b = confirm(case)
    assert job_b.job_id != job_a.job_id
    assert tuple(unit.input_receipt for unit in job_b.units) == receipts
    with worker_fault_patch(worker_b) as patch:
        patch.setattr(PersonalLocalSourceRunner, "run", forbid_source)
        assert worker_b.tick(datetime.now(UTC))
        finish_thread(worker_b, policy=case.settings.policy)
    published_b = case.jobs.inspect_job(job_b.job_id, principal())
    assert published_b.state is LocalJobState.SUCCEEDED and source_count(case) == baseline
    pointer = case.controls.report_pointer(case.request, principal())
    assert pointer.snapshot_id == published_b.snapshot_id
    frozen = local_report_envelope_to_json(case.reader.resolve(pointer.snapshot_id, principal()))
    with case.engine.connect() as connection:
        creator = connection.scalar(
            select(local_report_snapshot.c.job_id).where(
                local_report_snapshot.c.snapshot_id == pointer.snapshot_id
            )
        )
        attempts = connection.scalar(select(func.count()).select_from(local_source_attempt))
        snapshots = connection.scalar(select(func.count()).select_from(local_report_snapshot))
    assert creator == job_b.job_id and snapshots == 1 and attempts == 1

    # From here only offline continuation is exercised. Poison every rebuild,
    # republish and source route; delegate the atomic close to actual B producer.
    monkeypatch.setattr(PersonalLocalSourceRunner, "run", forbid_source)
    monkeypatch.setattr(
        "cardbi.local_validation.recovery.LocalReportBuilder",
        lambda *args, **kwargs: pytest.fail("cross-job reuse must not rebuild"),
    )
    monkeypatch.setattr(
        MySqlLocalSnapshotRepository,
        "publish",
        lambda *args, **kwargs: pytest.fail("cross-job reuse must not republish"),
    )
    actual_close = case.controls.finish_resume_reused
    calls = []

    def close(claim, job_id, actor, owner, fence, snapshot_id):
        assert job_id == job_a.job_id and actor == principal()
        assert owner and fence > failed_a.fencing_token and snapshot_id == pointer.snapshot_id
        calls.append(claim.request_id)
        return actual_close(claim, job_id, actor, owner, fence, snapshot_id)

    monkeypatch.setattr(case.controls, "finish_resume_reused", close)
    status = resume(case, job_a.job_id)
    assert status.state is ControlState.COMPLETED and status.completion_recorded
    assert calls == [status.request_id]
    recovered_a = case.jobs.inspect_job(job_a.job_id, principal())
    assert recovered_a.state is LocalJobState.SUCCEEDED
    assert recovered_a.snapshot_id == published_b.snapshot_id
    assert recovered_a.publication_receipt_id == published_b.publication_receipt_id
    assert tuple(unit.input_receipt for unit in recovered_a.units) == receipts
    assert source_count(case) - baseline == 0
    assert case.controls.report_pointer(case.request, principal()) == pointer
    assert (
        local_report_envelope_to_json(case.reader.resolve(pointer.snapshot_id, principal()))
        == frozen
    )
    with case.engine.connect() as connection:
        assert (
            connection.scalar(
                select(local_report_snapshot.c.job_id).where(
                    local_report_snapshot.c.snapshot_id == pointer.snapshot_id
                )
            )
            == job_b.job_id
        )
        assert connection.scalar(select(func.count()).select_from(local_source_attempt)) == attempts
        assert (
            connection.scalar(select(func.count()).select_from(local_report_snapshot)) == snapshots
        )
        assert (
            connection.scalar(
                select(func.count())
                .select_from(local_event)
                .where(
                    local_event.c.action == "reuse_completed",
                    local_event.c.object_ref == job_a.job_id,
                    local_event.c.correlation_id == pointer.snapshot_id,
                )
            )
            == 1
        )
        assert (
            connection.scalar(
                select(func.count())
                .select_from(local_event)
                .where(
                    local_event.c.action == "control_completed",
                    local_event.c.correlation_id == status.request_id,
                )
            )
            == 1
        )


def test_browser_worker_object_loss_does_not_reissue_confirmed_source(services_case):
    case = services_case
    job, original_worker = confirm(case)
    assert source_count(case) == 0
    del original_worker  # queue lifetime is durable, not tied to that caller
    replacement = case.worker("replacement-worker")
    replacement.tick(datetime.now(UTC))
    finish_thread(replacement, policy=case.settings.policy)
    assert case.jobs.inspect_job(job.job_id, principal()).state is LocalJobState.SUCCEEDED
    assert source_count(case) == 1
    status = resume(case, job.job_id)
    assert status.state is ControlState.COMPLETED and source_count(case) == 1


def test_offline_dependency_factories_have_no_runner_or_coordinator_graph(services_case):
    from types import FunctionType, MethodType
    from cardbi.local_validation.coordinator import LocalCoordinator

    seen, pending = set(), [services_case.recovery]
    while pending:
        value = pending.pop()
        if id(value) in seen:
            continue
        seen.add(id(value))
        assert not isinstance(value, (PersonalLocalSourceRunner, LocalCoordinator))
        if isinstance(value, MethodType):
            pending.extend((value.__self__, value.__func__))
        elif isinstance(value, FunctionType):
            pending.extend(cell.cell_contents for cell in value.__closure__ or ())
        elif isinstance(value, (tuple, list)):
            pending.extend(value)
        elif isinstance(value, dict):
            pending.extend(value.values())
        elif type(value).__module__.startswith("cardbi.local_validation"):
            pending.extend(vars(value).values() if hasattr(value, "__dict__") else ())
    assert source_count(services_case) == 0


@pytest.mark.parametrize("crash", ["unreserved", "reserved", "private-tombstone"])
def test_worker_restart_maintains_expired_owner_without_other_queued_job_and_reuses_same_attempts(
    services_case, crash
):
    case = services_case
    accepted, lost_worker = confirm(case)
    candidate = case.controls.peek_queued_for_preflight(datetime.now(UTC))
    case.planning.check_queued(candidate, principal())
    original_plan = candidate.plan
    claimed = case.jobs.claim_prechecked(
        accepted.job_id,
        "lost-before-source",
        datetime.now(UTC),
        original_plan.plan_sha256,
        candidate.coverage_state_sha256,
    )
    original_ids = tuple(unit.attempt.attempt_id for unit in claimed.units if unit.attempt)
    assert len(original_ids) == 1 and source_count(case) == 0
    if crash == "reserved":
        case.jobs.reserve_launch(original_ids[0], claimed.owner_token)
    elif crash == "private-tombstone":
        # An accepted protected private writer opened but no budget was reserved.
        # Never delete it, reseal it or replace the same attempt to enable launch.
        with case.source_store._begin(claimed.units[0].attempt):
            pass
    del lost_worker
    with case.engine.begin() as connection:
        # Fault injection in this isolated synthetic SQL fixture only. Source
        # has not run; no duplicate schema/types or service SQL is introduced.
        connection.execute(
            local_job.update()
            .where(local_job.c.job_id == claimed.job_id)
            .values(lease_expires_at_utc=datetime.now(UTC) - timedelta(microseconds=1))
        )
        assert (
            connection.scalar(
                select(func.count()).select_from(local_job).where(local_job.c.state == "queued")
            )
            == 0
        )
        before_count = connection.scalar(select(func.count()).select_from(local_source_attempt))
    replacement = case.worker("replacement-after-expiry")
    assert replacement.tick(datetime.now(UTC))
    finish_thread(replacement, policy=case.settings.policy)
    result = case.jobs.inspect_job(claimed.job_id, principal())
    assert tuple(unit.attempt.attempt_id for unit in result.units if unit.attempt) == original_ids
    assert case.controls.get_plan(original_plan.plan_id, principal()) == original_plan
    with case.engine.connect() as connection:
        assert (
            connection.scalar(select(func.count()).select_from(local_source_attempt))
            == before_count
        )
    if crash == "unreserved":
        assert result.state is LocalJobState.SUCCEEDED and source_count(case) == 1
        assert (
            result.fencing_token > claimed.fencing_token
            and result.owner_token != claimed.owner_token
        )
    elif crash == "reserved":
        assert result.state is LocalJobState.UNKNOWN and source_count(case) == 0
    else:
        assert result.state in (LocalJobState.FAILED, LocalJobState.UNKNOWN)
        assert source_count(case) == 0 and all(
            unit.attempt.reserved_at_utc is None for unit in result.units
        )
