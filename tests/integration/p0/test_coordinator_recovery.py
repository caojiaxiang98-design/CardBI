"""Real MySQL P0 crash cuts with separate attempt/child/fake-source oracles.

The deliberately failing input-completion test preserves a production gap;
none of these tests substitute a fake campaign repository or a fake ledger.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC
from threading import Barrier, get_ident
from typing import Any

from pymysql.err import OperationalError
import pytest
from sqlalchemy import event

from cardbi.connector.models import ExtractionStatus
from cardbi.connector.smartbi.ledger import UnitIdentity, _ExtractionLedgerRepository
from cardbi.connector.smartbi.operator import (
    ProcessAbsenceEvidence,
    ResolutionReason,
    SourceEffectResolutionOperator,
)
from cardbi.p0.coordinator import P0ActionKind, P0CoordinatorConflictError
from cardbi.p0.repository import (
    P0CampaignIntegrityError,
    P0CampaignStoppedError,
    P0EvidenceState,
)
from .conftest import EffectCounts, P0RecoveryHarness


pytestmark = pytest.mark.integration


class CrashCut(BaseException):
    """Simulate process exit without allowing ordinary exception recovery."""


def _execute(harness: P0RecoveryHarness, extractor: Any = None):
    return harness.coordinator(extractor).execute_next(
        harness.manifest.campaign_id, harness.manifest.manifest_sha256
    )


def _refuse_resume(harness: P0RecoveryHarness, expected: EffectCounts) -> None:
    """Allow documented fail-closed exceptions; never accept a second effect."""
    try:
        outcome = _execute(harness)
    except P0CampaignIntegrityError, P0CampaignStoppedError, P0CoordinatorConflictError:
        pass
    else:
        assert outcome.kind in {P0ActionKind.STOPPED, P0ActionKind.UNRESOLVED}
    assert harness.counts() == expected
    # Intent issuance consumes the authoritative attempt even when a crash left
    # the campaign's attachment/cache empty. Elapsed time cannot restore it.
    with pytest.raises(P0CampaignStoppedError):
        harness.intent()
    evidence = harness.repository.inspect(harness.manifest.campaign_id)
    assert evidence is not None
    assert evidence.units[0].formal_launch_consumed
    assert all(not unit.formal_launch_consumed for unit in evidence.units[1:])
    assert harness.counts() == expected


def test_deterministic_first_unit_is_aub_and_only_one_unit_is_dispatched(p0_harness):
    """Wrong institution ordering, source controls or an automatic loop breaks this."""
    p0_harness.approve()
    coordinator = p0_harness.coordinator()
    action = coordinator.next_action(p0_harness.manifest.campaign_id)
    assert (action.kind, action.ordinal) == (P0ActionKind.EXECUTE_SOURCE, 1)
    assert p0_harness.counts() == EffectCounts(0, 0, 0)

    outcome = _execute(p0_harness)

    assert (outcome.kind, outcome.ordinal, outcome.extraction_status) == (
        P0ActionKind.INGEST_RAW,
        1,
        ExtractionStatus.PACKAGED,
    )
    assert p0_harness.counts() == EffectCounts(1, 1, 1)
    with p0_harness.engine.connect() as connection:
        row = connection.exec_driver_sql(
            "SELECT u.source_resource_id,u.institution_id,u.business_date,a.source_run_id,"
            "a.source_attempt,a.retry_ordinal,a.attempt_kind "
            "FROM smartbi_extraction_attempt a JOIN smartbi_extraction_unit u "
            "ON u.unit_id=a.unit_id"
        ).one()
        intent = connection.exec_driver_sql(
            "SELECT ordinal,source_start_date,source_end_date,source_limit FROM p0_execution_intent"
        ).one()
    assert tuple(row[:2]) == ("Iff80808101836a1f6a1fe2e5018383a6702c4dc0", "100570000001")
    assert row.business_date.isoformat() == "2026-08-01"
    assert tuple(row[3:]) == (outcome.intent_token, 1, 1, "source")
    assert tuple(intent) == (1, row.business_date, row.business_date, None)
    evidence = p0_harness.repository.inspect(p0_harness.manifest.campaign_id)
    assert evidence.units[0].state is P0EvidenceState.RAW_COMPLETE
    assert all(not unit.formal_launch_consumed for unit in evidence.units[1:])


def test_committed_intent_without_child_reuses_the_original_intent(p0_harness, monkeypatch):
    """A restart after intent commit must not expire or replace the token."""
    p0_harness.approve()
    create_intent = p0_harness.repository.create_intent
    original = []

    def commit_then_crash(*args, **kwargs):
        original.append(create_intent(*args, **kwargs))
        raise CrashCut()

    with monkeypatch.context() as patch:
        patch.setattr(p0_harness.repository, "create_intent", commit_then_crash)
        with pytest.raises(CrashCut):
            _execute(p0_harness)
    assert len(original) == 1
    assert p0_harness.counts() == EffectCounts(0, 0, 0)
    p0_harness._clock.advance(60)

    recovered = _execute(p0_harness)

    assert recovered.intent_token == original[0].intent_token
    assert recovered.ordinal == 1
    assert recovered.kind is P0ActionKind.INGEST_RAW
    assert p0_harness.counts() == EffectCounts(1, 1, 1)
    with p0_harness.engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one() == 1
        )


@pytest.mark.parametrize("boundary", ["before_commit", "after_commit"])
def test_intent_commit_uncertainty_does_not_repeat_source(p0_harness, monkeypatch, boundary):
    """DB retries recover exactly the intent tuple, outside the source call."""
    p0_harness.approve()
    engine = p0_harness.engine
    original_commit = engine.dialect.do_commit
    target = []
    observations = []

    def arm(connection, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("CALL create_p0_execution_intent") and not observations:
            target[:] = [connection.connection.driver_connection.thread_id()]

    def uncertain_commit(connection):
        if not target or connection.thread_id() != target[0] or observations:
            return original_commit(connection)
        if boundary == "before_commit":
            connection.rollback()
        else:
            original_commit(connection)
        with engine.connect() as inspector:
            observations.append(
                (
                    inspector.exec_driver_sql(
                        "SELECT COUNT(*) FROM p0_execution_intent"
                    ).scalar_one(),
                    p0_harness.counts(),
                )
            )
        raise OperationalError(2013, "synthetic intent commit acknowledgement loss")

    event.listen(engine, "after_cursor_execute", arm)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(engine.dialect, "do_commit", uncertain_commit)
            outcome = _execute(p0_harness)
    finally:
        event.remove(engine, "after_cursor_execute", arm)
    assert observations == [(0 if boundary == "before_commit" else 1, EffectCounts(0, 0, 0))]
    assert outcome.kind is P0ActionKind.INGEST_RAW
    assert p0_harness.counts() == EffectCounts(1, 1, 1)
    assert p0_harness.repository.inspect_intent(outcome.intent_token).ordinal == 1


def test_committed_attempt_before_child_permanently_consumes_allowance(p0_harness):
    """No launch ID/child does not erase the already committed source attempt."""
    p0_harness.approve()

    class AttemptCommitCrash(_ExtractionLedgerRepository):
        def start_attempt(self, lease, run_id, now):
            super().start_attempt(lease, run_id, now)
            raise CrashCut()

    ledger = p0_harness.ledger(
        lambda: AttemptCommitCrash(
            p0_harness.engine, initial_checkpoint_date=p0_harness.manifest.units[0].start_date
        )
    )
    with pytest.raises(CrashCut):
        _execute(p0_harness, p0_harness.extractor(ledger=ledger))
    assert p0_harness.counts() == EffectCounts(1, 0, 0)
    with p0_harness.engine.connect() as connection:
        assert connection.exec_driver_sql(
            "SELECT source_effect_state,source_launch_id,status FROM smartbi_extraction_attempt"
        ).one() == ("none", None, "running")
    p0_harness._clock.advance(60)
    _refuse_resume(p0_harness, EffectCounts(1, 0, 0))


@pytest.mark.parametrize("boundary", ["child_created", "launch_commit_unknown"])
def test_unknown_launch_never_resumes_child_or_restores_allowance(
    p0_harness, monkeypatch, boundary
):
    """A child exists before launch evidence; lost ACK still aborts its resume."""
    p0_harness.approve()
    engine = p0_harness.engine
    source_thread = get_ident()
    launch_session = []
    injected = []
    original_commit = engine.dialect.do_commit
    extractor = p0_harness.extractor()
    runner_factory = extractor._runner_factory

    def observe(connection, _cursor, statement, _params, _context, _many):
        if get_ident() != source_thread:
            return
        if statement.startswith("SELECT status,lease_owner,lease_expires_at_utc,fencing_token"):
            launch_session[:] = [connection.connection.driver_connection.thread_id()]

    def runner(home):
        real_runner = runner_factory(home)
        real_launch = real_runner._launcher

        def launch(*args, **kwargs):
            child = real_launch(*args, **kwargs)
            if boundary == "child_created":
                assert launch_session
                with engine.connect() as killer:
                    assert killer.exec_driver_sql("SELECT DATABASE(),CURRENT_USER()").one() == (
                        "cardbi_test",
                        "cardbi_test@%",
                    )
                    killer.exec_driver_sql(f"KILL CONNECTION {int(launch_session[0])}")
                injected.append(True)
            return child

        real_runner._launcher = launch
        return real_runner

    def uncertain_commit(connection):
        original_commit(connection)
        if (
            boundary == "launch_commit_unknown"
            and p0_harness.children
            and launch_session
            and connection.thread_id() == launch_session[0]
            and not injected
        ):
            injected.append(True)
            raise OperationalError(2013, "synthetic launch commit acknowledgement loss")

    event.listen(engine, "after_cursor_execute", observe)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(extractor, "_runner_factory", runner)
            patch.setattr(engine.dialect, "do_commit", uncertain_commit)
            # Existing reconciliation refuses an unresolved attachment. That
            # safe exception is acceptable here; the independent oracles below
            # verify it never retries the effect or reopens the formal allowance.
            try:
                _execute(p0_harness, extractor)
            except P0CampaignIntegrityError:
                pass
    finally:
        event.remove(engine, "after_cursor_execute", observe)
    assert injected == [True]
    assert p0_harness.counts() == EffectCounts(1, 1, 0)
    with engine.connect() as connection:
        row = connection.exec_driver_sql(
            "SELECT unit_id,attempt_id,source_effect_generation,source_effect_state,source_launch_id "
            "FROM smartbi_extraction_attempt"
        ).one()
    assert row.source_effect_state == "unknown"
    assert (row.source_launch_id is not None) == (boundary == "launch_commit_unknown")
    p0_harness._clock.advance(60)
    _refuse_resume(p0_harness, EffectCounts(1, 1, 0))

    unit = p0_harness.manifest.units[0].batch_identity
    with engine.connect() as connection:
        observed = (
            connection.exec_driver_sql("SELECT UTC_TIMESTAMP(6)").scalar_one().replace(tzinfo=UTC)
        )
    SourceEffectResolutionOperator(engine).record(
        ProcessAbsenceEvidence(
            UnitIdentity(unit.source_resource_id, unit.institution_id, unit.business_date),
            row.unit_id,
            row.attempt_id,
            row.source_effect_generation,
            "p0.test.operator",
            "urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614174091",
            "9" * 64,
            observed,
            ResolutionReason.PROCESS_ABSENCE_VERIFIED,
        ),
        observed,
    )
    _refuse_resume(p0_harness, EffectCounts(1, 1, 0))


def test_retryable_failure_has_one_child_and_cannot_rerun(p0_harness):
    """The normal Round 2 retry branch must remain disabled for P0 failures."""
    p0_harness.approve()
    outcome = _execute(p0_harness, p0_harness.extractor("nonzero_after_write"))
    assert outcome.kind is P0ActionKind.STOPPED
    assert outcome.extraction_status is ExtractionStatus.FAILED
    assert outcome.safe_error_code == "SMARTBI_SOURCE_UNAVAILABLE"
    assert p0_harness.counts() == EffectCounts(1, 1, 1)
    with p0_harness.engine.connect() as connection:
        assert connection.exec_driver_sql(
            "SELECT status,source_effect_state,safe_error_code FROM smartbi_extraction_attempt"
        ).one() == ("failed", "stopped", "SMARTBI_SOURCE_UNAVAILABLE")
    p0_harness._clock.advance(60)
    _refuse_resume(p0_harness, EffectCounts(1, 1, 1))


@pytest.mark.parametrize("cut", ["confirmed_package", "input_committed"])
def test_post_source_crash_reconciles_raw_and_input_without_another_source_call(
    p0_harness, monkeypatch, cut
):
    """Unattached confirmed RAW/input are adopted from exact durable lineage."""
    p0_harness.approve()
    extractor = p0_harness.extractor()
    extract = extractor.extract
    package = []
    input_ids = []

    def publish_then_crash(request):
        result = extract(request)
        assert result.status is ExtractionStatus.PACKAGED
        package.append(result.package_directory)
        if cut == "input_committed":
            input_ids.append(p0_harness.commit_package(result.package_directory))
        raise CrashCut()

    with monkeypatch.context() as patch:
        patch.setattr(extractor, "extract", publish_then_crash)
        with pytest.raises(CrashCut):
            _execute(p0_harness, extractor)
    assert p0_harness.counts() == EffectCounts(1, 1, 1)
    with p0_harness.engine.connect() as connection:
        assert connection.exec_driver_sql(
            "SELECT smartbi_attempt_id,smartbi_package_id,input_version_id "
            "FROM p0_campaign_unit WHERE ordinal=1"
        ).one() == (None, None, None)
        durable = connection.exec_driver_sql(
            "SELECT unit_id,attempt_id,package_id,relative_identity,cli_row_count,cli_total_rows,"
            "parsed_row_count,manifest_raw_row_count FROM smartbi_package"
        ).one()
    assert len(package) == 1 and durable.relative_identity == package[0]
    assert tuple(durable[4:]) == (1, 1, 1, 1)

    coordinator = p0_harness.coordinator()
    action = coordinator.next_action(p0_harness.manifest.campaign_id)
    evidence = p0_harness.repository.inspect(p0_harness.manifest.campaign_id)
    adopted = evidence.units[0]
    assert (adopted.smartbi_unit_id, adopted.smartbi_attempt_id, adopted.smartbi_package_id) == (
        durable.unit_id,
        durable.attempt_id,
        durable.package_id,
    )
    if cut == "confirmed_package":
        assert (action.kind, action.ordinal) == (P0ActionKind.INGEST_RAW, 1)
        assert adopted.state is P0EvidenceState.RAW_COMPLETE
        assert adopted.input_version_id is None
        with pytest.raises(P0CoordinatorConflictError):
            _execute(p0_harness)
    else:
        assert (action.kind, action.ordinal) == (P0ActionKind.EXECUTE_SOURCE, 2)
        assert adopted.state is P0EvidenceState.INPUT_COMMITTED
        assert adopted.input_version_id == input_ids[0]
    assert p0_harness.counts() == EffectCounts(1, 1, 1)
    with p0_harness.engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one() == 1
        )
    assert all(not unit.formal_launch_consumed for unit in evidence.units[1:])


def test_manifest_mismatch_creates_zero_intents_attempts_and_children(p0_harness):
    """A caller digest cannot change the frozen campaign after approval."""
    p0_harness.approve()
    with pytest.raises(P0CoordinatorConflictError, match="manifest"):
        p0_harness.coordinator().execute_next(p0_harness.manifest.campaign_id, "0" * 64)
    assert p0_harness.counts() == EffectCounts(0, 0, 0)
    with p0_harness.engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one() == 0
        )


def test_concurrent_workers_have_at_most_one_attempt_child_and_invocation(p0_harness, monkeypatch):
    """Both workers select unit 1 before the real intent/start gates serialize."""
    p0_harness.approve()
    barrier = Barrier(2)
    create_intent = p0_harness.repository.create_intent
    entered = []

    def synchronized_intent(*args, **kwargs):
        entered.append(True)
        barrier.wait(timeout=10)
        return create_intent(*args, **kwargs)

    def worker():
        extractor = p0_harness.extractor("nonzero_after_write")
        try:
            return _execute(p0_harness, extractor)
        except (
            P0CampaignIntegrityError,
            P0CampaignStoppedError,
            P0CoordinatorConflictError,
        ) as error:
            return error

    with monkeypatch.context() as patch:
        patch.setattr(p0_harness.repository, "create_intent", synchronized_intent)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker) for _ in range(2)]
            outcomes = [future.result(timeout=30) for future in futures]
    assert len(entered) == 2
    assert len(outcomes) == 2
    counts = p0_harness.counts()
    assert counts.durable_attempts == 1
    assert counts.contained_children <= 1
    assert counts.fake_cli_invocations <= counts.contained_children
    with p0_harness.engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one() == 1
        )
        assert (
            connection.exec_driver_sql(
                "SELECT COUNT(*) FROM smartbi_extraction_attempt a JOIN smartbi_extraction_unit u "
                "ON u.unit_id=a.unit_id WHERE u.institution_id='100570000001' "
                "AND u.business_date='2026-08-01' AND a.source_attempt=1 AND a.retry_ordinal=1"
            ).scalar_one()
            == 1
        )


def test_input_commit_during_completion_returns_original_unit_without_loop(
    p0_harness: P0RecoveryHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrently committed input must not turn the same call into unit 2."""
    p0_harness.approve()
    extractor = p0_harness.extractor()
    extract = extractor.extract
    committed = []

    def complete_input(request):
        result = extract(request)
        assert result.package_directory is not None
        committed.append(p0_harness.commit_package(result.package_directory))
        return result

    monkeypatch.setattr(extractor, "extract", complete_input)
    coordinator = p0_harness.coordinator(extractor)
    try:
        outcome = coordinator.execute_next(
            p0_harness.manifest.campaign_id, p0_harness.manifest.manifest_sha256
        )
        assert outcome.kind is P0ActionKind.COMPLETE
        assert outcome.ordinal == 1
        assert outcome.extraction_status is ExtractionStatus.PACKAGED
        assert outcome.formal_launch_consumed
    finally:
        assert p0_harness.counts() == EffectCounts(1, 1, 1)
        evidence = p0_harness.repository.register(p0_harness.manifest)
        assert len(committed) == 1
        assert evidence.units[0].state is P0EvidenceState.INPUT_COMMITTED
        assert evidence.units[0].input_version_id == committed[0]
        assert all(not unit.formal_launch_consumed for unit in evidence.units[1:])
