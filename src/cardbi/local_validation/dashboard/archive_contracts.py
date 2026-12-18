"""Closed archive records. Typed values are never publication/artifact authority."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256

from cardbi.contracts.access import Principal
from cardbi.contracts.report_input import SafeCode, _count, _digest, _reject, _text, _utc
from cardbi.local_validation.contracts import LocalErrorCode, _LocalContract
from cardbi.local_validation.report_artifacts import LocalReportArtifactMetadata
from .contracts import DashboardQuery, query_sha256
from .dataset_contracts import content_digest

STATES = ("queued", "building", "ready", "failed", "expired", "unknown")


class ArchiveCommitUnknown(Exception):
    """Recover original durable identity; never automatically resubmit."""


def authorize(actor: Principal, query: DashboardQuery, owner: str | None = None) -> None:
    if type(actor) is not Principal or type(query) is not DashboardQuery:
        _reject()
    actor.__post_init__()
    try:
        query_sha256(query)
    except UnicodeError:
        _reject(SafeCode.INVALID_ID)
    if (owner is not None and actor.actor_ref != owner) or not set(
        query.selection.scope.institution_ids
    ) <= set(actor.institution_ids):
        _reject(SafeCode.UNAUTHORIZED)


@dataclass(frozen=True, slots=True, repr=False)
class RenderSpec(_LocalContract):
    renderer_version: str
    css_version: str
    template_sha256: str
    css_sha256: str
    chart_sha256: str

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        _text(self.renderer_version, 64)
        _text(self.css_version, 64)


def payload_digest(query: DashboardQuery, dataset_sha256: str, spec: RenderSpec) -> str:
    return content_digest(
        "cardbi.dashboard-archive-request.v1", (query_sha256(query), dataset_sha256, spec)
    )


def archive_identity(actor: str, key: str) -> tuple[str, str]:
    _text(key, 128)
    try:
        key_hash = sha256(key.encode("utf-8")).hexdigest()
        return content_digest("cardbi.dashboard-archive-id.v1", (actor, key_hash)), key_hash
    except UnicodeError:
        _reject(SafeCode.INVALID_ID)


@dataclass(frozen=True, slots=True, repr=False)
class ArchiveReceiptRef(_LocalContract):
    artifact_id: str
    content_sha256: str

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        _digest(self.artifact_id)
        _digest(self.content_sha256)


@dataclass(frozen=True, slots=True, repr=False)
class ArchiveRecord:
    archive_id: str
    actor_ref: str
    key_sha256: str
    query: DashboardQuery
    dataset_sha256: str
    render_spec: RenderSpec
    created_at_utc: datetime
    expires_at_utc: datetime
    state: str = "queued"
    owner: str | None = None
    fence: int = 0
    lease_expires_at: datetime | None = None
    view_sha256: str | None = None
    html: LocalReportArtifactMetadata | None = None
    receipt: ArchiveReceiptRef | None = None
    safe_error: LocalErrorCode | None = None

    @property
    def payload_sha256(self) -> str:
        return payload_digest(self.query, self.dataset_sha256, self.render_spec)

    def __post_init__(self) -> None:
        for value in (self.archive_id, self.key_sha256, self.dataset_sha256):
            _digest(value)
        _text(self.actor_ref, 128)
        query_sha256(self.query)
        self.render_spec.__post_init__()
        _utc(self.created_at_utc)
        _utc(self.expires_at_utc)
        _count(self.fence)
        if (
            self.state not in STATES
            or not self.created_at_utc
            < self.expires_at_utc
            <= self.created_at_utc + timedelta(days=30)
        ):
            _reject()
        if (self.owner is None) != (self.lease_expires_at is None):
            _reject()
        if self.owner is not None:
            _text(self.owner, 128)
            _utc(self.lease_expires_at)
            if (
                self.fence < 1
                or self.lease_expires_at is None
                or not self.created_at_utc < self.lease_expires_at <= self.expires_at_utc
            ):
                _reject()
        if self.state == "building" and self.owner is None:
            _reject()
        if self.state not in ("queued", "building") and self.owner is not None:
            _reject()
        if self.view_sha256 is not None:
            _digest(self.view_sha256)
        if self.safe_error is not None and type(self.safe_error) is not LocalErrorCode:
            _reject()
        for metadata in (self.html, self.receipt):
            if metadata is not None:
                metadata.__post_init__()
        if self.state == "ready" and (
            self.html is None
            or self.receipt is None
            or self.view_sha256 is None
            or self.safe_error is not None
        ):
            _reject(SafeCode.MISSING_EVIDENCE)


@dataclass(frozen=True, slots=True, repr=False)
class ArchiveClaim:
    record: ArchiveRecord
    owner: str | None
    fence: int


@dataclass(frozen=True, slots=True, repr=False)
class DashboardArchiveStatus(_LocalContract):
    archive_id: str
    state: str
    snapshot_id: str
    query_sha256: str
    dataset_sha256: str
    submitted_at: datetime
    expires_at: datetime
    safe_error: LocalErrorCode | None
    version: str = "cardbi.dashboard-archive-status.v1"

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        _digest(self.archive_id)
        _digest(self.snapshot_id)
        if (
            self.state not in STATES
            or self.version != "cardbi.dashboard-archive-status.v1"
            or self.submitted_at >= self.expires_at
        ):
            _reject()


def status(row: ArchiveRecord) -> DashboardArchiveStatus:
    row.__post_init__()
    return DashboardArchiveStatus(
        row.archive_id,
        row.state,
        row.query.snapshot_id,
        query_sha256(row.query),
        row.dataset_sha256,
        row.created_at_utc,
        row.expires_at_utc,
        row.safe_error,
    )


@dataclass(frozen=True, slots=True, repr=False)
class ArchiveAudit(_LocalContract):
    event_id: str
    archive_id: str
    actor_ref: str
    snapshot_id: str
    query_sha256: str
    correlation_id: str
    occurred_at_utc: datetime
    expires_at_utc: datetime

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        _digest(self.event_id)
        _digest(self.archive_id)
        _digest(self.snapshot_id)
        if self.occurred_at_utc >= self.expires_at_utc:
            _reject(SafeCode.INVALID_TIME)
