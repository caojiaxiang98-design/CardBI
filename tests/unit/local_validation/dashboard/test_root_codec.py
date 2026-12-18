"""B001 independent frozen answers; no reference-code execution/SQL/source."""

from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Context, Decimal, Inexact, InvalidOperation, localcontext
from hashlib import sha256
import importlib
import json
from pathlib import Path

import pytest

from cardbi.contracts.report_input import SnapshotContractError

LEDGER = Path(__file__).resolve().parents[4] / ".superpowers/sdd/2026-10-26-sample-dashboard"
VECTORS = json.loads((LEDGER / "task-8-b001-codec-vectors.json").read_text(encoding="utf-8"))
RELATIONS = tuple(VECTORS["inventory"])
SNAPSHOT = "a" * 64


def codec():
    return importlib.import_module("cardbi.local_validation.dashboard.root_codec")


def inventory():
    return importlib.import_module("cardbi.local_validation.dashboard.root_inventory")


def value(field):
    return {
        "S": "文本😀 ",
        "H": SNAPSHOT,
        "C": "USD",
        "E": field["choices"][0] if field["choices"] else "",
        "U": 0,
        "B": 1,
        "N": None,
        "D": date(2026, 10, 27),
        "T": datetime(2026, 10, 27, 1, 2, 3, 123456, UTC),
        "M": Decimal("1.23"),
    }[field["tag"]]


def row(relation):
    spec = VECTORS["inventory"][relation]
    result = {f["name"]: value(f) for f in spec["columns"]}
    result.update({f["name"]: None for f in spec["detached_columns"]})
    return result


def member(index=None):
    return dict(
        snapshot_id=SNAPSHOT,
        input_version_id="e" * 64,
        row_version_id="b" * 64 if index is None else f"{index:064x}",
        canonical_digest="c" * 64,
        business_date=date(2026, 10, 27),
        institution_id="机构😀 ",
    )


def F(tag, payload):
    """Independent normative TLV, never imports candidate/reference encoder."""
    return tag.encode("ascii") + ("%016X" % len(payload)).encode("ascii") + payload


def independent_member(index):
    fields = (
        F("H", SNAPSHOT.encode()),
        F("H", b"e" * 64),
        F("H", f"{index:064x}".encode()),
        F("H", b"c" * 64),
        F("D", b"2026-10-27"),
        F("S", "机构😀 ".encode()),
    )
    return b"cardbi.root-codec.row.v2/member\0" + F("U", b"6") + b"".join(fields)


def independent_tree(count):
    leaves = tuple(sha256(independent_member(i)).hexdigest().encode() for i in range(count))
    children = b""
    digests = []
    for index, start in enumerate(range(0, count, 4096)):
        part = leaves[start : start + 4096]
        body = (
            b"cardbi.root-codec.chunk.v2/member\0"
            + F("U", str(index).encode())
            + F("U", str(len(part)).encode())
            + F("X", b"".join(part))
        )
        digest = sha256(body).hexdigest()
        digests.append(digest)
        children += (
            F("U", str(index).encode()) + F("U", str(len(part)).encode()) + F("H", digest.encode())
        )
    body = (
        b"cardbi.root-codec.tree.v2/member\0"
        + F("H", SNAPSHOT.encode())
        + F("U", str(count).encode())
        + F("U", b"4096")
        + F("U", str(len(digests)).encode())
        + F("X", children)
    )
    return body, digests


def test_frozen_known_row_leaf_empty_and_one_answers():
    c = codec()
    assert (
        sha256((LEDGER / "task-8-b001-codec-vectors.json").read_bytes()).hexdigest()
        == "490e47acffbb9a7f1f694edc93c0f60540bb3105ea50720c2177260d0964f549"
    )
    encoded = c.row_bytes("member", member())
    assert encoded.hex() == VECTORS["member_row_hex"]
    assert c.row_leaf("member", member()) == VECTORS["member_leaf_sha256"]
    assert c.relation_root("member", SNAPSHOT, ()).sha256 == VECTORS["member_empty_root"]
    assert c.relation_root("member", SNAPSHOT, (member(),)).sha256 == VECTORS["member_one_root"]


@pytest.mark.parametrize("count", [0, 1, 4095, 4096, 4097])
def test_independent_geometry_and_bytes_through_4097(count):
    result = codec().relation_root(
        "member", SNAPSHOT, tuple(member(i) for i in reversed(range(count)))
    )
    expected, digests = independent_tree(count)
    assert result.root_bytes == expected and result.sha256 == sha256(expected).hexdigest()
    assert [c.sha256 for c in result.chunks] == digests
    assert sum(c.row_count for c in result.chunks) == count
    assert all(c.leaf_bytes == 64 * c.row_count <= 262144 for c in result.chunks)
    assert tuple(c.index for c in result.chunks) == tuple(range(len(digests)))
    if count == 4097:
        assert result.sha256 == VECTORS["member_4097_root"]
        assert tuple(c.row_count for c in result.chunks) == (4096, 1)


@pytest.mark.parametrize("relation", RELATIONS)
def test_inventory_widths_bounds_keys_and_all_fields_match_frozen_package(relation):
    expected = VECTORS["inventory"][relation]
    inv = inventory()
    assert json.loads(json.dumps([asdict(f) for f in inv.SCHEMAS[relation]])) == expected["columns"]
    assert list(inv.KEYS[relation]) == expected["key"]
    assert inv.SERVING[relation] == expected["serving_ceiling"]
    assert inv.row_bytes_bound(relation) == expected["row_bytes_upper_bound"]
    assert inv.chunk_count_bound(relation) == expected["chunks_at_ceiling"]


FIELD_CASES = [(r, f) for r in RELATIONS for f in VECTORS["inventory"][r]["columns"]]


@pytest.mark.parametrize(
    "relation,field", FIELD_CASES, ids=[r + "-" + f["name"] for r, f in FIELD_CASES]
)
def test_each_field_is_in_bytes_or_rejects_illegal_value(relation, field):
    c, original = codec(), row(relation)
    before = c.row_bytes(relation, original)
    with pytest.raises(SnapshotContractError):
        c.row_bytes(relation, dict(original, **{field["name"]: object()}))
    if field["tag"] in ("E", "N"):
        with pytest.raises(SnapshotContractError):
            c.row_bytes(relation, dict(original, **{field["name"]: "unknown-version-or-null"}))
    else:
        changed = {
            "S": "different",
            "H": "d" * 64,
            "C": "HKD",
            "U": 2,
            "B": 0,
            "D": date(2026, 10, 28),
            "T": datetime(2026, 10, 27, 1, 2, 3, 123457, UTC),
            "M": Decimal("2.34"),
        }[field["tag"]]
        assert c.row_bytes(relation, dict(original, **{field["name"]: changed})) != before


@pytest.mark.parametrize("relation", RELATIONS)
def test_closed_row_and_snapshot_duplicate_negatives(relation):
    c, original = codec(), row(relation)
    for bad in (
        dict(original, unknown="x"),
        {k: v for k, v in original.items() if k != "snapshot_id"},
    ):
        with pytest.raises(SnapshotContractError):
            c.row_bytes(relation, bad)
    with pytest.raises(SnapshotContractError):
        c.relation_root(relation, "b" * 64, (original,))
    with pytest.raises(SnapshotContractError):
        c.relation_root(relation, SNAPSHOT, (original, original))


def test_detached_pair_representation_checked_but_not_hashed():
    c, original = codec(), row("dataset")
    both = dict(original, publication_receipt_id="receipt ", publication_receipt_sha256="b" * 64)
    assert c.row_bytes("dataset", original) == c.row_bytes("dataset", both)
    for bad in (
        dict(both, publication_receipt_id=None),
        dict(both, publication_receipt_sha256=None),
        dict(both, publication_receipt_sha256="B" * 64),
    ):
        with pytest.raises(SnapshotContractError):
            c.row_bytes("dataset", bad)


def test_scalar_strict_types_unicode_null_and_decimal_context_independence():
    c = codec()
    assert c.field_bytes("cell", "merchant_id", "😀" * 255) == F("S", ("😀" * 255).encode())
    assert c.field_bytes("cell", "merchant_id", "e\u0301 \0") == F("S", "e\u0301 \0".encode())
    for bad in ("😀" * 256, "\ud800", "", None):
        with pytest.raises(SnapshotContractError):
            c.field_bytes("cell", "merchant_id", bad)
    assert c.field_bytes("dataset", "comparison_start", None) == F("N", b"")
    for bad in (True, -1, 2**64, "01", 1.0):
        with pytest.raises(SnapshotContractError):
            c.field_bytes("cell", "success_count", bad)
    assert c.field_bytes("cell", "success_count", 2**64 - 1) == F("U", b"18446744073709551615")
    for bad in (True, "1", 2):
        with pytest.raises(SnapshotContractError):
            c.field_bytes("input", "complete", bad)
    assert c.persisted_complete(True) == 1 and c.persisted_complete(False) == 0
    with pytest.raises(SnapshotContractError):
        c.persisted_complete(1)
    with localcontext(Context(prec=2, traps=[Inexact, InvalidOperation])):
        for amount in (Decimal("-0E-999999"), Decimal("0E+999999"), Decimal("0.000")):
            assert c.field_bytes("cell", "attempt_amount", amount) == F("M", b"0.00")
        assert c.field_bytes("cell", "attempt_amount", Decimal("9" * 63 + ".99")) == F(
            "M", ("9" * 63 + ".99").encode()
        )
        assert c.field_bytes("cell", "attempt_amount", Decimal("1.23000")) == F("M", b"1.23")
        for bad in (
            Decimal("sNaN"),
            Decimal("NaN"),
            Decimal("Infinity"),
            Decimal("-1"),
            Decimal("1E63"),
            Decimal("0.001"),
        ):
            with pytest.raises(SnapshotContractError):
                c.field_bytes("cell", "attempt_amount", bad)
    now = datetime(2026, 10, 27, 1, 2, 3, 123456, UTC)
    assert c.field_bytes("dataset", "created_at_utc", now) == F("T", b"2026-10-27T01:02:03.123456Z")
    for bad in (
        now.replace(tzinfo=None),
        now.replace(tzinfo=timezone(timedelta(hours=1))),
        date(2026, 10, 27),
    ):
        with pytest.raises(SnapshotContractError):
            c.field_bytes("dataset", "created_at_utc", bad)
    with pytest.raises(SnapshotContractError):
        c.field_bytes("cell", "business_date", now)


def test_metadata_recomputes_actual_rows_and_accepts_no_caller_roots():
    c = codec()
    relations = {r: () for r in ("dataset", "manifest", "input", "dependency", "bucket")}
    result = c.metadata_root(SNAPSHOT, relations)
    body = b"cardbi.root-codec.metadata.v2\0" + F("H", SNAPSHOT.encode())
    for relation in relations:
        empty_tree = (
            b"cardbi.root-codec.tree.v2/"
            + relation.encode()
            + b"\0"
            + F("H", SNAPSHOT.encode())
            + F("U", b"0")
            + F("U", b"4096")
            + F("U", b"0")
            + F("X", b"")
        )
        body += (
            F("S", relation.encode())
            + F("U", b"0")
            + F("H", sha256(empty_tree).hexdigest().encode())
        )
    assert result.root_bytes == body and result.sha256 == sha256(body).hexdigest()
    with pytest.raises(SnapshotContractError):
        c.metadata_root(SNAPSHOT, dict(relations, member=()))
    with pytest.raises(SnapshotContractError):
        c.metadata_root(SNAPSHOT, {r: c.relation_root(r, SNAPSHOT, ()) for r in relations})
    populated = dict(relations, dataset=(row("dataset"),))
    before = c.metadata_root(SNAPSHOT, populated)
    populated["dataset"] = (
        dict(populated["dataset"][0], expires_at_utc=datetime(2026, 10, 28, tzinfo=UTC)),
    )
    assert c.metadata_root(SNAPSHOT, populated).sha256 != before.sha256
