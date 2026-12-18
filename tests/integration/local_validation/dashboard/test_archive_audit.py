"""Collect-only native archive protocol cases with the three exactly approved injected app roles.

No environment, engine creation, provisioning, grants, root migration capability,
shared fixture or cleanup. Controller owns an isolated l05 and real publication.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import Engine, event, select
from sqlalchemy.exc import DBAPIError

from cardbi.contracts.access import Principal
from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.ports import LocalActorAuthority
from cardbi.local_validation.report_artifact_store import (
    ProtectedLocalReportArtifactReader,
    ProtectedLocalReportArtifactStore,
)
from cardbi.local_validation.dashboard.archive import DashboardArchiveService, ArchivePump
from cardbi.local_validation.dashboard.archive_artifacts import ArchiveRenderer
from cardbi.local_validation.dashboard.archive_authority import ArchiveDatasetAuthority
from cardbi.local_validation.dashboard.archive_repository import ArchiveRepository
from cardbi.local_validation.dashboard.archive_sql import MySqlArchiveStore, SqlArchiveParentLookup
from cardbi.local_validation.dashboard.archive_schema import (
    local_dashboard_archive as requests,
    local_dashboard_archive_audit as audits,
)
from cardbi.local_validation.dashboard.contracts import DashboardQuery
from cardbi.local_validation.dashboard.dataset_repository import DashboardDatasetReader
from cardbi.local_validation.dashboard.dataset_transactions import MySqlDashboardStore

pytestmark = pytest.mark.integration

_APPROVED_ACCOUNTS = {
    "read": "cardbi_dashboard_read_test",
    "control": "cardbi_dashboard_control_test",
    "worker": "cardbi_dashboard_worker_test",
}


def _approved_archive_account(engine: Engine, role: str) -> str:
    """Offline identity boundary: never opens a connection or invents aliases."""
    expected = _APPROVED_ACCOUNTS.get(role)
    url = engine.url
    if (
        expected is None
        or engine.dialect.name != "mysql"
        or (url.host, url.port, url.database, url.username)
        != ("127.0.0.1", 3307, "cardbi_test", expected)
    ):
        raise RuntimeError(
            "Only the three exactly approved archive accounts at the isolated endpoint are permitted"
        )
    return expected


@dataclass(frozen=True)
class ArchiveNativeCapability:
    read: Engine
    control: Engine
    worker: Engine
    actor: Principal
    query: DashboardQuery
    actors: LocalActorAuthority
    clock: Callable[[], datetime]
    artifact_reader: ProtectedLocalReportArtifactReader
    artifact_store: ProtectedLocalReportArtifactStore


ARCHIVE_APPLICATION_CAPABILITY = pytest.StashKey[ArchiveNativeCapability]()


@pytest.fixture
def archive_native(request, tmp_path_factory):
    if Path(request.module.__file__).resolve() != Path(__file__).resolve():
        raise RuntimeError("Archive app capability is restricted to its owning test module")
    cap = request.config.stash.get(ARCHIVE_APPLICATION_CAPABILITY, None)
    if cap is None:
        pytest.skip(
            "UNRUN: controller must inject the three approved isolated archive app identities"
        )
    if type(cap) is not ArchiveNativeCapability:
        raise RuntimeError("Archive app capability type refused")
    from cardbi.local_validation.storage import read_local_acl

    fresh_root = tmp_path_factory.getbasetemp().resolve()
    store_root = cap.artifact_store.settings.storage_root.resolve()
    if (
        not store_root.is_relative_to(fresh_root)
        or cap.artifact_store._reader is read_local_acl
        or cap.artifact_reader._read_settings.storage_root.resolve() != store_root
    ):
        raise RuntimeError(
            "Archive native artifact providers require a fresh pytest root and injected synthetic ACL"
        )
    accounts = []
    for role in ("read", "control", "worker"):
        engine = getattr(cap, role)
        url = engine.url
        accounts.append(_approved_archive_account(engine, role))
        with engine.connect() as connection:
            database, user, version, mode = connection.exec_driver_sql(
                "SELECT DATABASE(),CURRENT_USER(),VERSION(),@@SESSION.sql_mode"
            ).one()
            if (
                database != "cardbi_test"
                or user.split("@", 1)[0] != url.username
                or not version.startswith("8.4.")
            ):
                raise RuntimeError("Archive app actual identity refused")
            if not {"STRICT_TRANS_TABLES", "STRICT_ALL_TABLES"} & set(mode.split(",")):
                raise RuntimeError("Archive native app sessions require strict mode")
    if len(set(accounts)) != 3:
        raise RuntimeError("Archive app roles must be distinct")
    # No source/provider/credential work: controller supplies a real retained
    # synthetic publication and fresh protected test-root artifact capabilities.
    lookup = SqlArchiveParentLookup(cap.read)
    reader = DashboardDatasetReader(
        MySqlDashboardStore(cap.read),
        clock=cap.clock,
        reauthorize=lambda actor: cap.actors.current_principal(actor.actor_ref),
    )
    parents = ArchiveDatasetAuthority(reader, lookup, actors=cap.actors, clock=cap.clock)
    read = MySqlArchiveStore(cap.read, role="read")
    control = MySqlArchiveStore(cap.control, role="control")
    worker = MySqlArchiveStore(cap.worker, role="worker")
    webrepo = ArchiveRepository(read, control, actors=cap.actors, clock=cap.clock)
    workrepo = ArchiveRepository(read, None, worker, actors=cap.actors, clock=cap.clock)
    renderer = ArchiveRenderer()
    service = DashboardArchiveService(
        webrepo,
        webrepo,
        parents,
        cap.artifact_reader,
        actors=cap.actors,
        clock=cap.clock,
        renderer=renderer,
    )
    pump = ArchivePump(
        workrepo, parents, cap.artifact_store, actors=cap.actors, clock=cap.clock, renderer=renderer
    )
    with parents.hold(cap.query, cap.actor):
        pass
    return cap, service, pump, webrepo


def test_native_submit_claim_ready_and_audit_before_return(archive_native):
    cap, service, pump, _ = archive_native
    first = service.submit(cap.query, cap.actor, "native-archive-audit")
    assert service.submit(cap.query, cap.actor, "native-archive-audit") == first
    assert pump.tick(cap.clock())
    assert service.get(first.archive_id, cap.actor).state == "ready"
    content = service.download(first.archive_id, cap.actor, "native-correlation")
    assert b"<html" in content
    with cap.control.connect() as connection:
        rows = (
            connection.execute(select(audits).where(audits.c.archive_id == first.archive_id))
            .mappings()
            .all()
        )
        assert len(rows) == 1 and rows[0]["kind"] == "download"
    assert service.download(first.archive_id, cap.actor, "native-correlation") == content


def test_native_ready_gate_does_no_population_or_file_work_under_lock(archive_native):
    cap, service, pump, _ = archive_native
    service.submit(cap.query, cap.actor, "native-short-gate")
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.upper())

    event.listen(cap.worker, "before_cursor_execute", capture)
    try:
        assert pump.tick(cap.clock())
    finally:
        event.remove(cap.worker, "before_cursor_execute", capture)
    assert not any(
        sql.lstrip().startswith(("CREATE", "ALTER", "DROP"))
        or "LOCAL_ODS" in sql
        or "LOCAL_DASHBOARD_CELL" in sql
        for sql in statements
    )


def test_native_audit_insert_failure_releases_no_bytes(archive_native):
    cap, service, pump, _ = archive_native
    row = service.submit(cap.query, cap.actor, "native-audit-failure")
    pump.tick(cap.clock())

    def deny(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("INSERT INTO LOCAL_DASHBOARD_ARCHIVE_AUDIT"):
            raise SnapshotContractError("PUBLICATION_FAILED")

    event.listen(cap.control, "before_cursor_execute", deny)
    try:
        with pytest.raises(SnapshotContractError):
            service.download(row.archive_id, cap.actor, "blocked-audit")
    finally:
        event.remove(cap.control, "before_cursor_execute", deny)


@pytest.mark.parametrize("outcome", ["committed", "unresolved"])
def test_native_original_audit_commit_recovery_only(archive_native, outcome):
    from contextlib import contextmanager
    from cardbi.local_validation.dashboard.archive_contracts import ArchiveCommitUnknown

    cap, service, pump, repository = archive_native
    row = service.submit(cap.query, cap.actor, "native-unknown-audit")
    pump.tick(cap.clock())
    original = repository._control.transaction

    @contextmanager
    def ambiguous(*, write=False):
        with original(write=write) as transaction:
            if write and outcome == "unresolved":
                raise ArchiveCommitUnknown()
            yield transaction
        if write:
            raise ArchiveCommitUnknown()

    repository._control.transaction = ambiguous
    try:
        if outcome == "committed":
            assert service.download(row.archive_id, cap.actor, "native-unknown-correlation")
        else:
            with pytest.raises(SnapshotContractError):
                service.download(row.archive_id, cap.actor, "native-unknown-correlation")
    finally:
        repository._control.transaction = original


@pytest.mark.parametrize("role,table", [("read", requests), ("read", audits), ("worker", audits)])
def test_native_minimal_accounts_cannot_cross_role_dml(archive_native, role, table):
    cap, _, _, _ = archive_native
    with getattr(cap, role).connect() as connection:
        with pytest.raises(DBAPIError):
            # Even no-match DML must require a privilege this account lacks.
            connection.execute(table.delete().where(table.c.archive_id == "no-match"))
        connection.rollback()
