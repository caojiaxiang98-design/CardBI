"""Run real migration DDL through a synthetic MySQL catalog, never a database."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import Boolean, CheckConstraint, UniqueConstraint, create_mock_engine
from sqlalchemy.dialects.mysql import TINYINT
from sqlalchemy.schema import CreateIndex, CreateTable, DropIndex, DropTable
from sqlalchemy.sql.elements import TextClause

from cardbi.local_validation.schema import QUEUE_GATE_ID, local_l01_metadata

ROOT = Path(__file__).resolve().parents[3]
ADDED = ("local_control_request", "local_control_value")
INDEXES = ("ix_local_event_action_time_event", "ix_local_event_correlation_time_event")


class Catalog:
    """Reflection-shaped fixture preserving emitted DDL and durable interruptions."""

    def __init__(self):
        self.tables = dict(local_l01_metadata.tables)
        self.indexes = {}
        self.populated = set()
        self.drift = None
        self.interrupt = None
        self.ddl = []
        self.connection = create_mock_engine("mysql+pymysql://", self.execute)

    def execute(self, statement, parameters=None):
        if isinstance(statement, CreateTable):
            self.tables[statement.element.name] = statement.element
        elif isinstance(statement, DropTable):
            del self.tables[statement.element.name]
        elif isinstance(statement, CreateIndex):
            self.indexes[statement.element.name] = tuple(statement.element.columns.keys())
        elif isinstance(statement, DropIndex):
            del self.indexes[statement.element.name]
        elif isinstance(statement, TextClause):
            table = self.tables[parameters["table_name"]]
            rows = [
                (str(c.name), "NO" if self.drift == "unenforced" else "YES")
                for c in table.constraints
                if isinstance(c, CheckConstraint)
            ]
            return SimpleNamespace(all=lambda: rows)
        else:
            table = statement.get_final_froms()[0]
            seed_not_excluded = (
                table.name == "local_event"
                and QUEUE_GATE_ID not in statement.compile().params.values()
            )
            return SimpleNamespace(
                first=lambda: (
                    ("evidence",) if table.name in self.populated or seed_not_excluded else None
                )
            )
        self.ddl.append(str(statement.compile(dialect=self.connection.dialect)))
        if self.interrupt == statement.element.name:
            self.interrupt = None
            raise RuntimeError("synthetic durable DDL interruption")

    def get_table_names(self):
        return list(self.tables)

    def get_table_options(self, name):
        return {"mysql_engine": "InnoDB", "mysql_collate": "utf8mb4_0900_bin"}

    def get_columns(self, name):
        return [
            dict(
                name=c.name,
                type=TINYINT(1) if isinstance(c.type, Boolean) else c.type,
                nullable=c.nullable,
                default="0" if self.drift == "default" else None,
            )
            for c in self.tables[name].c
        ]

    def get_pk_constraint(self, name):
        return {"constrained_columns": list(self.tables[name].primary_key.columns.keys())}

    def get_unique_constraints(self, name):
        return [
            {"column_names": list(c.columns.keys())}
            for c in self.tables[name].constraints
            if isinstance(c, UniqueConstraint)
        ]

    def get_foreign_keys(self, name):
        return [
            dict(
                constrained_columns=[fk.parent.name for fk in c.elements],
                referred_table=c.elements[0].column.table.name,
                referred_columns=[fk.column.name for fk in c.elements],
                options={"ondelete": "CASCADE"} if self.drift == "cascade" else {},
            )
            for c in self.tables[name].foreign_key_constraints
        ]

    def get_check_constraints(self, name):
        result = [
            dict(
                name=str(c.name),
                sqltext=str(
                    c.sqltext.compile(
                        dialect=self.connection.dialect,
                        compile_kwargs={"literal_binds": True, "include_table": False},
                    )
                ),
            )
            for c in self.tables[name].constraints
            if isinstance(c, CheckConstraint)
        ]
        if self.drift == "literal_case":
            for item in result:
                item["sqltext"] = item["sqltext"].replace("'preview'", "'PREVIEW'")
        return result

    def get_indexes(self, name):
        return (
            [
                dict(name=key, column_names=list(value), unique=False)
                for key, value in self.indexes.items()
            ]
            if name == "local_event"
            else []
        )


@pytest.fixture
def migration(monkeypatch):
    def load():
        path = ROOT / "local_migrations/versions/20261020_l02_controls.py"
        assert path.is_file(), "l02 migration is missing"
        spec = importlib.util.spec_from_file_location("control_l02_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        catalog = Catalog()
        monkeypatch.setattr(module, "inspect", lambda _: catalog)
        monkeypatch.setattr(module._baseline, "inspect", lambda _: catalog)
        monkeypatch.setattr(module, "op", SimpleNamespace(get_bind=lambda: catalog.connection))
        return module, catalog

    return load


def test_upgrade_emits_only_two_tables_and_two_event_indexes(migration):
    module, catalog = migration()
    module.upgrade()
    assert len(catalog.ddl) == 4
    assert all(any(name in sql for name in (*ADDED, *INDEXES)) for sql in catalog.ddl)
    assert set(catalog.tables) == set(local_l01_metadata.tables) | set(ADDED)
    before = tuple(catalog.ddl)
    module.upgrade()
    assert tuple(catalog.ddl) == before


@pytest.mark.parametrize("boundary", [*ADDED, *INDEXES])
def test_restart_after_each_durable_ddl_never_recreates_it(migration, boundary):
    module, catalog = migration()
    catalog.interrupt = boundary
    with pytest.raises(RuntimeError, match="durable DDL interruption"):
        module.upgrade()
    module.upgrade()
    assert len(catalog.ddl) == 4
    assert set(catalog.indexes) == set(INDEXES)


@pytest.mark.parametrize("drift", ["default", "cascade", "unenforced", "literal_case"])
def test_restart_rejects_incompatible_controls_before_further_ddl(migration, drift):
    module, catalog = migration()
    catalog.interrupt = ADDED[0]
    with pytest.raises(RuntimeError, match="interruption"):
        module.upgrade()
    before = tuple(catalog.ddl)
    catalog.drift = drift
    with pytest.raises(RuntimeError, match="incompatible"):
        module.upgrade()
    assert tuple(catalog.ddl) == before


def test_restart_rejects_wrong_event_index_before_any_new_ddl(migration):
    module, catalog = migration()
    catalog.indexes[INDEXES[0]] = ("action", "event_id", "occurred_at_utc")
    with pytest.raises(RuntimeError, match="incompatible"):
        module.upgrade()
    assert not catalog.ddl


@pytest.mark.parametrize("populated", ADDED)
def test_nonempty_downgrade_has_zero_destructive_ddl(migration, populated):
    module, catalog = migration()
    module.upgrade()
    before = tuple(catalog.ddl)
    catalog.populated.add(populated)
    with pytest.raises(RuntimeError, match="evidence"):
        module.downgrade()
    assert tuple(catalog.ddl) == before


@pytest.mark.parametrize("populated", tuple(local_l01_metadata.tables))
def test_any_baseline_evidence_refuses_before_first_l02_drop(migration, populated):
    module, catalog = migration()
    module.upgrade()
    before = tuple(catalog.ddl)
    catalog.populated.add(populated)
    with pytest.raises(RuntimeError, match="evidence"):
        module.downgrade()
    assert tuple(catalog.ddl) == before
    assert set(catalog.tables) == set(local_l01_metadata.tables) | set(ADDED)
    assert set(catalog.indexes) == set(INDEXES)


@pytest.mark.parametrize("operation", ["upgrade", "downgrade"])
@pytest.mark.parametrize("drift", ["grouping", "reversed_bounds", "scalar_grouping"])
def test_grouping_only_comparison_drift_refuses_before_any_ddl(
    migration, monkeypatch, operation, drift
):
    module, catalog = migration()
    module.upgrade()
    if operation == "upgrade":
        # A surviving header from an interrupted upgrade, with DDL still due.
        del catalog.tables["local_control_value"]
        catalog.indexes.clear()
    original = catalog.get_check_constraints

    def reflected(name):
        checks = original(name)
        for check in checks:
            if check["name"] == "ck_local_control_request_control_comparison":
                authored = check["sqltext"]
                if drift == "grouping":
                    check["sqltext"] = authored.replace(
                        "AND (comparison_end<window_start OR comparison_start>window_end))",
                        "AND comparison_end<window_start OR comparison_start>window_end)",
                    )
                elif drift == "reversed_bounds":
                    check["sqltext"] = authored.replace(
                        "comparison_start<=comparison_end", "comparison_start>=comparison_end"
                    )
                else:
                    check["sqltext"] = authored.replace(
                        "(TO_DAYS(window_end)-TO_DAYS(window_start))="
                        "(TO_DAYS(comparison_end)-TO_DAYS(comparison_start))",
                        "TO_DAYS(window_end)-(TO_DAYS(window_start)="
                        "TO_DAYS(comparison_end))-TO_DAYS(comparison_start)",
                    )
                assert check["sqltext"] != authored
        return checks

    monkeypatch.setattr(catalog, "get_check_constraints", reflected)
    before = tuple(catalog.ddl)
    with pytest.raises(RuntimeError, match="incompatible"):
        getattr(module, operation)()
    assert tuple(catalog.ddl) == before


def test_harmless_redundant_check_grouping_restarts_without_ddl(migration, monkeypatch):
    module, catalog = migration()
    module.upgrade()
    original = catalog.get_check_constraints

    def reflected(name):
        checks = original(name)
        for check in checks:
            check["sqltext"] = "(( " + check["sqltext"] + " ))"
        return checks

    monkeypatch.setattr(catalog, "get_check_constraints", reflected)
    before = tuple(catalog.ddl)
    module.upgrade()
    assert tuple(catalog.ddl) == before


def test_review_reversed_comparison_counterexample_is_a_real_grouping_change():
    from datetime import date

    start, end = date(2026, 8, 10), date(2026, 8, 11)
    comparison_start, comparison_end = date(2026, 8, 20), date(2026, 8, 1)
    ordered = comparison_start <= comparison_end
    equal_length = (end - start).days == (comparison_end - comparison_start).days
    before = comparison_end < start
    after = comparison_start > end
    assert (ordered and equal_length and (before or after)) is False
    assert ((ordered and equal_length and before) or after) is True


def test_empty_downgrade_preserves_original_tables_and_event(migration):
    module, catalog = migration()
    module.upgrade()
    module.downgrade()
    assert set(catalog.tables) == set(local_l01_metadata.tables)
    assert not catalog.indexes
    drops = catalog.ddl[4:]
    assert len(drops) == 4
    assert all("DROP" in statement for statement in drops)


@pytest.mark.parametrize("boundary", [*ADDED, *INDEXES])
def test_interrupted_empty_downgrade_resumes_only_remaining_objects(migration, boundary):
    module, catalog = migration()
    module.upgrade()
    catalog.interrupt = boundary
    with pytest.raises(RuntimeError, match="durable DDL interruption"):
        module.downgrade()
    module.downgrade()
    assert set(catalog.tables) == set(local_l01_metadata.tables)
    assert not catalog.indexes
    assert len(catalog.ddl) == 8


@pytest.mark.parametrize(
    "constraint,reflected_sql",
    [
        (
            "ck_local_control_request_control_comparison",
            "(((`comparison_start` is null) and (`comparison_end` is null)) or "
            "((`comparison_start` is not null) and (`comparison_end` is not null) "
            "and (`comparison_start` <= `comparison_end`) and "
            "((to_days(`window_end`) - to_days(`window_start`)) = "
            "(to_days(`comparison_end`) - to_days(`comparison_start`))) and "
            "((`comparison_end` < `window_start`) or (`comparison_start` > `window_end`))))",
        ),
        (
            "ck_local_control_request_control_expiry",
            "((`expires_at_utc` > `created_at_utc`) and "
            "(`expires_at_utc` <= (`created_at_utc` + interval 600 second)))",
        ),
    ],
)
@pytest.mark.parametrize("compatible", [True, False])
def test_real_mysql_canonical_date_checks_preserve_exact_semantics(
    migration, monkeypatch, constraint, reflected_sql, compatible
):
    # Parent's MySQL diagnostic identified these two canonical rewrites.
    # Fixtures are independent SQL, not generated by the authored schema.
    module, catalog = migration()
    original = catalog.get_check_constraints
    if not compatible:
        reflected_sql = (
            reflected_sql.replace("interval 600 second", "interval 601 second")
            if constraint.endswith("expiry")
            else reflected_sql.replace(" = ", " <> ")
        )

    def reflected(name):
        checks = original(name)
        for check in checks:
            if check["name"] == constraint:
                check["sqltext"] = reflected_sql
        return checks

    monkeypatch.setattr(catalog, "get_check_constraints", reflected)
    if compatible:
        module.upgrade()
        assert len(catalog.ddl) == 4
        module.upgrade()
        assert len(catalog.ddl) == 4
        module.downgrade()
        assert len(catalog.ddl) == 8
    else:
        with pytest.raises(RuntimeError, match="incompatible authored checks"):
            module.upgrade()
        before = tuple(catalog.ddl)
        with pytest.raises(RuntimeError, match="incompatible authored checks"):
            module.upgrade()
        assert tuple(catalog.ddl) == before
