"""Worker-only exact fixed-input holds and initial metadata selection.

No source execution/profile/CLI port. Preparation uses the same concrete native
pins and SQL-verified endpoint boundary as publication, retained through freeze
and writer commit. Latest selection is separate and never used by a fixed hold.
"""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256

from sqlalchemy import Connection, select
from sqlalchemy.exc import SQLAlchemyError

from cardbi.contracts.access import Principal
from cardbi.contracts.report_facts import FixedInputBundle, FixedInputRow
from cardbi.contracts.report_input import BuildMode, DependencyVersion, _utc, canonical_manifest
from cardbi.local_validation.contracts import (
    LocalInputReceipt,
    LocalLaunchKey,
    LocalPolicy,
    LocalErrorCode,
)
from cardbi.local_validation.input_repository import (
    MySqlLocalInputRepository,
    _assemble_bundle,
    _check_candidate,
)
from cardbi.local_validation.repository import _fail
from cardbi.local_validation.ingestion import LocalValidationError
from cardbi.local_validation.local_source_artifacts import LocalSourceError
from cardbi.local_validation.schema import local_input_version
from cardbi.local_validation.source_authority import (
    RecordedLocalInputSourceAuthority,
    PinnedLocalCandidate,
)
from cardbi.metrics.definitions import metric_dependencies
from .build_contracts import (
    BuildLease,
    HeldFixedInputs,
    Identity,
    authorize,
    exact_receipts,
    verify_bundle,
)
from .contracts import DashboardScope
from .dataset_contracts import DashboardDataset, scope_units
from .membership_shape import qualify_membership_shape
from .publication_contracts import DashboardWriteContext
from .publication_ports import HeldInputs, InputHolds
from .source_metadata import (
    _capture_membership,
    _VerifiedMembership,
    attest_metadata,
    check_current,
)


def _actor(identity: Identity, actor: Principal, scope: DashboardScope) -> Principal:
    authorize(actor, scope)
    current = identity(actor)
    if current.actor_ref != actor.actor_ref:
        _fail(LocalErrorCode.UNAUTHORIZED, 403)
    authorize(current, scope)
    return current


@contextmanager
def _closed_errors() -> Iterator[None]:
    try:
        yield
    except (LocalValidationError, LocalSourceError) as error:
        _fail(error.code)
    except SQLAlchemyError:
        _fail(LocalErrorCode.SOURCE_INCOMPLETE)


class _PublicationHeld:
    def __init__(self, owner: "_ExactHeld") -> None:
        self._owner = owner
        self.bundle, self.valid_until = owner.bundle, owner.valid_until

    def attest(self, connection: Connection | None) -> FixedInputBundle:
        if connection is None:
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)
        self._owner.attest(connection)
        return self.bundle

    def before_commit(self) -> None:
        self._owner.before_commit()


class _PublicationInputs:
    def __init__(self, owner: "_ExactHeld") -> None:
        self._owner = owner

    @contextmanager
    def hold(
        self, context: DashboardWriteContext, dataset: DashboardDataset
    ) -> Iterator[HeldInputs]:
        owner = self._owner
        owner.before_commit()
        context.__post_init__()
        if (
            context.actor.actor_ref != owner.actor.actor_ref
            or dataset.scope != owner.scope
            or tuple(sorted(context.receipts, key=lambda r: r.input_version_id)) != owner.receipts
            or dataset.bucket_definitions
            or dataset.manifest != owner.bundle.manifest
        ):
            _fail(LocalErrorCode.PLAN_STALE)
        _actor(owner.authority._identity, context.actor, owner.scope)
        yield _PublicationHeld(owner)  # same native handles/endpoints, no reopen/reselection


class _ExactHeld:
    def __init__(
        self,
        authority: "DashboardFixedInputAuthority",
        actor: Principal,
        scope: DashboardScope,
        receipts: tuple[LocalInputReceipt, ...],
        pins: tuple[PinnedLocalCandidate, ...],
        proofs: tuple[_VerifiedMembership, ...],
        bundle: FixedInputBundle,
        metrics: tuple[DependencyVersion, ...],
    ) -> None:
        self.authority, self.actor, self.scope, self.receipts = authority, actor, scope, receipts
        self._pins, self._proofs, self.bundle, self._metrics = pins, proofs, bundle, metrics
        self._active = True
        self.valid_until = min(
            min(r.committed_at_utc, pin.candidate.evidence.finished_at_utc)
            for r, pin in zip(receipts, pins, strict=True)
        ) + timedelta(days=LocalPolicy().data_retention_days)
        self.publication_inputs: InputHolds = _PublicationInputs(self)

    def before_commit(self) -> None:
        with _closed_errors():
            self._check()

    def _check(self) -> None:
        if not self._active:
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)
        _actor(self.authority._identity, self.actor, self.scope)
        if tuple(metric_dependencies()) != self._metrics:
            _fail(LocalErrorCode.PLAN_STALE)
        repo = self.authority._repo
        for receipt, pin in zip(self.receipts, self._pins, strict=True):
            pin.assert_identity()
            check_current(repo, receipt, pin.candidate)

    def attest(self, connection: Connection) -> None:
        with _closed_errors():
            self.before_commit()
            for receipt, pin, proof in zip(self.receipts, self._pins, self._proofs, strict=True):
                attest_metadata(self.authority._repo, connection, receipt, pin.candidate, proof)
            self.before_commit()


class DashboardFixedInputAuthority:
    def __init__(
        self,
        repository: MySqlLocalInputRepository,
        *,
        reauthorize: Identity,
        clock: Callable[[], datetime],
    ) -> None:
        self._repo, self._identity, self._clock = repository, reauthorize, clock

    def _disclose(self, lease: BuildLease | None, deadline: datetime) -> None:
        _utc(deadline)
        if lease is not None:
            lease.limit(deadline)  # tighten/persist before more expensive preparation
        now = self._clock()
        _utc(now)
        if now >= deadline:
            _fail(LocalErrorCode.PLAN_EXPIRED)
        if lease is not None:
            lease.assert_valid()

    @contextmanager
    def hold_exact(
        self,
        scope: DashboardScope,
        receipts: tuple[LocalInputReceipt, ...],
        actor: Principal,
        dependencies: tuple[DependencyVersion, ...] | None = None,
        *,
        lease: BuildLease | None = None,
    ) -> Iterator[HeldFixedInputs]:
        consumer_failed = False
        try:
            with self._prepare(scope, receipts, actor, dependencies, lease=lease) as held:
                try:
                    yield held
                except BaseException:
                    consumer_failed = True
                    raise
        except (LocalValidationError, LocalSourceError, SQLAlchemyError) as error:
            if consumer_failed:
                raise
            _fail(
                error.code
                if isinstance(error, (LocalValidationError, LocalSourceError))
                else LocalErrorCode.SOURCE_INCOMPLETE
            )

    @contextmanager
    def _prepare(
        self,
        scope: DashboardScope,
        receipts: tuple[LocalInputReceipt, ...],
        actor: Principal,
        dependencies: tuple[DependencyVersion, ...] | None,
        *,
        lease: BuildLease | None,
    ) -> Iterator[_ExactHeld]:
        actor = _actor(self._identity, actor, scope)  # before connection/receipt/native reads
        exact_receipts(scope, receipts)
        receipts = tuple(sorted(receipts, key=lambda r: r.input_version_id))
        native = self._repo._authority
        if not isinstance(native, RecordedLocalInputSourceAuthority):
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)
        retention = timedelta(days=LocalPolicy().data_retention_days)
        # Receipt deadlines are already known: cap them before native acquisition.
        # Native evidence can disclose an earlier RAW deadline below, never extend it.
        for receipt in receipts:
            self._disclose(lease, receipt.committed_at_utc + retention)
        metrics = tuple(metric_dependencies())
        with ExitStack() as stack:
            pins: list[PinnedLocalCandidate] = []
            proofs: list[_VerifiedMembership] = []
            rows: list[FixedInputRow] = []
            # Chunk verification obeys the existing 14-unit source-input boundary;
            # the outer stack retains ALL <=62 exact native proofs through commit.
            for offset in range(0, len(receipts), LocalPolicy().max_units):
                if lease is not None:
                    lease.assert_valid()
                actor = _actor(self._identity, actor, scope)
                chunk = receipts[offset : offset + LocalPolicy().max_units]
                chunk_rows = []
                with self._repo._engine.connect() as connection:
                    qualify_membership_shape(connection)  # outside freeze/publication SQL gates
                    for receipt in chunk:
                        if lease is not None:
                            lease.assert_valid()
                        _actor(self._identity, actor, scope)
                        attempt = self._repo._ledger._attempt(connection, receipt.attempt_id)

                        def raw_limit(
                            deadline: datetime,
                            receipt_bound: datetime = receipt.committed_at_utc + retention,
                        ) -> None:
                            self._disclose(lease, min(receipt_bound, deadline))

                        pin = stack.enter_context(
                            native.hold_pinned(attempt, retention_limit=raw_limit)
                        )
                        self._disclose(
                            lease,
                            min(receipt.committed_at_utc, pin.candidate.evidence.finished_at_utc)
                            + retention,
                        )
                        _check_candidate(
                            pin.candidate,
                            self._repo._current(receipt.reuse_key.launch_key),
                            self._repo._clock(),
                        )
                        _actor(self._identity, actor, scope)  # native parsing may have blocked
                        verified = self._repo._read_one(connection, receipt, pin.candidate)
                        if lease is not None:
                            lease.assert_valid()
                        proofs.append(_capture_membership(receipt, verified))
                        pins.append(pin)
                        chunk_rows.extend(verified)
                verified_chunk = _assemble_bundle(chunk, tuple(chunk_rows))
                rows.extend(verified_chunk.rows)
                if lease is not None:
                    lease.assert_valid()
            bundle = _assemble_bundle(
                receipts,
                tuple(
                    sorted(
                        rows, key=lambda r: (r.selection.input_version_id, r.record.row_version_id)
                    )
                ),
            )
            versions = {d.kind: d for d in bundle.manifest.dependencies}
            for dependency in metrics:
                if dependency.kind in versions and versions[dependency.kind] != dependency:
                    _fail(LocalErrorCode.PLAN_STALE)
                versions[dependency.kind] = dependency
            current = tuple(sorted(versions.values(), key=lambda d: d.kind))
            if dependencies is not None and dependencies != current:
                _fail(
                    LocalErrorCode.PLAN_STALE
                )  # never overwrite current versions with frozen caller hashes
            manifest = replace(bundle.manifest, dependencies=current)
            bundle = replace(
                bundle,
                manifest=replace(
                    manifest, manifest_sha256=sha256(canonical_manifest(manifest)).hexdigest()
                ),
            )
            verify_bundle(scope, receipts, bundle)
            held = _ExactHeld(
                self, actor, scope, receipts, tuple(pins), tuple(proofs), bundle, metrics
            )
            try:
                if lease is not None:
                    lease.assert_valid()
                held.before_commit()
                yield held
                held.before_commit()
            finally:
                held._active = False


class MySqlDashboardInitialSelection:
    """Worker-only initial selection; a frozen build never calls this adapter."""

    def __init__(
        self,
        repository: MySqlLocalInputRepository,
        *,
        reauthorize: Identity,
        clock: Callable[[], datetime],
    ) -> None:
        self._repo, self._identity = repository, reauthorize
        self._clock = clock

    def select(self, scope: DashboardScope, actor: Principal) -> tuple[LocalInputReceipt, ...]:
        with _closed_errors():
            return self._select(scope, actor)

    def _select(self, scope: DashboardScope, actor: Principal) -> tuple[LocalInputReceipt, ...]:
        actor = _actor(self._identity, actor, scope)
        cutoff = self._clock()
        _utc(cutoff)
        receipts = []
        table = local_input_version
        with self._repo._engine.connect() as connection:
            for day, institution in sorted(scope_units(scope)):
                _actor(self._identity, actor, scope)
                key = LocalLaunchKey(BuildMode.LOCAL_NONFORMAL, "card_order2.v1", institution, day)
                rows = (
                    connection.execute(
                        select(table)
                        .where(
                            table.c.mode == key.mode.value,
                            table.c.source == key.source,
                            table.c.institution_id == institution,
                            table.c.business_date == day,
                            table.c.committed_at_utc <= cutoff,
                        )
                        .order_by(table.c.committed_at_utc.desc())
                        .limit(2)
                    )
                    .mappings()
                    .all()
                )
                if (
                    not rows
                    or (
                        len(rows) > 1 and rows[0]["committed_at_utc"] == rows[1]["committed_at_utc"]
                    )
                    or rows[0]["complete"] != 1
                    or rows[0]["conflict_count"]
                    or rows[0]["quarantined_count"]
                ):
                    _fail(LocalErrorCode.SOURCE_INCOMPLETE)
                _actor(self._identity, actor, scope)
                receipt = self._repo._ledger._receipt(connection, rows[0]["input_version_id"])
                if (
                    receipt.reuse_key.launch_key != key
                    or receipt.reuse_key != self._repo._current(key)
                    or receipt.committed_at_utc != rows[0]["committed_at_utc"]
                    or not receipt.committed_at_utc
                    <= cutoff
                    < receipt.committed_at_utc + timedelta(days=LocalPolicy().data_retention_days)
                ):
                    _fail(LocalErrorCode.PLAN_STALE)
                receipts.append(receipt)
        _actor(self._identity, actor, scope)
        result = tuple(sorted(receipts, key=lambda r: r.input_version_id))
        exact_receipts(scope, result)
        return result
