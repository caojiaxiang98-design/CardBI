"""Lifecycle boundary specifications; RED/GREEN execution is deferred."""

from dataclasses import replace
from hashlib import sha256

import pytest

from cardbi.contracts.report_facts import DwdResult
from cardbi.contracts.report_input import (
    ReportInputManifest,
    SnapshotContractError,
    _canonical,
    _wire,
)
from cardbi.contracts.report_metrics import DwsResult, ReportRequest
from cardbi.contracts.report_models import ChapterView, CoverageResult, ReportViewModel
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
from cardbi.reporting.recovery import recover_build
from cardbi.reporting.snapshot_service import SnapshotLifecycleService
from tests.helpers.report_snapshots import digest, manifest, request


def candidate() -> FrozenSnapshot:
    fixed, req = manifest(), request()
    identity = BuildIdentity(
        snapshot_identity(fixed, req), req.report_id, fixed.manifest_sha256, request_sha256(req), 1
    )
    model = ReportViewModel(
        identity.snapshot_id,
        identity.manifest_sha256,
        fixed.cutoff_utc,
        req,
        CoverageResult((), False, False, False, ("MISSING_EVIDENCE",)),
        tuple(d for d in fixed.dependencies if d.kind.startswith("metric:")),
        fixed.dependencies,
        tuple(ChapterView(i, f"Synthetic chapter {i}", ()) for i in range(1, 9)),
        (),
    )
    content = sha256(_canonical({"domain": "cardbi.report-content.v1", "model": _wire(model)}))
    return FrozenSnapshot(identity, content.hexdigest(), model)


def proof_for(snapshot: FrozenSnapshot) -> ValidationProof:
    return ValidationProof(
        snapshot.identity.snapshot_id,
        snapshot.identity.manifest_sha256,
        (digest("dwd"), digest("dws"), snapshot.content_sha256),
        digest("reconciliation"),
        True,
    )


class BuildRepositoryDouble:
    """Supplied atomic evidence; tests exercise service guards, not SQL semantics."""

    def __init__(self, state: BuildState = BuildState.BUILDING, stages: int = 3) -> None:
        self.snapshot = candidate()
        self.proof = proof_for(self.snapshot)
        self.evidence: BuildEvidence | None = BuildEvidence(
            self.snapshot.identity,
            state,
            tuple(BuildStage)[:stages],
            (self.proof.layer_digests + (self.proof.reconciliation_sha256,))[:stages],
            "BUILD_FAILED" if state is BuildState.FAILED else None,
        )
        self.calls: list[str] = []
        self.error: Exception | None = None
        self.committed_unknown = False
        self.returned: BuildEvidence | None = None
        self.frozen_return: FrozenSnapshot | None = None

    def begin(self, fixed: ReportInputManifest, req: ReportRequest) -> BuildEvidence:
        self.calls.append("begin")
        assert fixed == manifest() and req == request()
        assert self.evidence is not None
        return self.evidence

    def inspect_build(self, snapshot_id: str) -> BuildEvidence | None:
        self.calls.append("inspect")
        assert snapshot_id == self.snapshot.identity.snapshot_id
        return self.evidence

    def validate(self, identity: BuildIdentity, proof: ValidationProof) -> BuildEvidence:
        self.calls.append("validate")
        assert identity == self.snapshot.identity and proof == self.proof
        if self.committed_unknown:
            self.evidence = BuildEvidence(
                identity,
                BuildState.VALIDATED,
                tuple(BuildStage),
                proof.layer_digests + (proof.reconciliation_sha256,),
                None,
            )
        if self.error is not None:
            raise self.error
        self.evidence = self.returned or BuildEvidence(
            identity,
            BuildState.VALIDATED,
            tuple(BuildStage),
            proof.layer_digests + (proof.reconciliation_sha256,),
            None,
        )
        return self.evidence

    def freeze(self, identity: BuildIdentity, proof: ValidationProof) -> FrozenSnapshot:
        self.calls.append("freeze")
        assert identity == self.snapshot.identity and proof == self.proof
        if self.committed_unknown:
            assert self.evidence is not None
            self.evidence = replace(self.evidence, state=BuildState.FROZEN)
        if self.error is not None:
            raise self.error
        assert self.evidence is not None
        self.evidence = replace(self.evidence, state=BuildState.FROZEN)
        return self.frozen_return or self.snapshot

    def record_failure(self, identity: BuildIdentity, safe_code: str) -> None:
        self.calls.append("fail:" + safe_code)
        assert self.evidence is not None and identity == self.evidence.identity
        self.evidence = replace(self.evidence, state=BuildState.FAILED, safe_failure_code=safe_code)

    def store_dwd(self, identity: BuildIdentity, result: DwdResult) -> None:
        raise AssertionError("Lifecycle services must not write DWD")

    def store_dws(self, identity: BuildIdentity, result: DwsResult) -> None:
        raise AssertionError("Lifecycle services must not write DWS")

    def store_ads(self, identity: BuildIdentity, model: ReportViewModel) -> None:
        raise AssertionError("Lifecycle services must not write ADS")


def test_begin_reuses_exact_confirmed_stages_without_reset() -> None:
    repo = BuildRepositoryDouble()
    before = repo.evidence
    assert SnapshotLifecycleService(repo).begin(manifest(), request()) == before
    assert repo.evidence == before and repo.calls == ["inspect", "begin"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("snapshot_id", digest("other")),
        ("manifest_sha256", digest("other")),
        ("request_sha256", digest("other")),
        ("report_id", "synthetic-other"),
        ("build_sequence", 2),
    ],
)
def test_begin_rejects_changed_confirmed_identity(field: str, value: str | int) -> None:
    repo = BuildRepositoryDouble()
    before = repo.evidence
    assert before is not None
    changed = replace(before.identity, **{field: value})
    original_begin = repo.begin

    def begin(fixed: ReportInputManifest, req: ReportRequest) -> BuildEvidence:
        original_begin(fixed, req)
        return replace(before, identity=changed)

    repo.begin = begin  # type: ignore[method-assign]
    with pytest.raises(SnapshotContractError):
        SnapshotLifecycleService(repo).begin(manifest(), request())
    assert repo.evidence == before


def test_begin_rejects_contradictory_completed_digest_without_overwrite() -> None:
    repo = BuildRepositoryDouble()
    before = repo.evidence
    assert before is not None
    repo.begin = (
        lambda fixed, req: replace(  # type: ignore[method-assign]
            before, stage_digests=(digest("changed"),) + before.stage_digests[1:]
        )
    )
    with pytest.raises(SnapshotContractError, match="DIGEST_MISMATCH"):
        SnapshotLifecycleService(repo).begin(manifest(), request())
    assert repo.evidence == before


@pytest.mark.parametrize("stages", [0, 1, 2, 3, 4])
def test_failure_at_each_build_cut_is_terminal(stages: int) -> None:
    repo = BuildRepositoryDouble(BuildState.FAILED, stages)
    before = repo.evidence
    with pytest.raises(SnapshotContractError, match="BUILD_FAILED"):
        SnapshotLifecycleService(repo).begin(manifest(), request())
    assert repo.evidence == before and "begin" not in repo.calls


def test_validate_and_freeze_bind_every_confirmed_digest() -> None:
    repo = BuildRepositoryDouble()
    service = SnapshotLifecycleService(repo)
    validated = service.validate(repo.snapshot.identity, repo.proof)
    assert validated.state is BuildState.VALIDATED
    assert validated.stage_digests == repo.proof.layer_digests + (repo.proof.reconciliation_sha256,)
    frozen = service.freeze(repo.snapshot.identity, repo.proof)
    assert frozen == repo.snapshot and repo.evidence is not None
    assert repo.evidence.state is BuildState.FROZEN


@pytest.mark.parametrize("operation", ["validate", "freeze"])
@pytest.mark.parametrize(
    "change",
    [
        {"snapshot_id": digest("wrong")},
        {"manifest_sha256": digest("wrong")},
        {"layer_digests": (digest("wrong"), digest("dws"), digest("wrong-ads"))},
    ],
)
def test_bad_proof_never_reaches_mutation(operation: str, change: dict[str, object]) -> None:
    repo = (
        BuildRepositoryDouble(BuildState.VALIDATED, 4)
        if operation == "freeze"
        else BuildRepositoryDouble()
    )
    before = repo.evidence
    with pytest.raises(SnapshotContractError):
        getattr(SnapshotLifecycleService(repo), operation)(
            repo.snapshot.identity, replace(repo.proof, **change)
        )
    assert repo.evidence == before and operation not in repo.calls


@pytest.mark.parametrize("operation", ["validate", "freeze"])
def test_failed_bound_proof_is_terminal_before_freeze(operation: str) -> None:
    state, stages = (BuildState.VALIDATED, 4) if operation == "freeze" else (BuildState.BUILDING, 3)
    repo = BuildRepositoryDouble(state, stages)
    with pytest.raises(SnapshotContractError, match="VALIDATION_FAILED"):
        getattr(SnapshotLifecycleService(repo), operation)(
            repo.snapshot.identity, replace(repo.proof, passed=False)
        )
    assert repo.evidence is not None and repo.evidence.state is BuildState.FAILED
    assert repo.evidence.safe_failure_code == "VALIDATION_FAILED"
    assert operation not in repo.calls


@pytest.mark.parametrize("stages", [0, 1, 2])
def test_validation_requires_all_three_layers(stages: int) -> None:
    repo = BuildRepositoryDouble(BuildState.BUILDING, stages)
    with pytest.raises(SnapshotContractError, match="MISSING_EVIDENCE"):
        SnapshotLifecycleService(repo).validate(repo.snapshot.identity, repo.proof)
    assert "validate" not in repo.calls


def test_freeze_requires_confirmed_validation_receipt() -> None:
    repo = BuildRepositoryDouble()
    with pytest.raises(SnapshotContractError, match="MISSING_EVIDENCE"):
        SnapshotLifecycleService(repo).freeze(repo.snapshot.identity, repo.proof)
    assert "freeze" not in repo.calls


def test_frozen_content_cannot_be_revalidated_or_changed() -> None:
    repo = BuildRepositoryDouble(BuildState.FROZEN, 4)
    before = repo.evidence
    service = SnapshotLifecycleService(repo)
    with pytest.raises(SnapshotContractError, match="BUILD_FAILED"):
        service.validate(repo.snapshot.identity, repo.proof)
    with pytest.raises(SnapshotContractError, match="DIGEST_MISMATCH"):
        service.freeze(
            repo.snapshot.identity,
            replace(repo.proof, reconciliation_sha256=digest("changed")),
        )
    assert repo.evidence == before and "validate" not in repo.calls and "freeze" not in repo.calls


def test_exact_validation_replay_does_not_write_again() -> None:
    repo = BuildRepositoryDouble(BuildState.VALIDATED, 4)
    assert (
        SnapshotLifecycleService(repo).validate(repo.snapshot.identity, repo.proof) == repo.evidence
    )
    assert repo.calls == ["inspect"]


def test_exact_freeze_replay_preserves_frozen_identity() -> None:
    repo = BuildRepositoryDouble(BuildState.FROZEN, 4)
    assert (
        SnapshotLifecycleService(repo).freeze(repo.snapshot.identity, repo.proof) == repo.snapshot
    )
    assert repo.evidence is not None and repo.evidence.state is BuildState.FROZEN


@pytest.mark.parametrize("operation", ["validate", "freeze"])
def test_known_failure_is_recorded_safely(operation: str) -> None:
    repo = (
        BuildRepositoryDouble(BuildState.VALIDATED, 4)
        if operation == "freeze"
        else BuildRepositoryDouble()
    )
    repo.error = RuntimeError("synthetic-sensitive-error")
    with pytest.raises(SnapshotContractError) as caught:
        getattr(SnapshotLifecycleService(repo), operation)(repo.snapshot.identity, repo.proof)
    assert "synthetic-sensitive-error" not in str(caught.value)
    assert repo.evidence is not None and repo.evidence.state is BuildState.FAILED
    assert repo.evidence.safe_failure_code == "BUILD_FAILED"


@pytest.mark.parametrize("operation", ["validate", "freeze"])
def test_unknown_commit_inspects_without_retry_or_failure_write(operation: str) -> None:
    repo = (
        BuildRepositoryDouble(BuildState.VALIDATED, 4)
        if operation == "freeze"
        else BuildRepositoryDouble()
    )
    repo.error = SnapshotContractError("COMMIT_UNKNOWN")
    repo.committed_unknown = True
    with pytest.raises(SnapshotContractError, match="COMMIT_UNKNOWN"):
        getattr(SnapshotLifecycleService(repo), operation)(repo.snapshot.identity, repo.proof)
    assert repo.calls == ["inspect", operation, "inspect"]
    assert repo.evidence is not None and repo.evidence.state is not BuildState.FAILED


def test_unknown_validation_commit_rejects_contradictory_receipt() -> None:
    repo = BuildRepositoryDouble()
    before = repo.evidence
    assert before is not None

    def validate(identity: BuildIdentity, proof: ValidationProof) -> BuildEvidence:
        repo.evidence = replace(
            before,
            stage_digests=(digest("changed"),) + before.stage_digests[1:],
        )
        raise SnapshotContractError("COMMIT_UNKNOWN")

    repo.validate = validate  # type: ignore[method-assign]
    with pytest.raises(SnapshotContractError, match="DIGEST_MISMATCH"):
        SnapshotLifecycleService(repo).validate(repo.snapshot.identity, repo.proof)
    assert not any(call.startswith("fail:") for call in repo.calls)


def test_unknown_validation_commit_rejects_different_reconciliation_receipt() -> None:
    repo = BuildRepositoryDouble()

    def validate(identity: BuildIdentity, proof: ValidationProof) -> BuildEvidence:
        repo.evidence = BuildEvidence(
            identity,
            BuildState.VALIDATED,
            tuple(BuildStage),
            proof.layer_digests + (digest("wrong-reconciliation"),),
            None,
        )
        raise SnapshotContractError("COMMIT_UNKNOWN")

    repo.validate = validate  # type: ignore[method-assign]
    with pytest.raises(SnapshotContractError, match="DIGEST_MISMATCH"):
        SnapshotLifecycleService(repo).validate(repo.snapshot.identity, repo.proof)
    assert not any(call.startswith("fail:") for call in repo.calls)


def test_freeze_cannot_expose_content_without_confirmed_frozen_state() -> None:
    repo = BuildRepositoryDouble(BuildState.VALIDATED, 4)
    repo.freeze = lambda identity, proof: repo.snapshot  # type: ignore[method-assign]
    with pytest.raises(SnapshotContractError, match="MISSING_EVIDENCE"):
        SnapshotLifecycleService(repo).freeze(repo.snapshot.identity, repo.proof)


def test_fresh_begin_returns_pending_and_does_not_build_layers() -> None:
    repo = BuildRepositoryDouble(BuildState.PENDING, 0)
    inspect = repo.inspect_build
    repo.inspect_build = lambda snapshot_id: None  # type: ignore[method-assign]
    evidence = SnapshotLifecycleService(repo).begin(manifest(), request())
    assert evidence.state is BuildState.PENDING and evidence.completed_stages == ()
    repo.inspect_build = inspect  # type: ignore[method-assign]


def test_begin_recovers_pending_to_building_without_reset() -> None:
    repo = BuildRepositoryDouble(BuildState.PENDING, 0)
    assert repo.evidence is not None
    advanced = replace(repo.evidence, state=BuildState.BUILDING)
    repo.begin = lambda fixed, req: advanced  # type: ignore[method-assign]
    assert SnapshotLifecycleService(repo).begin(manifest(), request()) == advanced


def test_begin_reuses_confirmed_progress_by_another_worker() -> None:
    repo = BuildRepositoryDouble(BuildState.PENDING, 0)
    advanced = BuildEvidence(
        repo.snapshot.identity,
        BuildState.FROZEN,
        tuple(BuildStage),
        repo.proof.layer_digests + (repo.proof.reconciliation_sha256,),
        None,
    )
    repo.begin = lambda fixed, req: advanced  # type: ignore[method-assign]
    assert SnapshotLifecycleService(repo).begin(manifest(), request()) == advanced


def test_unknown_begin_reconciles_exact_confirmed_stage_prefix() -> None:
    repo = BuildRepositoryDouble()
    before = repo.evidence
    assert before is not None

    def begin(fixed: ReportInputManifest, req: ReportRequest) -> BuildEvidence:
        repo.evidence = replace(
            before,
            stage_digests=(digest("changed"),) + before.stage_digests[1:],
        )
        raise SnapshotContractError("COMMIT_UNKNOWN")

    repo.begin = begin  # type: ignore[method-assign]
    with pytest.raises(SnapshotContractError, match="DIGEST_MISMATCH"):
        SnapshotLifecycleService(repo).begin(manifest(), request())
    assert not any(call.startswith("fail:") for call in repo.calls)


def test_validate_refuses_repository_digest_contradiction() -> None:
    repo = BuildRepositoryDouble()
    repo.returned = BuildEvidence(
        repo.snapshot.identity,
        BuildState.VALIDATED,
        tuple(BuildStage),
        (digest("wrong"),) + repo.proof.layer_digests[1:] + (repo.proof.reconciliation_sha256,),
        None,
    )
    with pytest.raises(SnapshotContractError, match="DIGEST_MISMATCH"):
        SnapshotLifecycleService(repo).validate(repo.snapshot.identity, repo.proof)
    assert not any(call.startswith("fail:") for call in repo.calls)


def test_freeze_refuses_a_different_valid_content_model() -> None:
    repo = BuildRepositoryDouble(BuildState.VALIDATED, 4)
    model = replace(
        repo.snapshot.model,
        chapters=tuple(
            replace(chapter, title="Synthetic changed title")
            for chapter in repo.snapshot.model.chapters
        ),
    )
    content = sha256(
        _canonical({"domain": "cardbi.report-content.v1", "model": _wire(model)}),
    ).hexdigest()
    repo.frozen_return = FrozenSnapshot(repo.snapshot.identity, content, model)
    with pytest.raises(SnapshotContractError, match="DIGEST_MISMATCH"):
        SnapshotLifecycleService(repo).freeze(repo.snapshot.identity, repo.proof)
    assert not any(call.startswith("fail:") for call in repo.calls)


def test_build_recovery_returns_only_exact_confirmed_evidence() -> None:
    repo = BuildRepositoryDouble()
    assert recover_build(repo, repo.snapshot.identity.snapshot_id) == repo.evidence
    assert repo.calls == ["inspect"]
    repo.evidence = None
    assert recover_build(repo, repo.snapshot.identity.snapshot_id) is None


def test_build_recovery_refuses_other_snapshot_identity() -> None:
    repo = BuildRepositoryDouble()
    assert repo.evidence is not None
    repo.evidence = replace(
        repo.evidence,
        identity=replace(repo.snapshot.identity, snapshot_id=digest("wrong")),
    )
    with pytest.raises(SnapshotContractError, match="INPUT_MISMATCH"):
        recover_build(repo, repo.snapshot.identity.snapshot_id)
