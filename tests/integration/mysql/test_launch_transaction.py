"""Launch commit, rollback and crash recovery on the real ledger."""

from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event

import pytest
from sqlalchemy import inspect

from cardbi.connector.smartbi.ledger import RecoveryAction
from cardbi.connector.smartbi.launch import LaunchIdentity
from cardbi.connector.smartbi.operator import SourceEffectResolutionOperator
from cardbi.persistence.errors import SafePersistenceError
from tests.integration.mysql.test_extraction_ledger import IDENTITY, NOW, _repo, _effect_evidence


def test_completed_launch_migration_survives_a_later_dml_rollback(
    mysql_admin_connection, alembic_upgrade_test
):
    alembic_upgrade_test("head")
    mysql_admin_connection.exec_driver_sql("SELECT 1")
    mysql_admin_connection.rollback()
    assert (
        mysql_admin_connection.exec_driver_sql(
            "SELECT version_num FROM alembic_version"
        ).scalar_one()
        == "20261013_10"
    )


def test_launch_identity_constraint_has_a_stable_exact_name(
    mysql_admin_connection, alembic_upgrade_test
):
    alembic_upgrade_test("head")
    names = {
        constraint["name"]
        for constraint in inspect(mysql_admin_connection).get_check_constraints(
            "smartbi_extraction_attempt"
        )
    }
    assert "ck_smartbi_launch_identity" in names
    assert "ck_ck_smartbi_launch_identity" not in names


def test_launch_record_is_durable_and_blocks_crash_reacquisition(mysql_engine, migrated_schema):
    repo = _repo(mysql_engine)
    lease = repo.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=20), NOW)
    attempt = repo.start_attempt(lease, "launch-transaction", NOW)
    generation = repo.mark_source_effect_active(lease, attempt, NOW)
    with repo.source_launch_guard(lease, attempt, generation, lambda: NOW) as record:
        record(LaunchIdentity("a" * 32, 12345))
    with mysql_engine.connect() as connection:
        assert connection.exec_driver_sql(
            "SELECT source_effect_state,source_launch_id,source_launch_pid,"
            "source_launched_at_utc FROM smartbi_extraction_attempt WHERE attempt_id=%s",
            (attempt,),
        ).one() == ("launched", "a" * 32, 12345, NOW.replace(tzinfo=None))
    assert (
        repo.recover_unit(
            IDENTITY,
            "recovery",
            timedelta(seconds=20),
            lambda _path: pytest.fail("no package"),
            NOW,
        )
        is RecoveryAction.RECOVERY_REQUIRED
    )
    assert (
        repo.acquire_unit(IDENTITY, "worker-b", timedelta(seconds=20), NOW + timedelta(seconds=21))
        is None
    )
    with mysql_engine.connect() as connection:
        assert connection.exec_driver_sql(
            "SELECT source_effect_state,source_launch_id FROM smartbi_extraction_attempt WHERE attempt_id=%s",
            (attempt,),
        ).one() == ("unknown", "a" * 32)


def test_failed_child_creation_rolls_back_without_launch_record(mysql_engine, migrated_schema):
    repo = _repo(mysql_engine)
    lease = repo.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=20), NOW)
    attempt = repo.start_attempt(lease, "launch-rollback", NOW)
    generation = repo.mark_source_effect_active(lease, attempt, NOW)
    with pytest.raises(OSError, match="synthetic creation failure"):
        with repo.source_launch_guard(lease, attempt, generation, lambda: NOW):
            raise OSError("synthetic creation failure")
    with mysql_engine.connect() as connection:
        assert connection.exec_driver_sql(
            "SELECT source_effect_state,source_launch_id,source_launch_pid "
            "FROM smartbi_extraction_attempt WHERE attempt_id=%s",
            (attempt,),
        ).one() == ("active", None, None)


def test_operator_waits_for_launch_commit_then_rejects_launched_effect(
    mysql_engine, migrated_schema
):
    repo = _repo(mysql_engine)
    lease = repo.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=20), NOW)
    attempt = repo.start_attempt(lease, "launch-operator-lock", NOW)
    generation = repo.mark_source_effect_active(lease, attempt, NOW)
    entered, release, operator_started = Event(), Event(), Event()

    def launch():
        with repo.source_launch_guard(lease, attempt, generation, lambda: NOW) as record:
            record(LaunchIdentity("b" * 32, 12345))
            entered.set()
            assert release.wait(10)

    def adjudicate():
        operator_started.set()
        SourceEffectResolutionOperator(mysql_engine).record(
            _effect_evidence(lease, attempt), NOW + timedelta(seconds=22)
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        launching = pool.submit(launch)
        try:
            assert entered.wait(5)
            operator = pool.submit(adjudicate)
            assert operator_started.wait(5)
            with pytest.raises(TimeoutError):
                operator.result(0.2)
        finally:
            release.set()
        launching.result(5)
        with pytest.raises(SafePersistenceError):
            operator.result(5)
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT COUNT(*) FROM smartbi_source_effect_resolution"
            ).scalar_one()
            == 0
        )


def test_launch_migration_guards_evidence_and_round_trips(
    mysql_engine,
    migrated_schema,
    mysql_admin_connection,
    alembic_downgrade_test,
    alembic_upgrade_test,
):
    repo = _repo(mysql_engine)
    lease = repo.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=20), NOW)
    attempt = repo.start_attempt(lease, "launch-migration", NOW)
    generation = repo.mark_source_effect_active(lease, attempt, NOW)
    with repo.source_launch_guard(lease, attempt, generation, lambda: NOW) as record:
        record(LaunchIdentity("c" * 32, 12345))
    with pytest.raises(RuntimeError, match="Durable source evidence exists"):
        alembic_downgrade_test("20261007_06")
    assert repo.inspect_source_effect(attempt).value == "launched"
    mysql_admin_connection.exec_driver_sql("DELETE FROM smartbi_extraction_attempt")
    mysql_admin_connection.exec_driver_sql("DELETE FROM smartbi_extraction_unit")
    mysql_admin_connection.commit()
    alembic_downgrade_test("20261007_06")
    alembic_upgrade_test("head")
    assert (
        mysql_admin_connection.exec_driver_sql(
            "SELECT version_num FROM alembic_version"
        ).scalar_one()
        == "20261013_10"
    )


def test_missing_launch_identity_cannot_commit(mysql_engine, migrated_schema):
    from cardbi.connector.smartbi.ledger import LeaseLostError

    repo = _repo(mysql_engine)
    lease = repo.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=20), NOW)
    attempt = repo.start_attempt(lease, "launch-missing", NOW)
    generation = repo.mark_source_effect_active(lease, attempt, NOW)
    with pytest.raises(LeaseLostError):
        with repo.source_launch_guard(lease, attempt, generation, lambda: NOW):
            pass
    assert repo.inspect_source_effect(attempt).value == "active"
