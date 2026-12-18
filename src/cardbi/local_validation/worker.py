"""One bounded control pump, one background job and a real domain OS mutex."""

from collections.abc import Callable
import ctypes
from ctypes import wintypes
from datetime import datetime
from hashlib import sha256
import os
from threading import Event, Lock, Thread, get_ident
from time import monotonic
from typing import Protocol, TypeVar

from cardbi.contracts.access import ApplicationRole, Principal
from cardbi.contracts.report_input import _text, _utc
from cardbi.local_validation.contracts import LocalErrorCode, LocalJob
from cardbi.local_validation.control_contracts import (
    ControlTerminalState,
    DimensionsPayload,
    LocalControlClaim,
    LocalQueuedPreflight,
    PreviewPayload,
    ReconcilePayload,
    ResumePayload,
    RetryPayload,
)
from cardbi.local_validation.coordinator import LocalCoordinator
from cardbi.local_validation.planning import LocalPlanningService, _error_code, utc_now
from cardbi.local_validation.ports import (
    LocalActorAuthority,
    LocalControlRepository,
    LocalJobRepository,
    LocalNativeCleanupInspector,
    LocalQueryRepository,
)
from cardbi.local_validation.recovery import LocalOfflineRecovery, _JobLeaseOwner
from cardbi.local_validation.repository import LocalRepositoryError

_Result = TypeVar("_Result")


class _WorkerJobs(LocalJobRepository, Protocol):
    """Worker-only metadata maintenance; no shared ports/HTTP capability change."""

    def maintain_expired_owners(self, now: datetime) -> bool: ...


class _NativeDomainMutex:
    """Nonblocking Windows ownership; never transfers an owned handle to a thread.

    The Global namespace also covers separate Windows logon sessions for the same
    configured data domain. Default security is inherited; no ACL is changed.
    Abandonment is refused, with the acquired abandoned handle released/closed.
    The existing DB gate/unresolved source guards remain mandatory.
    """

    def __init__(self, data_domain: str, source: str) -> None:
        _text(data_domain, 255)
        if (
            source != "card_order2.v1"
            or data_domain != data_domain.strip()
            or any(ord(c) < 32 for c in data_domain)
        ):
            raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
        key = sha256(
            b"cardbi.local-native-domain.v1\n"
            + data_domain.casefold().encode()
            + b"\0"
            + source.encode()
        ).hexdigest()
        self._name = "Global\\CardBI.LocalValidation." + key
        self._kernel: ctypes.WinDLL | None = None
        self._handle: int | None = None
        self._thread: int | None = None

    def acquire(self) -> bool:
        if os.name != "nt" or self._handle is not None:
            return False
        kernel: ctypes.WinDLL | None = None
        handle: int | None = None
        retained, abandoned = False, False
        try:
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
            kernel.CreateMutexW.restype = wintypes.HANDLE
            kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel.WaitForSingleObject.restype = wintypes.DWORD
            kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
            kernel.ReleaseMutex.restype = wintypes.BOOL
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle.restype = wintypes.BOOL
            handle = kernel.CreateMutexW(None, False, self._name)
            if not handle:
                return False
            status = kernel.WaitForSingleObject(handle, 0)
            if status != 0:
                abandoned = status == 0x80  # WAIT_ABANDONED grants native ownership.
                return False
            self._kernel, self._handle, self._thread = kernel, handle, get_ident()
            retained = True
            return True
        except Exception:
            return False
        finally:
            if not retained and handle is not None and kernel is not None:
                try:
                    if abandoned:
                        kernel.ReleaseMutex(handle)
                except Exception:
                    pass
                finally:
                    try:
                        kernel.CloseHandle(handle)
                    except Exception:
                        pass  # Refused acquisition never grants source work.

    def release(self) -> None:
        if self._handle is None:
            return
        if self._thread != get_ident() or self._kernel is None:
            raise LocalRepositoryError(LocalErrorCode.LEASE_LOST)
        kernel, handle = self._kernel, self._handle
        self._kernel, self._handle, self._thread = None, None, None
        released = kernel.ReleaseMutex(handle)
        closed = kernel.CloseHandle(handle)
        if not released or not closed:
            raise LocalRepositoryError(LocalErrorCode.LEASE_LOST)


class _ControlLease:
    """Renew one control independently; freeze the latest exact claim at closing."""

    def __init__(
        self,
        controls: LocalControlRepository,
        claim: LocalControlClaim,
        clock: Callable[[], datetime],
    ) -> None:
        self._controls, self._claim, self._clock = controls, claim, clock
        self._stop, self._lock = Event(), Lock()
        self._failed = False
        self._start_attempted = False
        self._finished = Event()
        self._thread = Thread(
            target=self._renew_owned, name="cardbi-local-control-lease", daemon=True
        )

    def _renew_owned(self) -> None:
        try:
            self._renew()
        except BaseException:
            self._failed = True
        finally:
            self._finished.set()

    def _renew(self) -> None:
        while not self._stop.wait(5):
            if not self._renew_claim():
                return

    def _renew_claim(self) -> bool:
        with self._lock:
            if self._stop.is_set():
                return False
            try:
                self._claim = self._controls.renew_control(self._checked_claim(), self._clock())
            except Exception:
                self._failed = True
                return False
            return True

    def _checked_claim(self) -> LocalControlClaim:
        # Caller holds _lock. A failed renewal cannot be healed by a later read.
        if self._failed or self._clock() >= self._claim.lease_expires_at_utc:
            raise LocalRepositoryError(LocalErrorCode.LEASE_LOST)
        return self._claim

    def call(self, operation: Callable[[LocalControlClaim], _Result]) -> _Result:
        """Keep the latest exact claim stable for a whole nonterminal adapter call."""
        with self._lock:
            if self._stop.is_set():
                raise LocalRepositoryError(LocalErrorCode.LEASE_LOST)
            return operation(self._checked_claim())

    def closing_claim(self) -> LocalControlClaim:
        self._stop.set()
        with self._lock:
            return self._checked_claim()

    def __enter__(self) -> "_ControlLease":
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
        return self._thread.is_alive() or (self._start_attempted and not self._finished.is_set())

    def close(self, *, timeout: float) -> None:
        self.request_stop()
        if self._thread.ident is not None and self._thread.ident != get_ident():
            self._thread.join(timeout=max(0.0, timeout))
        if self.alive:
            raise RuntimeError("LOCAL_WORKER_SHUTDOWN_PENDING")

    def request_stop(self) -> None:
        self._stop.set()


class _SourceStart:
    """An owned source start, including construction and an unknown start ACK."""

    def __init__(self) -> None:
        self.thread: Thread | None = None
        self.constructing = True
        self.attempted = False
        self.finished = Event()

    @property
    def pending(self) -> bool:
        return (
            self.constructing
            or self.attempted
            and not self.finished.is_set()
            or self.thread is not None
            and self.thread.is_alive()
        )

    def join(self, timeout: float) -> None:
        thread = self.thread
        if thread is not None and thread.ident is not None and thread.ident != get_ident():
            thread.join(timeout)


class LocalWorker:
    def __init__(
        self,
        worker_id: str,
        jobs: _WorkerJobs,
        queries: LocalQueryRepository,
        controls: LocalControlRepository,
        planning: LocalPlanningService,
        coordinator: LocalCoordinator,
        recovery: LocalOfflineRecovery,
        *,
        actor_authority: LocalActorAuthority,
        native_inspector: LocalNativeCleanupInspector,
        data_domain: str,
        source: str = "card_order2.v1",
        clock: Callable[[], datetime] = utc_now,
        lease_owner: _JobLeaseOwner | None = None,
    ) -> None:
        _text(worker_id, 128)
        _NativeDomainMutex(data_domain, source)  # validate configured domain, no handle yet
        self._worker_id, self._jobs, self._queries = worker_id, jobs, queries
        self._controls, self._planning = controls, planning
        self._coordinator, self._recovery = coordinator, recovery
        self._actors, self._native = actor_authority, native_inspector
        self._domain, self._source, self._clock = data_domain, source, clock
        self._active: Thread | None = None
        self._source_starts: list[_SourceStart] = []
        self._tick_lock = Lock()
        self._closing = Event()
        self._control_leases: list[_ControlLease] = []
        self._lease_owner = lease_owner if lease_owner is not None else _JobLeaseOwner()
        self._last_error: LocalErrorCode | None = None

    @property
    def last_error(self) -> LocalErrorCode | None:
        return self._last_error

    def _principal(self, actor_ref: str, institutions: tuple[str, ...]) -> Principal:
        actor = self._actors.current_principal(actor_ref)
        if (
            not isinstance(actor, Principal)
            or actor.actor_ref != actor_ref
            or actor.role is not ApplicationRole.ADMINISTRATOR
            or not set(institutions) <= set(actor.institution_ids)
        ):
            raise LocalRepositoryError(LocalErrorCode.UNAUTHORIZED)
        return actor

    def tick(self, now: datetime) -> bool:
        _utc(now)
        if self._closing.is_set():
            return False
        if not self._tick_lock.acquire(blocking=False):
            return False
        try:
            if self._closing.is_set():
                return False
            self._source_starts = [entry for entry in self._source_starts if entry.pending]
            self._control_leases = [lease for lease in self._control_leases if lease.alive]
            if self._control_leases:
                return False  # A prior bounded exit still owns a database callback.
            maintained = self._jobs.maintain_expired_owners(now)
            processed = self._pump_control(now) or maintained
            if self._source_pending():
                return processed
            self._lease_owner.ensure_available()
            candidate = self._queries.peek_queued_for_preflight(now)
            if candidate is None:
                return processed
            job, plan = candidate.job, candidate.plan
            if not self._precheck(candidate, now):
                return True
            if self._closing.is_set():
                return processed
            entry = _SourceStart()
            self._source_starts.append(entry)  # register BEFORE construction/start
            try:
                entry.thread = Thread(
                    target=self._run_owned,
                    args=(entry, job, plan.plan_sha256, candidate.coverage_state_sha256),
                    name="cardbi-local-source-job",
                    daemon=True,
                )
                self._active = entry.thread  # retained compatibility/latest view, not authority
                if self._closing.is_set():
                    return processed  # positively unattempted, no target can enter
                entry.attempted = True
                entry.thread.start()
            finally:
                entry.constructing = False
            return True
        except Exception as error:
            self._last_error = _error_code(error)
            return False
        finally:
            self._tick_lock.release()

    def _source_pending(self) -> bool:
        return any(entry.pending for entry in self._source_starts) or (
            self._active is not None and self._active.is_alive()
        )

    def request_stop(self) -> None:
        """Signal owned work only; no joins, repository calls or new claims."""
        self._closing.set()
        self._lease_owner.request_stop()
        for lease in tuple(self._control_leases):
            lease.request_stop()

    def close(self, *, timeout: float = 2.0) -> None:
        """Join owned source/control/job monitors before shared resource disposal."""
        if type(timeout) not in (int, float) or not 0 < timeout <= 10:
            raise ValueError("LOCAL_WORKER_SHUTDOWN_INVALID")
        self.request_stop()
        deadline = monotonic() + timeout
        # Revoke runner lease callbacks BEFORE waiting for source/foreground.
        # This first call is a signal, never proof that resources are quiescent.
        try:
            self._lease_owner.close(timeout=0)
        except RuntimeError as error:
            if str(error) != "LOCAL_WORKER_SHUTDOWN_PENDING":
                raise
        if not self._tick_lock.acquire(timeout=max(0.0, deadline - monotonic())):
            raise RuntimeError("LOCAL_WORKER_SHUTDOWN_PENDING")
        try:
            active = self._active
            sources = tuple(self._source_starts)
            leases = tuple(self._control_leases)
        finally:
            self._tick_lock.release()
        pending = False
        for lease in leases:
            try:
                lease.close(timeout=max(0.0, deadline - monotonic()))
            except RuntimeError:
                pending = True
        for source in sources:
            source.join(max(0.0, deadline - monotonic()))
            if source.pending:
                pending = True
        # Keep support for explicitly supplied legacy/test active threads, but
        # never let the latest pointer discard a registered earlier attempt.
        if active is not None and not any(source.thread is active for source in sources):
            if active.ident is None or active.ident == get_ident():
                pending = True
            else:
                active.join(max(0.0, deadline - monotonic()))
                pending = pending or active.is_alive()
        try:
            self._lease_owner.close(timeout=max(0.0, deadline - monotonic()))
        except RuntimeError:
            pending = True
        if pending:
            raise RuntimeError("LOCAL_WORKER_SHUTDOWN_PENDING")

    def _precheck(self, candidate: LocalQueuedPreflight, now: datetime) -> bool:
        job, plan = candidate.job, candidate.plan
        try:
            actor = self._principal(job.actor_ref, job.request.institution_ids)
        except Exception as error:
            if isinstance(error, LookupError) or _error_code(error) in (
                LocalErrorCode.UNAUTHORIZED,
                LocalErrorCode.AUTHENTICATION_REQUIRED,
            ):
                self._controls.reject_unavailable_actor(job.job_id, plan.plan_sha256, now)
                return False
            raise
        try:
            self._planning.check_queued(candidate, actor)
        except Exception as error:
            self._jobs.reject_queued_preflight(
                job.job_id, actor, plan.plan_sha256, _error_code(error), now
            )
            return False
        return True

    def _run_owned(
        self, entry: _SourceStart, candidate: LocalJob, digest: str, coverage_stamp: str
    ) -> None:
        try:
            if not self._closing.is_set():
                self._run(candidate, digest, coverage_stamp)
        except BaseException as error:
            self._last_error = (
                _error_code(error) if isinstance(error, Exception) else LocalErrorCode.SOURCE_FAILED
            )
        finally:
            entry.finished.set()

    def _run(self, candidate: LocalJob, digest: str, coverage_stamp: str) -> None:
        if self._closing.is_set():
            return
        mutex = _NativeDomainMutex(self._domain, self._source)
        if not mutex.acquire():
            self._last_error = LocalErrorCode.LEASE_LOST
            return
        try:
            # Acquisition, exact claim, source and release all run on this same
            # thread. A busy mutex never allocates an attempt or source budget.
            if self._closing.is_set():
                return
            now = self._clock()
            current = self._queries.peek_queued_for_preflight(now)
            if self._closing.is_set():
                return
            if (
                current is None
                or current.job.job_id != candidate.job_id
                or current.plan.plan_sha256 != digest
                or current.coverage_state_sha256 != coverage_stamp
                or not self._precheck(current, now)
            ):
                return
            self._lease_owner.ensure_available()
            if self._closing.is_set():
                return
            job = self._jobs.claim_prechecked(
                candidate.job_id, self._worker_id, self._clock(), digest, coverage_stamp
            )
            if job is not None:
                self._coordinator.run_claimed(job)
        except Exception as error:
            self._last_error = _error_code(error)
        finally:
            try:
                mutex.release()
            except Exception:
                self._last_error = LocalErrorCode.LEASE_LOST

    def _pump_control(self, now: datetime) -> bool:
        claim = self._controls.claim_control(self._worker_id, now)
        if claim is None:
            return False
        owned_lease = _ControlLease(self._controls, claim, self._clock)
        self._control_leases.append(owned_lease)
        if self._closing.is_set():
            owned_lease.request_stop()
            raise LocalRepositoryError(LocalErrorCode.LEASE_LOST)
        with owned_lease as lease:
            try:
                work = lease.call(self._controls.load_control)
                actor = self._actors.current_principal(work.actor_ref)
                if actor.actor_ref != work.actor_ref:
                    raise LocalRepositoryError(LocalErrorCode.UNAUTHORIZED)
                payload = work.payload
                if isinstance(payload, (PreviewPayload, DimensionsPayload)):
                    plan, options = self._planning.propose(payload.spec, actor)
                    self._controls.finish_plan(lease.closing_claim(), plan, options)
                elif isinstance(payload, RetryPayload):
                    plan = self._planning.retry_preview(
                        payload.attempt_id,
                        payload.reason,
                        actor,
                        remote_risk_accepted=payload.remote_risk_accepted,
                    )
                    self._controls.finish_plan(lease.closing_claim(), plan, None)
                elif isinstance(payload, ReconcilePayload):
                    attempt = self._queries.get_attempt(payload.attempt_id, actor)
                    proof = self._native.inspect_local_cleanup(attempt)
                    self._controls.finish_reconcile(lease.closing_claim(), proof, actor)
                elif isinstance(payload, ResumePayload):
                    if self._source_pending():
                        # Durable deferral: no effect/T; reclaim after the bounded
                        # existing lease expires. No source-capable executor call.
                        return True
                    self._recovery.resume(
                        payload.job_id,
                        actor,
                        claim=claim,
                        closing_claim=lease.closing_claim,
                        claim_operation=lease.call,
                    )
                return True
            except Exception as error:
                code = _error_code(error)
            self._last_error = code
            state = (
                ControlTerminalState.UNKNOWN
                if code
                in (
                    LocalErrorCode.COMMIT_UNKNOWN,
                    LocalErrorCode.CLEANUP_UNKNOWN,
                    LocalErrorCode.LEASE_LOST,
                )
                else ControlTerminalState.FAILED
            )
            self._controls.finish_control(lease.closing_claim(), state, code)
            return True
