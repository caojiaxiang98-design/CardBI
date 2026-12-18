"""Single-launch budget, durable recovery and logical-key tombstones."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import importlib.util

import pytest

from cardbi.local_validation.contracts import (
    LocalLaunchEvent,
    LocalLaunchKind,
    LocalAttemptState,
    LocalJobState,
    LocalStage,
)
from tests.helpers.local_validation import principal
from tests.integration.local_validation.conftest import synthetic_plan


def test_launch_pure_rejects_resume_without_containment() -> None:
    assert importlib.util.find_spec("cardbi.local_validation.repository") is not None
    from cardbi.local_validation.repository import _event_state, LocalRepositoryError

    event = LocalLaunchEvent(
        "e",
        "a",
        LocalLaunchKind.RESUMED,
        datetime.now(UTC),
        "a" * 64,
        process_identity_sha256="b" * 64,
    )
    with pytest.raises(LocalRepositoryError):
        _event_state(LocalAttemptState.LAUNCH_RESERVED, event)
    assert _event_state(LocalAttemptState.CHILD_CONTAINED, event) is LocalAttemptState.LAUNCHED


@pytest.mark.parametrize(
    "kind,state",
    [
        (LocalLaunchKind.CONTAINED, LocalAttemptState.LAUNCH_RESERVED),
        (LocalLaunchKind.RESUMED, LocalAttemptState.CHILD_CONTAINED),
    ],
)
def test_launch_pure_cannot_smuggle_cleanup_into_process_events(kind, state) -> None:
    from cardbi.local_validation.contracts import LocalCleanupProof
    from cardbi.local_validation.repository import _event_state, LocalRepositoryError

    now = datetime.now(UTC)
    event = LocalLaunchEvent(
        "event",
        "attempt",
        kind,
        now,
        "a" * 64,
        "c" * 64,
        LocalCleanupProof("attempt", now, 0, True, True, "b" * 64),
    )
    with pytest.raises(LocalRepositoryError):
        _event_state(state, event)


@pytest.mark.parametrize("count", [None, 0, 1])
def test_cleanup_pure_lifecycle_is_closed_even_before_first_child(count) -> None:
    from cardbi.local_validation.contracts import LocalAttempt, LocalCleanupProof
    from cardbi.local_validation.repository import _validate_event_order, LocalRepositoryError

    plan = synthetic_plan()
    now = datetime.now(UTC)
    proof = LocalCleanupProof("attempt", now, count, count == 0, True, "f" * 64)
    attempt = LocalAttempt(
        "attempt",
        "job",
        plan.units[0].reuse_key,
        1,
        LocalAttemptState.LAUNCH_RESERVED,
        1800,
        plan.actor_ref,
        now - timedelta(seconds=5),
        reserved_at_utc=now - timedelta(seconds=4),
        cleanup=proof,
    )
    contained = LocalLaunchEvent(
        "contained",
        "attempt",
        LocalLaunchKind.CONTAINED,
        now + timedelta(seconds=1),
        "e" * 64,
        "d" * 64,
    )
    with pytest.raises(LocalRepositoryError):
        _validate_event_order(attempt, contained, now, now + timedelta(seconds=2))


def test_cleanup_pure_none_roundtrips_without_becoming_zero() -> None:
    from cardbi.local_validation.contracts import LocalCleanupProof
    from cardbi.local_validation.repository import (
        _cleanup_values,
        _cleanup,
        _validate_closing_proof,
        LocalRepositoryError,
    )

    now = datetime.now(UTC)
    proof = LocalCleanupProof("attempt", now, None, True, True, "e" * 64)
    assert _cleanup(_cleanup_values(proof), "attempt") == proof
    with pytest.raises(LocalRepositoryError):
        _validate_closing_proof("attempt", proof, now - timedelta(seconds=1), now)


@pytest.mark.parametrize(
    "mutation",
    [
        "future",
        "old",
        "foreign",
        "count_none",
        "count_one",
        "no_containment",
        "actor",
        "scope",
        "role",
        "live",
        "unit_scope",
    ],
)
def test_reconcile_pure_checks_proof_order_scope_and_admin(mutation) -> None:
    from cardbi.contracts.access import ApplicationRole
    from cardbi.local_validation.contracts import LocalAttempt, LocalCleanupProof, LocalJob
    from cardbi.local_validation.repository import _validate_reconciliation, LocalRepositoryError

    plan = synthetic_plan()
    now = datetime.now(UTC)
    last = now - timedelta(seconds=2)
    job = LocalJob(
        "job",
        plan.plan_id,
        plan.actor_ref,
        plan.request,
        plan.policy,
        LocalJobState.UNKNOWN,
        LocalStage.COLLECTING,
        (),
        now - timedelta(seconds=40),
    )
    attempt = LocalAttempt(
        "attempt",
        "job",
        plan.units[0].reuse_key,
        1,
        LocalAttemptState.UNKNOWN,
        1800,
        plan.actor_ref,
        job.created_at_utc,
        reserved_at_utc=last,
    )
    proof = LocalCleanupProof("attempt", now - timedelta(seconds=1), 0, True, True, "d" * 64)
    actor = principal()
    _validate_reconciliation(job, attempt, proof, actor, last, now)
    if mutation == "future":
        proof = replace(proof, checked_at_utc=now + timedelta(seconds=1))
    if mutation == "old":
        proof = replace(proof, checked_at_utc=last)
    if mutation == "foreign":
        proof = replace(proof, attempt_id="other")
    if mutation == "count_none":
        proof = replace(proof, active_process_count=None)
    if mutation == "count_one":
        proof = replace(proof, active_process_count=1)
    if mutation == "no_containment":
        proof = replace(proof, containment_verified=False)
    if mutation == "actor":
        actor = replace(actor, actor_ref="other")
    if mutation == "scope":
        actor = replace(actor, institution_ids=("101590000109",))
    if mutation == "role":
        actor = replace(actor, role=ApplicationRole.ANALYST)
    if mutation == "live":
        job = replace(
            job, state=LocalJobState.RUNNING, lease_expires_at_utc=now + timedelta(seconds=30)
        )
    if mutation == "unit_scope":
        attempt = replace(
            attempt,
            reuse_key=replace(
                attempt.reuse_key,
                launch_key=replace(
                    attempt.reuse_key.launch_key, business_date=now.date() - timedelta(days=10)
                ),
            ),
        )
    with pytest.raises(LocalRepositoryError):
        _validate_reconciliation(job, attempt, proof, actor, last, now)


@pytest.mark.parametrize(
    "field",
    [
        "binding_generation",
        "artifact_sha256",
        "capability_sha256",
        "parser_version",
        "dedup_version",
    ],
)
def test_launch_pure_identity_excludes_reuse_generations(field) -> None:
    from cardbi.local_validation.repository import _source_id

    reuse = synthetic_plan().units[0].reuse_key
    changed = replace(reuse, **{field: "e" * 64 if field.endswith("sha256") else "changed"})
    assert _source_id(changed.launch_key) == _source_id(reuse.launch_key)


@pytest.mark.parametrize(
    "count,contained,want",
    [(0, True, "launched"), (1, True, "unknown"), (0, False, "unknown"), (None, True, "unknown")],
)
def test_cleanup_pure_never_invents_success(count, contained, want) -> None:
    from cardbi.local_validation.contracts import LocalCleanupProof
    from cardbi.local_validation.repository import _event_state

    now = datetime.now(UTC)
    event = LocalLaunchEvent(
        "event",
        "attempt",
        LocalLaunchKind.CLEANUP,
        now,
        "a" * 64,
        cleanup=LocalCleanupProof("attempt", now, count, contained, True, "b" * 64),
    )
    assert _event_state(LocalAttemptState.LAUNCHED, event).value == want


def test_retry_pure_requires_prior_and_remote_risk_acceptance() -> None:
    from cardbi.local_validation.contracts import (
        LocalAttempt,
        LocalCleanupProof,
        LocalRetryConfirmation,
        LocalRetryReason,
    )
    from cardbi.local_validation.repository import _validate_retry, LocalRepositoryError

    plan = synthetic_plan()
    now = datetime.now(UTC)
    cleanup = LocalCleanupProof("prior", now, 0, True, True, "b" * 64)
    prior = LocalAttempt(
        "prior",
        "prior-job",
        plan.units[0].reuse_key,
        1,
        LocalAttemptState.UNKNOWN,
        1800,
        plan.actor_ref,
        now - timedelta(seconds=60),
        reserved_at_utc=now - timedelta(seconds=50),
        cleanup=cleanup,
    )
    ticket = LocalRetryConfirmation(
        "ticket",
        "prior",
        plan.plan_id,
        plan.actor_ref,
        LocalRetryReason.OPERATOR_REVIEWED,
        cleanup,
        False,
        now + timedelta(minutes=5),
    )
    with pytest.raises(LocalRepositoryError):
        _validate_retry(ticket, prior, plan, now)
    _validate_retry(replace(ticket, remote_risk_accepted=True), prior, plan, now)
    for bad in (
        replace(ticket, prior_attempt_id="other", remote_risk_accepted=True),
        replace(ticket, plan_id="other", remote_risk_accepted=True),
        replace(ticket, expires_at_utc=now, remote_risk_accepted=True),
    ):
        with pytest.raises(LocalRepositoryError):
            _validate_retry(bad, prior, plan, now)


def test_reserved_ack_loss_returns_same_single_budget(local_schema, monkeypatch) -> None:
    from contextlib import contextmanager
    from sqlalchemy import select, func
    from sqlalchemy.exc import OperationalError
    from cardbi.local_validation.schema import local_launch_event
    from cardbi.local_validation.repository import MySqlLocalJobRepository

    repo = MySqlLocalJobRepository(local_schema)
    plan = repo.save_plan(synthetic_plan())
    repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "reservation-ack")
    job = repo.claim("worker", datetime.now(UTC))
    attempt = job.units[0].attempt
    original = local_schema.begin

    @contextmanager
    def lose_ack():
        with original() as connection:
            yield connection
        raise OperationalError("synthetic lost acknowledgement", {}, Exception("synthetic"))

    monkeypatch.setattr(local_schema, "begin", lose_ack)
    first = repo.reserve_launch(attempt.attempt_id, job.owner_token)
    monkeypatch.setattr(local_schema, "begin", original)
    assert repo.reserve_launch(attempt.attempt_id, job.owner_token) == first
    with local_schema.connect() as connection:
        assert (
            connection.scalar(
                select(func.count())
                .select_from(local_launch_event)
                .where(local_launch_event.c.attempt_id == first.attempt_id)
            )
            == 1
        )


def test_reserved_budget_is_unique_and_expiry_never_relaunches(local_schema) -> None:
    from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError

    repo = MySqlLocalJobRepository(local_schema)
    plan = repo.save_plan(synthetic_plan())
    repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "launch-key")
    now = datetime.now(UTC)
    job = repo.claim("worker", now)
    attempt = job.units[0].attempt
    reserved = repo.reserve_launch(attempt.attempt_id, job.owner_token)
    assert reserved.state is LocalAttemptState.LAUNCH_RESERVED
    assert repo.reserve_launch(attempt.attempt_id, job.owner_token) == reserved
    assert repo.claim("next-worker", now + timedelta(seconds=31)) is None
    locked = repo.inspect_job(job.job_id, principal())
    assert locked.state.value == "unknown"
    other = synthetic_plan()
    other = replace(
        other,
        binding_generation="different-binding",
        artifact_sha256="e" * 64,
        units=tuple(
            replace(
                unit,
                reuse_key=replace(
                    unit.reuse_key, binding_generation="different-binding", artifact_sha256="e" * 64
                ),
            )
            for unit in other.units
        ),
    )
    repo.save_plan(other)
    with pytest.raises(LocalRepositoryError):
        repo.confirm_plan(other.plan_id, other.plan_sha256, principal(), "changed-binding")


def test_database_rejects_second_active_attempt(local_schema) -> None:
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError
    from cardbi.local_validation.repository import MySqlLocalJobRepository
    from cardbi.local_validation.schema import local_source_attempt

    repo = MySqlLocalJobRepository(local_schema)
    plan = repo.save_plan(synthetic_plan())
    repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "active-constraint")
    job = repo.claim("worker", datetime.now(UTC))
    with local_schema.connect() as connection:
        row = dict(
            connection.execute(
                select(local_source_attempt).where(
                    local_source_attempt.c.attempt_id == job.units[0].attempt.attempt_id
                )
            )
            .mappings()
            .one()
        )
        row.update(attempt_id="synthetic-conflicting-attempt", ordinal=2)
        with pytest.raises(IntegrityError) as error:
            connection.execute(local_source_attempt.insert().values(**row))
        assert error.value.orig.args[0] == 1062
        connection.rollback()


def test_failed_unit_retry_requires_consumed_prior_ticket(local_schema) -> None:
    from cardbi.local_validation.contracts import (
        LocalCleanupProof,
        LocalRetryConfirmation,
        LocalRetryReason,
        LocalTransition,
        LocalJobState,
        LocalStage,
        LocalErrorCode,
    )
    from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError

    repo = MySqlLocalJobRepository(local_schema)
    plan = repo.save_plan(synthetic_plan())
    repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "before-retry")
    job = repo.claim("worker", datetime.now(UTC))
    prior = repo.reserve_launch(job.units[0].attempt.attempt_id, job.owner_token)
    now = datetime.now(UTC)
    cleanup = LocalCleanupProof(prior.attempt_id, now, 0, True, True, "f" * 64)
    repo.record_launch(
        prior.attempt_id,
        job.owner_token,
        LocalLaunchEvent(
            "synthetic-cleanup",
            prior.attempt_id,
            LocalLaunchKind.CLEANUP,
            now,
            "e" * 64,
            cleanup=cleanup,
        ),
    )
    repo.transition(
        job.job_id,
        job.owner_token,
        LocalTransition(
            LocalJobState.RUNNING,
            LocalStage.PREFLIGHT,
            LocalJobState.FAILED,
            LocalStage.PREFLIGHT,
            datetime.now(UTC),
            job.fencing_token,
            LocalErrorCode.SOURCE_FAILED,
        ),
    )
    retry = synthetic_plan()
    ticket = LocalRetryConfirmation(
        "synthetic-ticket",
        prior.attempt_id,
        retry.plan_id,
        retry.actor_ref,
        LocalRetryReason.OPERATOR_REVIEWED,
        cleanup,
        True,
        datetime.now(UTC) + timedelta(minutes=5),
    )
    retry = replace(
        retry,
        units=(replace(retry.units[0], prior_attempt_id=prior.attempt_id), *retry.units[1:]),
        retry_confirmations=(ticket,),
    )
    repo.save_plan(retry)
    queued_retry = repo.confirm_plan(
        retry.plan_id, retry.plan_sha256, principal(), "approved-retry"
    )
    assert (
        repo.confirm_plan(retry.plan_id, retry.plan_sha256, principal(), "approved-retry")
        == queued_retry
    )
    retried = repo.claim("retry-worker", datetime.now(UTC))
    assert retried.units[0].attempt.ordinal == 2
    assert retried.units[0].attempt.retry_confirmation.ticket_id == "synthetic-ticket"
    another = repo.save_plan(synthetic_plan())
    with pytest.raises(LocalRepositoryError):
        repo.confirm_plan(another.plan_id, another.plan_sha256, principal(), "no-second-active")


def test_closing_cleanup_rejects_later_child_and_stale_proof_cannot_unlock(local_schema) -> None:
    from cardbi.local_validation.contracts import LocalCleanupProof, LocalTransition, LocalErrorCode
    from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError
    from cardbi.local_validation.schema import (
        local_launch_event,
        local_source_attempt,
        local_source_unit,
    )
    from sqlalchemy import select

    repo = MySqlLocalJobRepository(local_schema)
    plan = repo.save_plan(synthetic_plan())
    repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "closed-lifecycle")
    job = repo.claim("worker", datetime.now(UTC))
    attempt = repo.reserve_launch(job.units[0].attempt.attempt_id, job.owner_token)
    now = datetime.now(UTC)
    proof = LocalCleanupProof(attempt.attempt_id, now, 0, True, True, "f" * 64)
    repo.record_launch(
        attempt.attempt_id,
        job.owner_token,
        LocalLaunchEvent(
            "closing", attempt.attempt_id, LocalLaunchKind.CLEANUP, now, "e" * 64, cleanup=proof
        ),
    )
    for kind in (LocalLaunchKind.CONTAINED, LocalLaunchKind.RESUMED):
        with pytest.raises(LocalRepositoryError):
            repo.record_launch(
                attempt.attempt_id,
                job.owner_token,
                LocalLaunchEvent(
                    "bad-" + kind.value,
                    attempt.attempt_id,
                    kind,
                    datetime.now(UTC),
                    "d" * 64,
                    "c" * 64,
                ),
            )
    # Corrupted-history defense fixture: even if a later launch event appears,
    # the older zero-process proof cannot clear a newer lifecycle's latch.
    with local_schema.begin() as connection:
        connection.execute(
            local_launch_event.insert().values(
                event_id="late-child",
                attempt_id=attempt.attempt_id,
                kind="contained",
                occurred_at_utc=datetime.now(UTC),
                evidence_sha256="b" * 64,
                process_identity_sha256="c" * 64,
            )
        )
        connection.execute(
            local_source_attempt.update()
            .where(local_source_attempt.c.attempt_id == attempt.attempt_id)
            .values(state="launched")
        )
    with pytest.raises(LocalRepositoryError) as error:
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
    assert error.value.code.value == "CLEANUP_UNKNOWN"
    with local_schema.connect() as connection:
        assert (
            connection.scalar(
                select(local_source_unit.c.active_attempt_id).where(
                    local_source_unit.c.active_attempt_id == attempt.attempt_id
                )
            )
            == attempt.attempt_id
        )


def test_admin_reconciles_unknown_without_stale_owner_or_new_budget(local_schema) -> None:
    from cardbi.local_validation.contracts import LocalCleanupProof
    from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError
    from cardbi.local_validation.schema import local_launch_event, local_event, local_source_unit
    from sqlalchemy import select, func

    repo = MySqlLocalJobRepository(local_schema)
    plan = repo.save_plan(synthetic_plan())
    repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "unknown-reconcile")
    now = datetime.now(UTC)
    job = repo.claim("worker", now)
    attempt = repo.reserve_launch(job.units[0].attempt.attempt_id, job.owner_token)
    checked = datetime.now(UTC)
    unknown = LocalCleanupProof(attempt.attempt_id, checked, None, False, True, "a" * 64)
    repo.record_launch(
        attempt.attempt_id,
        job.owner_token,
        LocalLaunchEvent(
            "inconclusive",
            attempt.attempt_id,
            LocalLaunchKind.CLEANUP,
            checked,
            "b" * 64,
            cleanup=unknown,
        ),
    )
    assert repo.claim("other", now + timedelta(seconds=31)) is None
    with pytest.raises(LocalRepositoryError):
        repo.reconcile_attempt(attempt.attempt_id, unknown, principal())
    closing = LocalCleanupProof(attempt.attempt_id, datetime.now(UTC), 0, True, True, "c" * 64)
    reconciled = repo.reconcile_attempt(attempt.attempt_id, closing, principal())
    assert reconciled.state is LocalAttemptState.UNKNOWN
    assert reconciled.cleanup == closing and reconciled.cleanup.remote_effect_unknown
    assert repo.reconcile_attempt(attempt.attempt_id, closing, principal()) == reconciled
    with pytest.raises(LocalRepositoryError):
        repo.reconcile_attempt(
            attempt.attempt_id, replace(closing, evidence_sha256="d" * 64), principal()
        )
    with pytest.raises(LocalRepositoryError):
        repo.record_launch(
            attempt.attempt_id,
            job.owner_token,
            LocalLaunchEvent(
                "stale-owner",
                attempt.attempt_id,
                LocalLaunchKind.CONTAINED,
                datetime.now(UTC),
                "e" * 64,
                "f" * 64,
            ),
        )
    with local_schema.connect() as connection:
        assert (
            connection.scalar(
                select(local_source_unit.c.active_attempt_id).where(
                    local_source_unit.c.source_unit_id
                    == connection.scalar(
                        select(local_source_unit.c.source_unit_id).where(
                            local_source_unit.c.institution_id
                            == attempt.reuse_key.launch_key.institution_id,
                            local_source_unit.c.business_date
                            == attempt.reuse_key.launch_key.business_date,
                        )
                    )
                )
            )
            is None
        )
        assert (
            connection.scalar(
                select(func.count())
                .select_from(local_event)
                .where(local_event.c.action == "attempt_reconciled")
            )
            == 1
        )
        original = (
            connection.execute(
                select(local_launch_event).where(local_launch_event.c.event_id == "inconclusive")
            )
            .mappings()
            .one()
        )
        assert original["cleanup_active_process_count"] is None
    other = repo.save_plan(synthetic_plan())
    with pytest.raises(LocalRepositoryError):
        repo.confirm_plan(other.plan_id, other.plan_sha256, principal(), "no-implicit-retry")
