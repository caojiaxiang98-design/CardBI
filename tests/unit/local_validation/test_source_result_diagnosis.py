"""Source-free regression for safe native result rejection diagnostics."""

import logging

import pytest

from cardbi.connector.smartbi.result import SafeExtractionFailure
from cardbi.local_validation.source import _log_result_rejection


def test_result_rejection_preserves_safe_reason(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        _log_result_rejection(SafeExtractionFailure("SMARTBI_SCHEMA_ERROR", False))
    assert caplog.messages == ["local_source_result_rejected code=SMARTBI_SCHEMA_ERROR"]

