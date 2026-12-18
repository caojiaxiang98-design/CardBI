"""MySQL DDL contract and controller-only migration execution."""

import importlib.util
from types import SimpleNamespace

from alembic import command
from sqlalchemy import CheckConstraint, UniqueConstraint, inspect
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateTable
import pytest

from tests.integration.local_validation.conftest import migration_config

EXPECTED = {
    "local_plan",
    "local_job",
    "local_job_filter",
    "local_job_unit",
    "local_source_unit",
    "local_source_attempt",
    "local_launch_event",
    "local_ods_row_version",
    "local_input_version",
    "local_input_member",
    "local_report_snapshot",
    "local_snapshot_input",
    "local_report_pointer",
    "local_artifact",
    "local_event",
    "local_control_request",
    "local_control_value",
}


def test_schema_pure_mysql_ddl_is_independent_and_binary() -> None:
    assert importlib.util.find_spec("cardbi.local_validation.schema") is not None
    from cardbi.local_validation.schema import local_metadata

    assert set(local_metadata.tables) == EXPECTED
    for table in local_metadata.sorted_tables:
        ddl = str(CreateTable(table).compile(dialect=mysql.dialect()))
        assert "InnoDB" in ddl and "utf8mb4_0900_bin" in ddl
        assert table.primary_key.columns
        assert all(fk.column.table.metadata is local_metadata for fk in table.foreign_keys)
    unit = local_metadata.tables["local_source_unit"]
    assert any(
        isinstance(c, UniqueConstraint)
        and tuple(c.columns.keys()) == ("mode", "source", "institution_id", "business_date")
        for c in unit.constraints
    )
    attempt = local_metadata.tables["local_source_attempt"]
    assert any(
        isinstance(c, UniqueConstraint) and tuple(c.columns.keys()) == ("source_unit_id", "ordinal")
        for c in attempt.constraints
    )
    assert any(isinstance(c, CheckConstraint) for c in attempt.constraints)
    assert "DECIMAL(65, 2)" in str(
        CreateTable(local_metadata.tables["local_ods_row_version"]).compile(dialect=mysql.dialect())
    )


def test_utc_pure_rejects_naive_and_preserves_microseconds() -> None:
    from datetime import UTC, datetime, timedelta, timezone
    from cardbi.local_validation.schema import UTCDateTime

    value = UTCDateTime()
    dialect = mysql.dialect()
    with pytest.raises(ValueError):
        value.process_bind_param(datetime(2026, 1, 1), dialect)
    with pytest.raises(ValueError):
        value.process_bind_param(datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=8))), dialect)
    utc = datetime(2026, 1, 1, microsecond=123456, tzinfo=UTC)
    stored = value.process_bind_param(utc, dialect)
    assert stored == datetime(2026, 1, 1, microsecond=123456)
    assert value.process_result_value(stored, dialect) == utc


def test_version_pure_ddl_does_not_inherit_database_collation() -> None:
    from cardbi.local_validation.schema import local_version_table, local_metadata

    assert local_version_table.metadata is not local_metadata
    ddl = str(CreateTable(local_version_table).compile(dialect=mysql.dialect()))
    assert "InnoDB" in ddl and "utf8mb4_0900_bin" in ddl


def test_ods_pure_accepts_complete_shared_record_payload() -> None:
    from datetime import UTC, date, datetime
    from decimal import Decimal
    from cardbi.local_validation.schema import local_ods_row_version

    values = dict(
        row_version_id="a" * 64,
        row_number=1,
        candidate_key_digest="b" * 64,
        canonical_digest="c" * 64,
        source_resource_id="card_order2.v1",
        first_observed_run_id="synthetic-run",
        raw_sha256="d" * 64,
        transaction_time_source_text="2026-10-17 12:00:00",
        transaction_time_utc=datetime(2026, 10, 17, 4, tzinfo=UTC),
        transaction_time_precision="second",
        institution_id="100570000001",
        institution_name="synthetic",
        payment_channel_id="01",
        payment_channel_name="synthetic",
        payment_type_id="02",
        payment_type_name="synthetic",
        owning_channel_id="03",
        owning_channel_name="synthetic",
        merchant_id="04",
        merchant_name="synthetic",
        transaction_type="消费",
        card_type="synthetic",
        currency="USD",
        amount_text="1.00",
        amount=Decimal("1.00"),
        status="成功",
        bin6="unknown",
        masked_card_group="",
        amount_band="unknown",
        three_ds_fee_text="0.00",
        three_ds_fee=Decimal("0.00"),
        three_ds_fee_tag="unknown",
        payment_response_code="unknown",
        payment_response_description="unknown",
        risk_response_code="unknown",
        risk_response_description="unknown",
        business_date=date(2026, 10, 17),
        source_timezone="Asia/Shanghai",
        attempt_id="synthetic-attempt",
        observed_at_utc=datetime(2026, 10, 19, tzinfo=UTC),
        committed_at_utc=datetime(2026, 10, 19, tzinfo=UTC),
        batch_id=1,
    )
    compiled = local_ods_row_version.insert().values(**values).compile(dialect=mysql.dialect())
    assert compiled.params["merchant_id"] == "04"
    assert compiled.params["amount"] == Decimal("1.00")


def test_constraints_pure_have_distinct_names_and_link_active_attempt() -> None:
    from cardbi.local_validation.schema import local_metadata

    for table in local_metadata.sorted_tables:
        names = [str(c.name) for c in table.constraints if c.name is not None]
        assert len(names) == len(set(names)), table.name
    source = local_metadata.tables["local_source_unit"]
    assert any(
        fk.parent.name == "active_attempt_id" and fk.column.table.name == "local_source_attempt"
        for fk in source.foreign_keys
    )
    assert "job_id" in local_metadata.tables["local_job_filter"].c


def test_retry_queue_pure_consumes_ticket_separately_from_preview() -> None:
    from cardbi.local_validation.schema import local_job_unit

    compiled = (
        local_job_unit.update()
        .values(confirmed_retry_ticket_id="ticket")
        .compile(dialect=mysql.dialect())
    )
    assert compiled.params["confirmed_retry_ticket_id"] == "ticket"
    assert any(
        isinstance(c, UniqueConstraint)
        and tuple(c.columns.keys()) == ("confirmed_retry_ticket_id",)
        for c in local_job_unit.constraints
    )


def test_restart_pure_refuses_wrong_collation_before_accepting_table(monkeypatch) -> None:
    from cardbi.local_validation.schema import local_plan
    from tests.integration.local_validation.conftest import ROOT

    spec = importlib.util.spec_from_file_location(
        "local_revision", ROOT / "local_migrations/versions/20261019_l01_local_validation.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    inspector = SimpleNamespace(
        get_table_options=lambda _: {
            "mysql_engine": "InnoDB",
            "mysql_collate": "utf8mb4_0900_as_cs",
        }
    )
    monkeypatch.setattr(module, "inspect", lambda _: inspector)
    with pytest.raises(RuntimeError, match="incompatible"):
        module._assert_existing_table(None, local_plan)


def test_restart_pure_compares_literal_boolean_checks(monkeypatch) -> None:
    from sqlalchemy import Boolean, Column, MetaData, Table
    from sqlalchemy.dialects.mysql import TINYINT
    from tests.integration.local_validation.conftest import ROOT

    spec = importlib.util.spec_from_file_location(
        "local_revision_bool", ROOT / "local_migrations/versions/20261019_l01_local_validation.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    table = Table(
        "local_synthetic",
        MetaData(),
        Column("flag", Boolean(create_constraint=True), primary_key=True),
    )
    inspector = SimpleNamespace(
        get_table_options=lambda _: {"mysql_engine": "InnoDB", "mysql_collate": "utf8mb4_0900_bin"},
        get_columns=lambda _: [{"name": "flag", "type": TINYINT(1), "nullable": False}],
        get_pk_constraint=lambda _: {"constrained_columns": ["flag"]},
        get_unique_constraints=lambda _: [],
        get_foreign_keys=lambda _: [],
        get_check_constraints=lambda _: [{"sqltext": "(`flag` in (0,1))"}],
    )
    monkeypatch.setattr(module, "inspect", lambda _: inspector)
    module._assert_existing_table(SimpleNamespace(dialect=mysql.dialect()), table)


def test_restart_pure_accepts_column_inheriting_explicit_table_collation(monkeypatch) -> None:
    from sqlalchemy import Column, MetaData, Table
    from sqlalchemy.dialects.mysql import VARCHAR
    from tests.integration.local_validation.conftest import ROOT

    spec = importlib.util.spec_from_file_location(
        "local_revision_varchar",
        ROOT / "local_migrations/versions/20261019_l01_local_validation.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    table = Table(
        "local_synthetic",
        MetaData(),
        Column("identity", VARCHAR(32, collation="utf8mb4_0900_bin"), primary_key=True),
    )
    inspector = SimpleNamespace(
        get_table_options=lambda _: {"mysql_engine": "InnoDB", "mysql_collate": "utf8mb4_0900_bin"},
        get_columns=lambda _: [{"name": "identity", "type": VARCHAR(32), "nullable": False}],
        get_pk_constraint=lambda _: {"constrained_columns": ["identity"]},
        get_unique_constraints=lambda _: [],
        get_foreign_keys=lambda _: [],
        get_check_constraints=lambda _: [],
    )
    monkeypatch.setattr(module, "inspect", lambda _: inspector)
    module._assert_existing_table(SimpleNamespace(dialect=mysql.dialect()), table)


@pytest.mark.parametrize(
    "column_charset,table_charset,column_collation,accepted",
    [
        (None, None, None, True),
        ("utf8mb4", None, None, True),
        ("utf8mb4", "utf8mb4", "utf8mb4_0900_bin", True),
        ("latin1", None, None, False),
        (None, "latin1", None, False),
        ("utf8mb4", "utf8mb4", "utf8mb4_0900_as_cs", False),
    ],
)
def test_restart_pure_checks_effective_charset_before_type_normalization(
    monkeypatch, column_charset, table_charset, column_collation, accepted
) -> None:
    from sqlalchemy import Column, MetaData, Table
    from sqlalchemy.dialects.mysql import VARCHAR
    from tests.integration.local_validation.conftest import ROOT

    spec = importlib.util.spec_from_file_location(
        "local_revision_charset",
        ROOT / "local_migrations/versions/20261019_l01_local_validation.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    table = Table(
        "local_synthetic",
        MetaData(),
        Column("identity", VARCHAR(128, collation="utf8mb4_0900_bin"), primary_key=True),
    )
    options = {"mysql_engine": "InnoDB", "mysql_collate": "utf8mb4_0900_bin"}
    if table_charset is not None:
        options["mysql_default_charset"] = table_charset
    inspector = SimpleNamespace(
        get_table_options=lambda _: options,
        get_columns=lambda _: [
            {
                "name": "identity",
                "type": VARCHAR(128, charset=column_charset, collation=column_collation),
                "nullable": False,
            }
        ],
        get_pk_constraint=lambda _: {"constrained_columns": ["identity"]},
        get_unique_constraints=lambda _: [],
        get_foreign_keys=lambda _: [],
        get_check_constraints=lambda _: [],
    )
    monkeypatch.setattr(module, "inspect", lambda _: inspector)
    connection = SimpleNamespace(dialect=mysql.dialect())
    if accepted:
        module._assert_existing_table(connection, table)
    else:
        with pytest.raises(RuntimeError, match="incompatible"):
            module._assert_existing_table(connection, table)


@pytest.mark.parametrize("server_operator,accepted", [("OR", True), ("AND", False)])
def test_restart_pure_matches_authored_unit_check_to_mysql_canonical(
    monkeypatch, server_operator, accepted
) -> None:
    from sqlalchemy import Column, MetaData, Table
    from sqlalchemy.dialects.mysql import VARCHAR
    from cardbi.local_validation.schema import local_job_unit
    from tests.integration.local_validation.conftest import ROOT

    spec = importlib.util.spec_from_file_location(
        "local_revision_unit_check",
        ROOT / "local_migrations/versions/20261019_l01_local_validation.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    authored = next(
        c
        for c in local_job_unit.constraints
        if isinstance(c, CheckConstraint) and str(c.name).endswith("local_unit_input_or_attempt")
    )
    table = Table(
        "local_synthetic",
        MetaData(),
        Column("unit_id", VARCHAR(128, collation="utf8mb4_0900_bin"), primary_key=True),
        Column("input_version_id", VARCHAR(128, collation="utf8mb4_0900_bin")),
        Column("attempt_id", VARCHAR(128, collation="utf8mb4_0900_bin")),
        CheckConstraint(str(authored.sqltext)),
    )
    inspector = SimpleNamespace(
        get_table_options=lambda _: {"mysql_engine": "InnoDB", "mysql_collate": "utf8mb4_0900_bin"},
        get_columns=lambda _: [
            {"name": name, "type": VARCHAR(128, charset="utf8mb4"), "nullable": name != "unit_id"}
            for name in ("unit_id", "input_version_id", "attempt_id")
        ],
        get_pk_constraint=lambda _: {"constrained_columns": ["unit_id"]},
        get_unique_constraints=lambda _: [],
        get_foreign_keys=lambda _: [],
        get_check_constraints=lambda _: [
            {"sqltext": f"((`input_version_id` is null) {server_operator} (`attempt_id` is null))"}
        ],
    )
    monkeypatch.setattr(module, "inspect", lambda _: inspector)
    connection = SimpleNamespace(dialect=mysql.dialect())
    if accepted:
        module._assert_existing_table(connection, table)
    else:
        with pytest.raises(RuntimeError, match="incompatible authored checks"):
            module._assert_existing_table(connection, table)


def test_migration_pure_refuses_config_url_and_missing_connection() -> None:
    config = migration_config()
    config.set_main_option("sqlalchemy.url", "sqlite://")
    with pytest.raises(RuntimeError, match="validated injected MySQL"):
        command.upgrade(config, "head")


def test_interrupted_migration_resumes_only_authored_tables(local_engine) -> None:
    from sqlalchemy import event

    fired = False

    def interrupt(connection, cursor, statement, parameters, context, executemany):
        nonlocal fired
        if not fired and statement.lstrip().startswith("CREATE TABLE local_job"):
            fired = True
            raise RuntimeError("synthetic interruption after durable CREATE")

    with local_engine.connect() as connection:
        assert not EXPECTED & set(inspect(connection).get_table_names())
        config = migration_config()
        config.attributes["connection"] = connection
        event.listen(connection, "after_cursor_execute", interrupt)
        try:
            with pytest.raises(RuntimeError, match="synthetic interruption"):
                command.upgrade(config, "head")
        finally:
            event.remove(connection, "after_cursor_execute", interrupt)
            connection.rollback()
        assert fired
        command.upgrade(config, "head")
        connection.commit()
        assert EXPECTED <= set(inspect(connection).get_table_names())
        command.downgrade(config, "base")
        connection.commit()
        connection.exec_driver_sql("DROP TABLE local_alembic_version")
        connection.commit()


def test_migration_preserves_formal_version_and_empty_downgrade(local_engine) -> None:
    with local_engine.connect() as connection:
        before = set(inspect(connection).get_table_names())
        assert not EXPECTED & before
        formal = (
            connection.exec_driver_sql("SELECT * FROM alembic_version").all()
            if "alembic_version" in before
            else None
        )
        connection.commit()
        config = migration_config()
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
        connection.commit()
        assert EXPECTED <= set(inspect(connection).get_table_names())
        assert (
            connection.exec_driver_sql("SELECT version_num FROM local_alembic_version").scalar_one()
            == "20261020_l02"
        )
        if formal is not None:
            assert connection.exec_driver_sql("SELECT * FROM alembic_version").all() == formal
        else:
            assert "alembic_version" not in inspect(connection).get_table_names()
        connection.commit()
        command.downgrade(config, "base")
        connection.commit()
        assert not EXPECTED & set(inspect(connection).get_table_names())
        connection.exec_driver_sql("DROP TABLE local_alembic_version")
        connection.commit()


def test_populated_downgrade_refuses_before_ddl(local_schema) -> None:
    from cardbi.local_validation.repository import MySqlLocalJobRepository
    from tests.integration.local_validation.conftest import synthetic_plan

    MySqlLocalJobRepository(local_schema).save_plan(synthetic_plan())
    with local_schema.connect() as connection:
        config = migration_config()
        config.attributes["connection"] = connection
        with pytest.raises(RuntimeError, match="evidence"):
            command.downgrade(config, "base")
        assert EXPECTED <= set(inspect(connection).get_table_names())
