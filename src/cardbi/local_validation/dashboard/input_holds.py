"""Server-only authenticated input adapter; pins native proofs through CAS.

Uses the existing repository's authenticated source/lifecycle/member validators.
Never calls source launch/read_fixed (which would close proofs too early or impose
the collection-size bound). No proof/boolean/hash is accepted from publish callers.
"""

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from typing import Protocol
from contextlib import AbstractContextManager

from sqlalchemy import Connection
from cardbi.contracts.report_facts import FixedInputBundle, FixedInputRow
from cardbi.contracts.report_input import DependencyVersion, SafeCode, _reject, canonical_manifest
from cardbi.contracts.report_metrics import BucketDefinition
from cardbi.local_validation.contracts import LocalPolicy, LocalAttempt
from cardbi.local_validation.input_repository import (
    MySqlLocalInputRepository,
    _assemble_bundle,
    _check_candidate,
)
from cardbi.local_validation.source_authority import (
    RecordedLocalInputSourceAuthority,
    PinnedLocalCandidate,
)
from cardbi.metrics.buckets import bucket_dependency
from cardbi.metrics.definitions import metric_dependencies
from .dataset_contracts import DashboardDataset, scope_units
from .publication_contracts import DashboardWriteContext
from .publication_ports import HeldInputs
from .source_metadata import (
    attest_metadata,
    check_current,
    _capture_membership,
    _VerifiedMembership,
)
from .membership_shape import qualify_membership_shape


class ApprovedBucketHolds(Protocol):
    """Trusted approval-receipt provider, not a caller-supplied digest registry.

    Runtime has no approved defaults: absent provider rejects supplied definitions.
    Composition must supply a genuine retained approval authority when available.
    """

    def hold(
        self, definitions: tuple[BucketDefinition, ...]
    ) -> AbstractContextManager[tuple[BucketDefinition, ...]]: ...


class PinnedSourceAuthority(Protocol):
    def hold_pinned(
        self, attempt: "LocalAttempt"
    ) -> AbstractContextManager[PinnedLocalCandidate]: ...


class _Held:
    def __init__(
        self,
        provider: DashboardInputHoldProvider,
        stack: ExitStack,
        context: DashboardWriteContext,
        pinned: tuple[PinnedLocalCandidate, ...],
        bundle: FixedInputBundle,
        membership: tuple[_VerifiedMembership, ...],
    ) -> None:
        self._provider, self._stack, self._context, self._pinned = provider, stack, context, pinned
        self.bundle, self.active = bundle, True
        self._membership = membership
        self.valid_until = min(p.candidate.evidence.finished_at_utc for p in pinned) + timedelta(
            days=LocalPolicy().data_retention_days
        )

    def attest(self, connection: Connection | None) -> FixedInputBundle:
        if not self.active or connection is None:
            _reject(SafeCode.MISSING_EVIDENCE)
        repo = self._provider._repo
        for receipt, pin, membership in zip(
            self._context.receipts, self._pinned, self._membership, strict=True
        ):
            pin.assert_identity()
            attest_metadata(repo, connection, receipt, pin.candidate, membership)
        return self.bundle

    def before_commit(self) -> None:
        if not self.active:
            _reject(SafeCode.MISSING_EVIDENCE)
        for receipt, pin in zip(self._context.receipts, self._pinned, strict=True):
            pin.assert_identity()
            check_current(self._provider._repo, receipt, pin.candidate)


class DashboardInputHoldProvider:
    def __init__(
        self,
        repository: MySqlLocalInputRepository,
        *,
        bucket_authority: ApprovedBucketHolds | None = None,
        dependencies: tuple[DependencyVersion, ...] = (),
        pinned_authority: PinnedSourceAuthority | None = None,
    ) -> None:
        self._repo, self._buckets, self._dependencies = repository, bucket_authority, dependencies
        if pinned_authority is not None:
            configured: object = repository._authority
            if pinned_authority is not configured:
                _reject(SafeCode.INPUT_MISMATCH)
            self._native = pinned_authority
        elif isinstance(repository._authority, RecordedLocalInputSourceAuthority):
            self._native = repository._authority
        else:
            _reject(SafeCode.MISSING_EVIDENCE)  # no legacy echo/hash/stat-only fallback

    def _bundle(
        self,
        context: DashboardWriteContext,
        rows: tuple[FixedInputRow, ...],
        requested: DashboardDataset | FixedInputBundle,
    ) -> FixedInputBundle:
        bundle = _assemble_bundle(
            context.receipts,
            tuple(
                sorted(rows, key=lambda r: (r.selection.input_version_id, r.record.row_version_id))
            ),
        )
        definitions = (
            requested.bucket_definitions if isinstance(requested, DashboardDataset) else ()
        )
        versions = {d.kind: d for d in bundle.manifest.dependencies}
        for version in (
            *metric_dependencies(),
            *self._dependencies,
            *(bucket_dependency(b) for b in definitions),
        ):
            if version.kind in versions and versions[version.kind] != version:
                _reject(SafeCode.INPUT_MISMATCH)
            versions[version.kind] = version
        # Refresh uses the already authenticated/bound dependency set, not callers.
        if isinstance(requested, FixedInputBundle):
            versions.update((d.kind, d) for d in requested.manifest.dependencies)
        manifest = replace(bundle.manifest, dependencies=tuple(versions.values()))
        manifest = replace(
            manifest, manifest_sha256=sha256(canonical_manifest(manifest)).hexdigest()
        )
        return replace(bundle, manifest=manifest)

    @contextmanager
    def hold(
        self, context: DashboardWriteContext, dataset: DashboardDataset
    ) -> Iterator[HeldInputs]:
        context.__post_init__()
        context = replace(
            context, receipts=tuple(sorted(context.receipts, key=lambda r: r.input_version_id))
        )
        units = scope_units(dataset.scope)
        actual_units = {
            (r.reuse_key.launch_key.business_date, r.reuse_key.launch_key.institution_id)
            for r in context.receipts
        }
        if (
            len(units) > 62
            or actual_units != units
            or len(context.receipts) != len(units)
            or not set(dataset.scope.institution_ids) <= set(context.actor.institution_ids)
        ):
            _reject(SafeCode.COVERAGE_INCOMPLETE)
        stack = ExitStack()
        held = None
        try:
            if dataset.bucket_definitions:
                if self._buckets is None:
                    _reject(SafeCode.BUCKET_UNAPPROVED)
                approved = stack.enter_context(self._buckets.hold(dataset.bucket_definitions))
                if approved != dataset.bucket_definitions:
                    _reject(SafeCode.BUCKET_UNAPPROVED)
            pins, rows, memberships = [], [], []
            with self._repo._engine.connect() as connection:
                qualify_membership_shape(connection)  # once, OUTSIDE staging/build gate
                for receipt in context.receipts:
                    attempt = self._repo._ledger._attempt(connection, receipt.attempt_id)
                    pin = stack.enter_context(self._native.hold_pinned(attempt))
                    original = pin.candidate
                    _check_candidate(
                        original,
                        self._repo._current(receipt.reuse_key.launch_key),
                        self._repo._clock(),
                    )
                    pins.append(pin)
                    verified = self._repo._read_one(connection, receipt, original)
                    memberships.append(_capture_membership(receipt, verified))
                    rows.extend(verified)
            held = _Held(
                self,
                stack,
                context,
                tuple(pins),
                self._bundle(context, tuple(rows), dataset),
                tuple(memberships),
            )
            yield held
        except BaseException:
            if held is not None:
                held.active = False
            try:
                stack.close()
            except Exception:
                pass  # preserve the consumer/gate failure
            raise
        else:
            held.active = False
            stack.close()  # native identity/current-binding checks on normal exit
