"""Actual-role Task7 cases: author/collect only; parent alone executes SQL.

Schema/grants are parent setup. Application calls use only their dedicated
Engine, with all other SQLAlchemy Engine authority refused during each phase.
No source producer, receipt substitute, or publication setup is introduced.
"""

from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import Engine, event, false, func, literal, select, text
from sqlalchemy.exc import DBAPIError

from cardbi.local_validation.contracts import LocalErrorCode
from cardbi.local_validation.control_contracts import (
    ControlState,
    ControlTerminalState,
    local_control_policy_sha256,
)
from cardbi.local_validation.control_repository import MySqlLocalControlRepository
from cardbi.local_validation.report_builder import local_report_request_sha256
from cardbi.local_validation.repository import LocalRepositoryError
from cardbi.local_validation.schema import (
    local_artifact,
    local_control_request,
    local_control_value,
    local_event,
    local_input_member,
    local_input_version,
    local_job,
    local_job_filter,
    local_job_unit,
    local_launch_event,
    local_ods_row_version,
    local_plan,
    local_report_pointer,
    local_report_snapshot,
    local_snapshot_input,
    local_source_attempt,
    local_source_unit,
)
from tests.helpers.local_validation import principal
from tests.integration.local_validation.conftest import synthetic_plan
from tests.integration.local_validation.test_controls import repository
from tests.integration.local_validation.test_inputs import (
    inputs_case,  # noqa: F401 -- fixture registration only
    inputs_dependencies,  # noqa: F401 -- fixture registration only
)
from tests.integration.local_validation.test_permissions import _role_engine
from tests.integration.local_validation.test_snapshot_file_artifacts import (
    protected_artifacts,  # noqa: F401 -- fixture registration only
)
from tests.integration.local_validation.test_snapshots import snapshots  # noqa: F401

pytestmark = pytest.mark.integration

_RESULT_COLUMNS = (
    "result_plan_id",
    "result_complete",
    "coverage_generation",
    "binding_generation",
    "artifact_sha256",
    "capability_sha256",
    "policy_sha256",
    "checked_at_utc",
)
_SOURCE_TABLES = (local_source_unit, local_source_attempt, local_launch_event)
_IMMUTABLE_TABLES = (
    local_input_version,
    local_ods_row_version,
    local_input_member,
    local_launch_event,
    local_snapshot_input,
    local_artifact,
)


@contextmanager
def _only_role_sql(engine):
    """Observe real calls, including any connection opened before this phase."""

    def refuse_other_engine(connection, cursor, statement, parameters, context, executemany):
        if connection.engine is not engine:
            pytest.fail("application borrowed a different Engine's SQL authority")

    event.listen(Engine, "before_cursor_execute", refuse_other_engine)
    try:
        yield
    finally:
        event.remove(Engine, "before_cursor_execute", refuse_other_engine)


def _denied(connection, statement, codes=(1142, 1143)):
    # Do not accept connectivity/authentication/missing-table/constraint errors
    # as a privilege denial, and never format SQL parameters or driver messages.
    try:
        with pytest.raises(DBAPIError) as caught:
            connection.execute(statement)
        number = caught.value.orig.args[0]
        assert type(number) is int and number in codes
    finally:
        connection.rollback()


def _empty_insert(table):
    # No source-table SELECT privilege can conceal an accidentally allowed
    # INSERT. Even with excessive grants this literal SELECT inserts zero rows.
    return table.insert().from_select(
        list(table.c.keys()), select(*(literal(None) for _ in table.c)).where(false())
    )


def test_actual_web_worker_preview_promotion_is_atomic_and_scoped(local_schema, monkeypatch):
    """Catch Web escalation, split plan/result/T commits, or source allocation."""
    proposal = synthetic_plan()  # explicitly synthetic, UNSAVED, no input receipts
    proposal = replace(proposal, request_sha256=local_report_request_sha256(proposal.request))
    owner = principal()

    def forbidden_source(*args, **kwargs):
        pytest.fail("preview attempted a source/child process")

    monkeypatch.setattr("subprocess.Popen", forbidden_source)
    # local_schema is ONLY setup/teardown. No ordinary-engine query or adapter
    # is used below; even observation reads use the actual Worker identity.
    with _role_engine("WEB") as web_engine, _role_engine("WORKER") as worker_engine:
        with _only_role_sql(web_engine):
            web = MySqlLocalControlRepository(web_engine)
            requested = web.submit_preview(proposal.request, owner, "role-preview", "trace-1")
            assert requested.state is ControlState.QUEUED
            assert not requested.completion_recorded and requested.plan_id is None
            assert (
                web.submit_preview(proposal.request, owner, "role-preview", "trace-2") == requested
            )
            assert web.get_control(requested.request_id, owner) == requested
            with pytest.raises(LocalRepositoryError) as denied:
                web.claim_control("role-worker", datetime.now(UTC))
            assert denied.value.code is LocalErrorCode.UNAUTHORIZED

        with _only_role_sql(worker_engine):
            worker = repository(worker_engine)  # real B adapter + configured actor authority + C
            claim = worker.claim_control("role-worker", datetime.now(UTC))
            assert claim is not None and claim.request_id == requested.request_id
            assert worker.load_control(claim).payload.spec == proposal.request
            proposal = replace(
                proposal,
                created_at_utc=datetime.now(UTC),
                expires_at_utc=requested.expires_at_utc,
            )
            with worker_engine.connect() as connection:
                assert connection.scalar(select(func.count()).select_from(local_plan)) == 0

        # Use a genuine LIVE claim and a valid proposal: a stale/invalid DTO
        # must not be the reason the Web-constructed adapter rejects Worker work.
        with _only_role_sql(web_engine):
            for finish in (
                lambda: web.finish_plan(claim, proposal, None),
                lambda: web.finish_control(
                    claim, ControlTerminalState.FAILED, LocalErrorCode.PLAN_STALE
                ),
            ):
                with pytest.raises(LocalRepositoryError) as denied:
                    finish()
                assert denied.value.code is LocalErrorCode.UNAUTHORIZED

        with _only_role_sql(worker_engine):
            checked_at = datetime.now(UTC)
            worker._clock = lambda: checked_at
            insert_event = worker._insert_event

            def refuse_terminal(connection, control_event):
                if control_event.action == "control_completed":
                    raise LocalRepositoryError(LocalErrorCode.COMMIT_UNKNOWN)
                insert_event(connection, control_event)

            # Same fault seam as test_controls: real plan/header DML precedes
            # the injected terminal fault, and C must roll the entire root back.
            with monkeypatch.context() as patch:
                patch.setattr(worker, "_insert_event", refuse_terminal)
                with pytest.raises(LocalRepositoryError) as failed:
                    worker.finish_plan(claim, proposal, None)
                assert failed.value.code is LocalErrorCode.COMMIT_UNKNOWN
            with worker_engine.connect() as connection:
                header = connection.execute(select(local_control_request)).mappings().one()
                assert all(header[name] is None for name in _RESULT_COLUMNS)
                assert connection.scalar(select(func.count()).select_from(local_plan)) == 0
                assert (
                    connection.scalar(
                        select(func.count())
                        .select_from(local_event)
                        .where(local_event.c.action == "plan_saved")
                    )
                    == 0
                )
                assert sorted(
                    connection.execute(
                        select(local_event.c.action).where(
                            local_event.c.correlation_id == requested.request_id
                        )
                    ).scalars()
                ) == ["control_claimed", "control_requested_preview"]
            done = worker.finish_plan(claim, proposal, None)
            assert done.state is ControlState.COMPLETED and done.completion_recorded
            assert done.plan_id == proposal.plan_id
            assert worker.finish_plan(claim, proposal, None) == done
            with worker_engine.connect() as connection:
                header = connection.execute(select(local_control_request)).mappings().one()
                assert all(header[name] is not None for name in _RESULT_COLUMNS)
                assert header["result_complete"] is False
                assert tuple(header[name] for name in _RESULT_COLUMNS) == (
                    proposal.plan_id,
                    False,  # missing authenticated inputs; completion != coverage
                    proposal.coverage_generation,
                    proposal.binding_generation,
                    proposal.artifact_sha256,
                    proposal.capability_sha256,
                    local_control_policy_sha256(proposal.policy),
                    checked_at,
                )
                assert header["checked_at_utc"] >= proposal.created_at_utc
                assert (
                    connection.scalar(
                        select(func.count())
                        .select_from(local_event)
                        .where(local_event.c.action == "plan_saved")
                    )
                    == 1
                )
                assert sorted(
                    connection.execute(
                        select(local_event.c.action).where(
                            local_event.c.correlation_id == requested.request_id
                        )
                    ).scalars()
                ) == ["control_claimed", "control_completed", "control_requested_preview"]
                for table in (
                    local_job,
                    *_SOURCE_TABLES,
                    local_input_version,
                    local_ods_row_version,
                    local_input_member,
                    local_snapshot_input,
                    local_report_snapshot,
                    local_report_pointer,
                    local_artifact,
                ):
                    assert connection.scalar(select(func.count()).select_from(table)) == 0

        with _only_role_sql(web_engine):
            assert web.get_control(requested.request_id, owner) == done
            assert web.get_plan(done.plan_id, owner) == proposal
            for denied_actor in (
                replace(owner, actor_ref="synthetic-foreign"),
                replace(owner, institution_ids=owner.institution_ids[:1]),
            ):
                for read in (
                    lambda: web.get_control(requested.request_id, denied_actor),
                    lambda: web.get_plan(proposal.plan_id, denied_actor),
                ):
                    with pytest.raises(LocalRepositoryError) as denied:
                        read()
                    assert denied.value.code is LocalErrorCode.UNAUTHORIZED


def test_actual_role_denials_preserve_control_and_immutable_boundaries(local_schema):
    """Catch overbroad table/action grants independently of repository checks."""
    with _role_engine("WEB") as engine, _only_role_sql(engine), engine.connect() as connection:
        _denied(
            connection, local_control_request.update().where(false()).values(result_plan_id=None)
        )
        for table in (local_ods_row_version, local_input_member):
            _denied(connection, select(table).limit(0))
        for table in (*_SOURCE_TABLES, local_report_snapshot, local_report_pointer):
            _denied(connection, _empty_insert(table))
            key = next(iter(table.primary_key.columns))
            _denied(connection, table.update().where(false()).values({key.name: None}))
            _denied(connection, table.delete().where(false()))

    with _role_engine("READ") as engine, _only_role_sql(engine), engine.connect() as connection:
        for table in (
            local_control_request,
            local_control_value,
            local_event,
            local_plan,
            local_job,
            local_job_filter,
            local_job_unit,
            *_SOURCE_TABLES,
            local_ods_row_version,
            local_input_member,
        ):
            _denied(connection, select(table).limit(0))
        for table in (
            local_control_request,
            local_control_value,
            local_event,
            local_plan,
            local_job,
            local_job_filter,
            local_job_unit,
            *_SOURCE_TABLES,
            local_input_version,
            local_ods_row_version,
            local_input_member,
            local_report_snapshot,
            local_report_pointer,
            local_snapshot_input,
            local_artifact,
        ):
            _denied(connection, _empty_insert(table))
            key = next(iter(table.primary_key.columns))
            _denied(connection, table.update().where(false()).values({key.name: None}))
            _denied(connection, table.delete().where(false()))

    with _role_engine("WORKER") as engine, _only_role_sql(engine), engine.connect() as connection:
        for table in _IMMUTABLE_TABLES:
            key = next(iter(table.primary_key.columns))
            _denied(connection, table.update().where(false()).values({key.name: None}))
            _denied(connection, table.delete().where(false()))
        # Same bounded local targets as existing test_permissions. Parent owns
        # execution and grant setup; no new canary/table/account is provisioned.
        _denied(connection, text("ALTER TABLE local_event COMMENT='synthetic-role-denial-probe'"))
        _denied(
            connection,
            text("GRANT SELECT ON cardbi_test.local_event TO 'cardbi_local_worker_test'@'%'"),
            codes=(1142, 1143, 1227),
        )


def test_actual_published_roles_cancel_and_read_preserve_publication(
    snapshots,  # noqa: F811 -- imported fixture
    inputs_dependencies,  # noqa: F811 -- imported fixture
    protected_artifacts,  # noqa: F811 -- imported fixture
    tmp_path,
    monkeypatch,
):
    """Catch post-publication cancellation, role borrowing, or mutable history."""
    from hashlib import sha256

    from cardbi.local_validation.contracts import LocalJobState
    from cardbi.local_validation.rendering import render_local_html
    from cardbi.local_validation.report_artifact_store import ProtectedLocalReportArtifactReader
    from cardbi.local_validation.repository import MySqlLocalJobRepository
    from cardbi.local_validation.settings import LocalReportReadSettings
    from cardbi.local_validation.snapshot_repository import MySqlLocalSnapshotRepository
    from tests.unit.local_validation.test_storage import safe_facts

    def forbidden(*args, **kwargs):
        pytest.fail("published cancel/read attempted source, rebuild, or artifact writing")

    monkeypatch.setattr("subprocess.Popen", forbidden)
    store, _, clock, acl = protected_artifacts
    # Ordinary Engine is setup ONLY, as in the existing Worker-role file test.
    # This is authenticated synthetic input data, never a source/CLI invocation.
    snapshots.collect_synthetic()
    template, envelope, job_id = snapshots.make(generation=1)
    expected_html = render_local_html(envelope)
    html_sha = sha256(expected_html).hexdigest()
    owner = principal()
    denied_actors = (
        replace(owner, actor_ref="synthetic-foreign-published-reader"),
        replace(owner, institution_ids=owner.institution_ids[:1]),
    )
    read_settings = LocalReportReadSettings(tmp_path / "storage", tmp_path / "storage" / "reports")

    def facts(path):
        return replace(safe_facts(path), protected=True, owner_can_read=acl["allow"])

    aggregate_files = ProtectedLocalReportArtifactReader(
        read_settings, acl_reader=facts, clock=lambda: clock[0]
    )
    protected_tables = (
        local_input_version,
        local_ods_row_version,
        local_input_member,
        local_source_unit,
        local_source_attempt,
        local_launch_event,
    )
    publication_tables = (
        local_report_snapshot,
        local_report_pointer,
        local_snapshot_input,
        local_artifact,
    )

    def observe(connection, tables):
        # Full synthetic rows + independent counts preserve identities/content;
        # SQL is observation only, never an alternate publisher implementation.
        observed = {}
        for table in tables:
            rows = tuple(connection.execute(select(table).order_by(*table.primary_key.columns)))
            count = connection.scalar(select(func.count()).select_from(table))
            assert count == len(rows)
            observed[table.name] = (count, rows)
        return observed

    monkeypatch.setattr(snapshots.inputs, "read_fixed", forbidden)
    with (
        _role_engine("WORKER") as worker_engine,
        _role_engine("WEB") as web_engine,
        _role_engine("READ") as read_engine,
    ):
        with _only_role_sql(worker_engine):
            # Actual fixture rebind: both publisher AND fixed-input reader use
            # WORKER. Never call ordinary publisher(snapshots, ...) in this phase.
            worker_inputs = inputs_dependencies.repository(worker_engine)
            writer = MySqlLocalSnapshotRepository(
                worker_engine,
                worker_inputs,
                store,
                context=template.context,
                clock=lambda: clock[0],
            )
            with worker_engine.connect() as connection:
                inputs_before = observe(connection, protected_tables)
                assert all(count > 0 for count, _ in inputs_before.values())
            receipt = writer.publish(envelope, 0)
            assert receipt.snapshot_id == envelope.snapshot_id and receipt.revision == 1
            with worker_engine.connect() as connection:
                assert observe(connection, protected_tables) == inputs_before
                published_before = observe(connection, publication_tables)
                snapshot = connection.execute(select(local_report_snapshot)).mappings().one()
                pointer = connection.execute(select(local_report_pointer)).mappings().one()
                assert snapshot["state"] == "frozen"
                assert snapshot["publication_receipt_id"] == receipt.receipt_id
                assert snapshot["content_sha256"] == receipt.content_sha256
                assert snapshot["published_at_utc"] == receipt.published_at_utc
                assert pointer["snapshot_id"] == envelope.snapshot_id
                assert pointer["publication_receipt_id"] == receipt.receipt_id
                assert pointer["revision"] == 1
                html = (
                    connection.execute(
                        select(local_artifact).where(local_artifact.c.kind == "report-html")
                    )
                    .mappings()
                    .one()
                )
                assert html["content_sha256"] == html_sha

        # Only aggregate hold/read capability remains in the READ graph. These
        # guards also reject accidental fallback into the retained Worker graph.
        # Initial publication legitimately rebuilds the authenticated fixed
        # bundle to validate the envelope; forbid builds only after it commits.
        monkeypatch.setattr(
            "cardbi.local_validation.report_builder.LocalReportBuilder.build", forbidden
        )
        monkeypatch.setattr(worker_inputs, "read_fixed", forbidden)
        monkeypatch.setattr(inputs_dependencies.authority, "hold", forbidden)
        monkeypatch.setattr(store, "stage", forbidden)
        monkeypatch.setattr(
            "cardbi.local_validation.snapshot_repository.render_local_html", forbidden
        )

        with _only_role_sql(web_engine):
            web = MySqlLocalJobRepository(web_engine)  # no Worker settings, files or reader
            before = web.inspect_job(job_id, owner)
            assert before.state is LocalJobState.RUNNING and not before.cancel_requested
            assert before.snapshot_id is None and before.publication_receipt_id is None
            for actor in denied_actors:
                for operation in (web.inspect_job, web.request_cancel):
                    with pytest.raises(LocalRepositoryError) as denied:
                        operation(job_id, actor)
                    assert denied.value.code is LocalErrorCode.UNAUTHORIZED
            completed = web.request_cancel(job_id, owner)
            assert completed.state is LocalJobState.SUCCEEDED
            assert not completed.cancel_requested and completed.safe_error is None
            assert completed.snapshot_id == envelope.snapshot_id
            assert completed.publication_receipt_id == receipt.receipt_id
            assert web.inspect_job(job_id, owner) == completed
            assert web.request_cancel(job_id, owner) == completed

        with _only_role_sql(read_engine):
            reader = MySqlLocalSnapshotRepository(
                read_engine, None, aggregate_files, clock=lambda: clock[0]
            )
            for actor in denied_actors:
                for operation in (reader.resolve, reader.resolve_html):
                    with pytest.raises(LocalRepositoryError) as denied:
                        operation(envelope.snapshot_id, actor)
                    assert denied.value.code is LocalErrorCode.UNAUTHORIZED
            for _ in range(2):
                assert reader.resolve(envelope.snapshot_id, owner) == envelope
                actual_html = reader.resolve_html(envelope.snapshot_id, owner)
                assert actual_html == expected_html
                assert sha256(actual_html).hexdigest() == html_sha
            with reader.hold_publication(envelope.snapshot_id, owner) as held:
                assert held.envelope == envelope and held.receipt == receipt

        with _only_role_sql(worker_engine):
            with worker_engine.connect() as connection:
                assert observe(connection, protected_tables) == inputs_before
                assert observe(connection, publication_tables) == published_before
                assert (
                    connection.scalar(
                        select(func.count())
                        .select_from(local_event)
                        .where(
                            local_event.c.action == "cancel_after_publication",
                            local_event.c.object_ref == job_id,
                        )
                    )
                    == 1
                )
        assert len(store.staged) == 2  # one HTML + one authentic publication proof
