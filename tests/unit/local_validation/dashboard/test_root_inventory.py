"""Actual DTO/mapper/schema agreement and resource profile; no connection/I/O."""

from datetime import datetime, tzinfo
from decimal import Decimal
from types import MappingProxyType

import pytest

from cardbi.contracts.report_input import SnapshotContractError
from tests.unit.local_validation.dashboard.test_root_codec import (
    codec,
    inventory,
    row,
    SNAPSHOT,
    VECTORS,
    F,
)


@pytest.mark.parametrize("relation", ["dataset", "input", "member", "cell", "dependency", "bucket"])
def test_current_schema_exact_columns_types_nulls_and_widths(relation):
    from sqlalchemy.dialects.mysql import BIGINT, DECIMAL, VARCHAR
    from sqlalchemy import Date
    from cardbi.local_validation.dashboard.schema import dashboard_metadata
    from cardbi.local_validation.schema import UTCDateTime

    inv = inventory()
    fields = inv.SCHEMAS[relation] + (inv.DETACHED if relation == "dataset" else ())
    columns = dashboard_metadata.tables["local_dashboard_" + relation].c
    assert set(columns.keys()) == {f.name for f in fields}
    for field in fields:
        column = columns[field.name]
        assert column.nullable == field.nullable
        if field.tag == "S":
            assert isinstance(column.type, VARCHAR) and column.type.length == field.width
        elif field.tag in ("H", "E", "C"):
            assert isinstance(column.type, VARCHAR)
            assert inv.payload_bound(field) <= column.type.length
            if field.tag == "H" and column.type.length != 64:
                # Existing DTO validates a digest even though this SQL FK column
                # has VARCHAR128 capacity; don't loosen H to S128 to fit schema.
                assert field.name == "input_version_id" and column.type.length == 128
        elif field.tag in ("U", "B"):
            assert isinstance(column.type, BIGINT) and column.type.unsigned
        elif field.tag == "M":
            assert isinstance(column.type, DECIMAL) and (
                column.type.precision,
                column.type.scale,
            ) == (65, 2)
        elif field.tag == "D":
            assert isinstance(column.type, Date)
        elif field.tag == "T":
            assert isinstance(column.type, UTCDateTime)


def test_actual_mapper_and_manifest_adapter_is_explicit_without_v1_mutation():
    from cardbi.local_validation.dashboard.dataset_mapping import encode
    from tests.unit.local_validation.dashboard.test_dataset_publication import setup

    _, _, dataset, _, store, *_rest = setup()
    writer = _rest[2]
    writer.publish(dataset, 0)
    state = store.datasets[dataset.snapshot_id]
    original = encode(state)
    manifest = dataset.manifest
    virtual = dict(
        snapshot_id=dataset.snapshot_id,
        contract_version=manifest.contract_version,
        mode=manifest.mode.value,
        cutoff_utc=manifest.cutoff_utc,
        source_time_state=manifest.source_time_state.value,
        confirmed_source_timezone=manifest.confirmed_source_timezone,
        qualification_id=manifest.qualification_id,
        manifest_sha256=manifest.manifest_sha256,
    )
    metadata = {r: original[r] for r in inventory().META_ORDER if r != "manifest"}
    metadata["manifest"] = (virtual,)
    proposed = codec().metadata_root(dataset.snapshot_id, metadata)
    assert len(proposed.sha256) == 64 and proposed.sha256 != dataset.dataset_sha256
    assert original["input"][0]["complete"] == codec().persisted_complete(
        dataset.evidence[0].complete
    )
    for relation, rows in original.items():
        assert codec().relation_root(relation, dataset.snapshot_id, rows).row_count == len(rows)
    state.revalidate()
    assert encode(state) == original
    with pytest.raises(SnapshotContractError):
        codec().field_bytes("member", "input_version_id", "synthetic-not-a-digest")


@pytest.mark.parametrize("relation", tuple(VECTORS["inventory"]))
def test_actual_row_bound_attained_with_max_utf8_scalars_and_fields(relation):
    inv = inventory()
    values = row(relation)
    for field in inv.SCHEMAS[relation]:
        if field.tag == "S":
            values[field.name] = "😀" * field.width
        elif field.tag == "E":
            values[field.name] = max(field.choices, key=len)
        elif field.tag == "U":
            values[field.name] = 2**64 - 1
        elif field.tag == "M":
            values[field.name] = Decimal("9" * 63 + ".99")
    assert len(codec().row_bytes(relation, values)) == inv.row_bytes_bound(relation)


def test_conservative_chunk_and_root_bounds_match_spec_not_just_hash_width():
    inv = inventory()
    expected = {
        "dataset": (190, 398),
        "manifest": (191, 399),
        "input": (4092, 396),
        "dependency": (2177, 401),
        "bucket": (262269, 552),
        "cell": (262267, 4115),
        "member": (262269, 76037),
    }
    for relation, (chunk, root) in expected.items():
        assert (inv.chunk_bytes_bound(relation), inv.root_bytes_bound(relation)) == (chunk, root)
    assert inv.chunk_bytes_bound("member") > inv.MAX_FRAME_PAYLOAD
    assert inv.chunk_count_bound("member") == 489


def test_operational_veto_precedes_iteration_and_no_arbitrary_len(monkeypatch):
    inv = inventory()
    small = dict(inv.SERVING, member=1)
    monkeypatch.setattr(inv, "SERVING", MappingProxyType(small))
    # root_codec imports immutable reference; patch only this test's local binding.
    monkeypatch.setattr(codec(), "SERVING", MappingProxyType(small))

    class Poison:
        def __len__(self):
            pytest.fail("untrusted len")

        def __iter__(self):
            pytest.fail("untrusted iteration")

    with pytest.raises(SnapshotContractError, match="INVALID_CONTRACT"):
        codec().relation_root("member", SNAPSHOT, Poison())
    with pytest.raises(SnapshotContractError, match="LIMIT_EXCEEDED"):
        codec().relation_root("member", SNAPSHOT, (object(), object()))


def test_binary_string_and_numeric_ordinal_orders_not_collation_or_text():
    c = codec()
    two = dict(row("bucket"), edge_ordinal=2)
    ten = dict(two, edge_ordinal=10)
    result = c.relation_root("bucket", SNAPSHOT, (ten, two))
    leaves = (c.row_leaf("bucket", two) + c.row_leaf("bucket", ten)).encode()
    body = b"cardbi.root-codec.chunk.v2/bucket\0" + F("U", b"0") + F("U", b"2") + F("X", leaves)
    from hashlib import sha256

    assert result.chunks[0].sha256 == sha256(body).hexdigest()
    rows = tuple(dict(row("dependency"), kind=k) for k in ("a ", "A", "a", "é", "e\u0301"))
    sorted_rows = tuple(sorted(rows, key=lambda r: r["kind"].encode("utf-8")))
    assert c.relation_root("dependency", SNAPSHOT, rows) == c.relation_root(
        "dependency", SNAPSHOT, sorted_rows
    )
    assert len({c.row_leaf("dependency", r) for r in rows}) == len(rows)
    leaves = "".join(c.row_leaf("dependency", r) for r in sorted_rows).encode()
    body = b"cardbi.root-codec.chunk.v2/dependency\0" + F("U", b"0") + F("U", b"5") + F("X", leaves)
    assert (
        c.relation_root("dependency", SNAPSHOT, rows).chunks[0].sha256 == sha256(body).hexdigest()
    )


def test_malformed_timezone_is_typed_not_arbitrary_exception_text():
    class Broken(tzinfo):
        def utcoffset(self, dt):
            raise RuntimeError("secret-not-safe-code")

    with pytest.raises(SnapshotContractError, match="INVALID_TIME"):
        codec().field_bytes("dataset", "created_at_utc", datetime(2026, 10, 27, tzinfo=Broken()))


def test_closed_field_name_rejects_custom_comparison():
    class Poison:
        def __eq__(self, other):
            raise RuntimeError("arbitrary name comparison")

    with pytest.raises(SnapshotContractError):
        codec().field_bytes("member", Poison(), SNAPSHOT)


def test_new_profile_matches_current_serving_budget_without_importing_it_into_codec():
    from cardbi.local_validation.dashboard import read_limits

    for relation in ("member", "cell", "input", "dependency", "bucket"):
        assert inventory().SERVING[relation] == read_limits.capacity(relation)


@pytest.mark.parametrize("relation", tuple(VECTORS["inventory"]))
def test_every_string_width_overflow_required_null_and_digest_syntax(relation):
    c, inv = codec(), inventory()
    for field in inv.SCHEMAS[relation]:
        if field.tag == "S":
            with pytest.raises(SnapshotContractError):
                c.field_bytes(relation, field.name, "😀" * (field.width + 1))
        if not field.nullable and field.tag != "N":
            with pytest.raises(SnapshotContractError):
                c.field_bytes(relation, field.name, None)
        if field.tag == "H":
            for invalid in ("A" * 64, "a" * 63, "a" * 65, "g" * 64):
                with pytest.raises(SnapshotContractError):
                    c.field_bytes(relation, field.name, invalid)


def test_frame_payload_and_hex_length_are_exact_bounded_bytes():
    c = codec()
    assert c._frame("X", b"x" * 15) == b"X000000000000000F" + b"x" * 15
    assert c._frame("X", b"x" * 262144)[:17] == b"X0000000000040000"
    with pytest.raises(SnapshotContractError, match="LIMIT_EXCEEDED"):
        c._frame("X", b"x" * 262145)


def test_only_closed_relations_no_v1_or_cached_digest_fallback():
    for relation in ("cell.v1", "publication", "pointer", "CELL", None):
        with pytest.raises(SnapshotContractError):
            codec().relation_root(relation, SNAPSHOT, ())

    class Poison(tuple):
        def __len__(self):
            pytest.fail("subclass len")

    with pytest.raises(SnapshotContractError):
        codec().relation_root("member", SNAPSHOT, Poison())
