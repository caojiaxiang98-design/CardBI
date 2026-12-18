"""Server-only bridge from authenticated recorded artifacts to held candidates.

No source execution, evidence/path lookup convention, SQL or browser input lives
here. Current reuse/retention and durable ledger authorization remain repository
gates; the store authenticates native recorded source evidence.
"""

from contextlib import contextmanager
from collections.abc import Callable
from datetime import datetime, timedelta
import hashlib
from typing import Iterator

from cardbi.connector.smartbi.encoding import CsvConversionLimits, canonicalize_smartbi_csv
from cardbi.connector.smartbi.encoding import _assert_retained_stable
from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMNS
from cardbi.local_validation.contracts import (
    LocalAttempt,
    LocalErrorCode,
    LocalPolicy,
    LocalSourceEvidence,
)
from cardbi.local_validation.ingestion import (
    LocalValidationError,
    _validate_source_state,
    validate_held_local_source,
)
from cardbi.local_validation.local_source_artifacts import (
    LocalSourceArtifactStore,
    LocalSourceError,
    LocalHeldSourceArtifact,
)
from cardbi.local_validation.validation_contracts import LocalValidationCandidate
from cardbi.local_validation.storage import (
    AclReader,
    FreeBytesReader,
    LocalStorageError,
    hold_local_scratch_capacity,
)


class RecordedLocalInputSourceAuthority:
    """Assemble with a server store and an already provisioned private work root.

    The yielded candidate has authority only within this context. All borrowed
    descriptors remain owned by the store; the canonical conversion is held
    across the caller's commit/read/recovery, not merely during validation.
    """

    def __init__(
        self,
        *,
        artifact_store: LocalSourceArtifactStore,
        acl_reader: AclReader | None = None,
        free_bytes: FreeBytesReader | None = None,
    ) -> None:
        self._store = artifact_store
        self._acl, self._free = acl_reader, free_bytes

    @contextmanager
    def hold(self, attempt: LocalAttempt) -> Iterator[LocalValidationCandidate]:
        with self._hold_candidate(attempt, pinned=False) as (candidate, _):
            yield candidate

    @contextmanager
    def hold_pinned(
        self, attempt: LocalAttempt, *, retention_limit: Callable[[datetime], None] | None = None
    ) -> Iterator["PinnedLocalCandidate"]:
        """Server-owned capability, with original/canonical OS pins retained."""
        with self._hold_candidate(attempt, pinned=True, retention_limit=retention_limit) as (
            candidate,
            identity,
        ):
            capability = PinnedLocalCandidate(candidate, identity)
            try:
                yield capability
            finally:
                capability._active = False

    @contextmanager
    def _recorded(
        self,
        attempt: LocalAttempt,
        *,
        pinned: bool,
    ) -> Iterator[tuple[LocalSourceEvidence, LocalHeldSourceArtifact, Callable[[], None]]]:
        if pinned:
            with self._store.hold_pinned_recorded(attempt) as held:
                yield held
        else:
            with self._store.hold_recorded(attempt) as (evidence, held):
                yield evidence, held, held.assert_identity

    @contextmanager
    def _hold_candidate(
        self,
        attempt: LocalAttempt,
        *,
        pinned: bool,
        retention_limit: Callable[[datetime], None] | None = None,
    ) -> Iterator[tuple[LocalValidationCandidate, Callable[[], None]]]:
        consumer_failed = False
        try:
            attempt.__post_init__()
            with self._recorded(attempt, pinned=pinned) as (evidence, held, native_identity):
                held.assert_identity()
                evidence.__post_init__()
                if (
                    evidence.attempt_id != attempt.attempt_id
                    or evidence.reuse_key != attempt.reuse_key
                ):
                    raise LocalValidationError(LocalErrorCode.PLAN_STALE)
                _validate_source_state(evidence)
                expected = evidence.authoritative_count
                if (
                    expected is None
                    or hashlib.sha256(held.response_bytes).hexdigest() != evidence.response_sha256
                ):
                    raise LocalValidationError(LocalErrorCode.SOURCE_INCOMPLETE)
                if retention_limit is not None:
                    # Genuine recorded evidence is now authenticated. Disclose its
                    # RAW deadline before conversion/scratch/fact reconstruction.
                    try:
                        retention_limit(
                            evidence.finished_at_utc
                            + timedelta(days=LocalPolicy().data_retention_days)
                        )
                    except BaseException:
                        consumer_failed = (
                            True  # preserve lease/unknown-commit veto, not source failure
                        )
                        raise
                borrowed = held.reserved_output
                maximum = LocalPolicy().max_source_bytes
                limits = CsvConversionLimits(max_source_bytes=maximum, max_canonical_bytes=maximum)
                with hold_local_scratch_capacity(
                    self._store.settings, acl_reader=self._acl, free_bytes=self._free
                ) as capacity:

                    def before_write(size: int) -> None:
                        try:
                            capacity.before_write(size)
                        except LocalStorageError:
                            # Translate before generic converter/validator ValueError
                            # handlers can misclassify a quota denial as bad data.
                            raise LocalValidationError(LocalErrorCode.LIMIT_EXCEEDED) from None

                    with canonicalize_smartbi_csv(
                        borrowed.path,
                        CARD_ORDER2_COLUMNS,
                        expected,
                        limits=limits,
                        private_candidate_root=capacity.work_root,
                        reserved_output=borrowed,
                        before_write=before_write,
                    ) as canonical:
                        held.assert_identity()
                        guarded = canonical.with_effect_gate(held.assert_identity)
                        candidate = validate_held_local_source(
                            evidence,
                            guarded,
                            private_work_root=capacity.work_root,
                            before_write=before_write,
                        )
                        held.assert_identity()
                        capacity.assert_capacity()
                        try:

                            def identity() -> None:
                                native_identity()
                                # These retained guards were fully hashed/parsed above.
                                # On Windows they remain FILE_SHARE_READ handles: no
                                # writer/replacement can invalidate the authenticated
                                # bytes while this metadata-only capability is live.
                                for guard in (guarded._source_guard, guarded._canonical_guard):
                                    if guard is None or guard.closed or guard.stream.closed:
                                        raise LocalValidationError(LocalErrorCode.SOURCE_INCOMPLETE)
                                    _assert_retained_stable(guard)

                            yield candidate, identity
                        except BaseException:
                            consumer_failed = True
                            raise
                        # Validate both original and canonical authority before
                        # normal caller exit; store exit rechecks its own record.
                        held.assert_identity()
                        guarded.assert_identity()
                        capacity.assert_capacity()
                        held.assert_identity()
        except Exception as error:
            if consumer_failed or isinstance(error, LocalValidationError):
                raise
            code = (
                error.code
                if isinstance(error, LocalSourceError)
                else LocalErrorCode.LIMIT_EXCEEDED
                if isinstance(error, LocalStorageError)
                and str(error) == "LOCAL_STORAGE_LIMIT_EXCEEDED"
                else LocalErrorCode.SOURCE_INCOMPLETE
            )
            raise LocalValidationError(code) from None


class PinnedLocalCandidate:
    """Only the concrete authority issues this nonserializable active capability."""

    def __init__(self, candidate: LocalValidationCandidate, identity: Callable[[], None]) -> None:
        self.candidate, self._identity, self._active = candidate, identity, True

    def assert_identity(self) -> None:
        if not self._active:
            raise LocalValidationError(LocalErrorCode.SOURCE_INCOMPLETE)
        self._identity()
