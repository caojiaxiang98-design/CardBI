"""Serial confirmed units with independent lease supervision and no source retries."""

from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import uuid4

from cardbi.contracts.access import Principal
from cardbi.local_validation.contracts import (
    LocalErrorCode,
    LocalJob,
    LocalJobState,
    LocalRunContext,
    LocalStage,
)
from cardbi.local_validation.ingestion import _validate_source_state
from cardbi.local_validation.input_repository import LocalInputSourceAuthority
from cardbi.local_validation.planning import LocalPlanningService, _error_code, utc_now
from cardbi.local_validation.ports import (
    LocalActorAuthority,
    LocalControlRepository,
    LocalInputRepository,
    LocalJobRepository,
    LocalQueryRepository,
    LocalSnapshotRepository,
    LocalSourceRunner,
)
from cardbi.local_validation.recovery import _JobLease, _JobLeaseOwner, _advance, _change, _owner
from cardbi.local_validation.report_builder import LocalReportBuilder
from cardbi.local_validation.repository import LocalRepositoryError


class LocalCoordinator:
    def __init__(
        self,
        jobs: LocalJobRepository,
        queries: LocalQueryRepository,
        controls: LocalControlRepository,
        planning: LocalPlanningService,
        *,
        actor_authority: LocalActorAuthority,
        runner_factory: Callable[
            [LocalJob, Callable[[], bool], Callable[[], bool]], LocalSourceRunner
        ],
        inputs_factory: Callable[[LocalJob], LocalInputRepository],
        source_authority: LocalInputSourceAuthority,
        publisher_factory: Callable[[LocalJob], LocalSnapshotRepository],
        clock: Callable[[], datetime] = utc_now,
        lease_owner: _JobLeaseOwner | None = None,
    ) -> None:
        self._jobs, self._queries, self._controls, self._planning = (
            jobs,
            queries,
            controls,
            planning,
        )
        self._actors, self._runner, self._inputs = actor_authority, runner_factory, inputs_factory
        self._authority, self._publisher, self._clock = source_authority, publisher_factory, clock
        self._lease_owner = lease_owner if lease_owner is not None else _JobLeaseOwner()

    def run_claimed(self, job: LocalJob) -> LocalJob:
        self._lease_owner.ensure_available()
        actor = self._actors.current_principal(job.actor_ref)
        _owner(job)
        try:
            self._planning.check_current(job, actor)
            with self._lease_owner.hold(
                _JobLease(self._jobs, job, actor, self._actors, self._clock)
            ) as lease:
                for index in range(len(job.units)):
                    job = lease.refresh()
                    self._planning.check_current(job, actor)
                    unit = job.units[index]
                    if unit.input_receipt is not None:
                        continue
                    retained = tuple(
                        u.input_receipt for u in job.units if u.input_receipt is not None
                    )
                    if retained:
                        self._inputs(job).read_fixed(retained)
                    if unit.attempt is None:
                        raise LocalRepositoryError(LocalErrorCode.SOURCE_INCOMPLETE)
                    # The producer authenticates the committed prefix and exact
                    # planned/unreserved next unit for this per-unit cycle.
                    job = self._jobs.transition(
                        job.job_id,
                        _owner(job),
                        _change(job, LocalJobState.RUNNING, LocalStage.COLLECTING, self._clock()),
                    )
                    self._planning.check_current(job, actor)
                    lease.refresh()
                    runner = self._runner(job, lease.cancelled, lease.valid)
                    context = LocalRunContext(
                        _owner(job),
                        job.fencing_token,
                        uuid4().hex,
                        self._clock() + timedelta(seconds=job.policy.timeout_seconds),
                        job.policy,
                    )
                    evidence = runner.run(unit.attempt, context)
                    lease.check()
                    _validate_source_state(evidence)
                    if (
                        evidence.attempt_id != unit.attempt.attempt_id
                        or evidence.reuse_key != unit.reuse_key
                    ):
                        raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
                    job = lease.refresh()
                    job = _advance(self._jobs, job, LocalStage.VALIDATING, self._clock)
                    actual = next(u.attempt for u in job.units if u.unit_id == unit.unit_id)
                    if actual is None:
                        raise LocalRepositoryError(LocalErrorCode.SOURCE_INCOMPLETE)
                    with self._authority.hold(actual) as candidate:
                        lease.refresh()
                        job = _advance(self._jobs, job, LocalStage.INPUT_COMMITTING, self._clock)
                        self._inputs(job).commit(candidate)
                    # Read durable input identity, never attach a caller receipt
                    # to a fabricated job or undo a commit on later cancellation.
                    job = lease.refresh()
                    if job.units[index].input_receipt is None:
                        raise LocalRepositoryError(LocalErrorCode.COMMIT_UNKNOWN)
                job = lease.refresh()
                receipts = tuple(u.input_receipt for u in job.units if u.input_receipt is not None)
                if len(receipts) != len(job.units):
                    raise LocalRepositoryError(LocalErrorCode.SOURCE_INCOMPLETE)
                publisher = self._publisher(job)
                pointer = self._queries.report_pointer(job.request, actor)
                if pointer.snapshot_id is not None:
                    with publisher.hold_publication(pointer.snapshot_id, actor) as published:
                        if (
                            published.envelope.request == job.request
                            and published.envelope.provenance.receipts == receipts
                        ):
                            lease.refresh()
                            return self._controls.complete_reused_report(
                                job.job_id,
                                _owner(job),
                                job.fencing_token,
                                pointer.snapshot_id,
                                actor,
                            )
                job = _advance(self._jobs, job, LocalStage.BUILDING, self._clock)
                generated = self._controls.begin_build(
                    job.job_id, _owner(job), job.fencing_token, self._clock()
                )
                lease.refresh()
                envelope = LocalReportBuilder(self._inputs(job)).build(
                    receipts, job.request, generated_at_utc=generated
                )
                job = _advance(self._jobs, job, LocalStage.PUBLISHING, self._clock)
                lease.refresh()
                receipt = publisher.publish(envelope, pointer.revision)
                # The publisher's CAS independently fences cancellation/lease.
                # A remaining unknown ACK is never retried by this service.
                return self._jobs.transition(
                    job.job_id,
                    _owner(job),
                    _change(
                        job,
                        LocalJobState.SUCCEEDED,
                        job.stage,
                        self._clock(),
                        snapshot_id=receipt.snapshot_id,
                        receipt_id=receipt.receipt_id,
                    ),
                )
        except Exception as error:
            code = _error_code(error)
        return self._close_failure(job, actor, code)

    def _close_failure(self, job: LocalJob, actor: Principal, code: LocalErrorCode) -> LocalJob:
        actual = self._jobs.inspect_job(job.job_id, actor)
        if actual.state in (LocalJobState.SUCCEEDED, LocalJobState.FAILED, LocalJobState.CANCELLED):
            return actual
        uncertain = code in (
            LocalErrorCode.COMMIT_UNKNOWN,
            LocalErrorCode.CLEANUP_UNKNOWN,
            LocalErrorCode.LEASE_LOST,
        )
        state = (
            LocalJobState.UNKNOWN
            if uncertain
            else LocalJobState.CANCELLED
            if code is LocalErrorCode.CANCELLED
            else LocalJobState.FAILED
        )
        try:
            return self._jobs.transition(
                actual.job_id,
                _owner(job),
                _change(actual, state, actual.stage, self._clock(), error=code),
            )
        except LocalRepositoryError as error:
            if error.code is not LocalErrorCode.CLEANUP_UNKNOWN:
                raise
        # Genuine missing cleanup cannot become failed/cancelled just to release
        # the latch. The repository keeps the actual unresolved source budget.
        actual = self._jobs.inspect_job(job.job_id, actor)
        return self._jobs.transition(
            actual.job_id,
            _owner(job),
            _change(
                actual,
                LocalJobState.UNKNOWN,
                actual.stage,
                self._clock(),
                error=LocalErrorCode.CLEANUP_UNKNOWN,
            ),
        )
