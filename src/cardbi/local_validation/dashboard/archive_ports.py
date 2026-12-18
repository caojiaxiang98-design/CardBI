"""Server-injected archive capabilities; no credentials, Runner or API authority."""

from contextlib import AbstractContextManager
from datetime import datetime
from typing import Protocol
from sqlalchemy import Connection
from .archive_mapping import ArchiveEncoded
from .archive_contracts import ArchiveAudit, ArchiveClaim, ArchiveRecord
from .publication_contracts import DatasetHeader, DashboardDatasetReceipt


class ArchiveParentLookup(Protocol):
    def lookup(
        self, snapshot: str, native: Connection | None = None
    ) -> tuple[DatasetHeader | None, DashboardDatasetReceipt | None]: ...


class ArchiveTransaction(Protocol):
    @property
    def native(self) -> Connection | None: ...
    def load(
        self, identity: str, actor_ref: str | None = None, *, lock: bool = False
    ) -> ArchiveRecord | None: ...
    def insert(self, row: ArchiveRecord, encoded: ArchiveEncoded) -> None: ...
    def save(self, row: ArchiveRecord, claim: ArchiveClaim) -> None: ...
    def next_claimable(self, now: datetime) -> ArchiveRecord | None: ...
    def event(self, identity: str) -> ArchiveAudit | None: ...
    def append_event(self, event: ArchiveAudit) -> None: ...


class ArchiveStore(Protocol):
    def transaction(self, *, write: bool = False) -> AbstractContextManager[ArchiveTransaction]: ...


class ArchiveReads(Protocol):
    def get(self, identity: str, actor_ref: str) -> ArchiveRecord: ...
