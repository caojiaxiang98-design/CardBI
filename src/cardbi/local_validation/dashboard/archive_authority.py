"""Archive adapter over real held DatasetReads plus aggregate publication lookup.

No changes to DatasetReader or its publication/expiry authority. Parent metadata
is compared independently, never accepted as a caller deadline or boolean.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Connection
from cardbi.contracts.access import Principal
from cardbi.contracts.report_input import SafeCode, _reject, _utc
from cardbi.local_validation.ports import LocalActorAuthority
from .archive_contracts import authorize
from .archive_ports import ArchiveParentLookup
from .contracts import DashboardQuery
from .dataset_contracts import DashboardDataset, content_digest, scope_units
from .publication_contracts import DatasetHeader, DashboardDatasetReceipt, scope_digest
from .query import DatasetReads

_TOKEN = object()


@dataclass(frozen=True, slots=True, repr=False)
class ParentBinding:
    header: DatasetHeader
    publication: DashboardDatasetReceipt


class HeldArchiveDataset:
    __slots__ = ("_dataset", "_query", "_binding", "_check", "_active")

    def __init__(
        self,
        token: object,
        dataset: DashboardDataset,
        query: DashboardQuery,
        binding: ParentBinding,
        check: Callable[[Connection | None], None],
    ) -> None:
        if token is not _TOKEN:
            _reject()
        self._dataset, self._query, self._binding, self._check = dataset, query, binding, check
        self._active = True

    @property
    def dataset(self) -> DashboardDataset:
        return self._dataset

    @property
    def query(self) -> DashboardQuery:
        return self._query

    @property
    def binding(self) -> ParentBinding:
        return self._binding

    def assert_current(self, native: Connection | None = None) -> None:
        if not self._active:
            _reject(SafeCode.MISSING_EVIDENCE)
        self._check(native)


class ArchiveDatasetAuthority:
    def __init__(
        self,
        reader: DatasetReads,
        lookup: ArchiveParentLookup,
        *,
        actors: LocalActorAuthority,
        clock: Callable[[], datetime],
    ) -> None:
        self._reader, self._lookup, self._actors, self._clock = reader, lookup, actors, clock

    def binding(
        self, query: DashboardQuery, actor: Principal, native: Connection | None = None
    ) -> ParentBinding:
        current = self._actors.current_principal(actor.actor_ref)
        authorize(current, query, actor.actor_ref)
        header, receipt = self._lookup.lookup(query.snapshot_id, native)
        if header is None or receipt is None:
            _reject(SafeCode.NOT_PUBLISHED)
        receipt.__post_init__()
        authorize(current, query, header.actor_ref)
        if not set(header.scope.institution_ids) <= set(current.institution_ids):
            _reject(SafeCode.UNAUTHORIZED)
        if (
            header.snapshot_id != query.snapshot_id
            or receipt.snapshot_id != query.snapshot_id
            or receipt.actor_ref != header.actor_ref
            or receipt.dataset_sha256 != header.dataset_sha256
            or receipt.scope_sha256 != scope_digest(header.scope)
            or not scope_units(query.selection.scope) <= scope_units(header.scope)
        ):
            _reject(SafeCode.INPUT_MISMATCH)
        if (header.staged_receipt_id, header.staged_receipt_sha256) not in (
            (None, None),
            (receipt.receipt_id, receipt.receipt_sha256),
        ):
            _reject(SafeCode.INPUT_MISMATCH)
        now = self._clock()
        _utc(now)
        _utc(header.created_at_utc)
        _utc(header.expires_at_utc)
        if not header.created_at_utc <= receipt.published_at_utc <= now < header.expires_at_utc:
            _reject(SafeCode.INVALID_TIME)
        return ParentBinding(header, receipt)

    @contextmanager
    def hold(self, query: DashboardQuery, actor: Principal) -> Iterator[HeldArchiveDataset]:
        original = self.binding(query, actor)  # before real Reader can load cells
        with self._reader.hold(query.snapshot_id, actor) as dataset:
            dataset.revalidate()
            h, r = original.header, original.publication
            if (
                dataset.snapshot_id != query.snapshot_id
                or dataset.scope != h.scope
                or dataset.dataset_sha256 != h.dataset_sha256
                or r.manifest_sha256 != dataset.manifest.manifest_sha256
                or r.member_sha256 != content_digest("cardbi.dashboard-members.v1", dataset.members)
                or r.dependency_sha256
                != content_digest("cardbi.dashboard-dependencies.v1", dataset.manifest.dependencies)
                or (r.input_count, r.member_count, r.cell_count, r.dependency_count)
                != (
                    len(dataset.evidence),
                    len(dataset.members),
                    len(dataset.cells),
                    len(dataset.manifest.dependencies),
                )
                or (h.input_count, h.member_count, h.cell_count)
                != (r.input_count, r.member_count, r.cell_count)
            ):
                _reject(SafeCode.INPUT_MISMATCH)

            def check(native: Connection | None = None) -> None:
                if self.binding(query, actor, native) != original:
                    _reject(SafeCode.INPUT_MISMATCH)

            held = HeldArchiveDataset(_TOKEN, dataset, query, original, check)
            try:
                held.assert_current()
                yield held
                held.assert_current()
            finally:
                held._active = False
        if self.binding(query, actor) != original:
            _reject(SafeCode.INPUT_MISMATCH)
