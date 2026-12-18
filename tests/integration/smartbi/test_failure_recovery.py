from __future__ import annotations

from dataclasses import replace
import subprocess
import threading
import time

import pytest

from cardbi.connector import ExtractionStatus
import cardbi.connector.smartbi.runner as runner_module
from cardbi.connector.smartbi.ledger import (
    _ExtractionLedgerRepository,
    ExtractionLedgerService,
    UnitIdentity,
)
from cardbi.connector.smartbi.operator import (
    ProcessAbsenceEvidence,
    ResolutionReason,
    SourceEffectResolutionOperator,
)
from cardbi.connector.smartbi.runner import SmartBiProcessRunner
from cardbi.connector.smartbi.profile import ExistingCliProfileBinding

from .harness import BUSINESS_DATE, AdapterHarness


@pytest.mark.parametrize("drift", ["executable", "capability", "profile"])
def test_managed_binding_drift_cannot_launch(adapter_harness, drift):
    if drift == "executable":
        adapter_harness._settings = replace(
            adapter_harness._settings,
            executable_sha256="0" * 64,
        )
    elif drift == "capability":
        adapter_harness.capability_path.write_bytes(b"{}")
    else:
        adapter_harness.profile_config.unlink()
    result = adapter_harness.extract("valid", run_id=f"drift-{drift}")
    assert result.result.safe_error_code == "SMARTBI_MANAGED_BINDING_INVALID"
    assert result.invocations == 0
    assert result.package_directories == ()


def test_cancelled_before_launch_has_no_source_effect(adapter_harness):
    execution = adapter_harness.extract(
        "valid",
        run_id="cancel-before-launch",
        cancellation_requested=lambda: True,
    )
    assert execution.result.safe_error_code == "SMARTBI_CANCELLED"
    assert execution.invocations == 0
    assert execution.package_directories == ()


def test_cancelled_running_unit_stops_without_another_source_launch(adapter_harness):
    execution = adapter_harness.extract(
        "delayed_timeout",
        run_id="cancel-running",
        cancellation_requested=lambda: adapter_harness._invocations() >= 1,
    )
    assert execution.result.safe_error_code == "SMARTBI_CANCELLED"
    assert execution.invocations == 1
    assert execution.package_directories == ()
    adapter_harness.assert_invocation_audit(1, "delayed_timeout")
    adapter_harness.assert_no_late_package_mutation()


@pytest.mark.parametrize(
    ("scenario", "expected_code", "expected_invocations"),
    (
        ("delayed_timeout", "SMARTBI_TIMEOUT", 1),
        ("child_process", "SMARTBI_TIMEOUT", 1),
        ("nonzero_after_write", "SMARTBI_SOURCE_UNAVAILABLE", 1),
        ("malformed_csv", "INVALID_CSV", 1),
        ("truncated_csv", "INVALID_CSV", 1),
        ("row_count_mismatch", "SMARTBI_ROW_COUNT_MISMATCH", 1),
        ("malformed_result_json", "SMARTBI_MALFORMED_RESULT", 1),
        ("expired_tool", "SMARTBI_TOOL_HEALTH_INVALID", 1),
        ("authentication_failure", "SMARTBI_AUTHENTICATION_FAILED", 1),
        ("schema_drift", "SCHEMA_MISMATCH", 1),
        ("contaminated_diagnostics", "SMARTBI_UNCLASSIFIED_FAILURE", 1),
    ),
)
def test_failures_are_closed_durable_and_clean(
    adapter_harness: AdapterHarness,
    scenario: str,
    expected_code: str,
    expected_invocations: int,
) -> None:
    execution = adapter_harness.extract(scenario, run_id=f"failure-{scenario}")
    assert execution.result.status is ExtractionStatus.FAILED
    assert execution.result.safe_error_code == expected_code
    assert execution.invocations == expected_invocations
    assert execution.package_directories == ()
    assert execution.profile_directories == ()
    adapter_harness.assert_safe(execution)
    adapter_harness.assert_safe_events(execution)
    adapter_harness.assert_durable_attempt(execution)
    adapter_harness.assert_invocation_audit(expected_invocations, scenario)
    snapshot = adapter_harness.ledger_snapshot(execution)
    assert snapshot["unit"]["status"] == "running"
    assert len(snapshot["attempts"]) == expected_invocations
    assert all(row["status"] == "failed" for row in snapshot["attempts"])
    assert [row["safe_error_code"] for row in snapshot["attempts"]] == [
        expected_code
    ] * expected_invocations
    assert [row["source_attempt"] for row in snapshot["attempts"]] == [1] * expected_invocations
    assert [row["retry_ordinal"] for row in snapshot["attempts"]] == list(
        range(1, expected_invocations + 1)
    )
    assert [row["attempt_kind"] for row in snapshot["attempts"]] == [
        "source"
    ] * expected_invocations
    assert all(row["package_candidate_identity"] is None for row in snapshot["attempts"])
    assert snapshot["packages"] == ()
    assert snapshot["checkpoint"] is None
    assert snapshot["claimable_orphans"] == 0
    assert snapshot["recovery_work"] == 0
    if scenario == "child_process":
        adapter_harness.assert_children_cleaned()
        adapter_harness.assert_no_late_package_mutation()


def test_atomic_rename_before_confirmation_recovers_without_second_invocation(
    adapter_harness: AdapterHarness,
) -> None:
    first = adapter_harness.extract(
        "valid", run_id="recover-after-rename", fail_first_post_publish_verification=True
    )
    assert first.result.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
    assert first.invocations == 1
    first_snapshot = adapter_harness.ledger_snapshot(first)
    assert first_snapshot["unit"]["status"] == "extracted"
    assert first_snapshot["checkpoint"] is None
    assert first_snapshot["packages"] == ()
    assert first_snapshot["recovery_work"] == 1
    second = adapter_harness.extract("valid", run_id="recover-after-rename")
    assert second.result.status is ExtractionStatus.EXTRACTED
    assert second.result.recovery_action == "package_confirmed"
    assert second.invocations == 1
    adapter_harness.assert_durable_confirmation(second)
    adapter_harness.assert_safe_events(first)
    adapter_harness.assert_safe_events(second)
    adapter_harness.assert_invocation_audit(1, "valid")
    snapshot = adapter_harness.ledger_snapshot(second)
    assert snapshot["unit"]["status"] == "packaged"
    assert [row["status"] for row in snapshot["attempts"]] == ["extracted"]
    assert [row["orphan_state"] for row in snapshot["attempts"]] == ["reclaimed"]
    assert len(snapshot["packages"]) == 1
    assert snapshot["packages"][0]["confirmed_at_utc"] is not None
    assert snapshot["checkpoint"]["confirmed_business_date"] == BUSINESS_DATE
    assert snapshot["claimable_orphans"] == 0
    assert snapshot["recovery_work"] == 0
    checkpoint_updated_at = snapshot["checkpoint"]["updated_at_utc"]
    third = adapter_harness.extract("valid", run_id="recover-after-rename")
    assert third.result.status is ExtractionStatus.EXTRACTED
    assert third.result.recovery_action == "already_confirmed"
    assert third.invocations == 1
    final_snapshot = adapter_harness.ledger_snapshot(third)
    assert final_snapshot["checkpoint"]["updated_at_utc"] == checkpoint_updated_at
    assert final_snapshot["recovery_work"] == 0


def test_structural_lease_budget_and_heartbeat_prevent_second_worker_source_call(
    adapter_harness: AdapterHarness,
) -> None:
    adapter_harness._settings = replace(  # type: ignore[attr-defined]
        adapter_harness._settings,
        timeout_seconds=4,
        lease_seconds=20,
    )
    first: list[object] = []
    worker_errors: list[BaseException] = []

    def run_first() -> None:
        try:
            first.append(adapter_harness.extract("slow_valid", run_id="heartbeat-worker-a"))
        except BaseException as exc:
            worker_errors.append(exc)

    worker = threading.Thread(
        target=run_first,
        name="heartbeat-worker-a",
    )
    worker.start()
    try:
        deadline = time.monotonic() + 15
        while adapter_harness._invocations() < 1 and time.monotonic() < deadline:  # type: ignore[attr-defined]
            if worker_errors or (not worker.is_alive() and first):
                break
            time.sleep(0.02)
        assert adapter_harness._invocations() == 1, (  # type: ignore[attr-defined]
            f"first worker ended={not worker.is_alive()} results={first!r} errors={worker_errors!r}"
        )
        time.sleep(0.2)
        second = adapter_harness.extract("valid", run_id="heartbeat-worker-b")
    finally:
        worker.join(timeout=15)
    assert not worker.is_alive(), "first worker did not terminate during cleanup"
    assert worker_errors == []
    assert len(first) == 1
    assert second.result.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
    assert second.invocations == 1
    assert adapter_harness._invocations() == 1  # type: ignore[attr-defined]


def _heartbeat_failure_ledger(adapter_harness: AdapterHarness) -> ExtractionLedgerService:
    class HeartbeatFailureRepository(_ExtractionLedgerRepository):
        def renew_unit(self, lease, duration, now):  # type: ignore[no-untyped-def]
            if adapter_harness._invocations() >= 1:  # type: ignore[attr-defined]
                raise RuntimeError("p" + "assword=DO-NOT-LEAK C:\\private")
            return super().renew_unit(lease, duration, now)

    return ExtractionLedgerService(
        lambda: HeartbeatFailureRepository(
            adapter_harness.engine, initial_checkpoint_date=BUSINESS_DATE
        ),
        max_attempts=2,
        backoff_seconds=0,
        sleeper=lambda _seconds: None,
    )


def _production_runner(
    adapter_harness: AdapterHarness,
    extractor: object,
    cli_home: ExistingCliProfileBinding,
    **overrides: object,
) -> SmartBiProcessRunner:
    options = {
        "launcher": adapter_harness._launch_fake,  # type: ignore[attr-defined]
        "grace_seconds": 0.2,
        "force_seconds": 0.2,
        "reap_seconds": 0.2,
        "drain_seconds": 0.2,
        "operation_seconds": 0.2,
        "cancellation_requested": lambda: extractor._effect_cancelled(),  # type: ignore[attr-defined]
        "force_termination_requested": lambda: extractor._force_effect_termination(),  # type: ignore[attr-defined]
    }
    options.update(overrides)
    return SmartBiProcessRunner(
        profile_binding=cli_home,
        executable=adapter_harness.fake_cli,
        executable_sha256=adapter_harness._settings.executable_sha256,
        **options,
    )  # type: ignore[arg-type]


def test_real_runner_force_kill_stops_effect_before_expired_lease_reacquisition(
    adapter_harness: AdapterHarness,
) -> None:
    adapter_harness._settings = replace(  # type: ignore[attr-defined]
        adapter_harness._settings,
        timeout_seconds=10,
        lease_seconds=26,  # type: ignore[attr-defined]
    )
    first = adapter_harness.extract(
        "child_process",
        run_id="effect-force-kill",
        ledger=_heartbeat_failure_ledger(adapter_harness),
        runner_builder=lambda extractor, home: _production_runner(adapter_harness, extractor, home),
    )

    assert first.result.safe_error_code == "SMARTBI_LEASE_LOST"
    assert first.invocations == 1
    with adapter_harness.engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT source_effect_state FROM smartbi_extraction_attempt ORDER BY attempt_id DESC LIMIT 1"
            ).scalar_one()
            == "stopped"
        )

    adapter_harness._clock.advance(27)  # type: ignore[attr-defined]
    second = adapter_harness.extract("valid", run_id="effect-safe-reacquire")
    assert second.result.status is ExtractionStatus.PACKAGED
    assert second.invocations == 2


def test_unconfirmed_force_kill_blocks_real_reacquisition_until_operator_resolution(
    monkeypatch: pytest.MonkeyPatch, adapter_harness: AdapterHarness
) -> None:
    adapter_harness._settings = replace(  # type: ignore[attr-defined]
        adapter_harness._settings,
        timeout_seconds=10,
        lease_seconds=26,  # type: ignore[attr-defined]
    )
    launched_pids: list[int] = []
    retained_owners: list[object] = []
    monkeypatch.setattr(runner_module, "_native_force_terminate", lambda _process: False)

    def build_runner(extractor: object, home: ExistingCliProfileBinding) -> SmartBiProcessRunner:
        def launch(argv: tuple[str, ...], **kwargs: object) -> object:
            process = adapter_harness._launch_fake(argv, **kwargs)  # type: ignore[attr-defined]
            launched_pids.append(process.pid)
            return process

        def owner_factory(process: object) -> object:
            owner = runner_module._default_process_owner(process)  # type: ignore[arg-type]
            retained_owners.append(owner)

            class RetainedOwner:
                def resume(self) -> bool:
                    return owner.resume()

                def close(self) -> bool:
                    return False

            return RetainedOwner()

        return _production_runner(
            adapter_harness,
            extractor,
            home,
            launcher=launch,
            terminate_tree=lambda *_args: None,
            process_owner_factory=owner_factory,
        )

    first = adapter_harness.extract(
        "child_process",
        run_id="effect-force-unknown",
        ledger=_heartbeat_failure_ledger(adapter_harness),
        runner_builder=build_runner,
    )
    try:
        with adapter_harness.engine.connect() as connection:
            diagnostic_state = connection.exec_driver_sql(
                "SELECT source_effect_state,status,safe_error_code FROM smartbi_extraction_attempt "
                "ORDER BY attempt_id DESC LIMIT 1"
            ).one()
        assert first.result.safe_error_code == "SMARTBI_RECOVERY_REQUIRED", diagnostic_state
        assert first.invocations == 1
        adapter_harness._clock.advance(27)  # type: ignore[attr-defined]
        blocked = adapter_harness.extract("valid", run_id="effect-blocked-reacquire")
        assert blocked.result.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
        assert blocked.invocations == 1
        with adapter_harness.engine.connect() as connection:
            attempt_id, unit_id, state = connection.exec_driver_sql(
                "SELECT attempt_id,unit_id,source_effect_state FROM smartbi_extraction_attempt "
                "ORDER BY attempt_id DESC LIMIT 1"
            ).one()
        assert state == "unknown"
        assert "DO-NOT-LEAK" not in repr(first.result)
    finally:
        for pid in launched_pids:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                check=False,
                timeout=5,
            )
        for owner in retained_owners:
            owner.close()  # type: ignore[attr-defined]

    batch = adapter_harness._request("effect-resolution").batch_identity  # type: ignore[attr-defined]
    SourceEffectResolutionOperator(adapter_harness.engine).record(
        ProcessAbsenceEvidence(
            identity=UnitIdentity(
                batch.source_resource_id, batch.institution_id, batch.business_date
            ),
            unit_id=int(unit_id),
            attempt_id=int(attempt_id),
            source_effect_generation=1,
            operator_identity="ops.test@example.internal",
            evidence_reference=("urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614174000"),
            evidence_sha256="b" * 64,
            observed_at_utc=adapter_harness._clock(),  # type: ignore[attr-defined]
            reason=ResolutionReason.PROCESS_ABSENCE_VERIFIED,
        ),
        adapter_harness._clock(),  # type: ignore[attr-defined]
    )
    resolved = adapter_harness.extract("valid", run_id="effect-resolved-reacquire")
    assert resolved.result.status is ExtractionStatus.PACKAGED
    assert resolved.invocations == 2
