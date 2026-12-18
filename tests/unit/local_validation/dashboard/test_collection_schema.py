"""l04 compilation and durable-DDL simulation only; no database connections."""

import importlib
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import CheckConstraint, UniqueConstraint
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateIndex, CreateTable

from cardbi.local_validation.dashboard.schema import dashboard_metadata
from cardbi.local_validation.schema import UTCDateTime, local_metadata, local_l01_metadata
from tests.unit.local_validation.dashboard.test_schema import Catalog

ROOT = Path(__file__).resolve().parents[4]
NAMES = {
    "local_dashboard_collection_request",
    "local_dashboard_collection_institution",
    "local_dashboard_worker_health",
    "local_dashboard_health_institution",
}


def schema():
    assert importlib.util.find_spec("cardbi.local_validation.dashboard.collection_schema"), (
        "l04 collection schema missing"
    )
    return importlib.import_module("cardbi.local_validation.dashboard.collection_schema")


def checks(table):
    return " ".join(str(c.sqltext) for c in table.constraints if isinstance(c, CheckConstraint))


def test_separate_l04_inventory_and_mysql_compile_without_history_bleed():
    before = (
        set(local_metadata.tables),
        set(local_l01_metadata.tables),
        set(dashboard_metadata.tables),
    )
    module = schema()
    assert set(module.collection_metadata.tables) == NAMES
    assert (
        set(local_metadata.tables),
        set(local_l01_metadata.tables),
        set(dashboard_metadata.tables),
    ) == before
    assert len(dashboard_metadata.tables) == 13
    for table in module.collection_metadata.sorted_tables:
        ddl = str(CreateTable(table).compile(dialect=mysql.dialect()))
        assert "ENGINE=InnoDB" in ddl and "CHARSET=utf8mb4" in ddl and "utf8mb4_0900_bin" in ddl
        assert "JSON" not in ddl and "DEFAULT" not in ddl
        assert table.primary_key.columns.keys()
        for column in table.c:
            assert column.server_default is None
            if isinstance(column.type, mysql.VARCHAR):
                assert column.type.collation == "utf8mb4_0900_bin"
            if isinstance(column.type, mysql.BIGINT):
                assert column.type.unsigned
                assert f"{column.name}>=0" in checks(table)
            if column.name.endswith("_at_utc"):
                assert isinstance(column.type, UTCDateTime)
        for constraint in table.constraints:
            assert constraint.name and len(str(constraint.name)) <= 64
        for index in table.indexes:
            assert len(str(index.name)) <= 64
            assert "CREATE INDEX" in str(CreateIndex(index).compile(dialect=mysql.dialect()))
        for indexed in [
            table.primary_key,
            *table.indexes,
            *(c for c in table.constraints if isinstance(c, UniqueConstraint)),
        ]:
            assert (
                sum(
                    c.type.length * 4 if isinstance(c.type, mysql.VARCHAR) else 8
                    for c in indexed.columns
                )
                <= 3072
            )


def test_request_budgets_frozen_consent_and_core_fields_are_ordinary_typed_columns():
    table = schema().local_collection_request
    assert {
        "request_id",
        "actor_ref",
        "version",
        "idempotency_key_sha256",
        "payload_sha256",
        "scope_sha256",
        "window_start",
        "window_end",
        "institution_count",
        "unit_count",
        "accepted_once",
        "state",
        "submitted_at_utc",
        "consent_expires_at_utc",
        "correlation_id",
        "safe_error",
        "health_id",
        "health_generation_sha256",
        "binding_generation",
        "binding_sha256",
        "schema_sha256",
        "grants_sha256",
        "artifact_sha256",
        "capability_sha256",
        "policy_sha256",
        "lease_owner",
        "lease_generation",
        "lease_expires_at_utc",
        "control_request_id",
        "plan_id",
        "job_id",
        "dashboard_build_id",
        "dashboard_snapshot_id",
        "receipt_id",
        "receipt_sha256",
        "source",
        "account_key",
    } == set(table.c.keys())
    assert table.c.request_id.type.length == 64 and table.c.actor_ref.type.length == 128
    assert not {
        "comparison_start",
        "comparison_end",
        "retry_budget",
        "requeue",
        "profile",
        "token",
    } & set(table.c.keys())
    sql = checks(table)
    for expression in (
        "accepted_once=1",
        "<7",
        "unit_count<=14",
        "institution_count>=1 AND institution_count<=2",
        "INTERVAL 600 SECOND",
        "'2026-08-01'",
        "'2026-08-07'",
        "'cardbi-v220'",
        "'card_order2.v1'",
        "'expired'",
        "'unknown'",
        "lease_generation>0",
    ):
        assert expression in sql
    uniques = {
        tuple(c.columns.keys()) for c in table.constraints if isinstance(c, UniqueConstraint)
    }
    assert {("actor_ref", "idempotency_key_sha256"), ("job_id",)} <= uniques
    assert any(
        tuple(i.columns.keys()) == ("state", "lease_expires_at_utc", "consent_expires_at_utc")
        for i in table.indexes
    )


def test_health_freshness_typed_generation_and_institution_allowlists():
    module = schema()
    health = module.local_collection_health
    assert {
        "health_id",
        "worker_ref",
        "source",
        "account_key",
        "generation_sha256",
        "binding_generation",
        "binding_sha256",
        "schema_sha256",
        "grants_sha256",
        "artifact_sha256",
        "capability_sha256",
        "policy_sha256",
        "verified_at_utc",
        "heartbeat_at_utc",
        "expires_at_utc",
        "ready",
        "safe_error",
        "observed_cli_version",
    } == set(health.c.keys())
    assert "INTERVAL 15 SECOND" in checks(health) and "verified_at_utc<=heartbeat_at_utc" in checks(
        health
    )
    assert "ready IN (0,1)" in checks(health)
    assert health.c.observed_cli_version.nullable
    assert "observed_cli_version IN" not in checks(health)
    for table in (module.local_collection_institution, module.local_collection_health_institution):
        assert "'100570000001','101590000109'" in checks(table)
        assert len(table.primary_key.columns) == 2


def test_exact_foreign_key_mapping_limits_and_restrictive_deletion():
    table = schema().local_collection_request
    expected = {
        (("control_request_id",), "local_control_request", ("request_id",)),
        (("plan_id",), "local_plan", ("plan_id",)),
        (("job_id",), "local_job", ("job_id",)),
        (("dashboard_build_id",), "local_dashboard_build", ("build_id",)),
        (
            ("dashboard_snapshot_id", "actor_ref", "scope_sha256"),
            "local_dashboard_dataset",
            ("snapshot_id", "actor_ref", "scope_sha256"),
        ),
        (
            ("health_id", "health_generation_sha256"),
            "local_dashboard_worker_health",
            ("health_id", "generation_sha256"),
        ),
    }
    assert {
        (
            tuple(e.parent.name for e in fk.elements),
            fk.referred_table.name,
            tuple(e.column.name for e in fk.elements),
        )
        for fk in table.foreign_key_constraints
    } == expected
    for fk in table.foreign_key_constraints:
        assert fk.ondelete in (None, "RESTRICT") and fk.onupdate in (None, "RESTRICT")
        for element in fk.elements:
            assert element.parent.type.length == element.column.type.length


@pytest.fixture
def migration(monkeypatch):
    def load():
        path = ROOT / "local_migrations/versions/20261026_l04_collection.py"
        assert path.is_file(), "l04 migration missing"
        spec = importlib.util.spec_from_file_location("collection_l04_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        catalog = Catalog()
        catalog.tables.update(dashboard_metadata.tables)
        monkeypatch.setattr(module, "inspect", lambda _: catalog)
        monkeypatch.setattr(module._validation, "inspect", lambda _: catalog)
        monkeypatch.setattr(module._validation._baseline, "inspect", lambda _: catalog)
        monkeypatch.setattr(module, "op", SimpleNamespace(get_bind=lambda: catalog.connection))
        return module, catalog

    return load


def test_fresh_restart_empty_downgrade_preserves_all_older_objects(migration):
    module, catalog = migration()
    before = dict(catalog.tables)
    catalog.populated.update(before)
    assert (module.revision, module.down_revision) == ("20261026_l04", "20261026_l03")
    module.upgrade()
    assert set(catalog.tables) == set(before) | NAMES
    emitted = list(catalog.ddl)
    module.upgrade()
    assert catalog.ddl == emitted
    module.downgrade()
    assert catalog.tables == before


@pytest.mark.parametrize("boundary", sorted(NAMES))
def test_restart_after_each_durable_create(migration, boundary):
    module, catalog = migration()
    catalog.interrupt = boundary
    with pytest.raises(RuntimeError, match="interruption"):
        module.upgrade()
    module.upgrade()
    assert NAMES <= set(catalog.tables)
    assert sum("CREATE TABLE " + boundary + " " in sql for sql in catalog.ddl) == 1


@pytest.mark.parametrize(
    "drift",
    [
        "engine",
        "charset",
        "collation",
        "columns",
        "type",
        "nullable",
        "pk",
        "unique",
        "fk",
        "check",
        "default",
        "cascade",
        "unenforced",
        "index",
    ],
)
def test_incompatible_survivor_refuses_before_any_new_ddl(migration, drift):
    module, catalog = migration()
    module.upgrade()
    del catalog.tables["local_dashboard_collection_institution"]
    before = list(catalog.ddl)
    catalog.drift = drift
    with pytest.raises(RuntimeError, match="incompatible"):
        module.upgrade()
    assert catalog.ddl == before


@pytest.mark.parametrize("name", sorted(NAMES))
def test_any_new_table_row_refuses_all_drops(migration, name):
    module, catalog = migration()
    module.upgrade()
    before = list(catalog.ddl)
    catalog.populated.add(name)
    with pytest.raises(RuntimeError, match="evidence"):
        module.downgrade()
    assert catalog.ddl == before


def test_swapped_named_foreign_mappings_rejected_before_ddl(migration, monkeypatch):
    module, catalog = migration()
    module.upgrade()
    original = catalog.get_foreign_keys

    def foreign(name):
        values = original(name)
        if name == "local_dashboard_collection_request":
            plan = next(v for v in values if v["constrained_columns"] == ["plan_id"])
            job = next(v for v in values if v["constrained_columns"] == ["job_id"])
            plan["name"], job["name"] = job["name"], plan["name"]
        return values

    monkeypatch.setattr(catalog, "get_foreign_keys", foreign)
    before = list(catalog.ddl)
    with pytest.raises(RuntimeError, match="incompatible"):
        module.upgrade()
    assert catalog.ddl == before


@pytest.mark.parametrize(
    "boundary", ["ix_coll_request_due", "ix_coll_request_snapshot", "ix_coll_health_worker"]
)
def test_restart_after_committed_secondary_index(migration, boundary):
    module, catalog = migration()
    catalog.interrupt = boundary
    with pytest.raises(RuntimeError, match="interruption"):
        module.upgrade()
    before = list(catalog.ddl)
    module.upgrade()
    assert sum("CREATE INDEX " + boundary + " " in sql for sql in catalog.ddl) == 1
    assert len(catalog.ddl) >= len(before)


@pytest.mark.parametrize("completed", [False, True])
def test_fk_support_index_is_accepted_only_while_covering_index_missing(
    migration, monkeypatch, completed
):
    module, catalog = migration()
    module.upgrade()
    if not completed:
        del catalog.indexes["ix_coll_request_snapshot"]
    original = catalog.get_indexes

    def indexes(name):
        values = original(name)
        if name == "local_dashboard_collection_request" and (
            completed or "ix_coll_request_snapshot" not in catalog.indexes
        ):
            values.append(
                dict(
                    name="fk_coll_request_snapshot",
                    column_names=["dashboard_snapshot_id", "actor_ref", "scope_sha256"],
                    unique=False,
                )
            )
        return values

    monkeypatch.setattr(catalog, "get_indexes", indexes)
    before = list(catalog.ddl)
    if completed:
        with pytest.raises(RuntimeError, match="incompatible"):
            module.upgrade()
        assert catalog.ddl == before
    else:
        module.upgrade()
        assert "ix_coll_request_snapshot" in catalog.indexes


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
@pytest.mark.parametrize("version", [None, (8, 0, 36), (9, 0, 0)])
def test_connection_guard_rejects_unvalidated_version_before_ddl(migration, direction, version):
    module, catalog = migration()
    catalog.connection.dialect.server_version_info = version
    with pytest.raises(RuntimeError, match="injected MySQL 8.4"):
        getattr(module, direction)()
    assert catalog.ddl == []


def test_collection_timestamps_reuse_exact_microsecond_utc_type():
    from datetime import UTC, datetime

    table = schema().local_collection_request
    kind = table.c.submitted_at_utc.type
    assert "DATETIME(6)" in str(CreateTable(table).compile(dialect=mysql.dialect()))
    stamp = datetime(2026, 10, 27, microsecond=123456, tzinfo=UTC)
    assert kind.process_bind_param(stamp, mysql.dialect()).microsecond == 123456
    with pytest.raises(ValueError, match="UTC"):
        kind.process_bind_param(stamp.replace(tzinfo=None), mysql.dialect())
