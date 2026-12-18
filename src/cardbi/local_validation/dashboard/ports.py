"""Read/render and one-shot collection seams; later task-owned DTOs are deferred."""

from typing import Protocol
from cardbi.contracts.access import Principal
from .contracts import CollectionSpec, CollectionStatus, DashboardQuery, DashboardView


class DashboardReads(Protocol):
    def query(self, query: DashboardQuery, actor: Principal) -> DashboardView: ...


class DashboardCollection(Protocol):
    def submit(
        self, spec: CollectionSpec, actor: Principal, key: str, correlation_id: str
    ) -> CollectionStatus: ...
    def get(self, request_id: str, actor: Principal) -> CollectionStatus: ...
