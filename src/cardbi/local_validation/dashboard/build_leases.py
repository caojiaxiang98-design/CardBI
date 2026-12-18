"""Metadata-only renewable build leases, quiesced before every build-lock gate."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from threading import Event, Lock, RLock, Thread, current_thread
from time import monotonic
from typing import Protocol
from sqlalchemy import Connection

from cardbi.contracts.access import Principal
from cardbi.contracts.report_input import _utc
from cardbi.contracts.report_facts import FixedInputBundle
from cardbi.local_validation.contracts import LocalErrorCode
from cardbi.local_validation.repository import LocalRepositoryError, _fail
from .build_contracts import BuildLease, BuildStore, authorize
from .dataset_contracts import DashboardDataset
from .publication_contracts import BuildRecord, CommitUnknown, DashboardWriteContext
from .publication_ports import DatasetStore, DatasetTransaction, HeldInputs, InputHolds


class RenewalTask(Protocol):
    def stop(self) -> None:
        """Boundedly stop/join the callback before returning, or raise fail-closed."""
        ...


class RenewalScheduler(Protocol):
    """Trusted factory: native tasks register with the supplied lifecycle owner before start."""

    def start(self, interval: float, callback: Callable[[], None]) -> RenewalTask: ...


@dataclass
class _KeeperContext:
    keeper: "_BuildLease"
    active: bool = True


class BuildRenewalOwner:
    """Explicit runtime authority over keeper contexts AND every native renewal task.

    Stop invalidates authority without I/O. Close never equates pump/receipt
    completion with thread completion, and never drops an unknown start ACK.
    """

    def __init__(self) -> None:
        self._lock, self._closed = Lock(), False
        self._contexts: list[_KeeperContext] = []
        self._tasks: list[_ThreadTask] = []

    def _prune(self) -> None:
        self._contexts = [entry for entry in self._contexts if entry.active]
        self._tasks = [task for task in self._tasks if task.pending]

    def _register_task(self, task: "_ThreadTask") -> None:
        with self._lock:
            self._prune()
            if self._closed:
                _fail(LocalErrorCode.LEASE_LOST)
            self._tasks.append(task)

    @contextmanager
    def hold(self, keeper: "_BuildLease") -> Iterator[None]:
        entry = _KeeperContext(keeper)
        with self._lock:
            self._prune()
            if self._closed or not self._contexts and self._tasks:
                _fail(LocalErrorCode.LEASE_LOST)
            self._contexts.append(entry)
        try:
            yield  # BEFORE initial checkpoint/renewal/preparation
        finally:
            with self._lock:
                entry.active = False
                self._prune()

    def request_stop(self) -> None:
        with self._lock:
            self._closed = True
            contexts, tasks = tuple(self._contexts), tuple(self._tasks)
        for entry in contexts:
            entry.keeper.request_stop()
        for task in tasks:
            task.request_stop()

    def close(self, *, timeout: float = 1.0) -> None:
        if type(timeout) not in (int, float) or not isfinite(timeout) or not 0 <= timeout <= 5:
            raise ValueError("INVALID_BUILD_LEASE_POLICY")
        deadline = monotonic() + timeout
        self.request_stop()
        with self._lock:
            tasks = tuple(self._tasks)
        for task in tasks:
            task.join(max(0.0, deadline - monotonic()))
        with self._lock:
            self._prune()
            if self._contexts or self._tasks:
                raise RuntimeError("LOCAL_WORKER_SHUTDOWN_PENDING") from None


class _ThreadTask:
    def __init__(
        self,
        interval: float,
        callback: Callable[[], None],
        timeout: float,
        owner: BuildRenewalOwner,
    ) -> None:
        self._stop = Event()
        self._finished = Event()
        self._timeout = timeout
        self._thread: Thread | None = None
        self._constructing, self._attempted, self._failed = True, False, False

        def run() -> None:
            try:
                while not self._stop.wait(interval):
                    callback()
            except BaseException:
                self._failed = True  # safe veto, no arbitrary background traceback
            finally:
                self._finished.set()

        try:
            owner._register_task(self)  # even Thread construction can fail/block
            self._thread = Thread(target=run, name="cardbi-build-lease", daemon=True)
            if self._stop.is_set():
                _fail(LocalErrorCode.LEASE_LOST)
            self._attempted = True
            self._thread.start()
        except BaseException:
            self.request_stop()
            raise LocalRepositoryError(LocalErrorCode.LEASE_LOST) from None
        finally:
            self._constructing = False

    @property
    def pending(self) -> bool:
        return (
            self._constructing
            or self._attempted
            and not self._finished.is_set()
            or self._thread is not None
            and self._thread.is_alive()
        )

    def request_stop(self) -> None:
        self._stop.set()

    def join(self, timeout: float) -> None:
        thread = self._thread
        if thread is not None and thread is not current_thread() and thread.ident is not None:
            thread.join(timeout)

    def stop(self) -> None:
        self.request_stop()
        self.join(self._timeout)
        if self.pending or self._failed:
            _fail(LocalErrorCode.LEASE_LOST)


class ThreadRenewalScheduler:
    """Own daemon only; injected engine must retain bounded pool/DB timeouts."""

    def __init__(
        self,
        *,
        join_timeout: float = 1.0,
        owner: BuildRenewalOwner | None = None,
    ) -> None:
        if not 0.01 <= join_timeout <= 5:
            raise ValueError("INVALID_LEASE_SCHEDULER")
        self._timeout = join_timeout
        self.owner = owner if owner is not None else BuildRenewalOwner()

    def start(self, interval: float, callback: Callable[[], None]) -> RenewalTask:
        if not isfinite(interval) or interval <= 0:
            raise ValueError("INVALID_BUILD_LEASE_POLICY")
        return _ThreadTask(interval, callback, self._timeout, self.owner)

    def request_stop(self) -> None:
        self.owner.request_stop()

    def close(self, *, timeout: float = 1.0) -> None:
        self.owner.close(timeout=timeout)


class _BuildLease:
    def __init__(
        self,
        repository: BuildStore,
        record: BuildRecord,
        *,
        actors: Callable[[str], Principal],
        clock: Callable[[], datetime],
        scheduler: RenewalScheduler,
    ) -> None:
        self._repo, self._actors, self._clock, self._scheduler = (
            repository,
            actors,
            clock,
            scheduler,
        )
        self._record, self._until = record, record.expires_at_utc
        self._mutex = RLock()  # NEVER held across metadata I/O or callback join
        self._failure: LocalErrorCode | None = None
        self._task: RenewalTask | None = None
        self._depth = 0
        self._closed, self._done = False, False

    @property
    def record(self) -> BuildRecord:
        with self._mutex:
            return self._record

    def _failed(self, error: Exception) -> None:
        code = (
            error.code if isinstance(error, LocalRepositoryError) else LocalErrorCode.COMMIT_UNKNOWN
        )
        if isinstance(error, CommitUnknown):
            code = LocalErrorCode.COMMIT_UNKNOWN
        with self._mutex:
            if self._failure is None:
                self._failure = code

    def _now(self) -> datetime:
        now = self._clock()
        _utc(now)
        return now

    def _actor(self, record: BuildRecord) -> Principal:
        actor = self._actors(record.actor_ref)
        if actor.actor_ref != record.actor_ref:
            _fail(LocalErrorCode.UNAUTHORIZED)
        authorize(actor, record.scope)
        return actor

    def _check(self, *, allow_done: bool = False) -> None:
        with self._mutex:
            record, until, failure, closed, done = (
                self._record,
                self._until,
                self._failure,
                self._closed,
                self._done,
            )
        if failure is not None:
            _fail(failure)
        if closed or done and not allow_done:
            _fail(LocalErrorCode.LEASE_LOST)
        self._actor(record)
        if done and allow_done:
            return  # historical successful commit, not a renewed live lease
        if (
            record.owner is None
            or record.lease_expires_at_utc is None
            or record.state != "running"
            or self._now() >= min(until, record.expires_at_utc, record.lease_expires_at_utc)
        ):
            _fail(LocalErrorCode.LEASE_LOST)

    def assert_valid(self) -> None:
        try:
            self._check()
        except Exception as error:
            self._failed(error)
            raise

    def request_stop(self) -> None:
        with self._mutex:
            if self._failure is None:
                self._failure = LocalErrorCode.LEASE_LOST

    def _adopt(self, updated: BuildRecord, *, allow_done: bool = False) -> None:
        old = self.record
        if (updated.build_id, updated.actor_ref, updated.scope, updated.owner, updated.fence) != (
            old.build_id,
            old.actor_ref,
            old.scope,
            old.owner,
            old.fence,
        ) or updated.expires_at_utc > old.expires_at_utc:
            _fail(LocalErrorCode.LEASE_LOST)
        if updated.state != "running" and not (allow_done and updated.state == "succeeded"):
            _fail(LocalErrorCode.LEASE_LOST)
        with self._mutex:
            self._record = updated
            self._until = min(self._until, updated.expires_at_utc)
            self._done = updated.state == "succeeded"

    def _renew(self) -> None:
        self.assert_valid()
        record = self.record
        actor = self._actor(record)
        with self._mutex:
            limit = min(self._until, record.expires_at_utc)
        updated = self._repo.renew(record, actor=actor, valid_until=limit)
        if updated.lease_expires_at_utc is None or updated.lease_expires_at_utc > min(
            limit, updated.expires_at_utc
        ):
            _fail(LocalErrorCode.LEASE_LOST)
        self._adopt(updated)
        self.assert_valid()

    def _tick(self) -> None:
        with self._mutex:
            inactive = self._closed or self._done or self._failure is not None
        if inactive:
            return
        try:
            self._renew()
        except BaseException as error:
            self._failed(
                error
                if isinstance(error, Exception)
                else LocalRepositoryError(LocalErrorCode.LEASE_LOST)
            )  # sticky: unknown renew is NOT retried or cleared

    def _pause(self) -> None:
        task = self._task
        if task is not None:
            try:
                task.stop()  # wait BEFORE acquiring any DB build lock
                self._task = None
            except Exception as error:
                self._failed(error)
                raise

    def _start(self) -> None:
        with self._mutex:
            inactive = self._closed or self._done or self._failure is not None
        if inactive or self._depth or self._task is not None:
            return
        self.assert_valid()
        record = self.record
        assert record.lease_expires_at_utc is not None
        interval = min(
            10.0, max(0.001, (record.lease_expires_at_utc - self._now()).total_seconds() / 3)
        )
        self._task = self._scheduler.start(interval, self._tick)

    def checkpoint(self) -> BuildRecord:
        if self._depth:
            self.assert_valid()  # no second connection renewal under the build lock
            return self.record
        self._pause()
        try:
            self._renew()
        except Exception as error:
            self._failed(error)
            raise
        self._start()
        return self.record

    def limit(self, valid_until: datetime) -> None:
        _utc(valid_until)
        with self._mutex:
            tighter = valid_until < self._until
        if not tighter:
            self.assert_valid()
            return
        if self._depth:
            # Inputs must disclose deadlines before the SQL gate, never perform a
            # second-connection UPDATE while owning the publication row lock.
            _fail(LocalErrorCode.LEASE_LOST)
        self._pause()
        with self._mutex:
            self._until = min(self._until, valid_until)
        self.checkpoint()  # persists the tighter lease cap before more long work

    @contextmanager
    def gate(self) -> Iterator[None]:
        if self._depth:
            self.assert_valid()
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        self._pause()
        try:
            self._renew()
        except Exception as error:
            self._failed(error)
            raise
        self._depth = 1
        consumer_failed = False
        try:
            yield
        except BaseException:
            consumer_failed = True
            raise
        finally:
            self._depth = 0
            try:
                record = self.record
                # Refresh payload/snapshot/shortened expiry only AFTER releasing
                # the native write TX; never race a heartbeat across that gate.
                updated = self._repo.get(record.build_id, self._actor(record))
                self._adopt(updated, allow_done=True)
                self._check(allow_done=True)
            except Exception as error:
                self._failed(error)
                if not consumer_failed:
                    raise
            finally:
                try:
                    self._start()
                except Exception as error:
                    self._failed(error)
                    if not consumer_failed:
                        raise

    def close(self, *, consumer_failed: bool) -> None:
        try:
            self._pause()
            if not consumer_failed:
                self._check(allow_done=True)
        finally:
            with self._mutex:
                self._closed = True


class ThreadedBuildLeaseScopes:
    def __init__(
        self,
        repository: BuildStore,
        *,
        actors: Callable[[str], Principal],
        clock: Callable[[], datetime],
        scheduler: RenewalScheduler | None = None,
        owner: BuildRenewalOwner | None = None,
    ) -> None:
        self._repo, self._actors, self._clock = repository, actors, clock
        self.owner = (
            owner
            if owner is not None
            else scheduler.owner
            if isinstance(scheduler, ThreadRenewalScheduler)
            else BuildRenewalOwner()
        )
        if isinstance(scheduler, ThreadRenewalScheduler) and scheduler.owner is not self.owner:
            raise ValueError("INVALID_BUILD_LEASE_OWNER")
        self._scheduler = (
            scheduler if scheduler is not None else ThreadRenewalScheduler(owner=self.owner)
        )

    def request_stop(self) -> None:
        self.owner.request_stop()

    def close(self, *, timeout: float = 1.0) -> None:
        self.owner.close(timeout=timeout)

    @contextmanager
    def hold(self, record: BuildRecord) -> Iterator[BuildLease]:
        keeper = _BuildLease(
            self._repo, record, actors=self._actors, clock=self._clock, scheduler=self._scheduler
        )
        with self.owner.hold(keeper):
            try:
                keeper.checkpoint()
                yield keeper
            except BaseException:
                try:
                    keeper.close(consumer_failed=True)
                except Exception:
                    pass  # preserve the consumer/keeper failure; owner retains native tasks
                raise
            else:
                keeper.close(consumer_failed=False)


class LeaseDatasetStore:
    def __init__(self, store: DatasetStore, lease: BuildLease) -> None:
        self._store, self._lease = store, lease

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[DatasetTransaction]:
        if not write:
            with self._store.transaction() as tx:
                yield tx  # allow original-publication readback after keeper failure
        else:
            with self._lease.gate():
                with self._store.transaction(write=True) as tx:
                    yield tx


class _LeaseHeldInputs:
    def __init__(self, held: HeldInputs, lease: BuildLease) -> None:
        self._held, self._lease = held, lease
        self.bundle, self.valid_until = held.bundle, held.valid_until

    def attest(self, connection: Connection | None) -> FixedInputBundle:
        self._lease.assert_valid()
        result = self._held.attest(connection)
        self._lease.assert_valid()
        return result

    def before_commit(self) -> None:
        self._held.before_commit()
        self._lease.assert_valid()


class LeaseInputHolds:
    def __init__(self, inputs: InputHolds, lease: BuildLease) -> None:
        self._inputs, self._lease = inputs, lease

    @contextmanager
    def hold(
        self, context: DashboardWriteContext, dataset: DashboardDataset
    ) -> Iterator[HeldInputs]:
        self._lease.assert_valid()
        with self._inputs.hold(context, dataset) as held:
            self._lease.limit(held.valid_until)
            yield _LeaseHeldInputs(held, self._lease)
