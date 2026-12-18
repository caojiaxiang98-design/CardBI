"""Separate lazy console/Worker composition; importing or requesting help does no work."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import sys
from threading import Event
from time import monotonic, sleep
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

from cardbi.contracts.access import ApplicationRole, Principal
from cardbi.local_validation.api_models import decode_path_id
from cardbi.local_validation.contracts import LOCAL_INSTITUTIONS, LocalErrorCode

if TYPE_CHECKING:
    from cardbi.local_validation.dashboard.worker_scheduler import Scheduler
    from cardbi.local_validation.dashboard.runtime_web import DashboardWebConfiguration
    from fastapi import FastAPI
    from sqlalchemy import Engine
    from cardbi.local_validation.ports import LocalServices
    from cardbi.local_validation.settings import (
        LocalSettings,
        LocalWebSettings,
        LocalReportReadSettings,
    )
    from cardbi.local_validation.worker import LocalWorker


def _engine(dsn: str, *, pool_size: int = 2) -> Engine:
    from sqlalchemy import create_engine

    if type(pool_size) is not int or not 1 <= pool_size <= 3:
        raise ValueError("LOCAL_SETTINGS_INVALID")
    return create_engine(
        dsn,
        pool_size=pool_size,
        max_overflow=0,
        pool_timeout=2,
        pool_recycle=1800,
        isolation_level="READ COMMITTED",
        hide_parameters=True,
        connect_args={
            "connect_timeout": 2,
            "read_timeout": 2,
            "write_timeout": 2,
            "charset": "utf8mb4",
            "init_command": (
                "SET SESSION time_zone = '+00:00', "
                "sql_mode = 'STRICT_TRANS_TABLES,ERROR_FOR_DIVISION_BY_ZERO,"
                "NO_ZERO_DATE,NO_ZERO_IN_DATE,NO_ENGINE_SUBSTITUTION', "
                "innodb_lock_wait_timeout = 2, max_execution_time = 1800"
            ),
        },
    )


def _actor(actor_ref: str, institutions: tuple[str, ...]) -> Principal:
    decode_path_id(actor_ref)
    actor = Principal(actor_ref, ApplicationRole.ADMINISTRATOR, institutions)
    if not set(actor.institution_ids) <= set(LOCAL_INSTITUTIONS):
        raise ValueError("LOCAL_SETTINGS_INVALID")
    return actor


@dataclass(frozen=True, slots=True, repr=False)
class _FixedActorAuthority:
    principal: Principal

    def current_principal(self, actor_ref: str) -> Principal:
        if actor_ref != self.principal.actor_ref:
            from cardbi.local_validation.repository import LocalRepositoryError

            raise LocalRepositoryError(LocalErrorCode.UNAUTHORIZED)
        return self.principal


@dataclass(frozen=True, slots=True, repr=False)
class ConsoleRuntime:
    app: FastAPI
    services: LocalServices
    engines: tuple[Engine, ...]

    def close(self) -> None:
        for engine in self.engines:
            engine.dispose()


class _ShutdownOwner(Protocol):
    def request_stop(self) -> None: ...
    def close(self) -> None: ...


@dataclass(frozen=True, slots=True, repr=False)
class WorkerRuntime:
    worker: LocalWorker
    engines: tuple[Engine, ...]
    scheduler: Scheduler | None = None
    shutdown_owners: tuple[_ShutdownOwner, ...] = ()

    def start(self) -> None:
        if self.scheduler is not None:
            self.scheduler.start()

    def tick(self, now: datetime) -> None:
        if self.scheduler is not None:
            self.scheduler.tick()
        else:
            self.worker.tick(now)

    def _owners(self) -> tuple[_ShutdownOwner, ...]:
        return (
            *((self.scheduler,) if self.scheduler is not None else ()),
            self.worker,
            *self.shutdown_owners,
        )

    def request_stop(self) -> None:
        failed = False
        for owner in self._owners():
            try:
                owner.request_stop()
            except BaseException:
                failed = True
        if failed:
            raise RuntimeError("LOCAL_WORKER_SHUTDOWN_PENDING") from None

    def close(self) -> None:
        pending = False
        try:
            self.request_stop()
        except BaseException:
            pending = True
        for owner in self._owners():
            try:
                owner.close()
            except BaseException:
                pending = True
        if pending:
            raise RuntimeError("LOCAL_WORKER_SHUTDOWN_PENDING") from None
        for engine in self.engines:
            engine.dispose()


def build_console(
    settings: LocalWebSettings,
    read_settings: LocalReportReadSettings,
    actor: Principal,
    *,
    dashboard: DashboardWebConfiguration | None = None,
) -> ConsoleRuntime:
    from cardbi.local_validation.app import create_local_app
    from cardbi.local_validation.console_service import LocalConsoleService
    from cardbi.local_validation.control_repository import MySqlLocalControlRepository
    from cardbi.local_validation.ports import LocalServices
    from cardbi.local_validation.report_artifact_store import ProtectedLocalReportArtifactReader
    from cardbi.local_validation.repository import MySqlLocalJobRepository
    from cardbi.local_validation.security import LocalSessionAuthenticator
    from cardbi.local_validation.settings import LocalWebSettings, LocalReportReadSettings
    from cardbi.local_validation.snapshot_repository import MySqlLocalSnapshotRepository

    if type(settings) is not LocalWebSettings or type(read_settings) is not LocalReportReadSettings:
        raise ValueError("LOCAL_SETTINGS_INVALID")
    settings.__post_init__()
    read_settings.__post_init__()
    if actor.role is not ApplicationRole.ADMINISTRATOR:
        raise ValueError("LOCAL_SETTINGS_INVALID")
    actor = _actor(actor.actor_ref, actor.institution_ids)
    control_engine, read_engine = _engine(settings.control_dsn), _engine(settings.read_dsn)
    try:
        jobs = MySqlLocalJobRepository(control_engine)
        controls = MySqlLocalControlRepository(
            control_engine,
            job_repository=jobs,
            policy=settings.policy,
            actor_authority=_FixedActorAuthority(actor),
        )
        reports = MySqlLocalSnapshotRepository(
            read_engine, None, ProtectedLocalReportArtifactReader(read_settings)
        )
        sessions = LocalSessionAuthenticator(
            actor_ref=actor.actor_ref,
            institution_ids=actor.institution_ids,
            allowed_institution_ids=settings.policy.institution_ids,
        )
        services = LocalServices(
            sessions, LocalConsoleService(controls, controls, jobs, reports, policy=settings.policy)
        )
        if dashboard is None:
            app = create_local_app(services, settings)
        else:
            from cardbi.local_validation.dashboard.runtime_web import compose_web
            from cardbi.local_validation.dashboard.observed_catalog import ObservedReportCatalog

            ports = compose_web(
                control_engine, read_engine, read_settings, _FixedActorAuthority(actor), dashboard
            )
            app = create_local_app(
                services,
                settings,
                dashboard_reads=ports.reads,
                dashboard_status=ports.status,
                dashboard_collections=ports.collections,
                dashboard_archives=ports.archives,
                dashboard_builds=ports.builds,
                dashboard_options_batch=getattr(ports, "options_batch", False) is True,
                dashboard_observed_reports=ObservedReportCatalog(read_settings.report_root),
                dashboard_local_runs=getattr(ports, "local_runs", None),
            )
        return ConsoleRuntime(app, services, (control_engine, read_engine))
    except Exception:
        control_engine.dispose()
        read_engine.dispose()
        raise


def build_worker(
    settings: LocalSettings, actor: Principal, worker_id: str, *, dashboard: bool = False
) -> WorkerRuntime:
    # Worker-only imports: never reached from console, create_local_app, or either --help.
    from sqlalchemy.engine import make_url
    from cardbi.ingestion.card_order2.schema import (
        CARD_ORDER2_PARSER_VERSION,
        CARD_ORDER2_DEDUP_VERSION,
    )
    from cardbi.local_validation.contracts import (
        LocalJob,
        LocalLaunchKey,
        LocalReuseKey,
        LocalRunContext,
    )
    from cardbi.local_validation.control_repository import MySqlLocalControlRepository
    from cardbi.local_validation.coordinator import LocalCoordinator
    from cardbi.local_validation.input_repository import MySqlLocalInputRepository
    from cardbi.local_validation.local_source_artifacts import LocalSourceArtifactStore
    from cardbi.local_validation.native_cleanup import ProtectedLocalNativeCleanupInspector
    from cardbi.local_validation.planning import LocalPlanningService
    from cardbi.local_validation.ports import LocalSourceRunner
    from cardbi.local_validation.recovery import LocalOfflineRecovery, _JobLeaseOwner
    from cardbi.local_validation.report_artifact_store import ProtectedLocalReportArtifactStore
    from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError
    from cardbi.local_validation.settings import LocalSettings
    from cardbi.local_validation.snapshot_repository import (
        MySqlLocalSnapshotRepository,
        LocalSnapshotWriteContext,
    )
    from cardbi.local_validation.source import PersonalLocalSourceRunner
    from cardbi.local_validation.source_authority import RecordedLocalInputSourceAuthority
    from cardbi.local_validation.storage import preflight_local
    from cardbi.local_validation.worker import LocalWorker

    if type(settings) is not LocalSettings:
        raise ValueError("LOCAL_SETTINGS_INVALID")
    settings.__post_init__()
    if actor.role is not ApplicationRole.ADMINISTRATOR:
        raise ValueError("LOCAL_SETTINGS_INVALID")
    actor = _actor(actor.actor_ref, actor.institution_ids)
    decode_path_id(worker_id)
    # Only the local Worker engine is used, never a formal/root database engine.
    engine = _engine(settings.worker_dsn)
    engines = [engine]
    try:
        actors = _FixedActorAuthority(actor)
        source_store = LocalSourceArtifactStore(settings)
        authority = RecordedLocalInputSourceAuthority(artifact_store=source_store)
        native = ProtectedLocalNativeCleanupInspector(source_store)
        artifacts = ProtectedLocalReportArtifactStore(settings)
        reader = MySqlLocalSnapshotRepository(engine, None, artifacts)
        jobs = MySqlLocalJobRepository(engine, published_reader=reader)
        controls = MySqlLocalControlRepository(
            engine, actor_authority=actors, policy=settings.policy, job_repository=jobs
        )

        def reuse(key: LocalLaunchKey) -> LocalReuseKey:
            facts = preflight_local(settings)
            return LocalReuseKey(
                key,
                facts.binding_generation,
                facts.artifact_sha256,
                facts.capability_sha256,
                CARD_ORDER2_PARSER_VERSION,
                CARD_ORDER2_DEDUP_VERSION,
            )

        def inputs(job: LocalJob | None = None) -> MySqlLocalInputRepository:
            def context() -> LocalRunContext:
                if job is None or job.owner_token is None:
                    raise LocalRepositoryError(LocalErrorCode.LEASE_LOST)
                return LocalRunContext(
                    job.owner_token,
                    job.fencing_token,
                    uuid4().hex,
                    datetime.now(UTC) + timedelta(seconds=job.policy.timeout_seconds),
                    job.policy,
                )

            return MySqlLocalInputRepository(
                engine, source_authority=authority, current_reuse_key=reuse, worker_context=context
            )

        def publisher(job: LocalJob) -> MySqlLocalSnapshotRepository:
            if job.owner_token is None:
                raise LocalRepositoryError(LocalErrorCode.LEASE_LOST)
            return MySqlLocalSnapshotRepository(
                engine,
                inputs(job),
                artifacts,
                context=LocalSnapshotWriteContext(job.job_id, job.owner_token, job.fencing_token),
            )

        def runner(
            job: LocalJob, cancelled: Callable[[], bool], valid: Callable[[], bool]
        ) -> LocalSourceRunner:
            return PersonalLocalSourceRunner(
                settings,
                jobs,
                cancellation_requested=cancelled,
                lease_valid=valid,
                artifact_store=source_store,
            )

        planning = LocalPlanningService(
            controls,
            inputs(),
            preflight=lambda: preflight_local(settings),
            native_inspector=native,
            policy=settings.policy,
        )
        lease_owner = _JobLeaseOwner()
        coordinator = LocalCoordinator(
            jobs,
            controls,
            controls,
            planning,
            actor_authority=actors,
            runner_factory=runner,
            inputs_factory=inputs,
            source_authority=authority,
            publisher_factory=publisher,
            lease_owner=lease_owner,
        )
        recovery = LocalOfflineRecovery(
            jobs,
            controls,
            controls,
            actor_authority=actors,
            inputs_factory=inputs,
            source_authority=authority,
            publisher_factory=publisher,
            native_inspector=native,
            lease_owner=lease_owner,
        )
        url = make_url(settings.worker_dsn)
        domain = f"{url.host}:{url.port}/{url.database}"
        worker = LocalWorker(
            worker_id,
            jobs,
            controls,
            controls,
            planning,
            coordinator,
            recovery,
            actor_authority=actors,
            native_inspector=native,
            data_domain=domain,
            lease_owner=lease_owner,
        )
        if dashboard:
            from cardbi.local_validation.dashboard.runtime_worker import compose_worker

            # Build admission and build native reads may overlap; reserve the
            # third connection for lease renewal. Total Worker cap: 2+3+2+1=8.
            for capacity in (3, 2, 1):
                engines.append(_engine(settings.worker_dsn, pool_size=capacity))
            parts = compose_worker(
                settings,
                actor,
                actors,
                worker_id,
                worker,
                authority,
                jobs,
                controls,
                build_engine=engines[1],
                archive_engine=engines[2],
                health_engine=engines[3],
                data_domain=domain,
            )
            return WorkerRuntime(worker, tuple(engines), parts.scheduler, parts.shutdown_owners)
        return WorkerRuntime(worker, (engine,))
    except Exception:
        for owned in engines:
            owned.dispose()
        raise


def _arguments(worker: bool) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="cardbi-local-worker" if worker else "cardbi-local-console", allow_abbrev=False
    )
    parser.add_argument("--actor-ref", required=True)
    parser.add_argument("--institution-id", action="append", required=True)
    parser.add_argument(
        "--dashboard", action="store_true", help="Enable the local nonformal dashboard"
    )
    if worker:
        parser.add_argument("--worker-id", default="worker-" + uuid4().hex)
    return parser.parse_args()


def main_console() -> None:
    args = _arguments(False)
    runtime: ConsoleRuntime | None = None
    try:
        from cardbi.local_validation.settings import LocalWebSettings, LocalReportReadSettings
        import uvicorn

        if not sys.stdout.isatty():
            raise ValueError("LOCAL_TERMINAL_REQUIRED")
        actor = _actor(args.actor_ref, tuple(args.institution_id))
        if args.dashboard:
            from cardbi.local_validation.dashboard.runtime_web import DashboardWebConfiguration

            runtime = build_console(
                LocalWebSettings.from_env(),
                LocalReportReadSettings.from_env(),
                actor,
                dashboard=DashboardWebConfiguration.from_env(),
            )
        else:
            runtime = build_console(
                LocalWebSettings.from_env(), LocalReportReadSettings.from_env(), actor
            )
        # This is terminal output, never a URL, response, logger or database field.
        print(
            "One-time local bootstrap code: "
            + runtime.services.sessions.take_bootstrap_for_terminal(),
            flush=True,
        )
        uvicorn.run(
            runtime.app,
            host="127.0.0.1",
            port=8091,
            proxy_headers=False,
            workers=1,
            server_header=False,
            date_header=False,
            access_log=False,
            log_level="warning",
        )
    except KeyboardInterrupt:
        pass
    except Exception:
        print("LOCAL_CONSOLE_UNAVAILABLE", file=sys.stderr)
        raise SystemExit(1) from None
    finally:
        if runtime is not None:
            runtime.close()


def _drain_worker(
    runtime: WorkerRuntime,
    *,
    clock: Callable[[], float] = monotonic,
    wait: Callable[[float], object] | None = None,
    emit: Callable[[str], object] | None = None,
) -> None:
    """Shutdown-only quarantine: bounded attempts, no exit while resources pending.

    Grace expiration reports unresolved once; it does NOT release references or
    authorize interpreter exit. Only stop/close ports are called in this loop.
    """
    waiter = Event().wait if wait is None else wait
    output = (lambda code: print(code, file=sys.stderr)) if emit is None else emit
    started: float | None = None
    pending_reported = unresolved_reported = False
    while True:
        try:
            if started is None:
                started = clock()
            try:
                runtime.request_stop()
            except BaseException:
                pass  # close still attempts EVERY quiescence authority.
            runtime.close()
            return
        except BaseException:
            pass  # Includes repeated Ctrl-C/SystemExit; never abandon live daemons.
        try:
            if not pending_reported:
                pending_reported = True
                output("LOCAL_WORKER_SHUTDOWN_PENDING")
            if started is not None and clock() - started >= 10 and not unresolved_reported:
                unresolved_reported = True
                output("LOCAL_WORKER_SHUTDOWN_UNRESOLVED")
        except BaseException:
            pass
        try:
            waiter(0.25)
        except BaseException:
            pass


def main_worker() -> None:
    args = _arguments(True)
    runtime: WorkerRuntime | None = None
    try:
        from cardbi.local_validation.settings import LocalSettings

        if args.dashboard:
            runtime = build_worker(
                LocalSettings.from_env(),
                _actor(args.actor_ref, tuple(args.institution_id)),
                args.worker_id,
                dashboard=True,
            )
        else:
            runtime = build_worker(
                LocalSettings.from_env(),
                _actor(args.actor_ref, tuple(args.institution_id)),
                args.worker_id,
            )
        runtime.start()
        while True:
            runtime.tick(datetime.now(UTC))
            sleep(0.25)
    except KeyboardInterrupt:
        pass
    except Exception:
        print("LOCAL_WORKER_UNAVAILABLE", file=sys.stderr)
        raise SystemExit(1) from None
    finally:
        if runtime is not None:
            _drain_worker(runtime)
