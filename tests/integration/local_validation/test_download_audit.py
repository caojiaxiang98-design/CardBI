"""Controller-only MySQL/temporary-role download gate; worker COLLECT ONLY.

No connection, fixture body, account or grant setup runs on import/collection.
Uses real protected aggregate files with explicitly synthetic ACL/input evidence.
"""

from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import Engine, event, false, select
from sqlalchemy.exc import OperationalError

from cardbi.contracts.access import ApplicationRole
from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.cli import _FixedActorAuthority
from cardbi.local_validation.console_service import LocalConsoleService
from cardbi.local_validation.contracts import LocalErrorCode
from cardbi.local_validation.control_repository import MySqlLocalControlRepository
from cardbi.local_validation.rendering import render_local_html
from cardbi.local_validation.report_artifact_store import ProtectedLocalReportArtifactReader
from cardbi.local_validation.repository import LocalRepositoryError, MySqlLocalJobRepository
from cardbi.local_validation.schema import local_event, local_metadata
from cardbi.local_validation.settings import LocalReportReadSettings
from cardbi.local_validation.snapshot_repository import MySqlLocalSnapshotRepository
from tests.helpers.local_validation import principal
from tests.integration.local_validation.test_control_permissions import _denied, _empty_insert
from tests.integration.local_validation.test_inputs import (
    inputs_case,  # noqa: F401 -- explicit fixture registration
    inputs_dependencies,  # noqa: F401 -- explicit fixture registration
)
from tests.integration.local_validation.test_permissions import _role_engine
from tests.integration.local_validation.test_snapshot_file_artifacts import (
    protected_artifacts,  # noqa: F401 -- explicit fixture registration
    publisher,
)
from tests.integration.local_validation.test_snapshots import snapshots  # noqa: F401
from tests.unit.local_validation.test_storage import safe_facts

pytestmark = pytest.mark.integration
ACTION = "html_download_authorized"


def _rows(engine):
    """Observation outside application phase, never alternate application SQL."""
    with engine.connect() as connection:
        return {
            table.name: tuple(
                connection.execute(select(table).order_by(*table.primary_key.columns))
            )
            for table in local_metadata.sorted_tables
        }


def _audits(engine):
    with engine.connect() as connection:
        return tuple(
            dict(row)
            for row in connection.execute(
                select(local_event).where(local_event.c.action == ACTION)
            ).mappings()
        )


@contextmanager
def _application_sql(web, read):
    """Fail on borrowed setup authority or any write except the audit INSERT."""
    writes = []

    def bounded(connection, cursor, statement, parameters, context, executemany):
        assert connection.engine in (web, read), "application borrowed setup/Worker SQL"
        assert context.compiled is not None
        operation = context.compiled.statement
        if operation.is_select:
            return
        assert connection.engine is web, "READ attempted a write"
        assert operation.is_insert and operation.table is local_event
        writes.append(operation)

    event.listen(Engine, "before_cursor_execute", bounded)
    try:
        yield writes
    finally:
        event.remove(Engine, "before_cursor_execute", bounded)


@pytest.fixture
def download_case(
    snapshots,  # noqa: F811 -- imported fixture
    protected_artifacts,  # noqa: F811 -- imported fixture
    tmp_path,
    monkeypatch,
):
    store, _, clock, acl = protected_artifacts
    snapshots.collect_synthetic()
    writer, old = publisher(snapshots, store, clock, generation=1)
    expected = render_local_html(old)
    writer.publish(old, 0)
    newer, current = publisher(snapshots, store, clock, generation=2)
    newer.publish(current, 1)
    orphan_writer, unpublished = publisher(snapshots, store, clock, generation=3)
    with pytest.raises(SnapshotContractError, match="PUBLICATION_CONFLICT"):
        orphan_writer.publish(unpublished, 1)
    pointer = snapshots.pointer()
    assert pointer["snapshot_id"] == current.snapshot_id
    before = _rows(snapshots.engine)

    def forbidden(*args, **kwargs):
        pytest.fail("download attempted source, rebuild, fixed inputs or artifact writes")

    # Publication legitimately authenticates/builds fixed inputs. Only poison
    # these seams AFTER all initial publishes/CAS-refusal setup have finished.
    monkeypatch.setattr(snapshots.inputs, "read_fixed", forbidden)
    monkeypatch.setattr(
        "cardbi.local_validation.report_builder.LocalReportBuilder.build", forbidden
    )
    monkeypatch.setattr("cardbi.local_validation.snapshot_repository.render_local_html", forbidden)
    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr(store, "stage", forbidden)

    def facts(path):
        return replace(safe_facts(path), protected=True, owner_can_read=acl["allow"])

    settings = LocalReportReadSettings(tmp_path / "storage", tmp_path / "storage" / "reports")
    artifacts = ProtectedLocalReportArtifactReader(
        settings, acl_reader=facts, clock=lambda: clock[0]
    )
    with _role_engine("WEB") as web, _role_engine("READ") as read:
        for engine in (web, read):
            engine.update_execution_options(isolation_level="READ COMMITTED")
            with engine.connect() as connection:
                assert connection.get_isolation_level() == "READ COMMITTED"
        controls = MySqlLocalControlRepository(
            web, actor_authority=_FixedActorAuthority(principal()), clock=lambda: clock[0]
        )
        reports = MySqlLocalSnapshotRepository(read, None, artifacts, clock=lambda: clock[0])
        jobs = MySqlLocalJobRepository(web)
        facade = LocalConsoleService(controls, controls, jobs, reports)
        yield SimpleNamespace(
            engine=snapshots.engine,
            web=web,
            read=read,
            controls=controls,
            reports=reports,
            facade=facade,
            old=old,
            current=current,
            unpublished=unpublished,
            expected=expected,
            clock=clock,
            pointer=pointer,
            before=before,
            snapshots=snapshots,
            store=store,
        )
    after = _rows(snapshots.engine)
    assert {k: v for k, v in after.items() if k != "local_event"} == {
        k: v for k, v in before.items() if k != "local_event"
    }
    assert snapshots.pointer() == pointer
    # Every preexisting event, including the queue gate, remains identical.
    assert set(before["local_event"]) <= set(after["local_event"])


def test_actual_web_read_download_records_immutable_historical_release(download_case):
    case = download_case
    correlation = uuid4().hex
    with _application_sql(case.web, case.read) as writes:
        assert (
            case.facade.download_html(case.old.snapshot_id, principal(), correlation)
            == case.expected
        )
        original = _audits(case.web)
        assert len(original) == 1
        row = original[0]
        assert row["action"] == ACTION and row["safe_code"] is None
        assert row["actor_ref"] == principal().actor_ref
        assert row["object_ref"] == case.old.snapshot_id and row["correlation_id"] == correlation
        assert row["occurred_at_utc"] == case.clock[0]
        assert len(row["event_id"]) == 64
        assert (
            case.facade.download_html(case.old.snapshot_id, principal(), correlation)
            == case.expected
        )
        assert _audits(case.web) == original
        assert len(writes) == 1
        with pytest.raises(LocalRepositoryError):
            case.facade.download_html(case.current.snapshot_id, principal(), correlation)
        assert _audits(case.web) == original
        assert (
            case.facade.download_html(case.old.snapshot_id, principal(), uuid4().hex)
            == case.expected
        )
        assert len(writes) == 2
        # Preview remains READ-only and does not append an audit.
        assert case.facade.html(case.old.snapshot_id, principal()) == case.expected
        assert len(writes) == 2
    # Verify CONTROL UPDATE(action)/DELETE denials, independently of adapter guards.
    # Column-level UPDATE(event_id) remains permitted for queue-gate locking.
    with case.web.connect() as connection:
        _denied(connection, local_event.update().where(false()).values(action=ACTION))
        _denied(connection, local_event.delete().where(false()))


@pytest.mark.parametrize("drift", ["actor", "scope", "role"])
def test_actual_foreign_or_reduced_authority_never_releases_or_audits(download_case, drift):
    case = download_case
    owner = principal()
    denied = (
        replace(owner, actor_ref="synthetic-foreign")
        if drift == "actor"
        else replace(owner, institution_ids=owner.institution_ids[:1])
        if drift == "scope"
        else replace(owner, role=ApplicationRole.ANALYST)
    )
    with _application_sql(case.web, case.read) as writes:
        with pytest.raises(LocalRepositoryError):
            case.facade.download_html(case.old.snapshot_id, denied, uuid4().hex)
        # Exercise independent CONTROL authorization too, bypassing READ.
        with pytest.raises(LocalRepositoryError):
            case.controls.record_html_download(case.old.snapshot_id, denied, uuid4().hex)
        assert not writes and not _audits(case.web)


def test_actual_web_audit_insert_failure_prevents_facade_release(download_case):
    """Real SQL/roles/read; narrowly injected server-error seam, not grant proof."""
    case = download_case
    attempted = []

    def refuse(connection, cursor, statement, parameters, context, executemany):
        operation = context.compiled.statement
        if operation.is_insert and operation.table is local_event:
            attempted.append(True)
            raise OperationalError("synthetic", {}, Exception(1142, "synthetic-audit-refusal"))

    with _application_sql(case.web, case.read):
        event.listen(case.web, "before_cursor_execute", refuse)
        try:
            with pytest.raises(LocalRepositoryError) as caught:
                case.facade.download_html(case.old.snapshot_id, principal(), uuid4().hex)
        finally:
            event.remove(case.web, "before_cursor_execute", refuse)
        assert caught.value.code is LocalErrorCode.UNAUTHORIZED
        assert attempted == [True] and not _audits(case.web)
        assert case.facade.html(case.old.snapshot_id, principal()) == case.expected


def test_actual_read_grants_refuse_audit_writes_and_cannot_replace_control(download_case):
    case = download_case
    with case.read.connect() as connection:
        _denied(connection, _empty_insert(local_event))
        _denied(connection, local_event.update().where(false()).values(action=ACTION))
        _denied(connection, local_event.delete().where(false()))
    read_controls = MySqlLocalControlRepository(
        case.read, actor_authority=_FixedActorAuthority(principal()), clock=lambda: case.clock[0]
    )
    facade = LocalConsoleService(
        case.controls, read_controls, MySqlLocalJobRepository(case.web), case.reports
    )
    with _application_sql(case.web, case.read) as writes:
        # READ authenticates actual bytes, then fails the CONTROL queue-gate
        # SELECT privilege. No facade bytes escape this incorrect composition.
        with pytest.raises(LocalRepositoryError) as caught:
            facade.download_html(case.old.snapshot_id, principal(), uuid4().hex)
        assert caught.value.code is LocalErrorCode.UNAUTHORIZED
        assert not writes and not _audits(case.web)


@pytest.mark.parametrize("reason", ["expired", "unpublished"])
def test_actual_expired_or_unpublished_read_prevents_audit(download_case, reason):
    case = download_case
    snapshot = case.old.snapshot_id
    if reason == "expired":
        html = next(
            m for m in case.store.staged if m.kind == "report-html" and m.snapshot_id == snapshot
        )
        case.clock[0] = html.expires_at_utc
    else:
        snapshot = case.unpublished.snapshot_id
    with _application_sql(case.web, case.read) as writes:
        with pytest.raises(SnapshotContractError):
            case.facade.download_html(snapshot, principal(), uuid4().hex)
        if reason == "unpublished":
            with pytest.raises(LocalRepositoryError):
                case.controls.record_html_download(snapshot, principal(), uuid4().hex)
        assert not writes and not _audits(case.web)


@pytest.mark.parametrize("committed", [True, False])
def test_actual_unknown_ack_releases_only_after_exact_durable_readback(
    download_case, monkeypatch, committed
):
    case = download_case
    original_commit = case.web.dialect.do_commit
    fired = []
    correlation = uuid4().hex

    def lose_ack(dbapi_connection):
        import pymysql

        fired.append(True)
        if committed:
            original_commit(dbapi_connection)
        else:
            dbapi_connection.rollback()
        raise pymysql.err.OperationalError(2013, "synthetic-audit-ack-loss")

    with _application_sql(case.web, case.read) as writes:
        with monkeypatch.context() as patch:
            patch.setattr(case.web.dialect, "do_commit", lose_ack)
            if committed:
                assert (
                    case.facade.download_html(case.old.snapshot_id, principal(), correlation)
                    == case.expected
                )
            else:
                with pytest.raises(LocalRepositoryError) as caught:
                    case.facade.download_html(case.old.snapshot_id, principal(), correlation)
                assert caught.value.code is LocalErrorCode.COMMIT_UNKNOWN
        assert fired == [True] and len(writes) == 1  # never blindly re-INSERT
        audits = _audits(case.web)
        assert len(audits) == int(committed)
        if committed:
            assert audits[0]["object_ref"] == case.old.snapshot_id
            assert audits[0]["correlation_id"] == correlation
            assert audits[0]["occurred_at_utc"] == case.clock[0]
