"""Inactive B001 v2 fingerprints over actual closed rows; SQL parity PENDING.

Results are ordinary proposed digest DATA, not authority or cached validation.
No I/O, SQL, schema, current Writer/Reader or v1 changes. finish_from_chunks
accepts only ordinary proposed digest data; it supplies no validation authority.
Business/v1 validation and durable receipt/identity/time checks remain separate.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import re
from typing import Literal

from cardbi.contracts.report_input import SafeCode, _reject
from .root_inventory import (
    CHUNK_SIZE,
    MAX_FRAME_PAYLOAD,
    META_ORDER,
    DETACHED,
    KEYS,
    SERVING,
    Field,
    Relation,
    schema_for,
    row_bytes_bound,
    root_bytes_bound,
)

Row = dict[str, object]
Key = tuple[bytes | int, ...]


@dataclass(frozen=True)
class ChunkDigest:
    index: int
    row_count: int
    leaf_bytes: int
    sha256: str


@dataclass(frozen=True)
class RelationRoot:
    relation: Relation
    snapshot_id: str
    row_count: int
    chunks: tuple[ChunkDigest, ...]
    sha256: str
    root_bytes: bytes


@dataclass(frozen=True)
class MetadataRoot:
    snapshot_id: str
    relations: tuple[RelationRoot, ...]
    sha256: str
    root_bytes: bytes


def _frame(tag: str, payload: bytes) -> bytes:
    if type(payload) is not bytes or len(payload) > MAX_FRAME_PAYLOAD:
        _reject(SafeCode.LIMIT_EXCEEDED)
    return tag.encode("ascii") + f"{len(payload):016X}".encode("ascii") + payload


def _money(value: object) -> bytes:
    if type(value) is not Decimal or not value.is_finite():
        _reject(SafeCode.INVALID_MONEY)
    if value.is_zero():
        return b"0.00"
    if value.is_signed():
        _reject(SafeCode.INVALID_MONEY)
    parts = value.as_tuple()
    exponent = parts.exponent
    if not isinstance(exponent, int):
        _reject(SafeCode.INVALID_MONEY)
    end = len(parts.digits)
    while end and parts.digits[end - 1] == 0:
        end -= 1
    exponent += len(parts.digits) - end
    if exponent < -2 or end + exponent > 63:
        _reject(SafeCode.INVALID_MONEY)
    # Significant digits and zero padding are now <=65 digits in total. No
    # quantize/arithmetic/format rounding depends on ambient Decimal context.
    cents = "".join(str(d) for d in parts.digits[:end]) + "0" * (exponent + 2)
    cents = cents.rjust(3, "0")
    return (cents[:-2] + "." + cents[-2:]).encode("ascii")


def _encode(field: Field, value: object) -> bytes:
    tag = field.tag
    if value is None:
        if tag != "N" and not field.nullable:
            _reject(SafeCode.INVALID_CONTRACT)
        return _frame("N", b"")
    if tag == "S":
        if type(value) is not str or not 1 <= len(value) <= field.width:
            _reject(SafeCode.INVALID_CONTRACT)
        try:
            payload = value.encode("utf-8", "strict")
        except UnicodeError:
            _reject(SafeCode.INVALID_CONTRACT)
        if len(payload) > 4 * field.width:
            _reject(SafeCode.LIMIT_EXCEEDED)
    elif tag in ("H", "C", "E"):
        if type(value) is not str:
            _reject(SafeCode.INVALID_CONTRACT)
        if tag == "H" and re.fullmatch(r"[0-9a-f]{64}", value) is None:
            _reject(SafeCode.INVALID_CONTRACT)
        if tag == "C" and re.fullmatch(r"[A-Z]{3}", value) is None:
            _reject(SafeCode.INVALID_CONTRACT)
        if tag == "E" and value not in field.choices:
            _reject(SafeCode.INVALID_CONTRACT)
        payload = value.encode("ascii")
    elif tag in ("U", "B"):
        if type(value) is not int or not 0 <= value <= (1 if tag == "B" else 2**64 - 1):
            _reject(SafeCode.INVALID_CONTRACT)
        payload = str(value).encode("ascii")
    elif tag == "D":
        if type(value) is not date:
            _reject(SafeCode.INVALID_TIME)
        payload = value.isoformat().encode("ascii")
    elif tag == "T":
        if type(value) is not datetime or value.tzinfo is None:
            _reject(SafeCode.INVALID_TIME)
        try:
            if value.utcoffset() != timedelta(0):
                _reject(SafeCode.INVALID_TIME)
            payload = (
                value.isoformat(timespec="microseconds").replace("+00:00", "Z").encode("ascii")
            )
        except Exception:
            _reject(SafeCode.INVALID_TIME)
        if len(payload) != 27:
            _reject(SafeCode.INVALID_TIME)
    elif tag == "M":
        payload = _money(value)
    else:  # N-only field with a non-NULL value; never a public arbitrary X.
        _reject(SafeCode.INVALID_CONTRACT)
    return _frame(tag, payload)


def persisted_complete(value: bool) -> Literal[0, 1]:
    """Explicit adapter for InputEvidence.complete only; generic U/B reject bool."""
    if type(value) is not bool:
        _reject(SafeCode.INVALID_CONTRACT)
    return 1 if value else 0


def field_bytes(relation: Relation, name: str, value: object) -> bytes:
    if type(name) is not str:
        _reject(SafeCode.INVALID_CONTRACT)
    fields = schema_for(relation) + (DETACHED if relation == "dataset" else ())
    for field in fields:
        if field.name == name:
            return _encode(field, value)
    _reject(SafeCode.INVALID_CONTRACT)


def _shape(relation: Relation, row: Row) -> tuple[Field, ...]:
    fields = schema_for(relation)
    allowed = {f.name for f in fields}
    if relation == "dataset":
        allowed.update(f.name for f in DETACHED)
    if (
        type(row) is not dict
        or len(row) != len(allowed)
        or any(type(k) is not str for k in row)
        or set(row) != allowed
    ):
        _reject(SafeCode.INVALID_CONTRACT)
    return fields


def row_bytes(relation: Relation, row: Row) -> bytes:
    fields = _shape(relation, row)
    if relation == "dataset":
        for field in DETACHED:
            _encode(field, row[field.name])
        if (row[DETACHED[0].name] is None) != (row[DETACHED[1].name] is None):
            _reject(SafeCode.INPUT_MISMATCH)
    body = (
        b"cardbi.root-codec.row.v2/"
        + relation.encode("ascii")
        + b"\0"
        + _frame("U", str(len(fields)).encode("ascii"))
        + b"".join(_encode(f, row[f.name]) for f in fields)
    )
    if len(body) > row_bytes_bound(relation):
        _reject(SafeCode.LIMIT_EXCEEDED)
    return body


def row_leaf(relation: Relation, row: Row) -> str:
    return sha256(row_bytes(relation, row)).hexdigest()


def _key(relation: Relation, row: Row) -> Key:
    fields = _shape(relation, row)
    result: list[bytes | int] = []
    for name in KEYS[relation]:
        field = next(f for f in fields if f.name == name)
        value = row[name]
        encoded = _encode(field, value)
        if type(value) is int:
            result.append(value)
        else:
            result.append(encoded[17:])  # Validated UTF8/ASCII; no padded SQL collation.
    return tuple(result)


def _chunk(relation: Relation, index: int, count: int, leaves: bytearray) -> ChunkDigest:
    if not 1 <= count <= CHUNK_SIZE or len(leaves) != 64 * count:
        _reject(SafeCode.INPUT_MISMATCH)
    body = (
        b"cardbi.root-codec.chunk.v2/"
        + relation.encode("ascii")
        + b"\0"
        + _frame("U", str(index).encode("ascii"))
        + _frame("U", str(count).encode("ascii"))
        + _frame("X", bytes(leaves))
    )
    return ChunkDigest(index, count, len(leaves), sha256(body).hexdigest())


def relation_root(relation: Relation, snapshot_id: str, rows: tuple[Row, ...]) -> RelationRoot:
    schema_for(relation)
    _encode(Field("snapshot_id", "H"), snapshot_id)
    if type(rows) is not tuple:
        _reject(SafeCode.INVALID_CONTRACT)
    if len(rows) > SERVING[relation]:
        _reject(SafeCode.LIMIT_EXCEEDED)  # Veto before sorting/materialization.
    ordered = sorted(rows, key=lambda row: _key(relation, row))
    chunks: list[ChunkDigest] = []
    leaves = bytearray()
    previous: Key | None = None
    for row in ordered:
        current = _key(relation, row)
        if current == previous:
            _reject(SafeCode.DUPLICATE_INPUT)
        previous = current
        # row_bytes validates H type before any caller-valued equality comparison.
        leaf = row_leaf(relation, row)
        if row["snapshot_id"] != snapshot_id:
            _reject(SafeCode.INPUT_MISMATCH)
        leaves.extend(leaf.encode("ascii"))
        if len(leaves) == 64 * CHUNK_SIZE:
            chunks.append(_chunk(relation, len(chunks), CHUNK_SIZE, leaves))
            leaves.clear()
    if leaves:
        chunks.append(_chunk(relation, len(chunks), len(leaves) // 64, leaves))
    return finish_from_chunks(relation, snapshot_id, len(rows), tuple(chunks))


def finish_from_chunks(
    relation: Relation, snapshot_id: str, row_count: int, chunks: tuple[ChunkDigest, ...]
) -> RelationRoot:
    """Finish ordinary proposed digest data; never row validation or authority.

    The caller must separately establish actual rows, count, diagnostics, coherent
    session and durable publication/auth binding. Plausible caller hashes cannot
    establish any of these. Every supplied value is rechecked on each call.
    """
    schema_for(relation)
    _encode(Field("snapshot_id", "H"), snapshot_id)
    if type(row_count) is not int or row_count < 0 or type(chunks) is not tuple:
        _reject(SafeCode.INVALID_CONTRACT)
    if row_count > SERVING[relation]:
        _reject(SafeCode.LIMIT_EXCEEDED)
    expected_chunks = (row_count + CHUNK_SIZE - 1) // CHUNK_SIZE
    if len(chunks) != expected_chunks:
        _reject(SafeCode.INPUT_MISMATCH)
    for index, chunk in enumerate(chunks):
        if type(chunk) is not ChunkDigest:
            _reject(SafeCode.INVALID_CONTRACT)
        count = min(CHUNK_SIZE, row_count - index * CHUNK_SIZE)
        if (
            type(chunk.index) is not int
            or chunk.index != index
            or type(chunk.row_count) is not int
            or chunk.row_count != count
            or type(chunk.leaf_bytes) is not int
            or chunk.leaf_bytes != 64 * count
        ):
            _reject(SafeCode.INPUT_MISMATCH)
        _encode(Field("chunk_sha256", "H"), chunk.sha256)
    children = b"".join(
        _frame("U", str(c.index).encode("ascii"))
        + _frame("U", str(c.row_count).encode("ascii"))
        + _frame("H", c.sha256.encode("ascii"))
        for c in chunks
    )
    body = (
        b"cardbi.root-codec.tree.v2/"
        + relation.encode("ascii")
        + b"\0"
        + _frame("H", snapshot_id.encode("ascii"))
        + _frame("U", str(row_count).encode("ascii"))
        + _frame("U", b"4096")
        + _frame("U", str(len(chunks)).encode("ascii"))
        + _frame("X", children)
    )
    if len(body) > root_bytes_bound(relation):
        _reject(SafeCode.LIMIT_EXCEEDED)
    return RelationRoot(relation, snapshot_id, row_count, chunks, sha256(body).hexdigest(), body)


def metadata_root(snapshot_id: str, relations: dict[Relation, tuple[Row, ...]]) -> MetadataRoot:
    if (
        type(relations) is not dict
        or len(relations) != len(META_ORDER)
        or any(type(key) is not str for key in relations)
        or set(relations) != set(META_ORDER)
    ):
        _reject(SafeCode.INVALID_CONTRACT)
    # Recompute all five from actual fields, never accept caller/cache roots.
    roots = tuple(relation_root(r, snapshot_id, relations[r]) for r in META_ORDER)
    body = b"cardbi.root-codec.metadata.v2\0" + _frame("H", snapshot_id.encode("ascii"))
    for root in roots:
        body += (
            _frame("S", root.relation.encode("ascii"))
            + _frame("U", str(root.row_count).encode("ascii"))
            + _frame("H", root.sha256.encode("ascii"))
        )
    return MetadataRoot(snapshot_id, roots, sha256(body).hexdigest(), body)
