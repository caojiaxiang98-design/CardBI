"""Injected trusted server capabilities; no Runner, source or profile port."""

from datetime import datetime
from typing import Protocol
from sqlalchemy import Connection
from cardbi.contracts.access import Principal
from cardbi.local_validation.contracts import LocalJob, LocalPlan, LocalInputReceipt, LocalErrorCode
from .contracts import CollectionSpec, CollectionState, DashboardScope
from .collection_contracts import CollectionRecord, CollectionClaim, HealthRecord, VerifiedBinding
from .publication_contracts import BuildRecord, DashboardDatasetReceipt


class CurrentHealthBinding(Protocol):
    def current(self) -> VerifiedBinding | None: ...


class HealthReads(Protocol):
    def get(self, identity: str) -> HealthRecord | None: ...
    def get_tx(self, connection: Connection, identity: str) -> HealthRecord | None: ...


class HealthWrites(Protocol):
    def write(self, record: HealthRecord) -> None: ...


class Collections(Protocol):
    def submit(
        self, spec: CollectionSpec, actor: Principal, key: str, correlation: str
    ) -> CollectionRecord: ...
    def get(self, identity: str, actor: Principal) -> CollectionRecord: ...
    def claim(self, now: datetime) -> CollectionClaim | None: ...
    def advance(
        self,
        claim: CollectionClaim,
        state: CollectionState,
        *,
        control_id: str | None = None,
        plan_id: str | None = None,
        build_id: str | None = None,
        error: LocalErrorCode | None = None,
    ) -> CollectionRecord: ...
    def confirm(
        self, claim: CollectionClaim, plan: LocalPlan, actor: Principal
    ) -> CollectionRecord: ...
    def fail(
        self, claim: CollectionClaim, state: CollectionState, error: LocalErrorCode
    ) -> CollectionRecord: ...
    def complete(
        self, claim: CollectionClaim, receipt: DashboardDatasetReceipt
    ) -> CollectionRecord: ...


class SourceJobs(Protocol):
    def inspect_job(self, job_id: str, actor: Principal) -> LocalJob: ...


class OfflineBuilds(Protocol):
    """Future Task2d adapter must use held fixed inputs and authenticated publication.

    A returned typed receipt is not self-authenticating; the adapter must read its
    durable publication authority. The SQL collection store also checks the ledger.
    """

    def submit(
        self,
        scope: DashboardScope,
        receipts: tuple[LocalInputReceipt, ...],
        actor: Principal,
        source_job_id: str,
        key: str,
    ) -> BuildRecord: ...
    def find(self, actor: Principal, key: str) -> BuildRecord | None: ...
    def get(self, build_id: str, actor: Principal) -> BuildRecord: ...
    def publication(self, build_id: str, actor: Principal) -> DashboardDatasetReceipt | None: ...
