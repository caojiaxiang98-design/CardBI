"""Actual SQL recorder + serving boundaries; no DB/source/large allocations."""

from contextlib import contextmanager
from dataclasses import replace
import importlib

import pytest

from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.dashboard.dataset_mapping import encode, receipt_values
from cardbi.local_validation.dashboard.dataset_transactions import SqlDatasetTransaction
from tests.helpers.local_validation import principal
from tests.unit.local_validation.dashboard.test_dataset_publication import setup


class Result:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def all(self):
        return self.rows

    def __iter__(self):
        return iter(self.rows)

    def first(self):
        return self.rows[0] if self.rows else None

    def scalars(self):
        return Result(tuple(next(iter(row.values())) for row in self.rows))


class Recorder:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def execute(self, query, *args):
        if not getattr(query, "is_select", False):
            self.calls.append(("INSERT_OR_WRITE", None))
            pytest.fail("resource veto must precede INSERT")
        table = query.get_final_froms()[0].name
        limit = None if query._limit_clause is None else query._limit_clause.value
        self.calls.append((table, limit))
        assert type(limit) is int and limit > 0, "unbounded actual SQL fetch"
        return Result(self.rows.get(table, ())[:limit])


@pytest.fixture
def stored():
    _, repo, dataset, context, store, inputs, clock, writer, reader = setup()
    receipt = writer.publish(dataset, 0)
    state = store.datasets[dataset.snapshot_id]
    rows = {"local_dashboard_" + name: relation for name, relation in encode(state).items()}
    rows["local_dashboard_publication"] = (receipt_values(receipt),)
    return state, rows, receipt, repo, context, store, inputs, clock, reader


def limits():
    return importlib.import_module("cardbi.local_validation.dashboard.read_limits")


def test_actual_header_publication_dataset_reads_are_bounded_and_hash_unchanged(stored):
    state, rows, receipt, *_ = stored
    recorder = Recorder(rows)
    tx = SqlDatasetTransaction(recorder)
    header = tx.header(state.header.snapshot_id)
    assert tx.publication(state.header.snapshot_id) == receipt
    loaded = tx.dataset(header)
    assert loaded == state and encode(loaded) == encode(state)
    receipt.check(loaded)
    calls = dict(recorder.calls)
    assert calls["local_dashboard_dataset"] == 2
    assert calls["local_dashboard_publication"] == 2
    assert calls["local_dashboard_input"] == header.input_count + 1
    assert calls["local_dashboard_member"] == header.member_count + 1
    assert calls["local_dashboard_cell"] == header.cell_count + 1
    assert calls["local_dashboard_dependency"] == 33
    assert calls["local_dashboard_bucket"] == 8193


@pytest.mark.parametrize(
    "field,cap", [("member_count", 2_000_000), ("cell_count", 100_000), ("input_count", 62)]
)
def test_oversized_header_has_no_population_queries(stored, field, cap):
    state, rows, *_ = stored
    recorder = Recorder(rows)
    with pytest.raises(SnapshotContractError, match="LIMIT_EXCEEDED"):
        SqlDatasetTransaction(recorder).dataset(replace(state.header, **{field: cap + 1}))
    assert recorder.calls == []


@pytest.mark.parametrize("relation,cap", [("input", 62), ("dependency", 32), ("bucket", 8192)])
def test_metadata_overflow_stops_before_any_population(stored, relation, cap):
    state, rows, *_ = stored
    table = "local_dashboard_" + relation
    template = rows[table][0] if rows[table] else {}
    rows[table] = (template,) * (cap + 1)
    header = state.header
    if relation == "input":
        header = replace(header, input_count=cap)
        rows["local_dashboard_dataset"] = (
            dict(rows["local_dashboard_dataset"][0], input_count=cap),
        )
    recorder = Recorder(rows)
    with pytest.raises(SnapshotContractError, match="LIMIT_EXCEEDED"):
        SqlDatasetTransaction(recorder).dataset(header)
    assert not {"local_dashboard_cell", "local_dashboard_member"} & {t for t, _ in recorder.calls}


@pytest.mark.parametrize("relation", ["member", "cell", "input"])
@pytest.mark.parametrize("change", ["missing", "extra"])
def test_exact_count_missing_or_sentinel_is_never_truncated(stored, relation, change):
    state, rows, *_ = stored
    table = "local_dashboard_" + relation
    original = rows[table]
    rows[table] = original[:-1] if change == "missing" else original + (original[0],)
    with pytest.raises(SnapshotContractError, match="INPUT_MISMATCH"):
        SqlDatasetTransaction(Recorder(rows)).dataset(state.header)


def test_zero_expected_still_fetches_sentinel_and_rejects_forgery(stored):
    state, rows, *_ = stored
    header = replace(state.header, member_count=0, cell_count=0)
    rows["local_dashboard_dataset"] = (
        dict(rows["local_dashboard_dataset"][0], member_count=0, cell_count=0),
    )
    recorder = Recorder(rows)
    with pytest.raises(SnapshotContractError, match="INPUT_MISMATCH"):
        SqlDatasetTransaction(recorder).dataset(header)
    assert ("local_dashboard_member", 1) in recorder.calls


@pytest.mark.parametrize(
    "resource,field",
    [
        ("MEMBERS", "members"),
        ("CELLS", "cells"),
        ("INPUTS", "evidence"),
        ("DEPENDENCIES", "dependencies"),
    ],
)
def test_writer_veto_precedes_revalidation_hold_and_all_sql(monkeypatch, resource, field):
    policy = limits()
    _, _, dataset, _, store, inputs, _, writer, _ = setup()
    dataset.revalidate()  # Pure DTO remains legitimate above the test serving cap.
    value = getattr(dataset.manifest if field == "dependencies" else dataset, field)
    monkeypatch.setattr(policy, resource, len(value) - 1)
    monkeypatch.setattr(type(dataset), "revalidate", lambda _: pytest.fail("late resource veto"))
    monkeypatch.setattr(store, "transaction", lambda **_: pytest.fail("replay/SQL on veto"))
    with pytest.raises(SnapshotContractError, match="LIMIT_EXCEEDED"):
        writer.publish(dataset, 0)
    assert inputs.calls == 0


@pytest.mark.parametrize("field", ["members", "cells", "evidence", "bucket_definitions"])
def test_resource_guard_never_invokes_arbitrary_len(field):
    policy = limits()
    _, _, dataset, *_ = setup()

    class Poison:
        def __len__(self):
            pytest.fail("arbitrary len called")

    object.__setattr__(dataset, field, Poison())
    with pytest.raises(SnapshotContractError, match="INVALID_CONTRACT"):
        policy.check_dataset(dataset)


def test_direct_stage_veto_has_no_insert(stored, monkeypatch):
    policy = limits()
    state, rows, _, _, context, *_ = stored
    monkeypatch.setattr(policy, "CELLS", len(state.dataset.cells) - 1)
    recorder = Recorder(rows)
    with pytest.raises(SnapshotContractError, match="LIMIT_EXCEEDED"):
        SqlDatasetTransaction(recorder).stage(state, context, encode(state))
    assert recorder.calls == []


def test_reader_authorization_and_expiry_precede_body(stored):
    state, rows, _, repo, _, _, _, clock, _ = stored
    rows["local_dashboard_dataset"] = (
        dict(rows["local_dashboard_dataset"][0], member_count=2_000_001),
    )
    recorder = Recorder(rows)

    class Store:
        @contextmanager
        def transaction(self):
            yield SqlDatasetTransaction(recorder)

    reader = repo.DashboardDatasetReader(Store(), clock=lambda: clock.now, reauthorize=lambda a: a)
    for actor in (replace(principal(), actor_ref="other"), principal()):
        if actor.actor_ref == principal().actor_ref:
            clock.now = state.header.expires_at_utc
        expected = "INVALID_TIME" if actor.actor_ref == principal().actor_ref else "UNAUTHORIZED"
        with pytest.raises(SnapshotContractError, match=expected):
            with reader.hold(state.header.snapshot_id, actor):
                pytest.fail("unauthorized/expired dataset delivered")
    assert not {"local_dashboard_cell", "local_dashboard_member"} & {t for t, _ in recorder.calls}


def test_maximum_budget_arithmetic_without_large_population():
    policy = limits()
    for relation, maximum in (
        ("member", 2_000_000),
        ("cell", 100_000),
        ("input", 62),
        ("dependency", 32),
        ("bucket", 8192),
    ):
        assert policy.row_limit(relation, maximum) == maximum + 1
        assert policy.row_limit(relation, 0) == 1
        with pytest.raises(SnapshotContractError, match="LIMIT_EXCEEDED"):
            policy.row_limit(relation, maximum + 1)


def test_raw_bytes_and_reported_month_size_do_not_define_business_row_validity():
    from cardbi.local_validation.contracts import LocalPolicy

    # Byte policy is independent. 1m is parent-reported workload context, NOT
    # measured here and not promoted to an enforced dataset/business row cap.
    assert LocalPolicy().max_source_bytes == 256 * 1024**2
    assert limits().row_limit("member", 1_000_000) == 1_000_001
    assert limits().capacity("member") == 2_000_000


@pytest.mark.parametrize("bound", [None, 0, -1, True, 2_000_002])
def test_private_fetch_cannot_remove_or_widen_operational_bound(bound):
    from cardbi.local_validation.dashboard.schema import local_dashboard_member

    recorder = Recorder({})
    with pytest.raises(SnapshotContractError):
        SqlDatasetTransaction(recorder)._rows(local_dashboard_member, "a" * 64, limit=bound)
    assert recorder.calls == []


def test_verified_zero_dataset_roundtrips_with_limit_one_bodies():
    from cardbi.local_validation.dashboard.publication_contracts import DatasetHeader, StoredDataset
    from tests.unit.local_validation.dashboard.test_dataset import build
    from tests.unit.local_validation.test_report_builder import fixture, GENERATED
    from datetime import timedelta

    bundle, receipts = fixture(empty=True)
    dataset = build(bundle)
    header = DatasetHeader(
        dataset.snapshot_id,
        principal().actor_ref,
        dataset.scope,
        dataset.dataset_sha256,
        GENERATED,
        GENERATED + timedelta(days=1),
        len(dataset.evidence),
        0,
        0,
    )
    state = StoredDataset(
        header, dataset, tuple(sorted((r.input_version_id, r.receipt_id) for r in receipts))
    )
    rows = {"local_dashboard_" + k: v for k, v in encode(state).items()}
    recorder = Recorder(rows)
    assert SqlDatasetTransaction(recorder).dataset(header) == state
    assert ("local_dashboard_member", 1) in recorder.calls and (
        "local_dashboard_cell",
        1,
    ) in recorder.calls


def test_cumulative_bucket_edges_are_checked_without_changing_pure_contract(monkeypatch):
    from decimal import Decimal
    from cardbi.contracts.report_metrics import BucketDefinition
    from cardbi.metrics.buckets import bucket_dependency
    from tests.unit.local_validation.dashboard.test_dataset import build
    from tests.unit.local_validation.test_report_builder import fixture, seal

    definitions = tuple(
        BucketDefinition(c, "synthetic-v1", (Decimal("0"), Decimal("100")), "d" * 64)
        for c in ("HKD", "USD")
    )
    bundle = fixture()[0]
    manifest = seal(
        replace(
            bundle.manifest,
            dependencies=bundle.manifest.dependencies
            + tuple(bucket_dependency(d) for d in definitions),
        )
    )
    dataset = build(replace(bundle, manifest=manifest), bucket_definitions=definitions)
    digest = dataset.dataset_sha256
    monkeypatch.setattr(limits(), "BUCKET_EDGES", 3)
    with pytest.raises(SnapshotContractError, match="LIMIT_EXCEEDED"):
        limits().check_dataset(dataset)
    *_, writer, _ = setup()
    monkeypatch.setattr(writer._store, "transaction", lambda **_: pytest.fail("SQL on bucket veto"))
    with pytest.raises(SnapshotContractError, match="LIMIT_EXCEEDED"):
        writer.publish(dataset, 0)
    assert writer._inputs.calls == 0
    dataset.revalidate()  # 4 legitimate edges exceed serving-only test cap 3.
    assert dataset.dataset_sha256 == digest


def test_same_count_corruption_still_runs_full_digest_validation(stored):
    from decimal import Decimal

    state, rows, *_ = stored
    original = rows["local_dashboard_cell"]
    rows["local_dashboard_cell"] = (
        dict(original[0], attempt_amount=original[0]["attempt_amount"] + Decimal("1")),
    ) + original[1:]
    with pytest.raises(SnapshotContractError):
        SqlDatasetTransaction(Recorder(rows)).dataset(state.header)


def test_bare_staged_header_without_publication_cannot_trigger_population(stored):
    state, rows, _, repo, _, _, _, clock, _ = stored
    rows["local_dashboard_publication"] = ()
    recorder = Recorder(rows)

    class Store:
        @contextmanager
        def transaction(self):
            yield SqlDatasetTransaction(recorder)

    reader = repo.DashboardDatasetReader(Store(), clock=lambda: clock.now, reauthorize=lambda a: a)
    with pytest.raises(SnapshotContractError, match="NOT_PUBLISHED"):
        with reader.hold(state.header.snapshot_id, principal()):
            pytest.fail("bare header became authority")
    assert not {"local_dashboard_cell", "local_dashboard_member"} & {t for t, _ in recorder.calls}


def test_build_metadata_select_and_institution_sentinel_are_bounded(stored):
    state, rows, _, _, context, store, *_ = stored
    record = store.builds[context.build_id]
    from cardbi.local_validation.dashboard.publication_contracts import scope_digest

    rows["local_dashboard_build"] = (
        dict(
            build_id=record.build_id,
            actor_ref=record.actor_ref,
            scope_sha256=scope_digest(record.scope),
            window_start=record.scope.window.start,
            window_end=record.scope.window.end,
            comparison_start=None,
            comparison_end=None,
            payload_sha256=record.payload_sha256,
            expected_generation=record.expected_generation,
            lease_owner=record.owner,
            lease_generation=record.fence,
            lease_expires_at_utc=record.lease_expires_at_utc,
            expires_at_utc=record.expires_at_utc,
            state=record.state,
            snapshot_id=record.snapshot_id,
        ),
    )
    rows["local_dashboard_build_institution"] = tuple(
        dict(institution_id=i) for i in record.scope.institution_ids
    )
    recorder = Recorder(rows)
    assert SqlDatasetTransaction(recorder).build(record.build_id) == record
    assert recorder.calls == [
        ("local_dashboard_build", 2),
        ("local_dashboard_build_institution", 3),
    ]


def test_tuple_subclass_len_is_not_called():
    class Poison(tuple):
        def __len__(self):
            pytest.fail("tuple subclass len called")

    dataset = setup()[2]
    object.__setattr__(dataset, "cells", Poison())
    with pytest.raises(SnapshotContractError, match="INVALID_CONTRACT"):
        limits().check_dataset(dataset)


def test_encoded_overflow_is_rejected_before_insert_even_with_admitted_dataset(stored, monkeypatch):
    state, rows, _, _, context, *_ = stored
    encoded = encode(state)
    count = len(state.dataset.members)
    monkeypatch.setattr(limits(), "MEMBERS", count)
    encoded["member"] += (encoded["member"][0],)
    recorder = Recorder(rows)
    with pytest.raises(SnapshotContractError, match="LIMIT_EXCEEDED"):
        SqlDatasetTransaction(recorder).stage(state, context, encoded)
    assert recorder.calls == []


@pytest.mark.parametrize("relation", ["dataset", "publication"])
def test_singular_metadata_duplicate_is_not_normalized(stored, relation):
    state, rows, *_ = stored
    rows["local_dashboard_" + relation] *= 2
    tx = SqlDatasetTransaction(Recorder(rows))
    with pytest.raises(SnapshotContractError, match="INPUT_MISMATCH"):
        (tx.header if relation == "dataset" else tx.publication)(state.header.snapshot_id)


def test_actual_http_limit_error_has_no_body_fallback_source_or_mutation(stored, monkeypatch):
    from cardbi.local_validation.dashboard.api import router
    from cardbi.local_validation.dashboard.query import DashboardQueryService
    from tests.contract.test_local_api import client, BASE
    from tests.contract.test_dashboard_request_models import query_body

    state, rows, _, repo, _, _, _, clock, _ = stored
    original = encode(state)
    monkeypatch.setattr(limits(), "MEMBERS", len(state.dataset.members) - 1)
    recorder = Recorder(rows)

    class Store:
        @contextmanager
        def transaction(self):
            yield SqlDatasetTransaction(recorder)

    reader = repo.DashboardDatasetReader(Store(), clock=lambda: clock.now, reauthorize=lambda a: a)
    test, ports, sessions = client(True)
    reads = DashboardQueryService(reader, cursor_key=b"synthetic-limit-key-32-bytes!!!!!")
    test.app.include_router(router(sessions, reads))
    body = query_body()
    body["snapshot_id"] = state.header.snapshot_id
    body["selection"]["scope"]["institution_ids"] = list(state.header.scope.institution_ids)
    body["selection"]["payment_channel_ids"] = []
    body["selection"]["merchant_keys"] = []
    response = test.post(BASE + "/dashboard/query", json=body)
    assert response.status_code == 429
    assert response.json()["detail"]["code"] == "LIMIT_EXCEEDED"
    assert "view" not in response.json() and ports.source_calls == 0 and ports.calls == []
    assert not {"local_dashboard_cell", "local_dashboard_member"} & {t for t, _ in recorder.calls}
    assert rows == {
        **{"local_dashboard_" + k: v for k, v in original.items()},
        "local_dashboard_publication": rows["local_dashboard_publication"],
    }
