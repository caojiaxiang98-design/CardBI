"""Private durable collection DTOs. Structure alone never attests readiness."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256

from cardbi.contracts.access import ApplicationRole, Principal
from cardbi.contracts.report_input import _canonical, _digest, _text, _utc
from cardbi.contracts.report_metrics import ReportFilters
from cardbi.local_validation.contracts import (
    LOCAL_INSTITUTIONS,
    LocalErrorCode,
    LocalReportSpec,
    _LocalContract,
)
from cardbi.local_validation.repository import _fail
from .contracts import CollectionSpec, CollectionState, CollectionStatus
from .publication_contracts import scope_digest
from .serialization import to_json


def authorize(actor: Principal, institutions: tuple[str, ...]) -> None:
    if type(actor) is not Principal:
        _fail(LocalErrorCode.UNAUTHORIZED, 403)
    actor.__post_init__()
    if actor.role is not ApplicationRole.ADMINISTRATOR or not set(institutions) <= set(
        actor.institution_ids
    ):
        _fail(LocalErrorCode.UNAUTHORIZED, 403)


def payload_digest(spec: CollectionSpec) -> str:
    if type(spec) is not CollectionSpec:
        _fail()
    return sha256(to_json(spec)).hexdigest()


def phase_key(request_id: str, phase: str) -> str:
    _text(request_id, 64)
    if phase not in ("preview", "confirm", "build"):
        _fail()
    return sha256(_canonical(("cardbi.collection-phase.v1", request_id, phase))).hexdigest()


def local_spec(spec: CollectionSpec) -> LocalReportSpec:
    payload_digest(spec)
    return LocalReportSpec(
        spec.scope.window,
        None,
        spec.scope.institution_ids,
        ReportFilters(
            spec.scope.window, spec.scope.institution_ids, (), (), (), (), (), (), (), ()
        ),
    )


@dataclass(frozen=True, slots=True, repr=False)
class HealthBinding(_LocalContract):
    worker_ref: str
    binding_generation: str
    binding_sha256: str
    schema_sha256: str
    grants_sha256: str
    artifact_sha256: str
    capability_sha256: str
    policy_sha256: str
    institution_ids: tuple[str, ...]
    source: str = "card_order2.v1"
    account_key: str = "cardbi-v220"

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        _text(self.worker_ref, 128)
        _text(self.binding_generation, 128)
        if (
            self.source != "card_order2.v1"
            or self.account_key != "cardbi-v220"
            or not self.institution_ids
            or tuple(sorted(set(self.institution_ids))) != self.institution_ids
            or not set(self.institution_ids) <= set(LOCAL_INSTITUTIONS)
        ):
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)

    @property
    def generation_sha256(self) -> str:
        return sha256(
            _canonical(
                (
                    "cardbi.collection-health.v1",
                    self.worker_ref,
                    self.binding_generation,
                    self.binding_sha256,
                    self.schema_sha256,
                    self.grants_sha256,
                    self.artifact_sha256,
                    self.capability_sha256,
                    self.policy_sha256,
                    self.institution_ids,
                    self.source,
                    self.account_key,
                )
            )
        ).hexdigest()

    @property
    def health_id(self) -> str:
        return self.generation_sha256


@dataclass(frozen=True, slots=True, repr=False)
class VerifiedBinding(_LocalContract):
    binding: HealthBinding
    verified_at: datetime

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        self.binding.__post_init__()
        _utc(self.verified_at)


@dataclass(frozen=True, slots=True, repr=False)
class HealthRecord(_LocalContract):
    binding: HealthBinding
    verified_at: datetime
    heartbeat_at: datetime
    expires_at: datetime
    ready: bool
    safe_error: LocalErrorCode | None
    observed_cli_version: str | None = None

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        self.binding.__post_init__()
        if (
            not self.verified_at <= self.heartbeat_at < self.expires_at
            or self.expires_at - self.heartbeat_at > timedelta(seconds=15)
            or self.ready != (self.safe_error is None)
        ):
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)


@dataclass(frozen=True, slots=True, repr=False)
class CollectionRecord(_LocalContract):
    request_id: str
    actor_ref: str
    spec: CollectionSpec
    key_sha256: str
    payload_sha256: str
    scope_sha256: str
    submitted_at: datetime
    consent_expires_at: datetime
    binding: HealthBinding
    state: CollectionState
    correlation_id: str
    control_id: str | None = None
    plan_id: str | None = None
    job_id: str | None = None
    build_id: str | None = None
    snapshot_id: str | None = None
    safe_error: LocalErrorCode | None = None
    owner: str | None = None
    fence: int = 0
    lease_expires_at: datetime | None = None
    receipt_id: str | None = None
    receipt_sha256: str | None = None

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        self.binding.__post_init__()
        _text(self.request_id, 64)
        _text(self.actor_ref, 128)
        if (
            self.payload_sha256 != payload_digest(self.spec)
            or self.scope_sha256 != scope_digest(self.spec.scope)
            or self.consent_expires_at - self.submitted_at != timedelta(seconds=600)
            or not set(self.spec.scope.institution_ids) <= set(self.binding.institution_ids)
            or (self.owner is None) != (self.lease_expires_at is None)
            or (self.receipt_id is None) != (self.receipt_sha256 is None)
        ):
            _fail(LocalErrorCode.SCHEMA_DRIFT)
        if self.snapshot_id is not None:
            _digest(self.snapshot_id)

    def status(self) -> CollectionStatus:
        self.__post_init__()
        return CollectionStatus(
            self.request_id,
            self.state,
            self.submitted_at,
            self.consent_expires_at,
            self.plan_id,
            self.job_id,
            self.snapshot_id,
            self.safe_error,
        )


@dataclass(frozen=True, slots=True, repr=False)
class CollectionClaim(_LocalContract):
    record: CollectionRecord
    owner: str
    fence: int

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        self.record.__post_init__()
        if self.fence < 1 or self.owner != self.record.owner or self.fence != self.record.fence:
            _fail(LocalErrorCode.LEASE_LOST)
