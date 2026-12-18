"""Compile and run l03 against an in-memory reflection catalog; never SQL."""

import importlib
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import CheckConstraint, UniqueConstraint
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateTable

from cardbi.local_validation.schema import local_metadata, local_l01_metadata, UTCDateTime
from tests.unit.local_validation.test_control_migration import Catalog as BaselineCatalog

ROOT = Path(__file__).resolve().parents[4]
NAMES = {
    "local_dashboard_dataset",
    "local_dashboard_cell",
    "local_dashboard_input",
    "local_dashboard_member",
    "local_dashboard_dependency",
    "local_dashboard_pointer",
    "local_dashboard_build",
    "local_dashboard_build_institution",
    "local_dashboard_bucket",
    "local_dashboard_publication",
    "local_dashboard_build_freeze",
    "local_dashboard_build_input",
    "local_dashboard_build_dependency",
}


def schema():
    assert importlib.util.find_spec("cardbi.local_validation.dashboard.schema"), (
        "dashboard schema missing"
    )
    return importlib.import_module("cardbi.local_validation.dashboard.schema")


def test_separate_inventory_and_compile_all_new_tables_without_changing_history():
    before = set(local_metadata.tables), set(local_l01_metadata.tables)
    module = schema()
    assert set(module.dashboard_metadata.tables) == NAMES
    assert (set(local_metadata.tables), set(local_l01_metadata.tables)) == before
    assert not NAMES & set(local_metadata.tables)
    for table in module.dashboard_metadata.sorted_tables:
        ddl = str(CreateTable(table).compile(dialect=mysql.dialect()))
        assert table.primary_key.columns.keys()
        assert "ENGINE=InnoDB" in ddl and "CHARSET=utf8mb4" in ddl
        assert "COLLATE utf8mb4_0900_bin" in ddl or "COLLATE=utf8mb4_0900_bin" in ddl
        assert "JSON" not in ddl and "DEFAULT" not in ddl
        assert all(c.server_default is None for c in table.c)


def test_every_fact_dimension_is_relational_with_exact_money_and_identifier_limits():
    table = schema().local_dashboard_cell
    assert set(table.c.keys()) == {
        "snapshot_id",
        "cell_id",
        "business_date",
        "source_hour",
        "institution_id",
        "payment_channel_id",
        "owning_channel_id",
        "merchant_id",
        "currency",
        "transaction_type",
        "card_type",
        "bin6",
        "three_ds_tag",
        "payment_type_id",
        "response_code",
        "bucket_label",
        "bucket_version",
        "success_count",
        "failed_count",
        "attempt_amount",
        "success_amount",
    }
    assert tuple(table.primary_key.columns.keys()) == ("snapshot_id", "cell_id")
    assert table.c.merchant_id.type.length == 255
    assert table.c.payment_channel_id.type.length == 128
    assert table.c.currency.type.length == 3
    for name in ("attempt_amount", "success_amount"):
        assert (table.c[name].type.precision, table.c[name].type.scale) == (65, 2)
    for name in ("success_count", "failed_count", "source_hour"):
        assert table.c[name].type.unsigned
    checks = " ".join(str(c.sqltext) for c in table.constraints if isinstance(c, CheckConstraint))
    assert "source_hour<=23" in checks
    assert "success_amount<=attempt_amount" in checks
    assert any(
        tuple(i.columns.keys())
        == ("snapshot_id", "business_date", "institution_id", "currency", "payment_channel_id")
        for i in table.indexes
    )


def test_zero_input_headers_members_and_dependencies_have_typed_keys():
    module = schema()
    inputs, members = module.local_dashboard_input, module.local_dashboard_member
    assert {
        "source",
        "institution_id",
        "business_date",
        "input_version_id",
        "member_sha256",
        "dependency_sha256",
        "accepted_count",
        "complete",
    } <= set(inputs.c.keys())
    assert tuple(members.primary_key.columns.keys()) == (
        "snapshot_id",
        "input_version_id",
        "row_version_id",
    )
    assert {"canonical_digest", "business_date", "institution_id"} <= set(members.c.keys())
    assert "local_input_version.input_version_id" in {
        fk.target_fullname for fk in inputs.foreign_keys
    }
    assert "local_ods_row_version.row_version_id" in {
        fk.target_fullname for fk in members.foreign_keys
    }
    assert set(module.local_dashboard_dependency.c.keys()) == {
        "snapshot_id",
        "kind",
        "version",
        "sha256",
    }


def test_header_pointer_and_build_bind_actor_scope_and_durable_fencing():
    module = schema()
    header = module.local_dashboard_dataset
    assert {
        "actor_ref",
        "scope_sha256",
        "window_start",
        "window_end",
        "comparison_start",
        "comparison_end",
        "dataset_version",
        "dataset_sha256",
        "input_count",
        "member_count",
        "cell_count",
        "cutoff_utc",
        "source_time_state",
        "created_at_utc",
        "expires_at_utc",
        "publication_receipt_id",
        "publication_receipt_sha256",
    } <= set(header.c.keys())
    assert isinstance(header.c.cutoff_utc.type, UTCDateTime)
    pointer = module.local_dashboard_pointer
    assert tuple(pointer.primary_key.columns.keys()) == ("actor_ref", "scope_sha256")
    assert any(
        tuple(fk.parent.name for fk in c.elements) == ("snapshot_id", "actor_ref", "scope_sha256")
        for c in pointer.foreign_key_constraints
    )
    build = module.local_dashboard_build
    assert {
        "actor_ref",
        "state",
        "idempotency_key_sha256",
        "payload_sha256",
        "scope_sha256",
        "lease_owner",
        "lease_expires_at_utc",
        "lease_generation",
        "expected_generation",
    } <= set(build.c.keys())
    assert any(
        isinstance(c, UniqueConstraint)
        and tuple(c.columns.keys()) == ("actor_ref", "idempotency_key_sha256")
        for c in build.constraints
    )
    assert set(module.local_dashboard_build_institution.c.keys()) == {"build_id", "institution_id"}


class Catalog(BaselineCatalog):
    def __init__(self):
        super().__init__()
        self.tables = dict(local_metadata.tables)
        self.connection.dialect.server_version_info = (8, 4, 0)

    def get_table_options(self, name):
        return {
            "mysql_engine": "MyISAM" if self.drift == "engine" else "InnoDB",
            "mysql_collate": "utf8mb4_general_ci"
            if self.drift == "collation"
            else "utf8mb4_0900_bin",
            "mysql_default_charset": "latin1" if self.drift == "charset" else "utf8mb4",
        }

    def get_columns(self, name):
        values = super().get_columns(name)
        if self.drift == "columns":
            return values[1:]
        if self.drift == "type":
            values[0]["type"] = mysql.VARCHAR(9)
        if self.drift == "nullable":
            values[0]["nullable"] = not values[0]["nullable"]
        return values

    def get_pk_constraint(self, name):
        return (
            {"constrained_columns": []} if self.drift == "pk" else super().get_pk_constraint(name)
        )

    def get_unique_constraints(self, name):
        values = [
            dict(name=str(c.name), column_names=list(c.columns.keys()))
            for c in self.tables[name].constraints
            if isinstance(c, UniqueConstraint)
        ]
        return (
            values + [dict(name="forged", column_names=["actor_ref"])]
            if self.drift == "unique"
            else values
        )

    def get_indexes(self, name):
        values = [
            dict(name=key, column_names=list(columns), unique=False)
            for key, columns in self.indexes.items()
            if key in {i.name for i in self.tables[name].indexes}
        ]
        values += [
            dict(name=c["name"], column_names=c["column_names"], unique=True)
            for c in self.get_unique_constraints(name)
        ]
        if self.drift == "index":
            values.append(dict(name="forged", column_names=["snapshot_id"], unique=False))
        return values

    def get_foreign_keys(self, name):
        values = super().get_foreign_keys(name)
        for item, constraint in zip(values, self.tables[name].foreign_key_constraints):
            item["name"] = str(constraint.name)
        return [] if self.drift == "fk" else values

    def get_check_constraints(self, name):
        values = super().get_check_constraints(name)
        if self.drift == "check" and values:
            values[0]["sqltext"] = "1=1"
        return values


@pytest.fixture
def migration(monkeypatch):
    def load():
        path = ROOT / "local_migrations/versions/20261026_l03_dashboard.py"
        assert path.is_file(), "l03 migration missing"
        spec = importlib.util.spec_from_file_location("dashboard_l03_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        catalog = Catalog()
        monkeypatch.setattr(module, "inspect", lambda _: catalog)
        monkeypatch.setattr(module._baseline, "inspect", lambda _: catalog)
        monkeypatch.setattr(module, "op", SimpleNamespace(get_bind=lambda: catalog.connection))
        return module, catalog

    return load


def test_fresh_upgrade_and_restart_leave_l01_l02_untouched(migration):
    module, catalog = migration()
    before = dict(catalog.tables)
    catalog.populated.add("local_plan")  # l03 must not widen historical downgrade guards.
    assert (module.revision, module.down_revision) == ("20261026_l03", "20261020_l02")
    module.upgrade()
    assert set(catalog.tables) == set(before) | NAMES
    assert all(catalog.tables[name] is table for name, table in before.items())
    statements = list(catalog.ddl)
    module.upgrade()
    assert catalog.ddl == statements
    module.downgrade()
    assert catalog.tables == before


@pytest.mark.parametrize("table", sorted(NAMES))
def test_restart_after_durable_table_creation(migration, table):
    module, catalog = migration()
    catalog.interrupt = table
    with pytest.raises(RuntimeError, match="interruption"):
        module.upgrade()
    module.upgrade()
    assert NAMES <= set(catalog.tables)
    assert sum("CREATE TABLE " + table + " " in sql for sql in catalog.ddl) == 1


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
def test_partial_restart_refuses_drift_before_any_new_ddl(migration, drift):
    module, catalog = migration()
    module.upgrade()
    del catalog.tables["local_dashboard_build_institution"]
    before = list(catalog.ddl)
    catalog.drift = drift
    with pytest.raises(RuntimeError, match="incompatible"):
        module.upgrade()
    assert catalog.ddl == before


@pytest.mark.parametrize("table", sorted(NAMES))
def test_any_new_business_row_blocks_downgrade_before_first_drop(migration, table):
    module, catalog = migration()
    module.upgrade()
    before = list(catalog.ddl)
    catalog.populated.add(table)
    with pytest.raises(RuntimeError, match="evidence"):
        module.downgrade()
    assert catalog.ddl == before


def test_partial_restart_accepts_only_exact_mysql_generated_fk_support_index(
    migration, monkeypatch
):
    module, catalog = migration()
    module.upgrade()
    table = schema().local_dashboard_pointer
    del catalog.indexes["ix_dash_pointer_target"]
    original = catalog.get_indexes

    def indexes(name):
        values = original(name)
        if name == table.name and "ix_dash_pointer_target" not in catalog.indexes:
            values.append(
                dict(
                    name="fk_dash_pointer_target",
                    column_names=["snapshot_id", "actor_ref", "scope_sha256"],
                    unique=False,
                )
            )
        return values

    monkeypatch.setattr(catalog, "get_indexes", indexes)
    module.upgrade()
    assert catalog.indexes["ix_dash_pointer_target"] == ("snapshot_id", "actor_ref", "scope_sha256")


def test_all_mysql_constraint_names_are_unique_and_bounded():
    names = [
        str(c.name) for t in schema().dashboard_metadata.tables.values() for c in t.constraints
    ]
    assert len(names) == len(set(names))
    assert all(0 < len(name) <= 64 for name in names)


def test_caller_bound_bucket_definitions_retain_exact_relational_edges():
    table = schema().dashboard_metadata.tables.get("local_dashboard_bucket")
    assert table is not None, "caller-bound bucket definitions must be reconstructable"
    assert set(table.c.keys()) == {
        "snapshot_id",
        "currency",
        "edge_ordinal",
        "lower_bound",
        "definition_version",
        "approval_sha256",
    }
    assert tuple(table.primary_key.columns.keys()) == ("snapshot_id", "currency", "edge_ordinal")
    assert (table.c.lower_bound.type.precision, table.c.lower_bound.type.scale) == (65, 2)
    assert table.c.edge_ordinal.type.unsigned


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
@pytest.mark.parametrize(
    "mutation", ["literal_case", "grouping", "fk_name", "prefix", "descending"]
)
def test_reflected_constraint_and_index_semantics_cannot_drift(
    migration, monkeypatch, direction, mutation
):
    module, catalog = migration()
    module.upgrade()
    before = list(catalog.ddl)
    if mutation in ("literal_case", "grouping"):
        original = catalog.get_check_constraints

        def checks(name):
            values = original(name)
            for check in values:
                if mutation == "literal_case":
                    check["sqltext"] = check["sqltext"].replace(
                        "'card_order2.v1'", "'CARD_ORDER2.V1'"
                    )
                elif check["name"] == "ck_dash_dataset_scope_comparison":
                    check["sqltext"] = check["sqltext"].replace(
                        "(comparison_start IS NULL AND comparison_end IS NULL AND",
                        "(comparison_start IS NULL OR comparison_end IS NULL AND",
                    )
            return values

        monkeypatch.setattr(catalog, "get_check_constraints", checks)
    elif mutation == "fk_name":
        original = catalog.get_foreign_keys

        def foreign(name):
            values = original(name)
            for fk in values:
                fk["name"] = "forged_name"
            return values

        monkeypatch.setattr(catalog, "get_foreign_keys", foreign)
    else:
        original = catalog.get_indexes

        def indexes(name):
            values = original(name)
            for index in values:
                if mutation == "prefix":
                    index["dialect_options"] = {"mysql_length": {"snapshot_id": 8}}
                else:
                    index["column_sorting"] = {index["column_names"][0]: ("desc",)}
            return values

        monkeypatch.setattr(catalog, "get_indexes", indexes)
    with pytest.raises(RuntimeError, match="incompatible"):
        getattr(module, direction)()
    assert catalog.ddl == before


@pytest.mark.parametrize("table", sorted(NAMES))
def test_empty_downgrade_can_resume_after_each_committed_drop(migration, table):
    module, catalog = migration()
    module.upgrade()
    catalog.interrupt = table
    with pytest.raises(RuntimeError, match="interruption"):
        module.downgrade()
    module.downgrade()
    assert not NAMES & set(catalog.tables)


def migration_boundary(
    monkeypatch,
    *,
    username="root",
    authenticated="root@localhost",
    host="127.0.0.1",
    port=3307,
    database="cardbi_test",
    tables=None,
):
    """No engine/socket/SQL: fake only the explicitly injected test boundary."""
    from sqlalchemy.engine import URL
    from tests.integration.local_validation.dashboard import conftest as gate

    calls = []
    results = {
        "SELECT CURRENT_USER()": authenticated,
        "SELECT DATABASE()": database,
        "SELECT @@SESSION.sql_mode": "STRICT_TRANS_TABLES",
        "SELECT version_num FROM local_alembic_version": "20261020_l02",
    }

    def execute(statement):
        calls.append(str(statement))
        return SimpleNamespace(scalar_one=lambda: results[str(statement)])

    connection = SimpleNamespace(
        engine=SimpleNamespace(
            url=URL.create(
                "mysql+pymysql", username=username, host=host, port=port, database=database
            )
        ),
        dialect=SimpleNamespace(name="mysql", server_version_info=(8, 4, 0)),
        execute=execute,
        rollback=lambda: calls.append("ROLLBACK"),
    )
    monkeypatch.setattr(
        gate,
        "inspect",
        lambda _: SimpleNamespace(
            get_table_names=lambda: (
                list(set(local_metadata.tables) | {"local_alembic_version"})
                if tables is None
                else tables
            )
        ),
    )
    request = SimpleNamespace(
        config=SimpleNamespace(stash=pytest.Stash()),
        node=SimpleNamespace(
            path=ROOT / "tests/integration/local_validation/dashboard/test_migrations.py"
        ),
    )
    key = getattr(gate, "DASHBOARD_MIGRATION_CONNECTION", gate.DASHBOARD_CONNECTION)
    request.config.stash[key] = connection
    return gate, request, connection, calls


def checked_migration(gate, request, *, empty=False):
    try:
        return gate._checked_connection(request, empty=empty)
    except pytest.skip.Exception:
        pytest.fail("explicit migration capability must not require runtime-role account names")


def test_migration_capability_accepts_explicit_root_without_runtime_role_accounts(monkeypatch):
    gate, request, connection, calls = migration_boundary(monkeypatch)
    assert gate.DASHBOARD_CONNECTION is gate.DASHBOARD_MIGRATION_CONNECTION
    assert checked_migration(gate, request) is connection
    assert calls[-1] == "ROLLBACK"
    gate, request, connection, _ = migration_boundary(monkeypatch, tables=[])
    assert checked_migration(gate, request, empty=True) is connection


@pytest.mark.parametrize(
    "patch",
    [
        dict(username="cardbi_test"),
        dict(username="temporary_worker"),
        dict(host="localhost"),
        dict(port=3306),
        dict(database="cardbi"),
        dict(database=None),
    ],
)
def test_migration_capability_rejects_runtime_users_and_other_endpoints_before_queries(
    monkeypatch, patch
):
    gate, request, _, calls = migration_boundary(monkeypatch, **patch)
    with pytest.raises(RuntimeError):
        checked_migration(gate, request)
    assert calls == []


def test_migration_capability_is_not_available_to_other_test_modules(monkeypatch):
    gate, request, _, calls = migration_boundary(monkeypatch)
    request.node.path = ROOT / "tests/integration/local_validation/dashboard/test_runtime_roles.py"
    with pytest.raises(RuntimeError, match="migration"):
        checked_migration(gate, request)
    assert calls == []


def test_migration_capability_checks_authenticated_root_and_absent_objects(monkeypatch):
    gate, request, _, _ = migration_boundary(
        monkeypatch, authenticated="temporary_worker@localhost"
    )
    with pytest.raises(RuntimeError):
        checked_migration(gate, request)
    gate, request, _, _ = migration_boundary(monkeypatch, tables=["local_dashboard_dataset"])
    with pytest.raises(RuntimeError, match="existing dashboard"):
        checked_migration(gate, request)
    gate, request, _, _ = migration_boundary(monkeypatch)
    with pytest.raises(RuntimeError, match="absence"):
        checked_migration(gate, request, empty=True)


def test_migration_capability_has_no_missing_stash_fallback(monkeypatch):
    gate, request, _, calls = migration_boundary(monkeypatch)
    request.config.stash = pytest.Stash()
    with pytest.raises(pytest.skip.Exception, match="UNRUN"):
        gate._checked_connection(request, empty=False)
    assert calls == []


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_completed_fk_support_plus_authored_index_rejects_before_ddl(
    migration, monkeypatch, direction
):
    module, catalog = migration()
    module.upgrade()
    del catalog.tables["local_dashboard_build_institution"]
    original = catalog.get_indexes

    def indexes(name):
        values = original(name)
        if name == "local_dashboard_pointer":
            assert any(i["name"] == "ix_dash_pointer_target" for i in values)
            values.append(
                dict(
                    name="fk_dash_pointer_target",
                    column_names=["snapshot_id", "actor_ref", "scope_sha256"],
                    unique=False,
                )
            )
        return values

    monkeypatch.setattr(catalog, "get_indexes", indexes)
    before = list(catalog.ddl)
    with pytest.raises(RuntimeError, match="incompatible"):
        getattr(module, direction)()
    assert catalog.ddl == before


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_swapped_valid_fk_names_reject_before_ddl(migration, monkeypatch, direction):
    module, catalog = migration()
    module.upgrade()
    del catalog.tables["local_dashboard_build_institution"]
    original = catalog.get_foreign_keys

    def foreign(name):
        values = original(name)
        if name == "local_dashboard_input":
            input_fk = next(
                fk for fk in values if fk["constrained_columns"] == ["input_version_id"]
            )
            receipt_fk = next(fk for fk in values if fk["constrained_columns"] == ["receipt_id"])
            input_fk["name"], receipt_fk["name"] = receipt_fk["name"], input_fk["name"]
        return values

    monkeypatch.setattr(catalog, "get_foreign_keys", foreign)
    before = list(catalog.ddl)
    with pytest.raises(RuntimeError, match="incompatible"):
        getattr(module, direction)()
    assert catalog.ddl == before


def test_named_fk_mapping_accepts_same_default_schema_and_restrictive_action_aliases(
    migration, monkeypatch
):
    module, catalog = migration()
    module.upgrade()
    catalog.connection.dialect.default_schema_name = "cardbi_test"
    original = catalog.get_foreign_keys

    def foreign(name):
        values = original(name)
        for fk in values:
            fk["referred_schema"] = "cardbi_test"
            fk["options"] = {"ondelete": "NO ACTION", "onupdate": "RESTRICT"}
        return values

    monkeypatch.setattr(catalog, "get_foreign_keys", foreign)
    before = list(catalog.ddl)
    module.upgrade()
    assert catalog.ddl == before


def test_publication_history_is_ordinary_immutable_cas_evidence():
    table = schema().dashboard_metadata.tables.get("local_dashboard_publication")
    assert table is not None, "staged header receipts cannot prove historical CAS"
    assert set(table.c.keys()) == {
        "snapshot_id",
        "build_id",
        "actor_ref",
        "scope_sha256",
        "expected_generation",
        "generation",
        "lease_generation",
        "owner_sha256",
        "receipt_id",
        "receipt_sha256",
        "dataset_sha256",
        "manifest_sha256",
        "member_sha256",
        "dependency_sha256",
        "input_count",
        "member_count",
        "cell_count",
        "dependency_count",
        "published_at_utc",
    }
    assert tuple(table.primary_key.columns.keys()) == ("snapshot_id",)
    uniques = {
        tuple(c.columns.keys()) for c in table.constraints if isinstance(c, UniqueConstraint)
    }
    assert {("build_id",), ("receipt_id",), ("actor_ref", "scope_sha256", "generation")} <= uniques
    assert isinstance(table.c.published_at_utc.type, UTCDateTime)
    assert any(
        tuple(fk.parent.name for fk in c.elements) == ("snapshot_id", "actor_ref", "scope_sha256")
        for c in table.foreign_key_constraints
    )
    assert "local_dashboard_build.build_id" in {fk.target_fullname for fk in table.foreign_keys}
    checks = " ".join(str(c.sqltext) for c in table.constraints if isinstance(c, CheckConstraint))
    assert "generation=expected_generation+1" in checks
    build_checks = " ".join(
        str(c.sqltext)
        for c in schema().local_dashboard_build.constraints
        if isinstance(c, CheckConstraint)
    )
    assert (
        "'succeeded'" in build_checks
        and "state<>'succeeded' OR snapshot_id IS NOT NULL" in build_checks
    )
