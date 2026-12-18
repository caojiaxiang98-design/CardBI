"""Safe labelled tables remain part of the one immutable dashboard view."""

from dataclasses import replace
from datetime import date
import importlib

import pytest

from cardbi.contracts.report_input import DateWindow, SnapshotContractError
from cardbi.contracts.report_metrics import MetricValue
from cardbi.contracts.report_input import CapabilityState
from tests.unit.local_validation.dashboard.test_contracts import evidence_view as _evidence_view


@pytest.fixture
def evidence_view():
    return _evidence_view.__wrapped__()


def contract():
    return importlib.import_module("cardbi.local_validation.dashboard.table_contracts")


def metric(value=1):
    return MetricValue(
        "consumption.terminal_count", "v1", value, None, value, None, CapabilityState.AVAILABLE, ()
    )


def row(labels=("100570000001", "000 MID")):
    return contract().DashboardTableRow(
        DateWindow(date(2026, 10, 17), date(2026, 10, 18)), labels, (metric(),)
    )


def table(**patch):
    values = dict(
        table_id="merchant-table",
        module_id="merchant",
        label_fields=("institution_id", "merchant_id"),
        rows=(row(),),
    )
    return contract().DashboardTable(**(values | patch))


def test_composite_mid_labels_preserved_without_fact_dimensions():
    result = table()
    assert result.rows[0].labels == ("100570000001", "000 MID")
    assert result.rows[0].metrics == (metric(),)
    assert not hasattr(result.rows[0], "dimensions")


@pytest.mark.parametrize(
    "fields", [("masked_card_group",), ("pan",), ("group_key",), (), ("currency", "currency")]
)
def test_private_or_ambiguous_label_fields_rejected(fields):
    with pytest.raises(SnapshotContractError):
        table(label_fields=fields)


def test_row_arity_and_bounds():
    with pytest.raises(SnapshotContractError):
        table(rows=(row(("only-one",)),))
    with pytest.raises(SnapshotContractError):
        table(rows=(row(),) * 101)
    with pytest.raises(SnapshotContractError):
        row(("x" * 256, "MID"))


def test_registered_serialization_roundtrip_and_closed_fields():
    from cardbi.local_validation.dashboard.serialization import from_json, to_json

    result = table()
    assert from_json(to_json(result), type(result)) == result
    raw = to_json(result).replace(b'"rows":', b'"raw_pan":"x","rows":')
    with pytest.raises(SnapshotContractError):
        from_json(raw, type(result))


def test_table_metrics_revalidate_not_silently_repaired():
    result = table()
    object.__setattr__(result.rows[0].metrics[0], "value", "invalid-number")
    with pytest.raises(SnapshotContractError):
        replace(result)


def view_table(view, **patch):
    module = view.chapters[0].modules[0]
    item = contract().DashboardTableRow(view.scope.window, ("合计",), module.rows[0].metrics)
    return contract().DashboardTable(
        **(
            dict(
                table_id="overview-table",
                module_id=module.module_id,
                label_fields=("period",),
                rows=(item,),
            )
            | patch
        )
    )


def test_tables_roundtrip_as_part_of_same_view(evidence_view):
    from cardbi.local_validation.dashboard.serialization import from_json, to_json

    result = replace(evidence_view, tables=(view_table(evidence_view),))
    assert from_json(to_json(result), type(result)) == result


@pytest.mark.parametrize(
    "change", ["unknown-module", "mismatched-metric", "outside-window", "duplicate-id"]
)
def test_view_rejects_unbound_table_evidence(evidence_view, change):
    item = view_table(evidence_view)
    if change == "unknown-module":
        item = replace(item, module_id="not-present")
    elif change == "mismatched-metric":
        m = replace(item.rows[0].metrics[0], value=999)
        item = replace(item, rows=(replace(item.rows[0], metrics=(m,)),))
    elif change == "outside-window":
        item = replace(
            item,
            rows=(replace(item.rows[0], window=DateWindow(date(2026, 1, 1), date(2026, 1, 1))),),
        )
    with pytest.raises(SnapshotContractError):
        replace(evidence_view, tables=(item, item) if change == "duplicate-id" else (item,))
