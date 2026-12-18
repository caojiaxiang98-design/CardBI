"""Authenticated rebuild publication and aggregate-only held historical reads.

SQL mapping/transactions and trusted source holds are separate injected adapters.
Only committed append-only publication history establishes a published snapshot.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime

from cardbi.contracts.access import Principal
from cardbi.contracts.report_input import SafeCode, _count, _digest, _reject, _utc
from .dataset import build_dataset
from .dataset_contracts import DashboardDataset, content_digest
from .publication_contracts import (
    DashboardWriteContext,
    DashboardDatasetReceipt,
    StoredDataset,
    DatasetHeader,
    CommitUnknown,
    check_build,
    make_receipt,
    build_binding,
)
from .dataset_mapping import encode
from .publication_ports import DatasetStore, DatasetTransaction, InputHolds
from .read_limits import check_header, check_dataset


def _authorize(actor: Principal, header: DatasetHeader) -> None:
    actor.__post_init__()
    if actor.actor_ref != header.actor_ref or not set(header.scope.institution_ids) <= set(
        actor.institution_ids
    ):
        _reject(SafeCode.UNAUTHORIZED)


class DashboardDatasetReader:
    """Implements query.DatasetReads.hold; no source/input provider dependency."""

    def __init__(
        self,
        store: DatasetStore,
        *,
        clock: Callable[[], datetime],
        reauthorize: Callable[[Principal], Principal],
    ) -> None:
        self._store, self._clock, self._identity = store, clock, reauthorize

    def _ready(
        self, header: DatasetHeader, receipt: DashboardDatasetReceipt, actor: Principal
    ) -> None:
        _authorize(self._identity(actor), header)
        now = self._clock()
        _utc(now)
        if not header.created_at_utc <= receipt.published_at_utc <= now < header.expires_at_utc:
            _reject(SafeCode.INVALID_TIME)

    def _read(
        self, tx: DatasetTransaction, snapshot_id: str, actor: Principal
    ) -> tuple[StoredDataset, DashboardDatasetReceipt]:
        header = tx.header(snapshot_id)
        if header is None:
            _reject(SafeCode.NOT_PUBLISHED)
        _authorize(self._identity(actor), header)  # before cells/members
        now = self._clock()
        _utc(now)
        if not header.created_at_utc <= now < header.expires_at_utc:
            _reject(SafeCode.INVALID_TIME)
        check_header(header)
        receipt = tx.publication(snapshot_id)
        if receipt is None:
            _reject(SafeCode.NOT_PUBLISHED)
        state = tx.dataset(header)
        if state.header != header:
            _reject(SafeCode.INPUT_MISMATCH)
        receipt.check(state)
        self._ready(header, receipt, actor)  # AFTER all aggregate load/validation work
        return state, receipt

    @contextmanager
    def hold(self, snapshot_id: str, actor: Principal) -> Iterator[DashboardDataset]:
        _digest(snapshot_id)
        with self._store.transaction() as tx:
            original, original_receipt = self._read(tx, snapshot_id, actor)
        try:
            yield original.dataset
        except BaseException:
            raise  # A failed consumer must never be replaced by an exit check.
        else:
            with self._store.transaction() as tx:
                current, current_receipt = self._read(tx, snapshot_id, actor)
                if current != original or current_receipt != original_receipt:
                    _reject(SafeCode.INPUT_MISMATCH)
                self._ready(current.header, current_receipt, actor)


class DashboardDatasetWriter:
    """Context/identity/input provider are server composition, not publish inputs."""

    def __init__(
        self,
        store: DatasetStore,
        *,
        inputs: InputHolds,
        context: Callable[[], DashboardWriteContext],
        clock: Callable[[], datetime],
        reauthorize: Callable[[Principal], Principal],
    ) -> None:
        self._store, self._inputs, self._context = store, inputs, context
        self._clock, self._identity = clock, reauthorize

    def _staged_ready(self, header: DatasetHeader, context: DashboardWriteContext) -> None:
        _authorize(self._identity(context.actor), header)
        now = self._clock()
        _utc(now)
        if not header.created_at_utc <= now < header.expires_at_utc:
            _reject(SafeCode.INVALID_TIME)
        check_header(header)

    def _replay(
        self, tx: DatasetTransaction, context: DashboardWriteContext, dataset: DashboardDataset
    ) -> DashboardDatasetReceipt | None:
        receipt = tx.publication(dataset.snapshot_id)
        if receipt is None:
            return None
        header = tx.header(dataset.snapshot_id)
        if header is None:
            _reject(SafeCode.MISSING_EVIDENCE)
        _authorize(self._identity(context.actor), header)
        now = self._clock()
        _utc(now)
        if not header.created_at_utc <= now < header.expires_at_utc:
            _reject(SafeCode.INVALID_TIME)
        check_header(header)
        state = tx.dataset(header)
        receipt.check(state)
        if (
            state.dataset != dataset
            or receipt.build_id != context.build_id
            or receipt.owner_sha256 != content_digest("cardbi.dashboard-owner.v1", context.owner)
            or receipt.lease_generation != context.fence
            or receipt.expected_generation != context.expected_generation
        ):
            _reject(SafeCode.INPUT_MISMATCH)
        check_build(tx.build(context.build_id), context, dataset, self._clock(), live=False)
        return receipt

    def publish(self, dataset: DashboardDataset, expected_revision: int) -> DashboardDatasetReceipt:
        context = self._context()
        context.__post_init__()
        actor = self._identity(context.actor)
        actor.__post_init__()
        if actor.actor_ref != context.actor.actor_ref or not set(
            dataset.scope.institution_ids
        ) <= set(actor.institution_ids):
            _reject(SafeCode.UNAUTHORIZED)
        check_dataset(dataset)  # outside broad exception/replay; no SQL/hold/encoding on veto
        dataset.revalidate()
        _count(expected_revision)
        if expected_revision != context.expected_generation:
            _reject(SafeCode.PUBLICATION_CONFLICT)
        try:
            return self._publish(dataset, context)
        except Exception:
            # A native hold's EXIT can fail after the DML commit acknowledgement.
            # Never blindly retry or pretend committed history was rolled back.
            # Only the exact durable build/snapshot/receipt binding can resolve it.
            with self._store.transaction() as tx:
                recovered = self._replay(tx, context, dataset)
                if recovered is not None:
                    return recovered
            raise

    def _publish(
        self, dataset: DashboardDataset, context: DashboardWriteContext
    ) -> DashboardDatasetReceipt:
        now = self._clock()
        _utc(now)
        header = DatasetHeader(
            dataset.snapshot_id,
            context.actor.actor_ref,
            dataset.scope,
            dataset.dataset_sha256,
            now,
            context.expires_at_utc,
            len(dataset.evidence),
            len(dataset.members),
            len(dataset.cells),
        )
        _authorize(self._identity(context.actor), header)
        with self._store.transaction() as tx:
            replay = self._replay(tx, context, dataset)
            if replay is not None:
                return replay
            check_build(tx.build(context.build_id), context, dataset, now, live=True)
        # The provider pins authenticated original evidence through both DML commits.
        with self._inputs.hold(context, dataset) as held:
            if context.expires_at_utc > held.valid_until:
                _reject(SafeCode.INVALID_TIME)
            authentic = build_dataset(
                held.bundle,
                dataset.scope,
                dataset.snapshot_id,
                bucket_definitions=dataset.bucket_definitions,
            )
            if authentic != dataset:
                _reject(SafeCode.INPUT_MISMATCH)
            ids = tuple(sorted((r.input_version_id, r.receipt_id) for r in context.receipts))
            state = StoredDataset(header, authentic, ids)
            state.revalidate()
            encoded = encode(state)  # complete serialization/reconciliation BEFORE DML
            payload = build_binding(context, dataset)
            try:
                with self._store.transaction(write=True) as tx:
                    _authorize(self._identity(context.actor), header)
                    check_build(
                        tx.build(context.build_id),
                        context,
                        dataset,
                        self._clock(),
                        live=True,
                    )
                    held.attest(tx.native)
                    existing = tx.header(dataset.snapshot_id)
                    if existing is None:
                        tx.stage(state, context, encoded)
                    else:
                        _authorize(self._identity(context.actor), existing)
                    held.before_commit()
            except CommitUnknown:
                with self._store.transaction() as tx:
                    staged = tx.header(dataset.snapshot_id)
                    if staged is None:
                        _reject(SafeCode.COMMIT_UNKNOWN)
                    self._staged_ready(staged, context)
                    state = tx.dataset(staged)
                    state.revalidate()
                    if (
                        state.dataset != dataset
                        or state.header.actor_ref != context.actor.actor_ref
                        or state.receipt_ids != ids
                    ):
                        _reject(SafeCode.COMMIT_UNKNOWN)
            # Full staged immutable relation readback/reconciliation is outside
            # the locked CAS transaction, including recovery from staged reuse.
            with self._store.transaction() as tx:
                staged = tx.header(dataset.snapshot_id)
                if staged is None:
                    _reject(SafeCode.MISSING_EVIDENCE)
                self._staged_ready(staged, context)
                state = tx.dataset(staged)
                state.revalidate()
                if state.dataset != dataset or state.receipt_ids != ids:
                    _reject(SafeCode.INPUT_MISMATCH)
            encoded = encode(state)
            template = make_receipt(context, state, self._clock())
            template.check(state)
            try:
                with self._store.transaction(write=True) as tx:
                    _authorize(self._identity(context.actor), state.header)
                    now = self._clock()
                    _utc(now)
                    check_build(
                        tx.build(context.build_id, lock=True),
                        context,
                        dataset,
                        now,
                        live=True,
                        bound=True,
                        payload_sha256=payload,
                    )
                    if now >= state.header.expires_at_utc:
                        _reject(SafeCode.INVALID_TIME)
                    held.attest(tx.native)
                    tx.verify_staged(state.header, encoded["input"])
                    # Re-read the clock AFTER potentially expensive native/row
                    # authentication, not just before entering the gate.
                    now = self._clock()
                    _utc(now)
                    check_build(
                        tx.build(context.build_id, lock=True),
                        context,
                        dataset,
                        now,
                        live=True,
                        bound=True,
                        payload_sha256=payload,
                    )
                    if (
                        not state.header.created_at_utc
                        <= now
                        < min(state.header.expires_at_utc, held.valid_until)
                    ):
                        _reject(SafeCode.INVALID_TIME)
                    receipt = template.at_time(now)
                    tx.finish(context, receipt)  # history+pointer+succeeded in ONE transaction
                    held.before_commit()
                    _authorize(self._identity(context.actor), state.header)
                    final_now = self._clock()
                    _utc(final_now)
                    check_build(
                        tx.build(context.build_id, lock=True),
                        context,
                        dataset,
                        final_now,
                        live=True,
                        bound=True,
                        completed=True,
                        payload_sha256=payload,
                    )
                    if final_now >= min(state.header.expires_at_utc, held.valid_until):
                        _reject(SafeCode.INVALID_TIME)
                return receipt
            except CommitUnknown:
                with self._store.transaction() as tx:
                    recovered = self._replay(tx, context, dataset)
                    if recovered is None:
                        _reject(SafeCode.COMMIT_UNKNOWN)
                    return recovered
