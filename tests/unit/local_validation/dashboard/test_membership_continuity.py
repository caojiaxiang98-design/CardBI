"""Bounded current SQL endpoints; no engine, source process or SQL execution."""

import importlib

import pytest
from sqlalchemy.dialects.mysql import dialect

from cardbi.contracts.report_input import SnapshotContractError


@pytest.mark.parametrize(
    "n,change",
    [
        (0, None),
        (0, "first"),
        (1, None),
        (1, "zero"),
        (1, "tail"),
        (1, "last"),
        (1, "missing"),
        (2**64 - 1, None),
    ],
)
def test_current_endpoints_are_bounded_locked_and_exact(n, change):
    module = importlib.import_module("cardbi.local_validation.dashboard.source_metadata")
    proof_type = getattr(module, "_VerifiedMembership", None)
    assert proof_type is not None, "SQL-verified membership capability missing"
    last = "b" * 64 if n else None
    proof = proof_type("input", n, last)
    calls = []

    class Result:
        def __init__(self, values):
            self.values = values

        def all(self):
            return self.values

    class Connection:
        def execute(self, query):
            sql = str(query.compile(dialect=dialect(), compile_kwargs={"literal_binds": True}))
            calls.append(sql)
            assert query.get_final_froms()[0].name == "local_input_member"
            assert query._for_update_arg is not None and query._for_update_arg.read
            assert "COUNT" not in sql.upper() and "JOIN" not in sql.upper()
            assert "local_input_member.input_version_id = 'input'" in sql
            limit = query._limit_clause.value
            if not n:
                assert limit == 1
                return Result([(0, "extra")] if change else [])
            if "local_input_member.sequence = 0" in sql:
                assert limit == 1
                return Result([(0, "extra")] if change == "zero" else [])
            assert f"local_input_member.sequence >= {n}" in sql and limit == 2
            assert "ORDER BY local_input_member.sequence" in sql
            values = [] if change == "missing" else [(n, "bad" if change == "last" else last)]
            if change == "tail":
                values.append((n + 1, "extra"))
            return Result(values)

    if change:
        with pytest.raises(SnapshotContractError):
            proof.check(Connection())
    else:
        proof.check(Connection())
    assert len(calls) <= (2 if n else 1)


def test_member_boundary_is_captured_from_verified_sql_order_not_bundle_order():
    module = importlib.import_module("cardbi.local_validation.dashboard.source_metadata")
    capture = getattr(module, "_capture_membership", None)
    assert capture is not None, "trusted _read_one capture boundary missing"
    from types import SimpleNamespace

    receipt = SimpleNamespace(input_version_id="input", accepted_count=2)
    rows = [
        SimpleNamespace(record=SimpleNamespace(row_version_id=identity))
        for identity in ("f" * 64, "a" * 64)
    ]
    proof = capture(receipt, rows)
    assert (proof.count, proof.last_identity) == (2, "a" * 64)
    with pytest.raises(SnapshotContractError):
        capture(receipt, rows[:1])


@pytest.mark.parametrize(
    "drift", [None, "signed", "nullable", "unique", "pk", "fk", "cascade", "engine"]
)
def test_membership_shape_qualification_is_explicit_before_gate(monkeypatch, drift):
    module = importlib.import_module("cardbi.local_validation.dashboard.membership_shape")
    from sqlalchemy.dialects.mysql import BIGINT
    from types import SimpleNamespace

    class Catalog:
        def get_columns(self, table):
            return [
                dict(
                    name="sequence",
                    nullable=drift == "nullable",
                    type=BIGINT(unsigned=drift != "signed"),
                )
            ]

        def get_pk_constraint(self, table):
            return {
                "constrained_columns": []
                if drift == "pk"
                else ["input_version_id", "row_version_id"]
            }

        def get_unique_constraints(self, table):
            return (
                [] if drift == "unique" else [dict(column_names=["input_version_id", "sequence"])]
            )

        def get_foreign_keys(self, table):
            return [
                dict(
                    constrained_columns=[column],
                    referred_schema="cardbi_test",
                    referred_table=target,
                    referred_columns=[column],
                    options={"ondelete": "CASCADE"} if drift == "cascade" else {},
                )
                for column, target in (
                    ("input_version_id", "local_input_version"),
                    ("row_version_id", "local_ods_row_version"),
                )
                if drift != "fk"
            ]

        def get_table_options(self, table):
            return {"mysql_engine": "MyISAM" if drift == "engine" else "InnoDB"}

    monkeypatch.setattr(module, "inspect", lambda conn: Catalog())
    conn = SimpleNamespace(dialect=SimpleNamespace(name="mysql", default_schema_name="cardbi_test"))
    if drift:
        with pytest.raises(SnapshotContractError):
            module.qualify_membership_shape(conn)
    else:
        module.qualify_membership_shape(conn)


@pytest.mark.parametrize(
    "zero,plan,valid",
    [
        (True, dict(key=None, type=None, rows=None, Extra="no matching row in const table"), True),
        (
            False,
            dict(key=None, type=None, rows=None, Extra="no matching row in const table"),
            False,
        ),
        (True, dict(key=None, type=None, rows=None, Extra="unknown optimizer output"), False),
        (
            True,
            dict(key=None, type="ALL", rows=None, Extra="no matching row in const table"),
            False,
        ),
        (True, dict(key=None, type=None, rows=0, Extra="no matching row in const table"), False),
        (False, dict(key="PRIMARY", type="ref", rows=1, Extra="Using index"), False),
        (
            False,
            dict(
                key="uq_local_input_member_input_version_id",
                type="ALL",
                rows=1,
                Extra="Using index",
            ),
            False,
        ),
        (
            False,
            dict(
                key="uq_local_input_member_input_version_id",
                type="range",
                rows=1,
                Extra="Using filesort",
            ),
            False,
        ),
        (
            False,
            dict(
                key="uq_local_input_member_input_version_id",
                type="range",
                rows=1,
                Extra="Using index",
            ),
            True,
        ),
    ],
)
def test_native_explain_accepts_only_closed_const_miss_for_zero_probe(zero, plan, valid):
    module = importlib.import_module(
        "tests.integration.local_validation.dashboard.test_membership_continuity"
    )
    check = getattr(module, "_assert_endpoint_plan", None)
    assert callable(check), "closed optimizer-plan assertion helper missing"
    if valid:
        check(plan, zero_probe=zero)
    else:
        with pytest.raises(AssertionError):
            check(plan, zero_probe=zero)
