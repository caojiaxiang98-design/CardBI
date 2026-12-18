"""Slice C pure transaction seams; no SQL connection, source, or file authority."""

from types import SimpleNamespace
from dataclasses import replace
from datetime import timedelta
from contextlib import contextmanager
import pytest
from sqlalchemy.sql.dml import Insert, Update

from cardbi.local_validation.contracts import (
    LocalJob,
    LocalJobState,
    LocalStage,
    LocalTransition,
    LocalErrorCode,
)
from cardbi.local_validation import repository as module
from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError
from tests.helpers.local_validation import NOW, principal, source_evidence
from tests.integration.local_validation.conftest import synthetic_plan
from tests.unit.local_validation.test_snapshot_reads import published  # noqa: F401


def repository():
    return MySqlLocalJobRepository(SimpleNamespace(dialect=SimpleNamespace(name="mysql")))


def test_input_ledger_fixture_gets_exact_durable_scope_before_queue_read():
    from cardbi.contracts.report_input import SnapshotContractError
    from tests.integration.local_validation import test_queue_hooks as integration
    from tests.unit.local_validation.test_snapshot_repository import case

    _, envelope, _, _ = case()
    receipt = envelope.provenance.receipts[0]
    day = receipt.reuse_key.launch_key.business_date

    class FixtureConnection:
        def __init__(self):
            self.filters = []
            self.reads = []

        def execute(self, statement):
            self.reads.append(statement)
            if isinstance(statement, Insert):
                assert statement.table.name == "local_job_filter"
                self.filters.append(statement.compile().params)
                return Rows()
            if "local_job_filter" in str(statement):
                return Rows(rows=self.filters)
            assert receipt.attempt_id in statement.compile().params.values()
            return Rows({"job_id": "actual-input-job", "plan_id": "actual-input-plan"})

    connection, jobs = FixtureConnection(), repository()
    plan_row = dict(
        plan_id="actual-input-plan",
        window_start=day,
        window_end=day,
        comparison_start=None,
        comparison_end=None,
    )
    with pytest.raises(SnapshotContractError):
        jobs._request(connection, plan_row)
    assert callable(getattr(integration, "_attach_input_fixture_scope", None)), (
        "queue fixture scope adapter missing"
    )
    integration._attach_input_fixture_scope(connection, receipt)
    spec = jobs._request(connection, plan_row)
    assert spec.institution_ids == (receipt.reuse_key.launch_key.institution_id,)
    assert connection.filters == [
        dict(
            plan_id="actual-input-plan",
            job_id="actual-input-job",
            dimension="institution",
            institution_id="",
            value=receipt.reuse_key.launch_key.institution_id,
        )
    ]


def test_cycle_setup_clock_preserves_real_producer_and_target_fencing(monkeypatch):
    from tests.integration.local_validation.test_queue_hooks import _unit_cycle_setup_now
    from tests.unit.local_validation.test_input_repository import fixture as input_fixture
    from cardbi.local_validation.input_repository import _make_receipt

    candidate, attempt, stored_job, _, context = input_fixture()
    receipt = _make_receipt(candidate, NOW)  # typed pure fixture, NOT a durable SQL receipt
    repo, memory, _ = cycle_case(monkeypatch)
    now = _unit_cycle_setup_now()
    monkeypatch.setattr(module, "_now", lambda: now)
    unit = module.LocalUnit(
        "producer-unit",
        attempt.reuse_key,
        0,
        receipt,
        replace(attempt, state=module.LocalAttemptState.VALIDATED),
    )
    memory.job = replace(
        memory.job,
        job_id=attempt.job_id,
        actor_ref=stored_job["actor_ref"],
        state=LocalJobState(stored_job["state"]),
        stage=LocalStage(stored_job["stage"]),
        created_at_utc=attempt.confirmed_at_utc,
        owner_token=stored_job["owner_token"],
        fencing_token=stored_job["fencing_token"],
        lease_expires_at_utc=stored_job["lease_expires_at_utc"],
        units=(unit,),
    )
    assert receipt.committed_at_utc <= now
    assert memory.job.owner_token == context.owner_token
    assert memory.job.fencing_token == context.fencing_token
    closed = repo._transition_tx(
        memory,
        attempt.job_id,
        context.owner_token,
        LocalTransition(
            LocalJobState.RUNNING,
            LocalStage.INPUT_COMMITTING,
            LocalJobState.FAILED,
            LocalStage.INPUT_COMMITTING,
            now,
            context.fencing_token,
            safe_error=LocalErrorCode.QUALITY_FAILED,
        ),
    )
    assert closed.state is LocalJobState.FAILED

    # Audit the entire target setup clock contract, not just the first close.
    repo, memory, _ = cycle_case(monkeypatch)
    monkeypatch.setattr(module, "_now", lambda: now)
    plan = replace(
        memory.plan,
        created_at_utc=NOW,
        expires_at_utc=NOW + timedelta(minutes=10),
        units=tuple(replace(u, attempt=None) for u in memory.job.units),
    )
    target = replace(
        memory.job,
        plan_id=plan.plan_id,
        state=LocalJobState.QUEUED,
        stage=LocalStage.PREFLIGHT,
        created_at_utc=now,
        owner_token=None,
        lease_expires_at_utc=None,
        policy=plan.policy,
    )
    module._validate_prechecked_claim(
        target, plan, plan.plan_sha256, "a" * 64, "a" * 64, "a" * 64, now, now
    )
    memory.job = replace(
        target,
        state=LocalJobState.RUNNING,
        owner_token="target-owner",
        fencing_token=1,
        lease_expires_at_utc=now + timedelta(seconds=target.policy.lease_seconds),
    )
    # The pure target prefix receipt already has its own committed timestamp;
    # all transitions stay on the same post-commit, live test clock.
    for stage in (
        LocalStage.COLLECTING,
        LocalStage.VALIDATING,
        LocalStage.INPUT_COMMITTING,
        LocalStage.COLLECTING,
    ):
        before = memory.job
        result = repo._transition_tx(
            memory,
            before.job_id,
            "target-owner",
            LocalTransition(
                before.state, before.stage, LocalJobState.RUNNING, stage, now, before.fencing_token
            ),
        )
        assert result.stage is stage and result.fencing_token == 1
    with pytest.raises(LocalRepositoryError):
        repo._owned(memory, memory.job.job_id, "target-owner", memory.job.lease_expires_at_utc)


def test_save_plan_wrapper_uses_shared_connection_body(monkeypatch):
    repo, plan, connection = repository(), synthetic_plan(), object()
    assert callable(getattr(repo, "_save_plan_tx", None)), "same-connection plan hook missing"
    seen = []

    def save(actual_connection, actual_plan):
        seen.append((actual_connection, actual_plan))
        return actual_plan

    monkeypatch.setattr(repo, "_save_plan_tx", save)
    monkeypatch.setattr(repo, "_write", lambda operation, recover: operation(connection))
    assert repo.save_plan(plan) == plan
    assert seen == [(connection, plan)]


@pytest.mark.parametrize("kind", ["reconcile", "transition"])
def test_existing_wrappers_share_mutation_and_readback_connections(monkeypatch, kind):
    repo, connection, result = repository(), object(), object()
    mutation, recovery = (
        ("_reconcile_attempt_tx", "_reconciled_attempt_tx")
        if kind == "reconcile"
        else ("_transition_tx", "_transition_readback_tx")
    )
    assert callable(getattr(repo, mutation, None)), "shared mutation hook missing"
    assert callable(getattr(repo, recovery, None)), "shared readback hook missing"
    seen = []

    def operation(actual_connection, *args):
        seen.append(("mutation", actual_connection, args))
        return result

    def readback(actual_connection, *args):
        seen.append(("readback", actual_connection, args))
        return result

    monkeypatch.setattr(repo, mutation, operation)
    monkeypatch.setattr(repo, recovery, readback)

    def write(body, recover):
        assert body(connection) is result
        return recover(connection)

    monkeypatch.setattr(repo, "_write", write)
    if kind == "reconcile":
        proof = source_evidence().cleanup
        expected = (proof.attempt_id, proof, principal())
        assert repo.reconcile_attempt(*expected) is result
    else:
        change = LocalTransition(
            LocalJobState.RUNNING,
            LocalStage.PREFLIGHT,
            LocalJobState.RUNNING,
            LocalStage.COLLECTING,
            NOW,
            1,
        )
        expected = ("job", "owner", change)
        assert repo.transition(*expected) is result
    assert seen == [("mutation", connection, expected), ("readback", connection, expected)]


def queued(plan):
    return LocalJob(
        "job",
        plan.plan_id,
        plan.actor_ref,
        plan.request,
        plan.policy,
        LocalJobState.QUEUED,
        LocalStage.PREFLIGHT,
        plan.units,
        plan.created_at_utc + timedelta(seconds=1),
    )


def test_prechecked_claim_uses_timely_confirmation_not_extended_preview(monkeypatch):
    plan = synthetic_plan()
    job = queued(plan)
    assert callable(getattr(module, "_validate_prechecked_claim", None)), (
        "prechecked claim gate missing"
    )
    # Late execution is not a new confirmation and does not renew source budget.
    module._validate_prechecked_claim(
        job,
        plan,
        plan.plan_sha256,
        "a" * 64,
        "a" * 64,
        "a" * 64,
        job.created_at_utc,
        plan.expires_at_utc + timedelta(minutes=20),
    )


@pytest.mark.parametrize(
    "bad",
    [
        "digest",
        "supplied-coverage",
        "current-coverage",
        "confirmation",
        "actor",
        "scope",
        "stage",
        "cancel",
    ],
)
def test_prechecked_claim_rejects_drift_before_allocation(bad):
    plan = synthetic_plan()
    job = queued(plan)
    assert callable(getattr(module, "_validate_prechecked_claim", None)), (
        "prechecked claim gate missing"
    )
    digest, supplied, current, confirmed = plan.plan_sha256, "a" * 64, "a" * 64, job.created_at_utc
    if bad == "digest":
        digest = "b" * 64
    if bad == "supplied-coverage":
        supplied = "b" * 64
    if bad == "current-coverage":
        current = "b" * 64
    if bad == "confirmation":
        confirmed = plan.expires_at_utc
    if bad == "actor":
        job = replace(job, actor_ref="foreign")
    if bad == "scope":
        job = replace(job, request=replace(job.request, comparison_window=job.request.window))
    if bad == "stage":
        job = replace(job, stage=LocalStage.COLLECTING)
    if bad == "cancel":
        job = replace(job, cancel_requested=True)
    with pytest.raises(LocalRepositoryError):
        module._validate_prechecked_claim(
            job,
            plan,
            digest,
            supplied,
            "a" * 64,
            current,
            confirmed,
            job.created_at_utc + timedelta(seconds=1),
        )


class Rows:
    def __init__(self, one=None, rows=()):
        self.value, self.values = one, rows

    def first(self):
        return self.value if self.value is not None else next(iter(self.values), None)

    def one(self):
        return self.value

    def mappings(self):
        return self

    def scalars(self):
        return self

    def all(self):
        return self.values

    def scalar_one_or_none(self):
        return self.value

    def scalar_one(self):
        return self.value


class QueueMemory:
    """Statement-result seam, not a database/grant/rollback implementation."""

    dialect = SimpleNamespace(name="mysql")

    def __init__(self, plan):
        self.plan, self.job = plan, queued(plan)
        self.events, self.writes, self.trace = {}, [], []
        self.confirmed = self.job.created_at_utc
        self.other_running = ()

    @contextmanager
    def begin(self):
        self.trace.append("begin")
        try:
            yield self
        except BaseException:
            self.trace.append("rollback")
            raise
        else:
            self.trace.append("commit")

    def begin_nested(self):
        return SimpleNamespace(commit=lambda: None, rollback=lambda: None)

    @contextmanager
    def connect(self):
        yield self

    def execute(self, statement):
        sql, params = str(statement), statement.compile().params
        if isinstance(statement, (Insert, Update)):
            table = statement.table.name
            self.writes.append((table, params))
            if isinstance(statement, Insert) and table == "local_event":
                self.events[params["event_id"]] = params
            if isinstance(statement, Update) and table == "local_job":
                fields = {k: v for k, v in params.items() if k in self.job.__dataclass_fields__}
                if "state" in fields:
                    fields["state"] = LocalJobState(fields["state"])
                if "stage" in fields:
                    fields["stage"] = LocalStage(fields["stage"])
                if "safe_error" in fields and fields["safe_error"] is not None:
                    fields["safe_error"] = LocalErrorCode(fields["safe_error"])
                if (
                    "fencing_token_1" in params
                    and any(str(key) == "fencing_token" for key in statement._values)
                    and "fencing_token" not in params
                ):
                    fields["fencing_token"] = self.job.fencing_token + params["fencing_token_1"]
                self.job = replace(self.job, **fields)
            return Rows()
        if "local_report_snapshot" in sql:
            if len(statement.selected_columns) == 1:
                return Rows(self.snapshot["job_id"])
            return Rows(self.snapshot)
        if "local_snapshot_input" in sql:
            return Rows(rows=self.members)
        if "local_input_version" in sql:
            identity = params["input_version_id_1"]
            return Rows(next(row for row in self.headers if row["input_version_id"] == identity))
        if "local_event" in sql:
            identity = params.get("event_id_1")
            if identity == module.QUEUE_GATE_ID:
                assert "FOR UPDATE" in sql
                self.trace.append("gate")
                return Rows(("gate",))
            return Rows(self.events.get(identity))
        if "local_source_unit" in sql and "local_source_attempt" not in sql:
            if hasattr(self, "source_map"):
                row = self.source_map[params["source_unit_id_1"]]
            else:
                row = self.source_latch
            if len(statement.selected_columns) == 2:
                return Rows((row.get("generation", 1), row["active_attempt_id"]))
            assert "FOR UPDATE" in sql
            return Rows(row)
        if "local_source_attempt" in sql:
            if hasattr(self, "slots"):
                if "max(" in sql:
                    return Rows(self.latest)
                return Rows(self.slots[params["attempt_id_1"]])
            return Rows()
        if "local_launch_event" in sql:
            return Rows(getattr(self, "launch_event", None))
        if "local_plan" in sql:
            if len(statement.selected_columns) == 1:
                return Rows("a" * 64)
            return Rows({"confirmed_at_utc": self.confirmed, "coverage_state_sha256": "a" * 64})
        if "local_job" in sql:
            if "SKIP LOCKED" in sql:
                return Rows({"job_id": self.job.job_id})
            if params.get("state_1") == "queued":
                return Rows(rows=())
            return Rows(rows=self.other_running)
        raise AssertionError("unexpected SQL expression in pure seam")


def cycle_case(monkeypatch, completed=1):
    from tests.unit.local_validation.test_snapshot_repository import case
    from tests.unit.local_validation.test_snapshot_reads import header

    _, envelope, original, plan = case()
    memory = QueueMemory(plan)
    units = tuple(
        replace(
            unit,
            input_receipt=None,
            attempt=module.LocalAttempt(
                receipt.attempt_id,
                original.job_id,
                unit.reuse_key,
                1,
                module.LocalAttemptState.PLANNED,
                original.policy.timeout_seconds,
                original.actor_ref,
                original.created_at_utc,
            ),
        )
        if i >= completed
        else unit
        for i, (unit, receipt) in enumerate(
            zip(original.units, envelope.provenance.receipts, strict=True)
        )
    )
    memory.job = replace(original, units=units, stage=LocalStage.INPUT_COMMITTING)
    memory.headers = [header(r) for r in envelope.provenance.receipts]
    memory.source_latch = (
        {"active_attempt_id": units[completed].attempt.attempt_id}
        if completed < len(units)
        else None
    )
    repo = MySqlLocalJobRepository(memory)
    monkeypatch.setattr(repo, "_job", lambda *args: memory.job)
    monkeypatch.setattr(module, "_now", lambda: original.created_at_utc + timedelta(seconds=30))
    return repo, memory, envelope


def cycle_change(memory):
    return LocalTransition(
        LocalJobState.RUNNING,
        LocalStage.INPUT_COMMITTING,
        LocalJobState.RUNNING,
        LocalStage.COLLECTING,
        memory.job.created_at_utc + timedelta(seconds=30),
        memory.job.fencing_token,
    )


@pytest.mark.parametrize("shape", ["planned", "reserved", "unknown", "overflow"])
def test_expired_owner_maintenance_is_bounded_gated_and_never_allocates(monkeypatch, shape):
    repo, memory, _ = cycle_case(monkeypatch, completed=0)
    now = memory.job.created_at_utc + timedelta(minutes=10)
    memory.job = replace(memory.job, lease_expires_at_utc=now - timedelta(seconds=1))
    if shape != "planned" and shape != "overflow":
        unit = memory.job.units[0]
        attempt = replace(
            unit.attempt,
            state=module.LocalAttemptState.UNKNOWN,
            reserved_at_utc=now - timedelta(seconds=10) if shape == "reserved" else None,
        )
        memory.job = replace(
            memory.job, units=(replace(unit, attempt=attempt), *memory.job.units[1:])
        )
    memory.other_running = ["job"] * (21 if shape == "overflow" else 1)
    assert callable(getattr(repo, "maintain_expired_owners", None)), "bounded maintenance missing"
    monkeypatch.setattr(
        repo, "_allocate_attempt", lambda *args: pytest.fail("maintenance allocation")
    )
    monkeypatch.setattr(repo, "_finish_attempts", lambda *args: None)
    monkeypatch.setattr(repo, "_publication_for_job", lambda *args: None)
    monkeypatch.setattr(repo, "_load_plan", lambda *args: memory.plan)
    monkeypatch.setattr(repo, "_verified_unreserved_allocation_tx", lambda *args: "a" * 64)
    if shape == "overflow":
        with pytest.raises(LocalRepositoryError):
            repo.maintain_expired_owners(now)
        assert not memory.writes
        return
    assert repo.maintain_expired_owners(now) is True
    assert memory.trace[:2] == ["begin", "gate"]
    assert memory.job.owner_token is None and memory.job.lease_expires_at_utc is None
    assert memory.job.state is (
        LocalJobState.QUEUED if shape == "planned" else LocalJobState.UNKNOWN
    )
    if shape == "planned":
        assert memory.job.stage is LocalStage.PREFLIGHT
    assert {table for table, _ in memory.writes} <= {"local_job", "local_event"}


def test_recovered_allocation_requires_original_binding_not_current_stamp_alone(monkeypatch):
    repo, memory, _ = cycle_case(monkeypatch, completed=0)
    memory.job = replace(
        memory.job,
        state=LocalJobState.QUEUED,
        stage=LocalStage.PREFLIGHT,
        owner_token=None,
        worker_id=None,
        lease_expires_at_utc=None,
    )
    assert callable(getattr(repo, "_verified_unreserved_allocation_tx", None)), (
        "allocation binding verifier missing"
    )
    with pytest.raises(LocalRepositoryError):
        repo._verified_unreserved_allocation_tx(
            memory,
            memory.job,
            memory.plan,
            "a" * 64,
            memory.job.created_at_utc + timedelta(seconds=30),
        )
    assert not memory.writes


def test_allocation_binding_survives_equal_sql_reconstruction(monkeypatch):
    repo, memory, now, current = recovered_case(monkeypatch)
    original_job = memory.job
    rebuilt = replace(
        original_job,
        units=tuple(
            replace(
                unit,
                reuse_key=replace(unit.reuse_key, launch_key=replace(unit.reuse_key.launch_key)),
                attempt=replace(
                    unit.attempt,
                    reuse_key=replace(
                        unit.attempt.reuse_key,
                        launch_key=replace(unit.attempt.reuse_key.launch_key),
                    ),
                ),
            )
            for unit in original_job.units
        ),
    )
    assert rebuilt == original_job
    assert rebuilt.units[0].reuse_key is not original_job.units[0].reuse_key
    assert module._allocation_binding_id(
        rebuilt, memory.plan, "a" * 64, current
    ) == module._allocation_binding_id(original_job, memory.plan, "a" * 64, current)
    memory.job = rebuilt
    assert (
        repo._verified_unreserved_allocation_tx(memory, rebuilt, memory.plan, "a" * 64, now)
        == current
    )


def recovered_case(monkeypatch):
    repo, memory, _ = cycle_case(monkeypatch, completed=0)
    memory.job = replace(
        memory.job,
        state=LocalJobState.QUEUED,
        stage=LocalStage.PREFLIGHT,
        owner_token=None,
        worker_id=None,
        lease_expires_at_utc=None,
    )
    memory.plan = replace(
        memory.plan,
        units=tuple(replace(u, attempt=None) for u in memory.job.units),
        expires_at_utc=memory.plan.created_at_utc + timedelta(minutes=10),
    )
    memory.confirmed = memory.job.created_at_utc
    memory.source_map = {
        module._source_id(u.reuse_key.launch_key): {
            "generation": 1,
            "active_attempt_id": u.attempt.attempt_id,
        }
        for u in memory.job.units
    }
    memory.slots = {
        u.attempt.attempt_id: {
            "active_slot": 1,
            "source_unit_id": module._source_id(u.reuse_key.launch_key),
        }
        for u in memory.job.units
    }
    memory.latest = 1
    now = memory.job.created_at_utc + timedelta(seconds=30)
    current = repo._coverage(memory, memory.plan)
    identity = module._allocation_binding_id(memory.job, memory.plan, "a" * 64, current)
    memory.events[identity] = dict(
        event_id=identity,
        actor_ref="system",
        action="allocation_bound",
        object_ref="job",
        correlation_id=memory.plan.plan_id,
        safe_code=None,
        occurred_at_utc=now,
    )
    monkeypatch.setattr(repo, "_load_plan", lambda *args: memory.plan)
    return repo, memory, now, current


@pytest.mark.parametrize(
    "bad", [None, "stamp", "generation", "reserved", "ordinal", "event", "latch"]
)
def test_own_recovery_binding_checks_actual_ledger_without_budget_reset(monkeypatch, bad):
    repo, memory, now, current = recovered_case(monkeypatch)
    original = "b" * 64 if bad == "stamp" else "a" * 64
    if bad == "generation":
        next(iter(memory.source_map.values()))["generation"] += 1
    if bad == "reserved":
        unit = memory.job.units[0]
        memory.job = replace(
            memory.job,
            units=(
                replace(unit, attempt=replace(unit.attempt, reserved_at_utc=now)),
                *memory.job.units[1:],
            ),
        )
    if bad == "ordinal":
        memory.latest = 2
    if bad == "event":
        memory.launch_event = ("reserved",)
    if bad == "latch":
        next(iter(memory.source_map.values()))["active_attempt_id"] = "foreign"
    if bad:
        with pytest.raises(LocalRepositoryError):
            repo._verified_unreserved_allocation_tx(memory, memory.job, memory.plan, original, now)
    else:
        assert (
            repo._verified_unreserved_allocation_tx(memory, memory.job, memory.plan, original, now)
            == current
        )
    assert not memory.writes


def test_g1_recovered_rejection_releases_only_verified_unreserved_attempts(monkeypatch):
    repo, memory, now, _ = recovered_case(monkeypatch)
    released = []

    def finish(connection, job, state, error):
        released.extend(u.attempt.attempt_id for u in job.units)
        assert connection is memory and repo._entirely_unreserved(job)
        memory.job = replace(
            memory.job,
            units=tuple(
                replace(u, attempt=replace(u.attempt, state=module.LocalAttemptState.CANCELLED))
                for u in job.units
            ),
        )

    monkeypatch.setattr(repo, "_finish_attempts", finish)
    args = ("job", memory.job.actor_ref, memory.plan.plan_sha256, LocalErrorCode.UNAUTHORIZED, now)
    failed = repo._reject_queued_preflight_tx(memory, *args)
    assert failed.state is LocalJobState.FAILED
    assert len(released) == len(memory.job.units)
    assert repo._rejected_queued_preflight_readback_tx(memory, *args) == failed


def test_maintenance_ambiguous_ack_readback_observes_without_second_mutation(monkeypatch):
    repo, memory, now, _ = recovered_case(monkeypatch)

    def body(connection, actual_now, effects):
        assert connection is memory and actual_now == now
        effects.append(memory.job)
        return True, False

    monkeypatch.setattr(repo, "_maintain_expired_owners_tx", body)

    def write(operation, readback):
        assert operation(memory) is True
        assert readback(memory) is True
        memory.job = replace(memory.job, fencing_token=memory.job.fencing_token + 1)
        assert readback(memory) is None
        return True

    monkeypatch.setattr(repo, "_write", write)
    assert repo.maintain_expired_owners(now) is True
    assert not memory.writes


def test_maintenance_leaves_live_owner_and_budget_untouched(monkeypatch):
    repo, memory, now, _ = recovered_case(monkeypatch)
    memory.job = replace(
        memory.job,
        state=LocalJobState.RUNNING,
        owner_token="live",
        lease_expires_at_utc=now + timedelta(seconds=1),
    )
    memory.other_running = [memory.job.job_id]
    original = memory.job
    assert repo.maintain_expired_owners(now) is False
    assert memory.job == original and not memory.writes


def test_committed_prefix_can_cycle_to_next_unreserved_unit_repeatedly(monkeypatch):
    repo, memory, envelope = cycle_case(monkeypatch)
    for index in (1, 2):
        change = cycle_change(memory)
        result = repo._write(
            lambda connection: repo._transition_tx(connection, "job", "owner", change),
            lambda connection: repo._transition_readback_tx(connection, "job", "owner", change),
        )
        assert result.stage is LocalStage.COLLECTING
        assert repo._transition_readback_tx(memory, "job", "owner", change) == result
        if index == 1:
            for stage in (LocalStage.VALIDATING, LocalStage.INPUT_COMMITTING):
                forward = replace(change, expected_stage=memory.job.stage, stage=stage)
                repo._write(
                    lambda connection: repo._transition_tx(connection, "job", "owner", forward),
                    lambda connection: repo._transition_readback_tx(
                        connection, "job", "owner", forward
                    ),
                )
            unit = memory.job.units[index]
            receipt = envelope.provenance.receipts[index]
            completed = replace(
                unit,
                input_receipt=receipt,
                attempt=replace(unit.attempt, state=module.LocalAttemptState.VALIDATED),
            )
            memory.job = replace(
                memory.job,
                units=(*memory.job.units[:index], completed, *memory.job.units[index + 1 :]),
            )
            memory.source_latch = {
                "active_attempt_id": memory.job.units[index + 1].attempt.attempt_id
            }
    assert {table for table, _ in memory.writes} == {"local_job", "local_event"}
    assert memory.trace.count("gate") == 4


@pytest.mark.parametrize(
    "bad",
    [
        "empty-prefix",
        "receipt",
        "prefix-unknown",
        "target-reserved",
        "target-foreign",
        "latch",
        "all-complete",
        "cancel",
        "fence",
        "other-backwards",
    ],
)
def test_unit_cycle_refuses_uncommitted_prefix_or_nonfresh_target(monkeypatch, bad):
    repo, memory, _ = cycle_case(
        monkeypatch, completed=0 if bad == "empty-prefix" else 4 if bad == "all-complete" else 1
    )
    units = list(memory.job.units)
    if bad == "receipt":
        memory.headers[0] = dict(memory.headers[0], member_sha256="f" * 64)
    if bad == "prefix-unknown":
        units[0] = replace(
            units[0],
            attempt=module.LocalAttempt(
                "unknown",
                "job",
                units[0].reuse_key,
                1,
                module.LocalAttemptState.UNKNOWN,
                1800,
                memory.job.actor_ref,
                memory.job.created_at_utc,
            ),
        )
    if bad == "target-reserved":
        units[1] = replace(
            units[1], attempt=replace(units[1].attempt, reserved_at_utc=memory.job.created_at_utc)
        )
    if bad == "target-foreign":
        units[1] = replace(units[1], attempt=replace(units[1].attempt, job_id="foreign"))
    if bad == "latch":
        memory.source_latch = {"active_attempt_id": "foreign"}
    memory.job = replace(memory.job, units=tuple(units), cancel_requested=bad == "cancel")
    change = cycle_change(memory)
    if bad == "fence":
        change = replace(change, fencing_token=99)
    if bad == "other-backwards":
        change = replace(change, stage=LocalStage.VALIDATING)
    with pytest.raises(LocalRepositoryError):
        repo._transition_tx(memory, "job", "owner", change)
    assert not memory.writes


def queue_case(monkeypatch):
    plan = synthetic_plan()
    memory = QueueMemory(plan)
    repo = MySqlLocalJobRepository(memory)
    monkeypatch.setattr(repo, "_job", lambda *args: memory.job)
    monkeypatch.setattr(repo, "_load_plan", lambda *args: plan)
    monkeypatch.setattr(repo, "_coverage", lambda *args: "a" * 64)
    monkeypatch.setattr(module, "_now", lambda: memory.confirmed + timedelta(seconds=1))
    return repo, memory


def test_queued_preflight_rejection_is_idempotent_gated_and_never_allocates(monkeypatch):
    repo, memory = queue_case(monkeypatch)
    assert callable(getattr(repo, "reject_queued_preflight", None)), "G1 rejection missing"
    monkeypatch.setattr(
        repo, "_allocate_attempt", lambda *args: pytest.fail("rejection allocated source")
    )
    now = memory.confirmed + timedelta(seconds=1)
    failed = repo.reject_queued_preflight(
        "job", principal(), memory.plan.plan_sha256, LocalErrorCode.PLAN_STALE, now
    )
    assert failed.state is LocalJobState.FAILED and failed.safe_error is LocalErrorCode.PLAN_STALE
    written = list(memory.writes)
    assert (
        repo.reject_queued_preflight(
            "job",
            principal(),
            memory.plan.plan_sha256,
            LocalErrorCode.PLAN_STALE,
            now + timedelta(seconds=1),
        )
        == failed
    )
    assert memory.writes == written
    assert {table for table, _ in memory.writes} <= {"local_job", "local_event"}
    assert memory.trace[:2] == ["begin", "gate"]


def test_begin_build_persists_actual_start_and_reuses_it_after_owner_change(monkeypatch):
    repo, memory = queue_case(monkeypatch)
    assert callable(getattr(repo, "_begin_build_tx", None)), "build-start hook missing"
    memory.job = replace(
        memory.job,
        state=LocalJobState.RUNNING,
        stage=LocalStage.BUILDING,
        owner_token="owner",
        worker_id="worker",
        fencing_token=2,
        lease_expires_at_utc=memory.confirmed + timedelta(minutes=2),
    )
    start = memory.confirmed + timedelta(seconds=3)
    assert repo._begin_build_tx(memory, "job", "owner", 2, start) == start
    assert repo._build_started_tx(memory, "job") == start
    memory.job = replace(memory.job, owner_token="offline", fencing_token=3)
    assert repo._begin_build_tx(memory, "job", "offline", 3, start + timedelta(seconds=20)) == start
    assert len(memory.events) == 1


def test_offline_claim_missing_inputs_never_allocates_or_restores_budget(monkeypatch):
    repo, memory = queue_case(monkeypatch)
    assert callable(getattr(repo, "_claim_offline_tx", None)), "offline claim hook missing"
    memory.job = replace(memory.job, state=LocalJobState.UNKNOWN)
    monkeypatch.setattr(
        repo, "_allocate_attempt", lambda *args: pytest.fail("offline source allocation")
    )
    with pytest.raises(LocalRepositoryError):
        repo._claim_offline_tx(
            memory,
            "job",
            principal(),
            "offline-worker",
            "offline-owner",
            memory.confirmed + timedelta(seconds=1),
        )
    assert not memory.writes


def test_terminal_observation_is_database_state_and_closure_expires(monkeypatch):
    repo, memory = queue_case(monkeypatch)
    memory.job = replace(
        memory.job, state=LocalJobState.FAILED, safe_error=LocalErrorCode.QUALITY_FAILED
    )
    assert callable(getattr(repo, "_hold_terminal_resume_observation", None))
    with repo._hold_terminal_resume_observation("job", principal()) as close:
        assert close(memory) == memory.job
        memory.job = replace(memory.job, state=LocalJobState.RUNNING)
        with pytest.raises(LocalRepositoryError):
            close(memory)
    with pytest.raises(LocalRepositoryError):
        close(memory)
    assert not memory.writes


def test_reuse_without_injected_trusted_reader_fails_closed(monkeypatch):
    repo, memory = queue_case(monkeypatch)
    assert callable(getattr(repo, "_hold_reuse_completion", None))
    with pytest.raises(LocalRepositoryError):
        with repo._hold_reuse_completion("job", "owner", 1, "a" * 64, principal()):
            pytest.fail("missing reader granted publication authority")
    assert not memory.writes


@pytest.mark.parametrize("state", [LocalJobState.CANCELLED, LocalJobState.SUCCEEDED])
def test_preflight_rejection_never_overwrites_actual_terminal_outcome(monkeypatch, state):
    repo, memory = queue_case(monkeypatch)
    memory.job = replace(memory.job, state=state)
    result = repo.reject_queued_preflight(
        "job",
        principal(),
        memory.plan.plan_sha256,
        LocalErrorCode.PLAN_STALE,
        memory.confirmed + timedelta(seconds=1),
    )
    assert result.state is state
    assert not memory.writes


def test_public_g1_authorizes_before_shared_helpers_on_both_connections(monkeypatch):
    repo, memory = queue_case(monkeypatch)
    calls = []
    actor = principal()
    now = memory.confirmed + timedelta(seconds=1)
    names = ("_reject_queued_preflight_tx", "_rejected_queued_preflight_readback_tx")
    for name in names:
        assert callable(getattr(repo, name, None)), "private shared G1 helper missing"

        def helper(connection, *args, name=name):
            assert calls[-1] == ("authorize", connection)
            calls.append((name, connection, args))
            return memory.job

        monkeypatch.setattr(repo, name, helper)
    monkeypatch.setattr(repo, "_authorize", lambda job, actual: calls.append(("authorize", memory)))

    def write(operation, recover):
        assert operation(memory) == memory.job
        return recover(memory)

    monkeypatch.setattr(repo, "_write", write)
    assert (
        repo.reject_queued_preflight(
            "job", actor, memory.plan.plan_sha256, LocalErrorCode.UNAUTHORIZED, now
        )
        == memory.job
    )
    expected = ("job", actor.actor_ref, memory.plan.plan_sha256, LocalErrorCode.UNAUTHORIZED, now)
    assert calls == [
        ("authorize", memory),
        (names[0], memory, expected),
        ("authorize", memory),
        (names[1], memory, expected),
    ]


def test_private_g1_unavailable_owner_rejection_is_no_allocation_and_replayable(monkeypatch):
    repo, memory = queue_case(monkeypatch)
    assert callable(getattr(repo, "_reject_queued_preflight_tx", None)), "shared G1 body missing"
    monkeypatch.setattr(
        repo, "_authorize", lambda *args: pytest.fail("forged Principal authorization")
    )
    monkeypatch.setattr(repo, "_allocate_attempt", lambda *args: pytest.fail("source allocation"))
    args = (
        "job",
        memory.job.actor_ref,
        memory.plan.plan_sha256,
        LocalErrorCode.UNAUTHORIZED,
        memory.confirmed + timedelta(seconds=1),
    )
    assert repo._rejected_queued_preflight_readback_tx(memory, *args) is None
    failed = repo._reject_queued_preflight_tx(memory, *args)
    assert failed.state is LocalJobState.FAILED
    assert failed.safe_error is LocalErrorCode.UNAUTHORIZED
    writes = list(memory.writes)
    assert repo._rejected_queued_preflight_readback_tx(memory, *args) == failed
    assert repo._reject_queued_preflight_tx(memory, *args) == failed
    assert memory.writes == writes
    assert {table for table, _ in memory.writes} == {"local_job", "local_event"}


def test_public_g1_rejects_unauthorized_principal_before_private_body(monkeypatch):
    repo, memory = queue_case(monkeypatch)
    monkeypatch.setattr(
        repo,
        "_reject_queued_preflight_tx",
        lambda *args: pytest.fail("unauthorized caller reached private rejection"),
    )
    with pytest.raises(LocalRepositoryError) as error:
        repo.reject_queued_preflight(
            "job",
            replace(principal(), actor_ref="foreign"),
            memory.plan.plan_sha256,
            LocalErrorCode.UNAUTHORIZED,
            memory.confirmed + timedelta(seconds=1),
        )
    assert error.value.code is LocalErrorCode.UNAUTHORIZED
    assert not memory.writes


def test_private_g1_readback_rejects_foreign_event_owner(monkeypatch):
    repo, memory = queue_case(monkeypatch)
    args = (
        "job",
        memory.job.actor_ref,
        memory.plan.plan_sha256,
        LocalErrorCode.UNAUTHORIZED,
        memory.confirmed + timedelta(seconds=1),
    )
    repo._reject_queued_preflight_tx(memory, *args)
    event = next(iter(memory.events.values()))
    event["actor_ref"] = "foreign"
    writes = list(memory.writes)
    with pytest.raises(LocalRepositoryError):
        repo._rejected_queued_preflight_readback_tx(memory, *args)
    assert memory.writes == writes


@pytest.mark.parametrize(
    "drift", ["owner", "digest", "plan-owner", "scope", "claimed", "attempt", "unsafe-error"]
)
def test_private_g1_refuses_wrong_owner_or_nonqueued_identity(monkeypatch, drift):
    repo, memory = queue_case(monkeypatch)
    assert callable(getattr(repo, "_reject_queued_preflight_tx", None)), "shared G1 body missing"
    actor_ref, digest, error = (
        memory.job.actor_ref,
        memory.plan.plan_sha256,
        LocalErrorCode.UNAUTHORIZED,
    )
    if drift == "owner":
        actor_ref = "different-owner"
    if drift == "digest":
        digest = "f" * 64
    if drift == "plan-owner":
        monkeypatch.setattr(
            repo, "_load_plan", lambda *args: replace(memory.plan, actor_ref="foreign")
        )
    if drift == "scope":
        memory.job = replace(
            memory.job,
            request=replace(memory.job.request, comparison_window=memory.job.request.window),
        )
    if drift == "claimed":
        memory.job = replace(memory.job, state=LocalJobState.RUNNING)
    if drift == "attempt":
        unit = memory.job.units[0]
        attempt = module.LocalAttempt(
            "attempt",
            "job",
            unit.reuse_key,
            1,
            module.LocalAttemptState.PLANNED,
            memory.plan.policy.timeout_seconds,
            actor_ref,
            memory.confirmed,
        )
        memory.job = replace(
            memory.job, units=(replace(unit, attempt=attempt), *memory.job.units[1:])
        )
    if drift == "unsafe-error":
        error = LocalErrorCode.COMMIT_UNKNOWN
    with pytest.raises(LocalRepositoryError):
        repo._reject_queued_preflight_tx(
            memory, "job", actor_ref, digest, error, memory.confirmed + timedelta(seconds=1)
        )
    assert not memory.writes


@pytest.mark.parametrize("drift", ["actor", "digest", "claimed", "unsafe-error"])
def test_preflight_rejection_refuses_unrelated_or_execution_state(monkeypatch, drift):
    repo, memory = queue_case(monkeypatch)
    actor, digest, error = principal(), memory.plan.plan_sha256, LocalErrorCode.PLAN_STALE
    if drift == "actor":
        actor = replace(actor, actor_ref="foreign")
    if drift == "digest":
        digest = "f" * 64
    if drift == "claimed":
        memory.job = replace(memory.job, state=LocalJobState.RUNNING)
    if drift == "unsafe-error":
        error = LocalErrorCode.COMMIT_UNKNOWN
    with pytest.raises(LocalRepositoryError):
        repo.reject_queued_preflight(
            "job", actor, digest, error, memory.confirmed + timedelta(seconds=1)
        )
    assert not memory.writes


@pytest.mark.parametrize("other_live", [False, True])
def test_offline_receipt_claim_fences_without_source_writes(monkeypatch, other_live):
    from tests.unit.local_validation.test_snapshot_repository import case

    _, _, job, plan = case()
    memory = QueueMemory(plan)
    memory.job = replace(job, state=LocalJobState.FAILED, owner_token=None)
    memory.other_running = [("other",)] if other_live else ()
    repo = MySqlLocalJobRepository(memory)
    monkeypatch.setattr(repo, "_job", lambda *args: memory.job)
    monkeypatch.setattr(repo, "_allocate_attempt", lambda *args: pytest.fail("offline allocation"))
    now = job.created_at_utc + timedelta(seconds=1)
    if other_live:
        with pytest.raises(LocalRepositoryError):
            repo._claim_offline_tx(memory, "job", principal(), "offline", "new-owner", now)
        assert not memory.writes
    else:
        claimed = repo._claim_offline_tx(memory, "job", principal(), "offline", "new-owner", now)
        assert claimed.fencing_token == job.fencing_token + 1
        assert claimed.owner_token == "new-owner"
        assert (
            repo._offline_claim_readback_tx(
                memory, "job", principal(), "offline", "new-owner", claimed.fencing_token, now
            )
            == claimed
        )
        assert (
            repo._offline_claim_readback_tx(
                memory, "job", principal(), "offline", "new-owner", job.fencing_token, now
            )
            is None
        )
        assert {table for table, _ in memory.writes} == {"local_job", "local_event"}


@pytest.mark.parametrize("drift", [None, "member", "dependency", "scope", "cancel", "fence"])
def test_held_reuse_checks_bindings_and_lifetime(published, monkeypatch, drift):  # noqa: F811
    from cardbi.local_validation.snapshot_repository import MySqlLocalSnapshotRepository
    from tests.unit.local_validation.test_snapshot_repository import case

    _, envelope, job, plan = case()
    plan = replace(plan, expires_at_utc=plan.created_at_utc + timedelta(minutes=10))
    memory = QueueMemory(plan)
    job = replace(job, job_id="reuse-job")
    memory.job = job
    memory.snapshot = published.rows["local_report_snapshot"][0]
    memory.members = [dict(row) for row in published.rows["local_snapshot_input"]]
    memory.headers = published.rows["local_input_version"]
    reader = MySqlLocalSnapshotRepository(
        published.engine, None, published.store, clock=lambda: published.now
    )
    repo = MySqlLocalJobRepository(memory, published_reader=reader)
    monkeypatch.setattr(repo, "_job", lambda *args: memory.job)
    monkeypatch.setattr(repo, "_load_plan", lambda *args: plan)
    monkeypatch.setattr(module, "_now", lambda: published.now)
    with repo._hold_reuse_completion(
        "reuse-job", "owner", 7, envelope.snapshot_id, principal()
    ) as close:
        if drift == "member":
            memory.members[0]["member_sha256"] = "f" * 64
        if drift == "dependency":
            memory.members[0]["dependencies_sha256"] = "f" * 64
        if drift == "scope":
            memory.job = replace(
                job, request=replace(job.request, comparison_window=job.request.window)
            )
        if drift == "cancel":
            memory.job = replace(job, cancel_requested=True)
        if drift == "fence":
            memory.job = replace(job, fencing_token=8)
        if drift:
            with pytest.raises(LocalRepositoryError):
                close(memory)
            assert not memory.writes
        else:
            result = close(memory)
            assert result.state is LocalJobState.SUCCEEDED
            assert result.snapshot_id == envelope.snapshot_id
            written = list(memory.writes)
            assert close(memory) == result
            assert memory.writes == written
            with repo._hold_terminal_resume_observation("reuse-job", principal()) as observe:
                assert observe(memory) == result
            with pytest.raises(LocalRepositoryError):
                observe(memory)
    with pytest.raises(LocalRepositoryError) as error:
        close(memory)
    assert error.value.code is LocalErrorCode.PLAN_STALE
