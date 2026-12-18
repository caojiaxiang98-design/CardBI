"""Allowlist-only SmartBI extraction, health, and alert events."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
import re
from typing import Final, Self

from cardbi.connector.smartbi.artifact import SmartBiArtifactEvidence
from cardbi.connector.smartbi.result import (
    SafeExtractionFailure,
    SmartBiToolHealth,
    _valid_observed_version,
)
from cardbi.observability.safe_events import InstitutionAlias, SourceAlias


_MAX_EVENT_INTEGER: Final = 9_223_372_036_854_775_807
_NEAR_EXPIRY: Final = timedelta(days=7)
_STALE_CHECKPOINT: Final = timedelta(hours=36)
_DISK_LOW_PERCENT: Final = 10
_REPEATED_TRANSIENT_FAILURES: Final = 3
_SHA256: Final = re.compile(r"[0-9a-f]{64}\Z")
_PRIVATE_VERSION_TEXT: Final = re.compile(
    r"(?i)(?:[\\/]|--|"
    r"\b(?:access token|api key|session cookie|authorization code|"
    r"transaction id|order id|account key)\b\s*[:=]|"
    r"\b(?:CARDBI_)?SYNTHETIC_CREDENTIAL(?:_[0-9]+)?\b|"
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|\bBearer\s+\S+|\d{12,19})"
)
_VERSION_ASSIGNMENT: Final = re.compile(
    r"(?<![A-Za-z0-9_-])(?P<name>[A-Za-z][A-Za-z0-9_-]*)\s*[:=]"
)
_SENSITIVE_ASSIGNMENT_SEGMENTS: Final = frozenset(
    {
        "credential",
        "credentials",
        "passphrase",
        "passwd",
        "password",
        "pwd",
        "secret",
        "secrets",
        "token",
        "tokens",
    }
)
_SENSITIVE_ASSIGNMENT_NAMES: Final = frozenset(
    {
        "accesskey",
        "accesstoken",
        "accountkey",
        "apikey",
        "authorizationcode",
        "bearertoken",
        "clientsecret",
        "clienttoken",
        "idtoken",
        "orderid",
        "privatekey",
        "refreshtoken",
        "secretkey",
        "sessioncookie",
        "sessionkey",
        "stderr",
        "stdout",
        "transactionid",
        "username",
    }
)
_ULID_PATTERN: Final = re.compile(r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")


class _ClosedTextEnum(StrEnum):
    @classmethod
    def _missing_(cls, value: object) -> None:
        raise ValueError(f"value must be a known {cls.__name__}") from None

    @classmethod
    def parse(cls, value: object) -> Self:
        """Parse an allowlisted value without echoing rejected text."""
        if type(value) is not str:
            raise TypeError("value must be a string")
        return cls(value)


class ExtractionState(_ClosedTextEnum):
    STARTED = "started"
    SUCCEEDED = "succeeded"
    RETRYING = "retrying"
    FAILED = "failed"


class ExtractionStage(_ClosedTextEnum):
    INVOCATION = "invocation"
    SOURCE_RESULT = "source_result"
    RAW_PACKAGE = "raw_package"
    CHECKPOINT = "checkpoint"


class HealthState(_ClosedTextEnum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"


class ExpiryState(_ClosedTextEnum):
    HEALTHY = "healthy"
    NEAR_EXPIRY = "near_expiry"
    EXPIRED = "expired"
    UNKNOWN = "unknown"


class DiskStatus(_ClosedTextEnum):
    HEALTHY = "healthy"
    LOW = "low"


class SmartBiErrorCode(_ClosedTextEnum):
    AUTHENTICATION_FAILED = "AUTHENTICATION_FAILED"
    SOURCE_SCHEMA_MISMATCH = "SOURCE_SCHEMA_MISMATCH"
    SOURCE_COUNT_MISMATCH = "SOURCE_COUNT_MISMATCH"
    TRANSIENT_FAILURE = "TRANSIENT_FAILURE"
    TOOL_EXPIRED = "TOOL_EXPIRED"
    CREDENTIAL_EXPIRED = "CREDENTIAL_EXPIRED"
    UNMAPPED_SOURCE_ERROR = "UNMAPPED_SOURCE_ERROR"


class AlertCode(_ClosedTextEnum):
    TOOL_EXPIRED = "TOOL_EXPIRED"
    CREDENTIAL_EXPIRED = "CREDENTIAL_EXPIRED"
    TOOL_NEAR_EXPIRY = "TOOL_NEAR_EXPIRY"
    CREDENTIAL_NEAR_EXPIRY = "CREDENTIAL_NEAR_EXPIRY"
    AUTHENTICATION_FAILURE = "AUTHENTICATION_FAILURE"
    SOURCE_SCHEMA_MISMATCH = "SOURCE_SCHEMA_MISMATCH"
    SOURCE_COUNT_MISMATCH = "SOURCE_COUNT_MISMATCH"
    MISSING_LAST_SUCCESS = "MISSING_LAST_SUCCESS"
    CHECKPOINT_STALE = "CHECKPOINT_STALE"
    DISK_LOW = "DISK_LOW"
    REPEATED_TRANSIENT_FAILURE = "REPEATED_TRANSIENT_FAILURE"


_ALERT_PRECEDENCE: Final = tuple(AlertCode)
_ERROR_CODE_MAP: Final = {
    "SMARTBI_AUTHENTICATION_FAILED": SmartBiErrorCode.AUTHENTICATION_FAILED,
    "SMARTBI_SCHEMA_ERROR": SmartBiErrorCode.SOURCE_SCHEMA_MISMATCH,
    "SMARTBI_ROW_COUNT_MISMATCH": SmartBiErrorCode.SOURCE_COUNT_MISMATCH,
    "SMARTBI_ROW_COUNT_OUT_OF_RANGE": SmartBiErrorCode.SOURCE_COUNT_MISMATCH,
    "SMARTBI_TIMEOUT": SmartBiErrorCode.TRANSIENT_FAILURE,
    "SMARTBI_CONNECTION_RESET": SmartBiErrorCode.TRANSIENT_FAILURE,
    "SMARTBI_SOURCE_UNAVAILABLE": SmartBiErrorCode.TRANSIENT_FAILURE,
    "SMARTBI_TOOL_EXPIRED": SmartBiErrorCode.TOOL_EXPIRED,
    "SMARTBI_CREDENTIAL_EXPIRED": SmartBiErrorCode.CREDENTIAL_EXPIRED,
}
_ERROR_ALERT_MAP: Final = {
    SmartBiErrorCode.AUTHENTICATION_FAILED: AlertCode.AUTHENTICATION_FAILURE,
    SmartBiErrorCode.SOURCE_SCHEMA_MISMATCH: AlertCode.SOURCE_SCHEMA_MISMATCH,
    SmartBiErrorCode.SOURCE_COUNT_MISMATCH: AlertCode.SOURCE_COUNT_MISMATCH,
    SmartBiErrorCode.TOOL_EXPIRED: AlertCode.TOOL_EXPIRED,
    SmartBiErrorCode.CREDENTIAL_EXPIRED: AlertCode.CREDENTIAL_EXPIRED,
}
_UNHEALTHY_ALERTS: Final = frozenset(
    {
        AlertCode.TOOL_EXPIRED,
        AlertCode.CREDENTIAL_EXPIRED,
        AlertCode.AUTHENTICATION_FAILURE,
        AlertCode.SOURCE_SCHEMA_MISMATCH,
        AlertCode.SOURCE_COUNT_MISMATCH,
        AlertCode.MISSING_LAST_SUCCESS,
    }
)


def map_smartbi_error(value: object) -> SmartBiErrorCode | None:
    """Map a safe result code through a closed table; never render unknown input."""
    if value is None:
        return None
    if type(value) is SmartBiErrorCode:
        return value
    if type(value) is SafeExtractionFailure:
        code = value.code
        if type(code) is not str:
            return SmartBiErrorCode.UNMAPPED_SOURCE_ERROR
    elif type(value) is str:
        code = value
    else:
        return SmartBiErrorCode.UNMAPPED_SOURCE_ERROR
    return _ERROR_CODE_MAP.get(code, SmartBiErrorCode.UNMAPPED_SOURCE_ERROR)


@dataclass(frozen=True, slots=True)
class SmartBiExtractionEvent:
    """Privacy-minimized aggregate event for one managed extraction stage."""

    run_id: str
    source_alias: SourceAlias
    institution_alias: InstitutionAlias
    business_date: date
    state: ExtractionState
    stage: ExtractionStage
    attempt: int
    duration_ms: int
    raw_row_count: int | None = None
    parsed_row_count: int | None = None
    accepted_count: int | None = None
    duplicate_count: int | None = None
    conflict_count: int | None = None
    quarantined_count: int | None = None
    safe_error_code: SmartBiErrorCode | None = None
    capability_profile_id: str | None = None
    capability_profile_sha256: str | None = None
    tool_version: str | None = None

    def __post_init__(self) -> None:
        _validate_common_identity(
            self.run_id, self.source_alias, self.institution_alias, self.business_date
        )
        _require_exact_enum("state", self.state, ExtractionState)
        _require_exact_enum("stage", self.stage, ExtractionStage)
        _validate_capability_binding(self.capability_profile_id, self.capability_profile_sha256)
        if self.tool_version is not None:
            _validate_event_version(self.tool_version)
        _validate_bounded_integer("attempt", self.attempt, minimum=1)
        _validate_bounded_integer("duration_ms", self.duration_ms)
        for name in (
            "raw_row_count",
            "parsed_row_count",
            "accepted_count",
            "duplicate_count",
            "conflict_count",
            "quarantined_count",
        ):
            value = getattr(self, name)
            if value is not None:
                _validate_bounded_integer(name, value)
        if self.safe_error_code is not None:
            _require_exact_enum("safe_error_code", self.safe_error_code, SmartBiErrorCode)
        if self.state in {ExtractionState.STARTED, ExtractionState.SUCCEEDED} and (
            self.safe_error_code is not None
        ):
            raise ValueError("state started or succeeded requires no safe_error_code")
        if self.state in {ExtractionState.FAILED, ExtractionState.RETRYING} and (
            self.safe_error_code is None
        ):
            raise ValueError("safe_error_code is required for failed or retrying state")

    @classmethod
    def from_failure(
        cls,
        *,
        run_id: str,
        source_alias: SourceAlias,
        institution_alias: InstitutionAlias,
        business_date: date,
        state: ExtractionState,
        stage: ExtractionStage,
        attempt: int,
        duration_ms: int,
        failure: object,
        artifact: SmartBiArtifactEvidence | None = None,
    ) -> "SmartBiExtractionEvent":
        """Build a failure event without serializing the supplied failure object."""
        if artifact is not None and type(artifact) is not SmartBiArtifactEvidence:
            raise TypeError("artifact must be SmartBiArtifactEvidence or None")
        return cls(
            run_id=run_id,
            source_alias=source_alias,
            institution_alias=institution_alias,
            business_date=business_date,
            state=state,
            stage=stage,
            attempt=attempt,
            duration_ms=duration_ms,
            safe_error_code=map_smartbi_error(failure),
            tool_version=artifact.reported_version if artifact is not None else None,
            capability_profile_id=artifact.capability_profile_id if artifact is not None else None,
            capability_profile_sha256=(
                artifact.capability_profile_sha256 if artifact is not None else None
            ),
        )

    def as_dict(self) -> dict[str, str | int]:
        """Return the fixed public fields, omitting unavailable optional values."""
        payload: dict[str, str | int] = {
            "run_id": self.run_id,
            "source_alias": self.source_alias.value,
            "institution_alias": self.institution_alias.value,
            "business_date": self.business_date.isoformat(),
            "state": self.state.value,
            "stage": self.stage.value,
            "attempt": self.attempt,
            "duration_ms": self.duration_ms,
        }
        for name in (
            "raw_row_count",
            "parsed_row_count",
            "accepted_count",
            "duplicate_count",
            "conflict_count",
            "quarantined_count",
        ):
            value = getattr(self, name)
            if value is not None:
                payload[name] = value
        if self.safe_error_code is not None:
            payload["safe_error_code"] = self.safe_error_code.value
        if self.tool_version is not None:
            payload["tool_version"] = self.tool_version
        if self.capability_profile_id is not None and self.capability_profile_sha256 is not None:
            payload["capability_profile_id"] = self.capability_profile_id
            payload["capability_profile_sha256"] = self.capability_profile_sha256
        return payload


HealthEventValue = str | int | list[str]


@dataclass(frozen=True, slots=True)
class SmartBiHealthEvent:
    """Deterministic health snapshot containing only approved aggregate data."""

    run_id: str
    source_alias: SourceAlias
    institution_alias: InstitutionAlias
    business_date: date
    state: HealthState
    tool_version: str | None
    tool_expiry_state: ExpiryState
    credential_expiry_state: ExpiryState
    checkpoint_age_seconds: int | None
    disk_status: DiskStatus
    consecutive_transient_failures: int
    safe_error_code: SmartBiErrorCode | None
    alert_codes: tuple[AlertCode, ...]
    capability_profile_id: str | None = None
    capability_profile_sha256: str | None = None

    def __post_init__(self) -> None:
        _validate_common_identity(
            self.run_id, self.source_alias, self.institution_alias, self.business_date
        )
        _require_exact_enum("state", self.state, HealthState)
        if self.tool_version is not None:
            _validate_event_version(self.tool_version)
        _validate_capability_binding(self.capability_profile_id, self.capability_profile_sha256)
        _require_exact_enum("tool_expiry_state", self.tool_expiry_state, ExpiryState)
        _require_exact_enum("credential_expiry_state", self.credential_expiry_state, ExpiryState)
        tool_health_absent = (
            self.tool_version is None
            and self.tool_expiry_state is ExpiryState.UNKNOWN
            and self.credential_expiry_state is ExpiryState.UNKNOWN
        )
        tool_health_present = (
            self.tool_version is not None
            and self.tool_expiry_state is not ExpiryState.UNKNOWN
            and self.credential_expiry_state is not ExpiryState.UNKNOWN
        )
        if not (tool_health_absent or tool_health_present):
            raise ValueError("tool_version and expiry states must represent one health observation")
        if self.checkpoint_age_seconds is not None:
            _validate_bounded_integer("checkpoint_age_seconds", self.checkpoint_age_seconds)
        _require_exact_enum("disk_status", self.disk_status, DiskStatus)
        _validate_bounded_integer(
            "consecutive_transient_failures", self.consecutive_transient_failures
        )
        if self.safe_error_code is not None:
            _require_exact_enum("safe_error_code", self.safe_error_code, SmartBiErrorCode)
        if type(self.alert_codes) is not tuple:
            raise TypeError("alert_codes must be a tuple of approved AlertCode values")
        for code in self.alert_codes:
            _require_exact_enum("alert_codes", code, AlertCode)
        canonical_alerts = _canonical_alerts(self.alert_codes)
        required_alerts = _required_health_alerts(
            tool_expiry_state=self.tool_expiry_state,
            credential_expiry_state=self.credential_expiry_state,
            checkpoint_age_seconds=self.checkpoint_age_seconds,
            disk_status=self.disk_status,
            consecutive_transient_failures=self.consecutive_transient_failures,
            safe_error_code=self.safe_error_code,
        )
        permitted_alerts = set(required_alerts)
        # Missing-last-success has no public timestamp field by design; its
        # presence is the bounded public fact emitted by evaluate().
        permitted_alerts.add(AlertCode.MISSING_LAST_SUCCESS)
        if not set(required_alerts).issubset(canonical_alerts) or not set(
            canonical_alerts
        ).issubset(permitted_alerts):
            raise ValueError("alert_codes must match the canonical health facts")
        if self.state is not _health_state(canonical_alerts, self.safe_error_code):
            raise ValueError("state must match the canonical alert severity")
        object.__setattr__(self, "alert_codes", canonical_alerts)

    @classmethod
    def evaluate(
        cls,
        *,
        run_id: str,
        source_alias: SourceAlias,
        institution_alias: InstitutionAlias,
        business_date: date,
        now: datetime,
        tool_health: SmartBiToolHealth | None,
        checkpoint_at: datetime | None,
        last_success_at: datetime | None,
        disk_free_bytes: int,
        disk_total_bytes: int,
        consecutive_transient_failures: int,
        failure: object = None,
        artifact: SmartBiArtifactEvidence | None = None,
    ) -> "SmartBiHealthEvent":
        """Evaluate fixed operational thresholds without external side effects."""
        _require_utc_datetime("now", now)
        if tool_health is not None and type(tool_health) is not SmartBiToolHealth:
            raise TypeError("tool_health must be validated SmartBiToolHealth or None")
        if artifact is not None and type(artifact) is not SmartBiArtifactEvidence:
            raise TypeError("artifact must be SmartBiArtifactEvidence or None")
        checkpoint_age = _age_seconds("checkpoint_at", checkpoint_at, now)
        _validate_optional_past_utc_datetime("last_success_at", last_success_at, now)
        _validate_bounded_integer("disk_free_bytes", disk_free_bytes)
        _validate_bounded_integer("disk_total_bytes", disk_total_bytes, minimum=1)
        if disk_free_bytes > disk_total_bytes:
            raise ValueError("disk_free_bytes must not exceed disk_total_bytes")
        _validate_bounded_integer("consecutive_transient_failures", consecutive_transient_failures)

        safe_error_code = map_smartbi_error(failure)
        alerts: list[AlertCode] = []
        if tool_health is None:
            tool_version = None
            tool_expiry_state = ExpiryState.UNKNOWN
            credential_expiry_state = ExpiryState.UNKNOWN
        else:
            tool_version = (
                artifact.reported_version if artifact is not None else tool_health.tool_version
            )
            tool_expiry_state = _expiry_state(tool_health.tool_expires_at, now)
            credential_expiry_state = _expiry_state(tool_health.credential_expires_at, now)
            alerts.extend(_expiry_alerts(tool_expiry_state, credential_expiry_state))

        mapped_alert = (
            _ERROR_ALERT_MAP.get(safe_error_code) if safe_error_code is not None else None
        )
        if mapped_alert is not None:
            alerts.append(mapped_alert)
        if last_success_at is None:
            alerts.append(AlertCode.MISSING_LAST_SUCCESS)
        if checkpoint_age is not None and checkpoint_age >= int(_STALE_CHECKPOINT.total_seconds()):
            alerts.append(AlertCode.CHECKPOINT_STALE)
        disk_status = (
            DiskStatus.LOW
            if disk_free_bytes * 100 <= disk_total_bytes * _DISK_LOW_PERCENT
            else DiskStatus.HEALTHY
        )
        if disk_status is DiskStatus.LOW:
            alerts.append(AlertCode.DISK_LOW)
        if consecutive_transient_failures >= _REPEATED_TRANSIENT_FAILURES:
            alerts.append(AlertCode.REPEATED_TRANSIENT_FAILURE)

        alert_codes = _canonical_alerts(alerts)
        state = _health_state(alert_codes, safe_error_code)
        return cls(
            run_id=run_id,
            source_alias=source_alias,
            institution_alias=institution_alias,
            business_date=business_date,
            state=state,
            tool_version=tool_version,
            tool_expiry_state=tool_expiry_state,
            credential_expiry_state=credential_expiry_state,
            checkpoint_age_seconds=checkpoint_age,
            disk_status=disk_status,
            consecutive_transient_failures=consecutive_transient_failures,
            safe_error_code=safe_error_code,
            alert_codes=alert_codes,
            capability_profile_id=artifact.capability_profile_id if artifact is not None else None,
            capability_profile_sha256=(
                artifact.capability_profile_sha256 if artifact is not None else None
            ),
        )

    def as_dict(self) -> dict[str, HealthEventValue]:
        """Return the explicit health allowlist in deterministic key order."""
        payload: dict[str, HealthEventValue] = {
            "run_id": self.run_id,
            "source_alias": self.source_alias.value,
            "institution_alias": self.institution_alias.value,
            "business_date": self.business_date.isoformat(),
            "state": self.state.value,
            "tool_expiry_state": self.tool_expiry_state.value,
            "credential_expiry_state": self.credential_expiry_state.value,
            "disk_status": self.disk_status.value,
            "consecutive_transient_failures": self.consecutive_transient_failures,
        }
        if self.tool_version is not None:
            payload["tool_version"] = self.tool_version
        if self.checkpoint_age_seconds is not None:
            payload["checkpoint_age_seconds"] = self.checkpoint_age_seconds
        if self.safe_error_code is not None:
            payload["safe_error_code"] = self.safe_error_code.value
        payload["alert_codes"] = [code.value for code in self.alert_codes]
        if self.capability_profile_id is not None and self.capability_profile_sha256 is not None:
            payload["capability_profile_id"] = self.capability_profile_id
            payload["capability_profile_sha256"] = self.capability_profile_sha256
        return payload


def _validate_event_version(value: object) -> None:
    if not _valid_observed_version(value) or (
        isinstance(value, str)
        and (_PRIVATE_VERSION_TEXT.search(value) is not None or _has_sensitive_assignment(value))
    ):
        raise ValueError("tool_version must be bounded non-sensitive observed text")


def _has_sensitive_assignment(value: str) -> bool:
    for assignment in _VERSION_ASSIGNMENT.finditer(value):
        segments = tuple(
            segment
            for segment in re.split(r"[_-]+", assignment.group("name").casefold())
            if segment
        )
        if _SENSITIVE_ASSIGNMENT_SEGMENTS.intersection(segments):
            return True
        if "".join(segments) in _SENSITIVE_ASSIGNMENT_NAMES:
            return True
    return False


def _validate_capability_binding(profile_id: object, digest: object) -> None:
    if profile_id is None and digest is None:
        return  # Historical events predate capability evidence.
    if (
        type(profile_id) is not str
        or profile_id != "smartbi-native-query-v1"
        or type(digest) is not str
        or _SHA256.fullmatch(digest) is None
    ):
        raise ValueError("capability binding must contain an approved ID and digest")


def _validate_common_identity(
    run_id: object,
    source_alias: object,
    institution_alias: object,
    business_date: object,
) -> None:
    if type(run_id) is not str or _ULID_PATTERN.fullmatch(run_id) is None:
        raise ValueError("run_id must be a canonical uppercase ULID")
    if type(source_alias) is not SourceAlias:
        raise TypeError("source_alias must be a SourceAlias")
    if type(institution_alias) is not InstitutionAlias:
        raise TypeError("institution_alias must be an InstitutionAlias")
    if type(business_date) is not date:
        raise TypeError("business_date must be an exact date")


def _require_exact_enum(name: str, value: object, enum_type: type[_ClosedTextEnum]) -> None:
    if type(value) is not enum_type:
        raise TypeError(f"{name} must be an approved {enum_type.__name__}")


def _validate_bounded_integer(name: str, value: object, *, minimum: int = 0) -> None:
    if type(value) is not int:
        raise TypeError(f"{name} must be an integer")
    if value < minimum or value > _MAX_EVENT_INTEGER:
        raise ValueError(f"{name} is outside the approved bounds")


def _require_utc_datetime(name: str, value: object) -> None:
    if type(value) is not datetime:
        raise TypeError(f"{name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError(f"{name} must be timezone-aware UTC")


def _age_seconds(name: str, value: datetime | None, now: datetime) -> int | None:
    if value is None:
        return None
    _require_utc_datetime(name, value)
    delta = now - value
    if delta < timedelta(0):
        raise ValueError(f"{name} must not be in the future")
    age = int(delta.total_seconds())
    _validate_bounded_integer(name.replace("_at", "_age_seconds"), age)
    return age


def _validate_optional_past_utc_datetime(name: str, value: datetime | None, now: datetime) -> None:
    if value is None:
        return
    _require_utc_datetime(name, value)
    if value > now:
        raise ValueError(f"{name} must not be in the future")


def _expiry_state(expires_at: datetime, now: datetime) -> ExpiryState:
    if expires_at <= now:
        return ExpiryState.EXPIRED
    if expires_at - now <= _NEAR_EXPIRY:
        return ExpiryState.NEAR_EXPIRY
    return ExpiryState.HEALTHY


def _expiry_alerts(tool_state: ExpiryState, credential_state: ExpiryState) -> tuple[AlertCode, ...]:
    alerts: list[AlertCode] = []
    if tool_state is ExpiryState.EXPIRED:
        alerts.append(AlertCode.TOOL_EXPIRED)
    elif tool_state is ExpiryState.NEAR_EXPIRY:
        alerts.append(AlertCode.TOOL_NEAR_EXPIRY)
    if credential_state is ExpiryState.EXPIRED:
        alerts.append(AlertCode.CREDENTIAL_EXPIRED)
    elif credential_state is ExpiryState.NEAR_EXPIRY:
        alerts.append(AlertCode.CREDENTIAL_NEAR_EXPIRY)
    return tuple(alerts)


def _canonical_alerts(alerts: object) -> tuple[AlertCode, ...]:
    if not isinstance(alerts, (list, tuple)):
        raise TypeError("alerts must be a sequence of AlertCode values")
    members: set[AlertCode] = set()
    for alert in alerts:
        if type(alert) is not AlertCode:
            raise TypeError("alert_codes must contain approved AlertCode values")
        members.add(alert)
    return tuple(alert for alert in _ALERT_PRECEDENCE if alert in members)


def _required_health_alerts(
    *,
    tool_expiry_state: ExpiryState,
    credential_expiry_state: ExpiryState,
    checkpoint_age_seconds: int | None,
    disk_status: DiskStatus,
    consecutive_transient_failures: int,
    safe_error_code: SmartBiErrorCode | None,
) -> tuple[AlertCode, ...]:
    alerts = list(_expiry_alerts(tool_expiry_state, credential_expiry_state))
    mapped_alert = _ERROR_ALERT_MAP.get(safe_error_code) if safe_error_code is not None else None
    if mapped_alert is not None:
        alerts.append(mapped_alert)
    if checkpoint_age_seconds is not None and checkpoint_age_seconds >= int(
        _STALE_CHECKPOINT.total_seconds()
    ):
        alerts.append(AlertCode.CHECKPOINT_STALE)
    if disk_status is DiskStatus.LOW:
        alerts.append(AlertCode.DISK_LOW)
    if consecutive_transient_failures >= _REPEATED_TRANSIENT_FAILURES:
        alerts.append(AlertCode.REPEATED_TRANSIENT_FAILURE)
    return _canonical_alerts(alerts)


def _health_state(
    alerts: tuple[AlertCode, ...], safe_error_code: SmartBiErrorCode | None = None
) -> HealthState:
    if any(alert in _UNHEALTHY_ALERTS for alert in alerts):
        return HealthState.UNHEALTHY
    if alerts or safe_error_code is not None:
        return HealthState.DEGRADED
    return HealthState.HEALTHY


__all__ = [
    "AlertCode",
    "DiskStatus",
    "ExpiryState",
    "ExtractionStage",
    "ExtractionState",
    "HealthState",
    "SmartBiErrorCode",
    "SmartBiExtractionEvent",
    "SmartBiHealthEvent",
    "map_smartbi_error",
]
