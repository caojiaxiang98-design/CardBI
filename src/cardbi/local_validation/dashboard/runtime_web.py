"""Inert Web assembly: aggregate READ, bounded CONTROL, no source capability."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
import os
import re

from sqlalchemy import Engine
from sqlalchemy.engine import make_url

from cardbi.contracts.access import Principal
from cardbi.local_validation.ports import LocalActorAuthority
from cardbi.local_validation.repository import MySqlLocalJobRepository
from cardbi.local_validation.report_artifact_store import ProtectedLocalReportArtifactReader
from cardbi.local_validation.settings import LocalReportReadSettings
from .archive import DashboardArchiveService
from .archive_artifacts import ArchiveRenderer
from .archive_authority import ArchiveDatasetAuthority
from .archive_repository import ArchiveRepository
from .archive_sql import MySqlArchiveStore, SqlArchiveParentLookup
from .build_repository import MySqlDashboardBuildRepository
from .build_service import DashboardBuildService
from .collection import CollectionService
from .collection_health_repository import MySqlHealthReads
from .collection_repository import MySqlCollectionRepository
from .dataset_repository import DashboardDatasetReader
from .dataset_transactions import MySqlDashboardStore
from .health import WorkerHealth
from .qualification import DashboardQualificationReader
from .query import DashboardQueryService
from .query_repository import MySqlDashboardLatest
from .status import DashboardStatusService
from .local_runs.repository import LocalRunRepository
from .local_runs.service import LocalRunService


@dataclass(frozen=True, slots=True, repr=False)
class DashboardWebConfiguration:
    cursor_key: bytes

    def __post_init__(self) -> None:
        if type(self.cursor_key) is not bytes or len(self.cursor_key) != 32:
            raise ValueError("DASHBOARD_SETTINGS_INVALID")

    @classmethod
    def from_env(cls, environment: Mapping[str, str] | None = None) -> "DashboardWebConfiguration":
        environment = os.environ if environment is None else environment
        value = environment.get("CARDBI_DASHBOARD_CURSOR_KEY")
        if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
            raise ValueError("DASHBOARD_SETTINGS_INVALID")
        return cls(bytes.fromhex(value))


def data_domain(engine: Engine) -> str:
    """Same metadata-only namespace as legacy Worker; never include DSN secrets."""
    url = make_url(engine.url)
    return f"{url.host}:{url.port}/{url.database}"


@dataclass(frozen=True, slots=True, repr=False)
class DashboardWebServices:
    reads: DashboardQueryService
    status: DashboardStatusService
    collections: CollectionService
    archives: DashboardArchiveService
    builds: DashboardBuildService
    options_batch: bool = False
    local_runs: LocalRunService | None = None


def compose_web(
    control: Engine,
    read: Engine,
    settings: LocalReportReadSettings,
    actors: LocalActorAuthority,
    config: DashboardWebConfiguration,
) -> DashboardWebServices:
    """No connections, protected reads, qualification or source imports on construction."""
    config.__post_init__()
    settings.__post_init__()

    def clock() -> datetime:
        return datetime.now(UTC)

    def identity(actor: Principal) -> Principal:
        return actors.current_principal(actor.actor_ref)

    reader = DashboardDatasetReader(MySqlDashboardStore(read), clock=clock, reauthorize=identity)
    health = WorkerHealth(
        MySqlHealthReads(read), DashboardQualificationReader(settings, data_domain(read))
    )
    archive_repository = ArchiveRepository(
        MySqlArchiveStore(read, role="read"),
        MySqlArchiveStore(control, role="control"),
        actors=actors,
        clock=clock,
    )
    parents = ArchiveDatasetAuthority(
        reader, SqlArchiveParentLookup(read), actors=actors, clock=clock
    )
    return DashboardWebServices(
        DashboardQueryService(reader, cursor_key=config.cursor_key),
        DashboardStatusService(MySqlDashboardLatest(read), reader, clock=clock, health=health),
        CollectionService(
            MySqlCollectionRepository(MySqlLocalJobRepository(control), actors, health)
        ),
        DashboardArchiveService(
            archive_repository,
            archive_repository,
            parents,
            ProtectedLocalReportArtifactReader(settings),
            actors=actors,
            clock=clock,
            renderer=ArchiveRenderer(),
        ),
        DashboardBuildService(
            MySqlDashboardBuildRepository(control, clock=clock, reauthorize=identity),
            reauthorize=identity,
        ),
        options_batch=True,
        local_runs=LocalRunService(LocalRunRepository(control), LocalRunRepository(read),
                                   settings.report_root),
    )
