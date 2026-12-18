"""Typed server write context and immutable publication bindings, never source proof."""

from dataclasses import dataclass, fields, replace
from datetime import datetime

from cardbi.contracts.access import Principal
from cardbi.contracts.report_input import (
    _Contract,
    _count,
    _digest,
    _reject,
    _text,
    _tuple_of,
    _utc,
    SafeCode,
    DependencyVersion,
)
from cardbi.contracts.report_metrics import BucketDefinition
from cardbi.local_validation.contracts import LocalInputReceipt
from .contracts import DashboardScope
from .dataset_contracts import DashboardDataset, content_digest


class CommitUnknown(Exception):
    """DML commit outcome requires fresh durable readback, never blind retry."""


def scope_digest(scope: DashboardScope) -> str:
    return content_digest("cardbi.dashboard-scope.v1", scope)


@dataclass(frozen=True, slots=True, repr=False)
class DashboardWriteContext(_Contract):
    """Injected by the server build owner, never accepted as a publish argument.

    Task2d freezes build_binding into durable payload_sha256 when fixing inputs.
    Its queue must not substitute a scope-only hash at this publication boundary.
    """

    build_id: str
    actor: Principal
    owner: str
    fence: int
    expected_generation: int
    receipts: tuple[LocalInputReceipt, ...]
    expires_at_utc: datetime

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _text(self.build_id, 64)
        _text(self.owner, 128)
        self.actor.__post_init__()
        _count(self.fence, 1)
        _count(self.expected_generation)
        _utc(self.expires_at_utc)
        _tuple_of(self.receipts, LocalInputReceipt, nonempty=True)
        for receipt in self.receipts:
            receipt.__post_init__()
        if len({r.input_version_id for r in self.receipts}) != len(self.receipts):
            _reject(SafeCode.DUPLICATE_INPUT)


def build_binding(context: DashboardWriteContext, dataset: DashboardDataset) -> str:
    return build_input_binding(
        build_id=context.build_id,
        actor_ref=context.actor.actor_ref,
        snapshot_id=dataset.snapshot_id,
        scope=dataset.scope,
        receipts=context.receipts,
        bucket_definitions=dataset.bucket_definitions,
        dependencies=dataset.manifest.dependencies,
        cutoff_utc=dataset.manifest.cutoff_utc,
    )


def build_input_binding(
    *,
    build_id: str,
    actor_ref: str,
    snapshot_id: str,
    scope: DashboardScope,
    receipts: tuple[LocalInputReceipt, ...],
    bucket_definitions: tuple[BucketDefinition, ...],
    dependencies: tuple[DependencyVersion, ...],
    cutoff_utc: datetime,
) -> str:
    """Pure binding bytes shared by pre-candidate freeze and the existing writer.

    Typed/canonical inputs must already be validated by the owning service. This
    helper preserves the original domain/tuple exactly; it grants no authority.
    """
    return content_digest(
        "cardbi.dashboard-build-inputs.v1",
        (
            build_id,
            actor_ref,
            snapshot_id,
            scope,
            tuple(sorted(receipts, key=lambda r: r.input_version_id)),
            bucket_definitions,
            dependencies,
            cutoff_utc,
        ),
    )


def build_request_digest(actor_ref: str, scope: DashboardScope) -> str:
    """Original request identity; never compare it to a post-freeze payload."""
    return content_digest("cardbi.dashboard-build-request.v1", (actor_ref, scope))


def planned_snapshot_id(build_id: str) -> str:
    """Stable planned ID without requiring or inventing a candidate header."""
    return content_digest("cardbi.dashboard-build-snapshot.v1", build_id)


def input_receipt_digest(receipt: LocalInputReceipt) -> str:
    """Exact frozen receipt fingerprint, not native source authentication."""
    return content_digest("cardbi.dashboard-build-receipt.v1", receipt)


@dataclass(frozen=True, slots=True, repr=False)
class BuildRecord:
    build_id: str
    actor_ref: str
    scope: DashboardScope
    payload_sha256: str
    expected_generation: int
    owner: str | None
    fence: int
    lease_expires_at_utc: datetime | None
    expires_at_utc: datetime
    state: str
    snapshot_id: str | None


def check_build(
    row: BuildRecord | None,
    context: DashboardWriteContext,
    dataset: DashboardDataset,
    now: datetime,
    *,
    live: bool,
    bound: bool = False,
    completed: bool = False,
    payload_sha256: str | None = None,
) -> None:
    if row is None or (
        row.build_id != context.build_id
        or row.actor_ref != context.actor.actor_ref
        or row.scope != dataset.scope
        or row.payload_sha256
        != (payload_sha256 if payload_sha256 is not None else build_binding(context, dataset))
        or row.expected_generation != context.expected_generation
        or row.snapshot_id not in (None, dataset.snapshot_id)
    ):
        _reject(SafeCode.INPUT_MISMATCH)
    if bound and row.snapshot_id != dataset.snapshot_id:
        _reject(SafeCode.INPUT_MISMATCH)
    if live and (
        row.state != ("succeeded" if completed else "running")
        or row.owner != context.owner
        or row.fence != context.fence
        or row.lease_expires_at_utc is None
        or now >= row.lease_expires_at_utc
        or now >= row.expires_at_utc
        or now >= context.expires_at_utc
    ):
        _reject(SafeCode.PUBLICATION_CONFLICT)
    if not live and (row.state != "succeeded" or row.snapshot_id != dataset.snapshot_id):
        _reject(SafeCode.NOT_PUBLISHED)


@dataclass(frozen=True, slots=True, repr=False)
class DatasetHeader(_Contract):
    snapshot_id: str
    actor_ref: str
    scope: DashboardScope
    dataset_sha256: str
    created_at_utc: datetime
    expires_at_utc: datetime
    input_count: int
    member_count: int
    cell_count: int
    staged_receipt_id: str | None = None
    staged_receipt_sha256: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class StoredDataset:
    header: DatasetHeader
    dataset: DashboardDataset
    receipt_ids: tuple[tuple[str, str], ...]

    def revalidate(self) -> None:
        self.dataset.revalidate()
        header = self.header
        _Contract.__post_init__(header)
        _text(header.actor_ref, 128)
        _utc(header.created_at_utc)
        _utc(header.expires_at_utc)
        if (
            header.snapshot_id != self.dataset.snapshot_id
            or header.scope != self.dataset.scope
            or header.dataset_sha256 != self.dataset.dataset_sha256
            or header.created_at_utc < self.dataset.manifest.cutoff_utc
            or header.created_at_utc >= header.expires_at_utc
            or (header.input_count, header.member_count, header.cell_count)
            != (len(self.dataset.evidence), len(self.dataset.members), len(self.dataset.cells))
            or tuple(sorted(self.receipt_ids)) != self.receipt_ids
            or {key for key, _ in self.receipt_ids}
            != {s.input_version_id for s in self.dataset.manifest.inputs}
            or len(self.receipt_ids) != header.input_count
        ):
            _reject(SafeCode.INPUT_MISMATCH)


@dataclass(frozen=True, slots=True, repr=False)
class DashboardDatasetReceipt(_Contract):
    snapshot_id: str
    build_id: str
    actor_ref: str
    scope_sha256: str
    expected_generation: int
    generation: int
    lease_generation: int
    owner_sha256: str
    receipt_id: str
    receipt_sha256: str
    dataset_sha256: str
    manifest_sha256: str
    member_sha256: str
    dependency_sha256: str
    input_count: int
    member_count: int
    cell_count: int
    dependency_count: int
    published_at_utc: datetime

    @property
    def revision(self) -> int:
        return self.generation

    def at_time(self, now: datetime) -> "DashboardDatasetReceipt":
        """Rebind only scalar publication time; population was verified pre-gate."""
        digest = content_digest(
            "cardbi.dashboard-publication.v1",
            tuple(
                (f.name, now if f.name == "published_at_utc" else getattr(self, f.name))
                for f in fields(self)
                if f.name != "receipt_sha256"
            ),
        )
        return replace(self, published_at_utc=now, receipt_sha256=digest)

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        for field in fields(self):
            value = getattr(self, field.name)
            if field.name.endswith("sha256") or field.name == "snapshot_id":
                _digest(value)
            elif field.name.endswith("count") or field.name.endswith("generation"):
                _count(value)
        _text(self.build_id, 64)
        _text(self.actor_ref, 128)
        _text(self.receipt_id, 128)
        _utc(self.published_at_utc)
        if self.generation != self.expected_generation + 1 or self.receipt_sha256 != receipt_digest(
            self
        ):
            _reject(SafeCode.DIGEST_MISMATCH)

    def check(self, state: StoredDataset) -> None:
        self.__post_init__()
        state.revalidate()
        d, h = state.dataset, state.header
        if (
            self.snapshot_id != d.snapshot_id
            or self.actor_ref != h.actor_ref
            or self.scope_sha256 != scope_digest(d.scope)
            or self.dataset_sha256 != d.dataset_sha256
            or self.manifest_sha256 != d.manifest.manifest_sha256
            or self.member_sha256 != content_digest("cardbi.dashboard-members.v1", d.members)
            or self.dependency_sha256
            != content_digest("cardbi.dashboard-dependencies.v1", d.manifest.dependencies)
            or (self.input_count, self.member_count, self.cell_count, self.dependency_count)
            != (len(d.evidence), len(d.members), len(d.cells), len(d.manifest.dependencies))
            or not h.created_at_utc <= self.published_at_utc < h.expires_at_utc
        ):
            _reject(SafeCode.INPUT_MISMATCH)
        if (h.staged_receipt_id, h.staged_receipt_sha256) != (None, None) and (
            h.staged_receipt_id,
            h.staged_receipt_sha256,
        ) != (self.receipt_id, self.receipt_sha256):
            _reject(SafeCode.INPUT_MISMATCH)


def receipt_digest(receipt: DashboardDatasetReceipt) -> str:
    return content_digest(
        "cardbi.dashboard-publication.v1",
        tuple(
            (f.name, getattr(receipt, f.name))
            for f in fields(receipt)
            if f.name != "receipt_sha256"
        ),
    )


def make_receipt(
    context: DashboardWriteContext, state: StoredDataset, now: datetime
) -> DashboardDatasetReceipt:
    d = state.dataset
    values: dict[str, object] = dict(
        snapshot_id=d.snapshot_id,
        build_id=context.build_id,
        actor_ref=context.actor.actor_ref,
        scope_sha256=scope_digest(d.scope),
        expected_generation=context.expected_generation,
        generation=context.expected_generation + 1,
        lease_generation=context.fence,
        owner_sha256=content_digest("cardbi.dashboard-owner.v1", context.owner),
        receipt_id=content_digest(
            "cardbi.dashboard-publication-id.v1", (context.build_id, d.snapshot_id)
        ),
        dataset_sha256=d.dataset_sha256,
        manifest_sha256=d.manifest.manifest_sha256,
        member_sha256=content_digest("cardbi.dashboard-members.v1", d.members),
        dependency_sha256=content_digest(
            "cardbi.dashboard-dependencies.v1", d.manifest.dependencies
        ),
        input_count=len(d.evidence),
        member_count=len(d.members),
        cell_count=len(d.cells),
        dependency_count=len(d.manifest.dependencies),
        published_at_utc=now,
    )
    digest = content_digest(
        "cardbi.dashboard-publication.v1",
        tuple(
            (f.name, values[f.name])
            for f in fields(DashboardDatasetReceipt)
            if f.name != "receipt_sha256"
        ),
    )
    # Explicit constructor arguments preserve the runtime/type boundary.
    return DashboardDatasetReceipt(
        d.snapshot_id,
        context.build_id,
        context.actor.actor_ref,
        scope_digest(d.scope),
        context.expected_generation,
        context.expected_generation + 1,
        context.fence,
        str(values["owner_sha256"]),
        str(values["receipt_id"]),
        digest,
        d.dataset_sha256,
        d.manifest.manifest_sha256,
        str(values["member_sha256"]),
        str(values["dependency_sha256"]),
        len(d.evidence),
        len(d.members),
        len(d.cells),
        len(d.manifest.dependencies),
        now,
    )
