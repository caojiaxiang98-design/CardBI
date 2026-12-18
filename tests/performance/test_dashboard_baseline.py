"""Task8 pure synthetic baseline; full measurement is an explicit module invocation."""

from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from math import ceil, isfinite
import os
import struct
import sys
from time import perf_counter

import pytest

from cardbi.contracts.batch import BatchIdentity
from cardbi.contracts.report_facts import FixedInputBundle, FixedInputRow, InputEvidence
from cardbi.contracts.report_input import (
    BuildMode,
    DateWindow,
    InputSelection,
    ReportInputManifest,
    SourceTimeState,
    canonical_manifest,
)
from cardbi.contracts.report_metrics import BucketDefinition
from cardbi.ingestion.card_order2.models import TransactionStatus
from cardbi.local_validation.contracts import LOCAL_REPORT_INPUT_VERSION, LocalMerchantKey
from cardbi.local_validation.dashboard.contracts import (
    DashboardQuery,
    DashboardScope,
    DashboardSelection,
    DashboardView,
)
from cardbi.local_validation.dashboard.dataset import build_dataset
from cardbi.local_validation.dashboard.dataset_contracts import DashboardDataset
from cardbi.local_validation.dashboard.presentation import project_dashboard
from cardbi.local_validation.dashboard.query_core import query_options
from cardbi.local_validation.dashboard.query_contracts import DashboardOptionPage
from cardbi.metrics.buckets import bucket_dependency
from cardbi.metrics.definitions import metric_dependencies
from tests.helpers.local_validation import AUB, SWIFTPASS
from tests.helpers.report_snapshots import persisted_record

INSTITUTIONS = (AUB, SWIFTPASS)
CURRENCIES = ("USD", "HKD", "PHP")
START = date(2026, 10, 1)
COMMITTED = datetime(2026, 11, 2, tzinfo=UTC)


def _encoded(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class OracleRow:
    day: date
    institution: str
    channel: str
    owning: str
    merchant: str
    currency: str
    card: str
    payment: str
    three_ds: str
    cents: int
    success: bool


@dataclass(frozen=True, slots=True)
class BaselineFixture:
    bundle: FixedInputBundle
    dataset: DashboardDataset
    oracle: tuple[OracleRow, ...]
    fixture_seconds: float
    build_seconds: float
    merchant_count: int


@dataclass(frozen=True, slots=True)
class QueryCase:
    name: str
    query: DashboardQuery
    option_limit: int = 50


@dataclass(frozen=True, slots=True)
class TimingSample:
    name: str
    seconds: float


@dataclass(frozen=True, slots=True)
class BenchmarkReport:
    seed: int
    machine: dict[str, object]
    population: dict[str, object]
    fixture_seconds: float
    build_seconds: float
    cold_seconds: float
    warmups: tuple[TimingSample, ...]
    measured: tuple[TimingSample, ...]
    summary: dict[str, object]
    reconciliation: tuple[dict[str, object], ...]
    native_sql_plans: str = "UNRUN"
    browser_initial_content: str = "UNRUN"


def make_baseline_fixture(
    seed: int = 20261026,
    *,
    transaction_count: int = 200_000,
    merchant_count: int = 5_000,
    payment_count: int = 16,
    owning_count: int = 64,
) -> BaselineFixture:
    """Build real immutable synthetic receipts/members, never forge aggregate cells.

    Four distinct transaction identities share a joint dimension group. Dimensions
    vary across group cycles, so this is not an independent-marginal/empty benchmark.
    The small normal tests use the same 62 date/institution units and code path.
    """
    if (
        type(seed) is not int
        or transaction_count < 248
        or transaction_count % 4
        or merchant_count < 2
        or merchant_count % 2
        or merchant_count > transaction_count // 4
        or not 1 <= payment_count <= 16
        or not 1 <= owning_count <= 64
    ):
        raise ValueError("Invalid synthetic baseline shape")
    started = perf_counter()
    template = persisted_record()
    records = defaultdict(list)
    oracle = []
    raw_digests = {
        (START + timedelta(days=d), inst): _digest(f"synthetic-only:{seed}:{d}:{inst}")
        for d in range(31)
        for inst in INSTITUTIONS
    }
    for index in range(transaction_count):
        group = index // 4
        merchant_index = group % merchant_count
        cycle = group // merchant_count
        institution = INSTITUTIONS[merchant_index % 2]
        day = START + timedelta(days=group % 31)
        hour = 8 + cycle % 8  # UTC; source business day remains the same in Shanghai.
        channel_index = (group + cycle) % payment_count
        channel = f"{channel_index:02}"
        owning = f"own-{(group // payment_count + cycle) % owning_count:02}"
        merchant = f"000MID-{merchant_index // 2:04}"
        currency = CURRENCIES[(group + cycle) % 3]
        success = group % 5 != 0
        cents = 100 + (group * 37 + seed % 997) % 100_000 + index % 4 * 25
        amount_text = f"{cents // 100}.{cents % 100:02}"
        card = "Visa" if channel_index % 2 == 0 else "Mastercard"
        payment = ("card", "online", "manual")[cycle % 3]
        three_ds = "on 3DS" if group % 2 else "non 3DS"
        key = _digest(f"synthetic-transaction:{seed}:{index}")
        content = sha256(
            _encoded(
                [
                    institution,
                    day.isoformat(),
                    hour,
                    channel,
                    owning,
                    merchant,
                    currency,
                    amount_text,
                    success,
                    card,
                    payment,
                    three_ds,
                    index,
                ]
            )
        ).hexdigest()
        framed = sha256()
        for part in ("cardbi.card-order2.row-version.v1", key, content):
            encoded = part.encode()
            framed.update(len(encoded).to_bytes(8, "big"))
            framed.update(encoded)
        record = replace(
            template,
            row_number=index + 1,
            candidate_key_digest=key,
            canonical_digest=content,
            row_version_id=framed.hexdigest(),
            source_resource_id="card_order2.v1",
            institution_id=institution,
            first_observed_run_id=f"synthetic-perf-{seed}-{day.day}-{institution}",
            raw_sha256=raw_digests[(day, institution)],
            transaction_time_source_text=f"{day.year}/{day.month:02}/{day.day:02} {hour + 8:02}:00",
            transaction_time_utc=datetime(day.year, day.month, day.day, hour, tzinfo=UTC),
            merchant_id=merchant,
            currency=currency,
            amount=Decimal(amount_text),
            amount_text=amount_text,
            status=TransactionStatus.SUCCESS if success else TransactionStatus.FAILED,
            transaction_type="消费",
            card_type=card,
            payment_channel_id=channel,
            owning_channel_id=owning,
            payment_type_id=payment,
            three_ds_fee_tag=three_ds,
            payment_response_code="00" if success else f"F{group % 6}",
        )
        records[(day, institution)].append(record)
        oracle.append(
            OracleRow(
                day,
                institution,
                channel,
                owning,
                merchant,
                currency,
                card,
                payment,
                three_ds,
                cents,
                success,
            )
        )
    selections, evidence, rows = [], [], []
    for batch, (unit, members) in enumerate(sorted(records.items()), start=1):
        day, institution = unit
        selection = InputSelection(
            BatchIdentity("card_order2.v1", institution, day),
            _digest(f"synthetic-input:{seed}:{transaction_count}:{day}:{institution}"),
            f"synthetic-perf-{seed}-{day.day}-{institution}",
            raw_digests[unit],
            sha256(_encoded(sorted(r.canonical_digest for r in members))).hexdigest(),
        )
        member_sha = sha256(
            _encoded(
                {
                    "domain": "cardbi.report-members.v1",
                    "input_version_id": selection.input_version_id,
                    "row_version_ids": sorted(r.row_version_id for r in members),
                }
            )
        ).hexdigest()
        selections.append(selection)
        evidence.append(
            InputEvidence(
                selection,
                COMMITTED,
                len(members),
                len(members),
                len(members),
                0,
                0,
                0,
                member_sha,
                True,
            )
        )
        rows.extend(FixedInputRow(r, selection, batch, COMMITTED, COMMITTED) for r in members)
    if len(evidence) != 62:
        raise AssertionError("Fixture must genuinely cover all 31 days and both institutions")
    definitions = tuple(
        BucketDefinition(
            c,
            "synthetic-perf-v1",
            tuple(Decimal(n) for n in (0, 10, 100, 1000)),
            _digest("synthetic-bucket-approval:" + c),
        )
        for c in CURRENCIES
    )
    manifest = ReportInputManifest(
        LOCAL_REPORT_INPUT_VERSION,
        BuildMode.LOCAL_NONFORMAL,
        tuple(selections),
        metric_dependencies() + tuple(bucket_dependency(d) for d in definitions),
        COMMITTED,
        SourceTimeState.TIMEZONE_UNCONFIRMED,
        None,
        None,
        "0" * 64,
    )
    manifest = replace(manifest, manifest_sha256=sha256(canonical_manifest(manifest)).hexdigest())
    bundle = FixedInputBundle(manifest, tuple(evidence), tuple(rows))
    fixture_seconds = perf_counter() - started
    build_started = perf_counter()
    dataset = build_dataset(
        bundle,
        DashboardScope(DateWindow(START, date(2026, 10, 31)), None, INSTITUTIONS),
        _digest(f"synthetic-perf-snapshot:{seed}:{transaction_count}"),
        bucket_definitions=definitions,
    )
    build_seconds = perf_counter() - build_started
    assert len(dataset.members) == transaction_count and dataset.cell_count <= 100_000
    return BaselineFixture(
        bundle, dataset, tuple(oracle), fixture_seconds, build_seconds, merchant_count
    )


def make_cases(fixture: BaselineFixture) -> tuple[QueryCase, ...]:
    dataset = fixture.dataset
    base = DashboardSelection(dataset.scope)
    first = fixture.oracle[0]
    comparison_scope = DashboardScope(
        DateWindow(date(2026, 10, 17), date(2026, 10, 31)),
        DateWindow(START, date(2026, 10, 15)),
        INSTITUTIONS,
    )
    selections = (
        ("all", base),
        ("single_currency", replace(base, currencies=("PHP",))),
        (
            "channel_merchant",
            replace(
                base,
                payment_channel_ids=(first.channel,),
                merchant_keys=(LocalMerchantKey(first.institution, first.merchant),),
            ),
        ),
        ("zero_match", replace(base, payment_channel_ids=("01",), card_types=("Visa",))),
        ("comparison", replace(base, scope=comparison_scope, currencies=("USD",))),
        ("options_pages", replace(base, currencies=("USD",))),
    )
    return tuple(
        QueryCase(
            name,
            DashboardQuery(dataset.snapshot_id, selection),
            min(50, max(1, fixture.merchant_count // 4)),
        )
        for name, selection in selections
    )


def _selected(row: OracleRow, query: DashboardQuery, window: DateWindow) -> bool:
    """Independent source-row oracle: no production matching/grouping/metric helper."""
    s = query.selection
    return (
        window.start <= row.day <= window.end
        and row.institution in s.scope.institution_ids
        and (not s.payment_channel_ids or row.channel in s.payment_channel_ids)
        and (not s.owning_channel_ids or row.owning in s.owning_channel_ids)
        and (
            not s.merchant_keys
            or LocalMerchantKey(row.institution, row.merchant) in s.merchant_keys
        )
        and (not s.currencies or row.currency in s.currencies)
        and (not s.card_types or row.card in s.card_types)
        and (not s.payment_type_ids or row.payment in s.payment_type_ids)
        and (not s.three_ds_tags or row.three_ds in s.three_ds_tags)
    )


def _totals(oracle: tuple[OracleRow, ...], query: DashboardQuery, window: DateWindow) -> dict:
    chosen = [r for r in oracle if _selected(r, query, window)]
    return {
        "count": len(chosen),
        "success": sum(r.success for r in chosen),
        "currency_scope": query.selection.currencies or CURRENCIES,
        "currencies": {
            c: (
                sum(r.cents for r in chosen if r.currency == c),
                sum(r.cents for r in chosen if r.currency == c and r.success),
            )
            for c in CURRENCIES
        },
    }


def _decimal_cents(cents: int) -> Decimal:
    return Decimal(f"{cents // 100}.{cents % 100:02}")


def _assert_metrics(metrics: tuple, expected: dict) -> None:
    by_key = {(m.metric_id, m.currency): m for m in metrics}
    for identity in ("consumption.attempt_amount", "consumption.success_amount"):
        assert {m.currency for m in metrics if m.metric_id == identity} == set(
            expected["currency_scope"]
        )
    for identity, number in (
        ("terminal_count", expected["count"]),
        ("success_count", expected["success"]),
        ("failed_count", expected["count"] - expected["success"]),
    ):
        assert by_key[("consumption." + identity, None)].value == number
    for identity, numerator in (
        ("terminal_success_rate", expected["success"]),
        ("failed_rate", expected["count"] - expected["success"]),
    ):
        rate = by_key[("consumption." + identity, None)]
        assert rate.numerator == numerator and rate.denominator == expected["count"]
        if expected["count"] == 0:
            assert rate.value is None and rate.reason_codes == ("ZERO_DENOMINATOR",)
    for c, (attempt, success) in expected["currencies"].items():
        for identity, cents in (("attempt_amount", attempt), ("success_amount", success)):
            if ("consumption." + identity, c) in by_key:
                assert by_key[("consumption." + identity, c)].value == _decimal_cents(cents)


def assert_view_reconciles(
    view: DashboardView, oracle: tuple[OracleRow, ...], query: DashboardQuery
) -> None:
    assert view.snapshot_id == query.snapshot_id and view.coverage.current_complete
    expected = _totals(oracle, query, query.selection.scope.window)
    _assert_metrics(view.kpis, expected)
    if query.selection.scope.comparison_window:
        assert view.coverage.comparison_complete
        module = next(
            m for ch in view.chapters for m in ch.modules if m.module_id == "period-comparison"
        )
        assert len(module.rows) == 2
        for row in module.rows:
            _assert_metrics(row.metrics, _totals(oracle, query, row.window))


def project_case(fixture: BaselineFixture, case: QueryCase) -> DashboardView:
    return project_dashboard(fixture.dataset, case.query)


def _perform(fixture: BaselineFixture, case: QueryCase):
    if case.name != "options_pages":
        return project_case(fixture, case)
    first = query_options(fixture.dataset, case.query, "merchant_keys", limit=case.option_limit)
    assert first.next_after is not None
    second = query_options(
        fixture.dataset, case.query, "merchant_keys", first.next_after, case.option_limit
    )
    return first, second


def _check_result(fixture: BaselineFixture, case: QueryCase, result) -> None:
    if case.name != "options_pages":
        assert_view_reconciles(result, fixture.oracle, case.query)
        return
    windows = (case.query.selection.scope.window, case.query.selection.scope.comparison_window)
    keys = sorted(
        {
            (r.institution, r.merchant)
            for r in fixture.oracle
            if any(w and _selected(r, case.query, w) for w in windows)
        }
    )
    for index, page in enumerate(result):
        assert isinstance(page, DashboardOptionPage)
        got = [(o.value.institution_id, o.value.merchant_id) for o in page.options]
        assert got == keys[index * case.option_limit : (index + 1) * case.option_limit]
        assert page.snapshot_id == fixture.dataset.snapshot_id
        assert page.dataset_sha256 == fixture.dataset.dataset_sha256


def execute_checked(fixture: BaselineFixture, case: QueryCase) -> None:
    _check_result(fixture, case, _perform(fixture, case))


def summarize_measurements(seconds: tuple[float, ...], *, cold_seconds: float) -> dict[str, object]:
    if len(seconds) < 30 or any(not isfinite(s) or s < 0 for s in (*seconds, cold_seconds)):
        raise ValueError("Need at least 30 finite effective samples; warmups are separate")
    p95 = sorted(seconds)[ceil(0.95 * len(seconds)) - 1]
    return {
        "effective_queries": len(seconds),
        "p95_seconds": p95,
        "query_budget_seconds": 3.0,
        "cold_budget_seconds": 5.0,
        "query_budget_pass": p95 <= 3.0,
        "cold_pure_budget_pass": cold_seconds <= 5.0,
        "initial_content_scope": "pure first projection only; NOT browser/HTTP/SQL initial content",
    }


def run_dashboard_baseline(seed: int = 20261026) -> BenchmarkReport:
    """Explicit full run only; no skipping slow samples, mutation or timing threshold relaxation."""
    print("Building synthetic 200000-row/62-unit fixture and genuine dataset...", flush=True)
    fixture = make_baseline_fixture(seed)
    cases = make_cases(fixture)
    print(
        f"Built {fixture.dataset.cell_count} cells; build={fixture.build_seconds:.3f}s", flush=True
    )
    start = perf_counter()
    cold = _perform(fixture, cases[0])
    cold_seconds = perf_counter() - start
    _check_result(fixture, cases[0], cold)
    print(f"Cold pure projection={cold_seconds:.3f}s; reconciliation passed", flush=True)
    warmups, measured = [], []
    for phase, count, target in (("warmup", 5, warmups), ("effective", 30, measured)):
        for index in range(count):
            case = cases[index % len(cases)]
            start = perf_counter()
            result = _perform(fixture, case)
            elapsed = perf_counter() - start
            _check_result(fixture, case, result)  # oracle cost excluded from timing
            target.append(TimingSample(case.name, elapsed))
            print(f"{phase} {index + 1}/{count} {case.name}: {elapsed:.3f}s reconciled", flush=True)
    summary = summarize_measurements(tuple(s.seconds for s in measured), cold_seconds=cold_seconds)
    summary["per_case_p95_seconds"] = {
        c.name: sorted(s.seconds for s in measured if s.name == c.name)[-1] for c in cases
    }  # five samples/case: nearest-rank P95 is the largest
    summary["measured_core_calls"] = sum(2 if s.name == "options_pages" else 1 for s in measured)
    summary["reconciliation_pass"] = True
    population = {
        "synthetic": True,
        "deduplicated_transactions": len(fixture.bundle.rows),
        "institutions": 2,
        "business_days": 31,
        "cells": fixture.dataset.cell_count,
        "payment_channels": len({r.channel for r in fixture.oracle}),
        "owning_channels": len({r.owning for r in fixture.oracle}),
        "institution_mid_pairs": len({(r.institution, r.merchant) for r in fixture.oracle}),
        "currencies": sorted({r.currency for r in fixture.oracle}),
    }
    assert population["payment_channels"] == 16 and population["owning_channels"] == 64
    assert population["institution_mid_pairs"] == 5000
    machine = {
        "platform": sys.platform,
        "python": sys.version,
        "pointer_bits": struct.calcsize("P") * 8,
        "logical_cpus": os.cpu_count(),
        "windows_version": str(sys.getwindowsversion())
        if sys.platform == "win32"
        else "not-windows",
    }
    reconciliation = tuple(
        {"name": c.name, **_totals(fixture.oracle, c.query, c.query.selection.scope.window)}
        for c in cases
        if c.name != "options_pages"
    )
    return BenchmarkReport(
        seed,
        machine,
        population,
        fixture.fixture_seconds,
        fixture.build_seconds,
        cold_seconds,
        tuple(warmups),
        tuple(measured),
        summary,
        reconciliation,
    )


@pytest.fixture(scope="module")
def small_fixture() -> BaselineFixture:
    return make_baseline_fixture(
        transaction_count=248, merchant_count=8, payment_count=4, owning_count=8
    )


def test_small_fixture_uses_validated_members_and_independent_currency_totals(small_fixture):
    fixture = small_fixture
    assert len(fixture.bundle.rows) == len(fixture.dataset.members) == 248
    assert len({r.record.candidate_key_digest for r in fixture.bundle.rows}) == 248
    assert len(fixture.bundle.evidence) == 62
    assert len({r.record.merchant_id for r in fixture.bundle.rows}) == 4
    assert len({(r.record.institution_id, r.record.merchant_id) for r in fixture.bundle.rows}) == 8
    assert {r.record.currency for r in fixture.bundle.rows} == {"USD", "HKD", "PHP"}
    fixture.dataset.revalidate()
    view = project_case(fixture, make_cases(fixture)[0])
    assert_view_reconciles(view, fixture.oracle, make_cases(fixture)[0].query)
    counts = {m.metric_id: m.value for m in view.kpis if m.currency is None}
    assert counts["consumption.terminal_count"] == 248
    assert counts["consumption.failed_count"] == 52
    assert counts["consumption.success_count"] == 196


def test_cases_cover_zero_comparison_and_distinct_option_pages(small_fixture):
    fixture = small_fixture
    cases = make_cases(fixture)
    assert {c.name for c in cases} == {
        "all",
        "single_currency",
        "channel_merchant",
        "zero_match",
        "comparison",
        "options_pages",
    }
    for case in cases:
        execute_checked(fixture, case)


def test_reconciliation_rejects_omitted_currency_amounts(small_fixture):
    fixture = small_fixture
    case = make_cases(fixture)[0]
    view = project_case(fixture, case)
    broken = replace(view, kpis=tuple(m for m in view.kpis if m.currency != "USD"))
    with pytest.raises(AssertionError):
        assert_view_reconciles(broken, fixture.oracle, case.query)


def test_recording_excludes_warmups_and_does_not_relax_thresholds():
    result = summarize_measurements(tuple(float(i) for i in range(1, 31)), cold_seconds=6.0)
    assert result["effective_queries"] == 30
    assert result["p95_seconds"] == 29.0  # nearest-rank ceil(.95 * 30), not warmups
    assert result["query_budget_seconds"] == 3.0
    assert result["cold_budget_seconds"] == 5.0
    assert result["query_budget_pass"] is False
    assert result["cold_pure_budget_pass"] is False
    with pytest.raises(ValueError):
        summarize_measurements((0.01,) * 29, cold_seconds=0.01)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--full", action="store_true", help="Explicitly run the 200000-row baseline"
    )
    parser.add_argument("--seed", type=int, default=20261026)
    args = parser.parse_args()
    if not args.full:
        parser.error("--full is required; normal pytest runs only the lightweight checks")
    report = run_dashboard_baseline(args.seed)
    print("BASELINE_REPORT_JSON=" + json.dumps(asdict(report), ensure_ascii=False, sort_keys=True))
    raise SystemExit(
        0 if report.summary["query_budget_pass"] and report.summary["cold_pure_budget_pass"] else 1
    )
