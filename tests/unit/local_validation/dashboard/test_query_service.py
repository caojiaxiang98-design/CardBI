"""Read service authority and cursor binding; no SQL or source capability."""

from contextlib import contextmanager
from dataclasses import replace
import importlib

import pytest

from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.dashboard.contracts import (
    DashboardQuery,
    DashboardSelection,
    query_sha256,
)
from cardbi.local_validation.contracts import LocalMerchantKey
from tests.helpers.local_validation import principal, AUB, SWIFTPASS
from tests.unit.local_validation.dashboard.test_query import make_dataset


class Reader:
    def __init__(self, dataset, fail_exit=False):
        self.dataset = dataset
        self.calls = []
        self.fail_exit = fail_exit

    @contextmanager
    def hold(self, snapshot_id, actor):
        self.calls.append((snapshot_id, actor.actor_ref))
        yield self.dataset
        if self.fail_exit:
            raise SnapshotContractError("NOT_PUBLISHED")


def service(reader, secret=b"synthetic-test-key-32bytes-exactly!"):
    module = importlib.import_module("cardbi.local_validation.dashboard.query")
    return module.DashboardQueryService(reader, cursor_key=secret)


def setup(*, fail_exit=False):
    dataset = make_dataset()
    query = DashboardQuery(dataset.snapshot_id, DashboardSelection(dataset.scope))
    reader = Reader(dataset, fail_exit)
    return dataset, query, reader, service(reader)


def test_held_query_returns_bound_view():
    dataset, query, reader, reads = setup()
    view = reads.query(query, principal())
    assert view.dataset_sha256 == dataset.dataset_sha256
    assert reader.calls == [(query.snapshot_id, principal().actor_ref)]


def test_authorization_rejected_before_reader():
    _, query, reader, reads = setup()
    actor = replace(principal(), institution_ids=(AUB,))
    with pytest.raises(SnapshotContractError):
        reads.query(query, actor)
    with pytest.raises(SnapshotContractError):
        reads.options(query, "payment_channel_ids", None, actor, limit=1)
    assert reader.calls == []


def test_options_cursor_replays_exact_continuation():
    _, query, reader, reads = setup()
    first = reads.options(query, "payment_channel_ids", None, principal(), limit=1)
    assert len(first.options) == 1 and first.next_cursor
    second = reads.options(query, "payment_channel_ids", first.next_cursor, principal(), limit=1)
    assert second.options[0].value != first.options[0].value
    assert second.next_cursor is None
    assert len(reader.calls) == 2


@pytest.mark.parametrize(
    "change", ["actor", "query", "dimension", "limit", "signature", "key", "oversize"]
)
def test_cursor_cannot_change_context(change):
    _, query, reader, reads = setup()
    first = reads.options(query, "payment_channel_ids", None, principal(), limit=1)
    actor, dimension, limit, token = principal(), "payment_channel_ids", 1, first.next_cursor
    if change == "actor":
        actor = replace(actor, actor_ref="another-actor")
    elif change == "query":
        query = replace(query, selection=replace(query.selection, currencies=("PHP",)))
    elif change == "dimension":
        dimension = "card_types"
    elif change == "limit":
        limit = 2
    elif change == "signature":
        token = token[:-2] + ("aa" if not token.endswith("aa") else "bb")
    elif change == "key":
        reads = service(reader, b"a-different-synthetic-key-32bytes!")
    elif change == "oversize":
        token = "a" * 2049
    before = len(reader.calls)
    with pytest.raises(SnapshotContractError):
        reads.options(query, dimension, token, actor, limit=limit)
    assert len(reader.calls) == before


def test_cursor_binds_snapshot_and_held_dataset():
    dataset, query, reader, reads = setup()
    first = reads.options(query, "payment_channel_ids", None, principal(), limit=1)
    with pytest.raises(SnapshotContractError):
        reads.options(
            replace(query, snapshot_id="e" * 64),
            "payment_channel_ids",
            first.next_cursor,
            principal(),
            limit=1,
        )
    # A structurally valid different dataset identity at the same snapshot is
    # still a cursor conflict, regardless of repository authority below it.
    other = make_dataset(record_changes={0: {"merchant_id": "another-mid"}})
    assert other.dataset_sha256 != dataset.dataset_sha256
    reader.dataset = other
    with pytest.raises(SnapshotContractError):
        reads.options(query, "payment_channel_ids", first.next_cursor, principal(), limit=1)


def test_hold_exit_expiry_releases_no_query_or_options_result():
    _, query, _, reads = setup(fail_exit=True)
    with pytest.raises(SnapshotContractError):
        reads.query(query, principal())
    with pytest.raises(SnapshotContractError):
        reads.options(query, "payment_channel_ids", None, principal(), limit=1)


def test_merchant_cursor_preserves_composite_key():
    _, query, _, reads = setup()
    first = reads.options(query, "merchant_keys", None, principal(), limit=1)
    second = reads.options(query, "merchant_keys", first.next_cursor, principal(), limit=1)
    assert first.options[0].value != second.options[0].value


@pytest.mark.parametrize(
    "token", [True, 42, b"cursor", [], "x" * 2049], ids=["bool", "int", "bytes", "list", "size"]
)
def test_invalid_cursor_type_or_size_rejects_before_repository(token):
    _, query, reader, reads = setup()
    with pytest.raises(SnapshotContractError):
        reads.options(query, "payment_channel_ids", token, principal(), limit=1)
    assert reader.calls == []


def test_review_unicode_cursor_fits_complete_wire_budget():
    from cardbi.local_validation.dashboard.query import DashboardOptions
    from cardbi.local_validation.dashboard.query_cursor import OptionCursor

    actor = replace(principal(), actor_ref="😀" * 64 + "界" * 64)
    context = (actor.actor_ref, "a" * 64, "b" * 64, "merchant_keys", "1", "c" * 64)
    position = LocalMerchantKey(AUB, "店" * 255)
    cursor = OptionCursor(b"synthetic-review-key-32-bytes-long")
    inner = cursor.seal(context, position)
    outer = "c" * 64 + "~" + inner
    assert len(outer) <= 2048, (
        "Signer must reserve the dataset prefix, not just bound its inner token"
    )
    page = DashboardOptions("a" * 64, "c" * 64, "b" * 64, "merchant_keys", (), (), outer)
    assert page.next_cursor == outer
    assert cursor.open(inner, context, merchant=True) == position


@pytest.mark.parametrize("institution", [AUB, SWIFTPASS])
@pytest.mark.parametrize(
    "actor_text,mid",
    [
        ("😀" * 64 + "界" * 64, "店" * 255),
        ("😀" * 128, "😀" * 255),
        ("\U0010ffff" * 128, "\U0010ffff" * 255),
    ],
    ids=["review-mixed", "four-byte-emoji", "four-byte-max-scalar"],
)
def test_max_unicode_merchant_continuation_round_trips_service(
    monkeypatch, institution, actor_text, mid
):
    from cardbi.local_validation.dashboard.query_contracts import (
        DashboardOption,
        DashboardOptionPage,
    )

    dataset, query, reader, reads = setup()
    actor = replace(principal(), actor_ref=actor_text)
    assert len(actor.actor_ref) == 128 and len(mid) == 255
    position = LocalMerchantKey(institution, mid)
    final = LocalMerchantKey(institution, mid[:-1] + "終")

    def bounded_page(dataset_arg, query_arg, dimension, after, limit):
        assert dataset_arg is dataset and query_arg == query and limit == 1
        assert after is None or after == position
        value = position if after is None else final
        return DashboardOptionPage(
            dataset.snapshot_id,
            dataset.dataset_sha256,
            query_sha256(query),
            dimension,
            (DashboardOption(value, "Synthetic merchant"),),
            (),
            position if after is None else None,
        )

    module = importlib.import_module("cardbi.local_validation.dashboard.query")
    monkeypatch.setattr(module, "query_options", bounded_page)
    first = reads.options(query, "merchant_keys", None, actor, limit=1)
    assert first.options[0].value == position
    assert first.next_cursor is not None and len(first.next_cursor) <= 2048
    second = reads.options(query, "merchant_keys", first.next_cursor, actor, limit=1)
    assert second.options[0].value == final and second.next_cursor is None
    assert reader.calls == [(query.snapshot_id, actor_text)] * 2


@pytest.mark.parametrize(
    "component", range(6), ids=["actor", "snapshot", "query", "dimension", "limit", "dataset"]
)
def test_context_digest_retains_every_binding(component):
    from cardbi.local_validation.dashboard.query_cursor import OptionCursor

    cursor = OptionCursor(b"synthetic-context-key-32bytes-long")
    context = ("😀" * 128, "a" * 64, "b" * 64, "merchant_keys", "100", "c" * 64)
    position = LocalMerchantKey(AUB, "😀" * 255)
    token = cursor.seal(context, position)
    changed = list(context)
    changed[component] = changed[component][:-1] + "x"
    with pytest.raises(SnapshotContractError):
        cursor.open(token, tuple(changed), merchant=True)
    assert cursor.open(token, context, merchant=True) == position


def test_changed_outer_dataset_prefix_rejects_before_reader():
    _, query, reader, reads = setup()
    first = reads.options(query, "merchant_keys", None, principal(), limit=1)
    assert first.next_cursor
    prefix, inner = first.next_cursor.split("~")
    different_prefix = ("e" if prefix[0] != "e" else "f") + prefix[1:]
    before = len(reader.calls)
    with pytest.raises(SnapshotContractError):
        reads.options(query, "merchant_keys", different_prefix + "~" + inner, principal(), limit=1)
    assert len(reader.calls) == before
