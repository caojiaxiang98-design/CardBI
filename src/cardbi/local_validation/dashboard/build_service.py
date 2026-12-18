"""Offline orchestration only. No Runner, CLI, profile, source launch or default adapter."""

from collections.abc import Callable
from datetime import datetime

from cardbi.contracts.access import Principal
from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.contracts import LocalErrorCode, LocalInputReceipt, LocalJobState
from cardbi.local_validation.repository import LocalRepositoryError, _fail
from .build_contracts import (
    BuildRequest,
    BuildStatus,
    BuildStore,
    BuildState,
    FixedInputAuthority,
    InitialSelection,
    WriterFactory,
    Identity,
    authorize,
    exact_receipts,
    verify_bundle,
    FreezeNotCommitted,
    BuildLease,
    BuildLeaseScopes,
)
from .build_leases import ThreadedBuildLeaseScopes, LeaseDatasetStore, LeaseInputHolds
from .collection_ports import SourceJobs
from .contracts import DashboardScope
from .dataset import build_dataset
from .publication_contracts import BuildRecord, CommitUnknown, DashboardDatasetReceipt
from .publication_contracts import DashboardWriteContext
from .publication_ports import DatasetStore, InputHolds
from .dataset_repository import DashboardDatasetWriter


class PublishedDatasetWriters:
    """Exact real-2c constructor adapter; host still supplies genuine active holds."""

    def __init__(
        self, store: DatasetStore, *, clock: Callable[[], datetime], reauthorize: Identity
    ) -> None:
        self._store, self._clock, self._identity = store, clock, reauthorize

    def __call__(
        self, context: DashboardWriteContext, inputs: InputHolds, *, lease: BuildLease
    ) -> DashboardDatasetWriter:
        return DashboardDatasetWriter(
            LeaseDatasetStore(self._store, lease),
            inputs=LeaseInputHolds(inputs, lease),
            context=lambda: context,
            clock=self._clock,
            reauthorize=self._identity,
        )


def current_actor(identity: Identity, actor: Principal, scope: DashboardScope) -> Principal:
    current = identity(actor)
    if current.actor_ref != actor.actor_ref:
        _fail(LocalErrorCode.UNAUTHORIZED, 403)
    authorize(current, scope)
    return current


class DashboardBuildService:
    """Explicit analysis submit/poll; no input selector/RAW authority in Web."""

    def __init__(self, repository: BuildStore, *, reauthorize: Identity) -> None:
        self._repo, self._identity = repository, reauthorize

    def submit(self, scope: DashboardScope, actor: Principal, key: str) -> BuildStatus:
        actor = current_actor(self._identity, actor, scope)
        return BuildStatus.of(self._repo.submit(BuildRequest(scope), actor, key))

    def get(self, build_id: str, actor: Principal) -> BuildStatus:
        record = self._repo.get(build_id, actor)
        current_actor(self._identity, actor, record.scope)
        return BuildStatus.of(record)

    def find(self, actor: Principal, key: str) -> BuildStatus | None:
        record = self._repo.find(actor, key)
        if record is None:
            return None
        current_actor(self._identity, actor, record.scope)
        return BuildStatus.of(record)

    def cancel(self, build_id: str, actor: Principal) -> BuildStatus:
        record = self._repo.get(build_id, actor)
        actor = current_actor(self._identity, actor, record.scope)
        return BuildStatus.of(self._repo.cancel(build_id, actor))


class SourceJobBuilds:
    """Implements actual 5b OfflineBuilds port, with exact atomic admission freeze.

    Requires a separately implemented live fixed-input adapter. No default/echo
    authority is provided. Original completed job inputs NEVER go through latest.
    """

    def __init__(
        self,
        repository: BuildStore,
        *,
        jobs: SourceJobs,
        authority: FixedInputAuthority,
        reauthorize: Identity,
    ) -> None:
        self._repo, self._jobs, self._inputs, self._identity = (
            repository,
            jobs,
            authority,
            reauthorize,
        )

    def submit(
        self,
        scope: DashboardScope,
        receipts: tuple[LocalInputReceipt, ...],
        actor: Principal,
        source_job_id: str,
        key: str,
    ) -> BuildRecord:
        actor = current_actor(self._identity, actor, scope)
        request = BuildRequest(scope, source_job_id, receipts)
        prior = self._repo.replay(request, actor, key)
        if prior is not None:
            return prior  # original durable request; no source/native reopen on exact replay
        job = self._jobs.inspect_job(source_job_id, actor)
        job.__post_init__()
        actual_scope = DashboardScope(
            job.request.window, job.request.comparison_window, job.request.institution_ids
        )
        actual_receipts = tuple(
            unit.input_receipt for unit in job.units if unit.input_receipt is not None
        )
        if (
            job.job_id != source_job_id
            or job.actor_ref != actor.actor_ref
            or job.state is not LocalJobState.SUCCEEDED
            or job.cancel_requested
            or job.snapshot_id is None
            or job.publication_receipt_id is None
            or actual_scope != scope
            or len(actual_receipts) != len(job.units)
            or tuple(u.reuse_key.launch_key for u in job.units) != job.request.launch_keys
            or tuple(sorted(actual_receipts, key=lambda r: r.input_version_id)) != request.receipts
        ):
            _fail(LocalErrorCode.PLAN_STALE)
        with self._inputs.hold_exact(scope, request.receipts, actor, None) as held:
            actor = current_actor(self._identity, actor, scope)
            verify_bundle(scope, request.receipts, held.bundle)
            if held.receipts != request.receipts:
                _fail(LocalErrorCode.PLAN_STALE)
            return self._repo.submit_fixed(request, actor, key, held)

    def find(self, actor: Principal, key: str) -> BuildRecord | None:
        return self._repo.find(actor, key)

    def get(self, build_id: str, actor: Principal) -> BuildRecord:
        return self._repo.get(build_id, actor)

    def publication(self, build_id: str, actor: Principal) -> DashboardDatasetReceipt | None:
        return self._repo.publication(build_id, actor)  # immutable original 2c history readback


class DashboardBuildPump:
    """One bounded claim per tick, expensive native/build work outside SQL gates.

    Host must supply current actor lookup, real 2c writer factory and active native
    hold adapter; none are made from status/hash booleans. The default metadata
    lease keeper covers all long work; native chunk/retention enabling is separate.
    """

    def __init__(
        self,
        repository: BuildStore,
        *,
        authority: FixedInputAuthority,
        selection: InitialSelection | None,
        writers: WriterFactory,
        actors: Callable[[str], Principal],
        clock: Callable[[], datetime],
        leases: BuildLeaseScopes | None = None,
    ) -> None:
        self._repo, self._inputs, self._selection = repository, authority, selection
        self._writers, self._actors = writers, actors
        self._leases = (
            leases
            if leases is not None
            else ThreadedBuildLeaseScopes(repository, actors=actors, clock=clock)
        )

    def _actor(self, record: BuildRecord) -> Principal:
        actor = self._actors(record.actor_ref)
        if actor.actor_ref != record.actor_ref:
            _fail(LocalErrorCode.UNAUTHORIZED)
        authorize(actor, record.scope)
        return actor

    def tick(self, owner: str) -> bool:
        record = self._repo.claim(owner)
        if record is None:
            return False
        if record.state == "expired":
            return True  # one durable expiry transition, no input or source work
        try:
            with self._leases.hold(record) as lease:
                self._run(lease)
        except FreezeNotCommitted:
            return True
        except (CommitUnknown, LocalRepositoryError, SnapshotContractError, RuntimeError) as error:
            # A valid commit may precede an exit/renewal acknowledgement failure.
            # Original durable publication is the only recovery authority.
            try:
                actor = self._actor(record)
                if self._repo.publication(record.build_id, actor) is not None:
                    return True
            except LocalRepositoryError, SnapshotContractError:
                pass
            state = (
                BuildState.UNKNOWN
                if isinstance(error, CommitUnknown)
                or getattr(error, "code", None) == LocalErrorCode.COMMIT_UNKNOWN
                else BuildState.FAILED
            )
            try:
                self._repo.fail(record, state)
            except LocalRepositoryError as failure:
                if failure.code is not LocalErrorCode.LEASE_LOST:
                    raise
        return True

    def _run(self, lease: BuildLease) -> None:
        record = lease.record
        actor = self._actor(record)  # before receipt/selection/native reads
        frozen = self._repo.frozen(record)
        if frozen is None:
            if self._selection is None:
                _fail(LocalErrorCode.DIMENSIONS_NOT_READY)
            receipts = self._selection.select(record.scope, actor)
        else:
            receipts = frozen.receipts
        exact_receipts(record.scope, receipts)
        receipts = tuple(sorted(receipts, key=lambda r: r.input_version_id))
        record = lease.checkpoint()
        actor = self._actor(record)
        with self._inputs.hold_exact(
            record.scope,
            receipts,
            actor,
            None if frozen is None else frozen.dependencies,
            lease=lease,
        ) as held:
            lease.limit(held.valid_until)
            verify_bundle(record.scope, receipts, held.bundle)
            if tuple(sorted(held.receipts, key=lambda r: r.input_version_id)) != tuple(
                sorted(receipts, key=lambda r: r.input_version_id)
            ):
                _fail(LocalErrorCode.PLAN_STALE)
            record = lease.checkpoint()
            actor = self._actor(record)
            if frozen is None:
                with lease.gate():
                    frozen = self._repo.freeze(record, actor, held)
                record = lease.record
            if (
                tuple(sorted(held.receipts, key=lambda r: r.input_version_id)) != frozen.receipts
                or held.bundle.manifest.dependencies != frozen.dependencies
                or held.bundle.manifest.cutoff_utc != frozen.cutoff_utc
            ):
                _fail(LocalErrorCode.PLAN_STALE)
            record = lease.checkpoint()
            dataset = build_dataset(
                held.bundle, record.scope, frozen.snapshot_id, bucket_definitions=()
            )
            record = lease.checkpoint()
            actor = self._actor(record)
            context = frozen.context(record, actor)
            try:
                receipt = self._writers(context, held.publication_inputs, lease=lease).publish(
                    dataset, frozen.expected_generation
                )
            except CommitUnknown:
                recovered = self._repo.publication(record.build_id, actor)
                if recovered is None:
                    raise
                receipt = recovered
            original = self._repo.publication(record.build_id, actor)
            if (
                original is None
                or original != receipt
                or original.snapshot_id != frozen.snapshot_id
            ):
                _fail(LocalErrorCode.COMMIT_UNKNOWN)
            # No separate mark-complete: the real 2c writer committed it atomically.
