"""Executable negative role checks. Missing dedicated identities fail explicitly."""

import os
from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError


@contextmanager
def _role_engine(role):
    url = os.environ.get(f"CARDBI_LOCAL_TEST_{role}_URL")
    if not url:
        pytest.fail(f"PREREQUISITE: separately authorized dedicated {role} test identity")
    engine = create_engine(url, hide_parameters=True)
    expected_user = "cardbi_local_" + role.lower() + "_test"
    if (engine.url.host, engine.url.port, engine.url.database, engine.url.username) != (
        "127.0.0.1",
        3307,
        "cardbi_test",
        expected_user,
    ):
        engine.dispose()
        pytest.fail("Dedicated role must target the exact isolated test endpoint")
    try:
        with engine.connect() as connection:
            assert (
                connection.exec_driver_sql("SELECT CURRENT_USER()").scalar_one()
                == expected_user + "@%"
            )
        yield engine
    finally:
        engine.dispose()


def _denied(connection, statement):
    with pytest.raises(DBAPIError) as error:
        connection.execute(text(statement))
    assert error.value.orig.args[0] in (1044, 1142, 1143, 1227)
    connection.rollback()


def test_minimal_web_confirms_without_ledger_write_privileges(local_schema) -> None:
    from sqlalchemy import select, func
    from cardbi.local_validation.repository import MySqlLocalJobRepository
    from cardbi.local_validation.schema import local_source_unit, local_source_attempt
    from tests.helpers.local_validation import principal
    from tests.integration.local_validation.conftest import synthetic_plan

    with _role_engine("WEB") as engine:
        repo = MySqlLocalJobRepository(engine)
        plan = repo.save_plan(synthetic_plan())
        job = repo.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "restricted-web")
        assert all(unit.attempt is None for unit in job.units)
        with engine.connect() as connection:
            _denied(connection, "UPDATE local_source_unit SET generation=generation WHERE 1=0")
            _denied(connection, "UPDATE local_source_attempt SET state=state WHERE 1=0")
            _denied(
                connection,
                "INSERT INTO local_source_unit SELECT * FROM local_source_unit WHERE 1=0",
            )
            _denied(
                connection,
                "INSERT INTO local_source_attempt SELECT * FROM local_source_attempt WHERE 1=0",
            )
            _denied(connection, "DELETE FROM local_source_unit WHERE 1=0")
            _denied(connection, "DELETE FROM local_source_attempt WHERE 1=0")
    with local_schema.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(local_source_unit)) == 0
        assert connection.scalar(select(func.count()).select_from(local_source_attempt)) == 0


def test_worker_claims_ledger_but_cannot_ddl_or_grant(local_schema) -> None:
    from datetime import UTC, datetime
    from cardbi.local_validation.repository import MySqlLocalJobRepository
    from tests.helpers.local_validation import principal
    from tests.integration.local_validation.conftest import synthetic_plan

    ordinary = MySqlLocalJobRepository(local_schema)
    plan = ordinary.save_plan(synthetic_plan())
    ordinary.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "restricted-worker")
    with _role_engine("WORKER") as engine:
        worker = MySqlLocalJobRepository(engine)
        job = worker.claim("restricted-worker", datetime.now(UTC))
        assert job is not None and job.units[0].attempt is not None
        assert (
            worker.reserve_launch(job.units[0].attempt.attempt_id, job.owner_token).state.value
            == "launch_reserved"
        )
        with engine.connect() as connection:
            _denied(connection, "ALTER TABLE local_event COMMENT='synthetic-role-denial-probe'")
            _denied(
                connection,
                "GRANT SELECT ON cardbi_test.local_event TO 'cardbi_local_worker_test'@'%'",
            )


def test_read_role_reads_model_but_cannot_write_or_read_ledger(local_schema) -> None:
    from cardbi.local_validation.repository import MySqlLocalJobRepository
    from tests.integration.local_validation.test_job_repository import (
        _publishing_job,
        _insert_publication,
    )

    repo = MySqlLocalJobRepository(local_schema)
    plan, job = _publishing_job(repo)
    snapshot, _ = _insert_publication(local_schema, plan, job)
    with _role_engine("READ") as engine:
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text(
                        "SELECT model_json FROM local_report_snapshot WHERE snapshot_id=:snapshot"
                    ),
                    {"snapshot": snapshot},
                ).scalar_one()
                is not None
            )
            connection.rollback()
            _denied(connection, "UPDATE local_job SET state=state WHERE 1=0")
            _denied(connection, "UPDATE local_report_snapshot SET state=state WHERE 1=0")
            _denied(connection, "SELECT attempt_id FROM local_source_attempt LIMIT 0")


@pytest.mark.parametrize("role", ["WEB", "WORKER", "READ"])
def test_local_roles_cannot_write_formal_tables(local_schema, role) -> None:
    # Controller must inject dedicated test-only role URLs after separately approved setup.
    url = os.environ.get(f"CARDBI_LOCAL_TEST_{role}_URL")
    if not url:
        pytest.fail(
            f"PREREQUISITE: dedicated {role} test identity with local grants and no formal writes"
        )
    engine = create_engine(url, hide_parameters=True)
    expected_user = "cardbi_local_" + role.lower() + "_test"
    if (engine.url.host, engine.url.port, engine.url.database, engine.url.username) != (
        "127.0.0.1",
        3307,
        "cardbi_test",
        expected_user,
    ):
        engine.dispose()
        pytest.fail("Dedicated role must target the exact isolated test endpoint")
    try:
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT CURRENT_USER()")).scalar_one()
                == expected_user + "@%"
            )
            # Existing formal canary table is a setup prerequisite; no formal DDL here.
            with pytest.raises(DBAPIError) as error:
                connection.execute(text("UPDATE ingestion_batch SET status=status WHERE 1=0"))
            assert error.value.orig.args[0] in (1142, 1143)
            connection.rollback()
    finally:
        engine.dispose()
