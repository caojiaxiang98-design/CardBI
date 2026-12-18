from dataclasses import replace
import pytest
from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.dashboard.query_contracts import DIMENSIONS
from tests.helpers.local_validation import principal
from tests.unit.local_validation.dashboard.test_query_service import setup


def test_batch_matches_seven_single_pages_and_cursors():
    _, query, _, reads = setup()
    batch = reads.options_batch(query, principal(), limit=1)
    assert batch.version == "cardbi.dashboard-options-batch.v1"
    assert tuple(p.dimension for p in batch.pages) == DIMENSIONS
    for page in batch.pages:
        assert page == reads.options(query, page.dimension, None, principal(), limit=1)
        if page.next_cursor:
            assert reads.options(
                query, page.dimension, page.next_cursor, principal(), limit=1
            ).options
    with pytest.raises(SnapshotContractError):
        replace(batch, pages=batch.pages[:-1])
    with pytest.raises(SnapshotContractError):
        replace(batch, pages=(replace(batch.pages[0], query_sha256="f" * 64), *batch.pages[1:]))


def test_batch_uses_one_hold_and_prepare(monkeypatch):
    from cardbi.local_validation.dashboard import query_core

    _, query, reader, reads = setup()
    original = query_core.prepare_query
    calls = []

    def prepare(*args):
        calls.append(1)
        return original(*args)

    monkeypatch.setattr(query_core, "prepare_query", prepare)
    reads.options_batch(query, principal())
    assert len(reader.calls) == len(calls) == 1


def test_batch_exit_failure_has_no_result():
    _, query, reader, reads = setup(fail_exit=True)
    with pytest.raises(SnapshotContractError):
        reads.options_batch(query, principal())
    assert len(reader.calls) == 1


@pytest.mark.parametrize("limit", [0, 101, True, None])
def test_batch_invalid_limit_before_hold(limit):
    _, query, reader, reads = setup()
    with pytest.raises(SnapshotContractError):
        reads.options_batch(query, principal(), limit=limit)
    assert reader.calls == []


@pytest.mark.parametrize("limit", [1, 50, 100])
@pytest.mark.parametrize(
    "selection_changes",
    [
        {"payment_channel_ids": ("01",), "card_types": ("Debit card",), "currencies": ("PHP",)},
        {"payment_channel_ids": ("02",)},
        {},
    ],
)
def test_filtered_batch_preserves_own_filter_omission_and_empty_intersection(
    limit, selection_changes
):
    _, query, _, reads = setup()
    query = replace(query, selection=replace(query.selection, **selection_changes))
    batch = reads.options_batch(query, principal(), limit=limit)
    for page in batch.pages:
        assert page == reads.options(query, page.dimension, None, principal(), limit=limit)


def test_unknown_selection_and_unauthorized_rejected():
    from tests.helpers.local_validation import AUB

    _, query, reader, reads = setup()
    with pytest.raises(SnapshotContractError):
        reads.options_batch(query, replace(principal(), institution_ids=(AUB,)))
    assert not reader.calls
    with pytest.raises(SnapshotContractError):
        reads.options_batch(
            replace(query, selection=replace(query.selection, currencies=("USD",))), principal()
        )


def test_unicode_merchant_and_selected_outside_first_page():
    from tests.unit.local_validation.dashboard.test_query import make_dataset
    from tests.unit.local_validation.dashboard.test_query_service import Reader, service
    from cardbi.local_validation.dashboard.contracts import DashboardQuery, DashboardSelection
    from cardbi.local_validation.contracts import LocalMerchantKey
    from tests.helpers.local_validation import AUB

    dataset = make_dataset(record_changes={0: {"merchant_id": "中文/商户"}})
    reader = Reader(dataset)
    reads = service(reader)
    query = DashboardQuery(
        dataset.snapshot_id,
        DashboardSelection(dataset.scope, merchant_keys=(LocalMerchantKey(AUB, "中文/商户"),)),
    )
    batch = reads.options_batch(query, principal(), limit=1)
    page = batch.pages[2]
    assert page.selected[0].value == LocalMerchantKey(AUB, "中文/商户")
    assert page.selected[0] not in page.options
    assert page == reads.options(query, "merchant_keys", None, principal(), limit=1)


def test_batch_has_one_dataset_revalidation_not_seven(monkeypatch):
    from cardbi.local_validation.dashboard.dataset_contracts import DashboardDataset

    _, query, _, reads = setup()
    original = DashboardDataset.revalidate
    calls = []

    def check(self):
        calls.append(1)
        return original(self)

    monkeypatch.setattr(DashboardDataset, "revalidate", check)
    reads.options_batch(query, principal())
    assert calls == [1]


def test_late_page_failure_releases_hold_without_partial_result(monkeypatch):
    from cardbi.local_validation.dashboard import query_core

    _, query, reader, reads = setup()
    original = query_core._prepared_options
    calls = []

    def project(*args):
        calls.append(1)
        if len(calls) == 4:
            raise SnapshotContractError("INPUT_MISMATCH")
        return original(*args)

    monkeypatch.setattr(query_core, "_prepared_options", project)
    with pytest.raises(SnapshotContractError):
        reads.options_batch(query, principal())
    assert len(calls) == 4 and len(reader.calls) == 1
