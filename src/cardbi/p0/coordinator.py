"""One-unit P0 source coordination over frozen durable evidence.

The coordinator never implements source retries, child containment, or package
publication. Those effects remain inside the Round 2 extractor. It reconciles
authoritative evidence before choosing an action and after at most one extractor
call, then returns without advancing to another unit.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from cardbi.connector.models import ExtractionRequest, ExtractionResult, ExtractionStatus
from cardbi.connector.smartbi.settings import SmartBiSettings
from cardbi.p0.contract import P0CampaignManifest
from cardbi.p0.binding import P0CapabilityBinding
from cardbi.p0.repository import (
    P0CampaignEvidence,
    P0EvidenceState,
    P0ExecutionIntent,
    P0UnitEvidence,
    P0DispatchAuthorization,
)
from cardbi.p0.readiness import P0ReadinessReport


class P0CoordinatorError(RuntimeError):
    """Safe base error for deterministic P0 coordination."""


class P0CoordinatorConflictError(P0CoordinatorError):
    """Caller identity contradicts the frozen campaign."""


class P0CoordinatorIntegrityError(P0CoordinatorError):
    """Durable evidence is incomplete or internally contradictory."""


class P0CoordinatorExecutionError(P0CoordinatorError):
    """A source call failed before durable evidence proved its outcome."""


class P0ActionKind(StrEnum):
    """The only next actions exposed by the sequential coordinator."""

    EXECUTE_SOURCE = "execute_source"
    INGEST_RAW = "ingest_raw"
    STOPPED = "stopped"
    UNRESOLVED = "unresolved"
    COMPLETE = "complete"


@dataclass(frozen=True, slots=True)
class P0Action:
    """One evidence-derived recommendation; it performs no source effect."""

    kind: P0ActionKind
    campaign_id: str
    manifest_sha256: str
    ordinal: int | None
    evidence_state: P0EvidenceState | None


@dataclass(frozen=True, slots=True)
class P0UnitOutcome:
    """The persisted state observed after at most one extractor invocation."""

    kind: P0ActionKind
    campaign_id: str
    manifest_sha256: str
    ordinal: int
    intent_token: str
    extraction_status: ExtractionStatus | None
    formal_launch_consumed: bool
    safe_error_code: str | None


class _CampaignRepository(Protocol):
    def reconcile_source(self, manifest: P0CampaignManifest) -> P0CampaignEvidence: ...

    def authorize_next(
        self, campaign_id: str, expected_manifest_sha256: str
    ) -> P0DispatchAuthorization | None: ...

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
    ) -> P0ExecutionIntent: ...


class _SourceExtractor(Protocol):
    @property
    def max_source_attempts(self) -> int: ...

    def extract(self, request: ExtractionRequest) -> ExtractionResult: ...


class _Readiness(Protocol):
    def check(
        self, manifest: P0CampaignManifest, *, renewed: bool = False
    ) -> P0ReadinessReport: ...


class _InputRepository(Protocol):
    def reconcile_input(self, manifest: P0CampaignManifest) -> P0CampaignEvidence: ...


class P0Coordinator:
    """Reconcile, dispatch one frozen unit, reconcile again, and return."""

    def __init__(
        self,
        *,
        manifest: P0CampaignManifest,
        repository: _CampaignRepository,
        extractor: _SourceExtractor,
        settings: SmartBiSettings,
        readiness: _Readiness,
        input_repository: _InputRepository | None = None,
    ) -> None:
        if type(manifest) is not P0CampaignManifest:
            raise TypeError("manifest must be an exact P0CampaignManifest")
        if type(settings) is not SmartBiSettings:
            raise TypeError("settings must be an exact SmartBiSettings")
        manifest.verify_integrity()
        if settings.max_attempts != 1:
            raise ValueError("P0 settings max_attempts must be exactly one")
        if type(extractor.max_source_attempts) is not int or extractor.max_source_attempts != 1:
            raise ValueError("P0 extractor source attempts must be exactly one")
        self._manifest = manifest
        self._repository = repository
        self._extractor = extractor
        self._settings = settings
        self._readiness = readiness
        self._input_repository = input_repository

    def _reconcile(self) -> P0CampaignEvidence:
        evidence = self._repository.reconcile_source(self._manifest)
        if self._input_repository is not None:
            evidence = self._input_repository.reconcile_input(self._manifest)
        return evidence

    def next_action(self, campaign_id: str) -> P0Action:
        """Reconcile durable evidence and return one deterministic next action."""
        self._require_campaign(campaign_id)
        evidence = self._reconcile()
        action = self._action(evidence)
        if action.kind in {P0ActionKind.EXECUTE_SOURCE, P0ActionKind.STOPPED}:
            authorization = self._repository.authorize_next(
                campaign_id, self._manifest.manifest_sha256
            )
            if authorization is not None:
                unit = self._executed_unit(evidence, authorization.ordinal)
                if unit.state is not P0EvidenceState.NOT_ATTEMPTED:
                    raise P0CoordinatorIntegrityError("authorized unit is already attempted")
                return P0Action(
                    P0ActionKind.EXECUTE_SOURCE,
                    campaign_id,
                    evidence.manifest_sha256,
                    unit.ordinal,
                    unit.state,
                )
            if action.kind is P0ActionKind.EXECUTE_SOURCE:
                return P0Action(
                    P0ActionKind.STOPPED,
                    campaign_id,
                    evidence.manifest_sha256,
                    action.ordinal,
                    action.evidence_state,
                )
        return action

    def execute_next(self, campaign_id: str, expected_manifest_sha256: str) -> P0UnitOutcome:
        """Invoke the source boundary at most once and never advance in a loop."""
        self._require_campaign(campaign_id)
        if expected_manifest_sha256 != self._manifest.manifest_sha256:
            raise P0CoordinatorConflictError("manifest digest mismatch")
        action = self.next_action(campaign_id)
        if action.kind is not P0ActionKind.EXECUTE_SOURCE or action.ordinal is None:
            raise P0CoordinatorConflictError("campaign has no source unit eligible to execute")
        report = self._readiness.check(self._manifest, renewed=True)
        if type(report) is not P0ReadinessReport or not report.ready:
            raise P0CoordinatorConflictError("current successful readiness is required")
        if (
            report.attestation_version != 2
            or type(report.managed_binding) is not P0CapabilityBinding
            or report.managed_binding.capability_profile_sha256
            != self._settings.capability_profile_sha256
            or self._settings.profile_mode.value != "managed-service"
        ):
            raise P0CoordinatorConflictError("current V2 managed readiness is required")
        authorization = self._repository.authorize_next(campaign_id, expected_manifest_sha256)
        if authorization is None or authorization.ordinal != action.ordinal:
            raise P0CoordinatorConflictError("current source authorization changed")
        if (
            authorization.approval_token != report.approval_token
            or authorization.attestation_sha256 != report.attestation_sha256
            or authorization.readiness_sha256 != report.readiness_sha256
        ):
            raise P0CoordinatorConflictError("current readiness approval mismatch")
        intent = self._repository.create_intent(
            campaign_id,
            expected_manifest_sha256,
            cli_artifact_sha256=self._settings.executable_sha256,
            cli_version=self._settings.approved_tool_version,
            managed_binding=report.managed_binding,
            expected_ordinal=action.ordinal,
            expected_authorization=authorization,
        )
        if intent.ordinal != action.ordinal:
            raise P0CoordinatorIntegrityError("intent target changed after action selection")
        contract_unit = self._manifest.units[intent.ordinal - 1]
        self._validate_intent(intent, contract_unit.ordinal)
        if intent.managed_binding != report.managed_binding:
            raise P0CoordinatorIntegrityError("intent managed binding differs from readiness")
        request = ExtractionRequest(
            batch_identity=contract_unit.batch_identity,
            run_id=intent.intent_token,
            attempt=1,
            source_parameters=contract_unit.source_parameters,
        )
        try:
            result = self._extractor.extract(request)
        except Exception:
            after = self._reconcile()
            unit = self._executed_unit(after, intent.ordinal)
            outcome_kind = self._unit_outcome_kind(unit)
            if outcome_kind is P0ActionKind.EXECUTE_SOURCE:
                raise P0CoordinatorExecutionError("source execution failed before effect") from None
            return P0UnitOutcome(
                kind=outcome_kind,
                campaign_id=campaign_id,
                manifest_sha256=expected_manifest_sha256,
                ordinal=intent.ordinal,
                intent_token=intent.intent_token,
                extraction_status=None,
                formal_launch_consumed=unit.formal_launch_consumed,
                safe_error_code="P0_SOURCE_OUTCOME_UNKNOWN",
            )
        if result.status in {ExtractionStatus.PENDING, ExtractionStatus.RUNNING}:
            raise P0CoordinatorIntegrityError("source extractor returned a nonterminal result")
        after = self._reconcile()
        unit = self._executed_unit(after, intent.ordinal)
        outcome_kind = self._unit_outcome_kind(unit)
        if result.status is ExtractionStatus.PACKAGED and unit.state not in {
            P0EvidenceState.RAW_COMPLETE,
            P0EvidenceState.INPUT_COMMITTED,
        }:
            raise P0CoordinatorIntegrityError("packaged result lacks complete durable RAW evidence")
        return P0UnitOutcome(
            kind=outcome_kind,
            campaign_id=campaign_id,
            manifest_sha256=expected_manifest_sha256,
            ordinal=intent.ordinal,
            intent_token=intent.intent_token,
            extraction_status=result.status,
            formal_launch_consumed=unit.formal_launch_consumed,
            safe_error_code=result.safe_error_code,
        )

    def _executed_unit(self, evidence: P0CampaignEvidence, ordinal: int) -> P0UnitEvidence:
        self._validate_evidence(evidence)
        if not 1 <= ordinal <= len(evidence.units):
            raise P0CoordinatorIntegrityError("source outcome has an invalid unit ordinal")
        return evidence.units[ordinal - 1]

    @staticmethod
    def _unit_outcome_kind(unit: P0UnitEvidence) -> P0ActionKind:
        if unit.state is P0EvidenceState.INPUT_COMMITTED:
            return P0ActionKind.COMPLETE
        if unit.state is P0EvidenceState.RAW_COMPLETE:
            return P0ActionKind.INGEST_RAW
        if unit.state is P0EvidenceState.UNRESOLVED:
            return P0ActionKind.UNRESOLVED
        if unit.state in {P0EvidenceState.SOURCE_ATTEMPTED, P0EvidenceState.FAILED}:
            return P0ActionKind.STOPPED
        if unit.state is P0EvidenceState.NOT_ATTEMPTED:
            return P0ActionKind.EXECUTE_SOURCE
        raise P0CoordinatorIntegrityError("unknown P0 evidence state")

    def _require_campaign(self, campaign_id: str) -> None:
        if type(campaign_id) is not str or campaign_id != self._manifest.campaign_id:
            raise P0CoordinatorConflictError("campaign identity mismatch")

    def _validate_intent(self, intent: P0ExecutionIntent, ordinal: int) -> None:
        unit = self._manifest.units[ordinal - 1]
        if (
            intent.campaign_id != self._manifest.campaign_id
            or intent.manifest_sha256 != self._manifest.manifest_sha256
            or intent.ordinal != ordinal
            or intent.source_resource_id != unit.batch_identity.source_resource_id
            or intent.source_alias != unit.source_alias
            or intent.institution_id != unit.batch_identity.institution_id
            or intent.business_date != unit.batch_identity.business_date
            or intent.source_start_date != unit.start_date
            or intent.source_end_date != unit.end_date
            or intent.source_limit is not None
            or intent.cli_artifact_sha256 != self._settings.executable_sha256
            or intent.cli_version != self._settings.approved_tool_version
            or intent.managed_binding is None
            or intent.managed_binding.capability_profile_sha256
            != self._settings.capability_profile_sha256
        ):
            raise P0CoordinatorIntegrityError("intent does not match the frozen source unit")

    def _action(self, evidence: P0CampaignEvidence) -> P0Action:
        self._validate_evidence(evidence)
        for unit in evidence.units:
            if unit.state is P0EvidenceState.INPUT_COMMITTED:
                continue
            kind = self._unit_outcome_kind(unit)
            return P0Action(
                kind,
                evidence.campaign_id,
                evidence.manifest_sha256,
                unit.ordinal,
                unit.state,
            )
        return P0Action(
            P0ActionKind.COMPLETE,
            evidence.campaign_id,
            evidence.manifest_sha256,
            None,
            None,
        )

    def _validate_evidence(self, evidence: P0CampaignEvidence) -> None:
        if (
            type(evidence) is not P0CampaignEvidence
            or evidence.campaign_id != self._manifest.campaign_id
            or evidence.manifest_sha256 != self._manifest.manifest_sha256
            or len(evidence.units) != len(self._manifest.units)
        ):
            raise P0CoordinatorIntegrityError("campaign manifest evidence is contradictory")
        for observed, expected in zip(evidence.units, self._manifest.units, strict=True):
            if (
                type(observed) is not P0UnitEvidence
                or observed.ordinal != expected.ordinal
                or observed.source_resource_id != expected.batch_identity.source_resource_id
                or observed.source_alias != expected.source_alias
                or observed.institution_id != expected.batch_identity.institution_id
                or observed.business_date != expected.batch_identity.business_date
            ):
                raise P0CoordinatorIntegrityError("campaign unit evidence is contradictory")
            if observed.state is P0EvidenceState.NOT_ATTEMPTED:
                if observed.formal_launch_consumed:
                    raise P0CoordinatorIntegrityError(
                        "unattempted unit has consumed launch evidence"
                    )
            elif not observed.formal_launch_consumed:
                raise P0CoordinatorIntegrityError("attempted unit lacks consumed launch evidence")


__all__ = [
    "P0Action",
    "P0ActionKind",
    "P0Coordinator",
    "P0CoordinatorConflictError",
    "P0CoordinatorError",
    "P0CoordinatorExecutionError",
    "P0CoordinatorIntegrityError",
    "P0UnitOutcome",
]
