"""Pure synthetic query/projection regressions; no runtime fixtures."""

from dataclasses import replace
from datetime import date, datetime, UTC
from decimal import Decimal, Context, Inexact, localcontext
from hashlib import sha256
import importlib

import pytest

from cardbi.contracts.report_facts import FixedInputRow
from cardbi.contracts.report_input import DateWindow, CapabilityState, SnapshotContractError
from cardbi.contracts.report_metrics import BucketDefinition
from cardbi.local_validation.contracts import LocalMerchantKey
from cardbi.local_validation.dashboard.contracts import (
    DashboardScope,
    DashboardSelection,
    DashboardQuery,
    query_sha256,
)
from cardbi.local_validation.dashboard.dataset import build_dataset
from cardbi.metrics.buckets import bucket_dependency
from tests.helpers.local_validation import AUB, SWIFTPASS, WINDOW
from tests.unit.local_validation.test_report_builder import fixture, seal, encoded


def make_dataset(
    *,
    days=(17, 18),
    comparison=None,
    empty=False,
    buckets=False,
    extra=0,
    original_currencies=False,
    record_changes=None,
    early_comparison=False,
    extra_failures=False,
    extra_transform=None,
    bucket_edges=None,
):
    bundle = fixture(days=days, empty=empty)[0]
    rows = []
    for index, row in enumerate(bundle.rows):
        record = replace(
            row.record,
            currency=row.record.currency if original_currencies else "PHP",
            payment_channel_id="01" if index % 2 == 0 else "02",
            card_type="信用 卡" if index % 2 == 0 else "Debit card",
            payment_type_id="在线 支付",
            three_ds_fee_tag="on 3DS" if index % 2 == 0 else "non 3DS",
        )
        if record_changes and index in record_changes:
            record = replace(record, **record_changes[index])
        rows.append(replace(row, record=record))
    if extra:
        first = rows[0]
        for i in range(extra * 3):
            key = sha256(f"query-key:{i}".encode()).hexdigest()
            content = sha256(f"query-content:{i}".encode()).hexdigest()
            framed = sha256()
            for part in ("cardbi.card-order2.row-version.v1", key, content):
                data = part.encode()
                framed.update(len(data).to_bytes(8, "big"))
                framed.update(data)
            record = replace(
                first.record,
                candidate_key_digest=key,
                canonical_digest=content,
                row_version_id=framed.hexdigest(),
                merchant_id=f"additional-{i // 3:02}",
                payment_channel_id="02",
                amount=Decimal("30.00"),
                amount_text="30.00",
            )
            if extra_failures:
                from cardbi.ingestion.card_order2.models import TransactionStatus

                record = replace(
                    record,
                    status=TransactionStatus.FAILED,
                    payment_response_code=f"raw-{i // 3:02}",
                )
            if extra_transform:
                record = extra_transform(record, i)
            rows.append(
                FixedInputRow(
                    record,
                    first.selection,
                    first.batch_id,
                    first.observed_at_utc,
                    first.committed_at_utc,
                )
            )
    evidence = []
    selections = []
    for old in bundle.evidence:
        unit_rows = [r for r in rows if r.selection == old.selection]
        chosen = replace(
            old.selection,
            accepted_content_sha256=sha256(
                encoded(sorted(r.record.canonical_digest for r in unit_rows))
            ).hexdigest(),
        )
        member = sha256(
            encoded(
                {
                    "domain": "cardbi.report-members.v1",
                    "input_version_id": chosen.input_version_id,
                    "row_version_ids": sorted(r.record.row_version_id for r in unit_rows),
                }
            )
        ).hexdigest()
        evidence.append(
            replace(
                old,
                selection=chosen,
                member_sha256=member,
                accepted_count=len(unit_rows),
                parsed_count=len(unit_rows) + old.duplicate_count,
                raw_count=len(unit_rows) + old.duplicate_count,
            )
        )
        selections.append(chosen)
        rows = [replace(r, selection=chosen) if r.selection == old.selection else r for r in rows]
    if early_comparison:
        evidence = [
            replace(e, committed_at_utc=datetime(2026, 10, 15, tzinfo=UTC))
            if e.selection.batch_identity.business_date == date(2026, 10, 15)
            else e
            for e in evidence
        ]
    definitions = (
        (
            BucketDefinition(
                "PHP", "test-v1", bucket_edges or (Decimal("0.00"), Decimal("10.00")), "b" * 64
            ),
        )
        if buckets
        else ()
    )
    manifest = seal(
        replace(
            bundle.manifest,
            inputs=tuple(selections),
            dependencies=bundle.manifest.dependencies
            + tuple(bucket_dependency(d) for d in definitions),
        )
    )
    bundle = replace(bundle, manifest=manifest, evidence=tuple(evidence), rows=tuple(rows))
    scope = DashboardScope(WINDOW, comparison, (AUB, SWIFTPASS))
    return build_dataset(bundle, scope, "a" * 64, bucket_definitions=definitions)


def project(dataset, selection=None):
    module = importlib.import_module("cardbi.local_validation.dashboard.presentation")
    query = DashboardQuery(dataset.snapshot_id, selection or DashboardSelection(dataset.scope))
    return module.project_dashboard(dataset, query)


def options(dataset, query, dimension, after=None, limit=50):
    module = importlib.import_module("cardbi.local_validation.dashboard.query_core")
    return module.query_options(dataset, query, dimension, after, limit)


def metric(view, metric_id, currency=None):
    return next(m for m in view.kpis if (m.metric_id, m.currency) == (metric_id, currency))


def chart(view, chart_id):
    return next(c for c in view.charts if c.chart_id == chart_id)


def test_php_two_channel_and_mid_filter():
    dataset = make_dataset()
    selection = DashboardSelection(
        dataset.scope,
        payment_channel_ids=("01", "02"),
        merchant_keys=(LocalMerchantKey(AUB, "0003/branch"),),
        currencies=("PHP",),
    )
    view = project(dataset, selection)
    assert metric(view, "consumption.success_count").value == 1
    assert metric(view, "consumption.failed_count").value == 1
    assert metric(view, "consumption.attempt_amount", "PHP").value == Decimal("13.00")
    assert metric(view, "consumption.success_amount", "PHP").value == Decimal("10.00")
    assert view.snapshot_id == dataset.snapshot_id
    assert view.dataset_sha256 == dataset.dataset_sha256
    assert view.query_sha256 == query_sha256(DashboardQuery(dataset.snapshot_id, selection))
    assert all(
        not row.group_by and row.dimensions is None
        for chapter in view.chapters
        for module in chapter.modules
        for row in module.rows
    )


def test_multiple_buckets_merge_before_unified_metrics():
    view = project(make_dataset(buckets=True))
    assert metric(view, "consumption.terminal_count").value == 7
    assert metric(view, "consumption.success_amount", "PHP").value == Decimal("49.00")
    assert chart(view, "chartAmtBucket").state is CapabilityState.AVAILABLE
    assert set(chart(view, "chartAmtBucket").categories) == {"PHP [0.00,10.00)", "PHP [10.00,+inf)"}


def test_weighted_rates_and_percent_points():
    view = project(make_dataset())
    rate = metric(view, "consumption.terminal_success_rate")
    assert rate.numerator == 5 and rate.denominator == 7
    assert chart(view, "chartGrpRate").series[0].points == ("50.00", "100.00")


def test_zero_match_with_full_coverage():
    dataset = make_dataset()
    # Both values exist in scope, but no 01-channel Debit card rows exist.
    view = project(
        dataset,
        DashboardSelection(
            dataset.scope,
            payment_channel_ids=("01",),
            card_types=("Debit card",),
            currencies=("PHP",),
        ),
    )
    assert view.coverage.current_complete
    assert metric(view, "consumption.terminal_count").value == 0
    assert metric(view, "consumption.success_amount", "PHP").value == Decimal("0.00")
    assert metric(view, "consumption.terminal_success_rate").value is None
    assert metric(view, "consumption.terminal_success_rate").reason_codes == ("ZERO_DENOMINATOR",)


def test_missing_comparison_not_zero():
    view = project(make_dataset())
    assert not view.coverage.comparison_complete
    for name in ("chartHistAmt", "chartHistRate"):
        model = chart(view, name)
        assert model.state is CapabilityState.UNAVAILABLE
        assert not model.series and not model.categories
    assert (
        next(
            m for ch in view.chapters for m in ch.modules if m.module_id == "period-comparison"
        ).capability.state
        is CapabilityState.UNAVAILABLE
    )


def test_comparison_uses_same_selection_and_empty_period_is_observed():
    comparison = DateWindow(date(2026, 10, 15), date(2026, 10, 16))
    dataset = make_dataset(days=(15, 16, 17, 18), comparison=comparison)
    view = project(
        dataset,
        DashboardSelection(
            dataset.scope,
            currencies=("PHP",),
            merchant_keys=(LocalMerchantKey(AUB, "0003/branch"),),
        ),
    )
    assert view.coverage.comparison_complete
    assert chart(view, "chartHistAmt").series[0].points == ("0.00", "10.00")
    assert chart(view, "chartHistRate").state is CapabilityState.DEGRADED
    assert chart(view, "chartHistRate").series[0].points == (None, "50.00")


def test_topn_after_filter():
    dataset = make_dataset(extra=14)
    full = project(dataset)
    assert "100570000001 / 0003/branch" not in chart(full, "chartMerch").categories
    selected = project(dataset, DashboardSelection(dataset.scope, payment_channel_ids=("01",)))
    assert "100570000001 / 0003/branch" in chart(selected, "chartMerch").categories


@pytest.mark.parametrize(
    "field,value",
    [
        ("payment_channel_ids", ("missing",)),
        ("currencies", ("USD",)),
        ("merchant_keys", (LocalMerchantKey(AUB, "other-missing"),)),
    ],
)
def test_unknown_selected_value_rejected(field, value):
    dataset = make_dataset()
    with pytest.raises(SnapshotContractError):
        project(dataset, DashboardSelection(dataset.scope, **{field: value}))


def test_query_outside_snapshot_rejects():
    dataset = make_dataset()
    unknown_scope = replace(
        dataset.scope, window=DateWindow(date(2026, 10, 16), date(2026, 10, 17))
    )
    with pytest.raises(SnapshotContractError):
        project(dataset, DashboardSelection(unknown_scope))
    module = importlib.import_module("cardbi.local_validation.dashboard.presentation")
    with pytest.raises(SnapshotContractError):
        module.project_dashboard(
            dataset, DashboardQuery("b" * 64, DashboardSelection(dataset.scope))
        )


def test_options_own_condition_ignored_others_retained_selected_label_retained():
    dataset = make_dataset()
    selection = DashboardSelection(
        dataset.scope, card_types=("信用 卡",), payment_channel_ids=("01",)
    )
    query = DashboardQuery(dataset.snapshot_id, selection)
    page = options(dataset, query, "card_types", limit=1)
    assert [(o.value, o.label) for o in page.options] == [("信用 卡", "信用 卡")]
    selection = replace(selection, card_types=("Debit card",))
    page = options(dataset, replace(query, selection=selection), "card_types", limit=1)
    assert [o.value for o in page.options] == ["信用 卡"]
    assert [o.value for o in page.selected] == ["Debit card"]


def test_options_binary_pagination_and_merchant_composites():
    dataset = make_dataset()
    query = DashboardQuery(dataset.snapshot_id, DashboardSelection(dataset.scope))
    first = options(dataset, query, "merchant_keys", limit=1)
    assert isinstance(first.options[0].value, LocalMerchantKey)
    assert first.next_after is not None
    second = options(dataset, query, "merchant_keys", first.next_after, 1)
    assert first.options[0].value != second.options[0].value
    assert first.snapshot_id == dataset.snapshot_id and first.query_sha256 == query_sha256(query)


@pytest.mark.parametrize(
    "dimension,limit,after",
    [
        ("bin6", 10, None),
        ("card_types", 101, None),
        ("card_types", 0, None),
        ("card_types", True, None),
        ("card_types", 1, 10),
        ("merchant_keys", 1, "flattened-mid"),
    ],
)
def test_options_reject_unknown_dimension_or_unbounded_or_wrong_cursor(dimension, limit, after):
    dataset = make_dataset()
    query = DashboardQuery(dataset.snapshot_id, DashboardSelection(dataset.scope))
    with pytest.raises(SnapshotContractError):
        options(dataset, query, dimension, after, limit)


def test_hostile_decimal_context():
    dataset = make_dataset(buckets=True)
    with localcontext(Context(prec=2, traps=[Inexact])):
        view = project(dataset)
    assert metric(view, "consumption.success_amount", "PHP").value == Decimal("49.00")
    assert chart(view, "chartGrpRate").series[0].points == ("50.00", "100.00")


def test_pure_projection_has_no_file_or_process_or_source_calls(monkeypatch):
    dataset = make_dataset()
    module = importlib.import_module("cardbi.local_validation.dashboard.presentation")
    core = importlib.import_module("cardbi.local_validation.dashboard.query_core")
    import builtins
    import io
    import subprocess
    from pathlib import Path
    from cardbi.local_validation.ports import LocalSourceRunner

    def forbidden(*args, **kwargs):
        pytest.fail("pure projection attempted I/O")

    with monkeypatch.context() as guard:
        for owner, attr in (
            (builtins, "open"),
            (io, "open"),
            (Path, "read_bytes"),
            (subprocess, "Popen"),
            (subprocess, "run"),
            (LocalSourceRunner, "run"),
        ):
            guard.setattr(owner, attr, forbidden)
        query = DashboardQuery(dataset.snapshot_id, DashboardSelection(dataset.scope))
        view = module.project_dashboard(dataset, query)
        page = core.query_options(dataset, query, "currencies", None, 50)
    assert metric(view, "consumption.terminal_count").value == 7
    assert [o.value for o in page.options] == ["PHP"]


def test_rank_uses_all_terminal_counts_not_successes_only():
    from cardbi.ingestion.card_order2.models import TransactionStatus

    dataset = make_dataset(
        extra=14,
        record_changes={
            0: {"status": TransactionStatus.FAILED},
            4: {"status": TransactionStatus.FAILED},
        },
    )
    view = project(dataset)
    assert len(chart(view, "chartMerch").categories) == 10
    # A separate failure-only MID outranks a singleton despite having no successes.
    dataset = make_dataset(
        record_changes={
            0: {"status": TransactionStatus.FAILED},
            4: {"status": TransactionStatus.FAILED},
            7: {"status": TransactionStatus.FAILED},
        }
    )
    view = project(dataset)
    assert chart(view, "chartMerch").categories[:2] == (
        "100570000001 / 0003/branch",
        "101590000109 / 0003/branch",
    )


def test_source_opaque_hostile_and_maximum_merchant_labels_preserved():
    hostile = "<script>not executable</script> 店铺"
    long_mid = "0" * 255
    dataset = make_dataset(
        record_changes={0: {"merchant_id": long_mid}, 4: {"merchant_id": hostile}}
    )
    view = project(dataset)
    assert any(hostile in category for category in chart(view, "chartMerch").categories)
    query = DashboardQuery(
        dataset.snapshot_id,
        DashboardSelection(dataset.scope, merchant_keys=(LocalMerchantKey(AUB, long_mid),)),
    )
    page = options(dataset, query, "merchant_keys", limit=1)
    assert page.selected[0].value == LocalMerchantKey(AUB, long_mid)
    assert len(page.selected[0].label) <= 255
    assert metric(project(dataset, query.selection), "consumption.terminal_count").value == 1


def test_empty_complete_dataset_has_no_fake_currency_or_card_distinct():
    view = project(make_dataset(empty=True))
    assert view.coverage.current_complete
    assert metric(view, "consumption.terminal_count").value == 0
    assert metric(view, "consumption.terminal_success_rate").value is None
    assert metric(view, "consumption.success_amount").state is CapabilityState.UNAVAILABLE
    module = next(
        m for ch in view.chapters for m in ch.modules if m.module_id == "masked-group-observation"
    )
    assert module.capability.state is CapabilityState.UNAVAILABLE and not module.rows


def test_incomplete_comparison_evidence_is_not_observed_zero():
    comparison = DateWindow(date(2026, 10, 15), date(2026, 10, 16))
    dataset = make_dataset(days=(15, 16, 17, 18), comparison=comparison, early_comparison=True)
    view = project(dataset)
    assert view.coverage.current_complete and not view.coverage.comparison_complete
    assert chart(view, "chartHistAmt").state is CapabilityState.UNAVAILABLE
    assert not chart(view, "chartHistAmt").series


def test_view_eight_chapters_fifteen_ids_and_evidence_roundtrip():
    from cardbi.reporting.view_models import CHAPTER_LAYOUT
    from cardbi.local_validation.dashboard.serialization import from_json, to_json

    view = project(make_dataset())
    assert [
        (ch.chapter_id, ch.title, tuple(m.module_id for m in ch.modules)) for ch in view.chapters
    ] == list(CHAPTER_LAYOUT)
    assert tuple(c.chart_id for c in view.charts) == (
        "chartDay",
        "chartHistAmt",
        "chartHistRate",
        "chartGrpAmt",
        "chartGrpPie",
        "chartGrpRate",
        "chartMerch",
        "chartCountry",
        "chartIssuer",
        "chartIssuerAvg",
        "chartIssuerHour",
        "chartFailPie",
        "chartFailBar",
        "chartHour",
        "chartAmtBucket",
    )
    assert from_json(to_json(view), type(view)) == view
    for conclusion in view.conclusions:
        assert conclusion.window == view.scope.window
        assert {r.metric_id for r in conclusion.metric_references} <= {
            m.metric_id
            for ch in view.chapters
            for module in ch.modules
            for row in module.rows
            if row.window == conclusion.window
            for m in row.metrics
            if m.value is not None
        }


def test_entry_revalidation_rejects_mutated_cell_and_query():
    dataset = make_dataset()
    object.__setattr__(dataset.cells[0], "failed_count", 999)
    with pytest.raises(SnapshotContractError):
        project(dataset)
    dataset = make_dataset()
    selection = DashboardSelection(dataset.scope)
    object.__setattr__(selection, "currencies", ["PHP"])
    with pytest.raises(SnapshotContractError):
        project(dataset, selection)


def test_failure_pie_uses_full_distribution_bar_only_topn():
    dataset = make_dataset(extra=14, extra_failures=True)
    view = project(dataset)
    pie = chart(view, "chartFailPie")
    bar = chart(view, "chartFailBar")
    assert len(bar.categories) == 10
    assert len(pie.categories) > 10
    assert sum(int(p) for p in pie.series[0].points) == 44
    assert pie.state is CapabilityState.DEGRADED


def test_paged_options_retains_selection_outside_current_page():
    dataset = make_dataset(extra=14)
    selected_key = LocalMerchantKey(SWIFTPASS, "0003/branch")
    query = DashboardQuery(
        dataset.snapshot_id, DashboardSelection(dataset.scope, merchant_keys=(selected_key,))
    )
    page = options(dataset, query, "merchant_keys", limit=1)
    assert page.options[0].value != selected_key
    assert page.selected[0].value == selected_key
    assert page.next_after == page.options[0].value


@pytest.mark.parametrize("after", ["", "x" * 129, "x\n"])
def test_raw_option_bound_remains_bounded_source_string(after):
    dataset = make_dataset()
    query = DashboardQuery(dataset.snapshot_id, DashboardSelection(dataset.scope))
    with pytest.raises(SnapshotContractError):
        options(dataset, query, "card_types", after, 1)


def test_amount_bucket_module_rows_are_frozen_bucket_populations():
    view = project(make_dataset(buckets=True))
    module = next(
        m for ch in view.chapters for m in ch.modules if m.module_id == "currency-amount-buckets"
    )
    assert len(module.rows) == 2
    assert [
        next(m.value for m in row.metrics if m.metric_id == "consumption.success_count")
        for row in module.rows
    ] == [3, 2]
    assert [
        next(m.value for m in row.metrics if m.metric_id == "consumption.success_amount")
        for row in module.rows
    ] == [Decimal("19.00"), Decimal("30.00")]


def table(view, module_id):
    return next(t for t in view.tables if t.module_id == module_id)


def test_grouped_module_emits_nonempty_structured_table():
    view = project(make_dataset())
    assert view.tables, "grouped module evidence requires labelled table projection"
    merchant = table(view, "merchant")
    assert merchant.label_fields == ("institution_id", "merchant_id")
    assert (AUB, "0003/branch") in {row.labels for row in merchant.rows}
    assert (SWIFTPASS, "0003/branch") in {row.labels for row in merchant.rows}


def test_table_raw_keys_never_parse_chart_separators_or_truncation():
    long_mid = "0" * 255
    dataset = make_dataset(
        record_changes={
            0: {"merchant_id": long_mid, "card_type": "A / B", "payment_type_id": "C"},
            1: {"card_type": "A", "payment_type_id": "B / C"},
            4: {
                "merchant_id": "0003/branch",
                "card_type": "Unicode 卡",
                "payment_type_id": "在线 支付",
            },
        }
    )
    view = project(dataset)
    assert (AUB, long_mid) in {r.labels for r in table(view, "merchant").rows}
    payment = table(view, "card-payment")
    assert payment.label_fields == ("card_type", "payment_type_id")
    labels = {r.labels for r in payment.rows}
    assert ("A / B", "C") in labels and ("A", "B / C") in labels
    assert ("Unicode 卡", "在线 支付") in labels
    assert len([r for r in payment.rows if r.labels in {("A / B", "C"), ("A", "B / C")}]) == 2


def test_table_metrics_exactly_match_module_evidence_and_roundtrip():
    from cardbi.local_validation.dashboard.serialization import from_json, to_json

    view = project(make_dataset(buckets=True))
    assert view.tables
    modules = {m.module_id: m for ch in view.chapters for m in ch.modules}
    for model in view.tables:
        assert len(model.rows) == len(modules[model.module_id].rows)
        for row, evidence in zip(model.rows, modules[model.module_id].rows, strict=True):
            assert row.window == evidence.window and row.metrics == evidence.metrics
            assert row.metrics is evidence.metrics  # reuse the calculated immutable metric tuple
    assert from_json(to_json(view), type(view)) == view


def test_bucket_table_structured_currency_boundary_and_metrics():
    view = project(make_dataset(buckets=True))
    model = table(view, "currency-amount-buckets")
    assert model.label_fields == ("currency", "bucket_label")
    assert [r.labels for r in model.rows] == [("PHP", "[0.00,10.00)"), ("PHP", "[10.00,+inf)")]
    assert [
        next(m.value for m in r.metrics if m.metric_id == "consumption.success_count")
        for r in model.rows
    ] == [3, 2]
    assert [
        next(m.value for m in r.metrics if m.metric_id == "consumption.success_amount")
        for r in model.rows
    ] == [Decimal("19.00"), Decimal("30.00")]


def test_table_periods_and_dates_reference_exact_windows():
    comparison = DateWindow(date(2026, 10, 15), date(2026, 10, 16))
    view = project(make_dataset(days=(15, 16, 17, 18), comparison=comparison))
    model = table(view, "period-comparison")
    assert model.label_fields == ("period",)
    assert [(r.labels, r.window) for r in model.rows] == [
        (("对比期",), comparison),
        (("当前期",), WINDOW),
    ]
    daily = table(view, "daily")
    assert daily.label_fields == ("business_date",)
    assert [(r.labels, r.window) for r in daily.rows] == [
        (("2026-10-17",), DateWindow(date(2026, 10, 17), date(2026, 10, 17))),
        (("2026-10-18",), DateWindow(date(2026, 10, 18), date(2026, 10, 18))),
    ]
    assert table(view, "source-hour").label_fields == ("source_hour",)
    assert table(view, "3ds-tags").label_fields == ("three_ds_tag",)
    assert {r.labels for r in table(view, "3ds-tags").rows} == {("on 3DS",), ("non 3DS",)}


def test_zero_match_tables_do_not_invent_group_identity():
    dataset = make_dataset()
    view = project(
        dataset,
        DashboardSelection(
            dataset.scope,
            payment_channel_ids=("01",),
            card_types=("Debit card",),
            currencies=("PHP",),
        ),
    )
    assert view.coverage.current_complete
    assert table(view, "merchant").rows == ()
    assert table(view, "card-payment").rows == ()
    overview = table(view, "overview")
    assert overview.rows[0].labels == ("当前期",)
    assert (
        next(
            m.value for m in overview.rows[0].metrics if m.metric_id == "consumption.terminal_count"
        )
        == 0
    )
    assert not {"issuer", "wallet", "masked-group-observation", "fraud-trace"} & {
        t.module_id for t in view.tables
    }


def test_public_tables_and_module_rows_bounded_before_construction(monkeypatch):
    def vary(record, i):
        return replace(
            record,
            card_type=f"brand-{i // 3:03}",
            payment_type_id=f"pay-{i // 3:03}",
            three_ds_fee_tag=f"tag-{i // 3:03}",
            bin6=f"{i // 3:06}",
        )

    dataset = make_dataset(extra=110, extra_failures=True, extra_transform=vary)
    import cardbi.contracts.report_models as models

    constructed = []
    original = models.DimensionRow.__post_init__

    def count_rows(self):
        constructed.append(self)
        original(self)

    with monkeypatch.context() as guard:
        guard.setattr(models.DimensionRow, "__post_init__", count_rows)
        view = project(dataset)
    modules = {m.module_id: m for ch in view.chapters for m in ch.modules}
    for name in ("merchant", "bin6", "raw-failure-code"):
        assert len(table(view, name).rows) == 10
        assert len(modules[name].rows) == 10
        assert "top-10" in table(view, name).table_id
    for name in ("card-brand", "card-payment", "3ds-tags"):
        assert len(table(view, name).rows) == 100
        assert len(modules[name].rows) == 100
        assert "top-100" in table(view, name).table_id
        assert "LIMIT_EXCEEDED" in modules[name].capability.reason_codes
    assert all(len(t.rows) <= 100 for t in view.tables)
    # Constructor guards are also invoked during enclosing-view validation, so
    # compare unique row objects rather than counting repeated validation calls.
    assert len({id(row) for row in constructed}) <= 350
    assert len(chart(view, "chartFailPie").categories) > 100
    assert sum(int(p) for p in chart(view, "chartFailPie").series[0].points) == 332


def test_table_topn_after_full_filter():
    dataset = make_dataset(extra=110)
    assert (AUB, "0003/branch") not in {r.labels for r in table(project(dataset), "merchant").rows}
    filtered = project(dataset, DashboardSelection(dataset.scope, payment_channel_ids=("01",)))
    assert (AUB, "0003/branch") in {r.labels for r in table(filtered, "merchant").rows}
    assert (
        next(
            m.value
            for r in table(filtered, "merchant").rows
            if r.labels == (AUB, "0003/branch")
            for m in r.metrics
            if m.metric_id == "consumption.terminal_count"
        )
        == 1
    )


def test_oversized_frozen_bucket_definitions_fail_honestly_unavailable():
    dataset = make_dataset(buckets=True, bucket_edges=tuple(Decimal(i) for i in range(101)))
    view = project(dataset)
    module = next(
        m for ch in view.chapters for m in ch.modules if m.module_id == "currency-amount-buckets"
    )
    assert module.capability.state is CapabilityState.UNAVAILABLE and not module.rows
    assert module.capability.reason_codes == ("LIMIT_EXCEEDED",)
    assert all(t.module_id != module.module_id for t in view.tables)
    model = chart(view, "chartAmtBucket")
    assert model.state is CapabilityState.UNAVAILABLE and not model.series and not model.categories
    assert model.reasons == ("LIMIT_EXCEEDED",)


def test_wide_currency_tables_do_not_exceed_shared_metric_width():
    def currencies(record, i):
        index = i // 3
        return replace(record, currency="X" + chr(65 + index // 26) + chr(65 + index % 26))

    view = project(make_dataset(extra=31, extra_transform=currencies))
    assert len({m.currency for m in view.kpis if m.currency is not None}) == 32
    assert all(len(row.metrics) <= 64 for t in view.tables for row in t.rows)
    overview = table(view, "overview")
    assert (
        next(
            m.value for m in overview.rows[0].metrics if m.metric_id == "consumption.terminal_count"
        )
        == 100
    )
    module = next(m for ch in view.chapters for m in ch.modules if m.module_id == "overview")
    assert module.capability.state is CapabilityState.DEGRADED
    assert "LIMIT_EXCEEDED" in module.capability.reason_codes
    # No arbitrary subset of currencies is retained as if it were complete.
    assert not any(m.currency for m in overview.rows[0].metrics)


def test_frozen_bucket_render_limit_100_allowed_without_silent_bin_drop():
    view = project(make_dataset(buckets=True, bucket_edges=tuple(Decimal(i) for i in range(100))))
    model = chart(view, "chartAmtBucket")
    assert model.state is CapabilityState.AVAILABLE
    assert len(model.categories) == 100
    assert sum(int(p) for p in model.series[0].points) == 5
    assert len(table(view, "currency-amount-buckets").rows) <= 100
