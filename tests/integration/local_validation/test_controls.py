"""Synthetic SQL cases: authored/collect-only by slice B; parent executes."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, func

from cardbi.local_validation.contracts import LocalErrorCode
from cardbi.local_validation.control_contracts import ControlState, ControlTerminalState
from cardbi.local_validation.repository import LocalRepositoryError
from tests.helpers.local_validation import principal
from tests.integration.local_validation.conftest import synthetic_plan
from tests.integration.local_validation.test_inputs import (
    inputs_case,  # noqa: F401 -- explicit fixture registration, no execution at import
    inputs_dependencies,  # noqa: F401 -- explicit fixture registration
)
from tests.integration.local_validation.test_snapshots import snapshots  # noqa: F401
from tests.integration.local_validation.test_snapshot_file_artifacts import (
    protected_artifacts,  # noqa: F401 -- actual aggregate provider fixture
    publisher,
)

pytestmark = pytest.mark.integration


def repository(engine):
    from cardbi.local_validation.control_repository import MySqlLocalControlRepository

    class Authority:
        def current_principal(self, actor_ref):
            assert actor_ref == principal().actor_ref
            return principal()

    return MySqlLocalControlRepository(engine, actor_authority=Authority())


def test_control_submission_replay_and_scope_conflict(local_schema):
    repo = repository(local_schema)
    spec = synthetic_plan().request
    first = repo.submit_preview(spec, principal(), "same-key", "trace")
    assert first.state is ControlState.QUEUED
    assert repo.submit_preview(spec, principal(), "same-key", "trace2") == first
    with pytest.raises(LocalRepositoryError):
        repo.submit_preview(
            replace(spec, filters=replace(spec.filters, card_types=("VISA",))),
            principal(),
            "same-key",
            "trace",
        )
    with pytest.raises(LocalRepositoryError):
        repo.get_control(first.request_id, replace(principal(), actor_ref="other"))


def test_control_claim_renew_and_terminal_share_deterministic_chain(local_schema):
    from cardbi.local_validation.schema import local_event

    repo = repository(local_schema)
    status = repo.submit_preview(synthetic_plan().request, principal(), "key", "trace")
    now = datetime.now(UTC)
    repo._clock = lambda: now
    claim = repo.claim_control("worker", now)
    assert claim.request_id == status.request_id
    assert repo.claim_control("other", now) is None
    now += timedelta(seconds=1)
    renewed = repo.renew_control(claim, now)
    now += timedelta(seconds=1)
    with pytest.raises(LocalRepositoryError):
        repo.renew_control(claim, now)
    done = repo.finish_control(renewed, ControlTerminalState.FAILED, LocalErrorCode.PLAN_STALE)
    assert done.completion_recorded and done.state is ControlState.FAILED
    assert (
        repo.finish_control(renewed, ControlTerminalState.FAILED, LocalErrorCode.PLAN_STALE) == done
    )
    with local_schema.connect() as connection:
        assert (
            connection.execute(
                select(func.count())
                .select_from(local_event)
                .where(local_event.c.correlation_id == status.request_id)
            ).scalar_one()
            == 4
        )


def test_control_capacity_independent_of_jobs_and_no_attempt_allocation(local_schema):
    from cardbi.local_validation.schema import local_source_attempt, local_job

    repo = repository(local_schema)
    spec = synthetic_plan().request
    for i in range(20):
        repo.submit_preview(spec, principal(), "key-" + str(i), "trace")
    with pytest.raises(LocalRepositoryError) as error:
        repo.submit_preview(spec, principal(), "overflow", "trace")
    assert error.value.code is LocalErrorCode.LIMIT_EXCEEDED
    with local_schema.connect() as connection:
        for table in (local_source_attempt, local_job):
            assert connection.execute(select(func.count()).select_from(table)).scalar_one() == 0


def test_finish_plan_promotes_all_stamps_with_terminal_or_rolls_back(local_schema):
    from cardbi.local_validation.schema import local_control_request
    from cardbi.local_validation.control_contracts import local_control_policy_sha256

    repo = repository(local_schema)
    plan = synthetic_plan()
    status = repo.submit_preview(plan.request, principal(), "key", "trace")
    plan = replace(plan, created_at_utc=datetime.now(UTC), expires_at_utc=status.expires_at_utc)
    claim = repo.claim_control("worker", datetime.now(UTC))
    done = repo.finish_plan(claim, plan, None)
    assert done.state is ControlState.COMPLETED and done.plan_id == plan.plan_id
    with local_schema.connect() as connection:
        row = (
            connection.execute(
                select(local_control_request).where(
                    local_control_request.c.request_id == status.request_id
                )
            )
            .mappings()
            .one()
        )
    assert row["result_complete"] is False
    assert row["policy_sha256"] == local_control_policy_sha256(plan.policy)
    assert all(
        row[name] is not None
        for name in (
            "result_plan_id",
            "result_complete",
            "coverage_generation",
            "binding_generation",
            "artifact_sha256",
            "capability_sha256",
            "policy_sha256",
            "checked_at_utc",
        )
    )


def test_dimensions_freezes_empty_partial_options_without_raw_or_source(local_schema):
    from cardbi.local_validation.api_models import Pagination
    from cardbi.local_validation.contracts import LocalDimensionOptions, LocalDimensionScope

    repo = repository(local_schema)
    original = synthetic_plan()
    repo._jobs.save_plan(original)
    request = repo.submit_dimensions(original.plan_id, principal(), "dimensions-key", "trace")
    claim = repo.claim_control("worker", datetime.now(UTC))
    result = synthetic_plan()
    result = replace(
        result, created_at_utc=datetime.now(UTC), expires_at_utc=request.expires_at_utc
    )
    options = LocalDimensionOptions(LocalDimensionScope(result.request, ()), (), (), False)
    repo.finish_plan(claim, result, options)
    first = repo.get_options(request.request_id, principal(), Pagination(1, 0))
    assert first.plan_id == original.plan_id and first.result_plan_id == result.plan_id
    assert first.options.items == () and first.options.has_more is False
    assert first.complete is False and first.input_version_ids == ()
    assert (
        repo.submit_dimensions(
            original.plan_id, principal(), "dimensions-key", "other-trace"
        ).request_id
        == request.request_id
    )
    assert repo.get_plan(original.plan_id, principal()) == original


def test_result_and_plan_rollback_if_terminal_insert_fails(local_schema, monkeypatch):
    from cardbi.local_validation.schema import local_control_request, local_plan

    repo = repository(local_schema)
    plan = synthetic_plan()
    request = repo.submit_preview(plan.request, principal(), "key", "trace")
    plan = replace(plan, created_at_utc=datetime.now(UTC), expires_at_utc=request.expires_at_utc)
    claim = repo.claim_control("worker", datetime.now(UTC))
    original_insert = repo._insert_event

    def refuse_terminal(connection, event):
        if event.action == "control_completed":
            raise LocalRepositoryError(LocalErrorCode.COMMIT_UNKNOWN)
        original_insert(connection, event)

    with monkeypatch.context() as patch:
        patch.setattr(repo, "_insert_event", refuse_terminal)
        with pytest.raises(LocalRepositoryError):
            repo.finish_plan(claim, plan, None)
    with local_schema.connect() as connection:
        header = (
            connection.execute(
                select(local_control_request).where(
                    local_control_request.c.request_id == request.request_id
                )
            )
            .mappings()
            .one()
        )
        assert header["result_plan_id"] is None and header["result_complete"] is None
        assert (
            connection.execute(
                select(local_plan.c.plan_id).where(local_plan.c.plan_id == plan.plan_id)
            ).first()
            is None
        )
    assert repo.get_control(request.request_id, principal()).completion_recorded is False


@pytest.mark.parametrize("operation", ["submit", "terminal"])
def test_unknown_commit_ack_reads_exact_control_effects_without_rewrite(
    local_schema, monkeypatch, operation
):
    from contextlib import contextmanager
    from pymysql.err import OperationalError
    from sqlalchemy.exc import OperationalError as SqlOperationalError
    from cardbi.local_validation.schema import local_event

    repo = repository(local_schema)
    spec = synthetic_plan().request
    if operation == "terminal":
        status = repo.submit_preview(spec, principal(), "key", "trace")
        claim = repo.claim_control("worker", datetime.now(UTC))
    begin = local_schema.begin
    writes = []

    @contextmanager
    def committed_without_ack():
        with begin() as connection:
            yield connection
        writes.append("committed")
        raise SqlOperationalError(
            None, None, OperationalError(2013, "synthetic ACK loss"), connection_invalidated=True
        )

    with monkeypatch.context() as patch:
        patch.setattr(local_schema, "begin", committed_without_ack)
        if operation == "submit":
            status = repo.submit_preview(spec, principal(), "key", "trace")
            assert status.state is ControlState.QUEUED
        else:
            status = repo.finish_control(
                claim, ControlTerminalState.FAILED, LocalErrorCode.PLAN_STALE
            )
            assert status.state is ControlState.FAILED
    assert writes == ["committed"]
    with local_schema.connect() as connection:
        assert connection.execute(
            select(func.count())
            .select_from(local_event)
            .where(local_event.c.correlation_id == status.request_id)
        ).scalar_one() == (1 if operation == "submit" else 3)


def test_expired_unclaimed_request_gets_one_terminal_and_no_claim(local_schema):
    from cardbi.local_validation.control_repository import MySqlLocalControlRepository

    now = datetime.now(UTC)
    repo = MySqlLocalControlRepository(local_schema, clock=lambda: now)
    status = repo.submit_preview(synthetic_plan().request, principal(), "key", "trace")
    now += timedelta(seconds=600)
    assert repo.claim_control("worker", now) is None
    expired = repo.get_control(status.request_id, principal())
    assert expired.state is ControlState.EXPIRED and expired.completion_recorded


def test_expired_control_claim_can_be_reclaimed_but_old_owner_stays_fenced(local_schema):
    repo = repository(local_schema)
    now = datetime.now(UTC)
    repo._clock = lambda: now
    status = repo.submit_preview(synthetic_plan().request, principal(), "key", "trace")
    first = repo.claim_control("worker", now)
    now += timedelta(seconds=30)
    second = repo.claim_control("other", now)
    assert second.request_id == status.request_id and second.claim_event_id != first.claim_event_id
    with pytest.raises(LocalRepositoryError):
        repo.finish_control(first, ControlTerminalState.FAILED, LocalErrorCode.PLAN_STALE)
    assert repo.finish_control(
        second, ControlTerminalState.FAILED, LocalErrorCode.PLAN_STALE
    ).completion_recorded


def test_success_cannot_be_fabricated_by_generic_finish(local_schema):
    repo = repository(local_schema)
    repo.submit_preview(synthetic_plan().request, principal(), "key", "trace")
    claim = repo.claim_control("worker", datetime.now(UTC))
    with pytest.raises(LocalRepositoryError):
        repo.finish_control(claim, ControlTerminalState.COMPLETED, None)


def test_worker_rechecks_revoked_actor_before_claim_without_allocating(local_schema):
    from cardbi.local_validation.control_repository import MySqlLocalControlRepository
    from cardbi.contracts.access import ApplicationRole

    class Revoked:
        def current_principal(self, actor_ref):
            return replace(principal(), role=ApplicationRole.ANALYST)

    repo = MySqlLocalControlRepository(local_schema, actor_authority=Revoked())
    status = repo.submit_preview(synthetic_plan().request, principal(), "key", "trace")
    assert repo.claim_control("worker", datetime.now(UTC)) is None
    observed = repo.get_control(status.request_id, principal())
    assert observed.state is ControlState.QUEUED and observed.completion_recorded is False
    from cardbi.local_validation.schema import (
        local_event,
        local_job,
        local_source_attempt,
        local_source_unit,
    )

    with local_schema.connect() as connection:
        assert connection.execute(
            select(local_event.c.action).where(local_event.c.correlation_id == status.request_id)
        ).scalars().all() == ["control_requested_preview"]
        for table in (local_job, local_source_attempt, local_source_unit):
            assert connection.execute(select(func.count()).select_from(table)).scalar_one() == 0


def test_claim_control_revoked_owner_does_not_block_valid_owner_or_allocate_source(
    local_schema, monkeypatch
):
    """BC-03: actual gated queue; rejected owner stays unclaimed/uncompleted."""
    from cardbi.contracts.access import ApplicationRole
    from cardbi.local_validation.control_repository import MySqlLocalControlRepository
    from cardbi.local_validation.schema import (
        local_event,
        local_job,
        local_source_attempt,
        local_source_unit,
    )

    owner_a = replace(principal(), actor_ref="synthetic-control-owner-a")
    owner_b = replace(principal(), actor_ref="synthetic-control-owner-b")

    class Authority:
        def current_principal(self, actor_ref):
            if actor_ref == owner_a.actor_ref:
                return replace(owner_a, role=ApplicationRole.ANALYST)
            assert actor_ref == owner_b.actor_ref
            return owner_b

    repo = MySqlLocalControlRepository(local_schema, actor_authority=Authority())
    spec = synthetic_plan().request
    request_a = repo.submit_preview(spec, owner_a, "key-a", "trace-a")
    request_b = repo.submit_preview(spec, owner_b, "key-b", "trace-b")
    source_calls = []

    def forbidden_source(*args, **kwargs):
        source_calls.append(True)
        pytest.fail("control queue attempted a source/child process")

    monkeypatch.setattr("subprocess.Popen", forbidden_source)
    claim = repo.claim_control("worker", datetime.now(UTC))
    assert claim.request_id == request_b.request_id
    assert repo.load_control(claim).actor_ref == owner_b.actor_ref
    status_a = repo.get_control(request_a.request_id, owner_a)
    assert status_a.state is ControlState.QUEUED and not status_a.completion_recorded
    with local_schema.connect() as connection:
        actions_a = (
            connection.execute(
                select(local_event.c.action).where(
                    local_event.c.correlation_id == request_a.request_id
                )
            )
            .scalars()
            .all()
        )
        actions_b = (
            connection.execute(
                select(local_event.c.action).where(
                    local_event.c.correlation_id == request_b.request_id
                )
            )
            .scalars()
            .all()
        )
        assert actions_a == ["control_requested_preview"]
        assert sorted(actions_b) == ["control_claimed", "control_requested_preview"]
        for table in (local_job, local_source_attempt, local_source_unit):
            assert connection.execute(select(func.count()).select_from(table)).scalar_one() == 0
    assert source_calls == []


def test_worker_pointer_empty_lookup_is_metadata_only_and_web_refuses(local_schema):
    from cardbi.local_validation.control_repository import MySqlLocalControlRepository
    from cardbi.local_validation.schema import local_report_pointer, local_source_attempt

    repo = repository(local_schema)
    spec = synthetic_plan().request
    candidate = repo.report_pointer(spec, principal())
    assert candidate.snapshot_id is None and candidate.revision == 0
    web = MySqlLocalControlRepository(local_schema)
    with pytest.raises(LocalRepositoryError) as error:
        web.report_pointer(spec, principal())
    assert error.value.code is LocalErrorCode.UNAUTHORIZED
    with local_schema.connect() as connection:
        for table in (local_report_pointer, local_source_attempt):
            assert connection.execute(select(func.count()).select_from(table)).scalar_one() == 0


def test_worker_unavailable_actor_rejection_unblocks_fifo_without_allocation(local_schema):
    from cardbi.local_validation.control_repository import MySqlLocalControlRepository
    from cardbi.local_validation.schema import local_source_attempt, local_source_unit

    class MissingActor:
        def current_principal(self, actor_ref):
            raise KeyError("synthetic revoked owner")

    repo = MySqlLocalControlRepository(local_schema, actor_authority=MissingActor())
    first_plan, second_plan = synthetic_plan(), synthetic_plan()
    for plan in (first_plan, second_plan):
        repo._jobs.save_plan(plan)
    first = repo._jobs.confirm_plan(
        first_plan.plan_id, first_plan.plan_sha256, principal(), "first"
    )
    second = repo._jobs.confirm_plan(
        second_plan.plan_id, second_plan.plan_sha256, principal(), "second"
    )
    candidate = repo.peek_queued_for_preflight(datetime.now(UTC))
    assert candidate.job.job_id == first.job_id
    rejected = repo.reject_unavailable_actor(
        first.job_id, first_plan.plan_sha256, datetime.now(UTC)
    )
    assert rejected.state.value == "failed" and rejected.safe_error is LocalErrorCode.UNAUTHORIZED
    replay = repo.reject_unavailable_actor(first.job_id, first_plan.plan_sha256, datetime.now(UTC))
    assert replay == rejected
    assert repo.peek_queued_for_preflight(datetime.now(UTC)).job.job_id == second.job_id
    with local_schema.connect() as connection:
        for table in (local_source_attempt, local_source_unit):
            assert connection.execute(select(func.count()).select_from(table)).scalar_one() == 0


def test_worker_pointer_actual_publisher_frozen_seal_and_foreign_revision(
    snapshots,  # noqa: F811 -- imported fixture
    protected_artifacts,  # noqa: F811 -- imported fixture
):
    """Parent-only SQL/native case: actual publisher/protected aggregate provider.

    Inputs are the existing authenticated SYNTHETIC producer, never a real CLI.
    No fabricated publication metadata or success receipt is inserted by this test.
    """
    from cardbi.local_validation.control_repository import MySqlLocalControlRepository
    from cardbi.local_validation.schema import local_report_snapshot

    store, _, clock, _ = protected_artifacts
    snapshots.collect_synthetic()
    writer, envelope = publisher(snapshots, store, clock, generation=1)
    receipt = writer.publish(envelope, 0)
    owner = principal()
    foreign = replace(owner, actor_ref="synthetic-foreign-reader")
    actors = {owner.actor_ref: owner, foreign.actor_ref: foreign}

    class Authority:
        def current_principal(self, actor_ref):
            return actors[actor_ref]

    queries = MySqlLocalControlRepository(
        snapshots.engine, actor_authority=Authority(), clock=lambda: clock[0]
    )
    own_candidate = queries.report_pointer(envelope.request, owner)
    foreign_candidate = queries.report_pointer(envelope.request, foreign)
    assert own_candidate.snapshot_id == envelope.snapshot_id
    assert own_candidate.revision == receipt.revision == 1
    assert foreign_candidate.snapshot_id is None
    assert foreign_candidate.revision == receipt.revision
    with snapshots.engine.connect() as connection:
        row = (
            connection.execute(
                select(local_report_snapshot).where(
                    local_report_snapshot.c.snapshot_id == envelope.snapshot_id
                )
            )
            .mappings()
            .one()
        )
    assert row["state"] == "frozen"
    assert row["frozen_at_utc"] is not None and row["published_at_utc"] is not None
    assert row["publication_receipt_id"] == receipt.receipt_id
    # Candidate visibility never replaces E's authenticated held-publication path.
    with writer.hold_publication(own_candidate.snapshot_id, owner) as publication:
        assert publication.envelope == envelope and publication.receipt == receipt
    with pytest.raises(LocalRepositoryError):
        with writer.hold_publication(envelope.snapshot_id, foreign):
            pytest.fail("foreign candidate revision granted publication content")


def test_recovered_queued_preflight_keeps_attempts_plan_hash_and_checks_binding(
    local_schema, monkeypatch
):
    """Parent-only SQL: real C maintenance/re-fencing and B recovered discovery."""
    from cardbi.contracts.report_input import SnapshotContractError
    from cardbi.local_validation.contracts import LocalJobState, LocalAttemptState
    from cardbi.local_validation.schema import local_plan, local_source_attempt, local_launch_event

    repo = repository(local_schema)
    jobs = repo._jobs
    plan = synthetic_plan()
    jobs.save_plan(plan)
    confirmed = jobs.confirm_plan(
        plan.plan_id, plan.plan_sha256, principal(), "original-confirmation"
    )
    with local_schema.connect() as connection:
        original_header = dict(
            connection.execute(select(local_plan).where(local_plan.c.plan_id == plan.plan_id))
            .mappings()
            .one()
        )
    now = datetime.now(UTC)
    initial = repo.peek_queued_for_preflight(now)
    first = jobs.claim_prechecked(
        confirmed.job_id, "original-worker", now, plan.plan_sha256, initial.coverage_state_sha256
    )
    assert first is not None and first.state is LocalJobState.RUNNING
    original_ids = tuple(unit.attempt.attempt_id for unit in first.units)
    assert all(
        unit.attempt.state is LocalAttemptState.PLANNED and unit.attempt.reserved_at_utc is None
        for unit in first.units
    )
    assert repo.peek_queued_for_preflight(now) is None  # no other queued job can trigger recovery
    now = first.lease_expires_at_utc + timedelta(seconds=1)
    monkeypatch.setattr("cardbi.local_validation.repository._now", lambda: now)
    repo._clock = lambda: now
    assert jobs.maintain_expired_owners(now) is True
    recovered = repo.peek_queued_for_preflight(now)
    assert recovered.job.job_id == confirmed.job_id
    assert recovered.job.state is LocalJobState.QUEUED
    assert tuple(unit.attempt.attempt_id for unit in recovered.job.units) == original_ids
    assert recovered.plan == initial.plan
    assert recovered.plan.coverage_generation == plan.coverage_generation
    assert recovered.coverage_state_sha256 != original_header["coverage_state_sha256"]
    # Synthetic corruption seam: discovery must reject changed allocation binding,
    # not refresh the original plan or turn the allocation into a missing unit.
    with local_schema.begin() as connection:
        connection.execute(
            local_source_attempt.update()
            .where(local_source_attempt.c.attempt_id == original_ids[0])
            .values(binding_generation="synthetic-binding-drift")
        )
    with pytest.raises(SnapshotContractError):
        repo.peek_queued_for_preflight(now)
    with local_schema.begin() as connection:
        connection.execute(
            local_source_attempt.update()
            .where(local_source_attempt.c.attempt_id == original_ids[0])
            .values(binding_generation=first.units[0].reuse_key.binding_generation)
        )
    fresh = repo.peek_queued_for_preflight(now)
    again = jobs.claim_prechecked(
        confirmed.job_id,
        "replacement-worker",
        now,
        fresh.plan.plan_sha256,
        fresh.coverage_state_sha256,
    )
    assert again is not None and again.state is LocalJobState.RUNNING
    assert again.fencing_token > first.fencing_token
    assert tuple(unit.attempt.attempt_id for unit in again.units) == original_ids
    with local_schema.connect() as connection:
        unchanged = dict(
            connection.execute(select(local_plan).where(local_plan.c.plan_id == plan.plan_id))
            .mappings()
            .one()
        )
        assert unchanged == original_header
        assert connection.execute(
            select(func.count()).select_from(local_source_attempt)
        ).scalar_one() == len(original_ids)
        assert (
            connection.execute(select(func.count()).select_from(local_launch_event)).scalar_one()
            == 0
        )
    assert all(unit.attempt.reserved_at_utc is None for unit in again.units)
