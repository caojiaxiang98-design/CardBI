"""Slice C controller-only SQL cases; worker authors/collects, never executes."""

from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from cardbi.local_validation.contracts import (
    LocalErrorCode,
    LocalJobState,
    LocalStage,
    LocalTransition,
)
from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError
from cardbi.local_validation.schema import (
    local_source_attempt,
    local_report_snapshot,
    local_job_unit,
)
from tests.helpers.local_validation import NOW, principal
from tests.integration.local_validation.conftest import synthetic_plan
from tests.integration.local_validation.test_inputs import (
    inputs_case,  # noqa: F401 -- fixture registration only
    inputs_dependencies,  # noqa: F401 -- fixture registration only
)
from tests.integration.local_validation.test_snapshots import snapshots  # noqa: F401

pytestmark = pytest.mark.integration


def _unit_cycle_setup_now():
    # Actual input fixture commits at NOW and owns a lease ending NOW+30s.
    # Do not move the producer transition onto its strict expiry boundary.
    return NOW + timedelta(seconds=1)


def _attach_input_fixture_scope(connection, receipt):
    """Complete ONLY this test's input-ledger fixture for queue job decoding.

    register() intentionally does not create queue filter rows. Follow the
    committed input's actual linkage; do not substitute a plan/job or receipt.
    """
    from cardbi.local_validation.schema import local_input_version, local_job, local_job_filter

    linked = (
        connection.execute(
            select(local_job.c.job_id, local_job.c.plan_id)
            .join(local_source_attempt, local_source_attempt.c.job_id == local_job.c.job_id)
            .join(
                local_input_version,
                local_input_version.c.attempt_id == local_source_attempt.c.attempt_id,
            )
            .where(
                local_input_version.c.input_version_id == receipt.input_version_id,
                local_input_version.c.receipt_id == receipt.receipt_id,
                local_source_attempt.c.attempt_id == receipt.attempt_id,
                local_source_attempt.c.institution_id
                == receipt.reuse_key.launch_key.institution_id,
                local_source_attempt.c.business_date == receipt.reuse_key.launch_key.business_date,
            )
        )
        .mappings()
        .first()
    )
    assert linked is not None, "synthetic input fixture linkage missing"
    connection.execute(
        local_job_filter.insert().values(
            plan_id=linked["plan_id"],
            job_id=linked["job_id"],
            dimension="institution",
            institution_id="",
            value=receipt.reuse_key.launch_key.institution_id,
        )
    )


@pytest.mark.parametrize("outcome", ["reclaim", "reject", "reserved", "drift"])
def test_expired_owner_before_reservation_preserves_original_allowance(
    local_schema, monkeypatch, outcome
):
    """Controller SQL only: no native/source invocation, no extra queued job."""
    from cardbi.local_validation import repository as module
    from cardbi.local_validation.schema import local_plan, local_launch_event, local_source_unit

    plan = synthetic_plan()
    clock = [plan.created_at_utc + timedelta(seconds=1)]
    monkeypatch.setattr(module, "_now", lambda: clock[0])
    jobs = MySqlLocalJobRepository(local_schema)
    jobs.save_plan(plan)
    queued = jobs.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "crash-before-reserve")
    with local_schema.connect() as connection:
        original = connection.execute(
            select(local_plan.c.coverage_state_sha256).where(local_plan.c.plan_id == plan.plan_id)
        ).scalar_one()
    claimed = jobs.claim_prechecked(
        queued.job_id, "first-worker", clock[0], plan.plan_sha256, original
    )
    assert claimed is not None
    identities = tuple(u.attempt.attempt_id for u in claimed.units)
    claimed = jobs.transition(
        claimed.job_id,
        claimed.owner_token,
        LocalTransition(
            claimed.state,
            claimed.stage,
            LocalJobState.RUNNING,
            LocalStage.COLLECTING,
            clock[0],
            claimed.fencing_token,
        ),
    )
    if outcome == "reserved":
        jobs.reserve_launch(identities[0], claimed.owner_token)  # ledger only, NO source/CLI
    clock[0] = claimed.lease_expires_at_utc + timedelta(seconds=1)
    assert jobs.maintain_expired_owners(clock[0]) is True
    assert jobs.maintain_expired_owners(clock[0]) is False
    with local_schema.connect() as connection:
        recovered = jobs._job(connection, claimed.job_id)
        current = jobs._coverage(connection, plan)
        assert (
            connection.execute(
                select(local_plan.c.coverage_state_sha256).where(
                    local_plan.c.plan_id == plan.plan_id
                )
            ).scalar_one()
            == original
        )
        assert tuple(u.attempt.attempt_id for u in recovered.units) == identities
        assert connection.execute(
            select(func.count()).select_from(local_source_attempt)
        ).scalar_one() == len(identities)
        assert connection.execute(
            select(func.count()).select_from(local_launch_event)
        ).scalar_one() == (1 if outcome == "reserved" else 0)
    if outcome == "reserved":
        assert recovered.state is LocalJobState.UNKNOWN
        assert (
            jobs.claim_prechecked(
                claimed.job_id, "second-worker", clock[0], plan.plan_sha256, current
            )
            is None
        )
        return
    assert recovered.state is LocalJobState.QUEUED and recovered.stage is LocalStage.PREFLIGHT
    assert recovered.created_at_utc == queued.created_at_utc
    if outcome == "reject":
        failed = jobs.reject_queued_preflight(
            claimed.job_id, principal(), plan.plan_sha256, LocalErrorCode.PLAN_STALE, clock[0]
        )
        assert failed.state is LocalJobState.FAILED
        assert (
            jobs.reject_queued_preflight(
                claimed.job_id, principal(), plan.plan_sha256, LocalErrorCode.PLAN_STALE, clock[0]
            )
            == failed
        )
        with local_schema.connect() as connection:
            assert all(
                u.attempt.state.value == "cancelled"
                for u in jobs._job(connection, claimed.job_id).units
            )
            assert (
                connection.execute(
                    select(func.count())
                    .select_from(local_source_unit)
                    .where(local_source_unit.c.active_attempt_id.is_not(None))
                ).scalar_one()
                == 0
            )
    else:
        if outcome == "drift":
            with local_schema.begin() as connection:
                connection.execute(
                    local_source_unit.update().values(generation=local_source_unit.c.generation + 1)
                )
        again = jobs.claim_prechecked(
            claimed.job_id, "second-worker", clock[0], plan.plan_sha256, current
        )
        if outcome == "drift":
            assert again is None
        else:
            assert again is not None and again.fencing_token > claimed.fencing_token
            assert again.owner_token != claimed.owner_token
            assert tuple(u.attempt.attempt_id for u in again.units) == identities
    with local_schema.connect() as connection:
        assert connection.execute(
            select(func.count()).select_from(local_source_attempt)
        ).scalar_one() == len(identities)
        assert (
            connection.execute(select(func.count()).select_from(local_launch_event)).scalar_one()
            == 0
        )


@pytest.mark.parametrize(
    "case", ["prefix-1", "prefix-2", "uncommitted-prefix", "reserved-target", "all-complete"]
)
def test_committed_unit_cycle_requires_real_prefix_and_fresh_target(inputs_case, monkeypatch, case):  # noqa: F811
    """Real input commits + queue allocation; no CLI or manufactured input receipt.

    Prefix lengths one/two cover the repeatable edge at distinct serial positions.
    Negative mutations are explicit fixture fault injection, not source execution.
    """
    from cardbi.local_validation import repository as module

    engine, inputs, _, register = inputs_case
    now = _unit_cycle_setup_now()
    monkeypatch.setattr(module, "_now", lambda: now)
    jobs = MySqlLocalJobRepository(engine)
    plan = synthetic_plan()
    count = len(plan.units) if case == "all-complete" else 2 if case == "prefix-2" else 1
    receipts = []
    for key in plan.request.launch_keys[:count]:
        candidate = register(
            institution=key.institution_id,
            day=key.business_date,
            trace=f"cycle-{key.institution_id}-{key.business_date}",
        )
        receipt = inputs.commit(candidate)
        receipts.append(receipt)
        with engine.begin() as connection:
            _attach_input_fixture_scope(connection, receipt)
        # Close the synthetic producer's report job after its successful input
        # commit. Do not reset its source budget or fake a publication success.
        with engine.connect() as connection:
            previous = jobs._job(connection, jobs._attempt(connection, receipt.attempt_id).job_id)
        jobs.transition(
            previous.job_id,
            previous.owner_token,
            LocalTransition(
                previous.state,
                previous.stage,
                LocalJobState.FAILED,
                previous.stage,
                now,
                previous.fencing_token,
                safe_error=LocalErrorCode.QUALITY_FAILED,
            ),
        )
    reuse = receipts[0].reuse_key
    plan = replace(
        plan,
        created_at_utc=NOW,
        expires_at_utc=NOW + timedelta(minutes=10),
        binding_generation=reuse.binding_generation,
        artifact_sha256=reuse.artifact_sha256,
        capability_sha256=reuse.capability_sha256,
        units=tuple(
            replace(
                unit,
                reuse_key=replace(reuse, launch_key=unit.reuse_key.launch_key),
                input_receipt=receipts[i] if i < count else None,
            )
            for i, unit in enumerate(plan.units)
        ),
    )
    jobs.save_plan(plan)
    queued = jobs.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), f"cycle-{case}")
    job = jobs.claim("cycle-worker", now)
    assert job is not None and job.job_id == queued.job_id
    assert all(unit.attempt is None for unit in job.units[:count])
    for stage in (LocalStage.COLLECTING, LocalStage.VALIDATING, LocalStage.INPUT_COMMITTING):
        job = jobs.transition(
            job.job_id,
            job.owner_token,
            LocalTransition(
                job.state, job.stage, LocalJobState.RUNNING, stage, now, job.fencing_token
            ),
        )
    if case == "uncommitted-prefix":
        with engine.begin() as connection:
            connection.execute(
                local_job_unit.update()
                .where(local_job_unit.c.unit_id == job.units[0].unit_id)
                .values(input_version_id=None)
            )
    if case == "reserved-target":
        with engine.begin() as connection:
            connection.execute(
                local_source_attempt.update()
                .where(local_source_attempt.c.attempt_id == job.units[count].attempt.attempt_id)
                .values(reserved_at_utc=now)
            )
    with engine.connect() as connection:
        before = (
            connection.execute(
                select(local_source_attempt).order_by(local_source_attempt.c.attempt_id)
            )
            .mappings()
            .all()
        )
    change = LocalTransition(
        LocalJobState.RUNNING,
        LocalStage.INPUT_COMMITTING,
        LocalJobState.RUNNING,
        LocalStage.COLLECTING,
        now,
        job.fencing_token,
    )
    if case.startswith("prefix-"):
        cycled = jobs.transition(job.job_id, job.owner_token, change)
        assert cycled.stage is LocalStage.COLLECTING
        with engine.connect() as connection:
            assert (
                jobs._transition_readback_tx(connection, job.job_id, job.owner_token, change)
                == cycled
            )
    else:
        with pytest.raises(LocalRepositoryError):
            jobs.transition(job.job_id, job.owner_token, change)
        with engine.connect() as connection:
            assert jobs._job(connection, job.job_id).stage is LocalStage.INPUT_COMMITTING
    with engine.connect() as connection:
        assert (
            connection.execute(
                select(local_source_attempt).order_by(local_source_attempt.c.attempt_id)
            )
            .mappings()
            .all()
            == before
        )


def test_preflight_rejection_and_replay_allocate_no_source(local_schema, monkeypatch):
    from cardbi.local_validation import repository as module

    plan = synthetic_plan()
    now = plan.created_at_utc + timedelta(seconds=1)
    monkeypatch.setattr(module, "_now", lambda: now)
    jobs = MySqlLocalJobRepository(local_schema)
    jobs.save_plan(plan)
    job = jobs.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "queue-hook-g1")
    failed = jobs.reject_queued_preflight(
        job.job_id, principal(), plan.plan_sha256, LocalErrorCode.PLAN_STALE, now
    )
    assert failed.state is LocalJobState.FAILED
    assert (
        jobs.reject_queued_preflight(
            job.job_id,
            principal(),
            plan.plan_sha256,
            LocalErrorCode.PLAN_STALE,
            now + timedelta(seconds=1),
        )
        == failed
    )
    with local_schema.connect() as connection:
        assert (
            connection.execute(select(func.count()).select_from(local_source_attempt)).scalar_one()
            == 0
        )


def test_prechecked_claim_exact_job_and_coverage_before_allocation(local_schema, monkeypatch):
    from cardbi.local_validation import repository as module

    plan = synthetic_plan()
    now = plan.created_at_utc + timedelta(seconds=1)
    monkeypatch.setattr(module, "_now", lambda: now)
    jobs = MySqlLocalJobRepository(local_schema)
    jobs.save_plan(plan)
    job = jobs.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "queue-hook-prechecked")
    with local_schema.connect() as connection:
        coverage = jobs._coverage(connection, plan)
    assert jobs.claim_prechecked("different-job", "worker", now, plan.plan_sha256, coverage) is None
    with local_schema.connect() as connection:
        assert (
            connection.execute(select(func.count()).select_from(local_source_attempt)).scalar_one()
            == 0
        )
    claimed = jobs.claim_prechecked(job.job_id, "worker", now, plan.plan_sha256, coverage)
    assert claimed is not None and claimed.job_id == job.job_id
    assert claimed.state is LocalJobState.RUNNING
    assert all(unit.attempt is not None for unit in claimed.units)


@pytest.mark.parametrize("rollback", [False, True])
def test_held_reuse_closes_and_observes_same_gated_connection(snapshots, monkeypatch, rollback):  # noqa: F811
    from cardbi.local_validation import repository as module

    snapshots.collect_synthetic()
    writer, envelope, creator_id = snapshots.make()
    receipt = writer.publish(envelope, 0)
    # A new exact-input job has a distinct durable plan/job; no creator rewrite.
    _, _, target_id = snapshots.make(generation=2)
    now = NOW + timedelta(minutes=1)
    monkeypatch.setattr(module, "_now", lambda: now)
    jobs = MySqlLocalJobRepository(snapshots.engine, published_reader=writer)
    with snapshots.engine.connect() as connection:
        attempts_before = connection.execute(
            select(func.count()).select_from(local_source_attempt)
        ).scalar_one()
    escaped = None
    with jobs._hold_reuse_completion(
        target_id, "synthetic-owner", 7, envelope.snapshot_id, principal()
    ) as close:
        escaped = close

        def operation(connection):
            completed = close(connection)
            assert completed.state is LocalJobState.SUCCEEDED
            assert completed.publication_receipt_id == receipt.receipt_id
            if rollback:
                raise RuntimeError("synthetic-consumer-rollback")
            return completed

        if rollback:
            with pytest.raises(RuntimeError, match="synthetic-consumer-rollback"):
                jobs._write(operation, lambda connection: None)
        else:
            result = jobs._write(operation, lambda connection: None)
            assert jobs._write(close, lambda connection: None) == result
    with snapshots.engine.connect() as connection:
        with pytest.raises(LocalRepositoryError):
            escaped(connection)
        assert (
            connection.execute(
                select(local_report_snapshot.c.job_id).where(
                    local_report_snapshot.c.snapshot_id == envelope.snapshot_id
                )
            ).scalar_one()
            == creator_id
        )
        assert (
            connection.execute(select(func.count()).select_from(local_source_attempt)).scalar_one()
            == attempts_before
        )
        target = jobs._job(connection, target_id)
        assert target.state is (LocalJobState.RUNNING if rollback else LocalJobState.SUCCEEDED)
    if not rollback:
        with jobs._hold_terminal_resume_observation(target_id, principal()) as observe:
            assert jobs._write(observe, lambda connection: None) == result
