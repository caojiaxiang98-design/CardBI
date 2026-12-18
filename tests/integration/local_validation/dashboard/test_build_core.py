"""Authored core DML cases; no automatic SQL/setup and no fake native authority.

Controller injects existing isolated three-role engines. Cases needing live native
holds remain UNRUN until the separate real adapter/retention gates are complete.
"""

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, event, select, text

from cardbi.contracts.access import Principal
from cardbi.local_validation.contracts import LocalInputReceipt
from cardbi.local_validation.repository import LocalRepositoryError
from cardbi.local_validation.dashboard.build_contracts import (
    BuildRequest,
    FixedInputAuthority,
    Identity,
)
from cardbi.local_validation.dashboard.build_repository import MySqlDashboardBuildRepository
from cardbi.local_validation.dashboard.build_service import (
    DashboardBuildPump,
    SourceJobBuilds,
    PublishedDatasetWriters,
)
from cardbi.local_validation.dashboard.collection_ports import SourceJobs
from cardbi.local_validation.dashboard.contracts import DashboardScope
from cardbi.local_validation.dashboard.dataset_transactions import MySqlDashboardStore
from cardbi.local_validation.dashboard.publication_contracts import CommitUnknown
from cardbi.local_validation.dashboard import schema as s

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class BuildCoreCase:
    control: Engine
    worker: Engine
    reader: Engine
    temporary_accounts: frozenset[str]
    actor: Principal
    scope: DashboardScope
    receipts: tuple[LocalInputReceipt, ...]
    key: str
    clock: Callable[[], datetime]
    identity: Identity
    actors: Callable[[str], Principal]
    source_job_id: str
    authority: FixedInputAuthority | None = None
    jobs: SourceJobs | None = None

    def repo(self, engine):
        return MySqlDashboardBuildRepository(engine, clock=self.clock, reauthorize=self.identity)

    def native_inputs(self):
        if self.authority is None:
            pytest.skip(
                "UNRUN: separate real native held-input adapter/retention gate not supplied"
            )
        return self.authority


BUILD_CORE_CASE: pytest.StashKey[BuildCoreCase] = pytest.StashKey()


@pytest.fixture
def case(request):
    if Path(request.node.path).resolve() != Path(__file__).resolve():
        raise RuntimeError("Build core capability restricted to its owning module")
    capability = request.config.stash.get(BUILD_CORE_CASE, None)
    if type(capability) is not BuildCoreCase:
        pytest.skip("UNRUN: controller must inject isolated build-core runtime capability")
    users = {
        engine.url.username for engine in (capability.control, capability.worker, capability.reader)
    }
    if len(users) != 3 or users != capability.temporary_accounts or users & {"root", "cardbi_test"}:
        raise RuntimeError("Build core requires exactly three controller-new runtime identities")
    for engine in (capability.control, capability.worker, capability.reader):
        if (engine.url.host, engine.url.port, engine.url.database) != (
            "127.0.0.1",
            3307,
            "cardbi_test",
        ):
            raise RuntimeError("Build core endpoint refused")
        with engine.connect() as connection:
            if connection.dialect.name != "mysql" or connection.dialect.server_version_info[:2] != (
                8,
                4,
            ):
                raise RuntimeError("Build core requires MySQL 8.4")
            current, database = connection.execute(text("SELECT CURRENT_USER(), DATABASE()")).one()
            if current.split("@", 1)[0] != engine.url.username or database != "cardbi_test":
                raise RuntimeError("Build core authenticated identity refused")
    # No engine creation, credentials loader, root fixture, grants or cleanup.
    return capability


def test_native_control_submit_reader_find_and_exact_key_replay(case):
    control = case.repo(case.control)
    reader = case.repo(case.reader)
    request = BuildRequest(case.scope)
    row = control.submit(request, case.actor, case.key)
    assert row == control.submit(request, case.actor, case.key)
    assert reader.find(case.actor, case.key) == reader.get(row.build_id, case.actor) == row
    assert row.state == "queued" and row.snapshot_id is None


def test_native_ambiguous_submit_reads_original_without_second_insert(case):
    repo = case.repo(case.control)
    original = repo._transaction
    writes = 0

    @contextmanager
    def lost_ack(*, write=False):
        nonlocal writes
        with original(write=write) as connection:
            yield connection
        if write:
            writes += 1
            raise CommitUnknown()

    repo._transaction = lost_ack
    row = repo.submit(BuildRequest(case.scope), case.actor, case.key)
    assert repo.find(case.actor, case.key) == row and writes == 1


def test_native_same_key_different_scope_and_other_actor_get_reject(case):
    repo = case.repo(case.control)
    row = repo.submit(BuildRequest(case.scope), case.actor, case.key)
    smaller = replace(case.scope, institution_ids=(case.scope.institution_ids[0],))
    assert smaller != case.scope, "controller must provide a two-institution scope"
    with pytest.raises(LocalRepositoryError):
        repo.submit(BuildRequest(smaller), case.actor, case.key)
    with pytest.raises(LocalRepositoryError):
        repo.get(row.build_id, replace(case.actor, actor_ref="other"))


def test_native_expired_lease_takeover_fences_old_owner(case):
    repo = case.repo(case.worker)
    repo.submit(BuildRequest(case.scope), case.actor, case.key)
    first = repo.claim("first")
    assert first is not None
    with case.worker.begin() as connection:
        connection.execute(
            s.local_dashboard_build.update()
            .where(s.local_dashboard_build.c.build_id == first.build_id)
            .values(lease_expires_at_utc=case.clock() - timedelta(seconds=1))
        )
    second = repo.claim("second")
    assert (
        second is not None and second.fence == first.fence + 1 and second.build_id == first.build_id
    )
    with pytest.raises(LocalRepositoryError):
        repo.renew(first, actor=case.actor, valid_until=first.expires_at_utc)


def test_native_cancel_invalidates_claim_without_publishing(case):
    repo = case.repo(case.worker)
    row = repo.submit(BuildRequest(case.scope), case.actor, case.key)
    claim = repo.claim("worker")
    assert claim is not None
    cancelled = repo.cancel(row.build_id, case.actor)
    assert cancelled.state == "failed" and cancelled.fence > claim.fence
    with pytest.raises(LocalRepositoryError):
        repo.renew(claim, actor=case.actor, valid_until=claim.expires_at_utc)
    assert repo.publication(row.build_id, case.actor) is None


def test_native_expiry_preserves_previous_pointer(case):
    repo = case.repo(case.worker)
    row = repo.submit(BuildRequest(case.scope), case.actor, case.key)
    with case.worker.begin() as connection:
        before = connection.execute(select(s.local_dashboard_pointer)).all()
        # Preserve created<expires while using the already-created row's UTC time.
        created = connection.execute(
            select(s.local_dashboard_build.c.created_at_utc).where(
                s.local_dashboard_build.c.build_id == row.build_id
            )
        ).scalar_one()
        connection.execute(
            s.local_dashboard_build.update()
            .where(s.local_dashboard_build.c.build_id == row.build_id)
            .values(
                created_at_utc=created - timedelta(seconds=2),
                expires_at_utc=created - timedelta(seconds=1),
            )
        )
    repo.claim("worker")
    assert repo.get(row.build_id, case.actor).state == "expired"
    with case.reader.connect() as connection:
        assert connection.execute(select(s.local_dashboard_pointer)).all() == before


def test_native_full_freeze_and_payload_transition_without_candidate(case):
    repo = case.repo(case.worker)
    row = repo.submit(BuildRequest(case.scope), case.actor, case.key)
    claim = repo.claim("worker")
    assert claim is not None
    with case.native_inputs().hold_exact(case.scope, case.receipts, case.actor, None) as held:
        frozen = repo.freeze(claim, case.actor, held)
    current = repo.get(row.build_id, case.actor)
    assert (
        current.payload_sha256 == frozen.payload_sha256 != row.payload_sha256
        and current.snapshot_id is None
    )
    assert repo.replay(BuildRequest(case.scope), case.actor, case.key) == current
    assert repo.frozen(current) == frozen


def test_native_freeze_partial_failure_rolls_back_all_children(case):
    repo = case.repo(case.worker)
    row = repo.submit(BuildRequest(case.scope), case.actor, case.key)
    claim = repo.claim("worker")

    def fail(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("INSERT INTO LOCAL_DASHBOARD_BUILD_DEPENDENCY"):
            raise RuntimeError("synthetic freeze dependency failure")

    event.listen(case.worker, "before_cursor_execute", fail)
    try:
        with case.native_inputs().hold_exact(case.scope, case.receipts, case.actor, None) as held:
            with pytest.raises(RuntimeError, match="dependency failure"):
                repo.freeze(claim, case.actor, held)
    finally:
        event.remove(case.worker, "before_cursor_execute", fail)
    assert repo.get(row.build_id, case.actor).payload_sha256 == row.payload_sha256
    with case.reader.connect() as connection:
        for table in (
            s.local_dashboard_build_freeze,
            s.local_dashboard_build_input,
            s.local_dashboard_build_dependency,
        ):
            assert (
                connection.execute(select(table).where(table.c.build_id == row.build_id)).first()
                is None
            )


def test_native_ambiguous_freeze_reads_original_no_second_insert(case):
    repo = case.repo(case.worker)
    repo.submit(BuildRequest(case.scope), case.actor, case.key)
    claim = repo.claim("worker")
    original = repo._transaction
    writes = 0

    @contextmanager
    def lost_ack(*, write=False):
        nonlocal writes
        with original(write=write) as connection:
            yield connection
        if write:
            writes += 1
            raise CommitUnknown()

    repo._transaction = lost_ack
    with case.native_inputs().hold_exact(case.scope, case.receipts, case.actor, None) as held:
        frozen = repo.freeze(claim, case.actor, held)
    assert writes == 1 and repo.frozen(repo.get(claim.build_id, case.actor)) == frozen


def test_native_source_job_exact_freeze_then_real_writer_publication(case):
    if case.jobs is None:
        pytest.skip("UNRUN: real completed-source-job reader capability missing")
    worker = case.repo(case.worker)
    authority = case.native_inputs()
    adapter = SourceJobBuilds(
        worker, jobs=case.jobs, authority=authority, reauthorize=case.identity
    )
    row = adapter.submit(case.scope, case.receipts, case.actor, case.source_job_id, case.key)
    frozen = worker.frozen(row)
    assert frozen is not None and frozen.receipts == tuple(
        sorted(case.receipts, key=lambda r: r.input_version_id)
    )
    # Analysis selector intentionally disabled: exact source job never uses latest.
    pump = DashboardBuildPump(
        worker,
        authority=authority,
        selection=None,
        writers=PublishedDatasetWriters(
            MySqlDashboardStore(case.worker), clock=case.clock, reauthorize=case.identity
        ),
        actors=case.actors,
        clock=case.clock,
    )
    assert pump.tick("worker")
    receipt = adapter.publication(row.build_id, case.actor)
    assert receipt is not None and receipt.snapshot_id == frozen.snapshot_id
    assert (
        adapter.submit(case.scope, case.receipts, case.actor, case.source_job_id, case.key).state
        == "succeeded"
    )
    assert worker.get(row.build_id, case.actor).state == "succeeded"
