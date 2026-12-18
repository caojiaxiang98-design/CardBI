"""Inert callback scheduler; qualification/engines/source authority belong to host.

Callbacks MUST be bounded one-tick operations, not queue-draining loops. Source
and collection run on the start caller's thread; this module never transfers a
native mutex. Heartbeat must publish cached qualification only, never re-probe.
"""

from collections.abc import Callable
from datetime import datetime, timedelta
from enum import StrEnum
from math import isfinite
from threading import Event, Lock, Thread, current_thread, get_ident
from time import monotonic


class SchedulerCode(StrEnum):
    STARTUP_FAILED = "STARTUP_FAILED"
    NOT_RUNNING = "NOT_RUNNING"
    WRONG_TICK_THREAD = "WRONG_TICK_THREAD"
    TICK_ACTIVE = "TICK_ACTIVE"
    CLOCK_INVALID = "CLOCK_INVALID"
    COLLECTION_FAILED = "COLLECTION_FAILED"
    SOURCE_FAILED = "SOURCE_FAILED"
    BUILD_FAILED = "BUILD_FAILED"
    ARCHIVE_FAILED = "ARCHIVE_FAILED"
    HEARTBEAT_FAILED = "HEARTBEAT_FAILED"
    SHUTDOWN_INCOMPLETE = "SHUTDOWN_INCOMPLETE"


class SchedulerError(RuntimeError):
    """Safe fixed code only. Never retain a callback exception or its text."""

    def __init__(self, code: SchedulerCode) -> None:
        self.code = code
        super().__init__(code.value)


class Scheduler:
    """Explicit start/tick/close, three independent nonoverlapping daemon lanes.

    startup raises (or returns False) on failed qualification; it runs once.
    heartbeat/build/archive take no arguments; collection/source take UTC now.
    Tick return values are ignored: each lane invokes once then waits, even when
    work was found. No callback deadline is enforced by unsafe thread termination.
    After close failure host MUST keep dependencies alive until shutdown_complete
    and a subsequent close succeeds. This class never disposes host resources.
    Legacy source-owned daemons are outside shutdown_complete: host must ALSO
    close the legacy worker after this scheduler before disposing shared engines.
    """

    def __init__(
        self,
        startup: Callable[[], object],
        heartbeat: Callable[[], object],
        source_tick: Callable[[datetime], object],
        collection_tick: Callable[[datetime], object],
        build_tick: Callable[[], object],
        archive_tick: Callable[[], object],
        *,
        clock: Callable[[], datetime],
        heartbeat_interval: float = 5.0,
        pump_interval: float = 0.5,
        join_timeout: float = 1.0,
    ) -> None:
        for value, upper in ((heartbeat_interval, 5.0), (pump_interval, 5.0), (join_timeout, 5.0)):
            if isinstance(value, bool) or not isfinite(value) or not 0.001 <= value <= upper:
                raise ValueError("INVALID_SCHEDULER_POLICY")
        self._startup, self._heartbeat = startup, heartbeat
        self._source, self._collection = source_tick, collection_tick
        self._build, self._archive, self._clock = build_tick, archive_tick, clock
        self._heartbeat_interval, self._pump_interval = heartbeat_interval, pump_interval
        self._join_timeout = join_timeout
        self._lock, self._stop = Lock(), Event()
        self._state = "new"
        self._starting = self._ticking = self._foreground_failed = False
        self._owner: int | None = None
        self._threads: list[Thread] = []
        self._finished: dict[Thread, Event] = {}
        self._attempted: set[Thread] = set()
        self._errors: set[SchedulerCode] = set()

    @property
    def errors(self) -> tuple[SchedulerCode, ...]:
        """Bounded historical error set; a recovered heartbeat clears no history."""
        with self._lock:
            return tuple(sorted(self._errors))

    @property
    def shutdown_complete(self) -> bool:
        with self._lock:
            return (
                self._state == "closed"
                and not self._starting
                and not self._ticking
                and not any(
                    thread.is_alive()
                    or thread in self._attempted
                    and not self._finished[thread].is_set()
                    for thread in self._threads
                )
            )

    def _error(self, code: SchedulerCode) -> None:
        with self._lock:
            self._errors.add(code)

    def start(self) -> None:
        with self._lock:
            if self._state == "running":
                return
            if self._state != "new":
                raise SchedulerError(SchedulerCode.NOT_RUNNING)
            self._state, self._starting, self._owner = "starting", True, get_ident()
        failed = False
        try:
            failed = self._startup() is False
        except BaseException:
            failed = True
        with self._lock:
            if failed:
                self._starting = False
                self._errors.add(SchedulerCode.STARTUP_FAILED)
                if self._state != "closed":
                    self._state = "failed"
                raise SchedulerError(SchedulerCode.STARTUP_FAILED)
            if self._stop.is_set():
                self._starting = False
                raise SchedulerError(SchedulerCode.NOT_RUNNING)
        try:
            for name, callback, code, interval, recover in (
                (
                    "heartbeat",
                    self._heartbeat,
                    SchedulerCode.HEARTBEAT_FAILED,
                    self._heartbeat_interval,
                    True,
                ),
                ("build", self._build, SchedulerCode.BUILD_FAILED, self._pump_interval, False),
                (
                    "archive",
                    self._archive,
                    SchedulerCode.ARCHIVE_FAILED,
                    self._pump_interval,
                    False,
                ),
            ):
                finished = Event()
                thread = Thread(
                    target=self._lane_owned,
                    args=(finished, callback, code, interval, recover),
                    name=f"cardbi-scheduler-{name}",
                    daemon=True,
                )
                with self._lock:
                    if self._stop.is_set():
                        raise SchedulerError(SchedulerCode.NOT_RUNNING)
                    self._threads.append(thread)
                    self._finished[thread] = finished
                    self._attempted.add(thread)
                thread.start()  # no registry lock across a potentially unknown ACK
            with self._lock:
                if self._stop.is_set():
                    raise SchedulerError(SchedulerCode.NOT_RUNNING)
                self._state = "running"
        except BaseException:
            self.request_stop()
            with self._lock:
                self._errors.add(SchedulerCode.STARTUP_FAILED)
            raise SchedulerError(SchedulerCode.STARTUP_FAILED) from None
        finally:
            with self._lock:
                self._starting = False

    def _lane_owned(
        self,
        finished: Event,
        callback: Callable[[], object],
        code: SchedulerCode,
        interval: float,
        recover: bool,
    ) -> None:
        try:
            self._lane(callback, code, interval, recover)
        finally:
            finished.set()

    def _lane(
        self,
        callback: Callable[[], object],
        code: SchedulerCode,
        interval: float,
        recover: bool,
    ) -> None:
        while not self._stop.is_set():
            try:
                callback()
            except BaseException:
                # Even SystemExit from an injected background callback is safely
                # visible; no threading traceback may print its secret payload.
                self._error(code)
                if not recover:
                    return
            if self._stop.wait(interval):
                return

    def _now(self) -> datetime:
        invalid = False
        try:
            now = self._clock()
            invalid = not isinstance(now, datetime) or now.utcoffset() != timedelta(0)
        except BaseException:
            invalid = True
        if invalid:
            self._error(SchedulerCode.CLOCK_INVALID)
            raise SchedulerError(SchedulerCode.CLOCK_INVALID)
        return now

    def tick(self) -> None:
        with self._lock:
            if self._state != "running" or self._foreground_failed:
                raise SchedulerError(SchedulerCode.NOT_RUNNING)
            if get_ident() != self._owner:
                raise SchedulerError(SchedulerCode.WRONG_TICK_THREAD)
            if self._ticking:
                raise SchedulerError(SchedulerCode.TICK_ACTIVE)
            self._ticking = True
        code = SchedulerCode.COLLECTION_FAILED
        failed = False
        try:
            if not self._stop.is_set():
                self._collection(self._now())
            code = SchedulerCode.SOURCE_FAILED
            if not self._stop.is_set():
                self._source(self._now())  # preserve original native mutex thread
        except SchedulerError as error:
            code, failed = error.code, True
        except BaseException:
            failed = True
        finally:
            with self._lock:
                self._ticking = False
                if failed:
                    self._foreground_failed = True
                    self._errors.add(code)
        if failed:
            raise SchedulerError(code)

    def request_stop(self) -> None:
        """Close admission and signal lanes; no joins, callbacks or external I/O."""
        self._stop.set()
        with self._lock:
            self._state = "closed"

    def close(self) -> None:
        """Signal stop then join owned threads within one total monotonic budget.

        A live startup/foreground callback also makes shutdown incomplete. Calling
        close again after callbacks exit is supported; restart never is.
        """
        self.request_stop()
        with self._lock:
            threads = tuple(self._threads)
        deadline = monotonic() + self._join_timeout
        for thread in threads:
            if thread is not current_thread() and thread.ident is not None:
                thread.join(max(0.0, deadline - monotonic()))
        if not self.shutdown_complete:
            self._error(SchedulerCode.SHUTDOWN_INCOMPLETE)
            raise SchedulerError(SchedulerCode.SHUTDOWN_INCOMPLETE)
