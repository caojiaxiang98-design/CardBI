"""Real database session loss must never release an uncommitted source launch."""

from datetime import timedelta
from threading import get_ident
from pathlib import Path
import subprocess
import sys

import pytest
from sqlalchemy import event
from pymysql.err import OperationalError

from cardbi.connector.smartbi.ledger import _ExtractionLedgerRepository, UnitIdentity
from cardbi.connector.smartbi.operator import (
    ProcessAbsenceEvidence,
    ResolutionReason,
    SourceEffectResolutionOperator,
)


def test_lost_launch_session_cannot_start_after_adjudication(adapter_harness):
    engine = adapter_harness.engine
    launching_thread = get_ident()
    session = []
    batch = adapter_harness._request("launch-loss").batch_identity
    identity = UnitIdentity(batch.source_resource_id, batch.institution_id, batch.business_date)
    repository = _ExtractionLedgerRepository(engine, initial_checkpoint_date=batch.business_date)
    children = []

    def capture(connection, _cursor, statement, _parameters, _context, _many):
        if get_ident() == launching_thread and statement.startswith(
            "SELECT status,lease_owner,lease_expires_at_utc,fencing_token"
        ):
            session[:] = [connection.connection.driver_connection.thread_id()]

    def builder(_extractor, home):
        runner = adapter_harness._runner(home)
        launcher = runner._launcher

        def delayed_launcher(*args, **kwargs):
            assert session
            with engine.connect() as connection:
                assert (
                    connection.exec_driver_sql("SELECT CURRENT_USER()").scalar_one()
                    == "cardbi_test@%"
                )
                connection.exec_driver_sql(f"KILL CONNECTION {int(session[0])}")
            adapter_harness._clock.advance(60)
            assert (
                repository.acquire_unit(
                    identity, "recovery-worker", timedelta(seconds=30), adapter_harness._clock()
                )
                is None
            )
            with engine.connect() as connection:
                row = connection.exec_driver_sql(
                    "SELECT unit_id,attempt_id,source_effect_generation,source_effect_state "
                    "FROM smartbi_extraction_attempt"
                ).one()
            assert row.source_effect_state == "unknown"
            assert adapter_harness._invocations() == 0
            evidence = ProcessAbsenceEvidence(
                identity,
                row.unit_id,
                row.attempt_id,
                row.source_effect_generation,
                "gate0.operator",
                "urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614174097",
                "a" * 64,
                adapter_harness._clock(),
                ResolutionReason.PROCESS_ABSENCE_VERIFIED,
            )
            SourceEffectResolutionOperator(engine).record(evidence, adapter_harness._clock())
            child = launcher(*args, **kwargs)
            children.append(child)
            return child

        runner._launcher = delayed_launcher
        return runner

    event.listen(engine, "after_cursor_execute", capture)
    try:
        first = adapter_harness.extract(
            "authentication_failure", run_id="launch-loss-old", runner_builder=builder
        )
    finally:
        event.remove(engine, "after_cursor_execute", capture)
    assert first.invocations == 0, "old source executed after its absence adjudication"
    assert len(children) == 1 and children[0].returncode is not None
    adapter_harness._assert_pid_gone(children[0].pid)
    adapter_harness.assert_safe(first)
    second = adapter_harness.extract("authentication_failure", run_id="launch-loss-new")
    assert second.invocations == 1


@pytest.mark.parametrize(
    "boundary", ["created", "contained", "recorded", "commit", "commit_unknown"]
)
def test_connection_loss_aborts_contained_child_before_recovery(
    adapter_harness, monkeypatch, boundary
):
    engine = adapter_harness.engine
    session = []
    children = []
    injected = []
    thread = get_ident()
    original_commit = engine.dialect.do_commit

    def lose():
        if injected:
            return
        injected.append(True)
        with engine.connect() as connection:
            assert (
                connection.exec_driver_sql("SELECT CURRENT_USER()").scalar_one() == "cardbi_test@%"
            )
            connection.exec_driver_sql(f"KILL CONNECTION {int(session[0])}")

    def after_sql(connection, _cursor, statement, _parameters, _context, _many):
        if get_ident() != thread:
            return
        if statement.startswith("SELECT status,lease_owner,lease_expires_at_utc,fencing_token"):
            session[:] = [connection.connection.driver_connection.thread_id()]
        if boundary == "recorded" and "SET source_effect_state='launched'" in statement:
            lose()

    def before_commit(connection):
        if (
            boundary == "commit"
            and children
            and not injected
            and (connection.connection.driver_connection.thread_id() == session[0])
        ):
            lose()

    def uncertain_commit(connection):
        is_launch = (
            boundary == "commit_unknown"
            and children
            and not injected
            and (connection.thread_id() == session[0])
        )
        original_commit(connection)
        if is_launch:
            injected.append(True)
            # The server committed; the client cannot know that the acknowledgement
            # was lost. It still must abort, never resume or inspect-and-retry launch.
            raise OperationalError(2013, "synthetic lost commit acknowledgement")

    def builder(_extractor, home):
        runner = adapter_harness._runner(home)
        original_launch, original_owner = runner._launcher, runner._process_owner_factory

        def launch(*args, **kwargs):
            child = original_launch(*args, **kwargs)
            children.append(child)
            if boundary == "created":
                lose()
            return child

        def own(child):
            owner = original_owner(child)
            if boundary == "contained":
                lose()
            return owner

        runner._launcher, runner._process_owner_factory = launch, own
        return runner

    event.listen(engine, "after_cursor_execute", after_sql)
    event.listen(engine, "commit", before_commit)
    monkeypatch.setattr(engine.dialect, "do_commit", uncertain_commit)
    try:
        first = adapter_harness.extract(
            "authentication_failure", run_id="boundary-old", runner_builder=builder
        )
    finally:
        event.remove(engine, "after_cursor_execute", after_sql)
        event.remove(engine, "commit", before_commit)
        monkeypatch.setattr(engine.dialect, "do_commit", original_commit)
    assert injected and len(children) == 1
    assert first.invocations == 0
    assert first.result.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
    assert children[0].returncode is not None
    adapter_harness._assert_pid_gone(children[0].pid)
    adapter_harness.assert_safe(first)
    adapter_harness._clock.advance(60)
    blocked = adapter_harness.extract("authentication_failure", run_id="boundary-blocked")
    assert (
        blocked.invocations == 0 and blocked.result.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
    )
    batch = first.request.batch_identity
    identity = UnitIdentity(batch.source_resource_id, batch.institution_id, batch.business_date)
    with engine.connect() as connection:
        row = connection.exec_driver_sql(
            "SELECT unit_id,attempt_id,source_effect_generation,source_effect_state,source_launch_id "
            "FROM smartbi_extraction_attempt"
        ).one()
    assert row.source_effect_state == "unknown"
    assert (row.source_launch_id is not None) == (boundary == "commit_unknown")
    SourceEffectResolutionOperator(engine).record(
        ProcessAbsenceEvidence(
            identity,
            row.unit_id,
            row.attempt_id,
            row.source_effect_generation,
            "gate0.operator",
            "urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614174096",
            "b" * 64,
            adapter_harness._clock(),
            ResolutionReason.PROCESS_ABSENCE_VERIFIED,
        ),
        adapter_harness._clock(),
    )
    second = adapter_harness.extract("authentication_failure", run_id="boundary-new")
    assert second.invocations == 1


def test_process_creation_failure_never_commits_launch(adapter_harness):
    def builder(_extractor, home):
        runner = adapter_harness._runner(home)

        def fail(*_args, **_kwargs):
            raise FileNotFoundError("synthetic private path must not escape")

        runner._launcher = fail
        return runner

    result = adapter_harness.extract(
        "authentication_failure", run_id="creation-failure", runner_builder=builder
    )
    assert result.invocations == 0
    adapter_harness.assert_safe(result)
    with adapter_harness.engine.connect() as connection:
        assert connection.exec_driver_sql(
            "SELECT source_launch_id,source_launch_pid FROM smartbi_extraction_attempt"
        ).one() == (None, None)


@pytest.mark.parametrize("boundary", ["contained", "committed"])
def test_collector_crash_keeps_unresolved_effect_and_contained_child_cannot_query(
    adapter_harness, boundary
):
    root = adapter_harness.root / "crashed-collector"
    root.mkdir()
    completed = subprocess.run(
        [sys.executable, "-m", "tests.fixtures.fake_collector_launch_crash", str(root), boundary],
        capture_output=True,
        timeout=30,
        check=False,
        cwd=Path(__file__).resolve().parents[3],
    )
    assert completed.returncode == 79
    assert not completed.stdout and not completed.stderr
    assert not (root / "external-invocation-counter.txt").exists()
    adapter_harness._assert_pid_gone(int((root / "contained.pid").read_text(encoding="ascii")))
    with adapter_harness.engine.connect() as connection:
        row = connection.exec_driver_sql(
            "SELECT unit_id,attempt_id,source_effect_generation,source_effect_state,source_launch_id "
            "FROM smartbi_extraction_attempt"
        ).one()
    assert row.source_effect_state == ("active" if boundary == "contained" else "launched")
    assert (row.source_launch_id is not None) == (boundary == "committed")
    adapter_harness._clock.advance(60)
    blocked = adapter_harness.extract("authentication_failure", run_id="after-crash-blocked")
    assert (
        blocked.invocations == 0 and blocked.result.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
    )
    batch = blocked.request.batch_identity
    identity = UnitIdentity(batch.source_resource_id, batch.institution_id, batch.business_date)
    SourceEffectResolutionOperator(adapter_harness.engine).record(
        ProcessAbsenceEvidence(
            identity,
            row.unit_id,
            row.attempt_id,
            row.source_effect_generation,
            "gate0.operator",
            "urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614174095",
            "c" * 64,
            adapter_harness._clock(),
            ResolutionReason.PROCESS_ABSENCE_VERIFIED,
        ),
        adapter_harness._clock(),
    )
    second = adapter_harness.extract("authentication_failure", run_id="after-crash-allowed")
    assert second.invocations == 1
    assert not (root / "external-invocation-counter.txt").exists()
