from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cardbi.config.database import DatabaseSettings, TlsMode
from cardbi.connector.smartbi.settings import SmartBiSettings
from cardbi.p0.attestation import ManagedNodeAttestation, ManagedNodeAttestationV2
from tests.unit.p0.test_capability_binding import v2
from cardbi.p0.contract import P0CampaignManifest, build_round3_manifest
from cardbi.p0.readiness import (
    P0ReadinessApproval,
    P0ReadinessCensus,
    P0ReadinessFindingCode,
    P0ReadinessProbeError,
    P0ReadinessService,
    P0ReadinessSnapshot,
    _endpoint_digest,
)


SYNTHETIC_CREDENTIAL = "synthetic-not-exposed"


NOW = datetime(2026, 10, 9, 2, tzinfo=UTC)


def _smartbi_settings(*, max_attempts: int = 1) -> SmartBiSettings:
    return SmartBiSettings(
        executable=Path("C:/cardbi/bin/smartbi.exe"),
        raw_root=Path("C:/cardbi/raw"),
        staging_root=Path("C:/cardbi/staging"),
        temp_root=Path("C:/cardbi/temp"),
        node_id="managed-node-01",
        timeout_seconds=10,
        max_attempts=max_attempts,
        lease_seconds=30,
        approved_tool_version="1.0.0",
        tool_expires_at=NOW + timedelta(days=30),
        credential_expires_at=NOW + timedelta(days=7),
        executable_sha256="a" * 64,
        capability_profile_sha256="4" * 64,
    )


def _database_settings(*, tls_mode: TlsMode = TlsMode.VERIFY_IDENTITY) -> DatabaseSettings:
    return DatabaseSettings(
        profile="production",
        host="mysql.cardbi.internal",
        port=3307,
        database="cardbi_dev",
        username="cardbi_operator",
        password=SYNTHETIC_CREDENTIAL,
        tls_mode=tls_mode,
        tls_ca_path=Path("C:/cardbi/tls/ca.pem") if tls_mode is TlsMode.VERIFY_IDENTITY else None,
        pool_size=2,
        pool_max_overflow=0,
        pool_wait_seconds=5,
        pool_recycle_seconds=300,
        connect_timeout_seconds=5,
        read_timeout_seconds=30,
        write_timeout_seconds=30,
        statement_timeout_ms=30_000,
        lock_wait_timeout_seconds=5,
        retry_count=1,
        retry_backoff_ms=100,
    )


def _attestation(**updates: object) -> ManagedNodeAttestation:
    values: dict[str, object] = {
        "node_identity": "managed-node-01",
        "os_identity": "windows-server-2025",
        "service_account": "cardbi-collector",
        "scheduler_identity": "cardbi-p0",
        "cli_artifact_sha256": "a" * 64,
        "cli_version": "1.0.0",
        "cli_expires_at_utc": NOW + timedelta(days=30),
        "raw_root": "C:/cardbi/raw",
        "staging_root": "C:/cardbi/staging",
        "temp_root": "C:/cardbi/temp",
        "root_acl_evidence_sha256": "b" * 64,
        "database_current_user": "cardbi_collector@%",
        "tls_identity": "mysql.cardbi.internal",
        "source_account_approval_reference": "source-readonly-approval-01",
        "time_sync_evidence_sha256": "c" * 64,
        "observed_at_utc": NOW - timedelta(minutes=5),
    }
    values.update(updates)
    return ManagedNodeAttestationV2.create(**values, **v2().binding.mapping())


def _snapshot(
    manifest: P0CampaignManifest,
    *,
    approval: P0ReadinessApproval | None = None,
    census: P0ReadinessCensus | None = None,
    **updates: object,
) -> P0ReadinessSnapshot:
    values: dict[str, object] = {
        "campaign_id": manifest.campaign_id,
        "manifest_sha256": manifest.manifest_sha256,
        "unit_count": 14,
        "formal_launch_consumed_count": 0,
        "halted_count": 0,
        "complete_count": 0,
        "database_current_user": "cardbi_operator@%",
        "database_name": "cardbi_dev",
        "tls_identity": "mysql.cardbi.internal",
        "schema_revision": "20261013_10",
        "managed_binding": v2().binding,
        "schema_fingerprint_sha256": "d" * 64,
        "grants_fingerprint_sha256": "e" * 64,
        "schema_exact": True,
        "grants_exact": True,
        "available_disk_bytes": 10_000_000_000,
        "census": census or P0ReadinessCensus(14, 0, 0, 0, 0, 0),
        "latest_approval": approval,
        "database_endpoint_sha256": _endpoint_digest(
            "mysql.cardbi.internal", 3307, "cardbi_dev", "C:/cardbi/tls/ca.pem"
        ),
    }
    values.update(updates)
    return P0ReadinessSnapshot(**values)  # type: ignore[arg-type]


class _Probe:
    def __init__(self, snapshot: P0ReadinessSnapshot) -> None:
        self.snapshot = snapshot
        self.calls = 0

    def inspect_readiness(self, manifest: P0CampaignManifest) -> P0ReadinessSnapshot:
        assert manifest == build_round3_manifest()
        self.calls += 1
        return self.snapshot


class _FailingProbe:
    def inspect_readiness(self, manifest: P0CampaignManifest) -> P0ReadinessSnapshot:
        raise P0ReadinessProbeError("DO-NOT-EMIT-DATABASE-DETAIL")


def _service(
    manifest: P0CampaignManifest,
    probe: _Probe,
    *,
    attestation: ManagedNodeAttestation | None = None,
    smartbi_settings: SmartBiSettings | None = None,
    database_settings: DatabaseSettings | None = None,
    source_attempt_limit: int = 1,
) -> P0ReadinessService:
    return P0ReadinessService(
        probe=probe,
        settings=smartbi_settings or _smartbi_settings(),
        database_settings=database_settings or _database_settings(),
        attestation=attestation or _attestation(),
        source_attempt_limit=source_attempt_limit,
        minimum_available_disk_bytes=1_000_000_000,
        maximum_attestation_age=timedelta(minutes=30),
        clock=lambda: NOW,
    )


def _approved(
    manifest: P0CampaignManifest,
    *,
    attestation: ManagedNodeAttestation | None = None,
) -> tuple[P0ReadinessService, _Probe]:
    node = attestation or _attestation()
    probe = _Probe(_snapshot(manifest))
    service = _service(manifest, probe, attestation=node)
    candidate = service.check(manifest)
    assert candidate.ready is False
    assert candidate.finding_codes == (P0ReadinessFindingCode.APPROVAL_MISSING,)
    probe.snapshot = replace(
        probe.snapshot,
        latest_approval=P0ReadinessApproval(
            approval_token="f" * 64,
            campaign_id=manifest.campaign_id,
            manifest_sha256=manifest.manifest_sha256,
            attestation_sha256=node.attestation_sha256,
            readiness_sha256=candidate.readiness_sha256,
            created_at_utc=NOW - timedelta(minutes=1),
            managed_binding=v2().binding,
            cli_artifact_sha256="a" * 64,
            cli_version="1.0.0",
        ),
    )
    return service, probe


def test_exact_approved_snapshot_is_ready_and_digest_is_stable() -> None:
    manifest = build_round3_manifest()
    service, probe = _approved(manifest)
    report = service.check(manifest)
    assert report.ready is True
    assert report.finding_codes == ()
    assert report.unit_count == 14
    assert report.census == P0ReadinessCensus(14, 0, 0, 0, 0, 0)
    assert probe.calls == 2
    assert report.readiness_sha256 == probe.snapshot.latest_approval.readiness_sha256  # type: ignore[union-attr]


def test_prelaunch_intent_can_renew_readiness_before_explicit_zero_effect_rebind() -> None:
    manifest = build_round3_manifest()
    service, probe = _approved(manifest)
    probe.snapshot = replace(probe.snapshot, census=P0ReadinessCensus(14, 0, 0, 0, 0, 1))
    assert service.check(manifest, renewed=True).ready
    assert not service.check(manifest).ready


@pytest.mark.parametrize(
    "field",
    ["capability_profile_sha256", "profile_root_identity_sha256", "profile_root_acl_sha256"],
)
def test_live_binding_drift_fails_readiness(field: str) -> None:
    manifest = build_round3_manifest()
    service, probe = _approved(manifest)
    probe.snapshot = replace(
        probe.snapshot, managed_binding=replace(v2().binding, **{field: "7" * 64})
    )
    report = service.check(manifest)
    assert not report.ready
    assert P0ReadinessFindingCode.CAPABILITY_BINDING in report.finding_codes


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("unit_count", 13, P0ReadinessFindingCode.CAMPAIGN_SCOPE),
        ("formal_launch_consumed_count", 1, P0ReadinessFindingCode.EXISTING_EFFECT),
        ("halted_count", 1, P0ReadinessFindingCode.EXISTING_EFFECT),
        ("complete_count", 1, P0ReadinessFindingCode.EXISTING_EFFECT),
        ("schema_revision", "20261007_07", P0ReadinessFindingCode.SCHEMA),
        ("schema_exact", False, P0ReadinessFindingCode.SCHEMA),
        ("grants_exact", False, P0ReadinessFindingCode.GRANTS),
        ("available_disk_bytes", 1, P0ReadinessFindingCode.DISK),
        ("database_current_user", "other@host", P0ReadinessFindingCode.DATABASE_IDENTITY),
        ("database_name", "other", P0ReadinessFindingCode.DATABASE_IDENTITY),
        ("tls_identity", "other", P0ReadinessFindingCode.DATABASE_TLS),
    ],
)
def test_runtime_snapshot_failures_are_safe_findings(
    field: str, value: object, code: P0ReadinessFindingCode
) -> None:
    manifest = build_round3_manifest()
    service, probe = _approved(manifest)
    probe.snapshot = replace(probe.snapshot, **{field: value})
    report = service.check(manifest)
    assert report.ready is False
    assert code in report.finding_codes


@pytest.mark.parametrize(
    "census",
    [
        P0ReadinessCensus(14, 1, 0, 0, 0, 0),
        P0ReadinessCensus(14, 0, 1, 0, 0, 0),
        P0ReadinessCensus(14, 0, 0, 1, 0, 0),
        P0ReadinessCensus(14, 0, 0, 0, 1, 0),
        P0ReadinessCensus(14, 0, 0, 0, 0, 1),
    ],
)
def test_preexisting_effect_or_intent_is_reported_without_normalization(
    census: P0ReadinessCensus,
) -> None:
    manifest = build_round3_manifest()
    service, probe = _approved(manifest)
    probe.snapshot = replace(probe.snapshot, census=census)
    report = service.check(manifest)
    assert report.ready is False
    assert P0ReadinessFindingCode.EXISTING_EFFECT in report.finding_codes
    assert report.census == census


def test_wrong_manifest_fails_before_probe_access() -> None:
    manifest = build_round3_manifest()
    probe = _Probe(_snapshot(manifest))
    altered = object.__new__(P0CampaignManifest)
    for field in manifest.__dataclass_fields__:
        object.__setattr__(altered, field, getattr(manifest, field))
    object.__setattr__(altered, "manifest_sha256", "0" * 64)
    with pytest.raises(ValueError, match="manifest_sha256"):
        _service(manifest, probe).check(altered)
    assert probe.calls == 0


@pytest.mark.parametrize(
    ("service_update", "code"),
    [
        (
            {"smartbi_settings": _smartbi_settings(max_attempts=2)},
            P0ReadinessFindingCode.RETRY_POLICY,
        ),
        ({"source_attempt_limit": 2}, P0ReadinessFindingCode.RETRY_POLICY),
        (
            {"database_settings": _database_settings(tls_mode=TlsMode.OFF)},
            P0ReadinessFindingCode.DATABASE_TLS,
        ),
    ],
)
def test_configuration_boundaries_fail_closed(
    service_update: dict[str, object], code: P0ReadinessFindingCode
) -> None:
    manifest = build_round3_manifest()
    probe = _Probe(_snapshot(manifest))
    report = _service(manifest, probe, **service_update).check(manifest)  # type: ignore[arg-type]
    assert report.ready is False
    assert code in report.finding_codes


@pytest.mark.parametrize(
    ("attestation", "code"),
    [
        (
            _attestation(cli_artifact_sha256="0" * 64),
            P0ReadinessFindingCode.CLI_IDENTITY,
        ),
        (
            _attestation(cli_version="2.0.0"),
            P0ReadinessFindingCode.CLI_IDENTITY,
        ),
        (
            _attestation(observed_at_utc=NOW - timedelta(hours=1)),
            P0ReadinessFindingCode.ATTESTATION_FRESHNESS,
        ),
        (
            _attestation(observed_at_utc=NOW + timedelta(seconds=1)),
            P0ReadinessFindingCode.ATTESTATION_FRESHNESS,
        ),
    ],
)
def test_attestation_must_match_live_configuration_and_be_fresh(
    attestation: ManagedNodeAttestation, code: P0ReadinessFindingCode
) -> None:
    manifest = build_round3_manifest()
    probe = _Probe(_snapshot(manifest))
    report = _service(manifest, probe, attestation=attestation).check(manifest)
    assert report.ready is False
    assert code in report.finding_codes


def test_expired_cli_or_credential_is_not_ready() -> None:
    manifest = build_round3_manifest()
    expired = replace(
        _smartbi_settings(),
        tool_expires_at=NOW,
        credential_expires_at=NOW,
    )
    report = _service(manifest, _Probe(_snapshot(manifest)), smartbi_settings=expired).check(
        manifest
    )
    assert report.ready is False
    assert P0ReadinessFindingCode.CLI_EXPIRED in report.finding_codes
    assert P0ReadinessFindingCode.CREDENTIAL_EXPIRED in report.finding_codes


@pytest.mark.parametrize(
    "mutator",
    [
        lambda approval: replace(approval, attestation_sha256="0" * 64),
        lambda approval: replace(approval, readiness_sha256="0" * 64),
        lambda approval: replace(approval, created_at_utc=NOW + timedelta(seconds=1)),
    ],
)
def test_latest_approval_must_match_exact_current_evidence(mutator: object) -> None:
    manifest = build_round3_manifest()
    service, probe = _approved(manifest)
    approval = probe.snapshot.latest_approval
    assert approval is not None
    probe.snapshot = replace(probe.snapshot, latest_approval=mutator(approval))  # type: ignore[operator]
    report = service.check(manifest)
    assert report.ready is False
    assert P0ReadinessFindingCode.APPROVAL_MISMATCH in report.finding_codes


def test_report_contains_only_safe_codes_and_counts() -> None:
    manifest = build_round3_manifest()
    probe = _Probe(
        _snapshot(
            manifest,
            census=P0ReadinessCensus(14, 1, 1, 1, 1, 1),
            available_disk_bytes=0,
        )
    )
    report = _service(manifest, probe).check(manifest)
    rendered = repr(report)
    assert "not-exposed" not in rendered
    assert "C:/cardbi" not in rendered
    assert "cardbi_operator@%" not in rendered
    assert report.ready is False


def test_probe_failure_is_a_safe_not_ready_report() -> None:
    manifest = build_round3_manifest()
    report = _service(manifest, _FailingProbe()).check(manifest)  # type: ignore[arg-type]
    assert report.ready is False
    assert report.finding_codes == (P0ReadinessFindingCode.PROBE_UNAVAILABLE,)
    assert report.readiness_sha256 == "0" * 64
    assert report.census == P0ReadinessCensus(0, 0, 0, 0, 0, 0)
    assert "DO-NOT-EMIT" not in repr(report)
