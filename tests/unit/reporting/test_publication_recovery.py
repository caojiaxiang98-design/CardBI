"""Publication guards and unknown-outcome specifications; execution deferred."""

from dataclasses import replace
from hashlib import sha256

import pytest

from cardbi.contracts.report_input import (
    CapabilityState,
    SnapshotContractError,
    _canonical,
    _wire,
)
from cardbi.contracts.report_snapshot import (
    BuildStage,
    BuildState,
    FrozenSnapshot,
    PublicationEvidence,
    PublicationExpectation,
    PublicationResult,
    PublishedReport,
    request_sha256,
    snapshot_identity,
)
from cardbi.reporting.publication import PublicationService
from cardbi.reporting.recovery import recover_publication
from cardbi.reporting.snapshot_service import SnapshotLifecycleService
from tests.helpers.report_snapshots import digest, manifest, request
from tests.unit.reporting.test_snapshot_lifecycle import BuildRepositoryDouble, candidate


def previous_candidate(sequence: int = 1) -> FrozenSnapshot:
    original = candidate()
    req = replace(request(), filters=replace(request().filters, currencies=("PHP",)))
    identity = replace(
        original.identity,
        snapshot_id=snapshot_identity(manifest(), req),
        request_sha256=request_sha256(req),
        build_sequence=sequence,
    )
    model = replace(original.model, snapshot_id=identity.snapshot_id, request=req)
    content = sha256(_canonical({"domain": "cardbi.report-content.v1", "model": _wire(model)}))
    return FrozenSnapshot(identity, content.hexdigest(), model)


class PublicationRepositoryDouble:
    """Atomic publication port responses, with an inspectable prior published model."""

    def __init__(self) -> None:
        self.snapshot = candidate()
        self.evidence = PublicationEvidence(
            None, PublicationExpectation(None, 0), self.snapshot.content_sha256, False
        )
        self.published = PublishedReport(None, CapabilityState.UNAVAILABLE, ("NOT_PUBLISHED",))
        self.calls: list[str] = []
        self.error: Exception | None = None
        self.after_error: PublicationEvidence | None = None
        self.result: PublicationResult | None = None
        self.audit_history: tuple[PublicationResult, ...] = ()

    def inspect_publication(self, report_id: str, snapshot_id: str) -> PublicationEvidence:
        self.calls.append("inspect")
        assert report_id == self.snapshot.identity.report_id
        assert snapshot_id == self.snapshot.identity.snapshot_id
        return self.evidence

    def resolve(self, report_id: str, snapshot_id: str | None = None) -> PublishedReport:
        self.calls.append("resolve")
        assert report_id == self.snapshot.identity.report_id and snapshot_id is None
        return self.published

    def publish(
        self,
        snapshot: FrozenSnapshot,
        expected: PublicationExpectation,
    ) -> PublicationResult:
        self.calls.append("publish")
        assert snapshot == self.snapshot
        if self.error is not None:
            if self.after_error is not None:
                self.evidence = self.after_error
            raise self.error
        assert expected == self.evidence.current_pointer
        result = self.result or PublicationResult(
            snapshot.identity.report_id,
            snapshot.identity.snapshot_id,
            expected.revision + 1,
            digest("audit"),
        )
        self.audit_history += (result,)
        self.evidence = PublicationEvidence(
            result,
            PublicationExpectation(result.snapshot_id, result.revision),
            snapshot.content_sha256,
            False,
        )
        self.published = PublishedReport(snapshot, CapabilityState.DEGRADED, ("MISSING_EVIDENCE",))
        return result


def test_publication_advances_once_and_exact_replay_has_one_audit() -> None:
    repo = PublicationRepositoryDouble()
    service = PublicationService(repo)
    result = service.publish(repo.snapshot, PublicationExpectation(None, 0))
    assert result.revision == 1
    assert service.publish(repo.snapshot, PublicationExpectation(None, 0)) == result
    assert repo.audit_history == (result,) and repo.calls.count("publish") == 1
    assert repo.published.snapshot == repo.snapshot


def test_unknown_commit_checks_exact_audit_even_after_newer_publication() -> None:
    repo = PublicationRepositoryDouble()
    result = PublicationResult(
        repo.snapshot.identity.report_id,
        repo.snapshot.identity.snapshot_id,
        1,
        digest("audit"),
    )
    repo.error = SnapshotContractError("COMMIT_UNKNOWN")
    repo.after_error = PublicationEvidence(
        result, PublicationExpectation(digest("newer"), 2), repo.snapshot.content_sha256, False
    )
    assert (
        PublicationService(repo).publish(repo.snapshot, PublicationExpectation(None, 0)) == result
    )
    assert repo.calls == ["inspect", "resolve", "publish", "inspect"]
    assert repo.evidence.current_pointer == PublicationExpectation(digest("newer"), 2)


def test_historical_audit_proves_publication_without_resolving_new_pointer() -> None:
    repo = PublicationRepositoryDouble()
    audit = PublicationResult(
        repo.snapshot.identity.report_id,
        repo.snapshot.identity.snapshot_id,
        1,
        digest("audit"),
    )
    repo.evidence = PublicationEvidence(
        audit, PublicationExpectation(digest("newer"), 2), repo.snapshot.content_sha256, False
    )
    assert PublicationService(repo).publish(repo.snapshot, PublicationExpectation(None, 0)) == audit
    assert repo.calls == ["inspect"]


@pytest.mark.parametrize("advanced", [False, True])
def test_unknown_commit_without_audit_never_retries(advanced: bool) -> None:
    repo = PublicationRepositoryDouble()
    repo.error = SnapshotContractError("COMMIT_UNKNOWN")
    pointer = (
        PublicationExpectation(digest("newer"), 1) if advanced else PublicationExpectation(None, 0)
    )
    repo.after_error = PublicationEvidence(None, pointer, repo.snapshot.content_sha256, False)
    with pytest.raises(SnapshotContractError, match="COMMIT_UNKNOWN"):
        PublicationService(repo).publish(repo.snapshot, PublicationExpectation(None, 0))
    assert repo.calls == ["inspect", "resolve", "publish", "inspect"]
    assert repo.audit_history == ()


def test_stale_expectation_does_not_retry_with_new_pointer() -> None:
    repo = PublicationRepositoryDouble()
    repo.evidence = replace(
        repo.evidence,
        current_pointer=PublicationExpectation(digest("newer"), 2),
    )
    with pytest.raises(SnapshotContractError, match="PUBLICATION_CONFLICT"):
        PublicationService(repo).publish(repo.snapshot, PublicationExpectation(None, 0))
    assert repo.calls == ["inspect"] and repo.audit_history == ()


def test_racing_cas_loser_never_rebases_or_retries() -> None:
    repo = PublicationRepositoryDouble()
    repo.error = SnapshotContractError("PUBLICATION_CONFLICT")
    with pytest.raises(SnapshotContractError, match="PUBLICATION_CONFLICT"):
        PublicationService(repo).publish(repo.snapshot, PublicationExpectation(None, 0))
    assert repo.calls == ["inspect", "resolve", "publish"]


@pytest.mark.parametrize("sequence", [1, 2])
def test_older_or_equal_build_cannot_replace_newer(sequence: int) -> None:
    repo = PublicationRepositoryDouble()
    previous = previous_candidate(2)
    repo.snapshot = replace(
        repo.snapshot,
        identity=replace(repo.snapshot.identity, build_sequence=sequence),
    )
    repo.published = PublishedReport(previous, CapabilityState.DEGRADED, ("MISSING_EVIDENCE",))
    expected = PublicationExpectation(previous.identity.snapshot_id, 1)
    repo.evidence = replace(repo.evidence, current_pointer=expected)
    with pytest.raises(SnapshotContractError, match="PUBLICATION_CONFLICT"):
        PublicationService(repo).publish(repo.snapshot, expected)
    assert repo.published.snapshot == previous and "publish" not in repo.calls


@pytest.mark.parametrize("code", ["PUBLICATION_FAILED", "UNAUTHORIZED", "INVALID_CONTRACT"])
def test_first_failure_resolves_unavailable_and_does_not_retry(code: str) -> None:
    repo = PublicationRepositoryDouble()
    repo.error = SnapshotContractError(code)
    with pytest.raises(SnapshotContractError, match=code):
        PublicationService(repo).publish(repo.snapshot, PublicationExpectation(None, 0))
    assert repo.published.snapshot is None and repo.published.state is CapabilityState.UNAVAILABLE
    assert repo.audit_history == () and repo.calls.count("publish") == 1


def test_pointer_switch_failure_preserves_previous_publication() -> None:
    repo = PublicationRepositoryDouble()
    previous = previous_candidate()
    repo.snapshot = replace(
        repo.snapshot,
        identity=replace(repo.snapshot.identity, build_sequence=2),
    )
    repo.error = SnapshotContractError("PUBLICATION_FAILED")
    repo.published = PublishedReport(previous, CapabilityState.DEGRADED, ("MISSING_EVIDENCE",))
    repo.evidence = replace(
        repo.evidence,
        current_pointer=PublicationExpectation(previous.identity.snapshot_id, 1),
    )
    before = repo.published
    with pytest.raises(SnapshotContractError):
        PublicationService(repo).publish(repo.snapshot, repo.evidence.current_pointer)
    assert repo.published == before and repo.audit_history == ()
    assert repo.calls.count("publish") == 1


@pytest.mark.parametrize("cut", ["dwd", "dws", "ads", "validation", "freeze", "pointer"])
@pytest.mark.parametrize("has_previous", [False, True])
def test_failure_at_each_stage_preserves_previous_publication(
    cut: str,
    has_previous: bool,
) -> None:
    # Task 9 owns stage execution. Here its confirmed/failure evidence is supplied
    # at each cut; actual services must prevent that failure from reaching publish.
    failed_stages = {"dwd": 0, "dws": 1, "ads": 2}
    state = BuildState.FAILED if cut in failed_stages else BuildState.BUILDING
    builds = BuildRepositoryDouble(state, failed_stages.get(cut, 3))
    publications = PublicationRepositoryDouble()
    builds.snapshot = replace(
        builds.snapshot,
        identity=replace(builds.snapshot.identity, build_sequence=2),
    )
    assert builds.evidence is not None
    builds.evidence = replace(builds.evidence, identity=builds.snapshot.identity)
    publications.snapshot = builds.snapshot
    if has_previous:
        previous = previous_candidate()
        publications.published = PublishedReport(
            previous,
            CapabilityState.DEGRADED,
            ("MISSING_EVIDENCE",),
        )
        publications.evidence = replace(
            publications.evidence,
            current_pointer=PublicationExpectation(previous.identity.snapshot_id, 1),
        )
    if cut in ("validation", "freeze"):
        builds.error = SnapshotContractError("BUILD_FAILED")
    if cut == "freeze":
        builds.evidence = replace(
            builds.evidence,
            state=BuildState.VALIDATED,
            completed_stages=tuple(BuildStage),
            stage_digests=builds.proof.layer_digests + (builds.proof.reconciliation_sha256,),
        )
    if cut == "pointer":
        publications.error = SnapshotContractError("PUBLICATION_FAILED")
    before = publications.published
    expected = publications.evidence.current_pointer
    code = "PUBLICATION_FAILED" if cut == "pointer" else "BUILD_FAILED"
    lifecycle = SnapshotLifecycleService(builds)
    with pytest.raises(SnapshotContractError, match=code):
        lifecycle.begin(manifest(), request())
        lifecycle.validate(builds.snapshot.identity, builds.proof)
        frozen = lifecycle.freeze(builds.snapshot.identity, builds.proof)
        PublicationService(publications).publish(frozen, expected)
    assert publications.published == before and publications.audit_history == ()
    assert publications.evidence.current_pointer == expected
    if not has_previous:
        assert publications.resolve(request().report_id).state is CapabilityState.UNAVAILABLE


@pytest.mark.parametrize(
    "change",
    [
        {"contradictory": True},
        {"frozen_content_sha256": digest("wrong")},
        {"frozen_content_sha256": None},
    ],
)
def test_missing_or_contradictory_frozen_content_stops_publish(change: dict[str, object]) -> None:
    repo = PublicationRepositoryDouble()
    repo.evidence = replace(repo.evidence, **change)
    with pytest.raises(SnapshotContractError):
        PublicationService(repo).publish(repo.snapshot, PublicationExpectation(None, 0))
    assert repo.calls == ["inspect"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("report_id", "synthetic-other"),
        ("snapshot_id", digest("wrong")),
        ("revision", 2),
    ],
)
def test_publish_rejects_mismatched_success_result(field: str, value: str | int) -> None:
    repo = PublicationRepositoryDouble()
    repo.result = replace(
        PublicationResult(
            repo.snapshot.identity.report_id,
            repo.snapshot.identity.snapshot_id,
            1,
            digest("audit"),
        ),
        **{field: value},
    )
    with pytest.raises(SnapshotContractError):
        PublicationService(repo).publish(repo.snapshot, PublicationExpectation(None, 0))
    assert repo.calls.count("publish") == 1


def test_recovery_without_audit_is_evidence_only_and_never_retry_authority() -> None:
    repo = PublicationRepositoryDouble()
    recovered = recover_publication(
        repo,
        repo.snapshot.identity.report_id,
        repo.snapshot.identity.snapshot_id,
    )
    assert recovered == repo.evidence
    assert repo.calls == ["inspect"] and repo.audit_history == ()


@pytest.mark.parametrize(
    "field,value",
    [
        ("report_id", "synthetic-other"),
        ("snapshot_id", digest("wrong")),
    ],
)
def test_recovery_refuses_wrong_exact_audit_identity(field: str, value: str) -> None:
    repo = PublicationRepositoryDouble()
    audit = replace(
        PublicationResult(
            repo.snapshot.identity.report_id,
            repo.snapshot.identity.snapshot_id,
            1,
            digest("audit"),
        ),
        **{field: value},
    )
    repo.evidence = PublicationEvidence(
        audit, PublicationExpectation(digest("newer"), 2), repo.snapshot.content_sha256, False
    )
    with pytest.raises(SnapshotContractError, match="PUBLICATION_CONFLICT"):
        recover_publication(
            repo,
            repo.snapshot.identity.report_id,
            repo.snapshot.identity.snapshot_id,
        )
    assert repo.calls == ["inspect"]


def test_recovery_refuses_contradiction_and_pointer_without_audit() -> None:
    repo = PublicationRepositoryDouble()
    repo.evidence = replace(repo.evidence, contradictory=True)
    with pytest.raises(SnapshotContractError, match="PUBLICATION_CONFLICT"):
        recover_publication(
            repo,
            repo.snapshot.identity.report_id,
            repo.snapshot.identity.snapshot_id,
        )
    repo.evidence = replace(
        repo.evidence,
        contradictory=False,
        current_pointer=PublicationExpectation(repo.snapshot.identity.snapshot_id, 1),
    )
    with pytest.raises(SnapshotContractError, match="PUBLICATION_CONFLICT"):
        recover_publication(
            repo,
            repo.snapshot.identity.report_id,
            repo.snapshot.identity.snapshot_id,
        )
