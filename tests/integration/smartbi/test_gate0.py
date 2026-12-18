"""Gate 0: actual MySQL transactions and real offline CLI invocations."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event
from datetime import timedelta

import pytest

from cardbi.connector.smartbi.ledger import _ExtractionLedgerRepository, UnitIdentity
from cardbi.connector.smartbi.operator import (
    ProcessAbsenceEvidence,
    ResolutionReason,
    SourceEffectResolutionOperator,
)
from cardbi.persistence.errors import SafePersistenceError


def test_post_activation_prelaunch_audit_cannot_authorize_second_invocation(
    adapter_harness, monkeypatch
):
    original = _ExtractionLedgerRepository.mark_source_effect_active
    committed, resume = Event(), Event()
    pending = []

    def activate(repository, lease, attempt, now):
        generation = original(repository, lease, attempt, now)
        pending.append((lease, attempt))
        committed.set()
        assert resume.wait(20)
        return generation

    monkeypatch.setattr(_ExtractionLedgerRepository, "mark_source_effect_active", activate)

    def uncertain_runner(_extractor, home):
        delegate = adapter_harness._runner(home)

        class Runner:
            def run(self, command, timeout, **kwargs):
                delegate.run(command, timeout, **kwargs)
                raise RuntimeError("synthetic unconfirmed process termination")

        return Runner()

    rejected = False
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            adapter_harness.extract,
            "authentication_failure",
            run_id="gate0-first",
            runner_builder=uncertain_runner,
        )
        try:
            assert committed.wait(15)
            assert adapter_harness._invocations() == 0
            lease, attempt = pending[0]
            evidence = ProcessAbsenceEvidence(
                identity=lease.identity,
                unit_id=lease.unit_id,
                attempt_id=attempt,
                source_effect_generation=1,
                operator_identity="gate0.operator",
                evidence_reference=(
                    "urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614" + "174099"
                ),
                evidence_sha256="a" * 64,
                observed_at_utc=adapter_harness._clock(),
                reason=ResolutionReason.PROCESS_ABSENCE_VERIFIED,
            )
            try:
                SourceEffectResolutionOperator(adapter_harness.engine).record(
                    evidence, adapter_harness._clock()
                )
            except SafePersistenceError:
                rejected = True
        finally:
            resume.set()
        first = future.result(20)
    assert first.invocations == 1
    assert first.result.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
    adapter_harness._clock.advance(60)
    second = adapter_harness.extract("authentication_failure", run_id="gate0-second")
    assert second.invocations == 1, "pre-launch evidence must never authorize a second query"
    assert rejected
    assert second.result.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"


def test_expired_activation_cannot_launch_after_unknown_adjudication(adapter_harness):
    def runner_builder(_extractor, home):
        runner = adapter_harness._runner(home)

        def expire(stage):
            if stage != "launcher_boundary":
                return
            adapter_harness._clock.advance(60)
            request = adapter_harness._request("gate0-expired")
            batch = request.batch_identity
            identity = UnitIdentity(
                batch.source_resource_id, batch.institution_id, batch.business_date
            )
            repository = _ExtractionLedgerRepository(
                adapter_harness.engine, initial_checkpoint_date=batch.business_date
            )
            assert (
                repository.acquire_unit(
                    identity, "recovery-worker", timedelta(seconds=30), adapter_harness._clock()
                )
                is None
            )
            with adapter_harness.engine.connect() as connection:
                row = connection.exec_driver_sql(
                    "SELECT unit_id,attempt_id,source_effect_generation FROM smartbi_extraction_attempt"
                ).one()
            evidence = ProcessAbsenceEvidence(
                identity=identity,
                unit_id=row.unit_id,
                attempt_id=row.attempt_id,
                source_effect_generation=row.source_effect_generation,
                operator_identity="gate0.operator",
                evidence_reference="urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614174098",
                evidence_sha256="b" * 64,
                observed_at_utc=adapter_harness._clock(),
                reason=ResolutionReason.PROCESS_ABSENCE_VERIFIED,
            )
            SourceEffectResolutionOperator(adapter_harness.engine).record(
                evidence, adapter_harness._clock()
            )

        runner._race_hook = expire
        return runner

    first = adapter_harness.extract(
        "authentication_failure", run_id="gate0-expired", runner_builder=runner_builder
    )
    assert first.invocations == 0
    assert first.result.safe_error_code in {"SMARTBI_RECOVERY_REQUIRED", "SMARTBI_LEASE_LOST"}
    second = adapter_harness.extract("authentication_failure", run_id="gate0-new-worker")
    assert second.invocations == 1


def test_recovery_serializes_with_real_fake_process_creation(adapter_harness):
    entered, resume = Event(), Event()

    def runner_builder(_extractor, home):
        runner = adapter_harness._runner(home)
        original = runner._launcher

        def paused_launcher(*args, **kwargs):
            entered.set()
            assert resume.wait(15)
            return original(*args, **kwargs)

        runner._launcher = paused_launcher
        return runner

    batch = adapter_harness._request("gate0-lock").batch_identity
    identity = UnitIdentity(batch.source_resource_id, batch.institution_id, batch.business_date)
    repository = _ExtractionLedgerRepository(
        adapter_harness.engine, initial_checkpoint_date=batch.business_date
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            adapter_harness.extract,
            "authentication_failure",
            run_id="gate0-lock",
            runner_builder=runner_builder,
        )
        try:
            assert entered.wait(10)
            assert adapter_harness._invocations() == 0
            adapter_harness._clock.advance(60)
            recovery = pool.submit(
                repository.acquire_unit,
                identity,
                "recovery-worker",
                timedelta(seconds=30),
                adapter_harness._clock(),
            )
            with pytest.raises(TimeoutError):
                recovery.result(0.2)
        finally:
            resume.set()
        result = first.result(20)
        assert recovery.result(10) is None
    # Creation was delayed beyond lease expiry. The new commit boundary rechecks
    # the lease and aborts the still-contained child before any source execution.
    assert result.invocations == 0
    second = adapter_harness.extract("authentication_failure", run_id="gate0-lock-second")
    assert second.invocations == 0
    assert second.result.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
