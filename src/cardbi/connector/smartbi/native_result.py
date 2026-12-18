"""Pure normalization for the closed synthetic native-ok-data-meta-v1 contract.

The caller owns the exclusive output and holds its identity throughout parsing.
This boundary compares its exact name without resolving aliases or opening paths.
CSV byte/row reconciliation belongs to the separate canonicalization boundary.
"""

from dataclasses import dataclass, field
from datetime import datetime
import json
from pathlib import Path
import re
from typing import Final, Never
import unicodedata

from cardbi.connector.smartbi.artifact import SmartBiArtifactEvidence
from cardbi.connector.smartbi.result import (
    SafeExtractionFailure,
    _classify_process_failure,
    _failure,
    _require_utc_datetime,
    _strict_nonnegative_integer,
    _unique_object,
    _valid_observed_version,
)
from cardbi.connector.smartbi.runner import ProcessOutcome, ProcessStatus
from cardbi.contracts import BatchIdentity

_RESULT_CONTRACT = "native-ok-data-meta-v1"
_MAX_DEPTH = 32
# CardBI event and operational count boundaries use signed BIGINT-safe values.
_MAX_AUTHORITATIVE_ROW_COUNT: Final = 9_223_372_036_854_775_807
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_NATIVE_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)\Z")


@dataclass(frozen=True, slots=True)
class NormalizedExtractionResult:
    """Validated counts and attested evidence; contains no output or diagnostics."""

    batch_identity: BatchIdentity = field(repr=False)
    returned_rows: int
    total_rows: int
    artifact: SmartBiArtifactEvidence = field(repr=False)
    tool_expires_at: datetime
    credential_expires_at: datetime

    def __post_init__(self) -> None:
        if type(self.batch_identity) is not BatchIdentity:
            raise TypeError("batch_identity must be a BatchIdentity")
        if (
            _authoritative_row_count(self.returned_rows) is None
            or _authoritative_row_count(self.total_rows) is None
            or self.returned_rows != self.total_rows
        ):
            raise ValueError("row counts must be exact, bounded, nonnegative and equal")
        if not _valid_artifact(self.artifact):
            raise ValueError("artifact evidence invalid")
        _require_utc_datetime("tool_expires_at", self.tool_expires_at)
        _require_utc_datetime("credential_expires_at", self.credential_expires_at)


@dataclass(frozen=True, slots=True)
class NormalizedProbeResult:
    """Partial observations cannot satisfy the managed publication boundary."""

    returned_rows: int
    total_rows: int


@dataclass(frozen=True, slots=True)
class NativeOutputCounts:
    """Pure output observations, without formal health or publication evidence."""

    returned_rows: int
    total_rows: int


def parse_native_output_counts(
    payload: bytes, expected_output: Path, *, max_result_bytes: int = 65_536
) -> NativeOutputCounts | SafeExtractionFailure:
    """Validate the bounded native JSON/count/path projection without expiry fiction."""
    if type(max_result_bytes) is not int or max_result_bytes <= 0:
        raise ValueError("max_result_bytes must be a positive integer")
    if not isinstance(expected_output, Path) or not expected_output.is_absolute():
        return _failure("SMARTBI_OUTPUT_IDENTITY_MISMATCH")
    if len(payload) > max_result_bytes:
        return _failure("SMARTBI_RESULT_TOO_LARGE")
    parsed = _parse_json(payload)
    if isinstance(parsed, SafeExtractionFailure):
        return parsed
    return _project_output_counts(parsed, expected_output)


def _project_output_counts(
    parsed: object, expected_output: Path, probe_limit: int | None = None
) -> NativeOutputCounts | SafeExtractionFailure:
    if type(parsed) is not dict or parsed.get("ok") is not True:
        return _failure("SMARTBI_SCHEMA_ERROR")
    data, meta = parsed.get("data"), parsed.get("meta")
    if type(data) is not dict or type(meta) is not dict:
        return _failure("SMARTBI_SCHEMA_ERROR")
    if any(_contradicts_success(section) for section in (parsed, data, meta)):
        return _failure("SMARTBI_CONTRADICTORY_RESULT")
    output = data.get("outputPath")
    returned_rows = _strict_nonnegative_integer(data.get("rowCount"))
    total_rows = _strict_nonnegative_integer(meta.get("totalRows"))
    if type(output) is not str or returned_rows is None or total_rows is None:
        return _failure("SMARTBI_SCHEMA_ERROR")
    if returned_rows > _MAX_AUTHORITATIVE_ROW_COUNT or total_rows > _MAX_AUTHORITATIVE_ROW_COUNT:
        return _failure("SMARTBI_ROW_COUNT_OUT_OF_RANGE")
    if output != str(expected_output):
        return _failure("SMARTBI_OUTPUT_IDENTITY_MISMATCH")
    if (probe_limit is None and returned_rows != total_rows) or (
        probe_limit is not None and not returned_rows <= min(total_rows, probe_limit)
    ):
        return _failure("SMARTBI_ROW_COUNT_MISMATCH")
    return NativeOutputCounts(returned_rows, total_rows)


def normalize_probe_result(
    outcome: ProcessOutcome,
    expected_batch: BatchIdentity,
    expected_output: Path,
    *,
    limit: int,
    artifact: SmartBiArtifactEvidence,
    tool_expires_at: datetime,
    credential_expires_at: datetime,
    result_contract: str,
    now: datetime,
) -> NormalizedProbeResult | SafeExtractionFailure:
    if type(limit) is not int or not 1 <= limit <= 1000:
        return _failure("SMARTBI_PROBE_LIMIT_INVALID")
    result = _normalize_native_result(
        outcome,
        expected_batch,
        expected_output,
        artifact=artifact,
        tool_expires_at=tool_expires_at,
        credential_expires_at=credential_expires_at,
        result_contract=result_contract,
        now=now,
        probe_limit=limit,
    )
    assert isinstance(result, (NormalizedProbeResult, SafeExtractionFailure))
    return result


def normalize_native_result(
    outcome: ProcessOutcome,
    expected_batch: BatchIdentity,
    expected_output: Path,
    *,
    artifact: SmartBiArtifactEvidence,
    tool_expires_at: datetime,
    credential_expires_at: datetime,
    result_contract: str,
    now: datetime,
    max_result_bytes: int = 65_536,
) -> NormalizedExtractionResult | SafeExtractionFailure:
    result = _normalize_native_result(
        outcome,
        expected_batch,
        expected_output,
        artifact=artifact,
        tool_expires_at=tool_expires_at,
        credential_expires_at=credential_expires_at,
        result_contract=result_contract,
        now=now,
        max_result_bytes=max_result_bytes,
    )
    assert isinstance(result, (NormalizedExtractionResult, SafeExtractionFailure))
    return result


def _normalize_native_result(
    outcome: ProcessOutcome,
    expected_batch: BatchIdentity,
    expected_output: Path,
    *,
    artifact: SmartBiArtifactEvidence,
    tool_expires_at: datetime,
    credential_expires_at: datetime,
    result_contract: str,
    now: datetime,
    max_result_bytes: int = 65_536,
    probe_limit: int | None = None,
) -> NormalizedExtractionResult | NormalizedProbeResult | SafeExtractionFailure:
    """Select solely by the closed contract, then project required native fields."""
    if type(result_contract) is not str or result_contract != _RESULT_CONTRACT:
        return _failure("SMARTBI_RESULT_CONTRACT_UNSUPPORTED")
    if type(outcome) is not ProcessOutcome or type(expected_batch) is not BatchIdentity:
        raise TypeError("native result inputs invalid")
    if not isinstance(expected_output, Path) or not expected_output.is_absolute():
        return _failure("SMARTBI_OUTPUT_IDENTITY_MISMATCH")
    if type(max_result_bytes) is not int or max_result_bytes <= 0:
        raise ValueError("max_result_bytes must be a positive integer")
    _require_utc_datetime("now", now)
    _require_utc_datetime("tool_expires_at", tool_expires_at)
    _require_utc_datetime("credential_expires_at", credential_expires_at)
    if not _valid_artifact(artifact):
        return _failure("SMARTBI_ARTIFACT_INVALID")
    if len(outcome.stdout) + len(outcome.stderr) > max_result_bytes:
        return _failure("SMARTBI_RESULT_TOO_LARGE")

    parsed = _parse_json(outcome.stdout)
    if (
        isinstance(parsed, dict)
        and parsed.get("ok") is True
        and (
            outcome.status is not ProcessStatus.SUCCEEDED
            or type(outcome.exit_code) is not int
            or outcome.exit_code != 0
            or outcome.timed_out
            or outcome.cleanup_failed
        )
    ):
        return _failure("SMARTBI_CONTRADICTORY_RESULT")
    process_failure = _classify_process_failure(outcome)
    if process_failure is not None:
        return _failure(
            process_failure.code,
            retryable=process_failure.retryable and not outcome.output_file_observed,
        )
    if (
        outcome.status is not ProcessStatus.SUCCEEDED
        or type(outcome.exit_code) is not int
        or outcome.exit_code != 0
        or outcome.timed_out
        or outcome.cleanup_failed
    ):
        return _failure("SMARTBI_CONTRADICTORY_RESULT")
    if not outcome.output_file_observed:
        return _failure("SMARTBI_OUTPUT_FILE_MISSING")
    if isinstance(parsed, SafeExtractionFailure):
        return parsed
    counts = _project_output_counts(parsed, expected_output, probe_limit)
    if isinstance(counts, SafeExtractionFailure):
        return counts
    assert isinstance(parsed, dict)
    returned_rows, total_rows = counts.returned_rows, counts.total_rows
    for section_name, expected_expiry, code in (
        ("tool", tool_expires_at, "SMARTBI_TOOL_HEALTH_INVALID"),
        ("credential", credential_expires_at, "SMARTBI_CREDENTIAL_HEALTH_INVALID"),
    ):
        if section_name in parsed:
            section = parsed[section_name]
            if type(section) is not dict:
                return _failure(code)
            if _contradicts_success(section):
                return _failure("SMARTBI_CONTRADICTORY_RESULT")
            if "expiresAt" in section and _native_expiry(section["expiresAt"]) != expected_expiry:
                return _failure(code)
    if tool_expires_at <= now:
        return _failure("SMARTBI_TOOL_EXPIRED")
    if credential_expires_at <= now:
        return _failure("SMARTBI_CREDENTIAL_EXPIRED")
    if probe_limit is not None:
        return NormalizedProbeResult(returned_rows, total_rows)
    return NormalizedExtractionResult(
        expected_batch,
        returned_rows,
        total_rows,
        artifact,
        tool_expires_at,
        credential_expires_at,
    )


def _valid_artifact(value: object) -> bool:
    return (
        type(value) is SmartBiArtifactEvidence
        and type(value.executable_sha256) is str
        and _SHA256.fullmatch(value.executable_sha256) is not None
        and _valid_observed_version(value.reported_version)
        and type(value.capability_profile_id) is str
        and value.capability_profile_id == "smartbi-native-query-v1"
        and type(value.capability_profile_sha256) is str
        and _SHA256.fullmatch(value.capability_profile_sha256) is not None
    )


def _authoritative_row_count(value: object) -> int | None:
    parsed = _strict_nonnegative_integer(value)
    return parsed if parsed is not None and parsed <= _MAX_AUTHORITATIVE_ROW_COUNT else None


def _contradicts_success(section: dict[str, object]) -> bool:
    return (
        ("ok" in section and section["ok"] is not True)
        or ("status" in section and section["status"] != "success")
        or ("error" in section and section["error"] is not None)
        or ("errors" in section and section["errors"] != [])
    )


def _reject_constant(_value: str) -> Never:
    raise ValueError("non-JSON number")


def _native_expiry(value: object) -> datetime | None:
    if type(value) is not str or _NATIVE_UTC.fullmatch(value) is None:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _check_depth(text: str) -> None:
    """Bound nesting before json.loads allocates recursively, respecting strings."""
    depth = 0
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "{[":
            depth += 1
            if depth > _MAX_DEPTH:
                raise ValueError("JSON depth exceeded")
        elif char in "}]":
            depth -= 1


def _parse_json(payload: bytes) -> object:
    try:
        text = payload.decode("utf-8", errors="strict")
    except UnicodeError:
        return _failure("SMARTBI_RESULT_ENCODING_INVALID")
    try:
        _check_depth(text)
        parsed = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
        _validate_json_strings(parsed)
        # Retain a strict encoding check as defense against invalid decoded scalar values.
        json.dumps(parsed, ensure_ascii=False, allow_nan=False).encode("utf-8", errors="strict")
    except ValueError, RecursionError, UnicodeError:
        return _failure("SMARTBI_MALFORMED_RESULT")
    return parsed


def _validate_json_strings(value: object) -> None:
    """Reject controls and separators in every decoded key and string value."""
    if type(value) is str:
        if any(
            unicodedata.category(char).startswith("C") or unicodedata.category(char) in {"Zl", "Zp"}
            for char in value
        ):
            raise ValueError("unsafe JSON string")
        return
    if type(value) is dict:
        for key, item in value.items():
            _validate_json_strings(key)
            _validate_json_strings(item)
        return
    if type(value) is list:
        for item in value:
            _validate_json_strings(item)


class SmartBiNativeResultAdapter:
    """Named pure adapter boundary; no executable or version-based strategy lookup."""

    normalize = staticmethod(normalize_native_result)
