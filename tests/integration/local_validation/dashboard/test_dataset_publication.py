"""Controller-only runtime DML cases. No root migration capability or setup.

Controller supplies synthetic authenticated inputs plus already initialized build
rows. Three fresh minimal roles are distinct; fixtures never create engines, grant,
load environment settings or clean evidence. Collection performs no SQL.
"""

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

import pytest
from sqlalchemy import Engine, event, select, text
from sqlalchemy.exc import DBAPIError

from cardbi.contracts.access import Principal
from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.dashboard.dataset_contracts import DashboardDataset
from cardbi.local_validation.dashboard.dataset_repository import (
    DashboardDatasetReader,
    DashboardDatasetWriter,
)
from cardbi.local_validation.dashboard.dataset_transactions import MySqlDashboardStore
from cardbi.local_validation.dashboard.input_holds import DashboardInputHoldProvider
from cardbi.local_validation.dashboard.publication_contracts import DashboardWriteContext
from cardbi.local_validation.dashboard.publication_contracts import CommitUnknown
from cardbi.local_validation.dashboard import schema as s


@dataclass(frozen=True)
class PublicationCase:
    worker: Engine
    reader: Engine
    control: Engine
    temporary_accounts: frozenset[str]
    context: DashboardWriteContext
    dataset: DashboardDataset
    inputs: DashboardInputHoldProvider
    clock: Callable[[], datetime]
    reauthorize: Callable[[Principal], Principal]
    rival_context: DashboardWriteContext | None = None
    rival_dataset: DashboardDataset | None = None
    rival_inputs: DashboardInputHoldProvider | None = None

    def writer(self) -> DashboardDatasetWriter:
        return DashboardDatasetWriter(
            MySqlDashboardStore(self.worker),
            inputs=self.inputs,
            context=lambda: self.context,
            clock=self.clock,
            reauthorize=self.reauthorize,
        )

    def reads(self) -> DashboardDatasetReader:
        return DashboardDatasetReader(
            MySqlDashboardStore(self.reader), clock=self.clock, reauthorize=self.reauthorize
        )


PUBLICATION_CASE: pytest.StashKey[PublicationCase] = pytest.StashKey()


@pytest.fixture
def case(request):
    capability = request.config.stash.get(PUBLICATION_CASE, None)
    if capability is None:
        pytest.skip("UNRUN: controller must inject isolated runtime publication DML capability")
    users = {
        engine.url.username for engine in (capability.worker, capability.reader, capability.control)
    }
    if len(users) != 3 or users != capability.temporary_accounts or users & {"root", "cardbi_test"}:
        raise RuntimeError("Publication cases require exactly three new minimal runtime roles")
    for engine in (capability.worker, capability.reader, capability.control):
        if (engine.url.host, engine.url.port, engine.url.database) != (
            "127.0.0.1",
            3307,
            "cardbi_test",
        ):
            raise RuntimeError("Publication DML refuses any other endpoint")
        with engine.connect() as connection:
            current = (
                connection.execute(text("SELECT CURRENT_USER()")).scalar_one().split("@", 1)[0]
            )
            if current != engine.url.username or current not in users:
                raise RuntimeError(
                    "Publication DML authenticated role differs from approved identity"
                )
            if connection.execute(text("SELECT DATABASE()")).scalar_one() != "cardbi_test":
                raise RuntimeError("Publication DML selected schema differs from approved schema")
            if connection.dialect.server_version_info[:2] != (8, 4):
                raise RuntimeError("Publication DML requires approved MySQL 8.4")
    # No setup/teardown, inherited fixtures, grant changes or destructive cleanup.
    return capability


def test_genuine_authenticated_publication_and_exact_replay(case):
    receipt = case.writer().publish(case.dataset, case.context.expected_generation)
    assert case.writer().publish(case.dataset, case.context.expected_generation) == receipt
    with case.reads().hold(case.dataset.snapshot_id, case.context.actor) as held:
        assert held == case.dataset
    with case.control.connect() as connection:
        history = (
            connection.execute(
                select(s.local_dashboard_publication).where(
                    s.local_dashboard_publication.c.snapshot_id == case.dataset.snapshot_id
                )
            )
            .mappings()
            .one()
        )
        build = (
            connection.execute(
                select(s.local_dashboard_build).where(
                    s.local_dashboard_build.c.build_id == case.context.build_id
                )
            )
            .mappings()
            .one()
        )
        assert history["receipt_sha256"] == receipt.receipt_sha256
        assert build["state"] == "succeeded" and build["snapshot_id"] == receipt.snapshot_id


def test_staging_failure_cannot_publish_or_change_prior_pointer(case):
    with case.control.connect() as connection:
        before = connection.execute(select(s.local_dashboard_pointer)).all()

    def fail(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("INSERT INTO LOCAL_DASHBOARD_CELL"):
            raise RuntimeError("synthetic staging failure")

    event.listen(case.worker, "before_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="staging failure"):
            case.writer().publish(case.dataset, case.context.expected_generation)
    finally:
        event.remove(case.worker, "before_cursor_execute", fail)
    with case.control.connect() as connection:
        assert connection.execute(select(s.local_dashboard_pointer)).all() == before
        assert (
            connection.execute(
                select(s.local_dashboard_publication).where(
                    s.local_dashboard_publication.c.snapshot_id == case.dataset.snapshot_id
                )
            ).first()
            is None
        )


def test_cas_failure_rolls_back_history_pointer_and_completion_together(case):
    def fail(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("UPDATE LOCAL_DASHBOARD_BUILD SET STATE"):
            raise RuntimeError("synthetic final build failure")

    event.listen(case.worker, "before_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="build failure"):
            case.writer().publish(case.dataset, case.context.expected_generation)
    finally:
        event.remove(case.worker, "before_cursor_execute", fail)
    with case.control.connect() as connection:
        assert (
            connection.execute(
                select(s.local_dashboard_publication).where(
                    s.local_dashboard_publication.c.snapshot_id == case.dataset.snapshot_id
                )
            ).first()
            is None
        )
        assert (
            connection.execute(
                select(s.local_dashboard_pointer).where(
                    s.local_dashboard_pointer.c.snapshot_id == case.dataset.snapshot_id
                )
            ).first()
            is None
        )
        assert (
            connection.execute(
                select(s.local_dashboard_build.c.state).where(
                    s.local_dashboard_build.c.build_id == case.context.build_id
                )
            ).scalar_one()
            == "running"
        )


def test_historical_reader_uses_only_aggregate_selects(case):
    case.writer().publish(case.dataset, case.context.expected_generation)
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(case.reader, "before_cursor_execute", capture)
    try:
        with case.reads().hold(case.dataset.snapshot_id, case.context.actor):
            pass
    finally:
        event.remove(case.reader, "before_cursor_execute", capture)
    assert statements
    assert all(
        "local_ods" not in q.lower()
        and "local_input_version" not in q.lower()
        and "local_source" not in q.lower()
        for q in statements
    )
    assert all(q.lstrip().upper().startswith("SELECT") for q in statements)


def test_reader_role_cannot_update_immutable_cells(case):
    with case.reader.begin() as connection, pytest.raises(DBAPIError):
        connection.execute(
            s.local_dashboard_cell.update()
            .where(s.local_dashboard_cell.c.snapshot_id == case.dataset.snapshot_id)
            .values(success_count=0)
        )


def test_worker_role_cannot_update_immutable_history(case):
    with case.worker.begin() as connection, pytest.raises(DBAPIError):
        connection.execute(
            s.local_dashboard_publication.update()
            .where(s.local_dashboard_publication.c.snapshot_id == case.dataset.snapshot_id)
            .values(generation=1)
        )


def test_unpublished_staged_snapshot_is_not_readable(case):
    with pytest.raises(SnapshotContractError):
        with case.reads().hold(case.dataset.snapshot_id, case.context.actor):
            pytest.fail("no committed publication yet")


def rival_writer(case):
    if case.rival_context is None or case.rival_dataset is None or case.rival_inputs is None:
        pytest.skip("UNRUN: controller must prepare an independently bound second build")
    return DashboardDatasetWriter(
        MySqlDashboardStore(case.worker),
        inputs=case.rival_inputs,
        context=lambda: case.rival_context,
        clock=case.clock,
        reauthorize=case.reauthorize,
    )


def test_native_cas_competition_preserves_winner(case):
    rival = rival_writer(case)
    first = case.writer().publish(case.dataset, case.context.expected_generation)
    with pytest.raises(SnapshotContractError):
        rival.publish(case.rival_dataset, case.context.expected_generation)
    with case.control.connect() as connection:
        assert (
            connection.execute(
                select(s.local_dashboard_publication.c.receipt_sha256).where(
                    s.local_dashboard_publication.c.snapshot_id == first.snapshot_id
                )
            ).scalar_one()
            == first.receipt_sha256
        )
        assert (
            connection.execute(
                select(s.local_dashboard_pointer.c.snapshot_id).where(
                    s.local_dashboard_pointer.c.actor_ref == first.actor_ref,
                    s.local_dashboard_pointer.c.scope_sha256 == first.scope_sha256,
                )
            ).scalar_one()
            == first.snapshot_id
        )


def test_native_hold_survives_pointer_change_but_not_expiry(case):
    rival = rival_writer(case)
    case.writer().publish(case.dataset, case.context.expected_generation)
    reader = case.reads()
    with reader.hold(case.dataset.snapshot_id, case.context.actor) as held:
        rival.publish(case.rival_dataset, case.context.expected_generation + 1)
        assert held == case.dataset
    from datetime import timedelta

    reader._clock = lambda: case.context.expires_at_utc + timedelta(seconds=1)
    with pytest.raises(SnapshotContractError):
        with reader.hold(case.dataset.snapshot_id, case.context.actor):
            pytest.fail("expired hold")


def test_native_unknown_commit_recovers_durable_original_history(case):
    writer = case.writer()
    original = writer._store
    completed = 0

    class Ambiguous:
        @contextmanager
        def transaction(self, *, write=False):
            nonlocal completed
            final = False
            with original.transaction(write=write) as tx:
                if write:
                    finish = tx.finish

                    def wrapped(context, receipt):
                        nonlocal final, completed
                        finish(context, receipt)
                        final = True
                        completed += 1

                    tx.finish = wrapped
                yield tx
            if final:
                raise CommitUnknown()  # synthetic lost acknowledgement AFTER real commit

    writer._store = Ambiguous()
    receipt = writer.publish(case.dataset, case.context.expected_generation)
    assert writer.publish(case.dataset, case.context.expected_generation) == receipt
    assert completed == 1


def test_native_fence_change_between_staging_and_cas_rejects(case):
    writer = case.writer()
    original = writer._store
    writes = 0

    class ChangedFence:
        @contextmanager
        def transaction(self, *, write=False):
            nonlocal writes
            if write:
                writes += 1
                if writes == 2:
                    with case.worker.begin() as connection:
                        connection.execute(
                            s.local_dashboard_build.update()
                            .where(s.local_dashboard_build.c.build_id == case.context.build_id)
                            .values(lease_generation=case.context.fence + 1)
                        )
            with original.transaction(write=write) as tx:
                yield tx

    writer._store = ChangedFence()
    with pytest.raises(SnapshotContractError):
        writer.publish(case.dataset, case.context.expected_generation)
    with case.control.connect() as connection:
        assert (
            connection.execute(
                select(s.local_dashboard_publication).where(
                    s.local_dashboard_publication.c.snapshot_id == case.dataset.snapshot_id
                )
            ).first()
            is None
        )
