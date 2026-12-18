"""Parent-only SQL/protected-publisher regression for atomic cross-job reuse+T.

Worker authors/collects only. Authenticated inputs are synthetic, never CLI.
"""

from contextlib import contextmanager

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.exc import OperationalError

from cardbi.local_validation import repository as jobs
from cardbi.local_validation.contracts import (
    LocalErrorCode,
    LocalJobState,
    LocalStage,
    LocalTransition,
)
from cardbi.local_validation.control_contracts import ControlState
from cardbi.local_validation.control_repository import MySqlLocalControlRepository
from cardbi.local_validation.repository import LocalRepositoryError, MySqlLocalJobRepository
from cardbi.local_validation.schema import (
    local_event,
    local_job,
    local_job_unit,
    local_launch_event,
    local_report_snapshot,
    local_source_attempt,
)
from tests.helpers.local_validation import principal
from tests.integration.local_validation.test_inputs import (
    inputs_case,  # noqa: F401 -- explicit fixture registration; no import-time SQL
    inputs_dependencies,  # noqa: F401
)
from tests.integration.local_validation.test_snapshot_file_artifacts import (
    protected_artifacts,  # noqa: F401
    publisher,
)
from tests.integration.local_validation.test_snapshots import snapshots  # noqa: F401

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("fault", ["none", "commit_ack", "terminal_write"])
def test_resume_failed_a_reuses_actual_b_publication_and_closes_t_atomically(
    snapshots,  # noqa: F811 -- imported pytest fixture
    protected_artifacts,  # noqa: F811 -- imported pytest fixture
    monkeypatch,
    fault,
):
    store, _, clock, _ = protected_artifacts
    snapshots.collect_synthetic()
    _, _, target_id = snapshots.make(generation=1)
    # Fixture starts at publishing; model A's failed build before B exists.
    # Failure uses the real transition; no success/seal/publication is fabricated.
    with snapshots.engine.begin() as connection:
        connection.execute(
            local_job.update().where(local_job.c.job_id == target_id).values(stage="building")
        )
    monkeypatch.setattr(jobs, "_now", lambda: clock[0])
    job_repo = MySqlLocalJobRepository(snapshots.engine)
    failed = job_repo.transition(
        target_id,
        "synthetic-owner",
        LocalTransition(
            expected_state=LocalJobState.RUNNING,
            expected_stage=LocalStage.BUILDING,
            state=LocalJobState.FAILED,
            stage=LocalStage.BUILDING,
            occurred_at_utc=clock[0],
            fencing_token=7,
            safe_error=LocalErrorCode.QUALITY_FAILED,
        ),
    )
    assert failed.state is LocalJobState.FAILED
    writer, envelope = publisher(snapshots, store, clock, generation=2)
    receipt = writer.publish(envelope, 0)
    job_repo.transition(
        writer.context.job_id,
        "synthetic-owner",
        LocalTransition(
            expected_state=LocalJobState.RUNNING,
            expected_stage=LocalStage.PUBLISHING,
            state=LocalJobState.SUCCEEDED,
            stage=LocalStage.PUBLISHING,
            occurred_at_utc=clock[0],
            fencing_token=7,
            snapshot_id=envelope.snapshot_id,
            publication_receipt_id=receipt.receipt_id,
        ),
    )
    pointer_before = snapshots.pointer()

    class Authority:
        def current_principal(self, actor_ref):
            assert actor_ref == principal().actor_ref
            return principal()

    # Instrument the actual provider, not a copied DTO/proof or fake closer.
    active = [0]
    original_hold = store.hold

    @contextmanager
    def counted_hold(metadata):
        with original_hold(metadata) as held:
            active[0] += 1
            try:
                yield held
            finally:
                active[0] -= 1

    monkeypatch.setattr(store, "hold", counted_hold)
    job_repo = MySqlLocalJobRepository(snapshots.engine, published_reader=writer)
    repo = MySqlLocalControlRepository(
        snapshots.engine,
        actor_authority=Authority(),
        clock=lambda: clock[0],
        job_repository=job_repo,
    )
    status = repo.submit_resume(target_id, principal(), "resume-key", "resume-trace")
    claim = repo.claim_control("offline-worker", clock[0])
    assert claim.request_id == status.request_id
    owned = repo.claim_offline(claim, principal(), clock[0])
    assert owned.fencing_token == 8 and owned.owner_token is not None

    def forbidden_source(*args, **kwargs):
        pytest.fail("offline closing attempted source/child process")

    monkeypatch.setattr("subprocess.Popen", forbidden_source)

    def budget():
        with snapshots.engine.connect() as connection:
            return tuple(
                connection.execute(select(func.count()).select_from(table)).scalar_one()
                for table in (local_job_unit, local_source_attempt, local_launch_event)
            )

    original_budget = budget()
    closing_connections = []
    closing_writes = []

    def observe(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
            assert active[0] == 2, "full actual publication hold must enclose all closing DML"
            closing_connections.append(id(connection))
            closing_writes.append(statement)

    args = (
        claim,
        target_id,
        principal(),
        owned.owner_token,
        owned.fencing_token,
        envelope.snapshot_id,
    )
    original_begin = snapshots.engine.begin

    @contextmanager
    def lose_commit_ack():
        with original_begin() as connection:
            yield connection
        assert active[0] == 2
        raise OperationalError("synthetic-post-commit", {}, Exception(2013, "lost"))

    original_insert = repo._insert_event

    def fail_terminal(connection, control_event):
        if control_event.action == "control_completed":
            raise OperationalError("synthetic-pre-commit", {}, Exception(2013, "lost"))
        original_insert(connection, control_event)

    event.listen(snapshots.engine, "before_cursor_execute", observe)
    try:
        with monkeypatch.context() as patch:
            if fault == "commit_ack":
                patch.setattr(snapshots.engine, "begin", lose_commit_ack)
            elif fault == "terminal_write":
                patch.setattr(repo, "_insert_event", fail_terminal)
            if fault == "terminal_write":
                with pytest.raises(LocalRepositoryError) as error:
                    repo.finish_resume_reused(*args)
                assert error.value.code is LocalErrorCode.COMMIT_UNKNOWN
            else:
                result = repo.finish_resume_reused(*args)
                assert result.state is ControlState.COMPLETED and result.completion_recorded
        assert len(set(closing_connections)) == 1  # association, job, T on same TX connection
        assert len(closing_writes) == (2 if fault == "terminal_write" else 3)
        written = len(closing_writes)
        if fault != "terminal_write":
            assert repo.finish_resume_reused(*args) == result
            assert len(closing_writes) == written  # replay is observation, not repeated effects
    finally:
        event.remove(snapshots.engine, "before_cursor_execute", observe)

    with snapshots.engine.connect() as connection:
        target = (
            connection.execute(select(local_job).where(local_job.c.job_id == target_id))
            .mappings()
            .one()
        )
        associations = (
            connection.execute(
                select(local_event).where(
                    local_event.c.action == "reuse_completed", local_event.c.object_ref == target_id
                )
            )
            .mappings()
            .all()
        )
        terminals = (
            connection.execute(
                select(local_event).where(
                    local_event.c.action == "control_completed",
                    local_event.c.correlation_id == status.request_id,
                )
            )
            .mappings()
            .all()
        )
        creator = connection.execute(
            select(local_report_snapshot.c.job_id).where(
                local_report_snapshot.c.snapshot_id == envelope.snapshot_id
            )
        ).scalar_one()
    assert creator != target_id  # producer's original creator remains immutable
    assert active[0] == 0 and budget() == original_budget
    assert snapshots.pointer() == pointer_before
    if fault == "terminal_write":
        assert target["state"] == "running" and target["snapshot_id"] is None
        assert associations == terminals == []  # real InnoDB rollback, not just no T
        assert repo.get_control(status.request_id, principal()).state is ControlState.PROCESSING
    else:
        assert target["state"] == "succeeded" and target["snapshot_id"] == envelope.snapshot_id
        assert target["publication_receipt_id"] == receipt.receipt_id
        assert len(associations) == len(terminals) == 1
        assert associations[0]["correlation_id"] == envelope.snapshot_id
        assert associations[0]["actor_ref"] == principal().actor_ref
        assert terminals[0]["object_ref"] == claim.claim_event_id
