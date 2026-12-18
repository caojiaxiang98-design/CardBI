"""Explicit local adapter protocols; no implementation or arbitrary argument channels."""

from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from cardbi.contracts.access import Principal
from cardbi.contracts.report_facts import FixedInputBundle
from cardbi.local_validation.contracts import (
    LocalAttempt,
    LocalCleanupProof,
    LocalDimensionOptions,
    LocalDimensionScope,
    LocalErrorCode,
    LocalInputReceipt,
    LocalJob,
    LocalLaunchEvent,
    LocalPlan,
    LocalPublicationReceipt,
    LocalReportEnvelope,
    LocalReportSpec,
    LocalRetryReason,
    LocalRunContext,
    LocalSourceEvidence,
    LocalTransition,
)
from cardbi.local_validation.api_models import Pagination
from cardbi.local_validation.control_contracts import (
    ControlTerminalState,
    LocalControlClaim,
    LocalControlStatus,
    LocalControlWork,
    LocalCoverage,
    LocalDimensionsResult,
    LocalJobSummary,
    LocalPage,
    LocalPublishedReport,
    LocalQueuedPreflight,
    LocalReportPointerCandidate,
    LocalPlanReply,
    LocalPendingReply,
    LocalJobAccepted,
    LocalDimensionsReply,
    LocalControlReply,
    LocalCoverageReply,
)
from cardbi.local_validation.security import LocalSessionAuthenticator
from cardbi.local_validation.validation_contracts import LocalValidationCandidate


class LocalJobRepository(Protocol):
    def save_plan(self, plan: LocalPlan) -> LocalPlan: ...
    def confirm_plan(
        self, plan_id: str, digest: str, actor: Principal, idempotency_key: str
    ) -> LocalJob: ...
    def claim(self, worker_id: str, now: datetime) -> LocalJob | None: ...
    def claim_prechecked(
        self,
        job_id: str,
        worker_id: str,
        now: datetime,
        plan_sha256: str,
        coverage_state_sha256: str,
    ) -> LocalJob | None: ...
    def reject_queued_preflight(
        self,
        job_id: str,
        actor: Principal,
        plan_sha256: str,
        error: LocalErrorCode,
        now: datetime,
    ) -> LocalJob: ...
    def heartbeat(self, job_id: str, owner_token: str, now: datetime) -> None: ...
    def reserve_launch(self, attempt_id: str, owner_token: str) -> LocalAttempt: ...
    def record_launch(self, attempt_id: str, owner_token: str, event: LocalLaunchEvent) -> None: ...
    def reconcile_attempt(
        self, attempt_id: str, proof: LocalCleanupProof, actor: Principal
    ) -> LocalAttempt: ...
    def request_cancel(self, job_id: str, actor: Principal) -> LocalJob: ...
    def inspect_job(self, job_id: str, actor: Principal) -> LocalJob: ...
    def transition(self, job_id: str, owner_token: str, change: LocalTransition) -> LocalJob: ...


class LocalInputRepository(Protocol):
    def commit(self, batch: LocalValidationCandidate) -> LocalInputReceipt: ...
    def read_fixed(self, receipts: tuple[LocalInputReceipt, ...]) -> FixedInputBundle: ...
    def dimension_options(
        self, scope: LocalDimensionScope, actor: Principal
    ) -> LocalDimensionOptions: ...


class LocalSnapshotRepository(Protocol):
    def hold_publication(
        self, snapshot_id: str, actor: Principal
    ) -> AbstractContextManager[LocalPublishedReport]: ...
    def resolve(self, snapshot_id: str, actor: Principal) -> LocalReportEnvelope: ...
    def resolve_html(self, snapshot_id: str, actor: Principal) -> bytes: ...
    def publish(
        self, envelope: LocalReportEnvelope, expected_revision: int
    ) -> LocalPublicationReceipt: ...


class LocalSourceRunner(Protocol):
    def run(self, attempt: LocalAttempt, context: LocalRunContext) -> LocalSourceEvidence: ...


class LocalQueryRepository(Protocol):
    def peek_queued_for_preflight(self, now: datetime) -> LocalQueuedPreflight | None: ...
    def report_pointer(
        self, spec: LocalReportSpec, actor: Principal
    ) -> LocalReportPointerCandidate: ...
    def get_plan(self, plan_id: str, actor: Principal) -> LocalPlan: ...
    def get_attempt(self, attempt_id: str, actor: Principal) -> LocalAttempt: ...
    def list_jobs(self, actor: Principal, page: Pagination) -> LocalPage[LocalJobSummary]: ...
    def coverage(self, spec: LocalReportSpec, actor: Principal) -> LocalCoverage: ...
    def reuse_candidates(
        self, spec: LocalReportSpec, actor: Principal, page: Pagination
    ) -> LocalPage[LocalInputReceipt]: ...
    def get_control(self, request_id: str, actor: Principal) -> LocalControlStatus: ...
    def get_options(
        self, request_id: str, actor: Principal, page: Pagination
    ) -> LocalDimensionsResult: ...


class LocalControlRepository(Protocol):
    def record_html_download(self, snapshot_id: str, actor: Principal, correlation_id: str) -> None:
        """Return only after durable authorized-release audit; failure blocks bytes."""
        ...

    def reject_unavailable_actor(
        self, job_id: str, plan_sha256: str, now: datetime
    ) -> LocalJob: ...
    def submit_preview(
        self, spec: LocalReportSpec, actor: Principal, key: str, correlation_id: str
    ) -> LocalControlStatus: ...
    def submit_dimensions(
        self, plan_id: str, actor: Principal, key: str, correlation_id: str
    ) -> LocalControlStatus: ...
    def submit_retry(
        self,
        attempt_id: str,
        reason: LocalRetryReason,
        remote_risk_accepted: bool,
        actor: Principal,
        key: str,
        correlation_id: str,
    ) -> LocalControlStatus: ...
    def submit_reconcile(
        self, attempt_id: str, actor: Principal, key: str, correlation_id: str
    ) -> LocalControlStatus: ...
    def submit_resume(
        self, job_id: str, actor: Principal, key: str, correlation_id: str
    ) -> LocalControlStatus: ...
    def claim_control(self, worker_id: str, now: datetime) -> LocalControlClaim | None: ...
    def load_control(self, claim: LocalControlClaim) -> LocalControlWork: ...
    def renew_control(self, claim: LocalControlClaim, now: datetime) -> LocalControlClaim: ...
    def finish_plan(
        self, claim: LocalControlClaim, plan: LocalPlan, options: LocalDimensionOptions | None
    ) -> LocalControlStatus: ...
    def finish_reconcile(
        self, claim: LocalControlClaim, proof: LocalCleanupProof, actor: Principal
    ) -> LocalControlStatus: ...
    def finish_control(
        self, claim: LocalControlClaim, state: ControlTerminalState, error: LocalErrorCode | None
    ) -> LocalControlStatus: ...
    def claim_offline(
        self, claim: LocalControlClaim, actor: Principal, now: datetime
    ) -> LocalJob: ...
    def finish_resume(
        self,
        claim: LocalControlClaim,
        job_id: str,
        actor: Principal,
        owner_token: str | None,
        change: LocalTransition | None,
    ) -> LocalControlStatus: ...
    def finish_resume_reused(
        self,
        claim: LocalControlClaim,
        job_id: str,
        actor: Principal,
        owner_token: str,
        fencing_token: int,
        snapshot_id: str,
    ) -> LocalControlStatus: ...
    def begin_build(
        self, job_id: str, owner_token: str, fencing_token: int, now: datetime
    ) -> datetime: ...
    def complete_reused_report(
        self,
        job_id: str,
        owner_token: str,
        fencing_token: int,
        snapshot_id: str,
        actor: Principal,
    ) -> LocalJob: ...


class LocalActorAuthority(Protocol):
    def current_principal(self, actor_ref: str) -> Principal: ...


class LocalNativeCleanupInspector(Protocol):
    def inspect_local_cleanup(self, attempt: LocalAttempt) -> LocalCleanupProof: ...


# Web-only additions: deliberately omit all Worker/claim/publication/source methods.
class LocalWebQueries(Protocol):
    def get_plan(self, plan_id: str, actor: Principal) -> LocalPlan: ...
    def get_attempt(self, attempt_id: str, actor: Principal) -> LocalAttempt: ...
    def list_jobs(self, actor: Principal, page: Pagination) -> LocalPage[LocalJobSummary]: ...
    def coverage(self, spec: LocalReportSpec, actor: Principal) -> LocalCoverage: ...
    def get_control(self, request_id: str, actor: Principal) -> LocalControlStatus: ...
    def get_options(
        self, request_id: str, actor: Principal, page: Pagination
    ) -> LocalDimensionsResult: ...


class LocalWebControls(Protocol):
    def record_html_download(self, snapshot_id: str, actor: Principal, correlation_id: str) -> None:
        """Append/observe immutable audit via CONTROL, using server correlation."""
        ...

    def submit_preview(
        self, spec: LocalReportSpec, actor: Principal, key: str, correlation_id: str
    ) -> LocalControlStatus: ...
    def submit_dimensions(
        self, plan_id: str, actor: Principal, key: str, correlation_id: str
    ) -> LocalControlStatus: ...
    def submit_retry(
        self,
        attempt_id: str,
        reason: LocalRetryReason,
        remote_risk_accepted: bool,
        actor: Principal,
        key: str,
        correlation_id: str,
    ) -> LocalControlStatus: ...
    def submit_reconcile(
        self, attempt_id: str, actor: Principal, key: str, correlation_id: str
    ) -> LocalControlStatus: ...
    def submit_resume(
        self, job_id: str, actor: Principal, key: str, correlation_id: str
    ) -> LocalControlStatus: ...


class LocalWebJobs(Protocol):
    def confirm_plan(
        self, plan_id: str, digest: str, actor: Principal, idempotency_key: str
    ) -> LocalJob: ...
    def inspect_job(self, job_id: str, actor: Principal) -> LocalJob: ...
    def request_cancel(self, job_id: str, actor: Principal) -> LocalJob: ...


class LocalPublishedReads(Protocol):
    def resolve(self, snapshot_id: str, actor: Principal) -> LocalReportEnvelope: ...
    def resolve_html(self, snapshot_id: str, actor: Principal) -> bytes: ...


class LocalWebFacade(Protocol):
    def preview(
        self, spec: LocalReportSpec, actor: Principal, key: str, correlation_id: str
    ) -> LocalPlanReply | LocalPendingReply: ...
    def retry_preview(
        self,
        attempt_id: str,
        reason: LocalRetryReason,
        remote_risk_accepted: bool,
        actor: Principal,
        key: str,
        correlation_id: str,
    ) -> LocalPlanReply | LocalPendingReply: ...
    def dimensions(
        self, plan_id: str, actor: Principal, page: Pagination, key: str, correlation_id: str
    ) -> LocalDimensionsReply | LocalPendingReply: ...
    def confirm_job(
        self, plan_id: str, digest: str, actor: Principal, key: str, correlation_id: str
    ) -> LocalJobAccepted: ...
    def reconcile(
        self, attempt_id: str, actor: Principal, key: str, correlation_id: str
    ) -> LocalControlReply: ...
    def resume(
        self, job_id: str, actor: Principal, key: str, correlation_id: str
    ) -> LocalControlReply: ...
    def control_status(
        self, request_id: str, actor: Principal, correlation_id: str
    ) -> LocalControlReply: ...
    def list_jobs(self, actor: Principal, page: Pagination) -> LocalPage[LocalJobSummary]: ...
    def job(self, job_id: str, actor: Principal) -> LocalJob: ...
    def cancel(self, job_id: str, actor: Principal) -> LocalJob: ...
    def coverage(
        self, plan_id: str, actor: Principal, correlation_id: str
    ) -> LocalCoverageReply: ...
    def report(self, snapshot_id: str, actor: Principal) -> LocalReportEnvelope: ...
    def html(self, snapshot_id: str, actor: Principal) -> bytes: ...
    def download_html(self, snapshot_id: str, actor: Principal, correlation_id: str) -> bytes: ...


@dataclass(frozen=True, slots=True, repr=False)
class LocalServices:
    sessions: LocalSessionAuthenticator
    console: LocalWebFacade
