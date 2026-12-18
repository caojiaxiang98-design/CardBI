"""Closed parsing and safe classification for bounded SmartBI CLI outcomes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
import json
import re
import unicodedata
from typing import TYPE_CHECKING, Final, TypeAlias

from cardbi.contracts import BatchIdentity

if TYPE_CHECKING:
    from cardbi.connector.smartbi.runner import ProcessOutcome


_SCHEMA_VERSION: Final = "cardbi.smartbi-cli-result.v1"
_TOOL_NAME: Final = "smartbiaic"
_SAFE_CODE = re.compile(r"[A-Z][A-Z0-9_]*\Z")
_CANONICAL_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")
_TOP_LEVEL_FIELDS: Final = frozenset(
    {"schemaVersion", "status", "batch", "rows", "tool", "credential"}
)
_BATCH_FIELDS: Final = frozenset({"sourceResourceId", "institutionId", "businessDate"})
_ROW_FIELDS: Final = frozenset({"rowCount", "totalRows"})
_TOOL_FIELDS: Final = frozenset({"name", "version", "expiresAt"})
_CREDENTIAL_FIELDS: Final = frozenset({"expiresAt"})


@dataclass(frozen=True, slots=True)
class SmartBiToolHealth:
    """Validated tool and credential health from the v1 result envelope."""

    tool_name: str
    tool_version: str
    tool_expires_at: datetime
    credential_expires_at: datetime

    def __post_init__(self) -> None:
        if type(self.tool_name) is not str or self.tool_name != _TOOL_NAME:
            raise ValueError("tool_name must identify the supported SmartBI CLI")
        if not _valid_observed_version(self.tool_version):
            raise ValueError("tool_version must be bounded control-free UTF-8 text")
        _require_utc_datetime("tool_expires_at", self.tool_expires_at)
        _require_utc_datetime("credential_expires_at", self.credential_expires_at)


@dataclass(frozen=True, slots=True)
class SmartBiCliResult:
    """A successful, complete result for exactly one expected batch."""

    batch_identity: BatchIdentity
    row_count: int
    total_rows: int
    health: SmartBiToolHealth

    def __post_init__(self) -> None:
        if type(self.batch_identity) is not BatchIdentity:
            raise TypeError("batch_identity must be a BatchIdentity")
        if type(self.row_count) is not int or type(self.total_rows) is not int:
            raise TypeError("row counts must be integers")
        if self.row_count < 0 or self.total_rows < 0:
            raise ValueError("row counts must be nonnegative")
        if self.row_count != self.total_rows:
            raise ValueError("row counts must be equal")
        if type(self.health) is not SmartBiToolHealth:
            raise TypeError("health must be a SmartBiToolHealth")


@dataclass(frozen=True, slots=True)
class SafeExtractionFailure:
    """A path-, identifier-, and diagnostic-free extraction failure."""

    code: str
    retryable: bool

    def __post_init__(self) -> None:
        if type(self.code) is not str:
            raise TypeError("code must be an exact string")
        if _SAFE_CODE.fullmatch(self.code) is None:
            raise ValueError("code must be a safe uppercase identifier")
        if type(self.retryable) is not bool:
            raise TypeError("retryable must be a boolean")


ParsedOutcome: TypeAlias = SmartBiCliResult


def classify_process_outcome(
    outcome: ProcessOutcome,
    expected_batch: BatchIdentity,
    *,
    now: datetime,
    max_result_bytes: int = 65_536,
) -> ParsedOutcome | SafeExtractionFailure:
    """Parse a successful v1 envelope or return only a stable safe failure."""
    from cardbi.connector.smartbi.runner import ProcessOutcome, ProcessStatus

    if not isinstance(outcome, ProcessOutcome):
        raise TypeError("outcome must be a ProcessOutcome")
    if not isinstance(expected_batch, BatchIdentity):
        raise TypeError("expected_batch must be a BatchIdentity")
    if not isinstance(now, datetime):
        raise TypeError("now must be a datetime")
    if now.tzinfo is None or now.utcoffset() != timedelta(0):
        raise ValueError("now must be UTC-aware")
    if type(max_result_bytes) is not int or max_result_bytes <= 0:
        raise ValueError("max_result_bytes must be a positive integer")

    if (
        outcome.status is ProcessStatus.NONZERO_EXIT
        and len(outcome.stdout) <= max_result_bytes
        and _declares_success(outcome.stdout)
    ):
        return _failure("SMARTBI_CONTRADICTORY_RESULT")
    if (
        outcome.status is ProcessStatus.NONZERO_EXIT
        and len(outcome.stdout) + len(outcome.stderr) > max_result_bytes
    ):
        return _failure("SMARTBI_RESULT_TOO_LARGE")

    process_failure = _classify_process_failure(outcome)
    if process_failure is not None:
        return process_failure
    if (
        outcome.status is not ProcessStatus.SUCCEEDED
        or outcome.exit_code != 0
        or outcome.timed_out
        or outcome.cleanup_failed
    ):
        return _failure("SMARTBI_CONTRADICTORY_RESULT")
    if not outcome.output_file_observed:
        return _failure("SMARTBI_OUTPUT_FILE_MISSING")
    if len(outcome.stdout) > max_result_bytes:
        return _failure("SMARTBI_RESULT_TOO_LARGE")

    try:
        text = outcome.stdout.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return _failure("SMARTBI_RESULT_ENCODING_INVALID")
    try:
        raw = json.loads(text, object_pairs_hook=_unique_object)
    except json.JSONDecodeError, RecursionError, ValueError:
        return _failure("SMARTBI_MALFORMED_RESULT")
    parsed = validate_result_envelope(raw, expected_batch)
    if isinstance(parsed, SafeExtractionFailure):
        return parsed
    if parsed.health.tool_expires_at <= now:
        return _failure("SMARTBI_TOOL_EXPIRED")
    if parsed.health.credential_expires_at <= now:
        return _failure("SMARTBI_CREDENTIAL_EXPIRED")
    return parsed


def validate_result_envelope(
    raw: object, expected_batch: BatchIdentity
) -> SmartBiCliResult | SafeExtractionFailure:
    """Replay historical synthetic V1 evidence without wall-clock expiry policy.

    Native acquisition must use the closed native result adapter instead.
    """
    if not isinstance(expected_batch, BatchIdentity):
        raise TypeError("expected_batch must be a BatchIdentity")
    if not isinstance(raw, dict) or frozenset(raw) != _TOP_LEVEL_FIELDS:
        return _failure("SMARTBI_SCHEMA_ERROR")
    if raw["schemaVersion"] != _SCHEMA_VERSION or raw["status"] != "success":
        return _failure("SMARTBI_SCHEMA_ERROR")

    batch = _exact_object(raw["batch"], _BATCH_FIELDS)
    rows = _exact_object(raw["rows"], _ROW_FIELDS)
    tool = _exact_object(raw["tool"], _TOOL_FIELDS)
    credential = _exact_object(raw["credential"], _CREDENTIAL_FIELDS)
    if batch is None or rows is None or tool is None or credential is None:
        return _failure("SMARTBI_SCHEMA_ERROR")

    parsed_batch = _parse_batch(batch)
    if parsed_batch is None:
        return _failure("SMARTBI_SCHEMA_ERROR")
    if parsed_batch != expected_batch:
        return _failure("SMARTBI_BATCH_MISMATCH")

    row_count = _strict_nonnegative_integer(rows["rowCount"])
    total_rows = _strict_nonnegative_integer(rows["totalRows"])
    if row_count is None or total_rows is None:
        return _failure("SMARTBI_SCHEMA_ERROR")
    if row_count != total_rows:
        return _failure("SMARTBI_ROW_COUNT_MISMATCH")

    tool_version = tool["version"]
    if (
        tool["name"] != _TOOL_NAME
        or type(tool_version) is not str
        or not _valid_observed_version(tool_version)
    ):
        return _failure("SMARTBI_TOOL_UNSUPPORTED")
    tool_expiry = _parse_utc(tool["expiresAt"])
    if tool_expiry is None:
        return _failure("SMARTBI_TOOL_HEALTH_INVALID")
    credential_expiry = _parse_utc(credential["expiresAt"])
    if credential_expiry is None:
        return _failure("SMARTBI_CREDENTIAL_HEALTH_INVALID")

    health = SmartBiToolHealth(
        tool_name=_TOOL_NAME,
        tool_version=tool_version,
        tool_expires_at=tool_expiry,
        credential_expires_at=credential_expiry,
    )
    return SmartBiCliResult(expected_batch, row_count, total_rows, health)


def _classify_process_failure(outcome: ProcessOutcome) -> SafeExtractionFailure | None:
    from cardbi.connector.smartbi.runner import ProcessStatus

    if outcome.status is ProcessStatus.TIMED_OUT:
        return _failure("SMARTBI_TIMEOUT", retryable=True)
    if outcome.status is ProcessStatus.CANCELLED:
        return _failure("SMARTBI_CANCELLED")
    fixed = {
        ProcessStatus.NOT_FOUND: "SMARTBI_TOOL_NOT_FOUND",
        ProcessStatus.LAUNCH_FAILED: "SMARTBI_LAUNCH_FAILED",
        ProcessStatus.UNTRUSTED_HOME: "SMARTBI_UNTRUSTED_HOME",
        ProcessStatus.UNTRUSTED_EXECUTABLE: "SMARTBI_ARTIFACT_INVALID",
        ProcessStatus.CLEANUP_FAILED: "SMARTBI_CLEANUP_FAILED",
    }
    if outcome.status in fixed:
        return _failure(fixed[outcome.status])
    if outcome.status is not ProcessStatus.NONZERO_EXIT:
        return None
    diagnostic = b"\n".join((outcome.stderr, outcome.stdout)).lower()
    signatures = (
        (
            (b"authentication failed", b"invalid credential"),
            "SMARTBI_AUTHENTICATION_FAILED",
            False,
        ),
        (
            (b"permission denied", b"access denied", b"forbidden"),
            "SMARTBI_PERMISSION_DENIED",
            False,
        ),
        ((b"connection reset",), "SMARTBI_CONNECTION_RESET", True),
        ((b"service unavailable", b"source unavailable"), "SMARTBI_SOURCE_UNAVAILABLE", True),
        ((b"request timed out", b"connection timed out"), "SMARTBI_TIMEOUT", True),
        ((b"schema mismatch", b"unknown column"), "SMARTBI_SCHEMA_ERROR", False),
    )
    for needles, code, retryable in signatures:
        if any(_contains_phrase(diagnostic, needle) for needle in needles):
            return _failure(code, retryable=retryable)
    if diagnostic:
        return _failure("SMARTBI_UNCLASSIFIED_FAILURE")
    return None


def _declares_success(payload: bytes) -> bool:
    try:
        raw = json.loads(payload.decode("utf-8", errors="strict"))
    except UnicodeDecodeError, json.JSONDecodeError, RecursionError:
        return False
    return (
        isinstance(raw, dict)
        and raw.get("schemaVersion") == _SCHEMA_VERSION
        and raw.get("status") == "success"
    )


def _contains_phrase(diagnostic: bytes, phrase: bytes) -> bool:
    pattern = rb"(?<![a-z0-9])" + re.escape(phrase) + rb"(?![a-z0-9])"
    return re.search(pattern, diagnostic) is not None


def _failure(code: str, *, retryable: bool = False) -> SafeExtractionFailure:
    return SafeExtractionFailure(code, retryable)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _exact_object(value: object, fields: frozenset[str]) -> dict[str, object] | None:
    if not isinstance(value, dict) or frozenset(value) != fields:
        return None
    return value


def _parse_batch(raw: dict[str, object]) -> BatchIdentity | None:
    resource = raw["sourceResourceId"]
    institution = raw["institutionId"]
    business_date = raw["businessDate"]
    if (
        not isinstance(resource, str)
        or not resource
        or not isinstance(institution, str)
        or not institution
    ):
        return None
    if not isinstance(business_date, str):
        return None
    try:
        parsed_date = date.fromisoformat(business_date)
    except ValueError:
        return None
    if parsed_date.isoformat() != business_date:
        return None
    return BatchIdentity(resource, institution, parsed_date)


def _strict_nonnegative_integer(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _parse_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or _CANONICAL_UTC.fullmatch(value) is None:
        return None
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        return None
    return parsed.astimezone(UTC)


def _require_utc_datetime(field_name: str, value: object) -> None:
    if type(value) is not datetime:
        raise TypeError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError(f"{field_name} must be UTC-aware")


def _valid_observed_version(value: object) -> bool:
    """Validate opaque audit text; never infer release or capability semantics."""
    if type(value) is not str or not value or value != value.strip():
        return False
    try:
        if len(value.encode("utf-8", errors="strict")) > 256:
            return False
    except UnicodeError:
        return False
    return not any(
        unicodedata.category(char).startswith("C") or unicodedata.category(char) in {"Zl", "Zp"}
        for char in value
    )
