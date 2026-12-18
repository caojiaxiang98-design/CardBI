from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cardbi.connector.models import ExtractionRequest, ExtractionResult, ExtractionStatus
from cardbi.connector.smartbi.settings import SmartBiSettings
from cardbi.p0.contract import P0CampaignManifest, build_round3_manifest
from cardbi.p0.coordinator import (
    P0ActionKind,
    P0Coordinator,
    P0CoordinatorConflictError,
    P0CoordinatorExecutionError,
    P0CoordinatorIntegrityError,
)
from cardbi.p0.repository import (
    P0CampaignEvidence,
    P0EvidenceState,
    P0ExecutionIntent,
    P0UnitEvidence,
    P0DispatchAuthorization,
)
from cardbi.p0.readiness import P0ReadinessReport, P0ReadinessCensus
from cardbi.p0.binding import P0CapabilityBinding
from tests.unit.p0.test_capability_binding import v2


def _settings(*, max_attempts: int = 1) -> SmartBiSettings:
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
        tool_expires_at=datetime(2027, 1, 1, tzinfo=UTC),
        credential_expires_at=datetime(2027, 1, 1, tzinfo=UTC),
        executable_sha256="a" * 64,
        capability_profile_sha256="4" * 64,
    )


def _unit(
    manifest: P0CampaignManifest,
    ordinal: int,
    state: P0EvidenceState = P0EvidenceState.NOT_ATTEMPTED,
) -> P0UnitEvidence:
    contract = manifest.units[ordinal - 1]
    consumed = state is not P0EvidenceState.NOT_ATTEMPTED
    return P0UnitEvidence(
        ordinal=ordinal,
        source_resource_id=contract.batch_identity.source_resource_id,
        source_alias=contract.source_alias,
        institution_id=contract.batch_identity.institution_id,
        institution_name=next(
            item.name
            for item in manifest.institutions
            if item.institution_id == contract.batch_identity.institution_id
        ),
        business_date=contract.batch_identity.business_date,
        control_state="complete"
        if state is P0EvidenceState.INPUT_COMMITTED
        else ("halted" if consumed else "registered"),
        formal_launch_consumed=consumed,
        smartbi_unit_id=ordinal if consumed else None,
        smartbi_attempt_id=ordinal if consumed else None,
        smartbi_package_id=ordinal
        if state in {P0EvidenceState.RAW_COMPLETE, P0EvidenceState.INPUT_COMMITTED}
        else None,
        intent_token="1" * 64 if consumed else None,
        cli_row_count=1
        if state in {P0EvidenceState.RAW_COMPLETE, P0EvidenceState.INPUT_COMMITTED}
        else None,
        cli_total_rows=1
        if state in {P0EvidenceState.RAW_COMPLETE, P0EvidenceState.INPUT_COMMITTED}
        else None,
        parsed_row_count=1
        if state in {P0EvidenceState.RAW_COMPLETE, P0EvidenceState.INPUT_COMMITTED}
        else None,
        manifest_raw_row_count=1
        if state in {P0EvidenceState.RAW_COMPLETE, P0EvidenceState.INPUT_COMMITTED}
        else None,
        input_version_id="2" * 64 if state is P0EvidenceState.INPUT_COMMITTED else None,
        state=state,
    )


def _evidence(
    manifest: P0CampaignManifest, overrides: dict[int, P0EvidenceState] | None = None
) -> P0CampaignEvidence:
    states = overrides or {}
    return P0CampaignEvidence(
        manifest.campaign_id,
        manifest.manifest_sha256,
        tuple(
            _unit(manifest, ordinal, states.get(ordinal, P0EvidenceState.NOT_ATTEMPTED))
            for ordinal in range(1, 15)
        ),
    )


def _intent(manifest: P0CampaignManifest, ordinal: int) -> P0ExecutionIntent:
    unit = manifest.units[ordinal - 1]
    return P0ExecutionIntent(
        intent_token="9" * 64,
        campaign_id=manifest.campaign_id,
        ordinal=ordinal,
        manifest_sha256=manifest.manifest_sha256,
        approval_token="8" * 64,
        readiness_sha256="7" * 64,
        source_resource_id=unit.batch_identity.source_resource_id,
        source_alias=unit.source_alias,
        institution_id=unit.batch_identity.institution_id,
        business_date=unit.batch_identity.business_date,
        source_start_date=unit.start_date,
        source_end_date=unit.end_date,
        source_limit=None,
        cli_artifact_sha256="a" * 64,
        cli_version="1.0.0",
        created_at_utc=datetime(2026, 10, 9, tzinfo=UTC),
        managed_binding=v2().binding,
    )


class _Repository:
    def __init__(self, manifest: P0CampaignManifest, evidence: P0CampaignEvidence) -> None:
        self.manifest = manifest
        self.evidence = evidence
        self.register_calls = 0
        self.intent_calls: list[tuple[str, str, str, str]] = []

    def reconcile_source(self, manifest: P0CampaignManifest) -> P0CampaignEvidence:
        assert manifest is self.manifest
        self.register_calls += 1
        return self.evidence

    def authorize_next(self, campaign_id, expected_manifest_sha256):
        first = next(
            (
                unit
                for unit in self.evidence.units
                if unit.state is not P0EvidenceState.INPUT_COMMITTED
            ),
            None,
        )
        if first is None or first.state is not P0EvidenceState.NOT_ATTEMPTED:
            return None
        return P0DispatchAuthorization(first.ordinal, "8" * 64, "6" * 64, "7" * 64)

    def create_intent(
        self,
        campaign_id: str,
        expected_manifest_sha256: str,
        *,
        cli_artifact_sha256: str,
        cli_version: str,
        managed_binding: P0CapabilityBinding | None = None,
        expected_ordinal: int | None = None,
        expected_authorization: P0DispatchAuthorization | None = None,
    ) -> P0ExecutionIntent:
        self.intent_calls.append(
            (campaign_id, expected_manifest_sha256, cli_artifact_sha256, cli_version)
        )
        ordinal = next(
            unit.ordinal
            for unit in self.evidence.units
            if unit.state is P0EvidenceState.NOT_ATTEMPTED
        )
        return _intent(self.manifest, ordinal)


class _Extractor:
    def __init__(self, result: ExtractionResult, *, max_source_attempts: int = 1) -> None:
        self.result = result
        self.max_source_attempts = max_source_attempts
        self.requests: list[ExtractionRequest] = []

    def extract(self, request: ExtractionRequest) -> ExtractionResult:
        self.requests.append(request)
        return self.result


class _RaisingExtractor(_Extractor):
    def __init__(
        self,
        result: ExtractionResult,
        *,
        before_raise: object | None = None,
    ) -> None:
        super().__init__(result)
        self.before_raise = before_raise

    def extract(self, request: ExtractionRequest) -> ExtractionResult:
        self.requests.append(request)
        if callable(self.before_raise):
            self.before_raise()
        raise RuntimeError("DO-NOT-EMIT-SOURCE-DETAIL")


def _result(status: ExtractionStatus = ExtractionStatus.PACKAGED) -> ExtractionResult:
    started = datetime(2026, 10, 9, 1, tzinfo=UTC)
    if status is ExtractionStatus.PACKAGED:
        return ExtractionResult(
            status,
            "card_order2.v1/package",
            1,
            started,
            started,
            None,
            attempts_used=1,
            source_tool_version="1.0.0",
            source_tool_expires_at=datetime(2027, 1, 1, tzinfo=UTC),
        )
    if status is ExtractionStatus.FAILED:
        return ExtractionResult(
            status,
            None,
            0,
            started,
            started,
            "SMARTBI_TIMEOUT",
            attempts_used=1,
            source_tool_version="1.0.0",
            source_tool_expires_at=datetime(2027, 1, 1, tzinfo=UTC),
        )
    if status is ExtractionStatus.PENDING:
        return ExtractionResult(status, None, 0, None, None, None)
    return ExtractionResult(status, None, 0, started, None, None)


def _coordinator(
    repository: _Repository, extractor: _Extractor, manifest: P0CampaignManifest
) -> P0Coordinator:
    return P0Coordinator(
        manifest=manifest,
        repository=repository,
        extractor=extractor,
        settings=_settings(),
        readiness=_Readiness(),
    )


class _Readiness:
    def check(self, manifest, *, renewed=False):
        return P0ReadinessReport(
            True,
            "7" * 64,
            "6" * 64,
            (),
            14,
            P0ReadinessCensus(14, 0, 0, 0, 0, 0),
            "8" * 64,
            managed_binding=v2().binding,
            attestation_version=2,
        )


def test_next_action_selects_first_unattempted_unit_deterministically() -> None:
    manifest = build_round3_manifest()
    repository = _Repository(
        manifest,
        _evidence(manifest, {1: P0EvidenceState.INPUT_COMMITTED}),
    )
    action = _coordinator(repository, _Extractor(_result()), manifest).next_action(
        manifest.campaign_id
    )
    assert action.kind is P0ActionKind.EXECUTE_SOURCE
    assert action.ordinal == 2
    assert repository.register_calls == 1


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (P0EvidenceState.RAW_COMPLETE, P0ActionKind.INGEST_RAW),
        (P0EvidenceState.SOURCE_ATTEMPTED, P0ActionKind.STOPPED),
        (P0EvidenceState.FAILED, P0ActionKind.STOPPED),
        (P0EvidenceState.UNRESOLVED, P0ActionKind.UNRESOLVED),
    ],
)
def test_next_action_never_skips_noncommitted_authoritative_evidence(
    state: P0EvidenceState, expected: P0ActionKind
) -> None:
    manifest = build_round3_manifest()
    repository = _Repository(manifest, _evidence(manifest, {1: state}))
    extractor = _Extractor(_result())
    action = _coordinator(repository, extractor, manifest).next_action(manifest.campaign_id)
    assert action.kind is expected
    assert action.ordinal == 1
    assert extractor.requests == []


def test_next_action_reports_complete_only_after_all_inputs_commit() -> None:
    manifest = build_round3_manifest()
    repository = _Repository(
        manifest,
        _evidence(
            manifest,
            {ordinal: P0EvidenceState.INPUT_COMMITTED for ordinal in range(1, 15)},
        ),
    )
    action = _coordinator(repository, _Extractor(_result()), manifest).next_action(
        manifest.campaign_id
    )
    assert action.kind is P0ActionKind.COMPLETE
    assert action.ordinal is None


def test_execute_next_uses_exact_intent_and_invokes_only_one_source_unit() -> None:
    manifest = build_round3_manifest()
    repository = _Repository(manifest, _evidence(manifest))
    extractor = _Extractor(_result())
    coordinator = _coordinator(repository, extractor, manifest)

    def reconcile(manifest_arg: P0CampaignManifest) -> P0CampaignEvidence:
        assert manifest_arg is manifest
        repository.register_calls += 1
        if extractor.requests:
            repository.evidence = _evidence(manifest, {1: P0EvidenceState.RAW_COMPLETE})
        return repository.evidence

    repository.reconcile_source = reconcile  # type: ignore[method-assign]
    outcome = coordinator.execute_next(manifest.campaign_id, manifest.manifest_sha256)

    assert outcome.kind is P0ActionKind.INGEST_RAW
    assert outcome.ordinal == 1
    assert outcome.formal_launch_consumed is True
    assert repository.register_calls == 2
    assert repository.intent_calls == [
        (manifest.campaign_id, manifest.manifest_sha256, "a" * 64, "1.0.0")
    ]
    assert len(extractor.requests) == 1
    request = extractor.requests[0]
    assert request.run_id == "9" * 64
    assert request.attempt == 1
    assert request.batch_identity == manifest.units[0].batch_identity
    assert dict(request.source_parameters) == dict(manifest.units[0].source_parameters)


def test_execute_next_rejects_manifest_mismatch_before_any_effect() -> None:
    manifest = build_round3_manifest()
    repository = _Repository(manifest, _evidence(manifest))
    extractor = _Extractor(_result())
    with pytest.raises(P0CoordinatorConflictError, match="manifest"):
        _coordinator(repository, extractor, manifest).execute_next(manifest.campaign_id, "0" * 64)
    assert repository.register_calls == 0
    assert repository.intent_calls == []
    assert extractor.requests == []


def test_execute_next_preserves_prechild_failure_as_not_attempted() -> None:
    manifest = build_round3_manifest()
    repository = _Repository(manifest, _evidence(manifest))
    extractor = _Extractor(_result(ExtractionStatus.FAILED))
    outcome = _coordinator(repository, extractor, manifest).execute_next(
        manifest.campaign_id, manifest.manifest_sha256
    )
    assert outcome.kind is P0ActionKind.EXECUTE_SOURCE
    assert outcome.ordinal == 1
    assert outcome.formal_launch_consumed is False
    assert outcome.safe_error_code == "SMARTBI_TIMEOUT"
    assert len(extractor.requests) == 1


@pytest.mark.parametrize("status", [ExtractionStatus.PENDING, ExtractionStatus.RUNNING])
def test_execute_next_rejects_nonterminal_synchronous_result(status: ExtractionStatus) -> None:
    manifest = build_round3_manifest()
    repository = _Repository(manifest, _evidence(manifest))
    extractor = _Extractor(_result(status))
    with pytest.raises(P0CoordinatorIntegrityError, match="terminal"):
        _coordinator(repository, extractor, manifest).execute_next(
            manifest.campaign_id, manifest.manifest_sha256
        )


def test_execute_exception_reconciles_unresolved_evidence_without_second_source_call() -> None:
    manifest = build_round3_manifest()
    repository = _Repository(manifest, _evidence(manifest))

    def mark_unresolved() -> None:
        repository.evidence = _evidence(manifest, {1: P0EvidenceState.UNRESOLVED})

    extractor = _RaisingExtractor(_result(), before_raise=mark_unresolved)
    outcome = _coordinator(repository, extractor, manifest).execute_next(
        manifest.campaign_id, manifest.manifest_sha256
    )
    assert outcome.kind is P0ActionKind.UNRESOLVED
    assert outcome.extraction_status is None
    assert outcome.safe_error_code == "P0_SOURCE_OUTCOME_UNKNOWN"
    assert outcome.formal_launch_consumed is True
    assert len(extractor.requests) == 1


def test_execute_exception_before_source_effect_is_redacted_and_remains_retryable() -> None:
    manifest = build_round3_manifest()
    repository = _Repository(manifest, _evidence(manifest))
    extractor = _RaisingExtractor(_result())
    with pytest.raises(P0CoordinatorExecutionError, match="source execution failed") as exc_info:
        _coordinator(repository, extractor, manifest).execute_next(
            manifest.campaign_id, manifest.manifest_sha256
        )
    assert "DO-NOT-EMIT" not in str(exc_info.value)
    assert len(extractor.requests) == 1
    assert repository.register_calls == 2


def test_coordinator_requires_structural_one_attempt_source_policy() -> None:
    manifest = build_round3_manifest()
    repository = _Repository(manifest, _evidence(manifest))
    with pytest.raises(ValueError, match="max_attempts"):
        P0Coordinator(
            manifest=manifest,
            repository=repository,
            extractor=_Extractor(_result()),
            settings=_settings(max_attempts=2),
            readiness=_Readiness(),
        )


def test_coordinator_rejects_injected_extractor_retry_policy() -> None:
    manifest = build_round3_manifest()
    repository = _Repository(manifest, _evidence(manifest))
    with pytest.raises(ValueError, match="source attempts"):
        P0Coordinator(
            manifest=manifest,
            repository=repository,
            extractor=_Extractor(_result(), max_source_attempts=2),
            settings=_settings(),
            readiness=_Readiness(),
        )


def test_next_action_rejects_wrong_campaign_without_repository_access() -> None:
    manifest = build_round3_manifest()
    repository = _Repository(manifest, _evidence(manifest))
    with pytest.raises(P0CoordinatorConflictError, match="campaign"):
        _coordinator(repository, _Extractor(_result()), manifest).next_action("other")
    assert repository.register_calls == 0


def test_next_action_rejects_registered_evidence_with_wrong_manifest() -> None:
    manifest = build_round3_manifest()
    repository = _Repository(
        manifest,
        replace(_evidence(manifest), manifest_sha256="0" * 64),
    )
    with pytest.raises(P0CoordinatorIntegrityError, match="manifest"):
        _coordinator(repository, _Extractor(_result()), manifest).next_action(manifest.campaign_id)
