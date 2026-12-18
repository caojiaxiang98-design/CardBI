"""Web control facade: no planner, Runner, native inspection or offline execution."""

from collections.abc import Callable
from time import monotonic as _monotonic, sleep as _sleep
from threading import BoundedSemaphore, Event, Thread

from cardbi.contracts.access import Principal
from cardbi.local_validation.api_models import Pagination
from cardbi.local_validation.contracts import (
    LocalErrorCode,
    LocalJob,
    LocalPolicy,
    LocalReportEnvelope,
    LocalReportSpec,
    LocalRetryReason,
)
from cardbi.local_validation.control_contracts import (
    ControlState,
    LocalControlStatus,
    LocalControlReply,
    LocalCoveragePreview,
    LocalCoverageReply,
    LocalDimensionsReply,
    LocalJobAccepted,
    LocalJobSummary,
    LocalPage,
    LocalPendingReply,
    LocalPlanReply,
    LocalUnitPreview,
    UnitDisposition,
)
from cardbi.local_validation.ports import (
    LocalWebQueries,
    LocalWebControls,
    LocalWebJobs,
    LocalPublishedReads,
)
from cardbi.local_validation.repository import LocalRepositoryError


class _WaitExpired(Exception):
    pass


class LocalConsoleService:
    def __init__(
        self,
        queries: LocalWebQueries,
        controls: LocalWebControls,
        jobs: LocalWebJobs,
        reports: LocalPublishedReads,
        *,
        policy: LocalPolicy = LocalPolicy(),
        monotonic: Callable[[], float] = _monotonic,
        sleep: Callable[[float], None] = _sleep,
    ) -> None:
        self._queries, self._controls, self._jobs, self._reports = queries, controls, jobs, reports
        self._policy, self._monotonic, self._sleep = policy, monotonic, sleep
        self._capacity = BoundedSemaphore(4)

    def _bounded[T](self, operation: Callable[[], T], deadline: float) -> T:
        remaining = deadline - self._monotonic()
        if remaining <= 0 or not self._capacity.acquire(blocking=False):
            raise _WaitExpired()
        done = Event()
        values: list[T] = []
        errors: list[Exception] = []

        def run() -> None:
            try:
                values.append(operation())
            except Exception as error:
                errors.append(error)
            finally:
                self._capacity.release()
                done.set()

        try:
            Thread(target=run, name="local-web-control-wait", daemon=True).start()
        except Exception:
            self._capacity.release()
            raise
        if not done.wait(max(0, deadline - self._monotonic())):
            # The durable operation may still finish. Never cancel or retry it here.
            raise _WaitExpired()
        if errors:
            raise errors[0]
        return values[0]

    def _available[T](self, operation: Callable[[], T], deadline: float) -> T:
        try:
            return self._bounded(operation, deadline)
        except _WaitExpired:
            raise LocalRepositoryError(LocalErrorCode.SOURCE_INCOMPLETE, 503) from None

    def _wait(
        self, status: LocalControlStatus, actor: Principal, deadline: float
    ) -> LocalControlStatus:
        # Only wait for the one already durable request; never resubmit/extend expiry.
        while status.state in (ControlState.QUEUED, ControlState.PROCESSING):
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                return status
            self._sleep(min(0.05, remaining))
            if self._monotonic() >= deadline:
                return status
            identity = status.request_id
            try:
                status = self._bounded(lambda: self._queries.get_control(identity, actor), deadline)
            except _WaitExpired:
                return status
        return status

    def _pending(self, status: LocalControlStatus, correlation_id: str) -> LocalPendingReply | None:
        if status.state in (ControlState.QUEUED, ControlState.PROCESSING):
            return LocalPendingReply("CONTROL_PENDING", correlation_id, status.request_id, status)
        if status.state is not ControlState.COMPLETED or not status.completion_recorded:
            raise LocalRepositoryError(status.safe_error or LocalErrorCode.PLAN_STALE)
        return None

    def _plan(
        self, status: LocalControlStatus, actor: Principal, correlation: str, deadline: float
    ) -> LocalPlanReply | LocalPendingReply:
        pending = self._pending(status, correlation)
        if pending is not None:
            return pending
        if status.plan_id is None:
            raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
        identity = status.plan_id
        plan = self._available(lambda: self._queries.get_plan(identity, actor), deadline)
        units = tuple(
            LocalUnitPreview(
                unit.unit_id,
                unit.reuse_key.launch_key,
                UnitDisposition.REUSE_INPUT
                if unit.input_receipt is not None
                else UnitDisposition.RETRY_SOURCE
                if unit.prior_attempt_id is not None
                else UnitDisposition.NEW_SOURCE,
                unit.input_receipt.input_version_id if unit.input_receipt else None,
                unit.prior_attempt_id,
                None,
                None,
            )
            for unit in plan.units
        )
        return LocalPlanReply(
            status.request_id,
            plan.plan_id,
            plan.plan_sha256,
            plan.request,
            units,
            plan.policy.timeout_seconds,
            sum(u.input_receipt is None for u in plan.units),
            plan.created_at_utc,
            plan.expires_at_utc,
            correlation,
        )

    def preview(
        self, spec: LocalReportSpec, actor: Principal, key: str, correlation_id: str
    ) -> LocalPlanReply | LocalPendingReply:
        deadline = self._monotonic() + 2.0
        status = self._available(
            lambda: self._controls.submit_preview(spec, actor, key, correlation_id), deadline
        )
        return self._plan(self._wait(status, actor, deadline), actor, correlation_id, deadline)

    def retry_preview(
        self,
        attempt_id: str,
        reason: LocalRetryReason,
        remote_risk_accepted: bool,
        actor: Principal,
        key: str,
        correlation_id: str,
    ) -> LocalPlanReply | LocalPendingReply:
        deadline = self._monotonic() + 2.0
        status = self._available(
            lambda: self._controls.submit_retry(
                attempt_id, reason, remote_risk_accepted, actor, key, correlation_id
            ),
            deadline,
        )
        return self._plan(self._wait(status, actor, deadline), actor, correlation_id, deadline)

    def dimensions(
        self, plan_id: str, actor: Principal, page: Pagination, key: str, correlation_id: str
    ) -> LocalDimensionsReply | LocalPendingReply:
        deadline = self._monotonic() + 2.0
        status = self._available(
            lambda: self._controls.submit_dimensions(plan_id, actor, key, correlation_id), deadline
        )
        status = self._wait(status, actor, deadline)
        pending = self._pending(status, correlation_id)
        if pending is not None:
            return pending
        result = self._available(
            lambda: self._queries.get_options(status.request_id, actor, page), deadline
        )
        return LocalDimensionsReply(
            result.request_id,
            result.plan_id,
            result.result_plan_id,
            result.input_version_ids,
            result.options,
            result.covered_units,
            result.complete,
            result.checked_at_utc,
            result.expires_at_utc,
            correlation_id,
        )

    def confirm_job(
        self, plan_id: str, digest: str, actor: Principal, key: str, correlation_id: str
    ) -> LocalJobAccepted:
        job = self._jobs.confirm_plan(plan_id, digest, actor, key)
        return LocalJobAccepted(job.job_id, job.state, job.stage, correlation_id)

    def reconcile(
        self, attempt_id: str, actor: Principal, key: str, correlation_id: str
    ) -> LocalControlReply:
        return LocalControlReply(
            self._controls.submit_reconcile(attempt_id, actor, key, correlation_id), correlation_id
        )

    def resume(
        self, job_id: str, actor: Principal, key: str, correlation_id: str
    ) -> LocalControlReply:
        return LocalControlReply(
            self._controls.submit_resume(job_id, actor, key, correlation_id), correlation_id
        )

    def control_status(
        self, request_id: str, actor: Principal, correlation_id: str
    ) -> LocalControlReply:
        return LocalControlReply(self._queries.get_control(request_id, actor), correlation_id)

    def list_jobs(self, actor: Principal, page: Pagination) -> LocalPage[LocalJobSummary]:
        return self._queries.list_jobs(actor, page)

    def job(self, job_id: str, actor: Principal) -> LocalJob:
        return self._jobs.inspect_job(job_id, actor)

    def cancel(self, job_id: str, actor: Principal) -> LocalJob:
        return self._jobs.request_cancel(job_id, actor)

    def coverage(self, plan_id: str, actor: Principal, correlation_id: str) -> LocalCoverageReply:
        plan = self._queries.get_plan(plan_id, actor)
        result = self._queries.coverage(plan.request, actor)
        return LocalCoverageReply(
            tuple(
                LocalCoveragePreview(
                    u.key,
                    u.state,
                    u.receipt.input_version_id if u.receipt else None,
                    u.attempt_id,
                    u.job_id,
                )
                for u in result.units
            ),
            result.generation,
            result.checked_at_utc,
            correlation_id,
        )

    def report(self, snapshot_id: str, actor: Principal) -> LocalReportEnvelope:
        return self._reports.resolve(snapshot_id, actor)

    def html(self, snapshot_id: str, actor: Principal) -> bytes:
        return self._reports.resolve_html(snapshot_id, actor)

    def download_html(self, snapshot_id: str, actor: Principal, correlation_id: str) -> bytes:
        content = self._reports.resolve_html(snapshot_id, actor)
        if len(content) > self._policy.max_html_bytes:
            raise LocalRepositoryError(LocalErrorCode.SOURCE_INCOMPLETE, 503)
        # No artifact leaves the facade until CONTROL confirms the durable audit.
        self._controls.record_html_download(snapshot_id, actor, correlation_id)
        return content
