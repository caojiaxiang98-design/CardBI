"""Multi-unit observations share formulas without inventing full coverage."""

from datetime import date

import pytest

from cardbi.contracts import BatchIdentity
from cardbi.local_validation.observed_export import ObservedExport
from cardbi.ingestion.card_order2.deduplication import classify_rows
from tests.unit.local_validation.test_observed_report import record


def unit(day, trace, institution="001", mid=""):
    batch = BatchIdentity("synthetic", institution, day)
    row = record(2)
    values = list(row.raw_values)
    from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMN_INDEX as ix
    from cardbi.ingestion.card_order2.parsing import parse_card_order2_row
    values[ix["交易时间"]] = day.strftime("%Y/%m/%d") + " 12:30"
    values[ix["系统流水号"]] = trace
    values[ix["机构编号"]] = institution
    values[ix["商户号"]] = mid
    row = parse_card_order2_row(2, tuple(values))
    classified = classify_rows(batch, (row,))
    return ObservedExport(batch, "attempt-" + trace, "a" * 64, 1, classified)


def test_multiple_days_share_formulas_and_scope_is_explicit():
    from cardbi.local_validation.dashboard.local_runs.report import build_run_report
    model = build_run_report((unit(date(2026, 11, 1), "one"),
                              unit(date(2026, 11, 2), "two")))
    assert model["by_currency"]["USD"]["metrics"]["consumption.terminal_count"]["value"] == 2
    assert model["authoritative_total"] is None
    assert model["coverage"] == "unverified"
    assert model["quality"]["accepted_count"] == 2
    assert len(model["provenance"]["units"]) == 2
    assert model["scope"]["start_date"] == "2026-11-01"
    assert model["scope"]["end_date"] == "2026-11-02"


def test_cross_unit_conflict_or_duplicate_unit_is_not_silently_added():
    from cardbi.local_validation.dashboard.local_runs.report import build_run_report
    one = unit(date(2026, 11, 1), "same")
    with pytest.raises(ValueError):
        build_run_report((one, one))
    with pytest.raises(ValueError):
        build_run_report((one, unit(date(2026, 11, 2), "same")))


def test_merchant_identity_includes_institution():
    from cardbi.local_validation.dashboard.local_runs.report import build_run_report
    model = build_run_report((unit(date(2026, 11, 1), "a", "001", "0007"),
                              unit(date(2026, 11, 1), "b", "002", "0007")))
    merchants = model["by_currency"]["USD"]["groups"]["merchant"]
    assert len(merchants) == 2
    assert {row["metrics"]["consumption.terminal_count"]["value"] for row in merchants} == {1}
    assert {row["name"] for row in merchants} == {"001 / 0007", "002 / 0007"}
