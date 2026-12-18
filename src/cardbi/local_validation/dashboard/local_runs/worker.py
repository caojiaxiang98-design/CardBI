"""Serial Worker execution of confirmed local observations, never auto-retries."""

from datetime import UTC, date, datetime, timedelta
import logging
from threading import Event, Lock, Thread
from typing import Any

from cardbi.contracts.report_input import DateWindow
from cardbi.contracts.report_metrics import ReportFilters
from cardbi.local_validation.contracts import LocalReportSpec
from cardbi.local_validation.local_source_artifacts import LocalSourceArtifactStore
from cardbi.local_validation.native_cleanup import ProtectedLocalNativeCleanupInspector
from cardbi.local_validation.settings import LocalSettings
from cardbi.local_validation.ports import LocalQueryRepository
from cardbi.local_validation.worker import _NativeDomainMutex
from ..collection_contracts import authorize
from .report import write_run_report
from .source import attempt_for, collect_unit, reusable_unit


class RunLease:
    """Independent bounded renewal; lost authority is latched until execution ends."""

    def __init__(self, repository: Any, run: dict[str, Any], authorize_current: Any) -> None:
        self.repo, self.run, self.authorize = repository, run, authorize_current
        self.stop = Event()
        self.failed = False
        self.attempted = False
        self.finished = Event()
        self.lock = Lock()
        self.expiry = datetime.now(UTC) + timedelta(seconds=50)
        self.thread = Thread(target=self._owned_renew, name="cardbi-local-run-lease", daemon=True)

    @property
    def pending(self) -> bool:
        return self.attempted and (not self.finished.is_set() or self.thread.is_alive())

    def _owned_renew(self) -> None:
        try:
            self._renew()
        finally:
            self.finished.set()

    def _renew(self) -> None:
        while not self.stop.wait(5):
            started = datetime.now(UTC)
            try:
                self.authorize()
                valid = self.repo.renew(self.run["run_id"], self.run["owner"], self.run["fence"])
            except Exception:
                valid = False
            with self.lock:
                if not valid:
                    self.failed = True
                    return
                self.expiry = max(self.expiry, started + timedelta(seconds=50))

    def valid(self) -> bool:
        with self.lock:
            if datetime.now(UTC) >= self.expiry:
                self.failed = True
            return not self.failed and not self.stop.is_set()

    def __enter__(self) -> "RunLease":
        self.attempted = True
        try:
            self.thread.start()
        except BaseException:
            self.stop.set()  # An uncertain ACK never abandons a possible delayed thread.
            self.failed = True
            raise
        return self

    def __exit__(self, *args: object) -> None:
        self.stop.set()
        self.thread.join(5)
        if self.pending:
            self.failed = True


def _date(value: Any) -> str:
    return value.isoformat() if isinstance(value, date) else str(value)


class LocalRunPump:
    def __init__(self, settings: LocalSettings, repository: Any, *, actors: Any,
                 worker_id: str, data_domain: str, legacy_jobs: LocalQueryRepository | None) -> None:
        self.settings, self.repo, self.actors = settings, repository, actors
        self.worker_id, self.domain, self.legacy = worker_id, data_domain, legacy_jobs
        self.closing = Event()
        self.active = Event()
        self.admission = Lock()
        self.leases: list[RunLease] = []

    def request_stop(self) -> None:
        with self.admission:
            self.closing.set()
        for lease in tuple(self.leases):
            lease.stop.set()

    def close(self) -> None:
        self.request_stop()
        for lease in tuple(self.leases):
            if lease.thread.ident is not None:
                lease.thread.join(5)
        if self.active.is_set() or any(lease.pending for lease in self.leases):
            raise RuntimeError("LOCAL_WORKER_SHUTDOWN_PENDING")

    def tick(self, now: datetime) -> bool:
        with self.admission:
            if self.closing.is_set() or self.active.is_set():
                return False
            self.active.set()  # Own resources BEFORE native acquisition or blocking SQL.
        mutex = None
        owned = False
        try:
            mutex = _NativeDomainMutex(self.domain, self.settings.policy.source)
            owned = mutex.acquire()
            if not owned or self.closing.is_set():
                return False
            run = self.repo.claim(self.worker_id, lease_seconds=60)
            if run is None or self.closing.is_set():
                return False
            self._process(run)
            return True
        except Exception as error:
            # Never emit driver exception text, source responses or commands.
            logging.getLogger(__name__).warning("local_run_tick_failed class=%s", type(error).__name__)
            return False
        finally:
            if owned and mutex is not None:
                mutex.release()
            with self.admission:
                self.active.clear()
                self.leases = [lease for lease in self.leases if lease.pending]

    def _actor(self, run: dict[str, Any]) -> Any:
        actor = self.actors.current_principal(run["actor_ref"])
        if actor.actor_ref != run["actor_ref"]:
            raise ValueError("UNAUTHORIZED")
        authorize(actor, tuple(sorted({unit["institution_id"] for unit in run["units"]})))
        return actor

    def _legacy_guard(self, run: dict[str, Any], unit: dict[str, Any], actor: Any) -> None:
        if self.legacy is None:
            return
        day = date.fromisoformat(_date(unit["business_date"]))
        window = DateWindow(day, day)
        institutions = (unit["institution_id"],)
        spec = LocalReportSpec(window, None, institutions,
                               ReportFilters(window, institutions, (), (), (), (), (), (), (), ()))
        coverage = self.legacy.coverage(spec, actor)
        for current in coverage.units:
            if current.state.value == "in_flight":
                raise ValueError("RETRY_CONFIRMATION_REQUIRED")
            if current.attempt_id is not None:
                prior = self.legacy.get_attempt(current.attempt_id, actor)
                if prior.reserved_at_utc is not None:
                    if run.get("parent_run_id") is None:
                        raise ValueError("RETRY_CONFIRMATION_REQUIRED")
                    proof = ProtectedLocalNativeCleanupInspector(
                        LocalSourceArtifactStore(self.settings)).inspect_local_cleanup(prior)
                    if not proof.containment_verified or proof.active_process_count != 0:
                        raise ValueError("CLEANUP_UNKNOWN")

    def _release_unknown(self, parent: dict[str, Any], unit: dict[str, Any], actor: Any) -> None:
        if unit["state"] not in ("unknown", "reserved") or unit.get("source_slot") is None:
            return
        proof = ProtectedLocalNativeCleanupInspector(LocalSourceArtifactStore(self.settings)) \
            .inspect_local_cleanup(attempt_for(self.settings, parent, unit))
        self.repo.release_unknown(unit["attempt_id"], actor.actor_ref,
                                  containment_verified=proof.containment_verified,
                                  active_process_count=proof.active_process_count)

    def process(self, run: dict[str, Any]) -> None:
        with self.admission:
            if self.closing.is_set() or self.active.is_set():
                raise RuntimeError("LOCAL_WORKER_SHUTDOWN_PENDING")
            self.active.set()
        try:
            self._process(run)
        finally:
            with self.admission:
                self.active.clear()
                self.leases = [lease for lease in self.leases if lease.pending]

    def _process(self, run: dict[str, Any]) -> None:
        actor = self._actor(run)
        completed = []
        active: dict[str, Any] | None = None
        keeper = RunLease(self.repo, run, lambda: self._actor(run))
        self.leases.append(keeper)
        with keeper as lease:
            try:
                parent = self.repo.get(run["parent_run_id"], actor) if run.get("parent_run_id") else None
                priors = {(unit["institution_id"], _date(unit["business_date"])): unit
                          for unit in parent["units"]} if parent else {}
                for index, unit in enumerate(run["units"]):
                    active = unit
                    unit["ordinal"] = index
                    if not lease.valid() or self.closing.is_set():
                        raise ValueError("LEASE_LOST")
                    self._actor(run)
                    key = (unit["institution_id"], _date(unit["business_date"]))
                    prior = priors.get(key)
                    if prior and parent:
                        prior["ordinal"] = index
                        self._release_unknown(parent, prior, actor)
                    source_id = (prior.get("reused_attempt_id") or prior["attempt_id"]) \
                        if prior and prior["state"] in ("ready", "reused") else None
                    observed = reusable_unit(self.settings, *key, actor.actor_ref,
                                             attempt_id=source_id)
                    if source_id and observed is None:
                        raise ValueError("QUALITY_FAILED")
                    if observed is not None:
                        if source_id:
                            self.repo.finish_unit(unit["attempt_id"], run["owner"], state="reused",
                                raw_sha256=observed.raw_sha256, reused_attempt_id=observed.attempt_id,
                                cleanup_confirmed=True, fence=run["fence"])
                        else:
                            self.repo.reuse_existing(unit["attempt_id"], run["owner"],
                                source_attempt_id=observed.attempt_id,
                                raw_sha256=observed.raw_sha256, fence=run["fence"])
                    else:
                        self._legacy_guard(run, unit, actor)
                        observed = collect_unit(self.settings, self.repo, run, unit,
                            lease_valid=lease.valid, cancellation_requested=self.closing.is_set)
                        self.repo.finish_unit(unit["attempt_id"], run["owner"], state="ready",
                            raw_sha256=observed.raw_sha256, cleanup_confirmed=True, fence=run["fence"])
                    completed.append(observed)
                active = None
                identity = write_run_report(self.settings.report_root, run["run_id"], tuple(completed),
                                            settings=self.settings)
                self._actor(run)
                if not lease.valid():
                    raise ValueError("LEASE_LOST")
                self.repo.finish_run(run["run_id"], run["owner"], run["fence"],
                                     state="ready", report_id=identity)
            except Exception as error:
                self._failed(run, active, actor, error)

    def _failed(self, run: dict[str, Any], active: dict[str, Any] | None,
                actor: Any, error: Exception) -> None:
        from cardbi.local_validation.contracts import LocalErrorCode
        codes = {code.value for code in LocalErrorCode}
        code = str(getattr(error, "code", ""))
        if code not in codes:
            code = str(error) if type(error) is ValueError and str(error) in codes else "SOURCE_FAILED"
        try:
            unknown = False
            if active is not None:
                current = self.repo.get(run["run_id"], actor)
                unit = next(unit for unit in current["units"] if unit["attempt_id"] == active["attempt_id"])
                cleanup = unit["state"] == "pending"
                if unit["state"] == "reserved":
                    proof = ProtectedLocalNativeCleanupInspector(LocalSourceArtifactStore(self.settings)) \
                        .inspect_local_cleanup(attempt_for(self.settings, run, active))
                    cleanup = proof.containment_verified and proof.active_process_count == 0
                unknown = not cleanup
                self.repo.finish_unit(active["attempt_id"], run["owner"],
                    state="unknown" if unknown else "failed", safe_error=code,
                    cleanup_confirmed=cleanup, fence=run["fence"])
            self.repo.finish_run(run["run_id"], run["owner"], run["fence"],
                                 state="unknown" if unknown else "failed", safe_error=code)
        except Exception:
            # An expired fence is reconciled to unknown by claim, never replayed.
            logging.getLogger(__name__).warning("local_run_completion_unknown code=%s", code)
