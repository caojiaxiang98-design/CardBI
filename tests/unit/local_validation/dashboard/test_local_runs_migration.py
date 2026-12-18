"""l06 migration/shape simulations only; no real connections or source calls."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import CheckConstraint, UniqueConstraint
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateTable

from cardbi.local_validation.dashboard.local_runs.schema import metadata
from tests.unit.local_validation.dashboard.test_schema import Catalog

ROOT = Path(__file__).resolve().parents[4]


def load():
    path = ROOT / "local_migrations/versions/20261105_l06_local_runs.py"
    spec = importlib.util.spec_from_file_location("local_runs_l06_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_named_foreign_keys_have_authored_covering_indexes():
    expected = {"fk_ldunit_run", "fk_ldevent_run", "fk_ldevent_unit"}
    assert {fk.name for table in metadata.tables.values()
            for fk in table.foreign_key_constraints} == expected
    for table in metadata.tables.values():
        indexes = [tuple(i.columns.keys()) for i in table.indexes]
        indexes += [tuple(c.columns.keys()) for c in table.constraints
                    if isinstance(c, UniqueConstraint)]
        for fk in table.foreign_key_constraints:
            columns = tuple(e.parent.name for e in fk.elements)
            assert any(index[:len(columns)] == columns for index in indexes)
    ddl = "\n".join(str(CreateTable(t).compile(dialect=mysql.dialect()))
                    for t in metadata.sorted_tables)
    assert "CONSTRAINT fk_ldunit_run FOREIGN KEY" in ddl
    assert "BETWEEN" not in ddl


def test_all_checks_use_unchanged_l03_closed_grammar():
    module = load()
    for table in metadata.sorted_tables:
        for check in table.constraints:
            if isinstance(check, CheckConstraint):
                assert module._validation._checks._check_shape(str(check.sqltext))


@pytest.fixture
def migration(monkeypatch):
    module = load()
    catalog = Catalog()
    for table in module._BASELINE:
        catalog.tables[table.name] = table
        for index in table.indexes:
            catalog.indexes[index.name] = tuple(index.columns.keys())
    monkeypatch.setattr(module, "inspect", lambda _: catalog)
    monkeypatch.setattr(module._validation, "inspect", lambda _: catalog)
    monkeypatch.setattr(module._validation._baseline, "inspect", lambda _: catalog)
    monkeypatch.setattr(module, "op", SimpleNamespace(get_bind=lambda: catalog.connection))
    # Alembic controls revision stamping; this synthetic catalog tests DDL only.
    monkeypatch.setattr(module, "_assert_head", lambda *_: None)
    return module, catalog


def test_fresh_restart_and_empty_downgrade(migration):
    module, catalog = migration
    assert (module.revision, module.down_revision) == ("20261105_l06", "20261026_l05")
    before = dict(catalog.tables)
    module.upgrade()
    assert set(catalog.tables) == set(before) | set(metadata.tables)
    ddl = list(catalog.ddl)
    module.upgrade()
    assert catalog.ddl == ddl
    module.downgrade()
    assert catalog.tables == before


@pytest.mark.parametrize("boundary", [*metadata.tables, "ix_ldevent_unit"])
def test_durable_create_restart(migration, boundary):
    module, catalog = migration
    catalog.interrupt = boundary
    with pytest.raises(RuntimeError, match="interruption"):
        module.upgrade()
    module.upgrade()
    assert set(metadata.tables) <= set(catalog.tables)


@pytest.mark.parametrize("name", list(metadata.tables))
def test_any_ledger_evidence_blocks_all_drops(migration, name):
    module, catalog = migration
    module.upgrade()
    catalog.populated.add(name)
    before = list(catalog.ddl)
    with pytest.raises(RuntimeError, match="evidence"):
        module.downgrade()
    assert catalog.ddl == before


def test_survivor_drift_and_missing_baseline_stop_before_ddl(migration):
    module, catalog = migration
    module.upgrade()
    before = list(catalog.ddl)
    catalog.drift = "fk"
    with pytest.raises(RuntimeError):
        module.upgrade()
    assert catalog.ddl == before
    catalog.drift = None
    del catalog.tables[module._BASELINE[0].name]
    with pytest.raises(RuntimeError, match="baseline"):
        module.upgrade()
    assert catalog.ddl == before


def test_exact_head_guard_does_not_accept_l05_for_downgrade():
    module = load()
    connection = SimpleNamespace(execute=lambda _: SimpleNamespace(scalars=lambda: ("20261026_l05",)))
    module._assert_head(connection, "20261026_l05")
    with pytest.raises(RuntimeError, match="head"):
        module._assert_head(connection, "20261105_l06")


def test_mysql_version_guard_rejects_without_any_ddl(monkeypatch):
    module = load()
    connection = SimpleNamespace(dialect=SimpleNamespace(name="mysql", server_version_info=(8, 0, 40)))
    monkeypatch.setattr(module, "op", SimpleNamespace(get_bind=lambda: connection))
    with pytest.raises(RuntimeError, match="8.4"):
        module.upgrade()
