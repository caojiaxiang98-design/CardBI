"""Collect-only preparation; explicit owned observation runner, no SQL fallback.

No session/diagnostics policy or engine factory here. A separately reviewed native
controller must inject the exact runner and actual synthetic rows after owning
isolation, warnings/concat configuration and complete cleanup. Nothing in this
test proves publication/auth; no controller currently adopts this capability.
"""

from collections.abc import Callable
from dataclasses import dataclass

import pytest

from cardbi.local_validation.dashboard.root_codec import (
    ChunkDigest,
    Row,
    finish_from_chunks,
    relation_root,
)
from cardbi.local_validation.dashboard.root_sql import BodyRelation, RootSqlPlan, build_root_sql


@dataclass(frozen=True)
class RootSqlCase:
    snapshot_id: str
    rows: dict[BodyRelation, tuple[Row, ...]]
    # Runner must execute/check sentinel in the SAME snapshot as chunk SELECT,
    # reject all diagnostics, nn!=n, nb!=64*n and malformed/extra result fields.
    observe: Callable[[RootSqlPlan], tuple[int, tuple[ChunkDigest, ...]]]


ROOT_SQL_CASE: pytest.StashKey[RootSqlCase] = pytest.StashKey()


@pytest.mark.integration
@pytest.mark.parametrize("relation", ["cell", "member"])
def test_native_closed_chunk_plan_matches_actual_rows(request, relation):
    case = request.config.stash.get(ROOT_SQL_CASE, None)
    if type(case) is not RootSqlCase:
        pytest.skip("UNRUN: separately reviewed owned native observer required")
    rows = case.rows[relation]
    plan = build_root_sql(relation, case.snapshot_id, len(rows))
    count, chunks = case.observe(plan)
    plan.check_count(count)  # mandatory even for zero
    actual = finish_from_chunks(relation, case.snapshot_id, count, chunks)
    assert actual == relation_root(relation, case.snapshot_id, rows)
