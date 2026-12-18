"""Snapshot identity, qualification receipts and publication evidence value contracts."""

from dataclasses import dataclass
from enum import StrEnum
import hashlib

from cardbi.contracts.report_input import (
    CONTRACT_VERSION,
    CapabilityState,
    InputSelection,
    ReportInputManifest,
    SafeCode,
    SourceTimeState,
    _Contract,
    _bool,
    _canonical,
    _codes,
    _count,
    _digest,
    _enum,
    _input_key,
    _reject,
    _selections,
    _state,
    _text,
    _time_contract,
    _tuple_of,
    _wire,
    verify_manifest,
)
from cardbi.contracts.report_metrics import ReportRequest
from cardbi.contracts.report_models import ReportViewModel


class BuildState(StrEnum):
    PENDING = "pending"
    BUILDING = "building"
    VALIDATED = "validated"
    FROZEN = "frozen"
    FAILED = "failed"


class BuildStage(StrEnum):
    DWD = "dwd"
    DWS = "dws"
    ADS = "ads"
    VALIDATION = "validation"


@dataclass(frozen=True, slots=True, repr=False)
class QualificationRecord(_Contract):
    qualification_id: str
    campaign_id: str
    campaign_manifest_sha256: str
    task7_ready_sha256: str
    task9_handoff_sha256: str
    eligible_inputs: tuple[InputSelection, ...]
    source_time_state: SourceTimeState
    confirmed_source_timezone: str | None

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _text(self.qualification_id, 64)
        _text(self.campaign_id, 64)
        for value in (
            self.campaign_manifest_sha256,
            self.task7_ready_sha256,
            self.task9_handoff_sha256,
        ):
            _digest(value)
        _selections(self.eligible_inputs)
        _time_contract(self.source_time_state, self.confirmed_source_timezone)
        object.__setattr__(
            self, "eligible_inputs", tuple(sorted(self.eligible_inputs, key=_input_key))
        )
        # DTO validity is not approval: QualificationReader must verify reviewed evidence.


def request_sha256(request: ReportRequest) -> str:
    if not isinstance(request, ReportRequest):
        _reject()
    request.__post_init__()
    return hashlib.sha256(
        _canonical({"domain": "cardbi.report-request.v1", "request": _wire(request)})
    ).hexdigest()


def snapshot_identity(manifest: ReportInputManifest, request: ReportRequest) -> str:
    """Bind all inputs, versions, filters and cutoff; no implicit latest or publication."""
    verify_manifest(manifest)
    if not isinstance(request, ReportRequest):
        _reject()
    request.__post_init__()
    payload = {
        "domain": "cardbi.report-snapshot.v1",
        "contract_version": CONTRACT_VERSION,
        "manifest_sha256": manifest.manifest_sha256,
        "request": _wire(request),
        "dependencies": _wire(manifest.dependencies),
    }
    return hashlib.sha256(_canonical(payload)).hexdigest()


@dataclass(frozen=True, slots=True)
class BuildIdentity(_Contract):
    snapshot_id: str
    report_id: str
    manifest_sha256: str
    request_sha256: str
    build_sequence: int

    def __post_init__(self) -> None:
        for value in (self.snapshot_id, self.manifest_sha256, self.request_sha256):
            _digest(value)
        _text(self.report_id, 64)
        _count(self.build_sequence, 1)


@dataclass(frozen=True, slots=True)
class BuildEvidence(_Contract):
    identity: BuildIdentity
    state: BuildState
    completed_stages: tuple[BuildStage, ...]
    stage_digests: tuple[str, ...]
    safe_failure_code: str | None

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        if not isinstance(self.identity, BuildIdentity):
            _reject()
        _enum(self.state, BuildState)
        _tuple_of(self.completed_stages, BuildStage)
        _tuple_of(self.stage_digests, str)
        for value in self.stage_digests:
            _digest(value)
        if self.completed_stages != tuple(BuildStage)[: len(self.completed_stages)] or len(
            self.completed_stages
        ) != len(self.stage_digests):
            _reject()
        if self.state is BuildState.PENDING and self.completed_stages:
            _reject()
        if self.state in (
            BuildState.VALIDATED,
            BuildState.FROZEN,
        ) and self.completed_stages != tuple(BuildStage):
            _reject(SafeCode.MISSING_EVIDENCE)
        if self.state is BuildState.FAILED:
            if self.safe_failure_code is None:
                _reject(SafeCode.MISSING_EVIDENCE)
            _codes((self.safe_failure_code,))
        elif self.safe_failure_code is not None:
            _reject()


@dataclass(frozen=True, slots=True)
class ValidationProof(_Contract):
    snapshot_id: str
    manifest_sha256: str
    layer_digests: tuple[str, ...]
    reconciliation_sha256: str
    passed: bool

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        for value in (self.snapshot_id, self.manifest_sha256, self.reconciliation_sha256):
            _digest(value)
        _tuple_of(self.layer_digests, str)
        if len(self.layer_digests) != 3:
            _reject(SafeCode.MISSING_EVIDENCE)
        for value in self.layer_digests:
            _digest(value)
        _bool(self.passed)


@dataclass(frozen=True, slots=True)
class FrozenSnapshot(_Contract):
    identity: BuildIdentity
    content_sha256: str
    model: ReportViewModel

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        if not isinstance(self.identity, BuildIdentity) or not isinstance(
            self.model, ReportViewModel
        ):
            _reject()
        # Historical BuildIdentity/ReportViewModel have no mode field. Local
        # reports bind their evidence and full request in this reserved dependency
        # namespace and must remain LocalReportEnvelope values. Do not add a wire
        # field or allow a valid content hash to strip the local assurance boundary.
        if any(item.kind.startswith("local:") for item in self.model.dependency_versions):
            _reject(SafeCode.UNQUALIFIED_INPUT)
        _digest(self.content_sha256)
        if (
            self.identity.snapshot_id != self.model.snapshot_id
            or self.identity.manifest_sha256 != self.model.manifest_sha256
            or self.identity.report_id != self.model.request.report_id
            or self.identity.request_sha256 != request_sha256(self.model.request)
        ):
            _reject(SafeCode.INPUT_MISMATCH)
        actual = hashlib.sha256(
            _canonical({"domain": "cardbi.report-content.v1", "model": _wire(self.model)})
        ).hexdigest()
        if self.content_sha256 != actual:
            _reject(SafeCode.DIGEST_MISMATCH)
        # Successful validation and production eligibility belong to the repository gate.


@dataclass(frozen=True, slots=True)
class PublicationExpectation(_Contract):
    snapshot_id: str | None
    revision: int

    def __post_init__(self) -> None:
        _count(self.revision)
        if self.snapshot_id is not None:
            _digest(self.snapshot_id)
            if self.revision == 0:
                _reject()
        elif self.revision != 0:
            _reject()


@dataclass(frozen=True, slots=True)
class PublicationResult(_Contract):
    report_id: str
    snapshot_id: str
    revision: int
    audit_sha256: str

    def __post_init__(self) -> None:
        _text(self.report_id, 64)
        _digest(self.snapshot_id)
        _count(self.revision, 1)
        _digest(self.audit_sha256)


@dataclass(frozen=True, slots=True)
class PublicationEvidence(_Contract):
    audit_result: PublicationResult | None
    current_pointer: PublicationExpectation
    frozen_content_sha256: str | None
    contradictory: bool

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        if self.audit_result is not None and not isinstance(self.audit_result, PublicationResult):
            _reject()
        if not isinstance(self.current_pointer, PublicationExpectation):
            _reject()
        if self.frozen_content_sha256 is not None:
            _digest(self.frozen_content_sha256)
        _bool(self.contradictory)
        if (
            self.audit_result is not None
            and self.frozen_content_sha256 is None
            and not self.contradictory
        ):
            _reject(SafeCode.MISSING_EVIDENCE)
        if (
            self.audit_result is not None
            and self.current_pointer.snapshot_id == self.audit_result.snapshot_id
            and self.current_pointer.revision != self.audit_result.revision
            and not self.contradictory
        ):
            _reject(SafeCode.PUBLICATION_CONFLICT)
        # A newer current pointer does not invalidate an exact historical publication audit.


@dataclass(frozen=True, slots=True)
class PublishedReport(_Contract):
    snapshot: FrozenSnapshot | None
    state: CapabilityState
    reason_codes: tuple[str, ...]

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _state(self.state, self.reason_codes)
        if self.state is CapabilityState.UNAVAILABLE:
            if self.snapshot is not None:
                _reject()
        elif not isinstance(self.snapshot, FrozenSnapshot):
            _reject(SafeCode.NOT_PUBLISHED)
