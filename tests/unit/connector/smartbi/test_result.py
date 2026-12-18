"""Contract tests for safe SmartBI CLI outcome classification."""

from datetime import UTC, date, datetime, timedelta, timezone
import json

import pytest

from cardbi.connector.smartbi.result import (
    SafeExtractionFailure,
    SmartBiCliResult,
    SmartBiToolHealth,
    classify_process_outcome,
    validate_result_envelope,
)
from cardbi.connector.smartbi.runner import ProcessOutcome, ProcessStatus
from cardbi.contracts import BatchIdentity


NOW = datetime(2026, 9, 23, 12, tzinfo=UTC)
BATCH = BatchIdentity("card_order2.v1", "institution-safe", date(2026, 9, 23))


def _health() -> SmartBiToolHealth:
    expiry = NOW + timedelta(days=1)
    return SmartBiToolHealth("smartbiaic", "1.0.0", expiry, expiry)


def _payload(*, row_count: object = 7, total_rows: object = 7) -> dict[str, object]:
    expiry = (NOW + timedelta(days=1)).isoformat().replace("+00:00", "Z")
    return {
        "schemaVersion": "cardbi.smartbi-cli-result.v1",
        "status": "success",
        "batch": {
            "sourceResourceId": BATCH.source_resource_id,
            "institutionId": BATCH.institution_id,
            "businessDate": BATCH.business_date.isoformat(),
        },
        "rows": {"rowCount": row_count, "totalRows": total_rows},
        "tool": {
            "name": "smartbiaic",
            "version": "1.0.0",
            "expiresAt": expiry,
        },
        "credential": {"expiresAt": expiry},
    }


def _outcome(
    payload: dict[str, object] | bytes | None = None,
    *,
    status: ProcessStatus = ProcessStatus.SUCCEEDED,
    exit_code: int | None = 0,
    stderr: bytes = b"",
    output_file_observed: bool = True,
    timed_out: bool = False,
) -> ProcessOutcome:
    stdout = (
        json.dumps(_payload() if payload is None else payload, separators=(",", ":")).encode()
        if not isinstance(payload, bytes)
        else payload
    )
    return ProcessOutcome(
        status=status,
        stdout=stdout,
        stderr=stderr,
        exit_code=exit_code,
        started_at=NOW - timedelta(seconds=1),
        finished_at=NOW,
        timed_out=timed_out,
        output_file_observed=output_file_observed,
    )


@pytest.mark.parametrize("rows", [0, 7])
def test_valid_success_including_zero_rows_is_parsed(rows: int) -> None:
    result = classify_process_outcome(
        _outcome(_payload(row_count=rows, total_rows=rows)), BATCH, now=NOW
    )

    assert isinstance(result, SmartBiCliResult)
    assert result.batch_identity == BATCH
    assert result.row_count == rows
    assert result.total_rows == rows
    assert result.health.tool_name == "smartbiaic"
    assert result.health.tool_version == "1.0.0"
    assert result.health.tool_expires_at.tzinfo is UTC
    assert result.health.credential_expires_at.tzinfo is UTC


@pytest.mark.parametrize("value", [True, False, 1.0, "1", None, -1])
@pytest.mark.parametrize("field", ["rowCount", "totalRows"])
def test_row_controls_require_strict_nonnegative_integers(field: str, value: object) -> None:
    payload = _payload()
    assert isinstance(payload["rows"], dict)
    payload["rows"][field] = value

    result = classify_process_outcome(_outcome(payload), BATCH, now=NOW)

    assert result == SafeExtractionFailure("SMARTBI_SCHEMA_ERROR", retryable=False)


def test_returned_and_total_rows_must_be_equal() -> None:
    result = classify_process_outcome(_outcome(_payload(row_count=6, total_rows=7)), BATCH, now=NOW)

    assert result == SafeExtractionFailure("SMARTBI_ROW_COUNT_MISMATCH", retryable=False)


@pytest.mark.parametrize(
    ("mutation", "code"),
    [
        (("tool", "name", "other"), "SMARTBI_TOOL_UNSUPPORTED"),
        (("tool", "version", ""), "SMARTBI_TOOL_UNSUPPORTED"),
        (("tool", "expiresAt", "2026-09-23T11:59:59Z"), "SMARTBI_TOOL_EXPIRED"),
        (("tool", "expiresAt", None), "SMARTBI_TOOL_HEALTH_INVALID"),
        (("credential", "expiresAt", "2026-09-23T11:59:59Z"), "SMARTBI_CREDENTIAL_EXPIRED"),
        (("credential", "expiresAt", None), "SMARTBI_CREDENTIAL_HEALTH_INVALID"),
        (("tool", "expiresAt", "2026-09-24T12:00:00"), "SMARTBI_TOOL_HEALTH_INVALID"),
        (("tool", "expiresAt", "2026-09-24T12:00:00.000Z"), "SMARTBI_TOOL_HEALTH_INVALID"),
        (("credential", "expiresAt", "2026-09-24t12:00:00z"), "SMARTBI_CREDENTIAL_HEALTH_INVALID"),
    ],
)
def test_tool_and_credential_health_fail_closed(
    mutation: tuple[str, str, object], code: str
) -> None:
    payload = _payload()
    section, field, value = mutation
    assert isinstance(payload[section], dict)
    payload[section][field] = value

    result = classify_process_outcome(_outcome(payload), BATCH, now=NOW)

    assert result == SafeExtractionFailure(code, retryable=False)


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        (b'{"schemaVersion":', "SMARTBI_MALFORMED_RESULT"),
        (b"\xff", "SMARTBI_RESULT_ENCODING_INVALID"),
        (b"[]", "SMARTBI_SCHEMA_ERROR"),
    ],
)
def test_malformed_truncated_and_invalid_encoding_are_terminal(payload: bytes, code: str) -> None:
    assert classify_process_outcome(_outcome(payload), BATCH, now=NOW) == (
        SafeExtractionFailure(code, retryable=False)
    )


def test_bounded_deeply_nested_json_is_a_safe_terminal_failure() -> None:
    payload = b"[" * 30_000 + b"]" * 30_000

    result = classify_process_outcome(_outcome(payload), BATCH, now=NOW)

    assert result == SafeExtractionFailure("SMARTBI_MALFORMED_RESULT", retryable=False)


def test_oversized_json_is_rejected_before_parsing() -> None:
    result = classify_process_outcome(
        _outcome(b"{" + b"x" * 512 + b"}"), BATCH, now=NOW, max_result_bytes=128
    )

    assert result == SafeExtractionFailure("SMARTBI_RESULT_TOO_LARGE", retryable=False)


@pytest.mark.parametrize(
    "path",
    [("extra",), ("batch", "extra"), ("rows", "extra"), ("tool", "extra"), ("credential", "extra")],
)
def test_unknown_fields_fail_closed(path: tuple[str, ...]) -> None:
    payload = _payload()
    target = payload
    for component in path[:-1]:
        child = target[component]
        assert isinstance(child, dict)
        target = child
    target[path[-1]] = "unknown"

    result = classify_process_outcome(_outcome(payload), BATCH, now=NOW)

    assert result == SafeExtractionFailure("SMARTBI_SCHEMA_ERROR", retryable=False)


@pytest.mark.parametrize(
    ("section", "field"),
    [("batch", "institutionId"), ("credential", "expiresAt")],
)
def test_missing_nested_fields_fail_closed(section: str, field: str) -> None:
    payload = _payload()
    nested = payload[section]
    assert isinstance(nested, dict)
    del nested[field]

    result = classify_process_outcome(_outcome(payload), BATCH, now=NOW)

    assert result == SafeExtractionFailure("SMARTBI_SCHEMA_ERROR", retryable=False)


@pytest.mark.parametrize(
    "duplicate",
    [
        b'"institutionId":"institution-safe","institutionId":"other"',
        b'"expiresAt":"2026-09-24T12:00:00Z","expiresAt":"2026-09-25T12:00:00Z"',
    ],
)
def test_duplicate_batch_and_credential_fields_are_malformed(duplicate: bytes) -> None:
    payload = json.dumps(_payload(), separators=(",", ":")).encode()
    if b"institutionId" in duplicate:
        payload = payload.replace(b'"institutionId":"institution-safe"', duplicate)
    else:
        payload = payload.replace(
            b'"credential":{"expiresAt":"2026-09-24T12:00:00Z"}',
            b'"credential":{' + duplicate + b"}",
        )

    result = classify_process_outcome(_outcome(payload), BATCH, now=NOW)

    assert result == SafeExtractionFailure("SMARTBI_MALFORMED_RESULT", retryable=False)


def test_expected_batch_identity_is_required_exactly() -> None:
    payload = _payload()
    assert isinstance(payload["batch"], dict)
    payload["batch"]["institutionId"] = "other"

    result = classify_process_outcome(_outcome(payload), BATCH, now=NOW)

    assert result == SafeExtractionFailure("SMARTBI_BATCH_MISMATCH", retryable=False)


@pytest.mark.parametrize(
    "outcome",
    [
        _outcome(status=ProcessStatus.NONZERO_EXIT, exit_code=4),
        _outcome(exit_code=2),
        _outcome(status=ProcessStatus.SUCCEEDED, exit_code=None),
        _outcome(status=ProcessStatus.SUCCEEDED, exit_code=0, timed_out=True),
    ],
)
def test_success_payload_with_contradictory_process_state_fails(outcome: ProcessOutcome) -> None:
    result = classify_process_outcome(outcome, BATCH, now=NOW)

    assert result == SafeExtractionFailure("SMARTBI_CONTRADICTORY_RESULT", retryable=False)


@pytest.mark.parametrize(
    "diagnostic",
    [
        b"authentication failed",
        b"permission denied",
        b"request timed out",
        b"service unavailable",
        b"connection reset by peer",
        b"schema mismatch",
        b"unknown failure",
    ],
)
def test_nonzero_success_envelope_is_always_terminal_contradiction(
    diagnostic: bytes,
) -> None:
    success = json.dumps(_payload(), separators=(",", ":")).encode()
    outcome = _outcome(
        success,
        status=ProcessStatus.NONZERO_EXIT,
        exit_code=1,
        stderr=diagnostic,
    )

    result = classify_process_outcome(outcome, BATCH, now=NOW)

    assert result == SafeExtractionFailure("SMARTBI_CONTRADICTORY_RESULT", retryable=False)


def test_success_without_output_file_is_terminal() -> None:
    result = classify_process_outcome(_outcome(output_file_observed=False), BATCH, now=NOW)

    assert result == SafeExtractionFailure("SMARTBI_OUTPUT_FILE_MISSING", retryable=False)


@pytest.mark.parametrize(
    ("status", "stderr", "code", "retryable"),
    [
        (
            ProcessStatus.NONZERO_EXIT,
            b"authentication failed",
            "SMARTBI_AUTHENTICATION_FAILED",
            False,
        ),
        (ProcessStatus.NONZERO_EXIT, b"permission denied", "SMARTBI_PERMISSION_DENIED", False),
        (ProcessStatus.NONZERO_EXIT, b"request timed out", "SMARTBI_TIMEOUT", True),
        (ProcessStatus.NONZERO_EXIT, b"service unavailable", "SMARTBI_SOURCE_UNAVAILABLE", True),
        (ProcessStatus.NONZERO_EXIT, b"connection reset by peer", "SMARTBI_CONNECTION_RESET", True),
        (ProcessStatus.NONZERO_EXIT, b"schema mismatch", "SMARTBI_SCHEMA_ERROR", False),
        (
            ProcessStatus.NONZERO_EXIT,
            b"unexpected s" + b"ecret=do-not-return",
            "SMARTBI_UNCLASSIFIED_FAILURE",
            False,
        ),
        (ProcessStatus.TIMED_OUT, b"sensitive timeout details", "SMARTBI_TIMEOUT", True),
        (ProcessStatus.NOT_FOUND, b"sensitive path", "SMARTBI_TOOL_NOT_FOUND", False),
        (ProcessStatus.LAUNCH_FAILED, b"sensitive launch", "SMARTBI_LAUNCH_FAILED", False),
        (ProcessStatus.UNTRUSTED_HOME, b"sensitive home", "SMARTBI_UNTRUSTED_HOME", False),
        (ProcessStatus.CLEANUP_FAILED, b"sensitive cleanup", "SMARTBI_CLEANUP_FAILED", False),
    ],
)
def test_failures_have_stable_codes_and_only_recognized_transients_retry(
    status: ProcessStatus, stderr: bytes, code: str, retryable: bool
) -> None:
    outcome = _outcome(b"failure", status=status, exit_code=None, stderr=stderr)

    result = classify_process_outcome(outcome, BATCH, now=NOW)

    assert result == SafeExtractionFailure(code, retryable=retryable)
    assert stderr.decode() not in repr(result)
    assert not hasattr(result, "message")


def test_generic_timeout_words_are_not_treated_as_transient() -> None:
    result = classify_process_outcome(
        _outcome(
            b"failure",
            status=ProcessStatus.NONZERO_EXIT,
            exit_code=1,
            stderr=b"authorization timeout policy rejected secret-token",
        ),
        BATCH,
        now=NOW,
    )

    assert result == SafeExtractionFailure("SMARTBI_UNCLASSIFIED_FAILURE", retryable=False)


@pytest.mark.parametrize(
    "diagnostic",
    [
        b"connection resetter",
        b"service unavailabled",
        b"source unavailability",
        b"request timed outer",
        b"connection timed outer",
    ],
)
def test_transient_signature_substring_collisions_are_terminal(diagnostic: bytes) -> None:
    result = classify_process_outcome(
        _outcome(diagnostic, status=ProcessStatus.NONZERO_EXIT, exit_code=1),
        BATCH,
        now=NOW,
    )

    assert result == SafeExtractionFailure("SMARTBI_UNCLASSIFIED_FAILURE", retryable=False)


def test_nonzero_diagnostics_are_independently_byte_bounded() -> None:
    result = classify_process_outcome(
        _outcome(
            b"unknown " * 20,
            status=ProcessStatus.NONZERO_EXIT,
            exit_code=1,
            stderr=b"service unavailable " * 20,
        ),
        BATCH,
        now=NOW,
        max_result_bytes=128,
    )

    assert result == SafeExtractionFailure("SMARTBI_RESULT_TOO_LARGE", retryable=False)


def test_known_failure_on_stdout_is_classified_without_echoing_text() -> None:
    sensitive = b"authentication failed for username=private-user"
    result = classify_process_outcome(
        _outcome(
            sensitive,
            status=ProcessStatus.NONZERO_EXIT,
            exit_code=1,
        ),
        BATCH,
        now=NOW,
    )

    assert result == SafeExtractionFailure("SMARTBI_AUTHENTICATION_FAILED", retryable=False)
    assert sensitive.decode() not in repr(result)


def test_public_values_reject_invalid_construction() -> None:
    with pytest.raises(ValueError, match="safe uppercase"):
        SafeExtractionFailure("unsafe detail", retryable=False)
    with pytest.raises(TypeError, match="boolean"):
        SafeExtractionFailure("SMARTBI_FAILURE", retryable=1)  # type: ignore[arg-type]


class HostileFailureCode(str):
    def __hash__(self) -> int:
        raise RuntimeError("pass" + "word=HASH-CONTAMINANT")

    def __repr__(self) -> str:
        raise RuntimeError("pass" + "word=REPR-CONTAMINANT")

    def __str__(self) -> str:
        raise RuntimeError("pass" + "word=STR-CONTAMINANT")


def test_safe_extraction_failure_rejects_hostile_string_subclass_without_invoking_it() -> None:
    hostile = HostileFailureCode("SMARTBI_TIMEOUT")

    with pytest.raises(TypeError) as exc_info:
        SafeExtractionFailure(hostile, retryable=True)

    rendered = repr(exc_info.value)
    assert "CONTAMINANT" not in rendered
    assert "password" not in rendered


@pytest.mark.parametrize(
    "kwargs",
    [
        {"tool_name": "other"},
        {"tool_version": ""},
        {"tool_expires_at": "2026-09-24T12:00:00Z"},
        {"credential_expires_at": date(2026, 9, 24)},
        {"tool_expires_at": datetime(2026, 9, 24, 12)},
        {"credential_expires_at": datetime(2026, 9, 24, 12)},
        {"tool_expires_at": datetime(2026, 9, 24, 12, tzinfo=timezone(timedelta(hours=8)))},
    ],
)
def test_tool_health_rejects_invalid_direct_construction(kwargs: dict[str, object]) -> None:
    values: dict[str, object] = {
        "tool_name": "smartbiaic",
        "tool_version": "1.0.0",
        "tool_expires_at": NOW + timedelta(days=1),
        "credential_expires_at": NOW + timedelta(days=1),
    }
    values.update(kwargs)

    with pytest.raises((TypeError, ValueError)):
        SmartBiToolHealth(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"batch_identity": "not-a-batch"},
        {"row_count": True},
        {"total_rows": False},
        {"row_count": -1, "total_rows": -1},
        {"row_count": 1, "total_rows": 2},
        {"health": "not-health"},
    ],
)
def test_cli_result_rejects_invalid_direct_construction(kwargs: dict[str, object]) -> None:
    values: dict[str, object] = {
        "batch_identity": BATCH,
        "row_count": 1,
        "total_rows": 1,
        "health": _health(),
    }
    values.update(kwargs)

    with pytest.raises((TypeError, ValueError)):
        SmartBiCliResult(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize("version", ["2.0.0", "SmartBI 2099.7-preview", "版本 future+opaque"])
def test_historical_replay_accepts_bounded_opaque_version_without_changing_evidence(
    version: str,
) -> None:
    payload = _payload()
    assert isinstance(payload["tool"], dict)
    payload["tool"]["version"] = version
    result = validate_result_envelope(payload, BATCH)
    assert isinstance(result, SmartBiCliResult)
    assert result.health.tool_version == version
    assert result.row_count == result.total_rows == 7
    assert result.health.tool_expires_at == NOW + timedelta(days=1)
    assert result.health.credential_expires_at == NOW + timedelta(days=1)


@pytest.mark.parametrize(
    "version", ["x" * 257, "界" * 86, "v\nforged", "v\x00", "v\u2028x", "\ud800", True]
)
def test_historical_version_remains_bounded_utf8_control_free(version: object) -> None:
    payload = _payload()
    assert isinstance(payload["tool"], dict)
    payload["tool"]["version"] = version
    assert validate_result_envelope(payload, BATCH) == SafeExtractionFailure(
        "SMARTBI_TOOL_UNSUPPORTED", False
    )
