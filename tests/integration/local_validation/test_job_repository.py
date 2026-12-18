"""Queue, authorization and lease semantics; SQL cases run by controller only."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import importlib.util
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy.dialects import mysql

from cardbi.local_validation.contracts import LocalJobState, LocalStage, LocalTransition
from tests.helpers.local_validation import principal
from tests.integration.local_validation.conftest import synthetic_plan


def test_repository_pure_plan_scope_and_claim_sql() -> None:
    assert importlib.util.find_spec("cardbi.local_validation.repository") is not None
    from cardbi.local_validation.repository import (
        _validate_plan,
        _claim_statement,
        LocalRepositoryError,
    )

    plan = synthetic_plan()
    _validate_plan(plan)
    with pytest.raises(LocalRepositoryError):
        _validate_plan(replace(plan, units=plan.units[:-1]))
    with pytest.raises(LocalRepositoryError):
        _validate_plan(replace(plan, expires_at_utc=plan.created_at_utc + timedelta(minutes=11)))
    sql = str(_claim_statement().compile(dialect=mysql.dialect()))
    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "ORDER BY" in sql and "local_job" in sql


@pytest.mark.parametrize("field", ["binding_generation", "artifact_sha256", "capability_sha256"])
def test_plan_pure_rejects_mixed_binding_generations(field) -> None:
    from cardbi.local_validation.repository import _validate_plan, LocalRepositoryError

    plan = synthetic_plan()
    bad = replace(
        plan.units[0],
        reuse_key=replace(
            plan.units[0].reuse_key,
            **{field: "f" * 64 if field.endswith("sha256") else "another-binding"},
        ),
    )
    with pytest.raises(LocalRepositoryError):
        _validate_plan(replace(plan, units=(bad, *plan.units[1:])))


@pytest.mark.parametrize("mutation", ["reorder", "duplicate", "noncontiguous"])
def test_plan_pure_requires_exact_stable_units(mutation) -> None:
    from cardbi.local_validation.repository import _validate_plan, LocalRepositoryError

    plan = synthetic_plan()
    units = (
        tuple(reversed(plan.units))
        if mutation == "reorder"
        else (
            (plan.units[0], plan.units[0], *plan.units[2:])
            if mutation == "duplicate"
            else (replace(plan.units[0], sequence=100), *plan.units[1:])
        )
    )
    with pytest.raises(LocalRepositoryError):
        _validate_plan(replace(plan, units=units))


def test_authorization_pure_checks_actor_scope_and_role() -> None:
    from cardbi.contracts.access import ApplicationRole
    from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError
    from sqlalchemy import create_engine

    repo = MySqlLocalJobRepository(create_engine("mysql+pymysql://"))
    plan = synthetic_plan()
    for actor in (
        replace(principal(), actor_ref="other"),
        replace(principal(), institution_ids=(principal().institution_ids[0],)),
        replace(principal(), role=ApplicationRole.ANALYST),
    ):
        with pytest.raises(LocalRepositoryError) as error:
            repo._authorize(plan, actor)
        assert error.value.status_code == 403
    repo._authorize(plan, principal())
    repo.engine.dispose()


def test_owned_pure_fences_expired_lease_and_nonrunning(monkeypatch) -> None:
    from cardbi.local_validation.contracts import LocalJob
    from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError
    from sqlalchemy import create_engine

    plan = synthetic_plan()
    now = datetime.now(UTC)
    base = LocalJob(
        "job",
        plan.plan_id,
        plan.actor_ref,
        plan.request,
        plan.policy,
        LocalJobState.RUNNING,
        LocalStage.PREFLIGHT,
        (),
        now,
        owner_token="owner",
        worker_id="worker",
        fencing_token=1,
        lease_expires_at_utc=now + timedelta(seconds=30),
    )
    repo = MySqlLocalJobRepository(create_engine("mysql+pymysql://"))
    monkeypatch.setattr(repo, "_job", lambda *_: base)
    assert repo._owned(None, "job", "owner", now) == base
    for owner, clock in (("old-owner", now), ("owner", now + timedelta(seconds=30))):
        with pytest.raises(LocalRepositoryError):
            repo._owned(None, "job", owner, clock)
    monkeypatch.setattr(repo, "_job", lambda *_: replace(base, state=LocalJobState.UNKNOWN))
    with pytest.raises(LocalRepositoryError):
        repo._owned(None, "job", "owner", now)
    repo.engine.dispose()


def test_unknown_pure_blocks_new_claim_sql() -> None:
    from cardbi.local_validation.repository import _unresolved_statement

    sql = str(
        _unresolved_statement().compile(
            dialect=mysql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "local_source_attempt" in sql
    assert "'unknown'" in sql and "active_slot" in sql


def test_database_errors_pure_distinguish_permissions_from_ack_loss() -> None:
    from cardbi.local_validation.repository import _database_error_code
    from cardbi.local_validation.contracts import LocalErrorCode

    assert _database_error_code(1142) is LocalErrorCode.UNAUTHORIZED
    assert _database_error_code(1146) is LocalErrorCode.SCHEMA_DRIFT
    assert _database_error_code(1062) is LocalErrorCode.PLAN_STALE
    assert _database_error_code(2013) is LocalErrorCode.COMMIT_UNKNOWN


@pytest.mark.parametrize("errno", [1205, 1213])
def test_transient_pure_rolls_back_whole_transaction_before_bounded_retry(errno) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace
    from sqlalchemy.exc import OperationalError
    from cardbi.local_validation.repository import MySqlLocalJobRepository, _new_id

    trace, identities = [], []
    connection = SimpleNamespace(execute=lambda _: SimpleNamespace(first=lambda: ("gate",)))

    @contextmanager
    def begin():
        trace.append("begin")
        try:
            yield connection
        except Exception:
            trace.append("rollback")
            raise
        else:
            trace.append("commit")

    engine = SimpleNamespace(dialect=SimpleNamespace(name="mysql"), begin=begin)
    repo = MySqlLocalJobRepository(engine, sleeper=lambda delay: trace.append(("sleep", delay)))

    def operation(_):
        identities.append(_new_id())
        if len(identities) < 3:
            raise OperationalError("synthetic", {}, Exception(errno, "synthetic"))
        return "committed"

    assert (
        repo._write(operation, lambda _: pytest.fail("known rollback must not recover ack"))
        == "committed"
    )
    assert len(set(identities)) == 1
    assert trace == [
        "begin",
        "rollback",
        ("sleep", 0.01),
        "begin",
        "rollback",
        ("sleep", 0.02),
        "begin",
        "commit",
    ]


def test_claim_pure_ack_recovery_rejects_replacement_owner_same_worker() -> None:
    from cardbi.local_validation.contracts import LocalJob
    from cardbi.local_validation.repository import _claim_identity_matches

    plan = synthetic_plan()
    now = datetime.now(UTC)
    job = LocalJob(
        "job",
        plan.plan_id,
        plan.actor_ref,
        plan.request,
        plan.policy,
        LocalJobState.RUNNING,
        LocalStage.PREFLIGHT,
        (),
        now,
        owner_token="first-owner",
        worker_id="same-worker",
        fencing_token=1,
        lease_expires_at_utc=now + timedelta(seconds=30),
    )
    assert _claim_identity_matches(job, "job", "first-owner", 1, "same-worker", now)
    assert not _claim_identity_matches(
        replace(job, owner_token="replacement", fencing_token=2),
        "job",
        "first-owner",
        1,
        "same-worker",
        now,
    )
    assert not _claim_identity_matches(
        replace(job, state=LocalJobState.UNKNOWN), "job", "first-owner", 1, "same-worker", now
    )


def test_confirmation_pure_emits_only_web_planning_dml(monkeypatch) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.sql.dml import Insert, Update, Delete
    from cardbi.local_validation.contracts import LocalJob
    from cardbi.local_validation.repository import MySqlLocalJobRepository

    plan = synthetic_plan()
    job = LocalJob(
        "job",
        plan.plan_id,
        plan.actor_ref,
        plan.request,
        plan.policy,
        LocalJobState.QUEUED,
        LocalStage.PREFLIGHT,
        plan.units,
        plan.created_at_utc,
    )
    emitted = []

    class Result:
        def first(self):
            return None

        def all(self):
            return []

        def mappings(self):
            return self

        def one(self):
            return {"confirmed_at_utc": None, "coverage_state_sha256": "coverage"}

    class Connection:
        def execute(self, statement):
            emitted.append(statement)
            return Result()

    repo = MySqlLocalJobRepository(create_engine("mysql+pymysql://"))
    monkeypatch.setattr(repo, "_write", lambda operation, _: operation(Connection()))
    monkeypatch.setattr(repo, "_load_plan", lambda *_: plan)
    monkeypatch.setattr(repo, "_job", lambda *_: job)
    monkeypatch.setattr(repo, "_coverage", lambda *_: "coverage")
    result = repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "web-confirm")
    assert all(unit.attempt is None for unit in result.units)
    changed = {
        statement.table.name
        for statement in emitted
        if isinstance(statement, (Insert, Update, Delete))
    }
    assert changed <= {
        "local_plan",
        "local_job",
        "local_job_unit",
        "local_job_filter",
        "local_event",
    }
    assert "local_job" in changed
    repo.engine.dispose()


def test_policy_pure_rejects_obsolete_frozen_policy_version() -> None:
    from cardbi.local_validation.repository import _stored_policy, LocalRepositoryError

    with pytest.raises(LocalRepositoryError):
        _stored_policy("cardbi.local-policy.obsolete", 1800)


@pytest.mark.parametrize(
    "initial_state,pointer,precancel,expected_state",
    [
        (LocalJobState.RUNNING, "own", False, LocalJobState.SUCCEEDED),
        (LocalJobState.UNKNOWN, "own", False, LocalJobState.SUCCEEDED),
        (LocalJobState.UNKNOWN, None, False, LocalJobState.UNKNOWN),
        (LocalJobState.UNKNOWN, "foreign", False, LocalJobState.UNKNOWN),
        (LocalJobState.UNKNOWN, "own", True, LocalJobState.UNKNOWN),
        (LocalJobState.CANCELLED, "own", False, LocalJobState.CANCELLED),
    ],
)
def test_cancel_pure_preserves_durable_publication_instead_of_setting_cancel(
    monkeypatch, initial_state, pointer, precancel, expected_state
) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.sql.dml import Update
    from cardbi.local_validation.contracts import LocalJob
    from cardbi.local_validation.repository import MySqlLocalJobRepository

    plan = synthetic_plan()
    current = [
        LocalJob(
            "job",
            plan.plan_id,
            plan.actor_ref,
            plan.request,
            plan.policy,
            initial_state,
            LocalStage.PUBLISHING,
            (),
            plan.created_at_utc,
            cancel_requested=precancel,
        )
    ]

    class Connection:
        def execute(self, statement):
            if isinstance(statement, Update):
                values = statement.compile().params
                changes = {
                    k: v
                    for k, v in values.items()
                    if k
                    in ("cancel_requested", "snapshot_id", "publication_receipt_id", "safe_error")
                }
                if "state" in values:
                    changes["state"] = LocalJobState(values["state"])
                if "stage" in values:
                    changes["stage"] = LocalStage(values["stage"])
                current[0] = replace(current[0], **changes)

    repo = MySqlLocalJobRepository(create_engine("mysql+pymysql://"))
    monkeypatch.setattr(repo, "_write", lambda operation, _: operation(Connection()))
    monkeypatch.setattr(repo, "_job", lambda *_: current[0])
    lookups = []

    def read_own_publication(_, target):
        lookups.append(target.job_id)
        return (
            {"snapshot_id": "durable-snapshot", "publication_receipt_id": "durable-receipt"}
            if pointer == "own"
            else None
        )

    monkeypatch.setattr(repo, "_publication_for_job", read_own_publication)
    done = repo.request_cancel("job", principal())
    assert done.state is expected_state
    assert done.cancel_requested is precancel
    assert lookups == ([] if precancel or initial_state is LocalJobState.CANCELLED else ["job"])
    if expected_state is LocalJobState.SUCCEEDED:
        assert (done.snapshot_id, done.publication_receipt_id) == (
            "durable-snapshot",
            "durable-receipt",
        )
    else:
        assert done.snapshot_id is None and done.publication_receipt_id is None
    repo.engine.dispose()


def test_publication_pure_query_rejects_foreign_job_and_request_bindings() -> None:
    from types import SimpleNamespace
    from sqlalchemy import create_engine
    from sqlalchemy.dialects import mysql
    from cardbi.local_validation.contracts import LocalJob
    from cardbi.local_validation.repository import MySqlLocalJobRepository

    plan = synthetic_plan()
    job = LocalJob(
        "own-job",
        plan.plan_id,
        plan.actor_ref,
        plan.request,
        plan.policy,
        LocalJobState.UNKNOWN,
        LocalStage.PUBLISHING,
        (),
        plan.created_at_utc,
    )
    statements = []

    def execute(statement):
        statements.append(statement.compile(dialect=mysql.dialect()))
        return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: None))

    repo = MySqlLocalJobRepository(create_engine("mysql+pymysql://"))
    assert repo._publication_for_job(SimpleNamespace(execute=execute), job) is None
    compiled = statements[0]
    sql = str(compiled)
    assert "local_report_snapshot.job_id =" in sql
    assert "own-job" in compiled.params.values() and plan.plan_id in compiled.params.values()
    assert "local_report_snapshot.request_sha256 = local_plan.request_sha256" in sql
    assert (
        "local_report_snapshot.publication_receipt_id = local_report_pointer.publication_receipt_id"
        in sql
    )
    assert "frozen" in compiled.params.values()
    repo.engine.dispose()


@pytest.mark.parametrize("failure", ["server_deadlock", "local_rejection"])
def test_claim_pure_destroyed_savepoint_preserves_original_error_and_retry(
    monkeypatch, failure
) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.sql.dml import Update
    from cardbi.local_validation.contracts import LocalJob, LocalErrorCode
    from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError

    plan = synthetic_plan()
    current = [
        LocalJob(
            "job",
            plan.plan_id,
            plan.actor_ref,
            plan.request,
            plan.policy,
            LocalJobState.QUEUED,
            LocalStage.PREFLIGHT,
            plan.units,
            plan.created_at_utc,
        )
    ]
    trace, allocations = [], []

    class Nested:
        def __init__(self, connection):
            self.connection = connection
            trace.append("savepoint")

        def __enter__(self):
            return self

        def __exit__(self, kind, error, traceback):
            if error is not None:
                self.rollback()
            else:
                self.commit()

        def rollback(self):
            trace.append("rollback-savepoint")
            if self.connection.destroyed:
                raise OperationalError(
                    "SAVEPOINT no longer exists",
                    {},
                    Exception(1305, "synthetic destroyed savepoint"),
                )

        def commit(self):
            trace.append("release-savepoint")

    class Result:
        def __init__(self, gate):
            self.gate = gate

        def first(self):
            return ("gate",) if self.gate else None

        def scalars(self):
            return self

        def all(self):
            return []

        def scalar_one(self):
            return "coverage"

        def mappings(self):
            return SimpleNamespace(first=lambda: {"job_id": "job"})

    class Connection:
        destroyed = False

        def begin_nested(self):
            return Nested(self)

        def execute(self, statement):
            if isinstance(statement, Update) and statement.table.name == "local_job":
                values = statement.compile().params
                changes = {
                    k: v
                    for k, v in values.items()
                    if k in ("owner_token", "worker_id", "lease_expires_at_utc", "safe_error")
                }
                if changes.get("safe_error") is not None:
                    changes["safe_error"] = LocalErrorCode(changes["safe_error"])
                if "state" in values:
                    changes["state"] = LocalJobState(values["state"])
                if values.get("state") == "running":
                    changes["fencing_token"] = current[0].fencing_token + 1
                current[0] = replace(current[0], **changes)
            return Result("FROM local_event" in str(statement))

    @contextmanager
    def begin():
        connection = Connection()
        trace.append("begin")
        try:
            yield connection
        except BaseException as error:
            args = getattr(getattr(error, "orig", None), "args", ())
            trace.append(("rollback-root", args[0] if args else None))
            raise
        else:
            trace.append("commit-root")

    @contextmanager
    def readback():
        pytest.fail("known destroyed-savepoint deadlock must not become commit ambiguity")
        yield

    repo = MySqlLocalJobRepository(
        SimpleNamespace(dialect=SimpleNamespace(name="mysql"), begin=begin, connect=readback),
        sleeper=lambda delay: trace.append(("sleep", delay)),
    )
    monkeypatch.setattr(repo, "_job", lambda *_: current[0])
    monkeypatch.setattr(repo, "_load_plan", lambda *_: plan)
    monkeypatch.setattr(repo, "_coverage", lambda *_: "coverage")

    def allocate(connection, frozen, unit, *_):
        allocations.append(unit.unit_id)
        if len(allocations) == 1:
            if failure == "local_rejection":
                raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
            connection.destroyed = True  # InnoDB already rolled back root AND savepoint.
            raise OperationalError(
                "genuine-victim semantics", {}, Exception(1213, "synthetic server rollback")
            )
        return "attempt-" + unit.unit_id

    monkeypatch.setattr(repo, "_allocate_attempt", allocate)
    result = repo.claim("worker", datetime.now(UTC))
    if failure == "server_deadlock":
        assert result is not None and result.state is LocalJobState.RUNNING
        assert ("rollback-root", 1213) in trace
        assert "rollback-savepoint" not in trace
        assert trace.index(("rollback-root", 1213)) < trace.index(("sleep", 0.01))
        assert trace.count("begin") == 2 and trace.count("commit-root") == 1
    else:
        assert result is None and current[0].state is LocalJobState.FAILED
        assert "rollback-savepoint" in trace and trace.count("begin") == 1
        assert "commit-root" in trace


@pytest.mark.parametrize(
    "errno,attempts,recoveries",
    [
        (1213, 3, 0),
        (1205, 3, 0),
        (1305, 1, 1),
        (2013, 1, 1),
        (1142, 1, 0),
        (1146, 1, 0),
        (1062, 1, 0),
    ],
)
def test_write_pure_caps_retries_and_never_replays_ambiguous_commit(
    errno, attempts, recoveries
) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace
    from sqlalchemy.exc import OperationalError
    from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError

    calls, readbacks, pauses = [], [], []
    connection = SimpleNamespace(execute=lambda _: SimpleNamespace(first=lambda: ("gate",)))

    @contextmanager
    def transaction():
        yield connection

    engine = SimpleNamespace(
        dialect=SimpleNamespace(name="mysql"), begin=transaction, connect=transaction
    )
    repo = MySqlLocalJobRepository(engine, sleeper=pauses.append)

    def operation(_):
        calls.append(True)
        raise OperationalError("synthetic", {}, Exception(errno, "synthetic"))

    def recover(_):
        readbacks.append(True)
        return None

    with pytest.raises(LocalRepositoryError):
        repo._write(operation, recover)
    assert len(calls) == attempts and len(readbacks) == recoveries
    assert len(pauses) == attempts - 1


def test_confirmation_ack_loss_queries_durable_job(local_schema, monkeypatch) -> None:
    from contextlib import contextmanager
    from sqlalchemy.exc import OperationalError
    from cardbi.local_validation.repository import MySqlLocalJobRepository

    repo = MySqlLocalJobRepository(local_schema)
    plan = repo.save_plan(synthetic_plan())
    original = local_schema.begin

    @contextmanager
    def lose_ack():
        with original() as connection:
            yield connection
        raise OperationalError("synthetic commit acknowledgement lost", {}, Exception("synthetic"))

    monkeypatch.setattr(local_schema, "begin", lose_ack)
    job = repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "lost-ack")
    monkeypatch.setattr(local_schema, "begin", original)
    assert (
        repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "lost-ack").job_id
        == job.job_id
    )


def test_failed_transaction_does_not_partially_confirm_units(local_schema) -> None:
    from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError
    from cardbi.local_validation.schema import local_job, local_source_attempt
    from sqlalchemy import select, func

    repo = MySqlLocalJobRepository(local_schema)
    plan = synthetic_plan()
    # A second preview becomes stale as soon as the first acquires its source latch.
    other = repo.save_plan(synthetic_plan())
    plan = repo.save_plan(plan)
    repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "first-confirm")
    repo.claim("worker", datetime.now(UTC))
    with pytest.raises(LocalRepositoryError):
        repo.confirm_plan(other.plan_id, other.plan_sha256, principal(), "stale-confirm")
    with local_schema.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(local_job)) == 1
        assert connection.scalar(select(func.count()).select_from(local_source_attempt)) == 4


def test_confirm_idempotency_and_conflict(local_schema) -> None:
    from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError

    repo = MySqlLocalJobRepository(local_schema)
    plan = repo.save_plan(synthetic_plan())
    job = repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "same-key")
    assert repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "same-key") == job
    other = repo.save_plan(synthetic_plan())
    with pytest.raises(LocalRepositoryError) as error:
        repo.confirm_plan(other.plan_id, other.plan_sha256, principal(), "same-key")
    assert error.value.status_code == 409
    assert repo.inspect_job(job.job_id, principal()).state is LocalJobState.QUEUED


def test_two_workers_one_winner_and_old_owner_fenced(local_schema) -> None:
    from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError

    repo = MySqlLocalJobRepository(local_schema)
    plan = repo.save_plan(synthetic_plan())
    repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "claim-key")
    now = datetime.now(UTC)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = list(pool.map(lambda worker: repo.claim(worker, now), ("one", "two")))
    assert sum(job is not None for job in jobs) == 1
    first = next(job for job in jobs if job is not None)
    second = repo.claim("new", now + timedelta(seconds=31))
    assert second is not None and second.fencing_token > first.fencing_token
    with pytest.raises(LocalRepositoryError):
        repo.heartbeat(first.job_id, first.owner_token, now + timedelta(seconds=32))


def _publishing_job(repo):
    plan = repo.save_plan(synthetic_plan())
    repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), plan.plan_id)
    job = repo.claim("worker", datetime.now(UTC))
    for stage in list(LocalStage)[1:]:
        job = repo.transition(
            job.job_id,
            job.owner_token,
            LocalTransition(
                job.state,
                job.stage,
                LocalJobState.RUNNING,
                stage,
                datetime.now(UTC),
                job.fencing_token,
            ),
        )
    return plan, job


def _insert_publication(engine, plan, job):
    from cardbi.local_validation.schema import local_report_snapshot, local_report_pointer

    snapshot_id, receipt_id = "snapshot-" + job.job_id, "receipt-" + job.job_id
    now = datetime.now(UTC)
    with engine.begin() as connection:
        connection.execute(
            local_report_snapshot.insert().values(
                snapshot_id=snapshot_id,
                job_id=job.job_id,
                report_id=job.job_id,
                mode="local_nonformal",
                contract_version="cardbi.local-report-input.v1",
                request_sha256=plan.request_sha256,
                content_sha256="f" * 64,
                state="frozen",
                model_json={},
                created_at_utc=now,
                frozen_at_utc=now,
                publication_receipt_id=receipt_id,
                published_at_utc=now,
            )
        )
        connection.execute(
            local_report_pointer.insert().values(
                report_id=job.job_id,
                snapshot_id=snapshot_id,
                revision=1,
                publication_receipt_id=receipt_id,
                published_at_utc=now,
            )
        )
    return snapshot_id, receipt_id


def test_publishing_positive_control_has_valid_stage_and_receipt(local_schema) -> None:
    from cardbi.local_validation.repository import MySqlLocalJobRepository

    repo = MySqlLocalJobRepository(local_schema)
    plan, job = _publishing_job(repo)
    snapshot, receipt = _insert_publication(local_schema, plan, job)
    done = repo.transition(
        job.job_id,
        job.owner_token,
        LocalTransition(
            job.state,
            job.stage,
            LocalJobState.SUCCEEDED,
            LocalStage.PUBLISHING,
            datetime.now(UTC),
            job.fencing_token,
            snapshot_id=snapshot,
            publication_receipt_id=receipt,
        ),
    )
    assert done.state is LocalJobState.SUCCEEDED


def test_cancel_before_publication_blocks_otherwise_valid_transition(local_schema) -> None:
    from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError

    repo = MySqlLocalJobRepository(local_schema)
    plan, job = _publishing_job(repo)
    assert repo.request_cancel(job.job_id, principal()).cancel_requested
    # Defense-in-depth fixture only: the real Task6 publisher must reject this
    # post-cancel pointer write. All other success prerequisites are now valid.
    snapshot, receipt = _insert_publication(local_schema, plan, job)
    with pytest.raises(LocalRepositoryError):
        repo.transition(
            job.job_id,
            job.owner_token,
            LocalTransition(
                job.state,
                job.stage,
                LocalJobState.SUCCEEDED,
                LocalStage.PUBLISHING,
                datetime.now(UTC),
                job.fencing_token,
                snapshot_id=snapshot,
                publication_receipt_id=receipt,
            ),
        )


def test_cancel_after_publication_preserves_confirmed_success(local_schema) -> None:
    from cardbi.local_validation.repository import MySqlLocalJobRepository
    from cardbi.local_validation.schema import local_report_pointer
    from sqlalchemy import select

    repo = MySqlLocalJobRepository(local_schema)
    plan, job = _publishing_job(repo)
    snapshot, receipt = _insert_publication(local_schema, plan, job)
    done = repo.request_cancel(job.job_id, principal())
    assert done.state is LocalJobState.SUCCEEDED and not done.cancel_requested
    assert (done.snapshot_id, done.publication_receipt_id) == (snapshot, receipt)
    with local_schema.connect() as connection:
        assert (
            connection.scalar(
                select(local_report_pointer.c.snapshot_id).where(
                    local_report_pointer.c.report_id == job.job_id
                )
            )
            == snapshot
        )


@pytest.mark.parametrize("precancel", [False, True])
def test_unknown_job_resolves_own_committed_pointer_unless_cancel_was_first(
    local_schema, precancel
) -> None:
    from cardbi.local_validation.repository import MySqlLocalJobRepository
    from cardbi.local_validation.schema import local_job, local_report_pointer
    from sqlalchemy import select

    repo = MySqlLocalJobRepository(local_schema)
    plan, job = _publishing_job(repo)
    if precancel:
        repo.request_cancel(job.job_id, principal())
    # For precancel=True only, this is a defense-in-depth synthetic pointer:
    # the real publisher must refuse it; cancellation must never be erased.
    snapshot, receipt = _insert_publication(local_schema, plan, job)
    with local_schema.begin() as connection:
        connection.execute(
            local_job.update()
            .where(local_job.c.job_id == job.job_id)
            .values(
                state="unknown",
                safe_error="COMMIT_UNKNOWN",
                snapshot_id=None,
                publication_receipt_id=None,
                owner_token=None,
                worker_id=None,
                lease_expires_at_utc=None,
            )
        )
    resolved = repo.request_cancel(job.job_id, principal())
    if precancel:
        assert resolved.state is LocalJobState.UNKNOWN and resolved.cancel_requested
        assert resolved.snapshot_id is None and resolved.publication_receipt_id is None
    else:
        assert resolved.state is LocalJobState.SUCCEEDED and not resolved.cancel_requested
        assert (resolved.snapshot_id, resolved.publication_receipt_id) == (snapshot, receipt)
    with local_schema.connect() as connection:
        assert (
            connection.scalar(
                select(local_report_pointer.c.snapshot_id).where(
                    local_report_pointer.c.report_id == job.job_id
                )
            )
            == snapshot
        )


def test_queued_cancel_never_allocates_attempts(local_schema) -> None:
    from cardbi.local_validation.repository import MySqlLocalJobRepository
    from cardbi.local_validation.schema import local_source_attempt
    from sqlalchemy import select, func

    repo = MySqlLocalJobRepository(local_schema)
    plan = repo.save_plan(synthetic_plan())
    queued = repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "queued-cancel")
    assert all(unit.attempt is None for unit in queued.units)
    assert repo.request_cancel(queued.job_id, principal()).state is LocalJobState.CANCELLED
    assert repo.claim("worker", datetime.now(UTC)) is None
    with local_schema.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(local_source_attempt)) == 0


def test_claim_ack_loss_cannot_return_replacement_same_worker_token(
    local_schema, monkeypatch
) -> None:
    from contextlib import contextmanager
    from sqlalchemy.exc import OperationalError
    from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError

    repo = MySqlLocalJobRepository(local_schema)
    plan = repo.save_plan(synthetic_plan())
    queued = repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "claim-ack-replacement")
    now = datetime.now(UTC)
    original = local_schema.begin
    replaced = []

    @contextmanager
    def lose_ack_after_replacement():
        with original() as connection:
            yield connection
        if not replaced:
            replaced.append(None)
            replaced[0] = MySqlLocalJobRepository(local_schema).claim(
                "same-worker", now + timedelta(seconds=31)
            )
            raise OperationalError("synthetic lost ack", {}, Exception(2013, "synthetic"))

    monkeypatch.setattr(local_schema, "begin", lose_ack_after_replacement)
    with pytest.raises(LocalRepositoryError) as error:
        repo.claim("same-worker", now)
    assert error.value.code.value == "COMMIT_UNKNOWN"
    assert replaced[0].fencing_token == 2
    assert repo.inspect_job(queued.job_id, principal()).owner_token == replaced[0].owner_token


def test_cancel_and_reservation_race_never_resumes_after_cancel(local_schema) -> None:
    from threading import Barrier
    from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError
    from cardbi.local_validation.contracts import LocalLaunchEvent, LocalLaunchKind
    from cardbi.local_validation.schema import local_launch_event
    from sqlalchemy import select, func

    repo = MySqlLocalJobRepository(local_schema)
    plan = repo.save_plan(synthetic_plan())
    repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "cancel-reserve-race")
    job = repo.claim("worker", datetime.now(UTC))
    attempt = job.units[0].attempt
    barrier = Barrier(2)

    def cancel():
        barrier.wait()
        return repo.request_cancel(job.job_id, principal())

    def reserve():
        barrier.wait()
        try:
            return repo.reserve_launch(attempt.attempt_id, job.owner_token)
        except LocalRepositoryError as error:
            assert error.code.value == "CANCELLED"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        cancelled, reserved = pool.submit(cancel), pool.submit(reserve)
        assert cancelled.result().cancel_requested
        reserved.result()
    with pytest.raises(LocalRepositoryError):
        repo.record_launch(
            attempt.attempt_id,
            job.owner_token,
            LocalLaunchEvent(
                "race-contained",
                attempt.attempt_id,
                LocalLaunchKind.CONTAINED,
                datetime.now(UTC),
                "f" * 64,
                "e" * 64,
            ),
        )
    with local_schema.connect() as connection:
        assert connection.scalar(
            select(func.count())
            .select_from(local_launch_event)
            .where(local_launch_event.c.attempt_id == attempt.attempt_id)
        ) in (0, 1)


def test_second_queued_job_stops_without_extra_source_budget(local_schema) -> None:
    from cardbi.local_validation.repository import MySqlLocalJobRepository
    from cardbi.local_validation.contracts import LocalErrorCode
    from cardbi.local_validation.schema import local_source_attempt
    from sqlalchemy import select, func

    repo = MySqlLocalJobRepository(local_schema)
    first, second = repo.save_plan(synthetic_plan()), repo.save_plan(synthetic_plan())
    repo.confirm_plan(first.plan_id, first.plan_sha256, principal(), "queued-one")
    queued = repo.confirm_plan(second.plan_id, second.plan_sha256, principal(), "queued-two")
    job = repo.claim("worker", datetime.now(UTC))
    repo.transition(
        job.job_id,
        job.owner_token,
        LocalTransition(
            job.state,
            job.stage,
            LocalJobState.FAILED,
            job.stage,
            datetime.now(UTC),
            job.fencing_token,
            LocalErrorCode.SOURCE_FAILED,
        ),
    )
    assert repo.claim("worker", datetime.now(UTC)) is None
    assert repo.inspect_job(queued.job_id, principal()).state is LocalJobState.FAILED
    with local_schema.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(local_source_attempt)) == 4


@pytest.mark.parametrize("errno", [1205, 1213])
def test_claim_transient_after_partial_attempt_rolls_back_and_reuses_identity(
    local_schema, errno
) -> None:
    from sqlalchemy import event, select, func
    from sqlalchemy.exc import OperationalError
    from cardbi.local_validation.repository import MySqlLocalJobRepository
    from cardbi.local_validation.schema import local_source_attempt, local_event

    repo = MySqlLocalJobRepository(local_schema, sleeper=lambda _: None)
    plan = repo.save_plan(synthetic_plan())
    repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "claim-transient")
    inserted = []

    def interrupt(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO local_source_attempt"):
            inserted.append(context.compiled_parameters[0]["attempt_id"])
            if len(inserted) == 1:
                raise OperationalError(
                    "synthetic partial DML rollback", {}, Exception(errno, "synthetic")
                )

    event.listen(local_schema, "after_cursor_execute", interrupt)
    try:
        job = repo.claim("worker", datetime.now(UTC))
    finally:
        event.remove(local_schema, "after_cursor_execute", interrupt)
    assert job is not None and job.fencing_token == 1
    assert len(inserted) == 5 and inserted[0] == inserted[1]
    with local_schema.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(local_source_attempt)) == 4
        assert (
            connection.scalar(
                select(func.count())
                .select_from(local_event)
                .where(local_event.c.action == "job_claimed")
            )
            == 1
        )


def test_claim_retries_genuine_innodb_deadlock_with_destroyed_savepoint(local_schema) -> None:
    """Controller-only SQL: a reverse-lock actor forces a real 1213 victim.

    No callback injects an exception. The actor changes 64 synthetic rows so
    InnoDB chooses the small claim transaction as victim. Both sessions have
    bounded socket/lock waits; event synchronization replaces random sleeps.
    """
    from threading import Event, current_thread
    from sqlalchemy import create_engine, event, select, func
    from sqlalchemy.pool import NullPool
    from cardbi.local_validation.repository import MySqlLocalJobRepository, _source_id
    from cardbi.local_validation.schema import (
        local_source_unit,
        local_source_attempt,
        local_event,
        QUEUE_GATE_ID,
    )

    plan = synthetic_plan()
    key = plan.units[0].reuse_key.launch_key
    source_id = _source_id(key)
    weighted_ids = tuple(f"deadlock-weight-{i}" for i in range(64))
    with local_schema.begin() as connection:
        connection.execute(
            local_source_unit.insert().values(
                source_unit_id=source_id,
                mode=key.mode.value,
                source=key.source,
                institution_id=key.institution_id,
                business_date=key.business_date,
                generation=0,
            )
        )
        connection.execute(
            local_event.insert(),
            [
                dict(
                    event_id=identity,
                    actor_ref="synthetic",
                    action="deadlock_fixture",
                    object_ref="synthetic",
                    correlation_id="seed",
                    occurred_at_utc=datetime.now(UTC),
                )
                for identity in weighted_ids
            ],
        )
    ordinary = MySqlLocalJobRepository(local_schema)
    plan = ordinary.save_plan(plan)
    queued = ordinary.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "genuine-deadlock")
    scoped = create_engine(
        local_schema.url,
        poolclass=NullPool,
        hide_parameters=True,
        connect_args={
            "init_command": "SET SESSION innodb_lock_wait_timeout=5",
            "connect_timeout": 5,
            "read_timeout": 10,
            "write_timeout": 10,
        },
    )
    gate_locked = Event()
    server_errors = []

    def observe_gate(connection, cursor, statement, parameters, context, executemany):
        if (
            current_thread().name.startswith("task2-real-deadlock")
            and "local_event" in statement
            and "FOR UPDATE" in statement
        ):
            gate_locked.set()

    def observe_error(context):
        if current_thread().name.startswith("task2-real-deadlock"):
            args = getattr(context.original_exception, "args", ())
            if args and type(args[0]) is int:
                server_errors.append(args[0])

    event.listen(scoped, "after_cursor_execute", observe_gate)
    event.listen(scoped, "handle_error", observe_error)
    try:
        with scoped.connect() as actor:
            assert actor.exec_driver_sql("SELECT @@innodb_deadlock_detect").scalar_one() == 1, (
                "PREREQUISITE: InnoDB deadlock detection enabled"
            )
            actor.commit()
            transaction = actor.begin()
            try:
                # Exact PK updates prevent an optimizer-selected range/full
                # scan from accidentally locking the queue gate too early.
                for identity in weighted_ids:
                    actor.execute(
                        local_event.update()
                        .where(local_event.c.event_id == identity)
                        .values(correlation_id="held")
                    )
                actor.execute(
                    select(local_source_unit.c.source_unit_id)
                    .where(local_source_unit.c.source_unit_id == source_id)
                    .with_for_update()
                ).one()
                with ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="task2-real-deadlock"
                ) as pool:
                    claim = pool.submit(
                        MySqlLocalJobRepository(scoped).claim, "worker", datetime.now(UTC)
                    )
                    try:
                        assert gate_locked.wait(timeout=5), (
                            "claim did not acquire queue gate within deadline"
                        )
                        # Test-only reverse order: source row, then queue gate.
                        # Production always locks the queue gate first.
                        actor.execute(
                            select(local_event.c.event_id)
                            .where(local_event.c.event_id == QUEUE_GATE_ID)
                            .with_for_update()
                        ).one()
                        transaction.commit()
                    finally:
                        if transaction.is_active:
                            transaction.rollback()
                    job = claim.result(timeout=20)
            finally:
                if transaction.is_active:
                    transaction.rollback()
        assert 1213 in server_errors and 1305 not in server_errors
        assert job is not None and job.job_id == queued.job_id and job.fencing_token == 1
        with local_schema.connect() as connection:
            assert connection.scalar(select(func.count()).select_from(local_source_attempt)) == len(
                plan.units
            )
            assert (
                connection.scalar(
                    select(func.count())
                    .select_from(local_event)
                    .where(local_event.c.action == "job_claimed")
                )
                == 1
            )
    finally:
        event.remove(scoped, "after_cursor_execute", observe_gate)
        event.remove(scoped, "handle_error", observe_error)
        scoped.dispose()
