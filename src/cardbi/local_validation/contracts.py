"""Frozen local identities and evidence. No source, storage or credential access.

DTO validity is structural evidence only, never proof of a durable commit, process
cleanup, authorization or source completeness. Adapters must verify those facts.
"""

from dataclasses import dataclass, field, fields
from datetime import date, datetime, timedelta
from enum import StrEnum
from types import UnionType
from typing import get_args, get_origin, get_type_hints

from cardbi.contracts.report_facts import FixedInputRow, InputEvidence
from cardbi.contracts.report_input import (
    BuildMode,
    DateWindow,
    DependencyVersion,
    SafeCode,
    SnapshotContractError,
    _count,
    _digest,
    _immutable,
    _text,
    _utc,
)
from cardbi.contracts.report_metrics import ReportFilters
from cardbi.contracts.report_models import ReportViewModel

LOCAL_REPORT_INPUT_VERSION = "cardbi.local-report-input.v1"
LOCAL_SOURCE_VERSION = "cardbi.local-source.v1"
LOCAL_INSTITUTIONS = ("100570000001", "101590000109")


def _invalid(code: SafeCode = SafeCode.INVALID_CONTRACT) -> None:
    raise SnapshotContractError(code)


def _typed(value: object, annotation: object) -> None:
    origin = get_origin(annotation)
    arguments = get_args(annotation)
    if origin is UnionType:
        for choice in arguments:
            try:
                _typed(value, choice)
            except SnapshotContractError:
                continue
            return
        _invalid()
    elif origin is tuple:
        if type(value) is not tuple:
            _invalid(SafeCode.MUTABLE_VALUE)
        assert isinstance(value, tuple)
        for item in value:
            _typed(item, arguments[0])
    elif annotation is type(None):
        if value is not None:
            _invalid()
    elif annotation in (str, int, bool, date):
        if type(value) is not annotation:
            _invalid()
        if annotation is str:
            _text(value)
    elif annotation is datetime:
        _utc(value)
    elif not isinstance(annotation, type) or not isinstance(value, annotation):
        _invalid()


def _annotations(cls: type[object]) -> dict[str, object]:
    return get_type_hints(cls)


class _LocalContract:
    __slots__ = ()

    def __post_init__(self) -> None:
        _immutable(self)
        annotations = _annotations(type(self))
        for item in fields(self):  # type: ignore[arg-type]
            value = getattr(self, item.name)
            _typed(value, annotations[item.name])
            if value is None:
                continue
            if item.name.endswith("_sha256"):
                _digest(value)
            elif type(value) is int and item.name != "exit_code":
                _count(value)


@dataclass(frozen=True, slots=True, repr=False)
class LocalPolicy(_LocalContract):
    """Only timeout is server configurable; browser requests never carry policy."""

    timeout_seconds: int = 1800
    version: str = field(default="cardbi.local-policy.v1", init=False)
    mode: BuildMode = field(default=BuildMode.LOCAL_NONFORMAL, init=False)
    account_key: str = field(default="cardbi-v220", init=False)
    formal_enabled: bool = field(default=False, init=False)
    listen_host: str = field(default="127.0.0.1", init=False)
    listen_port: int = field(default=8091, init=False)
    source: str = field(default="card_order2.v1", init=False)
    institution_ids: tuple[str, ...] = field(default=LOCAL_INSTITUTIONS, init=False)
    source_timezone: str = field(default="Asia/Shanghai", init=False)
    limit: int = field(default=0, init=False)
    max_days: int = field(default=7, init=False)
    max_units: int = field(default=14, init=False)
    frozen_window: DateWindow = field(
        default=DateWindow(date(2026, 8, 1), date(2026, 8, 7)), init=False
    )
    source_concurrency: int = field(default=1, init=False)
    launch_budget_per_confirmation: int = field(default=1, init=False)
    automatic_source_retries: int = field(default=0, init=False)
    min_timeout_seconds: int = field(default=60, init=False)
    max_timeout_seconds: int = field(default=3600, init=False)
    heartbeat_seconds: int = field(default=5, init=False)
    lease_seconds: int = field(default=30, init=False)
    preview_ttl_seconds: int = field(default=600, init=False)
    queue_limit: int = field(default=20, init=False)
    max_source_bytes: int = field(default=256 * 1024**2, init=False)
    max_storage_bytes: int = field(default=10 * 1024**3, init=False)
    max_html_bytes: int = field(default=20 * 1024**2, init=False)
    data_retention_days: int = field(default=30, init=False)
    metadata_retention_days: int = field(default=180, init=False)
    backup_retention_days: int = field(default=30, init=False)
    preserve_launch_tombstones: bool = field(default=True, init=False)
    session_idle_seconds: int = field(default=1800, init=False)
    session_max_seconds: int = field(default=28800, init=False)
    poll_seconds: int = field(default=3, init=False)
    hidden_poll_seconds: int = field(default=15, init=False)
    max_page_size: int = field(default=100, init=False)
    export_formats: tuple[str, ...] = field(default=("html",), init=False)
    scheduling_enabled: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        if not self.min_timeout_seconds <= self.timeout_seconds <= self.max_timeout_seconds:
            _invalid(SafeCode.LIMIT_EXCEEDED)


@dataclass(frozen=True, slots=True, repr=False)
class LocalMerchantKey(_LocalContract):
    institution_id: str
    merchant_id: str

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        if self.merchant_id == "unknown":
            _invalid(SafeCode.UNKNOWN_DIMENSION)


@dataclass(frozen=True, slots=True, repr=False)
class LocalLaunchKey(_LocalContract):
    """Budget/tombstone identity deliberately excludes bindings and artifacts."""

    mode: BuildMode
    source: str
    institution_id: str
    business_date: date

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        if self.mode is not BuildMode.LOCAL_NONFORMAL or self.source != "card_order2.v1":
            _invalid()
        if self.institution_id not in LOCAL_INSTITUTIONS:
            _invalid(SafeCode.UNAUTHORIZED)


@dataclass(frozen=True, slots=True, repr=False)
class LocalReuseKey(_LocalContract):
    launch_key: LocalLaunchKey
    binding_generation: str
    artifact_sha256: str
    capability_sha256: str
    parser_version: str
    dedup_version: str


@dataclass(frozen=True, slots=True, repr=False)
class LocalReportSpec(_LocalContract):
    window: DateWindow
    comparison_window: DateWindow | None
    institution_ids: tuple[str, ...]
    filters: ReportFilters
    merchant_keys: tuple[LocalMerchantKey, ...] = ()

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        institutions = tuple(sorted(set(self.institution_ids)))
        if not institutions or self.filters.window != self.window:
            _invalid(SafeCode.INVALID_WINDOW)
        if institutions != self.filters.institution_ids:
            _invalid(SafeCode.INPUT_MISMATCH)
        if self.filters.merchant_ids:
            _invalid(SafeCode.UNKNOWN_DIMENSION)
        if any(key.institution_id not in institutions for key in self.merchant_keys):
            _invalid(SafeCode.UNAUTHORIZED)
        object.__setattr__(self, "institution_ids", institutions)
        object.__setattr__(
            self,
            "merchant_keys",
            tuple(sorted(set(self.merchant_keys), key=lambda k: (k.institution_id, k.merchant_id))),
        )

    @property
    def launch_keys(self) -> tuple[LocalLaunchKey, ...]:
        days: set[date] = set()
        for window in (self.window, self.comparison_window):
            if window is not None:
                # Reject oversized scopes without allocating an unbounded calendar.
                if (window.end - window.start).days >= 7:
                    _invalid(SafeCode.LIMIT_EXCEEDED)
                days.update(
                    window.start + timedelta(days=i)
                    for i in range((window.end - window.start).days + 1)
                )
        return tuple(
            LocalLaunchKey(BuildMode.LOCAL_NONFORMAL, "card_order2.v1", institution, day)
            for day in sorted(days)
            for institution in self.institution_ids
        )


class LocalRetryReason(StrEnum):
    ACCOUNT_CONFIRMED = "ACCOUNT_CONFIRMED"
    TIMEOUT_POLICY_CHANGED = "TIMEOUT_POLICY_CHANGED"
    OPERATOR_REVIEWED = "OPERATOR_REVIEWED"


class LocalJobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class LocalStage(StrEnum):
    PREFLIGHT = "preflight"
    COLLECTING = "collecting"
    VALIDATING = "validating"
    INPUT_COMMITTING = "input_committing"
    BUILDING = "building"
    RECONCILING = "reconciling"
    PUBLISHING = "publishing"


class LocalAttemptState(StrEnum):
    PLANNED = "planned"
    LAUNCH_RESERVED = "launch_reserved"
    CHILD_CONTAINED = "child_contained"
    LAUNCHED = "launched"
    EXTRACTED = "extracted"
    VALIDATED = "validated"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class LocalLaunchKind(StrEnum):
    RESERVED = "reserved"
    CONTAINED = "contained"
    RESUMED = "resumed"
    CLEANUP = "cleanup"


class LocalErrorCode(StrEnum):
    UNAUTHORIZED = "UNAUTHORIZED"
    AUTHENTICATION_REQUIRED = "AUTHENTICATION_REQUIRED"
    FORMAL_COLLECTION_DISABLED = "FORMAL_COLLECTION_DISABLED"
    DIMENSIONS_NOT_READY = "DIMENSIONS_NOT_READY"
    TIMEOUT = "TIMEOUT"
    CLEANUP_UNKNOWN = "CLEANUP_UNKNOWN"
    SOURCE_INCOMPLETE = "SOURCE_INCOMPLETE"
    SCHEMA_DRIFT = "SCHEMA_DRIFT"
    QUALITY_FAILED = "QUALITY_FAILED"
    COMMIT_UNKNOWN = "COMMIT_UNKNOWN"
    CANCELLED = "CANCELLED"
    LEASE_LOST = "LEASE_LOST"
    SOURCE_FAILED = "SOURCE_FAILED"
    PLAN_EXPIRED = "PLAN_EXPIRED"
    PLAN_STALE = "PLAN_STALE"
    RETRY_CONFIRMATION_REQUIRED = "RETRY_CONFIRMATION_REQUIRED"
    LIMIT_EXCEEDED = "LIMIT_EXCEEDED"


@dataclass(frozen=True, slots=True, repr=False)
class LocalCleanupProof(_LocalContract):
    attempt_id: str
    checked_at_utc: datetime
    active_process_count: int | None
    containment_verified: bool
    remote_effect_unknown: bool
    evidence_sha256: str


@dataclass(frozen=True, slots=True, repr=False)
class LocalRetryConfirmation(_LocalContract):
    ticket_id: str
    prior_attempt_id: str
    plan_id: str
    actor_ref: str
    reason: LocalRetryReason
    cleanup: LocalCleanupProof
    remote_risk_accepted: bool
    expires_at_utc: datetime


@dataclass(frozen=True, slots=True, repr=False)
class LocalAttempt(_LocalContract):
    attempt_id: str
    job_id: str
    reuse_key: LocalReuseKey
    ordinal: int
    state: LocalAttemptState
    timeout_seconds: int
    confirmed_by: str
    confirmed_at_utc: datetime
    prior_attempt_id: str | None = None
    retry_confirmation: LocalRetryConfirmation | None = None
    reserved_at_utc: datetime | None = None
    cleanup: LocalCleanupProof | None = None


@dataclass(frozen=True, slots=True, repr=False)
class LocalInputReceipt(_LocalContract):
    receipt_id: str
    input_version_id: str
    attempt_id: str
    reuse_key: LocalReuseKey
    raw_sha256: str
    accepted_content_sha256: str
    member_sha256: str
    committed_at_utc: datetime
    raw_count: int
    accepted_count: int
    duplicate_count: int


@dataclass(frozen=True, slots=True, repr=False)
class LocalUnit(_LocalContract):
    unit_id: str
    reuse_key: LocalReuseKey
    sequence: int
    input_receipt: LocalInputReceipt | None = None
    attempt: LocalAttempt | None = None
    prior_attempt_id: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class LocalPlan(_LocalContract):
    plan_id: str
    actor_ref: str
    request: LocalReportSpec
    request_sha256: str
    coverage_generation: str
    binding_generation: str
    artifact_sha256: str
    capability_sha256: str
    policy: LocalPolicy
    units: tuple[LocalUnit, ...]
    created_at_utc: datetime
    expires_at_utc: datetime
    plan_sha256: str
    retry_confirmations: tuple[LocalRetryConfirmation, ...] = ()


@dataclass(frozen=True, slots=True, repr=False)
class LocalJob(_LocalContract):
    job_id: str
    plan_id: str
    actor_ref: str
    request: LocalReportSpec
    policy: LocalPolicy
    state: LocalJobState
    stage: LocalStage
    units: tuple[LocalUnit, ...]
    created_at_utc: datetime
    cancel_requested: bool = False
    owner_token: str | None = None
    worker_id: str | None = None
    fencing_token: int = 0
    lease_expires_at_utc: datetime | None = None
    safe_error: LocalErrorCode | None = None
    snapshot_id: str | None = None
    publication_receipt_id: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class LocalLaunchEvent(_LocalContract):
    event_id: str
    attempt_id: str
    kind: LocalLaunchKind
    occurred_at_utc: datetime
    evidence_sha256: str
    process_identity_sha256: str | None = None
    cleanup: LocalCleanupProof | None = None


@dataclass(frozen=True, slots=True, repr=False)
class LocalTransition(_LocalContract):
    expected_state: LocalJobState
    expected_stage: LocalStage
    state: LocalJobState
    stage: LocalStage
    occurred_at_utc: datetime
    fencing_token: int
    safe_error: LocalErrorCode | None = None
    snapshot_id: str | None = None
    publication_receipt_id: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class LocalRunContext(_LocalContract):
    owner_token: str
    fencing_token: int
    correlation_id: str
    deadline_utc: datetime
    policy: LocalPolicy


@dataclass(frozen=True, slots=True, repr=False)
class LocalSourceEvidence(_LocalContract):
    attempt_id: str
    reuse_key: LocalReuseKey
    state: LocalAttemptState
    started_at_utc: datetime
    finished_at_utc: datetime
    launch_event_sha256: str
    response_sha256: str | None
    raw_sha256: str | None
    raw_size_bytes: int | None
    authoritative_count: int | None
    cleanup: LocalCleanupProof
    exit_code: int | None
    timed_out: bool
    cancel_requested: bool
    safe_error: LocalErrorCode | None
    contract_version: str = field(default=LOCAL_SOURCE_VERSION, init=False)


@dataclass(frozen=True, slots=True, repr=False)
class LocalValidatedBatch(_LocalContract):
    evidence: LocalSourceEvidence
    input_evidence: InputEvidence
    rows: tuple[FixedInputRow, ...]
    member_sha256: str


@dataclass(frozen=True, slots=True, repr=False)
class LocalDimensionScope(_LocalContract):
    request: LocalReportSpec
    receipts: tuple[LocalInputReceipt, ...]


class LocalDimension(StrEnum):
    PAYMENT_CHANNEL = "payment_channel_id"
    OWNING_CHANNEL = "owning_channel_id"
    MERCHANT = "merchant"
    CURRENCY = "currency"
    CARD_TYPE = "card_type"
    PAYMENT_TYPE = "payment_type_id"
    THREE_DS = "three_ds_tag"


@dataclass(frozen=True, slots=True, repr=False)
class LocalDimensionOption(_LocalContract):
    dimension: LocalDimension
    value: str
    merchant_key: LocalMerchantKey | None = None


@dataclass(frozen=True, slots=True, repr=False)
class LocalDimensionOptions(_LocalContract):
    scope: LocalDimensionScope
    options: tuple[LocalDimensionOption, ...]
    covered_units: tuple[LocalLaunchKey, ...]
    complete: bool


@dataclass(frozen=True, slots=True, repr=False)
class LocalReportProvenance(_LocalContract):
    receipts: tuple[LocalInputReceipt, ...]
    dependencies: tuple[DependencyVersion, ...]
    generated_at_utc: datetime
    source_time_interpretation: str = field(default="Asia/Shanghai", init=False)
    qualification_proven: bool = field(default=False, init=False)


@dataclass(frozen=True, slots=True, repr=False)
class LocalReportEnvelope(_LocalContract):
    mode: BuildMode
    snapshot_id: str
    request: LocalReportSpec
    model: ReportViewModel
    provenance: LocalReportProvenance
    contract_version: str = field(default=LOCAL_REPORT_INPUT_VERSION, init=False)

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        if self.mode is not BuildMode.LOCAL_NONFORMAL:
            _invalid()
        if self.snapshot_id != self.model.snapshot_id:
            _invalid(SafeCode.INPUT_MISMATCH)
        if (
            self.request.window != self.model.request.window
            or self.request.comparison_window != self.model.request.comparison_window
            or self.request.filters != self.model.request.filters
        ):
            _invalid(SafeCode.INPUT_MISMATCH)


@dataclass(frozen=True, slots=True, repr=False)
class LocalPublicationReceipt(_LocalContract):
    receipt_id: str
    snapshot_id: str
    report_id: str
    revision: int
    content_sha256: str
    published_at_utc: datetime
