"""Synthetic native contract tests: no source process or business data."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
import importlib
import json
from pathlib import Path
from typing import Any

import pytest

from cardbi.connector.smartbi.artifact import SmartBiArtifactEvidence
from cardbi.connector.smartbi.result import SafeExtractionFailure
from cardbi.connector.smartbi.runner import ProcessOutcome, ProcessStatus
from cardbi.contracts import BatchIdentity


NOW = datetime(2026, 10, 13, 12, tzinfo=UTC)
TOOL_EXPIRY = NOW + timedelta(days=30)
CREDENTIAL_EXPIRY = NOW + timedelta(days=10)
BATCH = BatchIdentity("synthetic-resource", "synthetic-institution", date(2026, 10, 13))
ARTIFACT = SmartBiArtifactEvidence(
    "a" * 64, "SmartBI 2099.7-preview", "smartbi-native-query-v1", "b" * 64
)
FIXTURE = Path(__file__).parents[3] / "fixtures/smartbiaic/native-ok-data-meta-v1.json"
MAX_AUTHORITATIVE_ROW_COUNT = 9_223_372_036_854_775_807


@pytest.mark.parametrize("rows", [0, 7])
def test_pure_output_counts_need_no_formal_health_or_expiry(tmp_path: Path, rows: int) -> None:
    adapter = _adapter()
    assert hasattr(adapter, "parse_native_output_counts"), "pure count boundary is missing"
    output = tmp_path / "held.csv"
    payload = {
        "ok": True,
        "data": {"outputPath": str(output), "rowCount": rows},
        "meta": {"totalRows": rows},
    }
    result = adapter.parse_native_output_counts(json.dumps(payload).encode(), output)
    assert result.returned_rows == result.total_rows == rows


@pytest.mark.parametrize(
    "change,code",
    [
        ("bool", "SMARTBI_SCHEMA_ERROR"),
        ("mismatch", "SMARTBI_ROW_COUNT_MISMATCH"),
        ("path", "SMARTBI_OUTPUT_IDENTITY_MISMATCH"),
        ("contradiction", "SMARTBI_CONTRADICTORY_RESULT"),
        ("missing", "SMARTBI_SCHEMA_ERROR"),
        ("oversized", "SMARTBI_RESULT_TOO_LARGE"),
    ],
)
def test_pure_output_counts_fail_closed(tmp_path: Path, change: str, code: str) -> None:
    adapter = _adapter()
    assert hasattr(adapter, "parse_native_output_counts"), "pure count boundary is missing"
    output = tmp_path / "held.csv"
    payload = {
        "ok": True,
        "data": {"outputPath": str(output), "rowCount": 1},
        "meta": {"totalRows": 1},
    }
    if change == "bool":
        payload["data"]["rowCount"] = True
    elif change == "mismatch":
        payload["meta"]["totalRows"] = 2
    elif change == "path":
        payload["data"]["outputPath"] = str(tmp_path / "other.csv")
    elif change == "contradiction":
        payload["meta"]["errors"] = ["private failure"]
    elif change == "missing":
        del payload["ok"]
    data = b"x" * 65537 if change == "oversized" else json.dumps(payload).encode()
    assert adapter.parse_native_output_counts(data, output) == SafeExtractionFailure(code, False)


def _adapter() -> Any:
    # Assert the missing boundary as a test failure, rather than a collection error in RED.
    name = "cardbi.connector.smartbi.native_result"
    assert importlib.util.find_spec(name) is not None, "native result adapter is missing"
    return importlib.import_module(name)


def _payload(output: Path) -> dict[str, Any]:
    payload: dict[str, Any] = json.loads(FIXTURE.read_bytes())
    payload["data"]["outputPath"] = str(output)
    return payload


def _outcome(payload: object) -> ProcessOutcome:
    return ProcessOutcome(
        ProcessStatus.SUCCEEDED,
        payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8"),
        b"synthetic private diagnostic",
        0,
        NOW - timedelta(seconds=1),
        NOW,
        False,
        True,
    )


def _normalize(output: Path, payload: object, **changes: Any) -> Any:
    values: dict[str, Any] = {
        "artifact": ARTIFACT,
        "tool_expires_at": TOOL_EXPIRY,
        "credential_expires_at": CREDENTIAL_EXPIRY,
        "result_contract": "native-ok-data-meta-v1",
        "now": NOW,
    }
    outcome = changes.pop("outcome", _outcome(payload))
    values.update(changes)
    return _adapter().normalize_native_result(outcome, BATCH, output, **values)


@pytest.mark.parametrize("rows", [0, 7])
def test_native_success_projects_only_normalized_evidence(tmp_path: Path, rows: int) -> None:
    output = tmp_path / "synthetic-private-output.csv"
    payload = _payload(output)
    payload["data"]["rowCount"] = payload["meta"]["totalRows"] = rows
    payload["extra"] = {"synthetic_private_data": "discard-me", "unicode": "附加信息"}
    result = _normalize(output, payload)

    assert isinstance(result, _adapter().NormalizedExtractionResult)
    assert result.batch_identity == BATCH
    assert result.returned_rows == result.total_rows == rows
    assert result.artifact == ARTIFACT
    assert result.tool_expires_at == TOOL_EXPIRY
    assert result.credential_expires_at == CREDENTIAL_EXPIRY
    assert set(result.__dataclass_fields__) == {
        "batch_identity",
        "returned_rows",
        "total_rows",
        "artifact",
        "tool_expires_at",
        "credential_expires_at",
    }
    assert str(output) not in repr(result)
    assert "discard-me" not in repr(result)
    assert "private diagnostic" not in repr(result)


def test_future_version_changes_only_audit_evidence(tmp_path: Path) -> None:
    output = tmp_path / "output.csv"
    first = _normalize(output, _payload(output))
    future = replace(ARTIFACT, reported_version="arbitrary future release 9999.0+channel")
    second = _normalize(output, _payload(output), artifact=future)
    assert second.artifact == future
    assert replace(second, artifact=ARTIFACT) == first


@pytest.mark.parametrize("contract", ["unknown", "1.0.0", "cardbi.smartbi-cli-result.v1", ""])
def test_only_closed_result_contract_selects_native_parser(tmp_path: Path, contract: str) -> None:
    output = tmp_path / "output.csv"
    assert _normalize(output, _payload(output), result_contract=contract) == SafeExtractionFailure(
        "SMARTBI_RESULT_CONTRACT_UNSUPPORTED", False
    )


@pytest.mark.parametrize(
    "section,field", [("data", "outputPath"), ("data", "rowCount"), ("meta", "totalRows")]
)
@pytest.mark.parametrize("rename", [False, True])
def test_required_fields_cannot_be_missing_or_renamed(
    tmp_path: Path, section: str, field: str, rename: bool
) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    value = payload[section].pop(field)
    if rename:
        payload[section]["renamed"] = value
    assert _normalize(output, payload) == SafeExtractionFailure("SMARTBI_SCHEMA_ERROR", False)


@pytest.mark.parametrize("section,field", [("data", "rowCount"), ("meta", "totalRows")])
@pytest.mark.parametrize("value", [True, False, 7.0, "7", None, -1, [], {}])
def test_counts_require_exact_nonnegative_integers(
    tmp_path: Path, section: str, field: str, value: object
) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    payload[section][field] = value
    assert _normalize(output, payload) == SafeExtractionFailure("SMARTBI_SCHEMA_ERROR", False)


def test_authoritative_row_count_accepts_signed_bigint_maximum(tmp_path: Path) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    payload["data"]["rowCount"] = MAX_AUTHORITATIVE_ROW_COUNT
    payload["meta"]["totalRows"] = MAX_AUTHORITATIVE_ROW_COUNT

    result = _normalize(output, payload)

    assert result.returned_rows == MAX_AUTHORITATIVE_ROW_COUNT
    assert result.total_rows == MAX_AUTHORITATIVE_ROW_COUNT


@pytest.mark.parametrize("section,field", [("data", "rowCount"), ("meta", "totalRows")])
def test_each_authoritative_row_count_rejects_signed_bigint_overflow(
    tmp_path: Path, section: str, field: str
) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    payload[section][field] = MAX_AUTHORITATIVE_ROW_COUNT + 1

    assert _normalize(output, payload) == SafeExtractionFailure(
        "SMARTBI_ROW_COUNT_OUT_OF_RANGE", False
    )


@pytest.mark.parametrize("section,field", [("data", "rowCount"), ("meta", "totalRows")])
def test_authoritative_row_count_rejects_very_large_digit_strings(
    tmp_path: Path, section: str, field: str
) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    payload[section][field] = "9" * 1000

    assert _normalize(output, payload) == SafeExtractionFailure("SMARTBI_SCHEMA_ERROR", False)


@pytest.mark.parametrize(
    "field,value", [("ok", 1), ("ok", "true"), ("ok", False), ("data", []), ("meta", None)]
)
def test_required_objects_and_success_are_exact(tmp_path: Path, field: str, value: object) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    payload[field] = value
    assert _normalize(output, payload) == SafeExtractionFailure("SMARTBI_SCHEMA_ERROR", False)


@pytest.mark.parametrize("field", ["ok", "data", "meta"])
def test_top_level_required_fields_cannot_be_omitted(tmp_path: Path, field: str) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    del payload[field]
    assert _normalize(output, payload) == SafeExtractionFailure("SMARTBI_SCHEMA_ERROR", False)


def test_partial_export_counts_fail_closed(tmp_path: Path) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    payload["meta"]["totalRows"] = 8
    assert _normalize(output, payload) == SafeExtractionFailure("SMARTBI_ROW_COUNT_MISMATCH", False)


@pytest.mark.parametrize("section", [None, "data", "meta"])
@pytest.mark.parametrize(
    "field,value",
    [
        ("error", "synthetic-private-error"),
        ("error", {}),
        ("errors", ["synthetic-private-error"]),
        ("status", "failed"),
        ("status", False),
    ],
)
def test_contradictory_status_or_errors_are_terminal(
    tmp_path: Path, section: str | None, field: str, value: object
) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    target = payload if section is None else payload[section]
    target[field] = value
    assert _normalize(output, payload) == SafeExtractionFailure(
        "SMARTBI_CONTRADICTORY_RESULT", False
    )


@pytest.mark.parametrize("section", ["data", "meta"])
def test_nested_success_flag_cannot_contradict_top_level(tmp_path: Path, section: str) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    payload[section]["ok"] = False
    assert _normalize(output, payload) == SafeExtractionFailure(
        "SMARTBI_CONTRADICTORY_RESULT", False
    )


def test_explicit_noncontradictory_additions_are_accepted(tmp_path: Path) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    payload.update(status="success", error=None, errors=[])
    payload["data"].update(status="success", ok=True)
    assert not isinstance(_normalize(output, payload), SafeExtractionFailure)


@pytest.mark.parametrize(
    "raw,code",
    [
        (b"\xff", "SMARTBI_RESULT_ENCODING_INVALID"),
        (b"\xef\xbb\xbf{}", "SMARTBI_MALFORMED_RESULT"),
        (b"{", "SMARTBI_MALFORMED_RESULT"),
        (b"[]", "SMARTBI_SCHEMA_ERROR"),
        (b'{"ok":true,"ok":true}', "SMARTBI_MALFORMED_RESULT"),
        (b'{"extra":{"x":1,"x":1}}', "SMARTBI_MALFORMED_RESULT"),
        (b'{"extra":NaN}', "SMARTBI_MALFORMED_RESULT"),
        (b'{"extra":Infinity}', "SMARTBI_MALFORMED_RESULT"),
        (b'{"extra":"\\ud800"}', "SMARTBI_MALFORMED_RESULT"),
        (b"[" * 33 + b"0" + b"]" * 33, "SMARTBI_MALFORMED_RESULT"),
        (b"[" * 30000 + b"]" * 30000, "SMARTBI_MALFORMED_RESULT"),
        (b" " * 65537, "SMARTBI_RESULT_TOO_LARGE"),
    ],
    ids=[
        "invalid-utf8",
        "bom",
        "truncated",
        "array",
        "duplicate-top",
        "duplicate-extra",
        "nan",
        "infinity",
        "surrogate",
        "depth-33",
        "depth-30000",
        "oversized",
    ],
)
def test_malformed_and_bounded_inputs_have_safe_failures(
    tmp_path: Path, raw: bytes, code: str
) -> None:
    assert _normalize(tmp_path / "output.csv", raw) == SafeExtractionFailure(code, False)


def test_depth_limit_applies_to_ignored_additive_fields(tmp_path: Path) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    payload["extra"] = json.loads("[" * 32 + "0" + "]" * 32)
    assert _normalize(output, payload) == SafeExtractionFailure("SMARTBI_MALFORMED_RESULT", False)


@pytest.mark.parametrize("control", ["\x00", "\x1b", "\n", "\u0085", "\u2028", "\u2029"])
@pytest.mark.parametrize("location", ["key", "object-value", "array-value"])
def test_all_decoded_json_strings_reject_controls_without_payload_leak(
    tmp_path: Path, control: str, location: str
) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    contaminated = f"synthetic-private{control}value"
    if location == "key":
        payload["extra"] = {contaminated: "safe"}
    elif location == "object-value":
        payload["extra"] = {"safe": contaminated}
    else:
        payload["extra"] = ["safe", contaminated]

    failure = _normalize(output, payload)

    assert failure == SafeExtractionFailure("SMARTBI_MALFORMED_RESULT", False)
    assert "synthetic-private" not in repr(failure)


def test_nested_additive_json_strings_remain_accepted_when_control_free(tmp_path: Path) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    payload["extra"] = {"futureField": ["safe value", {"说明": "兼容"}]}

    assert not isinstance(_normalize(output, payload), SafeExtractionFailure)


@pytest.mark.parametrize("value", [None, True, [], "", "other.csv", "synthetic-private-output"])
def test_output_identity_requires_exact_expected_path(tmp_path: Path, value: object) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    payload["data"]["outputPath"] = value
    code = "SMARTBI_OUTPUT_IDENTITY_MISMATCH" if type(value) is str else "SMARTBI_SCHEMA_ERROR"
    failure = _normalize(output, payload)
    assert failure == SafeExtractionFailure(code, False)
    assert "synthetic-private-output" not in repr(failure)
    assert str(output) not in repr(failure)


def test_equivalent_path_alias_is_not_the_held_output_identity(tmp_path: Path) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    payload["data"]["outputPath"] = str(tmp_path) + "/sub/../output.csv"
    assert _normalize(output, payload) == SafeExtractionFailure(
        "SMARTBI_OUTPUT_IDENTITY_MISMATCH", False
    )


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"exit_code": 1}, "SMARTBI_CONTRADICTORY_RESULT"),
        ({"exit_code": None}, "SMARTBI_CONTRADICTORY_RESULT"),
        ({"status": ProcessStatus.NONZERO_EXIT, "exit_code": 1}, "SMARTBI_CONTRADICTORY_RESULT"),
        ({"timed_out": True}, "SMARTBI_CONTRADICTORY_RESULT"),
        ({"cleanup_failed": True}, "SMARTBI_CONTRADICTORY_RESULT"),
        ({"output_file_observed": False}, "SMARTBI_OUTPUT_FILE_MISSING"),
    ],
)
def test_success_cannot_override_process_evidence(
    tmp_path: Path, changes: dict[str, object], code: str
) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    outcome = replace(_outcome(payload), **changes)
    assert _normalize(output, payload, outcome=outcome) == SafeExtractionFailure(code, False)


@pytest.mark.parametrize(
    "section,expiry,code",
    [
        ("tool", TOOL_EXPIRY, "SMARTBI_TOOL_HEALTH_INVALID"),
        ("credential", CREDENTIAL_EXPIRY, "SMARTBI_CREDENTIAL_HEALTH_INVALID"),
    ],
)
@pytest.mark.parametrize("value", [None, True, "2030-01-01T00:00:00Z", "2026-11-12T12:00:00"])
def test_reported_expiry_must_exactly_agree(
    tmp_path: Path, section: str, expiry: datetime, code: str, value: object
) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    payload[section] = {"expiresAt": value}
    assert _normalize(output, payload) == SafeExtractionFailure(code, False)
    payload[section]["expiresAt"] = expiry.isoformat().replace("+00:00", "Z")
    assert not isinstance(_normalize(output, payload), SafeExtractionFailure)


@pytest.mark.parametrize(
    "field,code",
    [
        ("tool_expires_at", "SMARTBI_TOOL_EXPIRED"),
        ("credential_expires_at", "SMARTBI_CREDENTIAL_EXPIRED"),
    ],
)
def test_managed_expiry_policy_uses_attested_timestamps(
    tmp_path: Path, field: str, code: str
) -> None:
    output = tmp_path / "output.csv"
    assert _normalize(output, _payload(output), **{field: NOW}) == SafeExtractionFailure(
        code, False
    )


def test_native_version_is_ignored_in_favor_of_held_artifact(tmp_path: Path) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    payload["tool"] = {"version": "synthetic-untrusted-version"}
    result = _normalize(output, payload)
    assert result.artifact.reported_version == "SmartBI 2099.7-preview"


def test_caller_byte_limit_is_enforced(tmp_path: Path) -> None:
    output = tmp_path / "output.csv"
    assert _normalize(output, _payload(output), max_result_bytes=10) == SafeExtractionFailure(
        "SMARTBI_RESULT_TOO_LARGE", False
    )


@pytest.mark.parametrize("section", ["tool", "credential"])
def test_optional_health_cannot_hide_contradictory_error(tmp_path: Path, section: str) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    payload[section] = {"error": "synthetic private diagnostic"}
    assert _normalize(output, payload) == SafeExtractionFailure(
        "SMARTBI_CONTRADICTORY_RESULT", False
    )


def test_exact_native_expiry_preserves_fractional_attested_timestamp(tmp_path: Path) -> None:
    output = tmp_path / "output.csv"
    expiry = TOOL_EXPIRY.replace(microsecond=123456)
    payload = _payload(output)
    payload["tool"] = {"expiresAt": expiry.isoformat().replace("+00:00", "Z")}
    result = _normalize(output, payload, tool_expires_at=expiry)
    assert not isinstance(result, SafeExtractionFailure)
    assert result.tool_expires_at == expiry
    payload["tool"]["expiresAt"] = TOOL_EXPIRY.isoformat().replace("+00:00", "Z")
    assert _normalize(output, payload, tool_expires_at=expiry) == SafeExtractionFailure(
        "SMARTBI_TOOL_HEALTH_INVALID", False
    )


def test_additive_numeric_overflow_is_not_valid_json_evidence(tmp_path: Path) -> None:
    output = tmp_path / "output.csv"
    raw = json.dumps(_payload(output)).encode()
    raw = raw[:-1] + b',"extra":1e1000}'
    assert _normalize(output, raw) == SafeExtractionFailure("SMARTBI_MALFORMED_RESULT", False)


def test_json_depth_scan_ignores_escaped_string_content(tmp_path: Path) -> None:
    output = tmp_path / "output.csv"
    payload = _payload(output)
    payload["extra"] = '\\"' + "[{}]" * 100
    assert not isinstance(_normalize(output, payload), SafeExtractionFailure)


@pytest.mark.parametrize("observed", [False, True])
def test_transient_failure_with_output_cannot_authorize_blind_retry(
    tmp_path: Path, observed: bool
) -> None:
    outcome = replace(
        _outcome(b"source unavailable"),
        status=ProcessStatus.NONZERO_EXIT,
        exit_code=1,
        output_file_observed=observed,
    )
    assert _normalize(tmp_path / "output.csv", b"", outcome=outcome) == SafeExtractionFailure(
        "SMARTBI_SOURCE_UNAVAILABLE", not observed
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"reported_version": "x" * 257},
        {"reported_version": "v\nforged"},
        {"capability_profile_id": "synthetic-private-account"},
        {"capability_profile_sha256": "wrong"},
        {"executable_sha256": "wrong"},
    ],
)
def test_invalid_supplied_artifact_evidence_fails_safely(
    tmp_path: Path, changes: dict[str, str]
) -> None:
    output = tmp_path / "output.csv"
    assert _normalize(
        output, _payload(output), artifact=replace(ARTIFACT, **changes)
    ) == SafeExtractionFailure("SMARTBI_ARTIFACT_INVALID", False)


@pytest.mark.parametrize(
    "changes",
    [
        {"returned_rows": True},
        {"total_rows": "7"},
        {"returned_rows": -1},
        {"returned_rows": MAX_AUTHORITATIVE_ROW_COUNT + 1},
        {"total_rows": MAX_AUTHORITATIVE_ROW_COUNT + 1},
        {"total_rows": 8},
        {"tool_expires_at": datetime(2026, 10, 13)},
        {"artifact": replace(ARTIFACT, reported_version="v\nforged")},
    ],
)
def test_normalized_value_cannot_bypass_boundary_invariants(
    tmp_path: Path, changes: dict[str, object]
) -> None:
    output = tmp_path / "output.csv"
    result = _normalize(output, _payload(output))
    with pytest.raises((TypeError, ValueError)) as error:
        replace(result, **changes)
    assert str(output) not in str(error.value)
