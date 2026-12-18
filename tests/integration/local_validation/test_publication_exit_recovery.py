"""Parent-only SQL: real reuse commit survives one protected-provider exit fault."""

from contextlib import contextmanager

import pytest
from sqlalchemy import event, select

from cardbi.contracts.report_input import SafeCode, SnapshotContractError
from cardbi.local_validation import repository as jobs
from cardbi.local_validation.contracts import (
    LocalErrorCode,
    LocalJobState,
    LocalStage,
    LocalTransition,
)
from cardbi.local_validation.control_contracts import ControlState
from cardbi.local_validation.control_repository import MySqlLocalControlRepository
from cardbi.local_validation.repository import MySqlLocalJobRepository
from cardbi.local_validation.schema import (
    local_artifact,
    local_event,
    local_input_member,
    local_input_version,
    local_job,
    local_job_unit,
    local_launch_event,
    local_report_snapshot,
    local_snapshot_input,
    local_source_attempt,
    local_source_unit,
)
from tests.helpers.local_validation import principal
from tests.integration.local_validation.test_inputs import (
    inputs_case,  # noqa: F401 -- fixture registration, no import-time SQL
    inputs_dependencies,  # noqa: F401
)
from tests.integration.local_validation.test_snapshot_file_artifacts import (
    protected_artifacts,  # noqa: F401
    publisher,
)
from tests.integration.local_validation.test_snapshots import snapshots  # noqa: F401

pytestmark = pytest.mark.integration


def test_reuse_postcommit_provider_exit_fault_recovers_durable_completion_without_replay(
    snapshots,  # noqa: F811 -- imported fixture
    protected_artifacts,  # noqa: F811 -- imported fixture
    monkeypatch,
):
    # Catches swallowing a held-exit fault, treating it as rollback, or replaying
    # association/job/T writes or source work after the real commit succeeded.
    store, _, clock, _ = protected_artifacts
    snapshots.collect_synthetic()
    _, _, target_id = snapshots.make(generation=1)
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

    class Authority:
        def current_principal(self, actor_ref):
            assert actor_ref == principal().actor_ref
            return principal()

    job_repo = MySqlLocalJobRepository(snapshots.engine, published_reader=writer)
    repo = MySqlLocalControlRepository(
        snapshots.engine,
        actor_authority=Authority(),
        clock=lambda: clock[0],
        job_repository=job_repo,
    )
    status = repo.submit_resume(target_id, principal(), "exit-recovery", "exit-trace")
    claim = repo.claim_control("offline-worker", clock[0])
    assert claim.request_id == status.request_id
    owned = repo.claim_offline(claim, principal(), clock[0])
    assert owned.owner_token is not None and owned.fencing_token == 8
    pointer_before = snapshots.pointer()

    def unchanged_state():
        # Full retained rows, not merely counts: detect replacement/mutation of
        # immutable inputs, publication, source latches and launch-budget rows.
        with snapshots.engine.connect() as connection:
            return tuple(
                tuple(connection.execute(select(table).order_by(*table.primary_key.columns)))
                for table in (
                    local_report_snapshot,
                    local_snapshot_input,
                    local_artifact,
                    local_input_version,
                    local_input_member,
                    local_job_unit,
                    local_source_attempt,
                    local_source_unit,
                    local_launch_event,
                )
            )

    before = unchanged_state()
    source_calls = []

    def forbidden(*args, **kwargs):
        source_calls.append(True)
        pytest.fail("offline durable readback attempted source/rebuild/publication")

    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr(snapshots.inputs, "read_fixed", forbidden)
    monkeypatch.setattr(
        "cardbi.local_validation.report_builder.LocalReportBuilder.build", forbidden
    )
    monkeypatch.setattr("cardbi.local_validation.snapshot_repository.render_local_html", forbidden)
    monkeypatch.setattr(store, "stage", forbidden)

    active = set()
    committed = []
    injected = []
    writes = []
    original_begin = snapshots.engine.begin
    original_hold = store.hold

    @contextmanager
    def real_commit():
        with original_begin() as connection:
            yield connection
        # This executes only AFTER the actual SQLAlchemy transaction committed.
        assert len(active) == 2
        committed.append(True)

    @contextmanager
    def fault_once_after_normal_exit(metadata):
        with original_hold(metadata) as held:
            active.add(metadata.kind)
            try:
                yield held  # original native descriptor; never a forged DTO
            finally:
                active.remove(metadata.kind)
        # Original provider's normal-exit identity/ACL/retention checks ran.
        # Raise once at its boundary, outside SQL; no database/file reopen here.
        if metadata.kind == "publication-receipt" and not injected:
            assert committed == [True]
            injected.append(True)
            raise SnapshotContractError(SafeCode.VALIDATION_FAILED.value)

    def observe(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
            assert len(active) == 2
            writes.append(id(connection))

    args = (
        claim,
        target_id,
        principal(),
        owned.owner_token,
        owned.fencing_token,
        envelope.snapshot_id,
    )
    monkeypatch.setattr(store, "hold", fault_once_after_normal_exit)
    event.listen(snapshots.engine, "before_cursor_execute", observe)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(snapshots.engine, "begin", real_commit)
            with pytest.raises(SnapshotContractError) as caught:
                repo.finish_resume_reused(*args)
        assert caught.value.code == SafeCode.VALIDATION_FAILED.value
        assert str(caught.value) == SafeCode.VALIDATION_FAILED.value
        assert caught.value.__context__ is None
        assert injected == committed == [True] and not active
        assert len(writes) == 3 and len(set(writes)) == 1

        # A safe method error is NOT evidence of transaction rollback. Read the
        # actual durable job, explicit association and T before retrying anything.
        durable = repo.get_control(status.request_id, principal())
        assert durable.state is ControlState.COMPLETED and durable.completion_recorded
        with snapshots.engine.connect() as connection:
            target = (
                connection.execute(select(local_job).where(local_job.c.job_id == target_id))
                .mappings()
                .one()
            )
            association = (
                connection.execute(
                    select(local_event).where(
                        local_event.c.action == "reuse_completed",
                        local_event.c.object_ref == target_id,
                    )
                )
                .mappings()
                .one()
            )
            terminal = (
                connection.execute(
                    select(local_event).where(
                        local_event.c.action == "control_completed",
                        local_event.c.correlation_id == status.request_id,
                    )
                )
                .mappings()
                .one()
            )
        assert target["state"] == "succeeded" and target["snapshot_id"] == envelope.snapshot_id
        assert target["publication_receipt_id"] == receipt.receipt_id
        assert association["actor_ref"] == principal().actor_ref
        assert association["correlation_id"] == envelope.snapshot_id
        assert terminal["object_ref"] == claim.claim_event_id
        assert writer.context.job_id != target_id

        # Re-enter actual held auth and the succeeded association branch. A
        # repeated close observes exactly the same terminal result, without DML.
        assert repo.finish_resume_reused(*args) == durable
        assert repo.finish_resume_reused(*args) == durable
        assert len(writes) == 3 and injected == [True] and not active
        assert writer.resolve(envelope.snapshot_id, principal()) == envelope
        assert writer.resolve_html(envelope.snapshot_id, principal())
        assert unchanged_state() == before
        assert snapshots.pointer() == pointer_before
        assert source_calls == []
    finally:
        event.remove(snapshots.engine, "before_cursor_execute", observe)
