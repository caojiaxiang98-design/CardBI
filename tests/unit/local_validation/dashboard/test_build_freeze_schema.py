"""Freeze structure/hash regressions; no source, SQL or orchestration."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import CheckConstraint, UniqueConstraint
from sqlalchemy.dialects import mysql

from cardbi.contracts.report_input import DependencyVersion
from cardbi.contracts.report_metrics import BucketDefinition
from cardbi.local_validation.dashboard import publication_contracts as p
from cardbi.local_validation.dashboard import schema as s
from tests.unit.local_validation.dashboard.test_dataset_publication import setup
from tests.unit.local_validation.dashboard.test_schema import migration as migration

FREEZE = "local_dashboard_build_freeze"
INPUT = "local_dashboard_build_input"
DEPENDENCY = "local_dashboard_build_dependency"


def checks(table):
    return " ".join(str(c.sqltext) for c in table.constraints if isinstance(c, CheckConstraint))


def test_exact_freeze_columns_no_candidate_fk_and_no_bucket_policy():
    table = s.dashboard_metadata.tables.get(FREEZE)
    assert table is not None, "durable planned identity must exist before a candidate"
    assert set(table.c.keys()) == {
        "build_id",
        "freeze_version",
        "request_sha256",
        "planned_snapshot_id",
        "payload_sha256",
        "expected_generation",
        "input_count",
        "dependency_count",
        "bucket_count",
        "source_time_state",
        "cutoff_utc",
        "frozen_at_utc",
        "frozen_by_fence",
    }
    assert tuple(table.primary_key.columns.keys()) == ("build_id",)
    assert {f.target_fullname for f in table.foreign_keys} == {"local_dashboard_build.build_id"}
    assert ("planned_snapshot_id",) in {
        tuple(c.columns.keys()) for c in table.constraints if isinstance(c, UniqueConstraint)
    }
    sql = checks(table)
    for fragment in (
        "freeze_version='cardbi.dashboard-build-freeze.v1'",
        "input_count>=1",
        "input_count<=62",
        "dependency_count>=1",
        "dependency_count<=32",
        "bucket_count=0",
        "frozen_by_fence>=1",
        "cutoff_utc<=frozen_at_utc",
        "source_time_state='timezone_unconfirmed'",
        "REGEXP_LIKE(planned_snapshot_id",
    ):
        assert fragment in sql
    assert all(not c.nullable for c in table.c)


def test_exact_input_receipt_unit_keys_and_authorized_institution_fk():
    table = s.dashboard_metadata.tables.get(INPUT)
    assert table is not None
    assert set(table.c.keys()) == {
        "build_id",
        "input_version_id",
        "source",
        "institution_id",
        "business_date",
        "receipt_id",
        "receipt_sha256",
    }
    assert tuple(table.primary_key.columns.keys()) == ("build_id", "input_version_id")
    assert table.c.input_version_id.type.length == 128
    assert table.c.receipt_id.type.length == 128
    assert ("build_id", "source", "institution_id", "business_date") in {
        tuple(c.columns.keys()) for c in table.constraints if isinstance(c, UniqueConstraint)
    }
    foreign = {
        (
            tuple(e.parent.name for e in f.elements),
            f.referred_table.name,
            tuple(e.column.name for e in f.elements),
        )
        for f in table.foreign_key_constraints
    }
    assert foreign == {
        (("build_id",), FREEZE, ("build_id",)),
        (("input_version_id",), "local_input_version", ("input_version_id",)),
        (
            ("build_id", "institution_id"),
            "local_dashboard_build_institution",
            ("build_id", "institution_id"),
        ),
    }
    assert "source='card_order2.v1'" in checks(table)
    assert any(tuple(i.columns.keys()) == ("input_version_id",) for i in table.indexes)


def test_exact_dependency_rows_and_freeze_storage_budgets():
    table = s.dashboard_metadata.tables.get(DEPENDENCY)
    assert table is not None
    assert set(table.c.keys()) == {"build_id", "kind", "version", "sha256"}
    assert tuple(table.primary_key.columns.keys()) == ("build_id", "kind")
    assert table.c.kind.type.length == 128 and table.c.version.type.length == 64
    for name in (FREEZE, INPUT, DEPENDENCY):
        relation = s.dashboard_metadata.tables[name]
        assert all(c.server_default is None and not c.nullable for c in relation.c)
        assert all(f.ondelete in (None, "RESTRICT") for f in relation.foreign_key_constraints)
        for col in relation.c:
            if isinstance(col.type, mysql.VARCHAR):
                assert f"{col.name}<>''" in checks(relation)
            if isinstance(col.type, mysql.BIGINT):
                assert col.type.unsigned and "18446744073709551615" in checks(relation)
        for index in [
            relation.primary_key,
            *relation.indexes,
            *(c for c in relation.constraints if isinstance(c, UniqueConstraint)),
        ]:
            assert (
                sum(
                    c.type.length * 4 if isinstance(c.type, mysql.VARCHAR) else 8
                    for c in index.columns
                )
                <= 3072
            )


def binding_values():
    _, _, dataset, context, *_ = setup()
    return (
        dict(
            build_id=context.build_id,
            actor_ref=context.actor.actor_ref,
            snapshot_id=dataset.snapshot_id,
            scope=dataset.scope,
            receipts=context.receipts,
            bucket_definitions=dataset.bucket_definitions,
            dependencies=dataset.manifest.dependencies,
            cutoff_utc=dataset.manifest.cutoff_utc,
        ),
        context,
        dataset,
    )


def test_binding_helper_preserves_pre_extraction_golden_and_receipt_order():
    values, context, dataset = binding_values()
    golden = "2ffeb78e654fd625444d4a362ec684618b37bc047849a327e74582711f5b452b"
    assert p.build_input_binding(**values) == golden == p.build_binding(context, dataset)
    values["receipts"] = tuple(reversed(context.receipts))
    assert p.build_input_binding(**values) == golden


@pytest.mark.parametrize(
    "field",
    ["build_id", "actor_ref", "snapshot_id", "scope", "receipts", "dependencies", "cutoff_utc"],
)
def test_binding_helper_binds_every_frozen_selection_field(field):
    values, context, dataset = binding_values()
    original = p.build_input_binding(**values)
    changes = dict(
        build_id="another-build",
        actor_ref="another-actor",
        snapshot_id="f" * 64,
        scope=replace(dataset.scope, institution_ids=(dataset.scope.institution_ids[0],)),
        receipts=(
            replace(context.receipts[0], receipt_id="changed-receipt"),
            *context.receipts[1:],
        ),
        dependencies=(*dataset.manifest.dependencies, DependencyVersion("extra", "v1", "e" * 64)),
        cutoff_utc=dataset.manifest.cutoff_utc + timedelta(microseconds=1),
    )
    values[field] = changes[field]
    assert p.build_input_binding(**values) != original


def test_original_binding_delegates_one_helper(monkeypatch):
    _, context, dataset = binding_values()
    calls = []

    def bound(*args, **kwargs):
        calls.append((args, kwargs))
        return "e" * 64

    monkeypatch.setattr(p, "build_input_binding", bound)
    assert p.build_binding(context, dataset) == "e" * 64
    assert len(calls) == 1


def test_request_planned_and_receipt_hashes_are_separate_recoverable_identities():
    values, context, dataset = binding_values()
    request = p.build_request_digest(context.actor.actor_ref, dataset.scope)
    assert request != p.build_input_binding(**values)
    assert request != p.build_request_digest("another-actor", dataset.scope)
    assert p.planned_snapshot_id(context.build_id) == p.planned_snapshot_id(context.build_id)
    assert p.planned_snapshot_id(context.build_id) != p.planned_snapshot_id("another-build")
    assert p.input_receipt_digest(context.receipts[0]) != p.input_receipt_digest(
        replace(context.receipts[0], receipt_id="changed-receipt")
    )


def test_extracted_generic_binding_still_binds_approved_bucket_definitions():
    # Hash parity for existing 2c callers, not an approved production bucket policy.
    values, _, _ = binding_values()
    original = p.build_input_binding(**values)
    values["bucket_definitions"] = (
        BucketDefinition("USD", "synthetic.v1", (Decimal("0"), Decimal("10")), "e" * 64),
    )
    assert p.build_input_binding(**values) != original


@pytest.mark.parametrize("name", [FREEZE, INPUT, DEPENDENCY])
def test_freeze_survivors_checked_before_missing_table_ddl(migration, monkeypatch, name):
    module, catalog = migration()
    module.upgrade()
    del catalog.tables["local_dashboard_bucket"]
    original = catalog.get_columns

    def columns(table_name):
        values = original(table_name)
        if table_name == name:
            values[0]["default"] = "forged"
        return values

    monkeypatch.setattr(catalog, "get_columns", columns)
    before = list(catalog.ddl)
    with pytest.raises(RuntimeError, match="incompatible"):
        module.upgrade()
    assert catalog.ddl == before


@pytest.mark.parametrize(
    "index", ["ix_dash_build_input_version", "ix_dash_build_input_institution"]
)
def test_new_secondary_indexes_resume_without_table_recreation(migration, index):
    module, catalog = migration()
    catalog.interrupt = index
    with pytest.raises(RuntimeError, match="interruption"):
        module.upgrade()
    module.upgrade()
    assert index in catalog.indexes
    before = list(catalog.ddl)
    module.upgrade()
    assert catalog.ddl == before
