"""Offline continuation with recorded private evidence; no source-capable graph."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
import logging
from datetime import datetime, timedelta
from threading import Event, Lock, Thread, current_thread
from time import monotonic
from zoneinfo import ZoneInfo

from cardbi.contracts.access import Principal
from cardbi.contracts.report_input import _utc
from cardbi.local_validation.contracts import (
    LocalAttempt,
    LocalAttemptState,
    LocalCleanupProof,
    LocalErrorCode,
    LocalJob,
    LocalJobState,
    LocalStage,
    LocalTransition,
)
from cardbi.local_validation.control_contracts import LocalControlClaim
from cardbi.local_validation.input_repository import LocalInputSourceAuthority
from cardbi.local_validation.planning import _error_code, utc_now
from cardbi.local_validation.policy import validate_report_spec
from cardbi.local_validation.ports import (
    LocalActorAuthority,
    LocalControlRepository,
    LocalInputRepository,
    LocalJobRepository,
    LocalNativeCleanupInspector,
    LocalQueryRepository,
    LocalSnapshotRepository,
)
from cardbi.local_validation.report_builder import LocalReportBuilder
from cardbi.local_validation.repository import LocalRepositoryError


_LOG = logging.getLogger(__name__)


def _owner(job: LocalJob) -> str:
    if not job.owner_token or job.fencing_token <= 0:
        raise LocalRepositoryError(LocalErrorCode.LEASE_LOST)
    return job.owner_token


def _change(
    job: LocalJob,
    state: LocalJobState,
    stage: LocalStage,
    now: datetime,
    *,
    error: LocalErrorCode | None = None,
    snapshot_id: str | None = None,
    receipt_id: str | None = None,
) -> LocalTransition:
    return LocalTransition(
        job.state, job.stage, state, stage, now, job.fencing_token, error, snapshot_id, receipt_id
    )


def _advance(
    jobs: LocalJobRepository,
    job: LocalJob,
    target: LocalStage,
    clock: Callable[[], datetime],
) -> LocalJob:
    stages = tuple(LocalStage)
    while stages.index(job.stage) < stages.index(target):
        stage = stages[stages.index(job.stage) + 1]
        job = jobs.transition(
            job.job_id, _owner(job), _change(job, LocalJobState.RUNNING, stage, clock())
        )
    return job


class _JobLease:
    """One job's independent, fail-latched heartbeat and cancellation monitor.

    No source authority is owned here. Production driver timeouts bound repository
    calls; callbacks refuse work immediately after local failure or lease expiry.
    """

    def __init__(
        self,
        jobs: LocalJobRepository,
        job: LocalJob,
        actor: Principal,
        actors: LocalActorAuthority,
        clock: Callable[[], datetime],
    ) -> None:
        self._jobs, self._identity, self._actor = jobs, job, actor
        self._actors, self._clock = actors, clock
        self._expiry = job.lease_expires_at_utc
        self._stop, self._lock = Event(), Lock()
        self._failure: LocalErrorCode | None = None
        self._start_attempted = False
        self._thread_finished = Event()
        self._thread = Thread(target=self._monitor_owned, name="cardbi-local-lease", daemon=True)

    def _fail(self, code: LocalErrorCode) -> None:
        with self._lock:
            if self._failure is None:
                self._failure = code

    def refresh(self, *, heartbeat: bool = False) -> LocalJob:
        if self._stop.is_set():
            raise LocalRepositoryError(LocalErrorCode.LEASE_LOST)
        started = monotonic()
        stage, reason = "inspect", "repository_error"
        now, initial = self._clock(), self._identity
        _utc(now)
        try:
            actual = self._jobs.inspect_job(initial.job_id, self._actor)
            stage = "authority"
            if self._actors.current_principal(initial.actor_ref) != self._actor:
                reason = "authority_changed"
                raise LocalRepositoryError(LocalErrorCode.UNAUTHORIZED)
            stage, reason = "inspected", "identity_or_expiry_invalid"
            if (
                actual.owner_token != initial.owner_token
                or actual.fencing_token != initial.fencing_token
                or actual.state is not LocalJobState.RUNNING
                or actual.lease_expires_at_utc is None
                or actual.lease_expires_at_utc <= now
            ):
                raise LocalRepositoryError(LocalErrorCode.LEASE_LOST)
            if actual.cancel_requested:
                reason = "cancel_requested"
                raise LocalRepositoryError(LocalErrorCode.CANCELLED)
            if heartbeat:
                if self._stop.is_set():
                    raise RuntimeError("LOCAL_WORKER_SHUTDOWN_PENDING")
                stage, reason = "heartbeat", "repository_error"
                self._jobs.heartbeat(initial.job_id, _owner(initial), now)
                expiry = now + timedelta(seconds=initial.policy.lease_seconds)
            else:
                expiry = actual.lease_expires_at_utc
            # Only validated observations of this owner/fence reach this point.
            # A delayed read must not undo a successfully acknowledged renewal.
            with self._lock:
                if self._expiry is None or expiry > self._expiry:
                    self._expiry = expiry
        except Exception as error:
            code = _error_code(error)
            original = getattr(error, "orig", error)
            args = getattr(original, "args", ())
            errno = args[0] if args and type(args[0]) is int else None
            # Never render exceptions: driver messages can contain SQL and DSNs.
            _LOG.warning(
                "local_lease_refresh_failed reason=%s stage=%s code=%s class=%s errno=%s elapsed_ms=%d",
                reason,
                stage,
                code.value,
                type(error).__name__,
                errno,
                round((monotonic() - started) * 1000),
                extra={
                    "lease_reason": reason,
                    "lease_stage": stage,
                    "lease_error_code": code.value,
                    "lease_error_class": type(error).__name__,
                    "lease_db_errno": errno,
                    "lease_elapsed_ms": round((monotonic() - started) * 1000),
                },
            )
            # A failed heartbeat must never be healed by a later successful read.
            self._fail(
                code
                if code in (LocalErrorCode.CANCELLED, LocalErrorCode.UNAUTHORIZED)
                else LocalErrorCode.LEASE_LOST
            )
            self.check()
            raise AssertionError("unreachable") from None
        self.check()
        return actual

    def check(self) -> None:
        if self._stop.is_set():
            raise LocalRepositoryError(LocalErrorCode.LEASE_LOST)
        with self._lock:
            if self._failure is None and (self._expiry is None or self._clock() >= self._expiry):
                # Do not call _fail while holding its non-reentrant lock.
                self._failure = LocalErrorCode.LEASE_LOST
                _LOG.warning(
                    "local_lease_expired reason=local_expiry stage=check",
                    extra={"lease_reason": "local_expiry", "lease_stage": "check"},
                )
            failure = self._failure
        if failure is not None:
            raise LocalRepositoryError(failure)

    def cancelled(self) -> bool:
        # Any monitor failure contains a native child; never clears on exit0.
        return not self.valid()

    def valid(self) -> bool:
        try:
            self.check()
        except Exception:
            return False
        return True

    def _monitor(self) -> None:
        next_heartbeat = monotonic() + self._identity.policy.heartbeat_seconds
        while not self._stop.wait(0.2):
            try:
                beat = monotonic() >= next_heartbeat
                self.refresh(heartbeat=beat)
                if beat:
                    next_heartbeat = monotonic() + self._identity.policy.heartbeat_seconds
            except Exception:
                return

    def _monitor_owned(self) -> None:
        try:
            self._monitor()
        except BaseException:
            self._fail(LocalErrorCode.LEASE_LOST)
        finally:
            self._thread_finished.set()

    def __enter__(self) -> "_JobLease":
        if self._stop.is_set():
            raise RuntimeError("LOCAL_WORKER_SHUTDOWN_PENDING")
        try:
            self.refresh(heartbeat=True)
        except BaseException:
            if self._stop.is_set():
                raise RuntimeError("LOCAL_WORKER_SHUTDOWN_PENDING") from None
            raise
        if self._stop.is_set():
            raise RuntimeError("LOCAL_WORKER_SHUTDOWN_PENDING")
        self._start_attempted = True
        try:
            self._thread.start()
        except BaseException:
            self.request_stop()
            raise RuntimeError("LOCAL_WORKER_SHUTDOWN_PENDING") from None
        return self

    def __exit__(self, *_: object) -> None:
        self.close(timeout=1.0)

    @property
    def alive(self) -> bool:
        # Interrupted start ACK can precede ident/is_alive becoming observable.
        # Keep an uncertain attempt until the actual owned target has exited.
        return self._thread.is_alive() or (
            self._start_attempted and not self._thread_finished.is_set()
        )

    def request_stop(self) -> None:
        self._stop.set()

    def close(self, *, timeout: float) -> None:
        self.request_stop()
        if self._thread is not current_thread() and self._thread.ident is not None:
            self._thread.join(max(0.0, timeout))
        if self.alive:
            raise RuntimeError("LOCAL_WORKER_SHUTDOWN_PENDING") from None


@dataclass
class _OwnedJobLease:
    lease: _JobLease
    active: bool = True


class _JobLeaseOwner:
    """Explicit per-runtime ownership; no global registry or discarded live leases.

    Register before entering (including initial metadata heartbeat/thread start).
    An active context can start/use its monitor even when no thread is alive yet,
    so both context lifetime and thread lifetime veto resource disposal.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._closed = False
        self._owned: list[_OwnedJobLease] = []

    def _available(self) -> None:
        # Caller holds registry lock; never hold it over callback I/O or join.
        self._owned = [entry for entry in self._owned if entry.active or entry.lease.alive]
        if self._closed or self._owned:
            raise RuntimeError("LOCAL_WORKER_SHUTDOWN_PENDING")

    def ensure_available(self) -> None:
        """Refuse stale/closing work before source/offline claim or other effects."""
        with self._lock:
            self._available()

    @contextmanager
    def hold(self, lease: _JobLease) -> Iterator[_JobLease]:
        entry = _OwnedJobLease(lease)
        with self._lock:
            self._available()
            self._owned.append(entry)
        try:
            with lease:
                with self._lock:
                    if self._closed:
                        raise RuntimeError("LOCAL_WORKER_SHUTDOWN_PENDING")
                yield lease
        finally:
            lease.request_stop()
            with self._lock:
                entry.active = False
                self._owned = [e for e in self._owned if e.active or e.lease.alive]

    def request_stop(self) -> None:
        """Close admission and revoke all retained leases without join or I/O."""
        with self._lock:
            self._closed = True
            entries = tuple(self._owned)
        for entry in entries:
            entry.lease.request_stop()

    def close(self, *, timeout: float = 2.0) -> None:
        if type(timeout) not in (int, float) or not 0 <= timeout <= 10:
            raise ValueError("LOCAL_WORKER_SHUTDOWN_INVALID")
        deadline = monotonic() + timeout
        self.request_stop()
        with self._lock:
            entries = tuple(self._owned)
        for entry in entries:
            try:
                entry.lease.close(timeout=max(0.0, deadline - monotonic()))
            except RuntimeError:
                pass  # Retain and check liveness/context after all stop requests.
        with self._lock:
            self._owned = [e for e in self._owned if e.active or e.lease.alive]
            if self._owned:
                raise RuntimeError("LOCAL_WORKER_SHUTDOWN_PENDING")


class LocalOfflineRecovery:
    def __init__(
        self,
        jobs: LocalJobRepository,
        queries: LocalQueryRepository,
        controls: LocalControlRepository,
        *,
        actor_authority: LocalActorAuthority,
        inputs_factory: Callable[[LocalJob], LocalInputRepository],
        source_authority: LocalInputSourceAuthority,
        publisher_factory: Callable[[LocalJob], LocalSnapshotRepository],
        native_inspector: LocalNativeCleanupInspector,
        clock: Callable[[], datetime] = utc_now,
        lease_owner: _JobLeaseOwner | None = None,
    ) -> None:
        self._jobs, self._queries, self._controls = jobs, queries, controls
        self._actors, self._inputs = actor_authority, inputs_factory
        self._authority, self._publisher = source_authority, publisher_factory
        self._native, self._clock = native_inspector, clock
        self._lease_owner = lease_owner if lease_owner is not None else _JobLeaseOwner()

    def resume(
        self,
        job_id: str,
        actor: Principal,
        *,
        claim: LocalControlClaim,
        closing_claim: Callable[[], LocalControlClaim] | None = None,
        claim_operation: Callable[[Callable[[LocalControlClaim], LocalJob]], LocalJob]
        | None = None,
    ) -> LocalJob:
        self._lease_owner.ensure_available()
        claim.__post_init__()
        final_claim = closing_claim if closing_claim is not None else lambda: claim
        current = self._actors.current_principal(actor.actor_ref)
        if current != actor:
            raise LocalRepositoryError(LocalErrorCode.UNAUTHORIZED)
        job = self._jobs.inspect_job(job_id, actor)
        validate_report_spec(
            job.request,
            actor,
            job.policy,
            self._clock().astimezone(ZoneInfo("Asia/Shanghai")).date(),
        )
        continuable = bool(job.units) and all(
            u.input_receipt is not None
            or (
                u.attempt is not None
                and u.attempt.state
                in (
                    LocalAttemptState.LAUNCHED,
                    LocalAttemptState.EXTRACTED,
                )
            )
            for u in job.units
        )
        if job.state in (LocalJobState.SUCCEEDED, LocalJobState.CANCELLED) or (
            job.state is LocalJobState.FAILED and not continuable
        ):
            # The adapter, not this structural DTO, authenticates terminal state
            # and original/reuse publication before atomically writing T.
            self._controls.finish_resume(final_claim(), job_id, actor, None, None)
            return self._jobs.inspect_job(job_id, actor)
        if claim_operation is None:
            # Direct callers have no independently renewing lease supervisor.
            job = self._controls.claim_offline(claim, actor, self._clock())
        else:
            job = claim_operation(
                lambda latest: self._controls.claim_offline(latest, actor, self._clock())
            )
        if job.job_id != job_id:
            raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
        try:
            return self._continue(job, actor, final_claim)
        except Exception:
            actual = self._jobs.inspect_job(job_id, actor)
            if actual.state not in (LocalJobState.SUCCEEDED, LocalJobState.CANCELLED):
                raise
            # Another gated cancellation/completion may have resolved publication
            # during inspection/build. The held terminal closer authenticates it.
            self._controls.finish_resume(final_claim(), job_id, actor, None, None)
            return self._jobs.inspect_job(job_id, actor)

    def _continue(
        self,
        job: LocalJob,
        actor: Principal,
        final_claim: Callable[[], LocalControlClaim],
    ) -> LocalJob:
        job_id = job.job_id
        with self._lease_owner.hold(
            _JobLease(self._jobs, job, actor, self._actors, self._clock)
        ) as lease:
            inputs = self._inputs(job)
            for unit in job.units:
                if unit.input_receipt is not None:
                    continue
                lease.refresh()
                if unit.attempt is None:
                    raise LocalRepositoryError(LocalErrorCode.SOURCE_INCOMPLETE)
                job = _advance(self._jobs, job, LocalStage.INPUT_COMMITTING, self._clock)
                # No repair/reseal: the actual private authority can refuse even
                # complete-looking files. Commit authenticates independently too.
                with self._authority.hold(unit.attempt) as candidate:
                    inputs.commit(candidate)
                job = lease.refresh()
            receipts = tuple(u.input_receipt for u in job.units if u.input_receipt is not None)
            if len(receipts) != len(job.units):
                raise LocalRepositoryError(LocalErrorCode.SOURCE_INCOMPLETE)
            publisher = self._publisher(job)
            pointer = self._queries.report_pointer(job.request, actor)
            if pointer.snapshot_id is not None:
                # Matching bytes may belong to another job. Only the correlated
                # held reuse closer can atomically associate this job and write T.
                with publisher.hold_publication(pointer.snapshot_id, actor) as published:
                    if (
                        published.envelope.request == job.request
                        and published.envelope.provenance.receipts == receipts
                    ):
                        job = _advance(self._jobs, job, LocalStage.PUBLISHING, self._clock)
                        lease.refresh()
                        self._controls.finish_resume_reused(
                            final_claim(),
                            job_id,
                            actor,
                            _owner(job),
                            job.fencing_token,
                            published.receipt.snapshot_id,
                        )
                        return self._jobs.inspect_job(job_id, actor)
            job = _advance(self._jobs, job, LocalStage.BUILDING, self._clock)
            generated = self._controls.begin_build(
                job_id, _owner(job), job.fencing_token, self._clock()
            )
            lease.refresh()
            envelope = LocalReportBuilder(inputs).build(
                receipts, job.request, generated_at_utc=generated
            )
            job = _advance(self._jobs, job, LocalStage.PUBLISHING, self._clock)
            lease.refresh()
            # Adapter resolves ambiguous commits itself. There is no service retry
            # loop; a remaining ambiguity stays unknown for explicit continuation.
            published_receipt = publisher.publish(envelope, pointer.revision)
            change = _change(
                job,
                LocalJobState.SUCCEEDED,
                job.stage,
                self._clock(),
                snapshot_id=published_receipt.snapshot_id,
                receipt_id=published_receipt.receipt_id,
            )
            self._controls.finish_resume(final_claim(), job_id, actor, _owner(job), change)
            return self._jobs.inspect_job(job_id, actor)

    def reconcile_unknown(
        self,
        attempt_id: str,
        proof: LocalCleanupProof,
        actor: Principal,
    ) -> LocalAttempt:
        if self._actors.current_principal(actor.actor_ref) != actor:
            raise LocalRepositoryError(LocalErrorCode.UNAUTHORIZED)
        attempt = self._queries.get_attempt(attempt_id, actor)
        actual = self._native.inspect_local_cleanup(attempt)
        if (
            not proof.checked_at_utc <= actual.checked_at_utc <= self._clock()
            or actual.attempt_id != attempt_id
            or actual.active_process_count != 0
            or not actual.containment_verified
            or replace(proof, checked_at_utc=actual.checked_at_utc) != actual
        ):
            raise LocalRepositoryError(LocalErrorCode.CLEANUP_UNKNOWN)
        return self._jobs.reconcile_attempt(attempt_id, actual, actor)
