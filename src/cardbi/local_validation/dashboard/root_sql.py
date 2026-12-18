"""Inactive MySQL 8.4 cell/member chunk plans, without I/O or session policy.

Execute count_sql and call check_count EVEN FOR ZERO, then chunk_sql in the same
coherent snapshot. Future executor owns strict session/concat cap, warning checks,
result shape/count checks, auth/time/receipt entry/exit and physical cleanup.
Neither this plan nor its hash output grants trust. No Reader imports this module.
"""

from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, Mapping

from cardbi.contracts.report_input import SafeCode, _reject
from .root_codec import field_bytes
from .root_inventory import Field, KEYS, SERVING, schema_for

BodyRelation = Literal["cell", "member"]
_TABLES = MappingProxyType({"cell": "local_dashboard_cell", "member": "local_dashboard_member"})


@dataclass(frozen=True)
class RootSqlPlan:
    relation: BodyRelation
    snapshot_id: str
    expected_count: int
    count_sql: str
    chunk_sql: str
    parameters: Mapping[str, object]

    def check_count(self, actual: object) -> None:
        """Pure sentinel comparison, not proof that SQL ran or rows are trusted."""
        if type(actual) is not int or actual != self.expected_count:
            _reject(SafeCode.INPUT_MISMATCH)


def _frame(tag: str, payload: str) -> str:
    return f"CONCAT('{tag}',LPAD(HEX(OCTET_LENGTH({payload})),16,'0'),{payload})"


def _field(field: Field) -> str:
    # Names/tags come only from the closed immutable inventory, never caller SQL.
    raw = "`" + field.name + "`"
    if field.tag == "D":
        payload = f"DATE_FORMAT({raw},'%Y-%m-%d')"
    elif field.tag == "M":
        payload = f"CASE WHEN {raw}=0 THEN '0.00' ELSE CAST({raw} AS CHAR CHARACTER SET ascii) END"
    elif field.tag == "U":
        payload = f"CAST({raw} AS CHAR CHARACTER SET ascii)"
    elif field.tag in ("S", "H", "C"):
        payload = f"CAST(CONVERT({raw} USING utf8mb4) AS BINARY)"
    else:
        _reject(SafeCode.INVALID_CONTRACT)
    return _frame(field.tag, payload)


def build_root_sql(relation: BodyRelation, snapshot_id: str, expected_count: int) -> RootSqlPlan:
    """Build two bounded SELECTs; emits only idx/n/nn/nb/digest chunk rows.

    n counts rows, nn non-NULL leaf hashes, nb concatenated ASCII64 leaf bytes.
    Executor must reject nn != n or nb != 64*n (including concat truncation),
    reject all warnings, and recheck complete chunk geometry before finishing.
    No row bytes, leaves, payload or original cells/members leave chunk_sql.
    """
    if type(relation) is not str or relation not in _TABLES:
        _reject(SafeCode.INVALID_CONTRACT)
    field_bytes(relation, "snapshot_id", snapshot_id)
    if type(expected_count) is not int or expected_count < 0:
        _reject(SafeCode.INVALID_CONTRACT)
    if expected_count > SERVING[relation]:
        _reject(SafeCode.LIMIT_EXCEEDED)
    fields = schema_for(relation)
    table = _TABLES[relation]
    order = ",".join(f"CAST(`{key}` AS BINARY)" for key in KEYS[relation])
    count_sql = (
        f"SELECT COUNT(*) AS n FROM (SELECT 1 FROM `{table}` "
        "WHERE snapshot_id=:snapshot LIMIT :row_limit) AS sentinel"
    )
    columns = ",".join("`" + field.name + "`" for field in fields)
    row = (
        "CONCAT(CAST(:row_domain AS BINARY),"
        + _frame("U", str(len(fields)))
        + ","
        + ",".join(_field(field) for field in fields)
        + ")"
    )
    chunkbody = (
        "CONCAT(CAST(:chunk_domain AS BINARY),"
        + _frame("U", "CAST(idx AS CHAR CHARACTER SET ascii)")
        + ","
        + _frame("U", "CAST(n AS CHAR CHARACTER SET ascii)")
        + ","
        + _frame("X", "payload")
        + ")"
    )
    chunk_sql = (
        f"WITH bounded AS (SELECT {columns} FROM `{table}` WHERE snapshot_id=:snapshot "
        f"ORDER BY {order} LIMIT :row_limit), admitted AS (SELECT * FROM bounded "
        "WHERE (SELECT COUNT(*) FROM bounded)=:expected_count), framed AS (SELECT "
        f"ROW_NUMBER() OVER (ORDER BY {order})-1 AS ordinal,{row} AS rb FROM admitted),"
        " leafs AS (SELECT ordinal,LOWER(SHA2(rb,256)) AS leaf FROM framed),"
        " joined AS (SELECT FLOOR(ordinal/4096) AS idx,COUNT(*) AS n,COUNT(leaf) AS nn,"
        "GROUP_CONCAT(CAST(leaf AS BINARY) ORDER BY ordinal SEPARATOR '') AS payload "
        "FROM leafs GROUP BY FLOOR(ordinal/4096)), pieces AS (SELECT idx,n,nn,"
        f"OCTET_LENGTH(payload) AS nb,{chunkbody} AS cb FROM joined),"
        " chunks AS (SELECT idx,n,nn,nb,LOWER(SHA2(cb,256)) AS digest FROM pieces)"
        " SELECT idx,n,nn,nb,digest FROM chunks ORDER BY idx"
    )
    parameters: Mapping[str, object] = MappingProxyType(
        {
            "snapshot": snapshot_id,
            "expected_count": expected_count,
            "row_limit": expected_count + 1,
            "row_domain": b"cardbi.root-codec.row.v2/" + relation.encode("ascii") + b"\0",
            "chunk_domain": b"cardbi.root-codec.chunk.v2/" + relation.encode("ascii") + b"\0",
        }
    )
    return RootSqlPlan(relation, snapshot_id, expected_count, count_sql, chunk_sql, parameters)
