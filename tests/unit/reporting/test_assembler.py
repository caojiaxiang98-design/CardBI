"""ADS assembly contracts; RED/GREEN execution is deferred."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
import json

from cardbi.contracts.batch import BatchIdentity
from cardbi.contracts.report_facts import FactDimensions
from cardbi.contracts.report_input import CapabilityState, DateWindow, SafeCode
from cardbi.contracts.report_input import _wire
from cardbi.contracts.report_metrics import DwsCell, DwsResult, ReportFilters, ReportRequest
from cardbi.contracts.report_models import CoverageCell, CoverageResult, ModuleCapability
from cardbi.contracts.report_snapshot import BuildIdentity, request_sha256
from cardbi.metrics.calculations import evaluate_card_groups, evaluate_metric, evaluate_money
from cardbi.metrics.definitions import metric_dependencies
from cardbi.reporting.assembler import assemble_report
from cardbi.reporting.qualification import PRIMARY_TRANSACTION_SOURCE
from cardbi.reporting.view_models import CHAPTER_LAYOUT
from cardbi.contracts.report_metrics import CardGroupCell
from tests.helpers.report_snapshots import CUTOFF, digest


def dims(day: int, *, response: str, bin6: str = "411111", merchant: str = "m1") -> FactDimensions:
    return FactDimensions(
        date(2020, 1, day),
        8,
        "000109",
        "pc1",
        "oc1",
        merchant,
        "PHP",
        "消费",
        "Visa",
        bin6,
        "non 3DS",
        "pay1",
        response,
    )


def request() -> ReportRequest:
    window = DateWindow(date(2020, 1, 1), date(2020, 1, 2))
    return ReportRequest(
        "report-one",
        window,
        None,
        ReportFilters(window, ("000109",), (), (), (), ("PHP",), (), (), (), ()),
    )


def dws() -> DwsResult:
    cells = (
        DwsCell(dims(1, response="ACCEPTED"), 2, 0, Decimal("20.00"), Decimal("20.00")),
        DwsCell(
            dims(2, response="05", bin6="522222", merchant="m2"),
            0,
            1,
            Decimal("7.00"),
            Decimal("0.00"),
        ),
    )
    groups = (CardGroupCell("41**11", cells[0]), CardGroupCell("52**22", cells[1]))
    totals = (
        tuple(
            evaluate_metric(metric_id, cells)
            for metric_id in (
                "consumption.terminal_count",
                "consumption.success_count",
                "consumption.failed_count",
                "consumption.terminal_success_rate",
                "consumption.failed_rate",
            )
        )
        + tuple(
            evaluate_money(metric_id, cells, "PHP")
            for metric_id in (
                "consumption.attempt_amount",
                "consumption.success_amount",
            )
        )
        + (evaluate_card_groups(groups),)
    )
    return DwsResult(cells, groups, totals, digest("dws"))


def coverage() -> CoverageResult:
    cells = tuple(
        CoverageCell(
            BatchIdentity(PRIMARY_TRANSACTION_SOURCE, "000109", date(2020, 1, day)),
            digest(f"input:{day}"),
            CapabilityState.AVAILABLE,
            (),
        )
        for day in (1, 2)
    )
    return CoverageResult(cells, True, False, True, ())


def capabilities() -> tuple[ModuleCapability, ...]:
    unavailable = {
        "period-comparison",
        "fraud-trace",
        "chargeback-events",
        "wallet",
        "issuer",
        "confirmed-failure-category",
        "currency-amount-buckets",
    }
    return tuple(
        ModuleCapability(
            module,
            CapabilityState.UNAVAILABLE,
            (SafeCode.MISSING_EVIDENCE.value,),
            ("evidence",),
        )
        if module in unavailable
        else ModuleCapability(module, CapabilityState.AVAILABLE, (), ())
        for _, _, modules in CHAPTER_LAYOUT
        for module in modules
    )


def model():
    req = request()
    identity = BuildIdentity(
        digest("snapshot"), req.report_id, digest("manifest"), request_sha256(req), 1
    )
    return assemble_report(
        identity,
        CUTOFF,
        req,
        dws(),
        (),
        coverage(),
        capabilities(),
        metric_dependencies(),
    )


def test_public_model_contains_no_masked_group_or_secret() -> None:
    result = model()
    rendered = json.dumps(_wire(result), ensure_ascii=False, sort_keys=True)
    assert "41**11" not in rendered and "52**22" not in rendered
    assert "authorization" not in rendered.lower()
    assert "password" not in rendered.lower() and "dsn" not in rendered.lower()
    masked = next(
        module
        for chapter in result.chapters
        for module in chapter.modules
        if module.module_id == "masked-group-observation"
    )
    assert masked.rows and masked.rows[0].dimensions is None
    assert masked.rows[0].group_by == ()


def test_failed_code_population_excludes_success_risk_code() -> None:
    result = model()
    failed = next(
        module
        for chapter in result.chapters
        for module in chapter.modules
        if module.module_id == "raw-failure-code"
    )
    assert failed.rows
    assert {row.dimensions.response_code for row in failed.rows if row.dimensions} == {"05"}
    assert all(
        any(
            metric.metric_id == "consumption.failed_count" and metric.value == 1
            for metric in row.metrics
        )
        for row in failed.rows
    )


def test_bin6_is_a_real_group_but_never_an_issuer_claim() -> None:
    result = model()
    bin6 = next(
        module
        for chapter in result.chapters
        for module in chapter.modules
        if module.module_id == "bin6"
    )
    assert {row.dimensions.bin6 for row in bin6.rows if row.dimensions} == {"411111", "522222"}
    issuer = next(
        module
        for chapter in result.chapters
        for module in chapter.modules
        if module.module_id == "issuer"
    )
    assert issuer.capability.state is CapabilityState.UNAVAILABLE and not issuer.rows


def test_identity_or_metric_dependency_mismatch_fails_closed() -> None:
    req = request()
    identity = BuildIdentity(
        digest("snapshot"), req.report_id, digest("manifest"), digest("wrong-request"), 1
    )
    import pytest

    with pytest.raises(ValueError):
        assemble_report(
            identity, CUTOFF, req, dws(), (), coverage(), capabilities(), metric_dependencies()
        )
    good = replace(identity, request_sha256=request_sha256(req))
    with pytest.raises(ValueError):
        assemble_report(good, CUTOFF, req, dws(), (), coverage(), capabilities(), ())
