"""Qualification against a reflected catalog; no database or source access."""

from types import SimpleNamespace

import pytest
from sqlalchemy import UniqueConstraint
from sqlalchemy.engine import make_url

from cardbi.local_validation.dashboard import qualification_validation as v
from cardbi.local_validation.schema import local_metadata, local_version_table
from tests.unit.local_validation.test_control_migration import Catalog
from tests.unit.local_validation.test_storage import synthetic_settings
from tests.unit.local_validation.dashboard.test_qualification_grants import worker_rows


class QualificationCatalog(Catalog):
    def __init__(self):
        super().__init__()
        self.tables = {t.name: t for t in (*v._tables(), local_version_table)}
        self.reflected_indexes = {
            name: [
                dict(name=str(i.name), column_names=list(i.columns.keys()), unique=bool(i.unique))
                for i in table.indexes
            ]
            + [
                dict(name=str(c.name), column_names=list(c.columns.keys()), unique=True)
                for c in table.constraints
                if isinstance(c, UniqueConstraint)
            ]
            for name, table in self.tables.items()
        }

    def get_foreign_keys(self, name):
        rows = super().get_foreign_keys(name)
        for row, fk in zip(rows, self.tables[name].foreign_key_constraints):
            row["name"] = str(fk.name)
        return rows

    def get_unique_constraints(self, name):
        return [
            dict(name=str(c.name), column_names=list(c.columns.keys()))
            for c in self.tables[name].constraints
            if isinstance(c, UniqueConstraint)
        ]

    def get_indexes(self, name):
        return self.reflected_indexes[name]

    def add_support(self, name):
        for fk in self.tables[name].foreign_key_constraints:
            self.reflected_indexes[name].append(
                dict(
                    name=str(fk.name),
                    column_names=[e.parent.name for e in fk.elements],
                    unique=False,
                )
            )


@pytest.fixture
def qualify(tmp_path, monkeypatch):
    settings = synthetic_settings(tmp_path)
    catalog = QualificationCatalog()
    validator = v._migration_validator()
    for module in (v, validator, validator._baseline):
        monkeypatch.setattr(module, "inspect", lambda _: catalog)
    monkeypatch.setattr(v, "_migration_validator", lambda: validator)
    monkeypatch.setattr(v, "_qualify_lock_columns", lambda _: None)

    class Connection:
        dialect = catalog.connection.dialect

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, statement, parameters=None):
            sql = str(statement)
            assert sql.startswith(("SELECT", "SHOW GRANTS"))
            if "CURRENT_USER" in sql and sql.startswith("SELECT"):
                return SimpleNamespace(
                    one=lambda: ("cardbi_local_worker@localhost", "NONE", "cardbi_local_validation")
                )
            if sql.startswith("SHOW GRANTS"):
                return [(row,) for row in worker_rows()]
            if "version_num" in sql:
                return SimpleNamespace(
                    scalars=lambda: SimpleNamespace(all=lambda: ["20261105_l06"])
                )
            return catalog.execute(statement, parameters)

    Connection.dialect.server_version_info = (8, 4, 0)
    engine = SimpleNamespace(url=make_url(settings.worker_dsn), connect=Connection)
    return catalog, lambda: v._database_facts(settings, engine)


def test_qualification_accepts_only_legacy_fk_support_indexes(qualify):
    catalog, run = qualify
    assert len(catalog.tables) == 42
    original_indexes = {name: set(t.indexes) for name, t in local_metadata.tables.items()}
    baseline = run()
    for name in local_metadata.tables:
        catalog.add_support(name)
    assert run() == baseline
    assert {name: set(t.indexes) for name, t in local_metadata.tables.items()} == original_indexes
    assert not catalog.ddl


@pytest.mark.parametrize(
    "mutation",
    [
        {"name": "unknown_index"},
        {"unique": True},
        {"column_names": ["active_attempt_id"]},
        {"column_names": ["active_attempt_id", "source_unit_id"]},
        {"column_names": ["source_unit_id", "active_attempt_id", "job_id"]},
        {"dialect_options": {"mysql_length": {"source_unit_id": 12}}},
        {"dialect_options": {"mysql_prefix": "FULLTEXT"}},
        {"dialect_options": {"mysql_with_parser": "ngram"}},
        {"column_sorting": {"source_unit_id": ("desc",)}},
        {"expressions": ["lower(source_unit_id)"]},
    ],
)
def test_qualification_refuses_incompatible_legacy_support(qualify, mutation):
    catalog, run = qualify
    catalog.reflected_indexes["local_source_unit"].append(
        dict(
            name="fk_local_source_unit_active_attempt",
            column_names=["source_unit_id", "active_attempt_id"],
            unique=False,
        )
        | mutation
    )
    with pytest.raises((RuntimeError, v.QualificationUnavailable)):
        run()


def test_qualification_support_cannot_replace_missing_authored_index(qualify):
    catalog, run = qualify
    catalog.add_support("local_source_unit")
    catalog.reflected_indexes["local_event"] = []
    with pytest.raises(RuntimeError, match="missing index"):
        run()


@pytest.mark.parametrize("drift", ["cascade", "unenforced", "literal_case"])
def test_qualification_preserves_fk_and_check_validation(qualify, drift):
    catalog, run = qualify
    for name in local_metadata.tables:
        catalog.add_support(name)
    catalog.drift = drift
    with pytest.raises(RuntimeError, match="incompatible"):
        run()


def test_qualification_refuses_dashboard_fk_support_indexes(qualify):
    catalog, run = qualify
    catalog.add_support("local_dashboard_input")
    with pytest.raises(RuntimeError, match="incompatible index"):
        run()


@pytest.mark.parametrize(
    "mutation",
    [
        {"name": "unexpected_fk"},
        {"options": {"onupdate": "CASCADE"}},
        {"referred_schema": "other_schema"},
        {"referred_columns": ["active_slot"]},
    ],
)
def test_qualification_support_does_not_mask_foreign_key_drift(qualify, mutation):
    catalog, run = qualify
    catalog.add_support("local_source_unit")
    original = catalog.get_foreign_keys

    def foreign_keys(name):
        rows = original(name)
        if name == "local_source_unit":
            rows[0].update(mutation)
        return rows

    catalog.get_foreign_keys = foreign_keys
    with pytest.raises(RuntimeError, match="incompatible"):
        run()


@pytest.mark.parametrize(
    "sql",
    [
        "timeout_seconds BETWEEN 61 AND 3600",
        "timeout_seconds BETWEEN 60 AND 3601",
        "timeout_seconds>=60 OR timeout_seconds<=3600",
    ],
)
def test_qualification_legacy_timeout_bounds_remain_strict(qualify, sql):
    catalog, run = qualify
    original = catalog.get_check_constraints

    def checks(name):
        rows = original(name)
        if name == "local_plan":
            for row in rows:
                if "timeout_seconds" in row["sqltext"]:
                    row["sqltext"] = sql
        return rows

    catalog.get_check_constraints = checks
    with pytest.raises(RuntimeError, match="incompatible"):
        run()


def test_qualification_timeout_normalization_preserves_literals():
    sql = "reason='timeout_seconds BETWEEN 60 AND 3600'"
    assert v._qualification_check_sql(sql) == sql
