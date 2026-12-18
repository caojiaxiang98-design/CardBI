"""Controller-only synthetic MySQL cases. Collection never opens an engine."""

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

from alembic import command
import pytest
import importlib.util
from pathlib import Path
from sqlalchemy import CheckConstraint, event, inspect, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from cardbi.local_validation.schema import (
    QUEUE_GATE_ID,
    local_control_request as request,
    local_control_value as value,
    local_event,
    local_job,
    local_l01_metadata,
    local_plan,
    local_source_attempt,
    local_source_unit,
)
from tests.integration.local_validation.conftest import migration_config

pytestmark = pytest.mark.integration
RESULT = (
    "result_plan_id",
    "result_complete",
    "coverage_generation",
    "binding_generation",
    "artifact_sha256",
    "capability_sha256",
    "policy_sha256",
    "checked_at_utc",
)
INDEXES = {"ix_local_event_action_time_event", "ix_local_event_correlation_time_event"}


def header(connection, *, kind="preview", identity=None):
    now = datetime(2026, 10, 20, 0, 0, 0, 123456, tzinfo=UTC)
    identity = identity or uuid4().hex
    connection.execute(
        local_event.insert().values(
            event_id=identity,
            actor_ref="synthetic-actor",
            action="control_preview_requested",
            object_ref=identity,
            safe_code=None,
            correlation_id=identity,
            occurred_at_utc=now,
        )
    )
    return dict(
        request_id=identity,
        kind=kind,
        actor_ref="synthetic-actor",
        idempotency_key_sha256=uuid4().hex * 2,
        payload_sha256="b" * 64,
        window_start=date(2026, 8, 10),
        window_end=date(2026, 8, 11),
        comparison_start=None,
        comparison_end=None,
        prior_attempt_id=None,
        retry_reason=None,
        remote_risk_accepted=None,
        created_at_utc=now,
        expires_at_utc=now + timedelta(seconds=600),
        **dict.fromkeys(RESULT),
    )


def raw_insert(connection, table, values):
    # Authored Table/fixture identifiers only. Untyped binds let MySQL enforce
    # strict Boolean CHECKs rather than SQLAlchemy rejecting them first.
    assert set(values) <= set(table.c.keys())
    names = tuple(values)
    statement = text(
        f"INSERT INTO {table.name} ({','.join(names)}) VALUES "
        f"({','.join(':' + name for name in names)})"
    )
    connection.execute(
        statement,
        {
            key: item.replace(tzinfo=None) if isinstance(item, datetime) else item
            for key, item in values.items()
        },
    )


def seed_plan(connection, identity):
    now = datetime(2026, 10, 20, tzinfo=UTC)
    connection.execute(
        local_plan.insert().values(
            plan_id=identity,
            actor_ref="synthetic-actor",
            request_sha256="a" * 64,
            plan_sha256="b" * 64,
            coverage_generation="coverage",
            binding_generation="binding",
            artifact_sha256="c" * 64,
            capability_sha256="d" * 64,
            coverage_state_sha256="e" * 64,
            policy_version="policy",
            timeout_seconds=1800,
            window_start=date(2026, 8, 10),
            window_end=date(2026, 8, 11),
            created_at_utc=now,
            expires_at_utc=now + timedelta(seconds=600),
        )
    )


def seed_attempt(connection, identity):
    seed_plan(connection, identity)
    now = datetime(2026, 10, 20, tzinfo=UTC)
    connection.execute(
        local_job.insert().values(
            job_id=identity,
            plan_id=identity,
            actor_ref="synthetic-actor",
            idempotency_key_sha256="f" * 64,
            state="queued",
            stage="preflight",
            cancel_requested=False,
            fencing_token=0,
            created_at_utc=now,
        )
    )
    connection.execute(
        local_source_unit.insert().values(
            source_unit_id="a" * 64,
            mode="local_nonformal",
            source="card_order2.v1",
            institution_id="100570000001",
            business_date=date(2026, 8, 10),
            generation=0,
        )
    )
    connection.execute(
        local_source_attempt.insert().values(
            attempt_id=identity,
            source_unit_id="a" * 64,
            job_id=identity,
            ordinal=1,
            mode="local_nonformal",
            source="card_order2.v1",
            institution_id="100570000001",
            business_date=date(2026, 8, 10),
            binding_generation="binding",
            artifact_sha256="a" * 64,
            capability_sha256="b" * 64,
            parser_version="parser",
            dedup_version="dedup",
            state="failed",
            timeout_seconds=1800,
            confirmed_by="synthetic-actor",
            confirmed_at_utc=now,
        )
    )


@pytest.mark.parametrize("kind", ["preview", "dimensions", "retry_preview"])
@pytest.mark.parametrize("complete", [False, True])
def test_all_kinds_promote_all_eight_fields_without_conflating_coverage(
    local_schema,
    kind,
    complete,
):
    with local_schema.begin() as connection:
        row = header(connection, kind=kind)
        if kind == "retry_preview":
            seed_attempt(connection, "prior")
            row.update(
                window_start=None,
                window_end=None,
                prior_attempt_id="prior",
                retry_reason="OPERATOR_REVIEWED",
                remote_risk_accepted=False,
            )
        seed_plan(connection, "result")
        raw_insert(connection, request, row)
        assert connection.execute(select(request.c.result_complete)).scalar_one() is None
        promoted = dict(
            result_plan_id="result",
            result_complete=complete,
            coverage_generation="coverage",
            binding_generation="binding",
            artifact_sha256="a" * 64,
            capability_sha256="b" * 64,
            policy_sha256="c" * 64,
            checked_at_utc=row["created_at_utc"] + timedelta(seconds=1),
        )
        connection.execute(request.update().values(**promoted))
        result = connection.execute(select(request)).mappings().one()
        assert all(result[name] is not None for name in RESULT)
        assert result["result_complete"] is complete
        assert result["created_at_utc"].microsecond == 123456


@pytest.mark.parametrize("field", RESULT)
def test_partial_result_promotion_is_rejected_by_mysql(local_schema, field):
    with local_schema.begin() as connection:
        row = header(connection)
        seed_plan(connection, "result")
        row.update(
            result_plan_id="result",
            result_complete=False,
            coverage_generation="coverage",
            binding_generation="binding",
            artifact_sha256="a" * 64,
            capability_sha256="b" * 64,
            policy_sha256="c" * 64,
            checked_at_utc=row["created_at_utc"],
        )
        row[field] = None
        with pytest.raises(DBAPIError) as error:
            raw_insert(connection, request, row)
        assert error.value.orig.args[0] == 3819


@pytest.mark.parametrize(
    "patch",
    [
        {"kind": "PREVIEW"},
        {"kind": "reconcile_local"},
        {"window_start": None},
        {"window_end": date(2026, 8, 9)},
        {"comparison_start": date(2026, 8, 1)},
        {"comparison_end": date(2026, 8, 1)},
        {"comparison_start": date(2026, 8, 10), "comparison_end": date(2026, 8, 11)},
        {"comparison_start": date(2026, 8, 1), "comparison_end": date(2026, 8, 1)},
        {"retry_reason": "OPERATOR_REVIEWED"},
        {"remote_risk_accepted": 2},
        {"kind": "retry_preview"},
        {"payload_sha256": "A" * 64},
        {"idempotency_key_sha256": "g" * 64},
        {"payload_sha256": "a" * 63},
        {"expires_at_utc": datetime(2026, 10, 20, tzinfo=UTC)},
        {"expires_at_utc": datetime(2026, 10, 20, 0, 10, 1, tzinfo=UTC)},
    ],
)
def test_mysql_rejects_invalid_input_date_hash_and_boolean_matrix(local_schema, patch):
    with local_schema.begin() as connection:
        row = header(connection)
        row.update(patch)
        with pytest.raises(DBAPIError) as error:
            raw_insert(connection, request, row)
        assert error.value.orig.args[0] == 3819


@pytest.mark.parametrize(
    "patch",
    [
        {"row_kind": "scope_institution"},
        {"dimension": "institution"},
        {"institution_id": ""},
        {"value": "not-empty"},
        {"row_kind": "FILTER", "dimension": "merchant", "value": "0001"},
        {"row_kind": "MERCHANT", "dimension": "merchant", "institution_id": "", "value": "1"},
        {"row_kind": "OPTION", "dimension": "currency", "value": "USD"},
        {"row_kind": "OPTION", "dimension": "merchant", "value": ""},
        {"row_kind": "OPTION", "dimension": "unknown", "value": "x"},
    ],
)
def test_mysql_rejects_invalid_normalized_row_combinations(local_schema, patch):
    with local_schema.begin() as connection:
        row = header(connection)
        raw_insert(connection, request, row)
        item = dict(
            request_id=row["request_id"],
            row_kind="SCOPE_INSTITUTION",
            dimension="INSTITUTION",
            institution_id="100570000001",
            value="",
        )
        item.update(patch)
        with pytest.raises(DBAPIError) as error:
            raw_insert(connection, value, item)
        assert error.value.orig.args[0] == 3819


def test_mysql_binary_keys_opaque_mid_fk_and_request_uniqueness(local_schema):
    with local_schema.begin() as connection:
        row = header(connection)
        raw_insert(connection, request, row)
        for institution in ("100570000001", "101590000109"):
            for mid in ("00017.00", "00017.00 ", "Abc", "abc", "商户"):
                raw_insert(
                    connection,
                    value,
                    dict(
                        request_id=row["request_id"],
                        row_kind="MERCHANT",
                        dimension="merchant",
                        institution_id=institution,
                        value=mid,
                    ),
                )
        assert len(connection.execute(select(value)).all()) == 10
        with pytest.raises(IntegrityError) as error:
            raw_insert(
                connection,
                value,
                dict(
                    request_id=row["request_id"],
                    row_kind="MERCHANT",
                    dimension="merchant",
                    institution_id="100570000001",
                    value="00017.00",
                ),
            )
        assert error.value.orig.args[0] == 1062
        other = header(connection)
        other["idempotency_key_sha256"] = row["idempotency_key_sha256"]
        with pytest.raises(IntegrityError) as error:
            raw_insert(connection, request, other)
        assert error.value.orig.args[0] == 1062
        with pytest.raises(IntegrityError) as error:
            connection.execute(request.delete())
        assert error.value.orig.args[0] == 1451
        with pytest.raises(IntegrityError) as error:
            raw_insert(
                connection,
                value,
                dict(
                    request_id="absent",
                    row_kind="FILTER",
                    dimension="currency",
                    institution_id="",
                    value="USD",
                ),
            )
        assert error.value.orig.args[0] == 1452


@pytest.mark.parametrize("target", ["event", "plan", "attempt"])
def test_mysql_control_header_rejects_missing_authority_references(local_schema, target):
    with local_schema.begin() as connection:
        row = header(connection)
        if target == "event":
            row["request_id"] = "absent"
        elif target == "plan":
            row.update(
                result_plan_id="absent",
                result_complete=False,
                coverage_generation="coverage",
                binding_generation="binding",
                artifact_sha256="a" * 64,
                capability_sha256="b" * 64,
                policy_sha256="c" * 64,
                checked_at_utc=row["created_at_utc"],
            )
        else:
            row.update(
                kind="retry_preview",
                window_start=None,
                window_end=None,
                prior_attempt_id="absent",
                retry_reason="OPERATOR_REVIEWED",
                remote_risk_accepted=False,
            )
        with pytest.raises(IntegrityError) as error:
            raw_insert(connection, request, row)
        assert error.value.orig.args[0] == 1452


def test_mysql_strict_mode_rejects_invalid_calendar_date(local_schema):
    with local_schema.begin() as connection:
        row = header(connection)
        row["window_start"] = "2026-02-30"
        with pytest.raises(DBAPIError) as error:
            raw_insert(connection, request, row)
        assert error.value.orig.args[0] == 1292


@pytest.mark.parametrize("field", ["result_complete", "remote_risk_accepted"])
def test_mysql_boolean_checks_reject_two_in_otherwise_valid_rows(local_schema, field):
    with local_schema.begin() as connection:
        row = header(connection)
        if field == "remote_risk_accepted":
            seed_attempt(connection, "prior")
            row.update(
                kind="retry_preview",
                window_start=None,
                window_end=None,
                prior_attempt_id="prior",
                retry_reason="OPERATOR_REVIEWED",
                remote_risk_accepted=2,
            )
        else:
            seed_plan(connection, "result")
            row.update(
                result_plan_id="result",
                result_complete=2,
                coverage_generation="coverage",
                binding_generation="binding",
                artifact_sha256="a" * 64,
                capability_sha256="b" * 64,
                policy_sha256="c" * 64,
                checked_at_utc=row["created_at_utc"],
            )
        with pytest.raises(DBAPIError) as error:
            raw_insert(connection, request, row)
        assert error.value.orig.args[0] == 3819


@pytest.mark.parametrize(
    "item",
    [
        dict(
            row_kind="SCOPE_INSTITUTION",
            dimension="INSTITUTION",
            institution_id="100570000001",
            value="",
        ),
        dict(row_kind="FILTER", dimension="currency", institution_id="", value="USD"),
        dict(row_kind="OPTION", dimension="currency", institution_id="", value="USD"),
        dict(row_kind="OPTION", dimension="merchant", institution_id="101590000109", value="0001"),
    ],
)
def test_mysql_accepts_each_typed_row_shape(local_schema, item):
    with local_schema.begin() as connection:
        row = header(connection)
        raw_insert(connection, request, row)
        raw_insert(connection, value, dict(request_id=row["request_id"], **item))
        assert connection.execute(select(value.c.value)).scalar_one() == item["value"]


@pytest.mark.parametrize("drift", ["default", "literal_case", "unenforced", "index_order"])
def test_real_mysql_restart_refuses_drift_before_emitting_ddl(local_schema, drift):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = (
        Path(__file__).resolve().parents[3] / "local_migrations/versions/20261020_l02_controls.py"
    )
    spec = importlib.util.spec_from_file_location("controller_l02_restart", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    kind_check = "ck_local_control_request_control_kind"
    index_name = "ix_local_event_action_time_event"
    restores = {
        "default": ["ALTER TABLE local_control_request ALTER COLUMN result_complete DROP DEFAULT"],
        "literal_case": [
            f"ALTER TABLE local_control_request DROP CHECK {kind_check}",
            f"ALTER TABLE local_control_request ADD CONSTRAINT {kind_check} "
            "CHECK (kind IN ('preview','dimensions','retry_preview'))",
        ],
        "unenforced": [f"ALTER TABLE local_control_request ALTER CHECK {kind_check} ENFORCED"],
        "index_order": [
            f"DROP INDEX {index_name} ON local_event",
            f"CREATE INDEX {index_name} ON local_event(action,occurred_at_utc,event_id)",
        ],
    }
    changes = {
        "default": ["ALTER TABLE local_control_request ALTER COLUMN result_complete SET DEFAULT 0"],
        "literal_case": [
            f"ALTER TABLE local_control_request DROP CHECK {kind_check}",
            f"ALTER TABLE local_control_request ADD CONSTRAINT {kind_check} "
            "CHECK (kind IN ('PREVIEW','dimensions','retry_preview'))",
        ],
        "unenforced": [f"ALTER TABLE local_control_request ALTER CHECK {kind_check} NOT ENFORCED"],
        "index_order": [
            f"DROP INDEX {index_name} ON local_event",
            f"CREATE INDEX {index_name} ON local_event(action,event_id,occurred_at_utc)",
        ],
    }
    statements = []
    with local_schema.connect() as connection:
        try:
            for statement in changes[drift]:
                connection.exec_driver_sql(statement)
            connection.commit()

            def capture(conn, cursor, statement, parameters, context, executemany):
                statements.append(statement)

            event.listen(connection, "before_cursor_execute", capture)
            try:
                with Operations.context(MigrationContext.configure(connection)):
                    with pytest.raises(RuntimeError, match="incompatible"):
                        module.upgrade()
            finally:
                event.remove(connection, "before_cursor_execute", capture)
            assert not any(
                s.lstrip().upper().startswith(("CREATE", "ALTER", "DROP")) for s in statements
            )
        finally:
            connection.rollback()
            for statement in restores[drift]:
                connection.exec_driver_sql(statement)
            connection.commit()


@pytest.mark.parametrize("operation", ["upgrade", "downgrade"])
def test_grouping_only_comparison_drift_refuses_before_ddl(local_schema, operation):
    """A-001: same literals/tokens, different grouping, native counterexample."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = (
        Path(__file__).resolve().parents[3] / "local_migrations/versions/20261020_l02_controls.py"
    )
    spec = importlib.util.spec_from_file_location("controller_l02_grouping", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    constraint = next(
        c
        for c in request.constraints
        if isinstance(c, CheckConstraint)
        and str(c.name) == "ck_local_control_request_control_comparison"
    )
    authored = str(constraint.sqltext)
    weakened = authored.replace(
        "AND (comparison_end<window_start OR comparison_start>window_end))",
        "AND comparison_end<window_start OR comparison_start>window_end)",
    )
    assert weakened != authored
    statements = []
    with local_schema.connect() as connection:
        try:
            connection.exec_driver_sql(
                f"ALTER TABLE local_control_request DROP CHECK {constraint.name}"
            )
            connection.exec_driver_sql(
                f"ALTER TABLE local_control_request ADD CONSTRAINT {constraint.name} CHECK ({weakened})"
            )
            connection.commit()
            # Independently prove the review's actual dates on native MySQL.
            proof = connection.execute(
                text(
                    f"SELECT ({authored}), ({weakened}) FROM (SELECT "
                    "CAST(:ws AS DATE) window_start, CAST(:we AS DATE) window_end, "
                    "CAST(:cs AS DATE) comparison_start, CAST(:ce AS DATE) comparison_end) evidence"
                ),
                dict(ws="2026-08-10", we="2026-08-11", cs="2026-08-20", ce="2026-08-01"),
            ).one()
            assert tuple(proof) == (0, 1)

            def capture(conn, cursor, statement, parameters, context, executemany):
                statements.append(statement)

            event.listen(connection, "before_cursor_execute", capture)
            try:
                with Operations.context(MigrationContext.configure(connection)):
                    with pytest.raises(RuntimeError, match="incompatible"):
                        getattr(module, operation)()
            finally:
                event.remove(connection, "before_cursor_execute", capture)
            assert not any(
                s.lstrip().upper().startswith(("CREATE", "DROP", "ALTER", "DELETE", "TRUNCATE"))
                for s in statements
            )
        finally:
            connection.rollback()
            connection.exec_driver_sql(
                f"ALTER TABLE local_control_request DROP CHECK {constraint.name}"
            )
            connection.exec_driver_sql(
                f"ALTER TABLE local_control_request ADD CONSTRAINT {constraint.name} CHECK ({authored})"
            )
            connection.commit()


@pytest.mark.parametrize(
    "object_name",
    [
        "local_control_request",
        "local_control_value",
        "ix_local_event_action_time_event",
        "ix_local_event_correlation_time_event",
    ],
)
@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_l01_upgrade_interruption_restarts_without_baseline_changes(
    local_engine, object_name, direction
):
    with local_engine.connect() as connection:
        assert not set(local_l01_metadata.tables) & set(inspect(connection).get_table_names())
        config = migration_config()
        config.attributes["connection"] = connection
        command.upgrade(config, "20261019_l01")
        connection.commit()
        baseline_row = None
        if direction == "upgrade":
            seed_plan(connection, "l01-synthetic-preserved-plan")
            baseline_row = connection.execute(select(local_plan)).one()
            connection.commit()
        baseline = {
            name: connection.exec_driver_sql(f"SHOW CREATE TABLE {name}").one()[1]
            for name in local_l01_metadata.tables
        }
        formal_before = (
            connection.exec_driver_sql("SELECT * FROM alembic_version").all()
            if "alembic_version" in inspect(connection).get_table_names()
            else None
        )
        gate = connection.execute(
            select(local_event).where(
                local_event.c.event_id == QUEUE_GATE_ID,
            )
        ).one()
        if direction == "downgrade":
            command.upgrade(config, "head")
            connection.commit()
        operation = command.upgrade if direction == "upgrade" else command.downgrade
        target = "head" if direction == "upgrade" else "20261019_l01"
        verb = "CREATE" if direction == "upgrade" else "DROP"
        fired = False

        def interrupt(conn, cursor, statement, parameters, context, executemany):
            nonlocal fired
            if not fired and statement.lstrip().startswith(verb) and object_name in statement:
                fired = True
                raise RuntimeError("synthetic l02 durable interruption")

        try:
            event.listen(connection, "after_cursor_execute", interrupt)
            try:
                with pytest.raises(RuntimeError, match="durable interruption"):
                    operation(config, target)
            finally:
                event.remove(connection, "after_cursor_execute", interrupt)
                connection.rollback()
            assert fired
            operation(config, target)
            connection.commit()
            assert connection.exec_driver_sql(
                "SELECT version_num FROM local_alembic_version"
            ).scalar_one() == ("20261020_l02" if direction == "upgrade" else "20261019_l01")
            assert (
                connection.execute(
                    select(local_event).where(
                        local_event.c.event_id == QUEUE_GATE_ID,
                    )
                ).one()
                == gate
            )
            if direction == "upgrade":
                assert connection.execute(select(local_plan)).one() == baseline_row
            else:
                assert connection.execute(select(local_plan)).first() is None
            for name, ddl in baseline.items():
                if name != "local_event":
                    assert connection.exec_driver_sql(f"SHOW CREATE TABLE {name}").one()[1] == ddl
            assert {i["name"] for i in inspect(connection).get_indexes("local_event")} == (
                INDEXES if direction == "upgrade" else set()
            )
            if formal_before is None:
                assert "alembic_version" not in inspect(connection).get_table_names()
            else:
                assert (
                    connection.exec_driver_sql("SELECT * FROM alembic_version").all()
                    == formal_before
                )
            connection.commit()
            if direction == "upgrade":
                # Preservation assertions above finish before removing only
                # this fixture's own seed for an intentional EMPTY downgrade.
                connection.execute(
                    local_plan.delete().where(
                        local_plan.c.plan_id == "l01-synthetic-preserved-plan"
                    )
                )
                connection.commit()
            command.downgrade(config, "20261019_l01")
            connection.commit()
            for name, ddl in baseline.items():
                assert connection.exec_driver_sql(f"SHOW CREATE TABLE {name}").one()[1] == ddl
        finally:
            connection.rollback()
            # Synthetic empty authored inventory only, in this isolated fixture.
            command.upgrade(config, "head")
            connection.commit()
            if direction == "upgrade":
                connection.execute(
                    local_plan.delete().where(
                        local_plan.c.plan_id == "l01-synthetic-preserved-plan"
                    )
                )
                connection.commit()
            command.downgrade(config, "base")
            connection.commit()
            connection.exec_driver_sql("DROP TABLE local_alembic_version")
            connection.commit()


def test_nonempty_l02_downgrade_refuses_before_any_destructive_sql(local_schema):
    statements = []
    with local_schema.connect() as connection:
        row = header(connection)
        raw_insert(connection, request, row)
        connection.commit()

        def capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        config = migration_config()
        config.attributes["connection"] = connection
        event.listen(connection, "before_cursor_execute", capture)
        try:
            with pytest.raises(RuntimeError, match="evidence"):
                command.downgrade(config, "20261019_l01")
        finally:
            event.remove(connection, "before_cursor_execute", capture)
        assert not any(
            s.lstrip().upper().startswith(("DROP", "ALTER", "DELETE", "TRUNCATE"))
            for s in statements
        )
        assert connection.execute(select(request.c.request_id)).scalar_one() == row["request_id"]
