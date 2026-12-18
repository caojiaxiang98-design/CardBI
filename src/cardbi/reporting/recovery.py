"""Read exact recovery evidence without resetting stages or authorizing retries."""

from cardbi.contracts.report_input import SafeCode, SnapshotContractError, _digest, _text
from cardbi.contracts.report_ports import PublicationRepository, SnapshotBuildRepository
from cardbi.contracts.report_snapshot import BuildEvidence, PublicationEvidence


def _safe_error(error: Exception, fallback: SafeCode) -> SnapshotContractError:
    """Do not expose infrastructure exception text through the application boundary."""
    code = error.code if isinstance(error, SnapshotContractError) else fallback
    return SnapshotContractError(code)


def recover_build(repository: SnapshotBuildRepository, snapshot_id: str) -> BuildEvidence | None:
    """Return confirmed stages only; a failed attempt is evidence, never a reset."""
    _digest(snapshot_id)
    try:
        evidence = repository.inspect_build(snapshot_id)
    except Exception as error:
        raise _safe_error(error, SafeCode.BUILD_FAILED) from None
    if evidence is None:
        return None
    if not isinstance(evidence, BuildEvidence):
        raise SnapshotContractError(SafeCode.INVALID_CONTRACT)
    evidence.__post_init__()
    if evidence.identity.snapshot_id != snapshot_id:
        raise SnapshotContractError(SafeCode.INPUT_MISMATCH)
    return evidence


def recover_publication(
    repository: PublicationRepository,
    report_id: str,
    snapshot_id: str,
) -> PublicationEvidence:
    """Inspect the exact historical audit before considering the current pointer.

    An absent audit is an unresolved outcome, even with a frozen content digest.
    This function cannot authorize retry: build/input/ledger reconciliation and
    whole-transaction rollback remain the configured repository policy's gate.
    """
    _text(report_id, 64)
    _digest(snapshot_id)
    try:
        evidence = repository.inspect_publication(report_id, snapshot_id)
    except Exception as error:
        raise _safe_error(error, SafeCode.PUBLICATION_FAILED) from None
    if not isinstance(evidence, PublicationEvidence):
        raise SnapshotContractError(SafeCode.INVALID_CONTRACT)
    evidence.__post_init__()
    if evidence.contradictory:
        raise SnapshotContractError(SafeCode.PUBLICATION_CONFLICT)
    audit = evidence.audit_result
    pointer = evidence.current_pointer
    if audit is not None:
        audit.__post_init__()
        if (
            audit.report_id != report_id
            or audit.snapshot_id != snapshot_id
            or pointer.revision < audit.revision
            or pointer.revision == audit.revision
            and pointer.snapshot_id != snapshot_id
        ):
            raise SnapshotContractError(SafeCode.PUBLICATION_CONFLICT)
    elif pointer.snapshot_id == snapshot_id:
        # Pointer equality alone is never proof of a successful atomic publication.
        raise SnapshotContractError(SafeCode.PUBLICATION_CONFLICT)
    return evidence
