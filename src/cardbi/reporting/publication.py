"""Exact-audit replay and guarded CAS publication over the frozen atomic port."""

from cardbi.contracts.report_input import SafeCode, SnapshotContractError
from cardbi.contracts.report_ports import PublicationRepository
from cardbi.contracts.report_snapshot import (
    FrozenSnapshot,
    PublicationEvidence,
    PublicationExpectation,
    PublicationResult,
    PublishedReport,
)
from cardbi.reporting.recovery import _safe_error, recover_publication


def _bound_content(evidence: PublicationEvidence, snapshot: FrozenSnapshot) -> None:
    if evidence.frozen_content_sha256 is None:
        raise SnapshotContractError(SafeCode.MISSING_EVIDENCE)
    if evidence.frozen_content_sha256 != snapshot.content_sha256:
        raise SnapshotContractError(SafeCode.DIGEST_MISMATCH)


class PublicationService:
    """Guard publication; locking, qualification and audit insertion belong to the port."""

    def __init__(self, repository: PublicationRepository) -> None:
        self._repository = repository

    def publish(
        self,
        snapshot: FrozenSnapshot,
        expected: PublicationExpectation,
    ) -> PublicationResult:
        if not isinstance(snapshot, FrozenSnapshot) or not isinstance(
            expected, PublicationExpectation
        ):
            raise SnapshotContractError(SafeCode.INVALID_CONTRACT)
        snapshot.__post_init__()
        expected.__post_init__()
        identity = snapshot.identity
        evidence = recover_publication(self._repository, identity.report_id, identity.snapshot_id)
        _bound_content(evidence, snapshot)
        if evidence.audit_result is not None:
            return evidence.audit_result
        if evidence.current_pointer != expected:
            raise SnapshotContractError(SafeCode.PUBLICATION_CONFLICT)
        try:
            previous = self._repository.resolve(identity.report_id)
        except Exception as error:
            raise _safe_error(error, SafeCode.PUBLICATION_FAILED) from None
        if not isinstance(previous, PublishedReport):
            raise SnapshotContractError(SafeCode.INVALID_CONTRACT)
        previous.__post_init__()
        if previous.snapshot is None:
            if expected.snapshot_id is not None:
                raise SnapshotContractError(SafeCode.MISSING_EVIDENCE)
        else:
            previous.snapshot.__post_init__()
            prior = previous.snapshot.identity
            if (
                prior.report_id != identity.report_id
                or prior.snapshot_id != expected.snapshot_id
                or prior.build_sequence >= identity.build_sequence
            ):
                raise SnapshotContractError(SafeCode.PUBLICATION_CONFLICT)
        if expected.revision == 2**64 - 1:
            raise SnapshotContractError(SafeCode.INVALID_COUNT)
        try:
            result = self._repository.publish(snapshot, expected)
        except Exception as error:
            safe = _safe_error(error, SafeCode.PUBLICATION_FAILED)
            if safe.code == SafeCode.COMMIT_UNKNOWN:
                recovered = recover_publication(
                    self._repository,
                    identity.report_id,
                    identity.snapshot_id,
                )
                if recovered.frozen_content_sha256 is not None:
                    _bound_content(recovered, snapshot)
                if recovered.audit_result is not None:
                    return recovered.audit_result
                # No audit means no confirmed result. Do not rebase or infer a
                # retry from a frozen header or a currently matching pointer.
            raise safe from None
        if not isinstance(result, PublicationResult):
            raise SnapshotContractError(SafeCode.INVALID_CONTRACT)
        result.__post_init__()
        if (
            result.report_id != identity.report_id
            or result.snapshot_id != identity.snapshot_id
            or result.revision != expected.revision + 1
        ):
            raise SnapshotContractError(SafeCode.PUBLICATION_CONFLICT)
        return result
