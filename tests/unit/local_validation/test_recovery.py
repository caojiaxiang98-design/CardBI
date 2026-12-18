"""Runner-free recovery using held synthetic authority and exact control closure."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace

import pytest

from cardbi.local_validation.contracts import (
    LocalAttempt,
    LocalAttemptState,
    LocalJobState,
    LocalStage,
    LocalErrorCode,
)
from cardbi.local_validation.control_contracts import LocalControlClaim, LocalReportPointerCandidate
from cardbi.local_validation.repository import LocalRepositoryError
from tests.helpers.local_validation import NOW, principal
from tests.unit.local_validation.test_planning import Queries, planning, queued, spec, receipt


def require_exact_control_claim(claim, latest):
    """Execute B's actual exact-expiry check against its chain read seam, no SQL."""
    from cardbi.local_validation.control_repository import MySqlLocalControlRepository

    adapter = object.__new__(MySqlLocalControlRepository)
    chain = SimpleNamespace(
        terminal=False,
        exhausted=False,
        claim=SimpleNamespace(event_id=latest.claim_event_id, actor_ref=latest.worker_id),
        lease_expires_at_utc=latest.lease_expires_at_utc,
    )
    adapter._chain = lambda connection, request_id, now: chain
    adapter._work = lambda connection, value: SimpleNamespace(
        expires_at_utc=NOW + timedelta(minutes=10)
    )
    return adapter._current(None, claim, NOW)


def test_offline_claim_uses_serialized_latest_lease_after_preparation_renewal(monkeypatch):
    from cardbi.local_validation.worker import _ControlLease

    env = environment(True)
    _, jobs, controls, _, _, _, claim = env
    service = recovery(env)
    latest, used = [claim], []

    def renew(actual, now):
        require_exact_control_claim(actual, latest[0])
        latest[0] = replace(actual, lease_expires_at_utc=NOW + timedelta(seconds=35))
        return latest[0]

    controls.renew_control = renew
    lease = _ControlLease(controls, claim, lambda: NOW)
    original_inspect, original_claim = jobs.inspect_job, controls.claim_offline
    prepared = False

    def inspect(job_id, actor):
        nonlocal prepared
        if not prepared:
            prepared = True
            assert lease._renew_claim()
        return original_inspect(job_id, actor)

    def claim_offline(actual, actor, now):
        require_exact_control_claim(actual, latest[0])
        used.append(actual)
        return original_claim(actual, actor, now)

    jobs.inspect_job, controls.claim_offline = inspect, claim_offline
    monkeypatch.setattr(service, "_continue", lambda job, actor, final: job)
    try:
        result = service.resume(
            "job",
            principal(),
            claim=claim,
            closing_claim=lease.closing_claim,
            claim_operation=lease.call,
        )
        assert used == latest and result.owner_token == "offline" and controls.claims == 1
        assert not lease._stop.is_set()  # Nonterminal operation did not stop renewal.
        with pytest.raises(LocalRepositoryError) as stale:
            require_exact_control_claim(claim, latest[0])
        assert stale.value.code is LocalErrorCode.LEASE_LOST
    finally:
        lease.closing_claim()


class Actors:
    def current_principal(self, actor_ref):
        assert actor_ref == principal().actor_ref
        return principal()


class Jobs:
    def __init__(self, job):
        self.job, self.changes, self.heartbeats = job, [], 0

    def inspect_job(self, job_id, actor):
        assert job_id == self.job.job_id and actor.actor_ref == self.job.actor_ref
        return self.job

    def heartbeat(self, job_id, owner, now):
        assert owner == self.job.owner_token
        self.heartbeats += 1
        self.job = replace(self.job, lease_expires_at_utc=now + timedelta(seconds=30))

    def transition(self, job_id, owner, change):
        assert change.expected_state == self.job.state
        assert change.expected_stage == self.job.stage
        assert owner == self.job.owner_token
        self.changes.append(change)
        self.job = replace(
            self.job,
            state=change.state,
            stage=change.stage,
            safe_error=change.safe_error,
            snapshot_id=change.snapshot_id,
            publication_receipt_id=change.publication_receipt_id,
        )
        return self.job


class Controls:
    def __init__(self, jobs):
        self.jobs, self.closings, self.claims, self.build_times = jobs, [], 0, []
        self.reuse_closings = []
        self.stored_start = NOW

    def claim_offline(self, claim, actor, now):
        self.claims += 1
        self.jobs.job = replace(
            self.jobs.job,
            state=LocalJobState.RUNNING,
            owner_token="offline",
            fencing_token=2,
            lease_expires_at_utc=NOW + timedelta(seconds=30),
        )
        return self.jobs.job

    def begin_build(self, job_id, owner, fence, now):
        self.build_times.append(now)
        return self.stored_start

    def finish_resume(self, claim, job_id, actor, owner, change):
        self.closings.append((claim, owner, change))
        if change is not None:
            self.jobs.transition(job_id, owner, change)

    def finish_resume_reused(self, claim, job_id, actor, owner, fence, snapshot_id):
        assert job_id == self.jobs.job.job_id and actor.actor_ref == self.jobs.job.actor_ref
        assert owner == self.jobs.job.owner_token and fence == self.jobs.job.fencing_token
        self.reuse_closings.append((claim, job_id, actor, owner, fence, snapshot_id))
        self.jobs.job = replace(
            self.jobs.job,
            state=LocalJobState.SUCCEEDED,
            snapshot_id=snapshot_id,
            publication_receipt_id="proof",
        )


class Authority:
    def __init__(self, missing=False):
        self.missing, self.reads, self.active = missing, 0, False

    @contextmanager
    def hold(self, attempt):
        self.reads += 1
        if self.missing:
            raise LocalRepositoryError(LocalErrorCode.SOURCE_INCOMPLETE)
        self.active = True
        try:
            yield attempt
        finally:
            self.active = False


class Fixed:
    def __init__(self, jobs, authority):
        self.jobs, self.authority, self.commits = jobs, authority, 0

    def read_fixed(self, receipts):
        assert all(
            receipt in tuple(u.input_receipt for u in self.jobs.job.units) for receipt in receipts
        )

    def commit(self, candidate):
        assert self.authority.active and self.jobs.job.stage is LocalStage.INPUT_COMMITTING
        self.commits += 1
        units = tuple(
            replace(
                u,
                input_receipt=receipt(u.reuse_key.launch_key, i),
                attempt=replace(u.attempt, state=LocalAttemptState.VALIDATED),
            )
            if u.attempt == candidate
            else u
            for i, u in enumerate(self.jobs.job.units)
        )
        self.jobs.job = replace(self.jobs.job, units=units)
        return next(
            u.input_receipt
            for u in units
            if u.attempt and u.attempt.attempt_id == candidate.attempt_id
        )


class Query(Queries):
    def report_pointer(self, request, actor):
        return LocalReportPointerCandidate(None, 7)


class Publisher:
    def __init__(self):
        self.publications = []

    def publish(self, envelope, expected_revision):
        raise AssertionError("builder must be explicitly supplied by test seam")


def environment(complete=False):
    query = Query(complete=complete)
    plan = planning(query).preview(spec(), principal())
    query.plans[plan.plan_id] = plan
    job = replace(
        queued(plan),
        state=LocalJobState.UNKNOWN,
        stage=LocalStage.PREFLIGHT,
        created_at_utc=NOW - timedelta(seconds=1),
    )
    if not complete:
        job = replace(
            job,
            units=tuple(
                replace(
                    u,
                    attempt=LocalAttempt(
                        f"new{i}",
                        job.job_id,
                        u.reuse_key,
                        1,
                        LocalAttemptState.EXTRACTED,
                        1800,
                        job.actor_ref,
                        job.created_at_utc,
                    ),
                )
                for i, u in enumerate(job.units)
            ),
        )
    jobs = Jobs(job)
    controls, authority = Controls(jobs), Authority()
    fixed, publisher = Fixed(jobs, authority), Publisher()
    claim = LocalControlClaim("request", "claim", "worker", NOW + timedelta(seconds=30))
    return query, jobs, controls, authority, fixed, publisher, claim


def recovery(env):
    query, jobs, controls, authority, fixed, publisher, _ = env
    module = import_module("cardbi.local_validation.recovery")
    return module.LocalOfflineRecovery(
        jobs,
        query,
        controls,
        actor_authority=Actors(),
        inputs_factory=lambda job: fixed,
        source_authority=authority,
        publisher_factory=lambda job: publisher,
        native_inspector=object(),
        clock=lambda: NOW,
    )


@pytest.mark.parametrize(
    "state", [LocalJobState.SUCCEEDED, LocalJobState.FAILED, LocalJobState.CANCELLED]
)
def test_terminal_resume_observes_through_atomic_control_closer_without_claim_or_build(state):
    env = environment(True)
    _, jobs, controls, authority, fixed, publisher, claim = env
    jobs.job = replace(jobs.job, state=state)
    if state is LocalJobState.FAILED:
        jobs.job = replace(
            jobs.job,
            units=tuple(replace(u, input_receipt=None, attempt=None) for u in jobs.job.units),
        )
    result = recovery(env).resume("job", principal(), claim=claim)
    assert result.state is state
    assert controls.closings == [(claim, None, None)]
    assert controls.claims == authority.reads == fixed.commits == len(publisher.publications) == 0


def test_missing_private_authority_never_commits_or_publishes_or_reseals():
    env = environment()
    _, jobs, controls, authority, fixed, publisher, claim = env
    authority.missing = True
    with pytest.raises(LocalRepositoryError) as failure:
        recovery(env).resume("job", principal(), claim=claim)
    assert failure.value.code is LocalErrorCode.SOURCE_INCOMPLETE
    assert fixed.commits == len(publisher.publications) == 0
    assert jobs.job.state is LocalJobState.RUNNING  # no invented safe terminal
    assert controls.closings == []


def test_resume_requires_correlated_claim_before_any_effect():
    env = environment(True)
    with pytest.raises(TypeError):
        recovery(env).resume("job", principal())
    assert env[2].claims == env[3].reads == env[4].commits == 0


def test_published_pointer_is_inspected_before_build_and_atomic_completion(monkeypatch):
    env = environment(True)
    query, jobs, controls, _, fixed, publisher, claim = env
    from types import SimpleNamespace

    receipts = tuple(u.input_receipt for u in jobs.job.units)
    published = SimpleNamespace(
        envelope=SimpleNamespace(
            request=jobs.job.request, provenance=SimpleNamespace(receipts=receipts)
        ),
        receipt=SimpleNamespace(snapshot_id="snapshot", receipt_id="proof"),
    )
    query.report_pointer = lambda request, actor: LocalReportPointerCandidate("snapshot", 7)

    @contextmanager
    def hold(snapshot, actor):
        yield published

    publisher.hold_publication = hold
    result = recovery(env).resume("job", principal(), claim=claim)
    assert result.state is LocalJobState.SUCCEEDED
    assert result.snapshot_id == "snapshot"
    assert controls.closings == []
    assert controls.reuse_closings == [(claim, "job", principal(), "offline", 2, "snapshot")]
    assert fixed.commits == len(controls.build_times) == 0


@pytest.mark.parametrize("failure", [None, LocalErrorCode.COMMIT_UNKNOWN, LocalErrorCode.CANCELLED])
def test_failed_job_reuses_other_job_snapshot_only_through_correlated_atomic_closer(
    monkeypatch, failure
):
    env = environment(True)
    query, jobs, controls, authority, fixed, publisher, claim = env
    jobs.job = replace(jobs.job, state=LocalJobState.FAILED, stage=LocalStage.BUILDING)
    receipts = tuple(unit.input_receipt for unit in jobs.job.units)
    query.report_pointer = lambda *args: LocalReportPointerCandidate("snapshot-B", 7)
    published = SimpleNamespace(
        envelope=SimpleNamespace(
            request=jobs.job.request, provenance=SimpleNamespace(receipts=receipts)
        ),
        receipt=SimpleNamespace(snapshot_id="snapshot-B", receipt_id="proof-B"),
    )
    held, atomic, ordinary, latest = [False], [], [], [claim]
    # Creator is producer ledger metadata, NOT a fabricated field on the held DTO.
    creator_job_id = "job-B"

    @contextmanager
    def hold(snapshot_id, actor):
        assert snapshot_id == "snapshot-B" and actor == principal()
        held[0] = True
        try:
            yield published
        finally:
            held[0] = False

    def ordinary_close(actual, job_id, actor, owner, change):
        ordinary.append(change)
        # Frozen C creator guard: this is not an ordinary publication by A.
        if change is not None and creator_job_id != job_id:
            raise LocalRepositoryError(LocalErrorCode.COMMIT_UNKNOWN)
        pytest.fail("no split/ordinary terminal closer in this reuse flow")

    def atomic_close(actual, job_id, actor, owner, fence, snapshot_id):
        require_exact_control_claim(actual, latest[0])
        assert held[0] and creator_job_id != job_id
        assert (job_id, actor, owner, fence, snapshot_id) == (
            "job",
            principal(),
            "offline",
            2,
            "snapshot-B",
        )
        atomic.append(actual)
        if failure is not None:
            raise LocalRepositoryError(failure)
        # One callback models the REQUIRED atomic association+T boundary; only
        # parent actual SQL can establish the producer's transaction durability.
        controls.reuse_closings.append((actual, job_id, snapshot_id))
        jobs.job = replace(
            jobs.job,
            state=LocalJobState.SUCCEEDED,
            snapshot_id=snapshot_id,
            publication_receipt_id="proof-B",
        )

    def closing():
        latest[0] = replace(claim, lease_expires_at_utc=NOW + timedelta(seconds=35))
        return latest[0]

    publisher.hold_publication = hold
    controls.finish_resume, controls.finish_resume_reused = ordinary_close, atomic_close
    monkeypatch.setattr(
        "cardbi.local_validation.recovery.LocalReportBuilder",
        lambda *args: pytest.fail("reuse must not rebuild/republish"),
    )
    if failure is None:
        result = recovery(env).resume("job", principal(), claim=claim, closing_claim=closing)
        assert result.snapshot_id == "snapshot-B" and result.state is LocalJobState.SUCCEEDED
        assert len(controls.reuse_closings) == 1
    else:
        with pytest.raises(LocalRepositoryError) as refused:
            recovery(env).resume("job", principal(), claim=claim, closing_claim=closing)
        assert refused.value.code is failure and controls.reuse_closings == []
    assert atomic == latest and ordinary == [] and not held[0]
    assert authority.reads == fixed.commits == len(controls.build_times) == 0
    assert publisher.publications == []


def test_recovery_uses_stored_generation_and_actual_pointer_revision(monkeypatch):
    env = environment(True)
    query, jobs, controls, _, _, publisher, claim = env
    seen = []
    module = import_module("cardbi.local_validation.recovery")

    class Builder:
        def __init__(self, inputs):
            pass

        def build(self, receipts, request, *, generated_at_utc):
            seen.append(generated_at_utc)
            return "frozen-model"

    def publish(envelope, revision):
        from types import SimpleNamespace

        publisher.publications.append((envelope, revision))
        return SimpleNamespace(snapshot_id="snapshot", receipt_id="proof")

    monkeypatch.setattr(module, "LocalReportBuilder", Builder)
    publisher.publish = publish
    controls.stored_start = NOW - timedelta(milliseconds=500)
    result = recovery(env).resume("job", principal(), claim=claim)
    assert seen == [NOW - timedelta(milliseconds=500)]
    assert publisher.publications == [("frozen-model", 7)]
    assert result.state is LocalJobState.SUCCEEDED
    assert len(controls.closings) == 1


def test_unknown_publication_ack_is_not_repeated(monkeypatch):
    env = environment(True)
    module = import_module("cardbi.local_validation.recovery")
    query, jobs, controls, _, _, publisher, claim = env

    class Builder:
        def __init__(self, inputs):
            pass

        def build(self, *args, **kwargs):
            return "model"

    def publish(envelope, revision):
        publisher.publications.append((envelope, revision))
        raise LocalRepositoryError(LocalErrorCode.COMMIT_UNKNOWN)

    monkeypatch.setattr(module, "LocalReportBuilder", Builder)
    publisher.publish = publish
    with pytest.raises(LocalRepositoryError) as failure:
        recovery(env).resume("job", principal(), claim=claim)
    assert failure.value.code is LocalErrorCode.COMMIT_UNKNOWN
    assert len(publisher.publications) == 1
    assert controls.closings == []


def test_failed_build_with_committed_inputs_can_resume_without_source(monkeypatch):
    env = environment(True)
    module = import_module("cardbi.local_validation.recovery")
    _, jobs, controls, authority, _, publisher, claim = env
    jobs.job = replace(jobs.job, state=LocalJobState.FAILED, stage=LocalStage.BUILDING)
    seen = []

    class Builder:
        def __init__(self, inputs):
            pass

        def build(self, receipts, request, *, generated_at_utc):
            seen.append(generated_at_utc)
            return "model"

    def publish(envelope, revision):
        from types import SimpleNamespace

        publisher.publications.append((envelope, revision))
        return SimpleNamespace(snapshot_id="snapshot", receipt_id="proof")

    monkeypatch.setattr(module, "LocalReportBuilder", Builder)
    publisher.publish = publish
    result = recovery(env).resume("job", principal(), claim=claim)
    assert result.state is LocalJobState.SUCCEEDED
    assert seen == [NOW] and controls.claims == 1 and authority.reads == 0
    assert len(controls.closings) == 1


def test_durable_published_completion_race_uses_authenticated_observe_only_close():
    env = environment(True)
    query, jobs, controls, _, _, publisher, claim = env
    query.report_pointer = lambda *args: LocalReportPointerCandidate("snapshot", 7)

    @contextmanager
    def hold(snapshot, actor):
        from types import SimpleNamespace

        jobs.job = replace(
            jobs.job,
            state=LocalJobState.SUCCEEDED,
            snapshot_id="snapshot",
            publication_receipt_id="proof",
        )
        yield SimpleNamespace(
            envelope=SimpleNamespace(
                request=jobs.job.request,
                provenance=SimpleNamespace(receipts=tuple(u.input_receipt for u in jobs.job.units)),
            ),
            receipt=SimpleNamespace(snapshot_id="snapshot", receipt_id="proof"),
        )

    publisher.hold_publication = hold
    result = recovery(env).resume("job", principal(), claim=claim)
    assert result.state is LocalJobState.SUCCEEDED
    assert controls.closings == [(claim, None, None)]


def test_reconcile_rechecks_native_identity_and_uses_new_server_timestamp():
    env = environment()
    query, jobs, _, _, _, _, _ = env
    from tests.helpers.local_validation import source_evidence

    supplied = replace(source_evidence().cleanup, checked_at_utc=NOW - timedelta(seconds=1))
    actual = replace(supplied, checked_at_utc=NOW)
    query.attempts[supplied.attempt_id] = replace(
        jobs.job.units[0].attempt, attempt_id=supplied.attempt_id
    )
    service = recovery(env)
    service._native = type(
        "Inspector", (), {"inspect_local_cleanup": lambda self, attempt: actual}
    )()
    seen = []

    def reconcile(attempt_id, proof, actor):
        seen.append(proof)
        return query.attempts[attempt_id]

    jobs.reconcile_attempt = reconcile
    service.reconcile_unknown(supplied.attempt_id, supplied, principal())
    assert seen == [actual]
    with pytest.raises(LocalRepositoryError):
        service.reconcile_unknown(
            supplied.attempt_id, replace(supplied, evidence_sha256="0" * 64), principal()
        )
    assert seen == [actual]
