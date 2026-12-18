"""No source process or durable ingestion; bounded file-response compatibility."""

import json
import hashlib
from pathlib import Path

import pytest

from cardbi.local_validation.observed_export import ObservedExportError, parse_observed_file_response


def payload(path: Path) -> bytes:
    return json.dumps({"ok": True, "data": {"path": str(path), "size": 100,
        "rowCount": 3, "format": "csv", "columns": ["synthetic"]},
        "meta": {"resId": "synthetic"}}).encode()


def test_native_file_response_does_not_invent_total(tmp_path: Path) -> None:
    result = parse_observed_file_response(payload(tmp_path / "held"), tmp_path / "held")
    assert result.returned_rows == 3
    assert result.authoritative_total is None
    assert result.coverage == "unverified"


@pytest.mark.parametrize("mutation", ["path", "bool", "format", "error", "total", "alias"])
def test_inconsistent_file_result_is_rejected(tmp_path: Path, mutation: str) -> None:
    path = tmp_path / "held"
    value = json.loads(payload(path))
    if mutation == "path":
        value["data"]["path"] = str(tmp_path / "other")
    elif mutation == "bool":
        value["data"]["rowCount"] = True
    elif mutation == "format":
        value["data"]["format"] = "xlsx"
    elif mutation == "error":
        value["meta"]["errors"] = ["sensitive diagnostic"]
    elif mutation == "total":
        value["meta"]["totalRows"] = 4
    elif mutation == "alias":
        value["data"]["outputPath"] = str(tmp_path / "other")
    with pytest.raises(ObservedExportError, match="OBSERVED_EXPORT_INVALID"):
        parse_observed_file_response(json.dumps(value).encode(), path)


def test_total_field_is_retained_but_does_not_mint_complete_evidence(tmp_path: Path) -> None:
    path = tmp_path / "held"
    value = json.loads(payload(path))
    value["meta"]["totalRows"] = 3
    result = parse_observed_file_response(json.dumps(value).encode(), path)
    assert result.authoritative_total == 3
    assert result.coverage == "unverified"


def test_recovery_refuses_changed_original_before_parsing(tmp_path: Path) -> None:
    from cardbi.local_validation.observed_export import load_observed_export

    output = tmp_path / "held"
    raw = b"synthetic original"
    response = payload(output)
    digest = hashlib.sha256(raw).hexdigest()
    facts = {"original.csv": {"sha256": digest},
             "response.bin": {"sha256": hashlib.sha256(response).hexdigest()}}
    record = {"files": facts, "evidence": {"raw_sha256": digest}}
    (tmp_path / "record.json").write_text(json.dumps(record), encoding="utf-8")
    (tmp_path / "original.csv").write_bytes(raw + b"changed")
    (tmp_path / "response.bin").write_bytes(response)
    with pytest.raises(ObservedExportError):
        load_observed_export(tmp_path, expected_output=output)
