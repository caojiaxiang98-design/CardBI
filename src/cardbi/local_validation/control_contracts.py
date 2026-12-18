"""Closed control work and safe projections; structural validity grants no authority."""

from dataclasses import dataclass, field, fields
from datetime import date, datetime, timedelta
from enum import StrEnum
from hashlib import sha256
import json
from typing import Literal

from cardbi.contracts.report_input import DateWindow, SafeCode, SnapshotContractError, _digest, _utc
from cardbi.local_validation.api_models import decode_path_id
from cardbi.local_validation.contracts import (
    LocalAttemptState,
    LocalDimensionOption,
    LocalErrorCode,
    LocalInputReceipt,
    LocalJob,
    LocalJobState,
    LocalLaunchKey,
    LocalPlan,
    LocalPublicationReceipt,
    LocalReportEnvelope,
    LocalReportSpec,
    LocalPolicy,
    LocalRetryReason,
    LocalStage,
    _LocalContract,
    _invalid,
)


class ControlKind(StrEnum):
    PREVIEW = "preview"
    DIMENSIONS = "dimensions"
    RETRY_PREVIEW = "retry_preview"
    RECONCILE_LOCAL = "reconcile_local"
    RESUME_OFFLINE = "resume_offline"


class ControlState(StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"
    RECONCILED = "reconciled"
    UNKNOWN = "unknown"
    FAILED = "failed"
    EXPIRED = "expired"


class ControlTerminalState(StrEnum):
    COMPLETED = "completed"
    RECONCILED = "reconciled"
    UNKNOWN = "unknown"
    FAILED = "failed"
    EXPIRED = "expired"


class CoverageState(StrEnum):
    MISSING = "missing"
    COMMITTED = "committed"
    IN_FLIGHT = "in_flight"
    BLOCKED = "blocked"
    EXPIRED = "expired"


class UnitDisposition(StrEnum):
    REUSE_INPUT = "reuse_input"
    NEW_SOURCE = "new_source"
    RETRY_SOURCE = "retry_source"
    IN_FLIGHT = "in_flight"
    BLOCKED = "blocked"


def _bounded_spec(spec: LocalReportSpec) -> None:
    spec.__post_init__()
    if len(spec.launch_keys) > 14 or len({k.business_date for k in spec.launch_keys}) > 7:
        _invalid(SafeCode.LIMIT_EXCEEDED)
    for name in (
        "payment_channel_ids",
        "owning_channel_ids",
        "currencies",
        "card_types",
        "payment_type_ids",
        "three_ds_tags",
    ):
        if len(getattr(spec.filters, name)) > 100:
            _invalid(SafeCode.LIMIT_EXCEEDED)
    if len(spec.merchant_keys) > 100:
        _invalid(SafeCode.LIMIT_EXCEEDED)
    if spec.filters.transaction_types:
        _invalid(SafeCode.UNKNOWN_DIMENSION)


@dataclass(frozen=True, slots=True, repr=False)
class _ControlContract(_LocalContract):
    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        for item in fields(self):
            value = getattr(self, item.name)
            if value is not None and (item.name.endswith("_id") or item.name == "target_id"):
                decode_path_id(value)
            if isinstance(value, LocalReportSpec):
                _bounded_spec(value)


@dataclass(frozen=True, slots=True, repr=False)
class LocalPage[T]:
    items: tuple[T, ...]
    limit: int
    offset: int
    has_more: bool

    def __post_init__(self) -> None:
        if (
            type(self.items) is not tuple
            or type(self.limit) is not int
            or type(self.offset) is not int
            or type(self.has_more) is not bool
            or not 1 <= self.limit <= 100
            or not 0 <= self.offset <= 1_000_000
            or len(self.items) > self.limit
        ):
            _invalid(SafeCode.LIMIT_EXCEEDED)


@dataclass(frozen=True, slots=True, repr=False)
class PreviewPayload(_ControlContract):
    spec: LocalReportSpec
    kind: ControlKind = field(default=ControlKind.PREVIEW, init=False)


@dataclass(frozen=True, slots=True, repr=False)
class DimensionsPayload(_ControlContract):
    plan_id: str
    spec: LocalReportSpec
    kind: ControlKind = field(default=ControlKind.DIMENSIONS, init=False)


@dataclass(frozen=True, slots=True, repr=False)
class RetryPayload(_ControlContract):
    attempt_id: str
    reason: LocalRetryReason
    remote_risk_accepted: bool
    kind: ControlKind = field(default=ControlKind.RETRY_PREVIEW, init=False)


@dataclass(frozen=True, slots=True, repr=False)
class ReconcilePayload(_ControlContract):
    attempt_id: str
    kind: ControlKind = field(default=ControlKind.RECONCILE_LOCAL, init=False)


@dataclass(frozen=True, slots=True, repr=False)
class ResumePayload(_ControlContract):
    job_id: str
    kind: ControlKind = field(default=ControlKind.RESUME_OFFLINE, init=False)


LocalControlPayload = (
    PreviewPayload | DimensionsPayload | RetryPayload | ReconcilePayload | ResumePayload
)


@dataclass(frozen=True, slots=True, repr=False)
class LocalControlWork(_ControlContract):
    request_id: str
    actor_ref: str
    payload: LocalControlPayload
    created_at_utc: datetime
    expires_at_utc: datetime

    def __post_init__(self) -> None:
        _ControlContract.__post_init__(self)
        if type(self.payload) not in (
            PreviewPayload,
            DimensionsPayload,
            RetryPayload,
            ReconcilePayload,
            ResumePayload,
        ):
            _invalid()
        if not timedelta(0) < self.expires_at_utc - self.created_at_utc <= timedelta(seconds=600):
            _invalid(SafeCode.LIMIT_EXCEEDED)


@dataclass(frozen=True, slots=True, repr=False)
class LocalControlClaim(_ControlContract):
    request_id: str
    claim_event_id: str
    worker_id: str
    lease_expires_at_utc: datetime


@dataclass(frozen=True, slots=True, repr=False)
class LocalControlStatus(_ControlContract):
    request_id: str
    kind: ControlKind
    state: ControlState
    target_id: str | None
    plan_id: str | None
    job_id: str | None
    safe_error: LocalErrorCode | None
    created_at_utc: datetime
    expires_at_utc: datetime
    completion_recorded: bool


@dataclass(frozen=True, slots=True, repr=False)
class LocalCoverageUnit(_ControlContract):
    key: LocalLaunchKey
    receipt: LocalInputReceipt | None
    attempt_id: str | None
    job_id: str | None
    state: CoverageState


@dataclass(frozen=True, slots=True, repr=False)
class LocalCoverage(_ControlContract):
    units: tuple[LocalCoverageUnit, ...]
    generation: str
    checked_at_utc: datetime


@dataclass(frozen=True, slots=True, repr=False)
class LocalCoveragePreview(_ControlContract):
    key: LocalLaunchKey
    state: CoverageState
    input_version_id: str | None
    attempt_id: str | None
    job_id: str | None


@dataclass(frozen=True, slots=True, repr=False)
class LocalCoverageReply(_ControlContract):
    units: tuple[LocalCoveragePreview, ...]
    generation: str
    checked_at_utc: datetime
    correlation_id: str


@dataclass(frozen=True, slots=True, repr=False)
class LocalUnitPreview(_ControlContract):
    unit_id: str
    key: LocalLaunchKey
    disposition: UnitDisposition
    input_version_id: str | None
    prior_attempt_id: str | None
    existing_job_id: str | None
    safe_error: LocalErrorCode | None


@dataclass(frozen=True, slots=True, repr=False)
class LocalPlanReply(_ControlContract):
    request_id: str
    plan_id: str
    digest: str
    spec: LocalReportSpec
    units: tuple[LocalUnitPreview, ...]
    timeout_seconds: int
    source_unit_count: int
    created_at_utc: datetime
    expires_at_utc: datetime
    correlation_id: str

    def __post_init__(self) -> None:
        _ControlContract.__post_init__(self)
        _digest(self.digest)


@dataclass(frozen=True, slots=True, repr=False)
class LocalJobAccepted(_ControlContract):
    job_id: str
    state: LocalJobState
    stage: LocalStage
    correlation_id: str


@dataclass(frozen=True, slots=True, repr=False)
class LocalDimensionsResult:
    request_id: str
    plan_id: str
    result_plan_id: str
    input_version_ids: tuple[str, ...]
    options: LocalPage[LocalDimensionOption]
    covered_units: tuple[LocalLaunchKey, ...]
    complete: bool
    checked_at_utc: datetime
    expires_at_utc: datetime

    def __post_init__(self) -> None:
        for value in (self.request_id, self.plan_id, self.result_plan_id):
            decode_path_id(value)
        if type(self.input_version_ids) is not tuple or type(self.covered_units) is not tuple:
            _invalid(SafeCode.MUTABLE_VALUE)
        if len(self.input_version_ids) > 14 or len(self.covered_units) > 14:
            _invalid(SafeCode.LIMIT_EXCEEDED)
        for identity in self.input_version_ids:
            decode_path_id(identity)
        for unit in self.covered_units:
            if not isinstance(unit, LocalLaunchKey):
                _invalid()
            unit.__post_init__()
        if type(self.complete) is not bool or not isinstance(self.options, LocalPage):
            _invalid()
        self.options.__post_init__()
        for option in self.options.items:
            if not isinstance(option, LocalDimensionOption):
                _invalid()
            option.__post_init__()
        _utc(self.checked_at_utc)
        _utc(self.expires_at_utc)
        if self.expires_at_utc <= self.checked_at_utc:
            _invalid(SafeCode.INVALID_TIME)


@dataclass(frozen=True, slots=True, repr=False)
class LocalDimensionsReply(LocalDimensionsResult):
    correlation_id: str

    def __post_init__(self) -> None:
        LocalDimensionsResult.__post_init__(self)
        decode_path_id(self.correlation_id)


@dataclass(frozen=True, slots=True, repr=False)
class LocalControlReply(_ControlContract):
    control: LocalControlStatus
    correlation_id: str


@dataclass(frozen=True, slots=True, repr=False)
class LocalPendingReply:
    code: Literal["CONTROL_PENDING"]
    correlation_id: str
    request_id: str
    control: LocalControlStatus

    def __post_init__(self) -> None:
        if self.code != "CONTROL_PENDING":
            _invalid()
        decode_path_id(self.request_id)
        decode_path_id(self.correlation_id)
        if not isinstance(self.control, LocalControlStatus):
            _invalid()
        self.control.__post_init__()
        if (
            self.request_id != self.control.request_id
            or self.control.state not in (ControlState.QUEUED, ControlState.PROCESSING)
            or self.control.completion_recorded
        ):
            _invalid()


@dataclass(frozen=True, slots=True, repr=False)
class LocalJobSummary(_ControlContract):
    job_id: str
    plan_id: str
    state: LocalJobState
    stage: LocalStage
    created_at_utc: datetime
    window: DateWindow
    comparison_window: DateWindow | None
    institution_ids: tuple[str, ...]
    report_only: bool
    cancel_requested: bool
    safe_error: LocalErrorCode | None
    snapshot_id: str | None


@dataclass(frozen=True, slots=True, repr=False)
class LocalPublishedReport(_ControlContract):
    envelope: LocalReportEnvelope
    receipt: LocalPublicationReceipt


@dataclass(frozen=True, slots=True, repr=False)
class LocalQueuedPreflight(_ControlContract):
    """Worker-only observation, never authorization or permission to launch."""

    job: LocalJob
    plan: LocalPlan
    coverage_state_sha256: str

    def __post_init__(self) -> None:
        _ControlContract.__post_init__(self)
        self.job.__post_init__()
        self.plan.__post_init__()
        decode_path_id(self.job.job_id)
        decode_path_id(self.plan.plan_id)
        if (
            self.job.plan_id != self.plan.plan_id
            or self.job.actor_ref != self.plan.actor_ref
            or self.job.request != self.plan.request
            or self.job.policy != self.plan.policy
            or tuple(
                (u.unit_id, u.reuse_key, u.sequence, u.input_receipt, u.prior_attempt_id)
                for u in self.job.units
            )
            != tuple(
                (u.unit_id, u.reuse_key, u.sequence, u.input_receipt, u.prior_attempt_id)
                for u in self.plan.units
            )
            or self.job.state is not LocalJobState.QUEUED
            or self.job.stage is not LocalStage.PREFLIGHT
            or any(unit.attempt is not None for unit in self.plan.units)
        ):
            _invalid(SafeCode.INPUT_MISMATCH)
        for unit in self.job.units:
            attempt = unit.attempt
            if attempt is None:
                continue
            attempt.__post_init__()
            if (
                unit.input_receipt is not None
                or attempt.job_id != self.job.job_id
                or attempt.reuse_key != unit.reuse_key
                or attempt.state is not LocalAttemptState.PLANNED
                or attempt.reserved_at_utc is not None
                or attempt.confirmed_by != self.job.actor_ref
                or attempt.timeout_seconds != self.job.policy.timeout_seconds
                or attempt.prior_attempt_id != unit.prior_attempt_id
            ):
                _invalid(SafeCode.INPUT_MISMATCH)


@dataclass(frozen=True, slots=True, repr=False)
class LocalReportPointerCandidate(_ControlContract):
    """Internal CAS/reuse candidate only; a revision grants no publication authority."""

    snapshot_id: str | None
    revision: int

    def __post_init__(self) -> None:
        _ControlContract.__post_init__(self)
        if self.revision == 0 and self.snapshot_id is not None:
            _invalid(SafeCode.INPUT_MISMATCH)


def _policy_value(value: object) -> object:
    if isinstance(value, StrEnum):
        return value.value
    if type(value) in (str, int, bool):
        return value
    if type(value) is date:
        return value.isoformat()
    if isinstance(value, DateWindow):
        return {"start": value.start.isoformat(), "end": value.end.isoformat()}
    if type(value) is tuple:
        return [_policy_value(item) for item in value]
    raise SnapshotContractError(SafeCode.INVALID_CONTRACT)


def local_control_policy_sha256(policy: LocalPolicy) -> str:
    """Internal stamp: domain + LF + canonical UTF-8 JSON over every policy field."""
    if type(policy) is not LocalPolicy:
        _invalid()
    policy.__post_init__()
    payload = {item.name: _policy_value(getattr(policy, item.name)) for item in fields(policy)}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(b"cardbi.local-control-policy.v1\n" + encoded.encode("utf-8")).hexdigest()
