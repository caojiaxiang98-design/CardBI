"""Shared wire/immutable metadata work bounds with real value validation intact."""

import builtins
from copy import deepcopy
from dataclasses import dataclass, make_dataclass
from datetime import UTC, datetime, timedelta, timezone
from decimal import Context, Decimal, Inexact, localcontext
from hashlib import sha256

import pytest

from cardbi.contracts import report_input as shared
from cardbi.contracts.report_metrics import MetricValue
from cardbi.local_validation.dashboard import dataset_contracts as dataset_api
from cardbi.metrics import buckets
from tests.performance.test_dashboard_baseline import make_baseline_fixture
from tests.unit.local_validation.dashboard.test_query import make_dataset


@pytest.fixture(scope="module")
def representative():
    return make_baseline_fixture(transaction_count=8000, merchant_count=1000).dataset


def test_existing_canonical_dataset_and_report_goldens(representative):
    from cardbi.local_validation.dashboard.archive_rendering import render_dashboard_archive
    from cardbi.local_validation.dashboard.contracts import DashboardQuery, DashboardSelection
    from cardbi.local_validation.dashboard.presentation import project_dashboard
    from cardbi.local_validation.dashboard.serialization import to_json
    from tests.unit.local_validation.test_report_builder import builder, fixture, spec

    query = DashboardQuery(representative.snapshot_id, DashboardSelection(representative.scope))
    view = project_dashboard(representative, query)
    bundle, receipts = fixture()
    values = {
        "manifest": shared.canonical_manifest(representative.manifest),
        "receipts": shared._canonical(shared._wire(receipts)),
        "cells": shared._canonical(shared._wire(representative.cells)),
        "dataset": shared._canonical(shared._wire(representative)),
        "view": to_json(view),
        "archive": render_dashboard_archive(view),
        "legacy_report": shared._canonical(shared._wire(builder(bundle).build(receipts, spec()))),
    }
    expected = {
        "manifest": "ae99a688ff90eaea05758d5e82af6109a743bdf3d7c34d7dd218beb122f70962",
        "receipts": "342e130e5aa6a5c09d5703374473db4d782f55f5475aa562654d40bac448de4c",
        "cells": "176e36b94ff880f9495fc24d9e2857867fb8b8410cd225c11924c582fe9f695e",
        "dataset": "07680cecefef56821ff21ff0bd83274bf640c1622d5a02365a47f7f56a978702",
        "view": "6e574e2eda7876b16afb4a0cad04c13e0d58fa2dad88c62dae979a0f1c01ca3c",
        "archive": "a6871c337fc2b44494ff816de0715ba5cf88d12dce662a441fe66f64b6f84d1c",
        "legacy_report": "9c9b849dfa02a9ffd48f9ea36f5bf4a87aa23404c77d9e94798f02872576476c",
    }
    assert {name: sha256(data).hexdigest() for name, data in values.items()} == expected
    assert representative.dataset_sha256 == (
        "6076f5a419b8c24f12d11ef0cd90d36592604d82dce6e4347cbf83b70cd22296"
    )


def test_bucket_label_derivation_once_per_definition_per_validation(representative, monkeypatch):
    calls, validations, digests = [], [], []
    original = buckets.assign_bucket
    member = dataset_api.DatasetMember.__post_init__
    digest = dataset_api.dataset_digest

    def assign(amount, definition):
        calls.append((definition.currency, amount))
        return original(amount, definition)

    def validate(value):
        validations.append(value)
        return member(value)

    def hash_dataset(value):
        digests.append(value)
        return digest(value)

    monkeypatch.setattr(buckets, "assign_bucket", assign)
    monkeypatch.setattr(dataset_api.DatasetMember, "__post_init__", validate)
    monkeypatch.setattr(dataset_api, "dataset_digest", hash_dataset)
    expected = sum(len(d.edges) for d in representative.bucket_definitions)
    representative.revalidate()
    assert len(calls) == expected == 12
    assert len(validations) == 8000 and len(digests) == 2
    representative.revalidate()
    assert len(calls) == 2 * expected  # call-local labels, never cross-request data cache
    assert len(validations) == 16000 and len(digests) == 4


def test_exact_primitives_bypass_nonprimitive_type_probes(monkeypatch):
    probes = []

    def observe(value, kind):
        probes.append(kind)
        return builtins.isinstance(value, kind)

    monkeypatch.setattr(shared, "isinstance", observe, raising=False)
    for value in (None, "Unicode 分店 😀", 0, 123, True, False):
        assert shared._wire(value) is value
    assert probes == [], "primitive wire values must not traverse datetime/Decimal/enum probes"


def test_dataclass_metadata_lookup_is_bounded_and_keyed_by_actual_class(monkeypatch):
    helper = getattr(shared, "_field_names", None)
    assert callable(helper), "missing bounded class-only field metadata helper"
    helper.cache_clear()
    first = make_dataclass("SameName", [("first", object)], frozen=True)
    second = make_dataclass("SameName", [("second", object)], frozen=True)
    original = shared.fields
    lookups = []

    def fields(cls):
        lookups.append(cls)
        return original(cls)

    monkeypatch.setattr(shared, "fields", fields)
    for index in range(4):
        a, b = first(index), second(str(index))
        shared._immutable(a)
        shared._immutable(b)
        assert shared._wire(a) == {"first": index}
        assert shared._wire(b) == {"second": str(index)}
    assert lookups == [first, second]
    maximum = helper.cache_info().maxsize
    assert maximum is not None and 0 < maximum <= 256
    for index in range(maximum + 5):
        kind = make_dataclass("Eviction", [(f"field_{index}", object)], frozen=True)
        assert shared._wire(kind(index)) == {f"field_{index}": index}
    assert helper.cache_info().currsize <= maximum
    assert shared._wire(first("new value after eviction")) == {"first": "new value after eviction"}


def test_cached_metadata_never_caches_instance_values_or_validation_results():
    @dataclass(frozen=True)
    class Value:
        payload: object

    first = Value("old")
    shared._immutable(first)
    assert shared._wire(first) == {"payload": "old"}
    assert shared._wire(Value("new")) == {"payload": "new"}
    object.__setattr__(first, "payload", ["mutable corruption"])
    with pytest.raises(shared.SnapshotContractError):
        shared._immutable(first)
    with pytest.raises(shared.SnapshotContractError):
        shared._wire(first)
    for bad in ((),):
        assert shared._wire(bad) == []
    for bad in ([1], {"x": 1}, ("ok", [1]), Decimal("NaN"), Decimal("Infinity")):
        with pytest.raises(shared.SnapshotContractError):
            shared._immutable(Value(bad))


def test_fast_wire_retains_enum_date_utc_money_and_utf8_failures():
    assert shared._wire(shared.CapabilityState.AVAILABLE) == "available"
    assert shared._wire(datetime(2026, 10, 1, tzinfo=UTC)) == "2026-10-01T00:00:00.000000Z"
    assert shared._wire(datetime(2026, 10, 1, tzinfo=UTC).date()) == "2026-10-01"
    for bad in (datetime(2026, 10, 1), datetime(2026, 10, 1, tzinfo=timezone(timedelta(hours=8)))):
        with pytest.raises(shared.SnapshotContractError):
            shared._wire(bad)
    value = MetricValue(
        "consumption.success_amount",
        "v1",
        None,
        None,
        Decimal("12.30"),
        "PHP",
        shared.CapabilityState.AVAILABLE,
        (),
    )
    with localcontext(Context(prec=2, traps=[Inexact])):
        assert shared._wire(value)["value"] == "12.30"
        assert shared._wire(Decimal("0.123456789")) == "0.123456789"
    with pytest.raises(UnicodeEncodeError):
        shared._canonical(shared._wire(("\ud800",)))


@pytest.mark.parametrize(
    "field,value", [("bucket_label", "invented"), ("bucket_version", "future-v9")]
)
def test_precomputed_labels_do_not_skip_per_cell_label_or_version(field, value):
    dataset = deepcopy(make_dataset(buckets=True))
    cell = dataset.cells[0]
    object.__setattr__(cell, field, value)
    object.__setattr__(
        cell,
        "cell_id",
        dataset_api.content_digest(
            "cardbi.dashboard-cell.v1", (cell.dimensions, cell.bucket_label, cell.bucket_version)
        ),
    )
    object.__setattr__(dataset, "cells", tuple(sorted(dataset.cells, key=lambda c: c.cell_id)))
    object.__setattr__(dataset, "dataset_sha256", dataset_api.dataset_digest(dataset))
    with pytest.raises(shared.SnapshotContractError, match="BUCKET_UNAPPROVED"):
        dataset.revalidate()
