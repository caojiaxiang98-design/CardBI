"""Redacted response-shape regressions; no CLI, source, or business records."""

import json
from pathlib import Path

import pytest

from cardbi.connector.smartbi.native_result import parse_native_output_counts
from cardbi.connector.smartbi.result import SafeExtractionFailure


@pytest.mark.parametrize("path_key", ["path", "outputPath"])
def test_successful_file_export_without_authoritative_total_is_not_complete(
    tmp_path: Path, path_key: str
) -> None:
    output = tmp_path / "held.csv"
    payload = {
        "ok": True,
        "data": {path_key: str(output), "size": 100, "rowCount": 3, "format": "csv"},
        "meta": {"elapsed_ms": 50, "resId": "synthetic-resource"},
    }
    result = parse_native_output_counts(json.dumps(payload).encode(), output)
    assert isinstance(result, SafeExtractionFailure)
    assert result.retryable is False

