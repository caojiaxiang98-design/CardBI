"""Pure MySQL DDL contracts; no engine, environment or source authority."""

import hashlib
import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import Boolean, CheckConstraint, UniqueConstraint
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import AddConstraint, CreateIndex, CreateTable

from cardbi.local_validation import schema

ROOT = Path(__file__).resolve().parents[3]
RESULT_FIELDS = (
    "result_plan_id",
    "result_complete",
    "coverage_generation",
    "binding_generation",
    "artifact_sha256",
    "capability_sha256",
    "policy_sha256",
    "checked_at_utc",
)
REQUEST_FIELDS = (
    "request_id",
    "kind",
    "actor_ref",
    "idempotency_key_sha256",
    "payload_sha256",
    "window_start",
    "window_end",
    "comparison_start",
    "comparison_end",
    "prior_attempt_id",
    "retry_reason",
    "remote_risk_accepted",
    "created_at_utc",
    "expires_at_utc",
    *RESULT_FIELDS,
)
ADDED = {"local_control_request", "local_control_value"}


def request_table():
    table = schema.local_metadata.tables.get("local_control_request")
    assert table is not None, "typed control request table is missing"
    return table


def test_control_header_emits_typed_columns_and_restrictive_identity_keys():
    table = request_table()
    assert tuple(table.c.keys()) == REQUEST_FIELDS
    assert tuple(table.primary_key.columns.keys()) == ("request_id",)
    assert any(
        isinstance(c, UniqueConstraint)
        and tuple(c.columns.keys()) == ("actor_ref", "kind", "idempotency_key_sha256")
        for c in table.constraints
    )
    assert {fk.target_fullname for fk in table.foreign_keys} == {
        "local_event.event_id",
        "local_plan.plan_id",
        "local_source_attempt.attempt_id",
    }
    assert all(fk.ondelete is None and fk.onupdate is None for fk in table.foreign_keys)
    ddl = str(CreateTable(table).compile(dialect=mysql.dialect()))
    assert "JSON" not in ddl and "DEFAULT" not in ddl
    assert "InnoDB" in ddl and "utf8mb4_0900_bin" in ddl
    assert "DATETIME(6)" in ddl and "DATE" in ddl


def test_all_result_fields_are_nullable_and_have_no_invented_default():
    table = request_table()
    for name in RESULT_FIELDS:
        assert table.c[name].nullable
        assert table.c[name].default is None and table.c[name].server_default is None
    assert isinstance(table.c.result_complete.type, Boolean)
    assert table.c.result_complete.type.create_constraint
    checks = {str(c.sqltext) for c in table.constraints if isinstance(c, CheckConstraint)}
    nulls = " AND ".join(f"{name} IS NULL" for name in RESULT_FIELDS)
    present = " AND ".join(f"{name} IS NOT NULL" for name in RESULT_FIELDS)
    assert f"({nulls}) OR ({present})" in checks


def test_input_kind_matrix_is_emitted_without_nullable_check_bypass():
    checks = "\n".join(
        str(c.sqltext) for c in request_table().constraints if isinstance(c, CheckConstraint)
    )
    for phrase in (
        "kind IN ('preview','dimensions','retry_preview')",
        "kind IN ('preview','dimensions')",
        "kind='retry_preview'",
        "window_start IS NOT NULL",
        "window_end IS NOT NULL",
        "window_start IS NULL",
        "window_end IS NULL",
        "prior_attempt_id IS NOT NULL",
        "retry_reason IS NOT NULL",
        "remote_risk_accepted IS NOT NULL",
        "prior_attempt_id IS NULL",
        "retry_reason IS NULL",
        "remote_risk_accepted IS NULL",
        "comparison_start IS NULL AND comparison_end IS NULL",
        "comparison_start IS NOT NULL AND comparison_end IS NOT NULL",
    ):
        assert phrase in checks


def test_normalized_rows_keep_opaque_mid_and_closed_composite_keys():
    table = schema.local_metadata.tables.get("local_control_value")
    assert table is not None, "typed control value table is missing"
    assert tuple(table.c.keys()) == (
        "request_id",
        "row_kind",
        "dimension",
        "institution_id",
        "value",
    )
    assert tuple(table.primary_key.columns.keys()) == tuple(table.c.keys())
    assert all(not c.nullable for c in table.c)
    assert table.c.value.type.length == 255
    assert {fk.target_fullname for fk in table.foreign_keys} == {
        "local_control_request.request_id",
    }
    checks = "\n".join(str(c.sqltext) for c in table.constraints if isinstance(c, CheckConstraint))
    for phrase in (
        "'SCOPE_INSTITUTION'",
        "'FILTER'",
        "'MERCHANT'",
        "'OPTION'",
        "'INSTITUTION'",
        "dimension='merchant'",
        "institution_id<>''",
        "institution_id=''",
        "value=''",
        "value<>''",
        "payment_channel_id",
        "owning_channel_id",
        "currency",
        "card_type",
        "payment_type_id",
        "three_ds_tag",
    ):
        assert phrase in checks
    compiled = (
        table.insert()
        .values(
            request_id="request",
            row_kind="MERCHANT",
            dimension="merchant",
            institution_id="100570000001",
            value="000017.00",
        )
        .compile(dialect=mysql.dialect())
    )
    assert compiled.params["value"] == "000017.00"


def test_event_lookup_indexes_have_exact_bounded_column_order():
    indexes = {i.name: tuple(i.columns.keys()) for i in schema.local_event.indexes}
    assert indexes == {
        "ix_local_event_action_time_event": ("action", "occurred_at_utc", "event_id"),
        "ix_local_event_correlation_time_event": (
            "correlation_id",
            "occurred_at_utc",
            "event_id",
        ),
    }


def test_frozen_l01_inventory_emits_byte_identical_original_ddl():
    baseline = getattr(schema, "local_l01_metadata", None)
    assert baseline is not None, "l01 still imports extensible metadata"
    assert len(baseline.tables) == 15
    assert set(schema.local_metadata.tables) - set(baseline.tables) == ADDED
    assert not baseline.tables["local_event"].indexes
    dialect = mysql.dialect()
    parts = [str(CreateTable(t).compile(dialect=dialect)) for t in baseline.sorted_tables]
    parts += [
        str(CreateIndex(i).compile(dialect=dialect))
        for t in baseline.sorted_tables
        for i in sorted(t.indexes, key=lambda i: i.name)
    ]
    parts += [
        str(AddConstraint(c).compile(dialect=dialect))
        for t in baseline.sorted_tables
        for c in sorted(t.foreign_key_constraints, key=lambda c: str(c.name))
        if c.use_alter
    ]
    assert hashlib.sha256("\n".join(parts).encode()).hexdigest() == (
        "f6947cc93a79a8e3a3e1c265b2317b78c59a92e4897cb6d04ec900adb7633f98"
    )
    for table in baseline.tables.values():
        assert all(fk.column.table.metadata is baseline for fk in table.foreign_keys)


@pytest.mark.parametrize("revision", ["20261019_l01_local_validation", "20261020_l02_controls"])
def test_revision_owns_only_its_approved_inventory(revision):
    path = ROOT / "local_migrations" / "versions" / f"{revision}.py"
    assert path.is_file(), "additive local revision is missing"
    spec = importlib.util.spec_from_file_location(revision, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if revision.startswith("20261019"):
        assert len(module.local_metadata.tables) == 15
        assert not module.local_event.indexes
        assert module.local_event is module.local_metadata.tables["local_event"]
    else:
        assert module.revision == "20261020_l02"
        assert module.down_revision == "20261019_l01"
