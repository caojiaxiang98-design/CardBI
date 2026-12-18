"""Offline build identities and trusted server ports; no source execution surface."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from sqlalchemy import Connection
from cardbi.contracts.access import ApplicationRole, Principal
from cardbi.contracts.report_facts import FixedInputBundle
from cardbi.contracts.report_input import (
    DependencyVersion,
    SourceTimeState,
    _count,
    _digest,
    _text,
    _utc,
)
from cardbi.local_validation.contracts import LocalErrorCode, LocalInputReceipt
from cardbi.local_validation.repository import _fail
from .contracts import DashboardScope
from .dataset_contracts import DashboardDataset, content_digest, scope_units
from .publication_contracts import (
    BuildRecord,
    DashboardDatasetReceipt,
    DashboardWriteContext,
    build_input_binding,
    build_request_digest,
    planned_snapshot_id,
)
from .publication_ports import InputHolds

Identity = Callable[[Principal], Principal]


class FreezeNotCommitted(RuntimeError):
    """Fresh readback proved absent freeze under the same live original claim.

    Defer to later fenced recovery; never repeat DML in the ambiguous call. This
    signal cannot mean unreadable/malformed metadata or an arbitrary provider error.
    """


def authorize(actor: Principal, scope: DashboardScope) -> None:
    actor.__post_init__()
    scope_units(scope)
    if actor.role is not ApplicationRole.ADMINISTRATOR or not set(scope.institution_ids) <= set(
        actor.institution_ids
    ):
        _fail(LocalErrorCode.UNAUTHORIZED, 403)


def exact_receipts(scope: DashboardScope, receipts: tuple[LocalInputReceipt, ...]) -> None:
    if type(receipts) is not tuple or not receipts or len(receipts) > 62:
        _fail(LocalErrorCode.SOURCE_INCOMPLETE)
    for receipt in receipts:
        receipt.__post_init__()
        if (
            receipt.reuse_key.launch_key.source != "card_order2.v1"
            or receipt.reuse_key.launch_key.mode.value != "local_nonformal"
        ):
            _fail(LocalErrorCode.PLAN_STALE)
    if (
        len({r.input_version_id for r in receipts}) != len(receipts)
        or {
            (r.reuse_key.launch_key.business_date, r.reuse_key.launch_key.institution_id)
            for r in receipts
        }
        != scope_units(scope)
        or len(receipts) != len(scope_units(scope))
    ):
        _fail(LocalErrorCode.SOURCE_INCOMPLETE)
    signatures = {
        (
            r.reuse_key.binding_generation,
            r.reuse_key.artifact_sha256,
            r.reuse_key.capability_sha256,
            r.reuse_key.parser_version,
            r.reuse_key.dedup_version,
        )
        for r in receipts
    }
    if len(signatures) != 1:
        _fail(LocalErrorCode.PLAN_STALE)


@dataclass(frozen=True)
class BuildRequest:
    scope: DashboardScope
    source_job_id: str | None = None
    receipts: tuple[LocalInputReceipt, ...] = ()

    def __post_init__(self) -> None:
        scope_units(self.scope)
        if self.source_job_id is None:
            if self.receipts:
                _fail(LocalErrorCode.PLAN_STALE)
        else:
            _text(self.source_job_id, 128)
            exact_receipts(self.scope, self.receipts)
            object.__setattr__(
                self, "receipts", tuple(sorted(self.receipts, key=lambda r: r.input_version_id))
            )

    def digest(self, actor_ref: str) -> str:
        self.__post_init__()
        if self.source_job_id is None:
            return build_request_digest(actor_ref, self.scope)
        return content_digest(
            "cardbi.dashboard-source-job-build.v1",
            (
                actor_ref,
                self.scope,
                self.source_job_id,
                tuple(sorted(self.receipts, key=lambda r: r.input_version_id)),
            ),
        )


def verify_bundle(
    scope: DashboardScope, receipts: tuple[LocalInputReceipt, ...], bundle: FixedInputBundle
) -> None:
    exact_receipts(scope, receipts)
    bundle.__post_init__()
    selections = {s.input_version_id: s for s in bundle.manifest.inputs}
    evidence = {e.selection.input_version_id: e for e in bundle.evidence}
    if (
        len(selections) != len(receipts)
        or bundle.manifest.source_time_state is not SourceTimeState.TIMEZONE_UNCONFIRMED
    ):
        _fail(LocalErrorCode.PLAN_STALE)
    for r in receipts:
        s = selections.get(r.input_version_id)
        key = r.reuse_key.launch_key
        if (
            s is None
            or s.run_id != r.attempt_id
            or (
                s.batch_identity.source_resource_id,
                s.batch_identity.institution_id,
                s.batch_identity.business_date,
                s.raw_sha256,
                s.accepted_content_sha256,
            )
            != (
                key.source,
                key.institution_id,
                key.business_date,
                r.raw_sha256,
                r.accepted_content_sha256,
            )
        ):
            _fail(LocalErrorCode.PLAN_STALE)
        e = evidence.get(r.input_version_id)
        if (
            e is None
            or not e.complete
            or (
                e.member_sha256,
                e.raw_count,
                e.accepted_count,
                e.duplicate_count,
                e.committed_at_utc,
                e.conflict_count,
                e.quarantined_count,
            )
            != (
                r.member_sha256,
                r.raw_count,
                r.accepted_count,
                r.duplicate_count,
                r.committed_at_utc,
                0,
                0,
            )
        ):
            _fail(LocalErrorCode.QUALITY_FAILED)
    if bundle.manifest.cutoff_utc != max(r.committed_at_utc for r in receipts):
        _fail(LocalErrorCode.PLAN_STALE)


@dataclass(frozen=True)
class FrozenBuild:
    build_id: str
    actor_ref: str
    scope: DashboardScope
    request_sha256: str
    receipts: tuple[LocalInputReceipt, ...]
    dependencies: tuple[DependencyVersion, ...]
    cutoff_utc: datetime
    expected_generation: int
    frozen_at_utc: datetime
    frozen_by_fence: int

    def __post_init__(self) -> None:
        _text(self.build_id, 64)
        _text(self.actor_ref, 128)
        _digest(self.request_sha256)
        _count(self.expected_generation)
        _count(self.frozen_by_fence, 1)
        _utc(self.cutoff_utc)
        _utc(self.frozen_at_utc)
        exact_receipts(self.scope, self.receipts)
        object.__setattr__(
            self, "receipts", tuple(sorted(self.receipts, key=lambda r: r.input_version_id))
        )
        if type(self.dependencies) is not tuple or not 1 <= len(self.dependencies) <= 32:
            _fail(LocalErrorCode.PLAN_STALE)
        for dependency in self.dependencies:
            dependency.__post_init__()
        if len({d.kind for d in self.dependencies}) != len(
            self.dependencies
        ) or self.dependencies != tuple(sorted(self.dependencies, key=lambda d: d.kind)):
            _fail(LocalErrorCode.PLAN_STALE)
        if (
            self.cutoff_utc != max(r.committed_at_utc for r in self.receipts)
            or self.frozen_at_utc < self.cutoff_utc
        ):
            _fail(LocalErrorCode.PLAN_STALE)

    @property
    def snapshot_id(self) -> str:
        return planned_snapshot_id(self.build_id)

    @property
    def payload_sha256(self) -> str:
        return build_input_binding(
            build_id=self.build_id,
            actor_ref=self.actor_ref,
            snapshot_id=self.snapshot_id,
            scope=self.scope,
            receipts=self.receipts,
            bucket_definitions=(),
            dependencies=self.dependencies,
            cutoff_utc=self.cutoff_utc,
        )

    def context(self, record: BuildRecord, actor: Principal) -> DashboardWriteContext:
        authorize(actor, self.scope)
        if (
            record.build_id != self.build_id
            or record.scope != self.scope
            or record.actor_ref != actor.actor_ref
            or record.state != "running"
            or record.payload_sha256 != self.payload_sha256
            or record.expected_generation != self.expected_generation
            or record.owner is None
            or record.snapshot_id not in (None, self.snapshot_id)
        ):
            _fail(LocalErrorCode.PLAN_STALE)
        return DashboardWriteContext(
            self.build_id,
            actor,
            record.owner,
            record.fence,
            self.expected_generation,
            self.receipts,
            record.expires_at_utc,
        )


class BuildState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"
    EXPIRED = "expired"


@dataclass(frozen=True)
class BuildStatus:
    build_id: str
    state: BuildState
    scope: DashboardScope
    expires_at_utc: datetime
    snapshot_id: str | None
    version: str = field(default="cardbi.dashboard-build-status.v1", init=False)

    def __post_init__(self) -> None:
        _text(self.build_id, 64)
        _utc(self.expires_at_utc)
        if (
            type(self.scope) is not DashboardScope
            or type(self.state) is not BuildState
            or self.version != "cardbi.dashboard-build-status.v1"
        ):
            _fail(LocalErrorCode.SCHEMA_DRIFT)
        scope_units(self.scope)
        if self.state is BuildState.SUCCEEDED:
            if self.snapshot_id is None:
                _fail(LocalErrorCode.SCHEMA_DRIFT)
            _digest(self.snapshot_id)
        elif self.snapshot_id is not None:
            _fail(LocalErrorCode.SCHEMA_DRIFT)

    @classmethod
    def of(cls, record: BuildRecord) -> "BuildStatus":
        return cls(
            record.build_id,
            BuildState(record.state),
            record.scope,
            record.expires_at_utc,
            record.snapshot_id if record.state == "succeeded" else None,
        )


class InitialSelection(Protocol):
    """Server-only latest selection, called ONLY before a positively absent freeze."""

    def select(self, scope: DashboardScope, actor: Principal) -> tuple[LocalInputReceipt, ...]: ...


class HeldFixedInputs(Protocol):
    """Live native pins AND current SQL membership endpoints, not a bundle proof.

    Future adapter retains pins through writer commit, authenticates exact receipts
    in <=14-unit chunks, rejects dependency drift, and exposes the SAME active
    trusted authority as the writer's InputHolds. No pickle/boolean/hash authority.
    """

    receipts: tuple[LocalInputReceipt, ...]
    bundle: FixedInputBundle
    valid_until: datetime
    publication_inputs: InputHolds

    def attest(self, connection: Connection) -> None:
        """Bounded live endpoint/identity/receipt checks on the freeze TX connection."""
        ...

    def before_commit(self) -> None: ...


class FixedInputAuthority(Protocol):
    def hold_exact(
        self,
        scope: DashboardScope,
        receipts: tuple[LocalInputReceipt, ...],
        actor: Principal,
        dependencies: tuple[DependencyVersion, ...] | None,
        *,
        lease: "BuildLease | None" = None,
    ) -> AbstractContextManager[HeldFixedInputs]: ...


class BuildLease(Protocol):
    """Server-owned metadata lease, not fixed-input/source authority.

    Native adapters must call limit as soon as each retained deadline is known,
    before lengthy work under that native hold. Limits can only tighten.
    """

    @property
    def record(self) -> BuildRecord: ...
    def assert_valid(self) -> None: ...
    def checkpoint(self) -> BuildRecord: ...
    def limit(self, valid_until: datetime) -> None: ...
    def gate(self) -> AbstractContextManager[None]: ...
    def request_stop(self) -> None: ...


class BuildLeaseScopes(Protocol):
    def hold(self, record: BuildRecord) -> AbstractContextManager[BuildLease]: ...
    def request_stop(self) -> None: ...
    def close(self, *, timeout: float = 1.0) -> None: ...


class Publisher(Protocol):
    def publish(
        self, dataset: DashboardDataset, expected_revision: int
    ) -> DashboardDatasetReceipt: ...


class WriterFactory(Protocol):
    def __call__(
        self, context: DashboardWriteContext, inputs: InputHolds, *, lease: BuildLease
    ) -> Publisher:
        """Compose the real 2c DashboardDatasetWriter with these server inputs."""
        ...


class BuildStore(Protocol):
    def replay(self, request: BuildRequest, actor: Principal, key: str) -> BuildRecord | None: ...
    def submit(self, request: BuildRequest, actor: Principal, key: str) -> BuildRecord: ...
    def submit_fixed(
        self, request: BuildRequest, actor: Principal, key: str, held: HeldFixedInputs
    ) -> BuildRecord: ...
    def find(self, actor: Principal, key: str) -> BuildRecord | None: ...
    def get(self, build_id: str, actor: Principal) -> BuildRecord: ...
    def claim(self, owner: str) -> BuildRecord | None: ...
    def frozen(self, record: BuildRecord) -> FrozenBuild | None: ...
    def freeze(
        self, record: BuildRecord, actor: Principal, held: HeldFixedInputs
    ) -> FrozenBuild: ...
    def renew(
        self, record: BuildRecord, *, actor: Principal, valid_until: datetime
    ) -> BuildRecord: ...
    def cancel(self, build_id: str, actor: Principal) -> BuildRecord: ...
    def fail(self, record: BuildRecord, state: BuildState) -> None: ...
    def publication(self, build_id: str, actor: Principal) -> DashboardDatasetReceipt | None: ...
