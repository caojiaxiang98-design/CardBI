"""Public atomic resume/reuse composition; real held closer, synthetic SQL seam."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy.exc import OperationalError

from cardbi.contracts.access import ApplicationRole
from cardbi.local_validation import control_repository as controls
from cardbi.local_validation import repository as jobs
from cardbi.local_validation.contracts import LocalErrorCode, LocalJobState
from cardbi.local_validation.control_contracts import ControlState, LocalControlClaim
from cardbi.local_validation.repository import LocalRepositoryError, MySqlLocalJobRepository
from cardbi.local_validation.snapshot_repository import MySqlLocalSnapshotRepository
from tests.helpers.local_validation import principal
from tests.unit.local_validation.test_queue_hooks import QueueMemory, Rows
from tests.unit.local_validation.test_snapshot_reads import published  # noqa: F401
from tests.unit.local_validation.test_snapshot_repository import case


class ResumeMemory(QueueMemory):
    """Not MySQL evidence: rollback/ACK fault seam for the actual closing code."""

    ack_lost = False
    rollback_fault = False

    def execute(self, statement):
        params = statement.compile().params
        sql = str(statement)
        if "local_control_request" in sql:
            return Rows()
        if statement.is_select and "correlation_id_1" in params:
            return Rows(
                rows=[
                    row
                    for row in self.events.values()
                    if row["correlation_id"] == params["correlation_id_1"]
                ]
            )
        if not statement.is_select:
            assert self.store.active == 2, "publication authority escaped before closing"
        return super().execute(statement)

    @contextmanager
    def begin(self):
        assert self.store.active == 2, "hold must precede the write transaction"
        before = self.job, dict(self.events), list(self.writes)
        self.trace.append("begin")
        try:
            yield self
            if self.rollback_fault:
                raise OperationalError("synthetic", {}, Exception(2013, "lost"))
        except BaseException:
            self.job, self.events, self.writes = before
            self.trace.append("rollback")
            raise
        self.trace.append("commit")
        if self.ack_lost:
            raise OperationalError("synthetic", {}, Exception(2013, "lost"))


@pytest.fixture
def resume_case(published, monkeypatch):  # noqa: F811
    _, envelope, job, plan = case()
    plan = replace(plan, expires_at_utc=plan.created_at_utc + timedelta(minutes=10))
    memory = ResumeMemory(plan)
    memory.job = replace(job, job_id="reuse-target")
    memory.snapshot = published.rows["local_report_snapshot"][0]
    memory.members = [dict(row) for row in published.rows["local_snapshot_input"]]
    memory.headers = published.rows["local_input_version"]
    memory.store = published.store
    now = published.now
    requested = dict(
        event_id="resume-request",
        actor_ref=principal().actor_ref,
        action="control_requested_resume_offline",
        object_ref="reuse-target",
        safe_code=None,
        correlation_id="resume-request",
        occurred_at_utc=now,
    )
    claim_id = controls._event_id("claim", "resume-request", 1)
    claimed = dict(
        event_id=claim_id,
        actor_ref="worker",
        action="control_claimed",
        object_ref="resume-request",
        safe_code=None,
        correlation_id="resume-request",
        occurred_at_utc=now,
    )
    memory.events = {row["event_id"]: row for row in (requested, claimed)}
    claim = LocalControlClaim("resume-request", claim_id, "worker", now + timedelta(seconds=30))
    reader = MySqlLocalSnapshotRepository(
        published.engine, None, published.store, clock=lambda: now
    )
    repo_jobs = MySqlLocalJobRepository(memory, published_reader=reader)
    monkeypatch.setattr(repo_jobs, "_job", lambda *args: memory.job)
    monkeypatch.setattr(repo_jobs, "_load_plan", lambda *args: plan)
    monkeypatch.setattr(jobs, "_now", lambda: now)

    class Authority:
        current = principal()

        def current_principal(self, actor_ref):
            assert actor_ref == principal().actor_ref
            return self.current

    authority = Authority()
    repo = controls.MySqlLocalControlRepository(
        memory, actor_authority=authority, clock=lambda: now, job_repository=repo_jobs
    )
    return repo, memory, claim, envelope.snapshot_id, authority


def finish(repo, claim, snapshot_id, **overrides):
    args = dict(
        claim=claim,
        job_id="reuse-target",
        actor=principal(),
        owner_token="owner",
        fencing_token=7,
        snapshot_id=snapshot_id,
    )
    return repo.finish_resume_reused(**(args | overrides))


def test_public_reuse_atomically_closes_other_creator_job_and_control_then_replays(resume_case):
    repo, memory, claim, snapshot_id, _ = resume_case
    assert memory.snapshot["job_id"] != "reuse-target"
    result = finish(repo, claim, snapshot_id)
    assert result.state is ControlState.COMPLETED and result.completion_recorded
    assert result.job_id == "reuse-target"
    assert memory.job.state is LocalJobState.SUCCEEDED
    assert memory.job.snapshot_id == snapshot_id
    actions = [row["action"] for row in memory.events.values()]
    assert actions.count("reuse_completed") == actions.count("control_completed") == 1
    assert memory.trace == ["begin", "gate", "commit"]
    assert {table for table, _ in memory.writes} == {"local_event", "local_job"}
    written = list(memory.writes)
    assert finish(repo, claim, snapshot_id) == result
    assert memory.writes == written
    assert memory.store.active == 0


def test_unknown_ack_reads_both_correlated_outcomes_without_repeating_writes(resume_case):
    repo, memory, claim, snapshot_id, _ = resume_case
    memory.ack_lost = True
    result = finish(repo, claim, snapshot_id)
    assert result.completion_recorded and memory.job.state is LocalJobState.SUCCEEDED
    assert len(memory.writes) == 3  # association, job, T; readback is read-only
    assert memory.trace == ["begin", "gate", "commit"]
    assert memory.store.active == 0


def test_terminal_write_failure_rolls_back_association_and_job(resume_case, monkeypatch):
    repo, memory, claim, snapshot_id, _ = resume_case
    before = memory.job, dict(memory.events)
    original = repo._insert_event

    def fail_terminal(connection, event):
        if event.action == "control_completed":
            raise OperationalError("synthetic", {}, Exception(2013, "lost"))
        return original(connection, event)

    monkeypatch.setattr(repo, "_insert_event", fail_terminal)
    with pytest.raises(LocalRepositoryError) as error:
        finish(repo, claim, snapshot_id)
    assert error.value.code is LocalErrorCode.COMMIT_UNKNOWN
    assert (memory.job, memory.events) == before
    assert memory.writes == [] and memory.trace[-1] == "rollback"
    assert memory.store.active == 0


@pytest.mark.parametrize("missing", ["association", "job", "terminal"])
def test_partial_durable_evidence_never_recovers_or_mutates(resume_case, missing):
    repo, memory, claim, snapshot_id, _ = resume_case
    original_job = memory.job
    finish(repo, claim, snapshot_id)
    if missing == "association":
        memory.events = {k: v for k, v in memory.events.items() if v["action"] != "reuse_completed"}
    elif missing == "terminal":
        memory.events = {
            k: v for k, v in memory.events.items() if v["action"] != "control_completed"
        }
        # Simulate an unresolved precommit interruption, not a fresh retry.
        memory.rollback_fault = True
    else:
        memory.job = original_job
    before = memory.job, dict(memory.events), list(memory.writes)
    with pytest.raises(LocalRepositoryError):
        finish(repo, claim, snapshot_id)
    assert (memory.job, memory.events, memory.writes) == before


@pytest.mark.parametrize(
    "drift",
    ["fence", "owner", "cancel", "claim", "target", "actor", "revoked", "member", "dependency"],
)
def test_public_reuse_refuses_drift_before_effects(resume_case, drift):
    repo, memory, claim, snapshot_id, authority = resume_case
    overrides = {}
    if drift == "fence":
        overrides["fencing_token"] = 6
    elif drift == "owner":
        overrides["owner_token"] = "stale"
    elif drift == "cancel":
        memory.job = replace(memory.job, cancel_requested=True)
    elif drift == "claim":
        claim = replace(
            claim, lease_expires_at_utc=claim.lease_expires_at_utc - timedelta(seconds=1)
        )
    elif drift == "target":
        memory.events["resume-request"]["object_ref"] = "other-target"
    elif drift == "actor":
        overrides["actor"] = replace(principal(), actor_ref="foreign")
    elif drift == "revoked":
        authority.current = replace(principal(), role=ApplicationRole.ANALYST)
    elif drift == "member":
        memory.members[0]["member_sha256"] = "f" * 64
    else:
        memory.members[0]["dependencies_sha256"] = "f" * 64
    with pytest.raises(LocalRepositoryError):
        finish(repo, claim, snapshot_id, **overrides)
    assert memory.writes == [] and memory.job.state is LocalJobState.RUNNING
    assert memory.store.active == 0


@pytest.mark.parametrize("drift", ["target", "actor", "revoked", "fence", "claim"])
def test_replay_rechecks_target_current_actor_and_owner_fence(resume_case, drift):
    repo, memory, claim, snapshot_id, authority = resume_case
    finish(repo, claim, snapshot_id)
    overrides = {}
    if drift == "target":
        memory.events["resume-request"]["object_ref"] = "other-target"
    elif drift == "actor":
        overrides["actor"] = replace(principal(), actor_ref="foreign")
    elif drift == "revoked":
        authority.current = replace(principal(), role=ApplicationRole.ANALYST)
    elif drift == "claim":
        claim = replace(
            claim, lease_expires_at_utc=claim.lease_expires_at_utc - timedelta(seconds=1)
        )
    else:
        overrides["fencing_token"] = 6
    before = list(memory.writes)
    with pytest.raises(LocalRepositoryError):
        finish(repo, claim, snapshot_id, **overrides)
    assert memory.writes == before
