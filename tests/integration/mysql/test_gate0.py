"""Unknown-only adjudication and durable launch permission on actual MySQL."""

from dataclasses import replace
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event

import pytest

from cardbi.connector.smartbi.ledger import LeaseLostError, SourceEffectState
from cardbi.connector.smartbi.launch import LaunchIdentity
from cardbi.connector.smartbi.operator import SourceEffectResolutionOperator
from cardbi.persistence.errors import SafePersistenceError
from tests.integration.mysql.test_extraction_ledger import NOW, IDENTITY, _repo, _effect_evidence


def test_expiry_transitions_active_to_unknown_without_releasing(mysql_engine, migrated_schema):
    repo = _repo(mysql_engine)
    lease = repo.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=20), NOW)
    attempt = repo.start_attempt(lease, "gate0-expiry", NOW)
    repo.mark_source_effect_active(lease, attempt, NOW)
    operator = SourceEffectResolutionOperator(mysql_engine)
    with pytest.raises(SafePersistenceError):
        operator.record(_effect_evidence(lease, attempt), NOW + timedelta(seconds=22))
    assert (
        repo.acquire_unit(IDENTITY, "worker-b", timedelta(seconds=20), NOW + timedelta(seconds=19))
        is None
    )
    assert repo.inspect_source_effect(attempt) is SourceEffectState.ACTIVE
    assert (
        repo.acquire_unit(IDENTITY, "worker-b", timedelta(seconds=20), NOW + timedelta(seconds=20))
        is None
    )
    assert repo.inspect_source_effect(attempt) is SourceEffectState.UNKNOWN
    with mysql_engine.connect() as connection:
        assert connection.exec_driver_sql(
            "SELECT source_effect_unknown_at_utc,source_effect_generation FROM smartbi_extraction_attempt WHERE attempt_id=%s",
            (attempt,),
        ).one() == ((NOW + timedelta(seconds=20)).replace(tzinfo=None), 1)
    with pytest.raises(SafePersistenceError):
        operator.record(
            replace(_effect_evidence(lease, attempt), observed_at_utc=NOW + timedelta(seconds=19)),
            NOW + timedelta(seconds=22),
        )
    operator.record(_effect_evidence(lease, attempt), NOW + timedelta(seconds=22))
    assert (
        repo.acquire_unit(IDENTITY, "worker-b", timedelta(seconds=20), NOW + timedelta(seconds=23))
        is not None
    )


@pytest.mark.parametrize("invalid", ["expired", "generation", "unknown", "fence"])
def test_final_launch_gate_rejects_invalid_permission(mysql_engine, migrated_schema, invalid):
    repo = _repo(mysql_engine)
    lease = repo.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=20), NOW)
    attempt = repo.start_attempt(lease, "gate0-launch", NOW)
    generation = repo.mark_source_effect_active(lease, attempt, NOW)
    now = NOW
    if invalid == "expired":
        now += timedelta(seconds=20)
    elif invalid == "generation":
        generation = 999
    elif invalid == "unknown":
        repo.mark_source_effect_unknown(lease, attempt, NOW)
    else:
        lease = replace(lease, fencing_token=lease.fencing_token + 1)
    with pytest.raises(LeaseLostError):
        with repo.source_launch_guard(lease, attempt, generation, lambda: now):
            pytest.fail("invalid permission reached launch")


def test_launch_lock_serializes_expired_recovery(mysql_engine, migrated_schema):
    repo = _repo(mysql_engine)
    lease = repo.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=20), NOW)
    attempt = repo.start_attempt(lease, "gate0-serialization", NOW)
    generation = repo.mark_source_effect_active(lease, attempt, NOW)
    entered, release = Event(), Event()

    def launch():
        with repo.source_launch_guard(lease, attempt, generation, lambda: NOW) as record:
            entered.set()
            assert release.wait(10)
            record(LaunchIdentity("a" * 32, 12345))

    with ThreadPoolExecutor(max_workers=2) as pool:
        launching = pool.submit(launch)
        assert entered.wait(5)
        recovering = pool.submit(
            repo.acquire_unit,
            IDENTITY,
            "worker-b",
            timedelta(seconds=20),
            NOW + timedelta(seconds=21),
        )
        try:
            with pytest.raises(TimeoutError):
                recovering.result(0.2)
        finally:
            release.set()
        launching.result(5)
        assert recovering.result(5) is None
    assert repo.inspect_source_effect(attempt) is SourceEffectState.UNKNOWN


@pytest.mark.parametrize("observation", [None, NOW, NOW + timedelta(days=36500)])
def test_procedure_rejects_missing_early_and_future_observation(
    mysql_engine, migrated_schema, observation
):
    from sqlalchemy.exc import DBAPIError

    repo = _repo(mysql_engine)
    lease = repo.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=20), NOW)
    attempt = repo.start_attempt(lease, "gate0-observation", NOW)
    repo.mark_source_effect_active(lease, attempt, NOW)
    repo.mark_source_effect_unknown(lease, attempt, NOW + timedelta(seconds=1))
    observed = None if observation is None else observation.replace(tzinfo=None)
    created = max(NOW + timedelta(seconds=2), observation or NOW).replace(tzinfo=None)
    with mysql_engine.begin() as connection:
        with pytest.raises(DBAPIError):
            connection.exec_driver_sql(
                "CALL record_smartbi_source_effect_resolution (%s,%s,1,'card_order2.v1','inst-001','2026-09-23','gate0.operator','urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614174098',%s,%s,'process_absence_verified',%s)",
                (attempt, lease.unit_id, "a" * 64, observed, created),
            )
    assert (
        repo.acquire_unit(IDENTITY, "worker-b", timedelta(seconds=20), NOW + timedelta(seconds=21))
        is None
    )


def test_upgrade_installed05_retires_unsafe_audit(
    mysql_admin_connection, alembic_upgrade_test, alembic_downgrade_test
):
    alembic_upgrade_test("20261007_05")
    connection = mysql_admin_connection
    connection.exec_driver_sql(
        "INSERT INTO smartbi_extraction_unit (source_resource_id,institution_id,business_date,status,fencing_token,created_at_utc,updated_at_utc) VALUES ('card_order2.v1','inst-001','2026-09-23','running',1,%s,%s)",
        (NOW.replace(tzinfo=None), NOW.replace(tzinfo=None)),
    )
    unit = connection.exec_driver_sql("SELECT LAST_INSERT_ID()").scalar_one()
    connection.exec_driver_sql(
        "INSERT INTO smartbi_extraction_attempt (unit_id,run_id,fencing_token,status,started_at_utc,source_effect_state,source_effect_generation,source_effect_started_at_utc) VALUES (%s,'old05-active',1,'running',%s,'active',1,%s)",
        (unit, NOW.replace(tzinfo=None), NOW.replace(tzinfo=None)),
    )
    attempt = connection.exec_driver_sql("SELECT LAST_INSERT_ID()").scalar_one()
    connection.exec_driver_sql(
        "CALL record_smartbi_source_effect_resolution (%s,%s,1,'card_order2.v1','inst-001','2026-09-23','gate0.operator','urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614174098',%s,%s,'process_absence_verified',%s)",
        (attempt, unit, "a" * 64, NOW.replace(tzinfo=None), NOW.replace(tzinfo=None)),
    )
    connection.commit()
    alembic_upgrade_test("head")
    assert connection.exec_driver_sql(
        "SELECT source_effect_state,source_effect_generation,source_effect_unknown_at_utc IS NOT NULL FROM smartbi_extraction_attempt"
    ).one() == ("unknown", 2, 1)
    assert (
        connection.exec_driver_sql(
            "SELECT source_effect_generation FROM smartbi_source_effect_resolution"
        ).scalar_one()
        == 1
    )
    connection.commit()
    assert (
        _repo(connection.engine).acquire_unit(
            IDENTITY, "worker-b", timedelta(seconds=20), NOW + timedelta(days=30)
        )
        is None
    )
    with pytest.raises(RuntimeError, match="Durable source evidence exists; downgrade refused"):
        alembic_downgrade_test("20261007_05")
    connection.exec_driver_sql("DELETE FROM smartbi_source_effect_resolution")
    connection.exec_driver_sql("DELETE FROM smartbi_extraction_attempt")
    connection.exec_driver_sql("DELETE FROM smartbi_extraction_unit")
    connection.commit()
    alembic_downgrade_test("20261007_05")
    alembic_upgrade_test("head")
