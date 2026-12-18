"""Deferred behavioral PowerShell gates; these never execute source commands."""

import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "ops" / "p0"


def _function_body(script: str, name: str) -> str:
    marker = f"function {name}"
    start = script.index(marker)
    next_function = script.find("\nfunction ", start + len(marker))
    return script[start:] if next_function == -1 else script[start:next_function]


@pytest.mark.parametrize(
    "script", ["capture-round3-host-baseline.ps1", "verify-round3-preflight.ps1"]
)
def test_unapproved_node_fails_with_safe_event(script, tmp_path, monkeypatch):
    shell = shutil.which("pwsh")
    if shell is None:
        pytest.skip("PowerShell 7 required")
    monkeypatch.delenv("CARDBI_P0_MANAGED_NODE", raising=False)
    arguments = (
        ["-OutputPath", r"D:\managed\round3-host-baseline.json"]
        if script.startswith("capture")
        else [
            "-BaselinePath",
            r"D:\managed\round3-host-baseline.json",
            "-RequireZeroFormalSource",
            "-OutputPath",
            r"D:\managed\round3-preflight.json",
        ]
    )
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", str(SCRIPTS / script), *arguments],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 20
    assert result.stderr == ""
    event = json.loads(result.stdout)
    assert event == {
        "schema_version": 1,
        "event": "P0_PREFLIGHT",
        "exit_code": 20,
        "safe_error_code": "MANAGED_NODE_REQUIRED",
    }
    assert list(tmp_path.iterdir()) == []


def test_host_baseline_requires_approved_configuration_before_capture(monkeypatch):
    shell = shutil.which("pwsh")
    if shell is None:
        pytest.skip("PowerShell 7 required")
    monkeypatch.setenv("CARDBI_P0_MANAGED_NODE", "approved")
    monkeypatch.delenv("CARDBI_P0_EVIDENCE_ROOT", raising=False)
    result = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(SCRIPTS / "capture-round3-host-baseline.ps1"),
            "-OutputPath",
            r"D:\managed\round3-host-baseline.json",
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 10
    assert "Exception" not in result.stdout + result.stderr
    assert json.loads(result.stdout)["safe_error_code"] == "INVALID_CONFIGURATION"


def test_final_verifier_accepts_task9_interface_before_managed_node_gate(monkeypatch):
    shell = shutil.which("pwsh")
    if shell is None:
        pytest.skip("PowerShell 7 required")
    monkeypatch.delenv("CARDBI_P0_MANAGED_NODE", raising=False)
    result = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(SCRIPTS / "verify-round3-preflight.ps1"),
            "-BaselinePath",
            r"D:\managed\round3-host-baseline.json",
            "-ExpectedCampaignId",
            "round3-p0-capability-validation-v1",
            "-OutputPath",
            r"D:\managed\round3-final-verification.json",
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 20
    assert result.stderr == ""
    assert json.loads(result.stdout)["safe_error_code"] == "MANAGED_NODE_REQUIRED"


def test_scripts_pin_recap_drift_modes_and_isolated_mysql_target():
    capture = (SCRIPTS / "capture-round3-host-baseline.ps1").read_text(encoding="utf-8")
    verify = (SCRIPTS / "verify-round3-preflight.ps1").read_text(encoding="utf-8")
    for required in (
        "scheduler_configuration_sha256",
        "root_acl_evidence_sha256",
        "time_sync_evidence_sha256",
        "host_3306",
        "attestation_sha256",
    ):
        assert required in capture
    for required in (
        "HOST_FACT_DRIFT",
        "task7_zero_effect",
        "task9_exact_units",
        "host_3306_identity_start_restart_unchanged",
        "SOURCE_COUNT_MISMATCH",
        "RAW_LINEAGE_MISMATCH",
        "INPUT_QUALITY_MISMATCH",
    ):
        assert required in verify
    assert "127.0.0.1:3307/cardbi_test" in capture
    assert "127.0.0.1:3307/cardbi_test" in verify
    assert "businessView" not in capture + verify


def test_capture_uses_authoritative_canonical_attestation_and_expiry_gates():
    capture = (SCRIPTS / "capture-round3-host-baseline.ps1").read_text(encoding="utf-8")

    assert "ManagedNodeAttestation.from_json_bytes" in capture
    assert "canonical_body_sha256" in capture
    assert "ATTESTATION_STALE" in capture
    assert "CLI_ARTIFACT_EXPIRED" in capture
    assert "CREDENTIAL_EXPIRED" in capture
    assert "CARDBI_P0_MAX_ATTESTATION_AGE_SECONDS" in capture


def test_capture_binds_complete_scheduler_configuration_without_plaintext_actions():
    capture = (SCRIPTS / "capture-round3-host-baseline.ps1").read_text(encoding="utf-8")
    scheduler = _function_body(capture, "Get-SchedulerFact")

    for required in (
        "Export-ScheduledTask",
        "ConvertTo-CanonicalXml",
        "logon_type",
        "run_level",
        "actions_sha256",
        "triggers_sha256",
        "settings_sha256",
        "enabled",
        "scheduler_configuration_sha256",
    ):
        assert required in scheduler
    assert "Arguments =" not in scheduler
    assert "Execute =" not in scheduler


def test_task7_census_precedes_campaign_readiness_and_is_not_campaign_scoped():
    verify = (SCRIPTS / "verify-round3-preflight.ps1").read_text(encoding="utf-8")
    zero_effect = _function_body(verify, "Verify-ZeroEffect")
    census = _function_body(verify, "Get-FrozenScopeCensus")

    assert "WITH frozen_scope AS" in census
    assert "source_resource_id" in census
    assert "institution_id" in census
    assert "business_date" in census
    assert "unattached_evidence_count" in census
    assert zero_effect.index("Get-FrozenScopeCensus") < zero_effect.index("Invoke-Readiness")
    assert "JOIN p0_campaign_unit" not in census
    for required in (
        "production_schema_exact",
        "production_grants_exact",
        "production_approval_exact",
        "production_attestation_valid",
        "production_tls_ready",
        "readiness",
        "NOT_READY",
    ):
        assert required in zero_effect


def test_task9_requires_authoritative_failed_before_child_or_one_child():
    verify = (SCRIPTS / "verify-round3-preflight.ps1").read_text(encoding="utf-8")
    exact = _function_body(verify, "Verify-ExactUnits")

    for required in (
        "formal_launch_consumed",
        "durable_attempt_count",
        "contained_child_count",
        "derived_state",
        "safe_failure_class",
        "failed_before_child",
        "raw_complete",
        "input_committed",
        "UNKNOWN_OR_CONTRADICTORY_UNIT",
    ):
        assert required in exact


def test_mysql_uses_verify_identity_and_proves_effective_tls():
    verify = (SCRIPTS / "verify-round3-preflight.ps1").read_text(encoding="utf-8")
    mysql = _function_body(verify, "Invoke-MySql")

    assert "--ssl-mode=VERIFY_IDENTITY" in mysql
    assert "--ssl-ca=" in mysql
    assert "CARDBI_P0_MYSQL_TLS_CA_SHA256" in verify
    assert "Ssl_cipher" in verify
    assert "--ssl-mode=DISABLED" not in verify


def test_bounded_runner_enforces_limits_during_streaming_reads():
    capture = (SCRIPTS / "capture-round3-host-baseline.ps1").read_text(encoding="utf-8")
    verify = (SCRIPTS / "verify-round3-preflight.ps1").read_text(encoding="utf-8")

    for script in (capture, verify):
        runner = _function_body(script, "Invoke-BoundedProcess")
        assert "ReadAsync" in runner
        assert "OUTPUT_LIMIT" in runner
        assert "Stop-BoundedProcess" in runner
        assert "AssignProcess" in runner
        assert "TerminateAndConfirm" in script
        assert "ReadToEndAsync" not in runner


def test_task7_binds_test_schema_and_production_readiness_as_distinct_evidence():
    verify = (SCRIPTS / "verify-round3-preflight.ps1").read_text(encoding="utf-8")
    test_schema = _function_body(verify, "Get-TestDatabaseSchemaEvidence")
    readiness = _function_body(verify, "Invoke-Readiness")
    zero_effect = _function_body(verify, "Verify-ZeroEffect")

    assert "SELECT DATABASE()" in test_schema
    assert "alembic_version" in test_schema
    assert "20261013_10" in test_schema
    assert "database_identity = 'cardbi_test'" in test_schema
    assert "schema_head_exact = $true" in test_schema
    assert "database_identity = 'cardbi_dev'" in readiness
    assert "production_schema_exact = $true" in readiness
    assert zero_effect.index("Get-TestDatabaseSchemaEvidence") < zero_effect.index(
        "Get-FrozenScopeCensus"
    )
    assert zero_effect.index("Get-FrozenScopeCensus") < zero_effect.index("Invoke-Readiness")
    assert "test_database_evidence" in zero_effect
    assert "production_readiness_evidence" in zero_effect


def test_task9_accepts_only_ordered_safe_stop_unattempted_suffix():
    verify = (SCRIPTS / "verify-round3-preflight.ps1").read_text(encoding="utf-8")
    execution = _function_body(verify, "Get-ExactUnitExecutionEvidence")
    exact = _function_body(verify, "Verify-ExactUnits")

    assert "THEN 'not_attempted'" in execution
    assert "JOIN smartbi_extraction_unit s" in execution
    assert "a.attempt_id=u.smartbi_attempt_id" in execution
    for required in (
        "formal_launch_consumed -eq 0",
        "durable_attempt_count -eq 0",
        "contained_child_count -eq 0",
        "incomplete_safe_stop",
        "unattempted_units",
        "evidence_integrity",
        "coverage_state",
        "outcome_state",
    ):
        assert required in exact
    assert "$formal -ne 14" not in exact
    assert "$attempts -ne 14" not in exact
    assert "if ($field[4] -ceq 'halted')" in exact
    assert "if ($safeStopSeen)" in exact
    assert "ATTEMPT_AFTER_SAFE_STOP" in exact
    assert "SAFE_STOP_EVIDENCE_MISSING" in exact
    assert "status = $verificationStatus" in verify
    assert "'evidence_verified'" in verify
    assert "evidence_verified_incomplete" not in verify
    assert "EVIDENCE_VERIFIED" in verify


def test_task9_requires_a_separate_bound_continuation_for_each_post_stop_target():
    """Structural contract only: never clear the stop or bypass unit evidence."""
    verify = (SCRIPTS / "verify-round3-preflight.ps1").read_text(encoding="utf-8")
    exact = _function_body(verify, "Verify-ExactUnits")
    guard = re.search(
        r"if\s*\(\$safeStopSeen\)\s*\{\s*"
        r"Assert-ApprovedUnitContinuation\s+\$Campaign\s+\$stoppingOrdinal\s+"
        r"\(\$index\s*\+\s*1\)\s*\}",
        exact,
    )
    assert guard is not None
    assert exact.index("if ($unattemptedSuffix)") < guard.start()
    assert guard.end() < exact.index("if ($formal_launch_consumed -ne 1")
    assert "$safeStopSeen = $false" not in exact[guard.end() :]
    assert "$stoppingOrdinal = $index + 1" in exact[guard.end() :]
    assert "RAW_LINEAGE_MISMATCH" in exact[guard.end() :]
    assert "INPUT_LINEAGE_MISMATCH" in exact[guard.end() :]


def test_continuation_projection_binds_exact_target_and_renewed_authority():
    """Catch missing/misdirected/stale approval guards without executing SQL."""
    verify = (SCRIPTS / "verify-round3-preflight.ps1").read_text(encoding="utf-8")
    continuation = _function_body(verify, "Assert-ApprovedUnitContinuation")
    sql = " ".join(continuation.split())
    for required in (
        "BINARY k.campaign_id=BINARY '$Campaign'",
        "k.manifest_sha256=UNHEX('$manifest')",
        "k.affected_ordinal=$Affected",
        "k.target_ordinal=$Target",
        "k.scope_assessment='unit_local'",
        "k.classified_cause IN ('source_change','candidate_key_failure',",
        "'same_key_content_change','incomplete_extraction')",
        "a.approval_token=k.approval_token",
        "BINARY a.campaign_id=BINARY k.campaign_id",
        "a.manifest_sha256=k.manifest_sha256",
        "a.readiness_sha256=k.renewed_readiness_sha256",
        "i.intent_token=t.intent_token",
        "i.ordinal=k.target_ordinal",
        "BINARY i.campaign_id=BINARY k.campaign_id",
        "i.approval_token=k.approval_token",
        "i.readiness_sha256=k.renewed_readiness_sha256",
        "f.control_state='halted'",
        "f.formal_launch_consumed=1",
        "t.formal_launch_consumed=1",
        "k.target_ordinal>k.affected_ordinal",
        "at.attempt_id=t.smartbi_attempt_id",
        "at.unit_id=t.smartbi_unit_id",
        "at.attempt_kind='source'",
        "at.source_attempt=1",
        "at.retry_ordinal=1",
        "BINARY at.source_run_id=BINARY LOWER(HEX(i.intent_token))",
        "CONTINUATION_EVIDENCE_MISMATCH",
    ):
        assert required in sql
    assert "(Get-ExactCount $fields[0]) -ne 1" in continuation
    assert "(Get-ExactCount $fields[1]) -ne 1" in continuation
    assert "(Get-ExactCount $fields[2]) -ne 1" in continuation


def test_continuation_rechecks_safe_chains_and_historical_dispatch_chronology():
    """Campaign-wide failures, gaps and superseded approvals must fail closed."""
    verify = (SCRIPTS / "verify-round3-preflight.ps1").read_text(encoding="utf-8")
    continuation = _function_body(verify, "Assert-ApprovedUnitContinuation")
    sql = " ".join(continuation.split())
    for required in (
        "START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY",
        "CALL validate_p0_affected_chains_read_view(",
        "'$Campaign','$manifest',$Target,@p0_prior_chains_safe",
        "a.created_at_utc>f.updated_at_utc",
        "a.created_at_utc<=k.created_at_utc",
        "k.created_at_utc<=i.created_at_utc",
        "i.created_at_utc<=at.started_at_utc",
        "at.started_at_utc<=UTC_TIMESTAMP(6)",
        "at.source_launched_at_utc>=at.source_effect_started_at_utc",
        "newer.created_at_utc<=COALESCE(at.source_effect_started_at_utc,at.started_at_utc)",
        "newer.created_at_utc>a.created_at_utc",
        "newer.approval_token>a.approval_token",
        "prior.ordinal<k.target_ordinal",
        "prior.control_state NOT IN ('complete','halted')",
        "prior.updated_at_utc>k.created_at_utc",
        "prior.control_state='halted'",
        "prior.ordinal>k.affected_ordinal",
    ):
        assert required in sql
    # Reuse the existing read-only chain classifier, not an operator's cause alone.
    assert "CALL record_p0_continuation" not in continuation
    assert "validate_p0_current_authorization" not in continuation


def test_bounded_runner_uses_confirmed_job_object_tree_cleanup():
    for name in ("capture-round3-host-baseline.ps1", "verify-round3-preflight.ps1"):
        script = (SCRIPTS / name).read_text(encoding="utf-8")
        stop = _function_body(script, "Stop-BoundedProcess")
        runner = _function_body(script, "Invoke-BoundedProcess")

        assert "CardBi.P0.BoundedJob" in script
        assert "AssignProcess" in runner
        assert "RedirectStandardInput = $true" in runner
        assert runner.index("AssignProcess") < runner.index("WriteLine('GO')")
        assert "TerminateAndConfirm" in stop
        assert "PROCESS_TREE_CLEANUP_UNCONFIRMED" in stop
        assert "Complete-P0 20 'PROCESS_TREE_CLEANUP_UNCONFIRMED'" in script
        assert "if (-not $Process.HasExited)" not in stop
        assert "catch { }" not in stop


def test_capture_binds_current_source_root_acl_digest_to_attestation():
    capture = (SCRIPTS / "capture-round3-host-baseline.ps1").read_text(encoding="utf-8")
    host = _function_body(capture, "Get-HostFacts")
    attestation = _function_body(capture, "Get-CanonicalAttestationEvidence")

    assert "source_root_acl_evidence_sha256" in host
    assert "sourceAclRecords" in host
    assert "$sourceAclRecords.Count -ne 3" in host
    assert "approved_root_acl_evidence_sha256" in attestation
    assert re.search(
        r"\$evidence\.approved_root_acl_evidence_sha256\s+-cne\s+"
        r"\$Facts\.source_root_acl_evidence_sha256",
        attestation,
    )


@pytest.mark.parametrize(
    ("approved", "observed", "want_acl_rejection"),
    [("a" * 64, "a" * 64, False), ("a" * 64, "b" * 64, True)],
    ids=["matching-acl-does-not-trigger-mismatch", "different-acl-rejects"],
)
def test_acl_comparison_contract_truth_table(approved, observed, want_acl_rejection):
    """Model only the extracted comparison; this is NOT PowerShell execution.

    Equal ACL evidence clears this clause, not the other attestation gates.
    Inverting/removing the comparison or its rejection branch breaks the contract.
    """
    capture = (SCRIPTS / "capture-round3-host-baseline.ps1").read_text(encoding="utf-8")
    attestation = _function_body(capture, "Get-CanonicalAttestationEvidence")
    guard = re.search(
        r"\$evidence\.approved_root_acl_evidence_sha256\s+(?P<operator>-cne)\s+"
        r"\$Facts\.source_root_acl_evidence_sha256\s*\)\s*\{\s*"
        r"Complete-P0\s+20\s+'ATTESTATION_MISMATCH'\s*\}",
        attestation,
    )
    assert guard is not None
    comparison = {"-cne": str.__ne__}[guard["operator"]]
    assert comparison(approved, observed) is want_acl_rejection
