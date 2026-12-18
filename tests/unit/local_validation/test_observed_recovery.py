"""Offline recovery must not rewrite an attempt or pretend to commit a batch."""

import csv
import hashlib
import io
import json
from pathlib import Path

import pytest

from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMNS, CARD_ORDER2_COLUMN_INDEX


def test_recovery_builds_aggregate_html_without_touching_evidence(tmp_path: Path) -> None:
    from cardbi.local_validation.observed_recovery import recover_observed_report

    evidence = tmp_path / "synthetic-attempt"
    evidence.mkdir()
    output = tmp_path / "synthetic-attempt.csv"
    row = [""] * len(CARD_ORDER2_COLUMNS)
    for name, value in {"交易时间": "2026-11-01 10:20:31", "系统流水号": "PRIVATE_TRACE",
        "机构编号": "001", "商户币种": "USD", "交易金额": "12.34", "交易状态": "成功",
        "3DS费用": "0.00", "交易类型": "消费", "卡类型": "Visa"}.items():
        row[CARD_ORDER2_COLUMN_INDEX[name]] = value
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(CARD_ORDER2_COLUMNS)
    writer.writerow(row)
    raw = stream.getvalue().encode("utf-8-sig")
    response = json.dumps({"ok": True, "data": {"path": str(output), "size": len(raw),
        "rowCount": 1, "format": "csv", "columns": CARD_ORDER2_COLUMNS},
        "meta": {"resId": "synthetic-resource"}}).encode()
    raw_sha = hashlib.sha256(raw).hexdigest()
    response_sha = hashlib.sha256(response).hexdigest()
    record = {"files": {"original.csv": {"sha256": raw_sha},
                           "response.bin": {"sha256": response_sha}},
        "evidence": {"raw_sha256": raw_sha, "response_sha256": response_sha,
                     "raw_size_bytes": len(raw), "timed_out": False, "cancel_requested": False},
        "outcome": {"status": "succeeded", "exit_code": 0, "cleanup_confirmed": True,
                    "active_process_count": 0},
        "request": {"source": "card_order2.v1", "resource_id": "synthetic-resource",
                    "institution_id": "001", "start_date": "2026-11-01",
                    "end_date": "2026-11-01", "limit": 0},
        "binding": {"attempt_id": evidence.name}}
    for name, data in (("original.csv", raw), ("response.bin", response),
                       ("record.json", json.dumps(record).encode())):
        (evidence / name).write_bytes(data)
    before = {path.name: path.read_bytes() for path in evidence.iterdir()}
    destination = tmp_path / "review"
    path = recover_observed_report(evidence, expected_output=output, destination=destination)
    html = path.read_text(encoding="utf-8")
    model = json.loads((destination / "observations.json").read_bytes())
    assert model["coverage"] == "unverified"
    assert model["authoritative_total"] is None
    assert model["quality"]["accepted_count"] == 1
    assert "PRIVATE_TRACE" not in html
    assert "全天完整性未核实" in html
    assert before == {path.name: path.read_bytes() for path in evidence.iterdir()}
    with pytest.raises(FileExistsError):
        recover_observed_report(evidence, expected_output=output, destination=destination)
