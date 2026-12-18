"""Immutable lifecycle orchestration over the frozen atomic build port."""

from typing import NoReturn

from cardbi.contracts.report_input import ReportInputManifest, SafeCode, SnapshotContractError
from cardbi.contracts.report_metrics import ReportRequest
from cardbi.contracts.report_ports import SnapshotBuildRepository
from cardbi.contracts.report_snapshot import (
    BuildEvidence,
    BuildIdentity,
    BuildStage,
    BuildState,
    FrozenSnapshot,
    ValidationProof,
    request_sha256,
    snapshot_identity,
)
from cardbi.reporting.recovery import _safe_error, recover_build


def _same_identity(evidence: BuildEvidence, identity: BuildIdentity) -> None:
    if evidence.identity != identity:
        raise SnapshotContractError(SafeCode.INPUT_MISMATCH)


def _confirmed_prefix(before: BuildEvidence, after: BuildEvidence) -> None:
    """An atomic port may advance, but may not erase or rewrite confirmed stages."""
    _same_identity(after, before.identity)
    size = len(before.completed_stages)
    if (
        after.completed_stages[:size] != before.completed_stages
        or after.stage_digests[:size] != before.stage_digests
    ):
        raise SnapshotContractError(SafeCode.DIGEST_MISMATCH)
    allowed = {
        # Other workers may complete multiple atomic transitions between inspections.
        BuildState.PENDING: tuple(BuildState),
        BuildState.BUILDING: (
            BuildState.BUILDING,
            BuildState.VALIDATED,
            BuildState.FROZEN,
            BuildState.FAILED,
        ),
        BuildState.VALIDATED: (BuildState.VALIDATED, BuildState.FROZEN, BuildState.FAILED),
        BuildState.FROZEN: (BuildState.FROZEN,),
        BuildState.FAILED: (BuildState.FAILED,),
    }
    if after.state not in allowed[before.state]:
        raise SnapshotContractError(SafeCode.BUILD_FAILED)


def _proof_matches(
    identity: BuildIdentity,
    proof: ValidationProof,
    evidence: BuildEvidence,
) -> None:
    if not isinstance(proof, ValidationProof):
        raise SnapshotContractError(SafeCode.INVALID_CONTRACT)
    proof.__post_init__()
    if (
        proof.snapshot_id != identity.snapshot_id
        or proof.manifest_sha256 != identity.manifest_sha256
    ):
        raise SnapshotContractError(SafeCode.INPUT_MISMATCH)
    if evidence.completed_stages[:3] != tuple(BuildStage)[:3]:
        raise SnapshotContractError(SafeCode.MISSING_EVIDENCE)
    if evidence.stage_digests[:3] != proof.layer_digests:
        raise SnapshotContractError(SafeCode.DIGEST_MISMATCH)
    if (
        len(evidence.stage_digests) == 4
        and evidence.stage_digests[3] != proof.reconciliation_sha256
    ):
        raise SnapshotContractError(SafeCode.DIGEST_MISMATCH)
    if not proof.passed:
        raise SnapshotContractError(SafeCode.VALIDATION_FAILED)


class SnapshotLifecycleService:
    """Guard proof/identity binding; repositories enforce atomic ownership and writes."""

    def __init__(self, repository: SnapshotBuildRepository) -> None:
        self._repository = repository

    def begin(self, manifest: ReportInputManifest, request: ReportRequest) -> BuildEvidence:
        snapshot_id = snapshot_identity(manifest, request)
        before = recover_build(self._repository, snapshot_id)
        if before is not None:
            self._requested_identity(before.identity, manifest, request, snapshot_id)
            if before.state is BuildState.FAILED:
                raise SnapshotContractError(SafeCode.BUILD_FAILED)
        try:
            evidence = self._repository.begin(manifest, request)
        except Exception as error:
            safe = _safe_error(error, SafeCode.BUILD_FAILED)
            if safe.code == SafeCode.COMMIT_UNKNOWN:
                recovered = recover_build(self._repository, snapshot_id)
                if recovered is not None:
                    self._requested_identity(recovered.identity, manifest, request, snapshot_id)
                    if before is not None:
                        _confirmed_prefix(before, recovered)
            raise safe from None
        if not isinstance(evidence, BuildEvidence):
            raise SnapshotContractError(SafeCode.INVALID_CONTRACT)
        evidence.__post_init__()
        self._requested_identity(evidence.identity, manifest, request, snapshot_id)
        if before is not None:
            _confirmed_prefix(before, evidence)
        if evidence.state is BuildState.FAILED:
            raise SnapshotContractError(SafeCode.BUILD_FAILED)
        return evidence

    @staticmethod
    def _requested_identity(
        identity: BuildIdentity,
        manifest: ReportInputManifest,
        request: ReportRequest,
        snapshot_id: str,
    ) -> None:
        identity.__post_init__()
        if (
            identity.snapshot_id != snapshot_id
            or identity.report_id != request.report_id
            or identity.manifest_sha256 != manifest.manifest_sha256
            or identity.request_sha256 != request_sha256(request)
        ):
            raise SnapshotContractError(SafeCode.INPUT_MISMATCH)

    def _inspect(self, identity: BuildIdentity) -> BuildEvidence:
        if not isinstance(identity, BuildIdentity):
            raise SnapshotContractError(SafeCode.INVALID_CONTRACT)
        identity.__post_init__()
        evidence = recover_build(self._repository, identity.snapshot_id)
        if evidence is None:
            raise SnapshotContractError(SafeCode.MISSING_EVIDENCE)
        _same_identity(evidence, identity)
        if evidence.state is BuildState.FAILED:
            raise SnapshotContractError(SafeCode.BUILD_FAILED)
        return evidence

    def _operation_failed(
        self,
        before: BuildEvidence,
        proof: ValidationProof,
        error: Exception,
    ) -> NoReturn:
        identity = before.identity
        safe = _safe_error(error, SafeCode.BUILD_FAILED)
        evidence = recover_build(self._repository, identity.snapshot_id)
        if evidence is not None:
            _confirmed_prefix(before, evidence)
            if safe.code == SafeCode.COMMIT_UNKNOWN and evidence.state in (
                BuildState.VALIDATED,
                BuildState.FROZEN,
            ):
                _proof_matches(identity, proof, evidence)
        # Unknown outcomes must never be converted into a failed attempt. Neither
        # a frozen result nor a permission/contract rejection permits failure DML.
        if (
            safe.code
            not in (
                SafeCode.COMMIT_UNKNOWN,
                SafeCode.UNAUTHORIZED,
                SafeCode.INVALID_CONTRACT,
                SafeCode.INPUT_MISMATCH,
                SafeCode.DIGEST_MISMATCH,
                SafeCode.PUBLICATION_CONFLICT,
            )
            and evidence is not None
            and evidence.state not in (BuildState.FROZEN, BuildState.FAILED)
        ):
            try:
                self._repository.record_failure(identity, safe.code)
            except Exception as failure:
                failure_error = _safe_error(failure, SafeCode.BUILD_FAILED)
                if failure_error.code == SafeCode.COMMIT_UNKNOWN:
                    recover_build(self._repository, identity.snapshot_id)
                raise failure_error from None
        raise safe from None

    def _checked_proof(self, before: BuildEvidence, proof: ValidationProof) -> None:
        try:
            _proof_matches(before.identity, proof, before)
        except SnapshotContractError as error:
            if error.code == SafeCode.VALIDATION_FAILED:
                self._operation_failed(before, proof, error)
            raise SnapshotContractError(error.code) from None

    def validate(self, identity: BuildIdentity, proof: ValidationProof) -> BuildEvidence:
        before = self._inspect(identity)
        if before.state is BuildState.FROZEN:
            raise SnapshotContractError(SafeCode.BUILD_FAILED)
        self._checked_proof(before, proof)
        if before.state is BuildState.VALIDATED:
            return before
        if (
            before.state is not BuildState.BUILDING
            or before.completed_stages != tuple(BuildStage)[:3]
        ):
            raise SnapshotContractError(SafeCode.MISSING_EVIDENCE)
        try:
            evidence = self._repository.validate(identity, proof)
        except Exception as error:
            self._operation_failed(before, proof, error)
        if not isinstance(evidence, BuildEvidence):
            raise SnapshotContractError(SafeCode.INVALID_CONTRACT)
        evidence.__post_init__()
        _confirmed_prefix(before, evidence)
        _proof_matches(identity, proof, evidence)
        if evidence.state is not BuildState.VALIDATED:
            raise SnapshotContractError(SafeCode.VALIDATION_FAILED)
        return evidence

    def freeze(self, identity: BuildIdentity, proof: ValidationProof) -> FrozenSnapshot:
        before = self._inspect(identity)
        self._checked_proof(before, proof)
        if before.state not in (BuildState.VALIDATED, BuildState.FROZEN):
            raise SnapshotContractError(SafeCode.MISSING_EVIDENCE)
        try:
            frozen = self._repository.freeze(identity, proof)
        except Exception as error:
            self._operation_failed(before, proof, error)
        if not isinstance(frozen, FrozenSnapshot):
            raise SnapshotContractError(SafeCode.INVALID_CONTRACT)
        frozen.__post_init__()
        if frozen.identity != identity:
            raise SnapshotContractError(SafeCode.INPUT_MISMATCH)
        if frozen.content_sha256 != proof.layer_digests[2]:
            raise SnapshotContractError(SafeCode.DIGEST_MISMATCH)
        confirmed = self._inspect(identity)
        _confirmed_prefix(before, confirmed)
        _proof_matches(identity, proof, confirmed)
        if confirmed.state is not BuildState.FROZEN:
            raise SnapshotContractError(SafeCode.MISSING_EVIDENCE)
        return frozen
