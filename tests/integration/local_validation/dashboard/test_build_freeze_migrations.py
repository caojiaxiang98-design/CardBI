"""Native freeze cases, collection only until controller injects isolated l02.

No environment, engines, provisioning, grants or cleanup. Seeded relations prove
schema shape only; they are not authenticated inputs or an orchestration service.
"""

from datetime import date, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Connection, event, inspect, select
from sqlalchemy.exc import DBAPIError

from cardbi.local_validation.dashboard import schema as s
from cardbi.local_validation.schema import (
    local_metadata,
    local_version_table,
    local_input_version,
    local_source_attempt,
)
from tests.integration.local_validation.dashboard.test_migrations import (
    NOW,
    build_header,
    capture_ddl,
    invoke,
    migration,
)
from tests.integration.local_validation.test_control_migrations import seed_attempt

pytestmark = pytest.mark.integration
FREEZE_ROOT_CONNECTION: pytest.StashKey[Connection] = pytest.StashKey()
NAMES = (
    "local_dashboard_build_freeze",
    "local_dashboard_build_input",
    "local_dashboard_build_dependency",
)


@pytest.fixture
def freeze_connection(request):
    if Path(request.node.path).resolve() != Path(__file__).resolve():
        raise RuntimeError("Freeze migration capability restricted to its exact module")
    connection = request.config.stash.get(FREEZE_ROOT_CONNECTION, None)
    if connection is None:
        pytest.skip("UNRUN: controller must inject isolated root l02 capability")
    if not isinstance(connection, Connection) or connection.closed:
        raise RuntimeError("Freeze migration requires open injected Connection")
    url = connection.engine.url
    if (url.host, url.port, url.database, url.username) != (
        "127.0.0.1",
        3307,
        "cardbi_test",
        "root",
    ):
        raise RuntimeError("Freeze migration endpoint/role refused")
    if connection.dialect.name != "mysql":
        raise RuntimeError("Freeze migration requires MySQL 8.4")
    db, user, mode, version = connection.exec_driver_sql(
        "SELECT DATABASE(), CURRENT_USER(), @@SESSION.sql_mode, VERSION()"
    ).one()
    if db != "cardbi_test" or user.split("@", 1)[0] != "root" or not version.startswith("8.4."):
        raise RuntimeError("Freeze native identity refused")
    if not {"STRICT_TRANS_TABLES", "STRICT_ALL_TABLES"} & set(mode.split(",")):
        raise RuntimeError("Freeze migration requires strict mode")
    if set(inspect(connection).get_table_names()) != set(local_metadata.tables) | {
        "local_alembic_version"
    }:
        raise RuntimeError(
            "Freeze requires exact l02 baseline and absent dashboard/collection/archive"
        )
    if connection.execute(select(local_version_table.c.version_num)).scalar_one() != "20261020_l02":
        raise RuntimeError("Freeze migration baseline must be l02")
    # No shared root fixture and no finalizer that removes evidence.
    return connection


def freeze_row():
    return dict(
        build_id="synthetic-build",
        freeze_version="cardbi.dashboard-build-freeze.v1",
        request_sha256="a" * 64,
        planned_snapshot_id="b" * 64,
        payload_sha256="c" * 64,
        expected_generation=0,
        input_count=1,
        dependency_count=1,
        bucket_count=0,
        source_time_state="timezone_unconfirmed",
        cutoff_utc=NOW,
        frozen_at_utc=NOW,
        frozen_by_fence=1,
    )


def seed_build(connection):
    connection.execute(
        s.local_dashboard_build.insert().values(
            **(
                build_header()
                | {
                    "window_start": date(2026, 8, 10),
                    "window_end": date(2026, 8, 10),
                }
            )
        )
    )
    connection.execute(
        s.local_dashboard_build_institution.insert().values(
            build_id="synthetic-build", institution_id="100570000001"
        )
    )
    connection.commit()


def seed_input(connection):
    seed_attempt(connection, "synthetic-freeze-attempt")
    connection.execute(
        local_input_version.insert().values(
            input_version_id="d" * 64,
            receipt_id="synthetic-input-receipt",
            attempt_id="synthetic-freeze-attempt",
            mode="local_nonformal",
            source="card_order2.v1",
            institution_id="100570000001",
            business_date=date(2026, 8, 10),
            binding_generation="binding",
            artifact_sha256="a" * 64,
            capability_sha256="b" * 64,
            parser_version="parser",
            dedup_version="dedup",
            raw_sha256="e" * 64,
            accepted_content_sha256="f" * 64,
            member_sha256="a" * 64,
            raw_count=0,
            accepted_count=0,
            duplicate_count=0,
            conflict_count=0,
            quarantined_count=0,
            complete=True,
            committed_at_utc=NOW,
        )
    )
    connection.commit()


def input_row():
    return dict(
        build_id="synthetic-build",
        input_version_id="d" * 64,
        source="card_order2.v1",
        institution_id="100570000001",
        business_date=date(2026, 8, 10),
        receipt_id="synthetic-input-receipt",
        receipt_sha256="e" * 64,
    )


def dependency_row():
    return dict(build_id="synthetic-build", kind="synthetic", version="v1", sha256="f" * 64)


def test_native_freeze_before_candidate_and_13_table_reflection(freeze_connection):
    connection = freeze_connection
    invoke(connection)
    assert len(s.dashboard_metadata.tables) == 13
    for table in s.dashboard_metadata.sorted_tables:
        migration()._assert_table(connection, table)
    seed_build(connection)
    connection.execute(s.local_dashboard_build_freeze.insert().values(**freeze_row()))
    connection.commit()
    assert connection.execute(select(s.local_dashboard_dataset)).first() is None
    assert connection.execute(select(s.local_dashboard_build.c.snapshot_id)).scalar_one() is None
    assert (
        connection.execute(
            select(s.local_dashboard_build_freeze.c.planned_snapshot_id)
        ).scalar_one()
        == "b" * 64
    )


@pytest.mark.parametrize(
    "patch",
    [
        {"freeze_version": "unsupported"},
        {"input_count": 0},
        {"input_count": 63},
        {"dependency_count": 0},
        {"dependency_count": 33},
        {"bucket_count": 1},
        {"frozen_by_fence": 0},
        {"expected_generation": -1},
        {"source_time_state": "confirmed"},
        {"planned_snapshot_id": "G" * 64},
        {"request_sha256": "bad"},
        {"frozen_at_utc": NOW - timedelta(microseconds=1)},
    ],
)
def test_native_freeze_closed_constraints(freeze_connection, patch):
    connection = freeze_connection
    invoke(connection)
    seed_build(connection)
    with pytest.raises(DBAPIError):
        connection.execute(s.local_dashboard_build_freeze.insert().values(**(freeze_row() | patch)))
    connection.rollback()


def test_native_fixed_children_zero_receipt_and_unique_dependency(freeze_connection):
    connection = freeze_connection
    invoke(connection)
    seed_build(connection)
    seed_input(connection)
    connection.execute(s.local_dashboard_build_freeze.insert().values(**freeze_row()))
    connection.execute(s.local_dashboard_build_input.insert().values(**input_row()))
    connection.execute(s.local_dashboard_build_dependency.insert().values(**dependency_row()))
    connection.commit()
    assert (
        connection.execute(select(s.local_dashboard_build_input.c.receipt_id)).scalar_one()
        == "synthetic-input-receipt"
    )
    with pytest.raises(DBAPIError):
        connection.execute(
            s.local_dashboard_build_dependency.insert().values(
                **(dependency_row() | {"version": "v2"})
            )
        )
    connection.rollback()


@pytest.mark.parametrize("patch", [{"kind": ""}, {"version": ""}, {"sha256": "bad"}])
def test_native_dependency_fields_are_closed(freeze_connection, patch):
    connection = freeze_connection
    invoke(connection)
    seed_build(connection)
    connection.execute(s.local_dashboard_build_freeze.insert().values(**freeze_row()))
    connection.commit()
    with pytest.raises(DBAPIError):
        connection.execute(
            s.local_dashboard_build_dependency.insert().values(**(dependency_row() | patch))
        )
    connection.rollback()


def test_native_one_selected_version_per_build_unit(freeze_connection):
    connection = freeze_connection
    invoke(connection)
    seed_build(connection)
    seed_input(connection)
    attempt = dict(connection.execute(select(local_source_attempt)).mappings().one())
    attempt.update(attempt_id="second-synthetic-attempt", ordinal=2)
    connection.execute(local_source_attempt.insert().values(**attempt))
    receipt = dict(connection.execute(select(local_input_version)).mappings().one())
    receipt.update(
        input_version_id="0" * 64,
        receipt_id="second-receipt",
        attempt_id="second-synthetic-attempt",
    )
    connection.execute(local_input_version.insert().values(**receipt))
    connection.execute(s.local_dashboard_build_freeze.insert().values(**freeze_row()))
    connection.execute(s.local_dashboard_build_input.insert().values(**input_row()))
    connection.commit()
    with pytest.raises(DBAPIError):
        connection.execute(
            s.local_dashboard_build_input.insert().values(
                **(
                    input_row()
                    | {
                        "input_version_id": "0" * 64,
                        "receipt_id": "second-receipt",
                    }
                )
            )
        )
    connection.rollback()


@pytest.mark.parametrize(
    "patch",
    [
        {"institution_id": "101590000109"},
        {"input_version_id": "0" * 64},
        {"source": "unapproved"},
        {"receipt_sha256": "bad"},
        {"receipt_id": ""},
    ],
)
def test_native_input_fk_scope_and_closed_fields(freeze_connection, patch):
    connection = freeze_connection
    invoke(connection)
    seed_build(connection)
    seed_input(connection)
    connection.execute(s.local_dashboard_build_freeze.insert().values(**freeze_row()))
    connection.commit()
    with pytest.raises(DBAPIError):
        connection.execute(s.local_dashboard_build_input.insert().values(**(input_row() | patch)))
    connection.rollback()


@pytest.mark.parametrize(
    "boundary", [*NAMES, "ix_dash_build_input_version", "ix_dash_build_input_institution"]
)
def test_native_freeze_durable_create_restart(freeze_connection, boundary):
    connection = freeze_connection
    fired = False

    def interrupt(conn, cursor, statement, parameters, context, executemany):
        nonlocal fired
        if (
            not fired
            and statement.lstrip().upper().startswith(("CREATE TABLE", "CREATE INDEX"))
            and boundary in statement
        ):
            fired = True
            raise RuntimeError("synthetic freeze durable interruption")

    event.listen(connection, "after_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="interruption"):
            invoke(connection)
    finally:
        event.remove(connection, "after_cursor_execute", interrupt)
        connection.rollback()
    assert fired
    invoke(connection)
    assert capture_ddl(connection, lambda: invoke(connection)) == []


@pytest.mark.parametrize("name", NAMES)
def test_native_frozen_evidence_blocks_first_drop(freeze_connection, name):
    connection = freeze_connection
    invoke(connection)
    seed_build(connection)
    connection.execute(s.local_dashboard_build_freeze.insert().values(**freeze_row()))
    if name.endswith("_input"):
        seed_input(connection)
        connection.execute(s.local_dashboard_build_input.insert().values(**input_row()))
    elif name.endswith("_dependency"):
        connection.execute(s.local_dashboard_build_dependency.insert().values(**dependency_row()))
    connection.commit()

    def refuse():
        with pytest.raises(RuntimeError, match="evidence"):
            invoke(connection, "downgrade")

    assert capture_ddl(connection, refuse) == []


def test_native_freeze_children_and_payload_phase_rollback(freeze_connection):
    """Structural transaction evidence only; no build repository is implemented."""
    connection = freeze_connection
    invoke(connection)
    seed_build(connection)
    original = connection.execute(select(s.local_dashboard_build.c.payload_sha256)).scalar_one()
    connection.rollback()
    connection.execute(s.local_dashboard_build_freeze.insert().values(**freeze_row()))
    connection.execute(s.local_dashboard_build_dependency.insert().values(**dependency_row()))
    connection.execute(
        s.local_dashboard_build.update()
        .where(s.local_dashboard_build.c.build_id == "synthetic-build")
        .values(payload_sha256=freeze_row()["payload_sha256"])
    )
    connection.rollback()
    assert connection.execute(select(s.local_dashboard_build_freeze)).first() is None
    assert connection.execute(select(s.local_dashboard_build_dependency)).first() is None
    assert (
        connection.execute(select(s.local_dashboard_build.c.payload_sha256)).scalar_one()
        == original
    )
