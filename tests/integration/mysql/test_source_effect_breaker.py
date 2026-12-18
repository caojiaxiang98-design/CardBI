"""Adversarial regressions for the Task 12 no-rerun breaker."""

from datetime import timedelta
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event

import pytest

from cardbi.connector.smartbi.ledger import RecoveryAction, _ExtractionLedgerRepository
from cardbi.connector.smartbi.operator import SourceEffectResolutionOperator
from cardbi.persistence.errors import SafePersistenceError
from tests.integration.mysql.test_extraction_ledger import (
    IDENTITY,
    NOW,
    _effect_evidence,
    _repo,
    _post_commit_disconnect_engine,
)
from sqlalchemy import event


pytestmark = pytest.mark.integration


def test_prewrite_before_source_activation_is_rejected(mysql_engine, migrated_schema):
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=20), NOW)
    attempt = repository.start_attempt(lease, "early-audit", NOW)
    with pytest.raises((ValueError, SafePersistenceError)):
        SourceEffectResolutionOperator(mysql_engine).record(
            _effect_evidence(lease, attempt), NOW + timedelta(seconds=22)
        )
    repository.mark_source_effect_active(lease, attempt, NOW + timedelta(seconds=1))
    assert (
        repository.acquire_unit(
            IDENTITY, "worker-b", timedelta(seconds=20), NOW + timedelta(seconds=30)
        )
        is None
    )


def test_upgrade_already_applied_old04_resets_every_effect(
    mysql_admin_connection, alembic_upgrade_test
):
    alembic_upgrade_test("20261007_04")
    connection = mysql_admin_connection
    connection.exec_driver_sql(
        "INSERT INTO smartbi_extraction_unit "
        "(source_resource_id,institution_id,business_date,status,fencing_token,created_at_utc,updated_at_utc) "
        "VALUES ('card_order2.v1','inst-001','2026-09-23','running',1,%s,%s)",
        (NOW.replace(tzinfo=None), NOW.replace(tzinfo=None)),
    )
    unit = connection.exec_driver_sql("SELECT LAST_INSERT_ID()").scalar_one()
    for status, state in [
        ("failed", "stopped"),
        ("extracted", "stopped"),
        ("running", "stopped"),
        ("running", "none"),
        ("running", "active"),
        ("failed", "unknown"),
    ]:
        connection.exec_driver_sql(
            "INSERT INTO smartbi_extraction_attempt "
            "(unit_id,run_id,fencing_token,status,source_effect_state,started_at_utc,"
            "source_effect_resolved_at_utc,source_effect_resolution) "
            "VALUES (%s,%s,1,%s,%s,%s,%s,'process_absence_verified')",
            (
                unit,
                status + state,
                status,
                state,
                NOW.replace(tzinfo=None),
                NOW.replace(tzinfo=None),
            ),
        )
    connection.commit()
    assert (
        connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
        == "20261007_04"
    )
    connection.commit()
    alembic_upgrade_test("head")
    rows = connection.exec_driver_sql(
        "SELECT source_effect_state,source_effect_resolution,source_effect_resolved_at_utc "
        "FROM smartbi_extraction_attempt"
    ).all()
    assert rows == [("unknown", None, None)] * 6
    repository = _ExtractionLedgerRepository(
        connection.engine, initial_checkpoint_date=IDENTITY.business_date
    )
    assert (
        repository.acquire_unit(
            IDENTITY, "new-worker", timedelta(seconds=20), NOW + timedelta(days=1)
        )
        is None
    )
    assert (
        repository.recover_unit(
            IDENTITY,
            "new-worker",
            timedelta(seconds=20),
            lambda _: pytest.fail("must not inspect RAW"),
            NOW + timedelta(days=1),
        )
        is RecoveryAction.RECOVERY_REQUIRED
    )


@pytest.mark.parametrize("state", ["none", "stopped"])
def test_operator_rejects_resolved_or_not_started_generation(mysql_engine, migrated_schema, state):
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=60), NOW)
    attempt = repository.start_attempt(lease, "state-guard", NOW)
    if state == "stopped":
        repository.mark_source_effect_active(lease, attempt, NOW + timedelta(seconds=1))
        repository.mark_source_effect_stopped(lease, attempt, NOW + timedelta(seconds=2))
    with pytest.raises((ValueError, SafePersistenceError)):
        SourceEffectResolutionOperator(mysql_engine).record(
            _effect_evidence(lease, attempt), NOW + timedelta(seconds=22)
        )


def test_generation_increments_and_stale_audit_never_releases_later_effect(
    mysql_engine, migrated_schema
):
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=60), NOW)
    attempt = repository.start_attempt(lease, "generations", NOW)
    repository.mark_source_effect_active(lease, attempt, NOW + timedelta(seconds=1))
    repository.mark_source_effect_unknown(lease, attempt, NOW + timedelta(seconds=2))
    SourceEffectResolutionOperator(mysql_engine).record(
        _effect_evidence(lease, attempt), NOW + timedelta(seconds=22)
    )
    # Model a controlled replay of the same attempt: generation must not be reused.
    with mysql_engine.begin() as connection:
        connection.exec_driver_sql(
            "UPDATE smartbi_extraction_attempt SET source_effect_state='none' WHERE attempt_id=%s",
            (attempt,),
        )
    # Equal timestamps must not substitute for the exact generation binding.
    repository.mark_source_effect_active(lease, attempt, NOW + timedelta(seconds=21))
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT source_effect_generation FROM smartbi_extraction_attempt WHERE attempt_id=%s",
                (attempt,),
            ).scalar_one()
            == 2
        )
    assert (
        repository.acquire_unit(
            IDENTITY, "worker-b", timedelta(seconds=20), NOW + timedelta(seconds=61)
        )
        is None
    )
    assert repository.inspect_recovery(IDENTITY) is RecoveryAction.RECOVERY_REQUIRED
    for generation, observed in [(1, 40), (3, 40), (2, 20)]:
        with pytest.raises((ValueError, SafePersistenceError)):
            SourceEffectResolutionOperator(mysql_engine).record(
                replace(
                    _effect_evidence(lease, attempt),
                    source_effect_generation=generation,
                    observed_at_utc=NOW + timedelta(seconds=observed),
                ),
                NOW + timedelta(seconds=62),
            )
    SourceEffectResolutionOperator(mysql_engine).record(
        replace(
            _effect_evidence(lease, attempt),
            source_effect_generation=2,
            observed_at_utc=NOW + timedelta(seconds=61),
        ),
        NOW + timedelta(seconds=62),
    )
    assert (
        repository.acquire_unit(
            IDENTITY, "worker-b", timedelta(seconds=20), NOW + timedelta(seconds=63)
        )
        is not None
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("unit_id", 999),
        ("attempt_id", 999),
        ("source_effect_generation", 2),
        ("operator_identity", "other.operator"),
        ("evidence_sha256", "a" * 64),
        ("evidence_reference", "urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614174001"),
        ("observed_at_utc", NOW),
    ],
)
def test_unknown_commit_inspection_requires_every_exact_field(
    mysql_engine, migrated_schema, field, value
):
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=60), NOW)
    attempt = repository.start_attempt(lease, "exact-audit", NOW)
    repository.mark_source_effect_active(lease, attempt, NOW + timedelta(seconds=1))
    repository.mark_source_effect_unknown(lease, attempt, NOW + timedelta(seconds=2))
    evidence = _effect_evidence(lease, attempt)
    operator = SourceEffectResolutionOperator(mysql_engine)
    created = (NOW + timedelta(seconds=22)).replace(tzinfo=None)
    operator.record(evidence, NOW + timedelta(seconds=22))
    with mysql_engine.connect() as connection:
        actor = connection.exec_driver_sql("SELECT USER()").scalar_one()
    assert operator._inspect(evidence, created, actor)
    assert not operator._inspect(replace(evidence, **{field: value}), created, actor)
    assert not operator._inspect(evidence, created, "caller-controlled@elsewhere")
    assert not operator._inspect(evidence, created + timedelta(seconds=1), actor)


def test_operator_racing_before_activation_cannot_prewrite(mysql_engine, migrated_schema):
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=60), NOW)
    attempt = repository.start_attempt(lease, "operator-race", NOW)
    entered, release = Event(), Event()

    def pause(_conn, _cursor, statement, _params, _context, _many):
        if statement.startswith("CALL record_smartbi_source_effect_resolution"):
            entered.set()
            assert release.wait(10)

    event.listen(mysql_engine, "before_cursor_execute", pause)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                SourceEffectResolutionOperator(mysql_engine).record,
                _effect_evidence(lease, attempt),
                NOW + timedelta(seconds=40),
            )
            assert entered.wait(5)
            repository.mark_source_effect_active(lease, attempt, NOW + timedelta(seconds=30))
            release.set()
            with pytest.raises((ValueError, SafePersistenceError)):
                future.result(10)
    finally:
        release.set()
        event.remove(mysql_engine, "before_cursor_execute", pause)
    assert (
        repository.acquire_unit(
            IDENTITY, "worker-b", timedelta(seconds=20), NOW + timedelta(seconds=61)
        )
        is None
    )


@pytest.mark.parametrize("field", ["unit_id", "database_actor", "source_effect_generation"])
def test_unknown_commit_mismatched_row_is_not_reported_success(
    mysql_engine, migrated_schema, field
):
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=60), NOW)
    attempt = repository.start_attempt(lease, "mismatched-commit", NOW)
    repository.mark_source_effect_active(lease, attempt, NOW + timedelta(seconds=1))
    repository.mark_source_effect_unknown(lease, attempt, NOW + timedelta(seconds=2))
    disconnected = _post_commit_disconnect_engine(mysql_engine)
    mutations = {
        "unit_id": "unit_id=unit_id+1",
        "database_actor": "database_actor='unexpected@actor'",
        "source_effect_generation": "source_effect_generation=source_effect_generation+1",
    }

    @event.listens_for(disconnected, "after_cursor_execute")
    def corrupt_row(connection, _cursor, statement, _params, _context, _many):
        if statement.startswith("CALL record_smartbi_source_effect_resolution"):
            connection.exec_driver_sql(
                "UPDATE smartbi_source_effect_resolution SET " + mutations[field]
            )

    try:
        with pytest.raises(SafePersistenceError):
            SourceEffectResolutionOperator(disconnected).record(
                _effect_evidence(lease, attempt), NOW + timedelta(seconds=22)
            )
    finally:
        disconnected.dispose()


def test_operator_waits_for_source_transaction_then_rejects_early_evidence(
    mysql_engine, migrated_schema
):
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=60), NOW)
    attempt = repository.start_attempt(lease, "lock-order-race", NOW)
    locked, release, operator_entered = Event(), Event(), Event()

    def pause(_connection, _cursor, statement, _params, _context, _many):
        if statement.startswith(
            "UPDATE smartbi_extraction_attempt SET source_effect_state='active'"
        ):
            locked.set()
            assert release.wait(10)
        if statement.startswith("CALL record_smartbi_source_effect_resolution"):
            operator_entered.set()

    event.listen(mysql_engine, "before_cursor_execute", pause)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            source = pool.submit(
                repository.mark_source_effect_active, lease, attempt, NOW + timedelta(seconds=30)
            )
            assert locked.wait(5)
            operator = pool.submit(
                SourceEffectResolutionOperator(mysql_engine).record,
                _effect_evidence(lease, attempt),
                NOW + timedelta(seconds=40),
            )
            assert operator_entered.wait(5)
            with pytest.raises(TimeoutError):
                operator.result(timeout=0.2)
            release.set()
            source.result(5)
            with pytest.raises(SafePersistenceError):
                operator.result(5)
    finally:
        release.set()
        event.remove(mysql_engine, "before_cursor_execute", pause)
    assert (
        repository.acquire_unit(
            IDENTITY, "worker-b", timedelta(seconds=20), NOW + timedelta(seconds=61)
        )
        is None
    )
