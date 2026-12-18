"""Server-only dependency injection boundaries; no publish proof in public arguments."""

from contextlib import AbstractContextManager
from typing import Protocol
from datetime import datetime
from collections.abc import Mapping
from sqlalchemy import Connection
from cardbi.contracts.report_facts import FixedInputBundle
from .dataset_contracts import DashboardDataset
from .publication_contracts import (
    BuildRecord,
    DatasetHeader,
    StoredDataset,
    DashboardDatasetReceipt,
    DashboardWriteContext,
)


class HeldInputs(Protocol):
    bundle: FixedInputBundle
    valid_until: datetime

    def attest(self, connection: Connection | None) -> FixedInputBundle: ...
    def before_commit(self) -> None: ...


class InputHolds(Protocol):
    def hold(
        self, context: DashboardWriteContext, dataset: DashboardDataset
    ) -> AbstractContextManager[HeldInputs]: ...


class DatasetTransaction(Protocol):
    @property
    def native(self) -> Connection | None: ...

    def build(self, identity: str, *, lock: bool = False) -> BuildRecord | None: ...
    def header(self, identity: str) -> DatasetHeader | None: ...
    def dataset(self, header: DatasetHeader) -> StoredDataset: ...
    def publication(self, identity: str) -> DashboardDatasetReceipt | None: ...
    def stage(
        self,
        state: StoredDataset,
        context: DashboardWriteContext,
        encoded: Mapping[str, tuple[dict[str, object], ...]],
    ) -> None: ...
    def verify_staged(
        self, header: DatasetHeader, inputs: tuple[dict[str, object], ...]
    ) -> None: ...
    def finish(self, context: DashboardWriteContext, receipt: DashboardDatasetReceipt) -> None: ...


class DatasetStore(Protocol):
    def transaction(self, *, write: bool = False) -> AbstractContextManager[DatasetTransaction]: ...
