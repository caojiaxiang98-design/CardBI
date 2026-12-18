"""Read-only available snapshot metadata; collection readiness defaults closed."""

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Protocol
from collections.abc import Callable

from cardbi.contracts.access import Principal
from cardbi.contracts.report_input import CapabilityState, SafeCode, _digest, _reject, _utc
from cardbi.contracts.report_models import CoverageResult
from .contracts import DashboardScope, DashboardQuery, DashboardSelection
from .query import DatasetReads
from .query_core import prepare_query


class LatestDataset(Protocol):
    def latest_snapshot(self, actor: Principal, now: datetime) -> str | None: ...


class CollectionReadiness(Protocol):
    """Trusted server composition only; reads cached qualification, never probes CLI."""

    def ready(self, actor: Principal, now: datetime) -> bool: ...


@dataclass(frozen=True, slots=True, repr=False)
class DashboardStatus:
    state: CapabilityState
    reasons: tuple[str, ...]
    snapshot_id: str | None = None
    dataset_sha256: str | None = None
    scope: DashboardScope | None = None
    coverage: CoverageResult | None = None
    cutoff_utc: datetime | None = None
    worker_ready: bool = False
    source_ready: bool = False
    formal_enabled: bool = field(default=False, init=False)
    version: str = field(default="cardbi.dashboard-status.v1", init=False)

    def __post_init__(self) -> None:
        if (
            type(self.worker_ready) is not bool
            or type(self.source_ready) is not bool
            or self.worker_ready != self.source_ready
            or self.formal_enabled is not False
        ):
            _reject()
        if self.version != "cardbi.dashboard-status.v1" or type(self.reasons) is not tuple:
            _reject()
        for reason in self.reasons:
            if reason not in SafeCode._value2member_map_:
                _reject()
        if self.state is CapabilityState.UNAVAILABLE:
            if not self.reasons or any(
                x is not None
                for x in (
                    self.snapshot_id,
                    self.dataset_sha256,
                    self.scope,
                    self.coverage,
                    self.cutoff_utc,
                )
            ):
                _reject()
        elif self.state is CapabilityState.AVAILABLE:
            if (
                self.reasons
                or self.scope is None
                or self.coverage is None
                or self.cutoff_utc is None
            ):
                _reject()
            _digest(self.snapshot_id)
            _digest(self.dataset_sha256)
            self.scope.__post_init__()
            self.coverage.__post_init__()
            _utc(self.cutoff_utc)
        else:
            _reject()


def unavailable_status() -> DashboardStatus:
    return DashboardStatus(CapabilityState.UNAVAILABLE, (SafeCode.MISSING_EVIDENCE.value,))


class DashboardStatusService:
    def __init__(
        self,
        latest: LatestDataset,
        reader: DatasetReads,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        health: CollectionReadiness | None = None,
    ) -> None:
        self._latest, self._reader, self._clock = latest, reader, clock
        self._health = health

    def _readiness(self, value: DashboardStatus, actor: Principal) -> DashboardStatus:
        now = self._clock()
        _utc(now)
        ready = self._health is not None and self._health.ready(actor, now) is True
        return replace(value, worker_ready=ready, source_ready=ready)

    def status(self, actor: Principal) -> DashboardStatus:
        actor.__post_init__()
        now = self._clock()
        _utc(now)
        identity = self._latest.latest_snapshot(actor, now)
        if identity is None:
            return self._readiness(unavailable_status(), actor)
        # A latest-pointer hit is not enough to release even metadata: the same
        # authenticated Reader and normal exit checks validate the frozen scope.
        with self._reader.hold(identity, actor) as dataset:
            query = DashboardQuery(identity, DashboardSelection(dataset.scope))
            context = prepare_query(dataset, query)
            value = DashboardStatus(
                CapabilityState.AVAILABLE,
                (),
                dataset.snapshot_id,
                dataset.dataset_sha256,
                dataset.scope,
                context.coverage,
                dataset.manifest.cutoff_utc,
            )
        # The potentially expensive aggregate load and the hold's exit validation
        # must finish before taking the heartbeat clock, including on empty data.
        return self._readiness(value, actor)
