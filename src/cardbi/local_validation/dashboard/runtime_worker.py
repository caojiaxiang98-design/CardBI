"""Worker-only inert assembly; explicit scheduler.start performs qualification."""

from datetime import UTC, datetime
from dataclasses import dataclass
from sqlalchemy import Engine

from cardbi.contracts.access import Principal
from cardbi.ingestion.card_order2.schema import (
    CARD_ORDER2_PARSER_VERSION,
    CARD_ORDER2_DEDUP_VERSION,
)
from cardbi.local_validation.contracts import (
    LocalLaunchKey,
    LocalReuseKey,
    LocalRunContext,
    LocalErrorCode,
)
from cardbi.local_validation.control_repository import MySqlLocalControlRepository
from cardbi.local_validation.input_repository import MySqlLocalInputRepository
from cardbi.local_validation.ports import LocalActorAuthority
from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError
from cardbi.local_validation.report_artifact_store import ProtectedLocalReportArtifactStore
from cardbi.local_validation.settings import LocalSettings
from cardbi.local_validation.source_authority import RecordedLocalInputSourceAuthority
from cardbi.local_validation.worker import LocalWorker
from .archive import ArchivePump
from .archive_artifacts import ArchiveRenderer
from .archive_authority import ArchiveDatasetAuthority
from .archive_repository import ArchiveRepository
from .archive_sql import MySqlArchiveStore, SqlArchiveParentLookup
from .build_inputs import DashboardFixedInputAuthority, MySqlDashboardInitialSelection
from .build_repository import MySqlDashboardBuildRepository
from .build_leases import BuildRenewalOwner, ThreadedBuildLeaseScopes, ThreadRenewalScheduler
from .build_service import DashboardBuildPump, PublishedDatasetWriters, SourceJobBuilds
from .collection import CollectionPump
from .collection_health_repository import MySqlHealthReads, MySqlHealthWriter
from .collection_repository import MySqlCollectionRepository
from .dataset_repository import DashboardDatasetReader
from .dataset_transactions import MySqlDashboardStore
from .health import WorkerHealth, WorkerHealthPublisher
from .qualification import DashboardQualificationWriter
from .worker_scheduler import Scheduler
from .local_runs.repository import LocalRunRepository
from .local_runs.worker import LocalRunPump


@dataclass(frozen=True)
class WorkerParts:
    scheduler: Scheduler
    shutdown_owners: tuple[BuildRenewalOwner | LocalRunPump, ...]


def compose_worker(
    settings: LocalSettings,
    actor: Principal,
    actors: LocalActorAuthority,
    worker_ref: str,
    legacy: LocalWorker,
    source_authority: RecordedLocalInputSourceAuthority,
    jobs: MySqlLocalJobRepository,
    controls: MySqlLocalControlRepository,
    *,
    build_engine: Engine,
    archive_engine: Engine,
    health_engine: Engine,
    data_domain: str,
) -> WorkerParts:
    def clock() -> datetime:
        return datetime.now(UTC)

    def identity(principal: Principal) -> Principal:
        return actors.current_principal(principal.actor_ref)

    qualification = DashboardQualificationWriter(
        settings, health_engine, actor, worker_ref, data_domain=data_domain
    )
    health = WorkerHealth(MySqlHealthReads(health_engine), qualification)
    publisher = WorkerHealthPublisher(MySqlHealthWriter(health_engine), qualification)

    def cached_reuse(key: LocalLaunchKey) -> LocalReuseKey:
        proof = qualification.current()
        if proof is None or key.institution_id not in proof.binding.institution_ids:
            raise LocalRepositoryError(LocalErrorCode.SOURCE_INCOMPLETE)
        binding = proof.binding
        return LocalReuseKey(
            key,
            binding.binding_generation,
            binding.artifact_sha256,
            binding.capability_sha256,
            CARD_ORDER2_PARSER_VERSION,
            CARD_ORDER2_DEDUP_VERSION,
        )

    def no_source_context() -> LocalRunContext:
        raise LocalRepositoryError(LocalErrorCode.UNAUTHORIZED)

    # This repository is used ONLY to hold existing committed inputs. No source
    # attempt/commit context is supplied; it cannot initiate or ingest source work.
    inputs = MySqlLocalInputRepository(
        build_engine,
        source_authority=source_authority,
        current_reuse_key=cached_reuse,
        worker_context=no_source_context,
        clock=clock,
    )
    fixed = DashboardFixedInputAuthority(inputs, reauthorize=identity, clock=clock)
    builds = MySqlDashboardBuildRepository(build_engine, clock=clock, reauthorize=identity)
    renewal_owner = BuildRenewalOwner()
    lease_scopes = ThreadedBuildLeaseScopes(
        builds,
        actors=actors.current_principal,
        clock=clock,
        scheduler=ThreadRenewalScheduler(owner=renewal_owner),
        owner=renewal_owner,
    )
    build_pump = DashboardBuildPump(
        builds,
        authority=fixed,
        selection=MySqlDashboardInitialSelection(inputs, reauthorize=identity, clock=clock),
        writers=PublishedDatasetWriters(
            MySqlDashboardStore(build_engine), clock=clock, reauthorize=identity
        ),
        actors=actors.current_principal,
        clock=clock,
        leases=lease_scopes,
    )
    collection_pump = CollectionPump(
        MySqlCollectionRepository(jobs, actors, health),
        controls,
        controls,
        jobs,
        actors,
        health,
        SourceJobBuilds(builds, jobs=jobs, authority=fixed, reauthorize=identity),
    )
    archive_store = MySqlArchiveStore(archive_engine, role="worker")
    archive_repository = ArchiveRepository(
        archive_store, None, archive_store, actors=actors, clock=clock
    )
    archive_reader = DashboardDatasetReader(
        MySqlDashboardStore(archive_engine), clock=clock, reauthorize=identity
    )
    archive_pump = ArchivePump(
        archive_repository,
        ArchiveDatasetAuthority(
            archive_reader, SqlArchiveParentLookup(archive_engine), actors=actors, clock=clock
        ),
        ProtectedLocalReportArtifactStore(settings),
        actors=actors,
        clock=clock,
        renderer=ArchiveRenderer(),
    )
    local_run_pump = LocalRunPump(
        settings, LocalRunRepository(jobs.engine), actors=actors,
        worker_id=worker_ref, data_domain=data_domain, legacy_jobs=controls,
    )

    def source_tick(now: datetime) -> None:
        legacy.tick(now)
        local_run_pump.tick(now)

    scheduler = Scheduler(
        lambda: qualification.qualify(clock()),
        lambda: publisher.heartbeat(clock()),
        source_tick,
        collection_pump.tick,
        lambda: build_pump.tick(worker_ref),
        lambda: archive_pump.tick(clock()),
        clock=clock,
    )
    return WorkerParts(scheduler, (renewal_owner, local_run_pump))
