"""Inactive SQL plans: compile only, never connect or execute."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
import importlib
import re

import pytest
from sqlalchemy import text
from sqlalchemy.dialects.mysql.pymysql import MySQLDialect_pymysql

from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.dashboard import root_codec as codec
from cardbi.local_validation.dashboard.root_inventory import SCHEMAS, SERVING

SNAPSHOT = "a" * 64


def sql_module():
    return importlib.import_module("cardbi.local_validation.dashboard.root_sql")


def sample(relation, index):
    values = {
        "H": "b" * 64,
        "S": "é😀 ",
        "C": "USD",
        "D": date(2026, 10, 27),
        "U": 1,
        "M": Decimal("1.23"),
    }
    row = {field.name: values[field.tag] for field in SCHEMAS[relation]}
    row["snapshot_id"] = SNAPSHOT
    row["cell_id" if relation == "cell" else "row_version_id"] = f"{index:064x}"
    return row


@pytest.mark.parametrize("relation", ["cell", "member"])
@pytest.mark.parametrize("count", [0, 1, 4095, 4096, 4097])
def test_finish_from_chunks_preserves_from_rows_bytes(relation, count):
    original = codec.relation_root(
        relation, SNAPSHOT, tuple(sample(relation, i) for i in range(count))
    )
    assert codec.finish_from_chunks(relation, SNAPSHOT, count, original.chunks) == original


@pytest.mark.parametrize(
    "chunks,count",
    [
        ((), 1),
        ((codec.ChunkDigest(0, 1, 64, "b" * 64),), 0),
        ((codec.ChunkDigest(1, 1, 64, "b" * 64),), 1),
        ((codec.ChunkDigest(0, 1, 63, "b" * 64),), 1),
        ((codec.ChunkDigest(0, 1, 64, "B" * 64),), 1),
        ((codec.ChunkDigest(False, 1, 64, "b" * 64),), 1),
        ((codec.ChunkDigest(0, True, 64, "b" * 64),), 1),
        ((codec.ChunkDigest(0, 0, 0, "b" * 64),), 0),
        ((codec.ChunkDigest(0, 1, 64, "b" * 64),) * 2, 2),
        (
            (codec.ChunkDigest(0, 1, 64, "b" * 64), codec.ChunkDigest(1, 4096, 262144, "c" * 64)),
            4097,
        ),
        ([], 0),
        ((), True),
        ((), SERVING["member"] + 1),
    ],
)
def test_finish_rejects_missing_extra_noncanonical_or_truncated_chunks(chunks, count):
    with pytest.raises(SnapshotContractError):
        codec.finish_from_chunks("member", SNAPSHOT, count, chunks)


def test_finish_revalidates_mutated_chunk_and_caps_before_values():
    bad = codec.ChunkDigest(0, 1, 64, "b" * 64)
    object.__setattr__(bad, "sha256", "bad")
    with pytest.raises(SnapshotContractError):
        codec.finish_from_chunks("member", SNAPSHOT, 1, (bad,))
    with pytest.raises(SnapshotContractError):
        codec.finish_from_chunks("cell", SNAPSHOT, 0, (object(),) * 26)


@pytest.mark.parametrize("relation", ["cell", "member"])
def test_closed_parameterized_plans_hash_all_fields_return_only_chunk_summaries(relation):
    module = sql_module()
    plan = module.build_root_sql(relation, SNAPSHOT, 4097)
    assert plan.parameters["row_limit"] == 4098 <= SERVING[relation] + 1
    assert plan.parameters["expected_count"] == 4097
    for statement in (plan.count_sql, plan.chunk_sql):
        compiled = text(statement).compile(dialect=MySQLDialect_pymysql())
        assert "snapshot" in compiled.params and SNAPSHOT not in str(compiled)
        assert "row_limit" in compiled.params
        assert not re.search(r"\b(UPDATE|DELETE|INSERT|ALTER|DROP|GRANT)\b", statement.upper())
        assert ";" not in statement
    for field in SCHEMAS[relation]:
        assert "`" + field.name + "`" in plan.chunk_sql
    assert plan.chunk_sql.endswith(" SELECT idx,n,nn,nb,digest FROM chunks ORDER BY idx")
    assert "COUNT(leaf)" in plan.chunk_sql and "OCTET_LENGTH(payload)" in plan.chunk_sql
    assert "CAST(leaf AS BINARY)" in plan.chunk_sql and "ordinal/4096" in plan.chunk_sql
    assert "BINARY `" not in plan.chunk_sql
    assert plan.parameters["row_domain"] == b"cardbi.root-codec.row.v2/" + relation.encode() + b"\0"
    assert (
        plan.parameters["chunk_domain"]
        == b"cardbi.root-codec.chunk.v2/" + relation.encode() + b"\0"
    )
    plan.check_count(4097)
    for bad in (True, -1, 4096, 4098, "4097"):
        with pytest.raises(SnapshotContractError):
            plan.check_count(bad)
    with pytest.raises(TypeError):
        plan.parameters["snapshot"] = "b" * 64
    assert replace(plan).parameters == plan.parameters


@pytest.mark.parametrize("relation", ["cell", "member"])
def test_plan_zero_and_max_sentinel_bounds(relation):
    module = sql_module()
    for count in (0, SERVING[relation]):
        plan = module.build_root_sql(relation, SNAPSHOT, count)
        assert plan.parameters["row_limit"] == count + 1
        plan.check_count(count)


@pytest.mark.parametrize(
    "relation,snapshot,count",
    [
        ("dataset", SNAPSHOT, 0),
        ("member;DROP", SNAPSHOT, 0),
        ("member", "A" * 64, 0),
        ("member", SNAPSHOT, True),
        ("cell", SNAPSHOT, -1),
        ("cell", SNAPSHOT, SERVING["cell"] + 1),
    ],
)
def test_plan_rejects_unclosed_relation_identity_and_bounds(relation, snapshot, count):
    with pytest.raises(SnapshotContractError):
        sql_module().build_root_sql(relation, snapshot, count)
