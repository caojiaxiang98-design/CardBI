"""Archive metadata and durable-DDL simulations, never database SQL."""

import importlib
import importlib.util
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import CheckConstraint, UniqueConstraint
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateTable

from cardbi.local_validation.dashboard.schema import dashboard_metadata
from cardbi.local_validation.dashboard.collection_schema import collection_metadata
from cardbi.local_validation.schema import local_metadata, UTCDateTime
from tests.unit.local_validation.dashboard.test_schema import Catalog

ROOT = Path(__file__).resolve().parents[4]
NAMES = {
    "local_dashboard_archive",
    "local_dashboard_archive_institution",
    "local_dashboard_archive_filter",
    "local_dashboard_archive_audit",
}


def schema():
    assert importlib.util.find_spec("cardbi.local_validation.dashboard.archive_schema"), (
        "archive schema missing"
    )
    return importlib.import_module("cardbi.local_validation.dashboard.archive_schema")


def checks(table):
    return " ".join(str(c.sqltext) for c in table.constraints if isinstance(c, CheckConstraint))


def test_isolated_inventory_mysql_shape_and_index_budgets():
    before = (
        set(local_metadata.tables),
        set(dashboard_metadata.tables),
        set(collection_metadata.tables),
    )
    module = schema()
    assert set(module.archive_metadata.tables) == NAMES
    assert (
        set(local_metadata.tables),
        set(dashboard_metadata.tables),
        set(collection_metadata.tables),
    ) == before
    assert len(dashboard_metadata.tables) == 13 and len(collection_metadata.tables) == 4
    names = []
    for table in module.archive_metadata.sorted_tables:
        ddl = str(CreateTable(table).compile(dialect=mysql.dialect()))
        assert "ENGINE=InnoDB" in ddl and "utf8mb4_0900_bin" in ddl
        assert "JSON" not in ddl and "DEFAULT" not in ddl
        assert table.primary_key.columns.keys()
        for c in table.c:
            assert c.server_default is None
            if isinstance(c.type, mysql.BIGINT):
                assert c.type.unsigned and f"{c.name}>=0" in checks(table)
            if c.name.endswith("_at_utc"):
                assert isinstance(c.type, UTCDateTime)
        for constraint in table.constraints:
            assert constraint.name and len(str(constraint.name)) <= 64
            names.append(str(constraint.name))
        for index in [
            table.primary_key,
            *table.indexes,
            *(c for c in table.constraints if isinstance(c, UniqueConstraint)),
        ]:
            assert (
                sum(
                    c.type.length * 4 if isinstance(c.type, mysql.VARCHAR) else 8
                    for c in index.columns
                )
                <= 3072
            )
    assert len(names) == len(set(names))


def test_snapshot_fk_is_publication_not_full_dataset_scope():
    table = schema().local_dashboard_archive
    assert tuple(table.primary_key.columns.keys()) == ("archive_id",)
    foreign = {
        (
            tuple(e.parent.name for e in f.elements),
            f.referred_table.name,
            tuple(e.column.name for e in f.elements),
        )
        for f in table.foreign_key_constraints
    }
    assert foreign == {(("snapshot_id",), "local_dashboard_publication", ("snapshot_id",))}
    assert {
        "query_sha256",
        "dataset_sha256",
        "scope_sha256",
        "payload_sha256",
        "idempotency_key_sha256",
        "institution_count",
        "filter_count",
        "renderer_version",
        "css_version",
        "template_sha256",
        "css_sha256",
        "chart_sha256",
        "view_sha256",
        "artifact_id",
        "artifact_sha256",
        "byte_count",
        "receipt_id",
        "receipt_sha256",
    } <= set(table.c.keys())
    sql = checks(table)
    assert "<31" in sql and "<15" in sql and "comparison_end<window_start" in sql
    assert "20971520" in sql and "state<>'ready'" in sql
    for field in (
        "template_sha256",
        "css_sha256",
        "chart_sha256",
        "view_sha256",
        "artifact_id",
        "artifact_sha256",
        "byte_count",
        "receipt_id",
        "receipt_sha256",
    ):
        assert f"{field} IS NOT NULL" in sql
    uniques = {
        tuple(c.columns.keys()) for c in table.constraints if isinstance(c, UniqueConstraint)
    }
    assert ("actor_ref", "idempotency_key_sha256") in uniques


def test_filter_identity_and_merchant_null_arity():
    module = schema()
    table = module.local_dashboard_archive_filter
    assert tuple(table.primary_key.columns.keys()) == ("archive_id", "dimension", "ordinal")
    assert table.c.source_value.type.length == 128 and table.c.merchant_id.type.length == 255
    sql = checks(table)
    for field in (
        "payment_channel_ids",
        "owning_channel_ids",
        "merchant_keys",
        "currencies",
        "card_types",
        "payment_type_ids",
        "three_ds_tags",
    ):
        assert repr(field) in sql
    assert "ordinal<100" in sql and "source_value IS NULL" in sql and "merchant_id IS NULL" in sql
    assert "REGEXP_LIKE(source_value,'^[A-Z]{3}$','c')" in sql
    assert any(
        tuple(e.parent.name for e in f.elements) == ("archive_id", "merchant_institution_id")
        and f.referred_table.name == "local_dashboard_archive_institution"
        for f in table.foreign_key_constraints
    )
    for f in table.foreign_key_constraints:
        assert f.ondelete in (None, "RESTRICT")


def test_audit_identity_policy_and_expiry_are_explicit():
    table = schema().local_dashboard_archive_audit
    assert tuple(table.primary_key.columns.keys()) == ("event_id",)
    assert {
        "actor_ref",
        "snapshot_id",
        "query_sha256",
        "correlation_id",
        "purpose",
        "kind",
        "field_policy",
        "byte_limit",
        "expires_at_utc",
        "occurred_at_utc",
    } <= set(table.c.keys())
    assert "current_filtered_dashboard" in checks(table) and "download" in checks(table)
    assert "occurred_at_utc<expires_at_utc" in checks(table)
    assert any(
        tuple(e.parent.name for e in f.elements)
        == ("archive_id", "actor_ref", "snapshot_id", "query_sha256")
        for f in table.foreign_key_constraints
    )


@pytest.fixture
def migration(monkeypatch):
    def load():
        path = ROOT / "local_migrations/versions/20261026_l05_dashboard_archive.py"
        assert path.is_file(), "l05 migration missing"
        spec = importlib.util.spec_from_file_location("archive_l05_unit", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        catalog = Catalog()
        catalog.tables.update(dashboard_metadata.tables)
        catalog.tables.update(collection_metadata.tables)
        monkeypatch.setattr(module, "inspect", lambda _: catalog)
        monkeypatch.setattr(module._validation, "inspect", lambda _: catalog)
        monkeypatch.setattr(module._validation._baseline, "inspect", lambda _: catalog)
        monkeypatch.setattr(module, "op", SimpleNamespace(get_bind=lambda: catalog.connection))
        return module, catalog

    return load


def test_restart_and_empty_downgrade_preserve_old_evidence(migration):
    module, catalog = migration()
    before = dict(catalog.tables)
    catalog.populated.update(before)
    assert (module.revision, module.down_revision) == ("20261026_l05", "20261026_l04")
    module.upgrade()
    assert set(catalog.tables) == set(before) | NAMES
    emitted = list(catalog.ddl)
    module.upgrade()
    assert catalog.ddl == emitted
    module.downgrade()
    assert catalog.tables == before


@pytest.mark.parametrize(
    "boundary", [*sorted(NAMES), "ix_arch_due", "ix_arch_expiry", "ix_arch_audit_lookup"]
)
def test_durable_create_and_secondary_index_restart(migration, boundary):
    module, catalog = migration()
    catalog.interrupt = boundary
    with pytest.raises(RuntimeError, match="interruption"):
        module.upgrade()
    module.upgrade()
    assert NAMES <= set(catalog.tables)
    assert (
        sum(
            bool(re.search(r"^\s*CREATE (?:TABLE|INDEX) " + re.escape(boundary) + r"\s", sql))
            for sql in catalog.ddl
        )
        == 1
    )


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
@pytest.mark.parametrize(
    "drift",
    [
        "engine",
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
def test_incompatible_survivor_never_repairs_before_ddl(migration, direction, drift):
    module, catalog = migration()
    module.upgrade()
    del catalog.tables["local_dashboard_archive_filter"]
    before = list(catalog.ddl)
    catalog.drift = drift
    with pytest.raises(RuntimeError, match="incompatible"):
        getattr(module, direction)()
    assert catalog.ddl == before


@pytest.mark.parametrize("name", sorted(NAMES))
def test_any_new_row_prevents_first_drop(migration, name):
    module, catalog = migration()
    module.upgrade()
    before = list(catalog.ddl)
    catalog.populated.add(name)
    with pytest.raises(RuntimeError, match="evidence"):
        module.downgrade()
    assert catalog.ddl == before


@pytest.mark.parametrize("completed", [False, True])
def test_temporary_fk_index_only_when_authored_cover_missing(migration, monkeypatch, completed):
    module, catalog = migration()
    module.upgrade()
    if not completed:
        del catalog.indexes["ix_arch_audit_identity"]
    original = catalog.get_indexes

    def indexes(name):
        values = original(name)
        if name == "local_dashboard_archive_audit" and (
            completed or "ix_arch_audit_identity" not in catalog.indexes
        ):
            values.append(
                dict(
                    name="fk_arch_audit_identity",
                    column_names=["archive_id", "actor_ref", "snapshot_id", "query_sha256"],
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
        assert "ix_arch_audit_identity" in catalog.indexes


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
@pytest.mark.parametrize("version", [None, (8, 0, 36), (9, 0, 0)])
def test_unvalidated_connection_rejected_before_any_ddl(migration, direction, version):
    module, catalog = migration()
    catalog.connection.dialect.server_version_info = version
    with pytest.raises(RuntimeError, match="injected MySQL 8.4"):
        getattr(module, direction)()
    assert catalog.ddl == []


def test_named_filter_foreign_mapping_cannot_be_swapped(migration, monkeypatch):
    module, catalog = migration()
    module.upgrade()
    original = catalog.get_foreign_keys

    def foreign(name):
        values = original(name)
        if name == "local_dashboard_archive_filter":
            left, right = values
            left["name"], right["name"] = right["name"], left["name"]
        return values

    monkeypatch.setattr(catalog, "get_foreign_keys", foreign)
    before = list(catalog.ddl)
    with pytest.raises(RuntimeError, match="incompatible"):
        module.upgrade()
    assert catalog.ddl == before


def test_archive_time_precision_and_naive_datetime_rejection():
    from datetime import UTC, datetime

    column = schema().local_dashboard_archive.c.created_at_utc
    stamp = datetime(2026, 10, 27, microsecond=123456, tzinfo=UTC)
    assert column.type.process_bind_param(stamp, mysql.dialect()).microsecond == 123456
    with pytest.raises(ValueError, match="UTC"):
        column.type.process_bind_param(stamp.replace(tzinfo=None), mysql.dialect())
