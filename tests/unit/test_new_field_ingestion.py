"""Added source fields must validate before DB access and keep merchant bounds."""
import csv
import importlib.util
import json
from pathlib import Path
import sys

import pytest


def load_script(monkeypatch, name):
    monkeypatch.syspath_prepend("ops/local-validation")
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), f"ops/local-validation/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def configuration():
    config = json.loads(Path("docs/operations/report-source-collection-config.json").read_text("utf8"))
    for name in ("mpgs_issuer_fields", "merchant_activation_field"):
        config["metadata_verified_sources"][name]["ingestion_enabled"] = True
    config["source_profiles"]["overseas_card_transactions"]["optional_cli_params"] = {"商户号": "merchant_id"}
    return config


def forbid_database(*args, **kwargs):
    raise AssertionError("Validation must finish before database access")


def test_trade_merchant_is_sent_to_source(monkeypatch, tmp_path):
    module = load_script(monkeypatch, "collect-source-facts")
    config = configuration()
    calls = []
    monkeypatch.setattr(module, "collection_configuration", lambda *args: config)
    monkeypatch.setattr(module, "EVIDENCE", tmp_path)
    monkeypatch.setattr(module, "run", lambda args, *a, **kw: calls.append(args) or '{"ok":true,"data":{"totalRows":0}}')
    monkeypatch.setattr(sys, "argv", ["collector", "overseas_card_transactions", "2026-10-30",
        "--institution-id", "101560001122", "--payment-channel-id", "1388", "--merchant-id", "177590000002"])
    assert module.main() == 0
    assert "商户号=177590000002" in calls[0]


@pytest.mark.parametrize("bad_json,merchant,expected", [
    ("{DO_NOT_LEAK", "177590000002", "Invalid issuer source"),
    ("{}", "wrong", "out-of-scope"),
])
def test_trade_added_fields_and_merchant_validate_before_db(monkeypatch, tmp_path, bad_json, merchant, expected):
    module = load_script(monkeypatch, "import-scoped-trades")
    config = configuration()
    profile = config["source_profiles"]["overseas_card_transactions"]
    headers = list(profile["fields"].values()) + ["上送的附加信息（原始JSON）"]
    row = dict.fromkeys(headers, "")
    row.update({"受理机构号":"101560001122", "支付通道ID":"1388", "商户号":merchant,
                "交易日期":"2026-10-30", "交易时间":"2026-10-30 12:00:00", "系统流水号":"SYNTHETIC1",
                "商户币种":"USD", "交易金额":"1.00", "上送的附加信息（原始JSON）":bad_json})
    path = tmp_path / "trade.csv"
    with path.open("w", encoding="utf8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=headers)
        writer.writeheader()
        writer.writerow(row)
    monkeypatch.setattr(module, "collection_configuration", lambda *args: config)
    monkeypatch.setattr(module, "create_engine", forbid_database)
    monkeypatch.setattr(sys, "argv", ["importer", str(path), "2026-10-30", "101560001122", "1388", "1",
                                      "--merchant-id", "177590000002"])
    with pytest.raises(ValueError, match=expected):
        module.main()


def test_activation_bad_source_text_rejected_before_db(monkeypatch, tmp_path):
    module = load_script(monkeypatch, "import-scoped-source-facts")
    config = configuration()
    fields = config["validated_dimensions"]["merchant"]["fields"]
    headers = list(fields.values()) + ["激活时间"]
    row = dict.fromkeys(headers, "")
    row.update({"商户号":"177590000002", "受理机构号":"101560001122", "开通通道ID":"1388", "激活时间":"DO_NOT_LEAK"})
    path = tmp_path / "merchant.csv"
    with path.open("w", encoding="utf8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=headers)
        writer.writeheader()
        writer.writerow(row)
    monkeypatch.setattr(module, "collection_configuration", lambda *args: config)
    monkeypatch.setattr(module, "create_engine", forbid_database)
    monkeypatch.setattr(sys, "argv", ["importer", "merchant", str(path), "2026-11-20", "1",
        "--merchant", "177590000002", "--institution-id", "101560001122", "--payment-channel-id", "1388"])
    with pytest.raises(ValueError, match="Invalid activation source"):
        module.main()
