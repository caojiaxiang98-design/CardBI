"""Synthetic, source-free observed report checks."""

import json
from dataclasses import replace
from datetime import date
from decimal import localcontext

import pytest

from cardbi.contracts import BatchIdentity
from cardbi.ingestion.card_order2.parsing import parse_card_order2_row
from cardbi.ingestion.card_order2.models import CardOrder2Record
from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMNS, CARD_ORDER2_COLUMN_INDEX
from cardbi.reporting.view_models import CHAPTER_LAYOUT


BATCH = BatchIdentity("card_order2.v1", "001", date(2026, 11, 4))


def record(n, *, currency="USD", amount="1.01", status="成功", channel="01", mid=""):
    values = [""] * len(CARD_ORDER2_COLUMNS)
    for key, value in {
        "交易时间": "2026/11/04 12:30", "系统流水号": f"PRIVATE_TRACE_{n}",
        "机构编号": "001", "商户币种": currency, "交易金额": amount,
        "交易状态": status, "3DS费用": "0.00", "交易类型": "消费",
        "支付通道id": channel, "支付通道名称": "Channel", "商户号": mid,
        "商户名称": "PRIVATE_NAME", "卡号": "PRIVATE_PAN", "授权码": "PRIVATE_AUTH",
        "卡类型": "Visa", "卡号前六位": "123456", "3DS交易标签": "on",
        "支付通道响应码": "05",
    }.items():
        values[CARD_ORDER2_COLUMN_INDEX[key]] = value
    result = parse_card_order2_row(n, tuple(values))
    assert isinstance(result, CardOrder2Record)
    return result


def build(rows, **kwargs):
    from cardbi.local_validation.observed_report import build_observed_report

    return build_observed_report(
        rows, BATCH, raw_sha256="a" * 64, attempt_id="synthetic-attempt",
        raw_count=len(rows) + kwargs.get("duplicate_count", 0),
        duplicate_count=kwargs.get("duplicate_count", 0), conflict_count=0, quarantined_count=0,
    )


def test_precomputed_slices_exact_money_and_privacy():
    rows = (record(2), record(3, status="失败", amount="2.02"),
            record(4, currency="HKD", channel="02", mid="0007"))
    with localcontext() as context:
        context.prec = 2
        model = build(rows, duplicate_count=1)
    assert model["coverage"] == "unverified"
    assert model["authoritative_total"] is None
    assert model["nonformal"] is True
    usd = model["by_currency"]["USD"]
    assert usd["metrics"]["consumption.terminal_count"]["value"] == 2
    assert usd["metrics"]["consumption.terminal_success_rate"]["value"] == "0.5"
    assert usd["metrics"]["consumption.attempt_amount"]["value"] == "3.03"
    assert usd["groups"]["merchant"] == []
    assert usd["groups"]["source_hour"][0]["key"] == "12"
    assert model["slices"]["USD"]["01"] == usd
    assert model["quality"]["duplicate_count"] == 1
    assert len(model["chapters"]) == len(CHAPTER_LAYOUT)
    assert model["modules"]["issuer"]["state"] == "unavailable"
    assert "PRIVATE_" not in json.dumps(model)


def test_empty_population_has_no_invented_currency_or_coverage():
    model = build(())
    assert model["by_currency"] == {}
    assert model["slices"] == {}
    assert model["quality"]["accepted_count"] == 0


def test_reject_duplicate_accepted_keys_and_wrong_batch():
    row = record(2)
    with pytest.raises(ValueError):
        build((row, row))
    with pytest.raises(ValueError):
        build((replace(row, institution_id="other"),))


def test_nonconsumption_excluded_from_terminal_metrics():
    row = record(2)
    values = list(row.raw_values)
    values[CARD_ORDER2_COLUMN_INDEX["交易类型"]] = "退款"
    model = build((replace(row, raw_values=tuple(values)),))
    metrics = model["by_currency"]["USD"]["metrics"]
    assert metrics["consumption.terminal_count"]["value"] == 0
    assert metrics["consumption.terminal_success_rate"]["value"] is None


def test_bin6_never_exports_long_card_data_and_missing_module_is_unavailable():
    row = record(2)
    values = list(row.raw_values)
    values[CARD_ORDER2_COLUMN_INDEX["卡号前六位"]] = "4111111111111111"
    model = build((replace(row, raw_values=tuple(values)),))
    assert "4111111111111111" not in json.dumps(model)
    assert model["by_currency"]["USD"]["groups"]["BIN6"][0]["key"] == "unknown"
    assert model["modules"]["card-payment"]["state"] == "unavailable"
