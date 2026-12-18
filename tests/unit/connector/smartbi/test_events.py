from datetime import UTC, date, datetime, timedelta
import json

import pytest

from cardbi.connector.smartbi.events import (
    AlertCode,
    DiskStatus,
    ExpiryState,
    ExtractionStage,
    ExtractionState,
    HealthState,
    SmartBiErrorCode,
    SmartBiExtractionEvent,
    SmartBiHealthEvent,
    map_smartbi_error,
)
from cardbi.connector.smartbi.artifact import SmartBiArtifactEvidence
from cardbi.connector.smartbi.result import SafeExtractionFailure, SmartBiToolHealth
from cardbi.observability.safe_events import InstitutionAlias, SourceAlias


RUN_ID = "01K5N7PYN6H0W7M4G3N9C3D2AA"
BUSINESS_DATE = date(2026, 9, 30)
NOW = datetime(2026, 9, 30, 8, tzinfo=UTC)
SOURCE = SourceAlias("source.card-order2-v1")
INSTITUTION = InstitutionAlias("institution.aub")
MAX_EVENT_INTEGER = 9_223_372_036_854_775_807
HOSTILE_VALUES = (
    "pass" + "word=S3cret!",
    "username=operator",
    r"C:\Program Files\SmartBI\smartbiaic.exe",
    r"C:\Us" + r"ers\operator\.smartbi\profile.json",
    r"D:\exports\orders.csv",
    "smartbiaic --profile secret --output D:/exports/orders.csv",
    "622202" + "1234564242",
    "authorization" + "_code=AUTH-908172",
    "stderr: access denied for operator",
    "stdout: order_id=ORDER-991",
    "mysql" + "://cardbi:secret@database.internal/cardbi",
    "transaction_id=TX-8821",
    "order_id=ORDER-991",
    "unsafe\nvalue",
    "unsafe\x00value",
    "unsafe\x1fvalue",
)


def tool_health(
    *,
    tool_expires_at: datetime = NOW + timedelta(days=30),
    credential_expires_at: datetime = NOW + timedelta(days=30),
) -> SmartBiToolHealth:
    return SmartBiToolHealth(
        tool_name="smartbiaic",
        tool_version="1.0.0",
        tool_expires_at=tool_expires_at,
        credential_expires_at=credential_expires_at,
    )


def extraction_event(**changes: object) -> SmartBiExtractionEvent:
    values: dict[str, object] = {
        "run_id": RUN_ID,
        "source_alias": SOURCE,
        "institution_alias": INSTITUTION,
        "business_date": BUSINESS_DATE,
        "state": ExtractionState.SUCCEEDED,
        "stage": ExtractionStage.RAW_PACKAGE,
        "attempt": 1,
        "duration_ms": 1250,
        "raw_row_count": 10,
        "parsed_row_count": 9,
        "accepted_count": 8,
        "duplicate_count": 1,
        "conflict_count": 0,
        "quarantined_count": 0,
        "safe_error_code": None,
    }
    values.update(changes)
    return SmartBiExtractionEvent(**values)  # type: ignore[arg-type]


def health_event(**changes: object) -> SmartBiHealthEvent:
    values: dict[str, object] = {
        "run_id": RUN_ID,
        "source_alias": SOURCE,
        "institution_alias": INSTITUTION,
        "business_date": BUSINESS_DATE,
        "state": HealthState.HEALTHY,
        "tool_version": "1.0.0",
        "tool_expiry_state": ExpiryState.HEALTHY,
        "credential_expiry_state": ExpiryState.HEALTHY,
        "checkpoint_age_seconds": 60,
        "disk_status": DiskStatus.HEALTHY,
        "consecutive_transient_failures": 0,
        "safe_error_code": None,
        "alert_codes": (),
    }
    values.update(changes)
    return SmartBiHealthEvent(**values)  # type: ignore[arg-type]


def evaluate_health(**changes: object) -> SmartBiHealthEvent:
    values: dict[str, object] = {
        "run_id": RUN_ID,
        "source_alias": SOURCE,
        "institution_alias": INSTITUTION,
        "business_date": BUSINESS_DATE,
        "now": NOW,
        "tool_health": tool_health(),
        "checkpoint_at": NOW - timedelta(minutes=1),
        "last_success_at": NOW - timedelta(minutes=2),
        "disk_free_bytes": 51,
        "disk_total_bytes": 100,
        "consecutive_transient_failures": 0,
        "failure": None,
    }
    values.update(changes)
    return SmartBiHealthEvent.evaluate(**values)  # type: ignore[arg-type]


def assert_not_contaminated(value: object, contaminant: str) -> None:
    rendered = repr(value)
    escaped = contaminant.encode("unicode_escape").decode("ascii")
    assert contaminant not in rendered
    assert repr(contaminant) not in rendered
    assert escaped not in rendered


def test_extraction_event_has_exact_allowlist_and_omits_none() -> None:
    assert extraction_event().as_dict() == {
        "run_id": RUN_ID,
        "source_alias": "source.card-order2-v1",
        "institution_alias": "institution.aub",
        "business_date": "2026-09-30",
        "state": "succeeded",
        "stage": "raw_package",
        "attempt": 1,
        "duration_ms": 1250,
        "raw_row_count": 10,
        "parsed_row_count": 9,
        "accepted_count": 8,
        "duplicate_count": 1,
        "conflict_count": 0,
        "quarantined_count": 0,
    }

    failed = extraction_event(
        state=ExtractionState.FAILED,
        raw_row_count=None,
        parsed_row_count=None,
        accepted_count=None,
        duplicate_count=None,
        conflict_count=None,
        quarantined_count=None,
        safe_error_code=SmartBiErrorCode.AUTHENTICATION_FAILED,
    )
    assert failed.as_dict()["safe_error_code"] == "AUTHENTICATION_FAILED"


def test_extraction_success_rejects_any_error_code() -> None:
    with pytest.raises(ValueError, match="state"):
        extraction_event(safe_error_code=SmartBiErrorCode.AUTHENTICATION_FAILED)


@pytest.mark.parametrize("state", [ExtractionState.FAILED, ExtractionState.RETRYING])
def test_extraction_failure_states_require_an_error_code(state: ExtractionState) -> None:
    with pytest.raises(ValueError, match="safe_error_code"):
        extraction_event(state=state)


def test_extraction_factory_maps_only_closed_error_codes() -> None:
    event = SmartBiExtractionEvent.from_failure(
        run_id=RUN_ID,
        source_alias=SOURCE,
        institution_alias=INSTITUTION,
        business_date=BUSINESS_DATE,
        state=ExtractionState.FAILED,
        stage=ExtractionStage.SOURCE_RESULT,
        attempt=2,
        duration_ms=25,
        failure=SafeExtractionFailure("SMARTBI_AUTHENTICATION_FAILED", False),
    )

    assert event.as_dict() == {
        "run_id": RUN_ID,
        "source_alias": "source.card-order2-v1",
        "institution_alias": "institution.aub",
        "business_date": "2026-09-30",
        "state": "failed",
        "stage": "source_result",
        "attempt": 2,
        "duration_ms": 25,
        "safe_error_code": "AUTHENTICATION_FAILED",
    }


def test_health_event_has_exact_allowlist_and_omits_unavailable_optional_values() -> None:
    event = health_event(
        state=HealthState.UNHEALTHY,
        tool_version=None,
        tool_expiry_state=ExpiryState.UNKNOWN,
        credential_expiry_state=ExpiryState.UNKNOWN,
        checkpoint_age_seconds=None,
        safe_error_code=SmartBiErrorCode.UNMAPPED_SOURCE_ERROR,
        alert_codes=(AlertCode.MISSING_LAST_SUCCESS,),
    )

    assert event.as_dict() == {
        "run_id": RUN_ID,
        "source_alias": "source.card-order2-v1",
        "institution_alias": "institution.aub",
        "business_date": "2026-09-30",
        "state": "unhealthy",
        "tool_expiry_state": "unknown",
        "credential_expiry_state": "unknown",
        "disk_status": "healthy",
        "consecutive_transient_failures": 0,
        "safe_error_code": "UNMAPPED_SOURCE_ERROR",
        "alert_codes": ["MISSING_LAST_SUCCESS"],
    }


def test_healthy_health_event_has_exact_approved_allowlist() -> None:
    assert evaluate_health().as_dict() == {
        "run_id": RUN_ID,
        "source_alias": "source.card-order2-v1",
        "institution_alias": "institution.aub",
        "business_date": "2026-09-30",
        "state": "healthy",
        "tool_expiry_state": "healthy",
        "credential_expiry_state": "healthy",
        "disk_status": "healthy",
        "consecutive_transient_failures": 0,
        "tool_version": "1.0.0",
        "checkpoint_age_seconds": 60,
        "alert_codes": [],
    }


@pytest.mark.parametrize("contaminant", HOSTILE_VALUES)
def test_untrusted_failure_and_exception_never_contaminate_events_or_errors(
    contaminant: str,
) -> None:
    failures: tuple[object, ...] = (
        contaminant,
        SafeExtractionFailure("UNRECOGNIZED_SAFE_SHAPE", False),
        RuntimeError(contaminant),
    )
    for failure in failures:
        extraction = SmartBiExtractionEvent.from_failure(
            run_id=RUN_ID,
            source_alias=SOURCE,
            institution_alias=INSTITUTION,
            business_date=BUSINESS_DATE,
            state=ExtractionState.FAILED,
            stage=ExtractionStage.SOURCE_RESULT,
            attempt=1,
            duration_ms=1,
            failure=failure,
        )
        health = evaluate_health(failure=failure)
        assert extraction.safe_error_code is SmartBiErrorCode.UNMAPPED_SOURCE_ERROR
        assert health.safe_error_code is SmartBiErrorCode.UNMAPPED_SOURCE_ERROR
        assert_not_contaminated(extraction.as_dict(), contaminant)
        assert_not_contaminated(health.as_dict(), contaminant)


@pytest.mark.parametrize("contaminant", HOSTILE_VALUES)
@pytest.mark.parametrize(
    "constructor",
    [
        ExtractionState.parse,
        ExtractionStage.parse,
        HealthState.parse,
        ExpiryState.parse,
        DiskStatus.parse,
        SmartBiErrorCode.parse,
        AlertCode.parse,
        SourceAlias,
        InstitutionAlias,
    ],
)
def test_all_public_text_parsers_reject_without_echoing(
    constructor: object, contaminant: str
) -> None:
    with pytest.raises((TypeError, ValueError)) as exc_info:
        constructor(contaminant)  # type: ignore[operator]

    assert_not_contaminated(exc_info.value, contaminant)


def test_closed_enum_parsers_accept_only_declared_values() -> None:
    assert ExtractionState.parse("retrying") is ExtractionState.RETRYING
    assert ExtractionStage.parse("checkpoint") is ExtractionStage.CHECKPOINT
    assert HealthState.parse("degraded") is HealthState.DEGRADED
    assert ExpiryState.parse("near_expiry") is ExpiryState.NEAR_EXPIRY
    assert DiskStatus.parse("low") is DiskStatus.LOW
    assert SmartBiErrorCode.parse("SOURCE_COUNT_MISMATCH") is SmartBiErrorCode.SOURCE_COUNT_MISMATCH
    assert AlertCode.parse("CHECKPOINT_STALE") is AlertCode.CHECKPOINT_STALE


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("SMARTBI_AUTHENTICATION_FAILED", SmartBiErrorCode.AUTHENTICATION_FAILED),
        ("SMARTBI_SCHEMA_ERROR", SmartBiErrorCode.SOURCE_SCHEMA_MISMATCH),
        ("SMARTBI_ROW_COUNT_MISMATCH", SmartBiErrorCode.SOURCE_COUNT_MISMATCH),
        ("SMARTBI_TIMEOUT", SmartBiErrorCode.TRANSIENT_FAILURE),
        ("SMARTBI_CONNECTION_RESET", SmartBiErrorCode.TRANSIENT_FAILURE),
        ("SMARTBI_SOURCE_UNAVAILABLE", SmartBiErrorCode.TRANSIENT_FAILURE),
        ("SMARTBI_TOOL_EXPIRED", SmartBiErrorCode.TOOL_EXPIRED),
        ("SMARTBI_CREDENTIAL_EXPIRED", SmartBiErrorCode.CREDENTIAL_EXPIRED),
        ("anything-else", SmartBiErrorCode.UNMAPPED_SOURCE_ERROR),
        (RuntimeError("pass" + "word=S3cret!"), SmartBiErrorCode.UNMAPPED_SOURCE_ERROR),
    ],
)
def test_unknown_error_mapping_is_closed(raw: object, expected: SmartBiErrorCode | None) -> None:
    assert map_smartbi_error(raw) is expected


def test_row_count_out_of_range_maps_to_specific_count_failure() -> None:
    failure = SafeExtractionFailure("SMARTBI_ROW_COUNT_OUT_OF_RANGE", False)

    assert map_smartbi_error(failure) is SmartBiErrorCode.SOURCE_COUNT_MISMATCH


def test_row_count_out_of_range_factories_preserve_specific_safe_mapping() -> None:
    failure = SafeExtractionFailure("SMARTBI_ROW_COUNT_OUT_OF_RANGE", False)
    extraction = SmartBiExtractionEvent.from_failure(
        run_id=RUN_ID,
        source_alias=SOURCE,
        institution_alias=INSTITUTION,
        business_date=BUSINESS_DATE,
        state=ExtractionState.FAILED,
        stage=ExtractionStage.SOURCE_RESULT,
        attempt=1,
        duration_ms=1,
        failure=failure,
    )
    health = evaluate_health(failure=failure)

    assert extraction.safe_error_code is SmartBiErrorCode.SOURCE_COUNT_MISMATCH
    assert extraction.as_dict()["safe_error_code"] == "SOURCE_COUNT_MISMATCH"
    assert health.safe_error_code is SmartBiErrorCode.SOURCE_COUNT_MISMATCH
    assert health.alert_codes == (AlertCode.SOURCE_COUNT_MISMATCH,)
    assert health.as_dict()["safe_error_code"] == "SOURCE_COUNT_MISMATCH"
    assert health.as_dict()["alert_codes"] == ["SOURCE_COUNT_MISMATCH"]


@pytest.mark.parametrize("bad_run_id", ["", "0" * 25, "8" + "0" * 25, "0" * 25 + "I"])
def test_run_id_boundary_is_closed(bad_run_id: str) -> None:
    with pytest.raises(ValueError, match="run_id"):
        extraction_event(run_id=bad_run_id)


@pytest.mark.parametrize("contaminant", HOSTILE_VALUES)
def test_run_id_rejects_hostile_text_without_echoing(contaminant: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        extraction_event(run_id=contaminant)

    assert_not_contaminated(exc_info.value, contaminant)


@pytest.mark.parametrize(
    "field",
    [
        "attempt",
        "duration_ms",
        "raw_row_count",
        "parsed_row_count",
        "accepted_count",
        "duplicate_count",
        "conflict_count",
        "quarantined_count",
    ],
)
@pytest.mark.parametrize("bad", [True, -1, MAX_EVENT_INTEGER + 1])
def test_extraction_integer_boundaries_reject_bool_negative_and_overflow(
    field: str, bad: object
) -> None:
    with pytest.raises((TypeError, ValueError), match=field):
        extraction_event(**{field: bad})


def test_extraction_attempt_is_positive_and_upper_bounds_are_accepted() -> None:
    with pytest.raises(ValueError, match="attempt"):
        extraction_event(attempt=0)
    event = extraction_event(
        attempt=MAX_EVENT_INTEGER,
        duration_ms=MAX_EVENT_INTEGER,
        raw_row_count=MAX_EVENT_INTEGER,
    )
    assert event.duration_ms == MAX_EVENT_INTEGER


@pytest.mark.parametrize(
    ("constructor", "valid", "invalid"),
    [
        (SourceAlias, f"source.{'a' * 64}", f"source.{'a' * 65}"),
        (InstitutionAlias, f"institution.{'a' * 64}", f"institution.{'a' * 65}"),
    ],
)
def test_alias_slug_length_boundaries(constructor: object, valid: str, invalid: str) -> None:
    assert constructor(valid).value == valid  # type: ignore[operator, union-attr]
    with pytest.raises(ValueError):
        constructor(invalid)  # type: ignore[operator]


@pytest.mark.parametrize("invalid", ["source.-bad", "source.bad-", "source.bad/path"])
def test_source_alias_rejects_unsafe_slug_boundaries(invalid: str) -> None:
    with pytest.raises(ValueError, match="source_alias"):
        SourceAlias(invalid)


@pytest.mark.parametrize(
    "field",
    ["checkpoint_age_seconds", "consecutive_transient_failures"],
)
@pytest.mark.parametrize("bad", [True, -1, MAX_EVENT_INTEGER + 1])
def test_health_integer_boundaries_reject_bool_negative_and_overflow(
    field: str, bad: object
) -> None:
    with pytest.raises((TypeError, ValueError), match=field):
        health_event(**{field: bad})


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("business_date", datetime(2026, 9, 30, tzinfo=UTC)),
        ("state", "healthy"),
        ("tool_expiry_state", "healthy"),
        ("credential_expiry_state", "healthy"),
        ("disk_status", "healthy"),
        ("safe_error_code", "AUTHENTICATION_FAILED"),
        ("alert_codes", ("CHECKPOINT_STALE",)),
    ],
)
def test_event_constructors_reject_invalid_enum_instances_and_datetime_as_date(
    field: str, bad: object
) -> None:
    with pytest.raises((TypeError, ValueError), match=field):
        health_event(**{field: bad})


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("business_date", datetime(2026, 9, 30, tzinfo=UTC)),
        ("state", "succeeded"),
        ("stage", "raw_package"),
        ("safe_error_code", "AUTHENTICATION_FAILED"),
    ],
)
def test_extraction_constructor_rejects_invalid_enum_instances_and_datetime_as_date(
    field: str, bad: object
) -> None:
    with pytest.raises((TypeError, ValueError), match=field):
        extraction_event(**{field: bad})


@pytest.mark.parametrize("contaminant", HOSTILE_VALUES)
def test_tool_version_rejects_without_echoing(contaminant: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        health_event(tool_version=contaminant)

    assert_not_contaminated(exc_info.value, contaminant)


@pytest.mark.parametrize(
    "version",
    [
        "2.0.0",
        "SmartBI 2099.7-preview",
        "SmartBI Credential Manager 2.0",
        "SmartBI Secret Management future-3",
        "SmartBI Client Secret Manager 4.0",
        "版本 future+opaque",
    ],
)
def test_events_accept_observed_versions_without_release_selection(version: str) -> None:
    assert extraction_event(tool_version=version).as_dict()["tool_version"] == version
    assert health_event(tool_version=version).as_dict()["tool_version"] == version
    observed = SmartBiToolHealth(
        "smartbiaic", version, NOW + timedelta(days=30), NOW + timedelta(days=30)
    )
    assert evaluate_health(tool_health=observed).as_dict()["tool_version"] == version


@pytest.mark.parametrize(
    "version",
    ["", "x" * 257, "界" * 86, "v\u2028x", "v\u200bx", "\ud800"],
)
def test_event_version_bounds_reject_safely(version: str) -> None:
    with pytest.raises(ValueError, match="tool_version"):
        health_event(tool_version=version)


def test_events_project_capability_evidence_without_private_fields() -> None:
    artifact = SmartBiArtifactEvidence(
        "a" * 64, "future release 2099", "smartbi-native-query-v1", "b" * 64
    )
    changes = {
        "capability_profile_id": artifact.capability_profile_id,
        "capability_profile_sha256": artifact.capability_profile_sha256,
    }
    extraction = extraction_event(**changes)
    health = evaluate_health(artifact=artifact)
    for event in (extraction, health):
        payload = event.as_dict()
        assert payload["capability_profile_id"] == "smartbi-native-query-v1"
        assert payload["capability_profile_sha256"] == "b" * 64
        assert set(payload).isdisjoint(
            {"output_path", "argv", "stdout", "stderr", "account_key", "profile_root", "rows"}
        )
    assert health.tool_version == "future release 2099"


def test_extraction_and_failure_factory_project_artifact_audit_evidence() -> None:
    artifact = SmartBiArtifactEvidence(
        "a" * 64, "future release 2099", "smartbi-native-query-v1", "b" * 64
    )
    event = extraction_event(
        tool_version=artifact.reported_version,
        capability_profile_id=artifact.capability_profile_id,
        capability_profile_sha256=artifact.capability_profile_sha256,
    )
    failure = SmartBiExtractionEvent.from_failure(
        run_id=RUN_ID,
        source_alias=SOURCE,
        institution_alias=INSTITUTION,
        business_date=BUSINESS_DATE,
        state=ExtractionState.FAILED,
        stage=ExtractionStage.SOURCE_RESULT,
        attempt=1,
        duration_ms=1,
        failure=RuntimeError("synthetic private diagnostic"),
        artifact=artifact,
    )
    for value in (event, failure):
        assert value.as_dict()["tool_version"] == "future release 2099"
        assert value.as_dict()["capability_profile_id"] == "smartbi-native-query-v1"
        assert value.as_dict()["capability_profile_sha256"] == "b" * 64
        assert "private diagnostic" not in repr(value)


@pytest.mark.parametrize(
    "version",
    [
        "token=CARDBI_SYNTHETIC_CREDENTIAL",
        "pwd:CARDBI_SYNTHETIC_CREDENTIAL",
        "password = CARDBI_SYNTHETIC_CREDENTIAL",
        "secret=CARDBI_SYNTHETIC_CREDENTIAL",
        "credential: CARDBI_SYNTHETIC_CREDENTIAL",
        "access_token=CARDBI_SYNTHETIC_CREDENTIAL",
        "api_key=CARDBI_SYNTHETIC_CREDENTIAL",
        "account_key=synthetic-account",
        "account-key: synthetic-account",
        "token\u00a0" + "=" + "synthetic-private-value",
        "client_secret\u00a0" + ":" + "synthetic-private-value",
        "api key" + "=" + "synthetic-private-value",
        "account key" + " : " + "synthetic-private-value",
        "access token" + "=" + "synthetic-private-value",
        "session cookie" + ":" + "synthetic-private-value",
        "authorization code" + "=" + "synthetic-private-value",
        "transaction id" + "=" + "synthetic-private-value",
        "order id" + "=" + "synthetic-private-value",
        "client_secret" + "=" + "synthetic-client-secret",
        "accessToken" + "=" + "synthetic-access-token",
        "CLIENT-SECRET" + " : " + "synthetic-client-secret",
        "refresh_token" + " = " + "synthetic-refresh-token",
        "Refresh-Token" + ":" + "synthetic-refresh-token",
        "id_token" + "=" + "synthetic-id-token",
        "BEARER-TOKEN" + " = " + "synthetic-bearer-token",
        "secret_key" + "=" + "synthetic-secret-key",
        "Secret-Key" + " : " + "synthetic-secret-key",
        "API-KEY" + "=" + "synthetic-api-key",
        "access-key" + " : " + "synthetic-access-key",
        "PRIVATE_KEY" + "=" + "synthetic-private-key",
        "session-key" + " : " + "synthetic-session-key",
        "passphrase" + "=" + "synthetic-passphrase",
        "SmartBI future CARDBI_SYNTHETIC_CREDENTIAL",
    ],
)
@pytest.mark.parametrize("factory", [extraction_event, health_event])
def test_version_audit_fields_cannot_carry_credentials(factory: object, version: str) -> None:
    assert callable(factory)
    with pytest.raises(ValueError, match="tool_version") as error:
        factory(tool_version=version)
    assert version not in str(error.value)


@pytest.mark.parametrize(
    "version",
    [
        "token=synthetic-private-token",
        "pwd:synthetic-private-password",
        "client_secret" + "=" + "synthetic-private-client-secret",
        "ClientSecret" + " : " + "synthetic-private-client-secret",
        "CLIENT-SECRET" + "=" + "synthetic-private-client-secret",
        "refresh_token" + "=" + "synthetic-private-refresh-token",
        "refreshToken" + ":" + "synthetic-private-refresh-token",
        "Refresh-Token" + " : " + "synthetic-private-refresh-token",
        "SECRET_KEY" + "=" + "synthetic-private-secret-key",
        "secret-key" + " : " + "synthetic-private-secret-key",
        "SecretKey" + "=" + "synthetic-private-secret-key",
    ],
)
def test_artifact_factories_reject_version_credentials_without_serialization_or_repr_leak(
    version: str,
) -> None:
    artifact = SmartBiArtifactEvidence("a" * 64, version, "smartbi-native-query-v1", "b" * 64)
    factories = (
        lambda: SmartBiExtractionEvent.from_failure(
            run_id=RUN_ID,
            source_alias=SOURCE,
            institution_alias=INSTITUTION,
            business_date=BUSINESS_DATE,
            state=ExtractionState.FAILED,
            stage=ExtractionStage.SOURCE_RESULT,
            attempt=1,
            duration_ms=1,
            failure=SafeExtractionFailure("SMARTBI_SCHEMA_ERROR", False),
            artifact=artifact,
        ),
        lambda: evaluate_health(artifact=artifact),
    )

    for factory in factories:
        with pytest.raises(ValueError, match="tool_version") as error:
            factory()
        assert version not in repr(error.value)
        assert "synthetic-private" not in repr(error.value)


@pytest.mark.parametrize(
    "changes",
    [
        {"capability_profile_id": "smartbi-native-query-v1"},
        {"capability_profile_sha256": "b" * 64},
        {
            "capability_profile_id": "synthetic-private-account",
            "capability_profile_sha256": "b" * 64,
        },
        {
            "capability_profile_id": "smartbi-native-query-v1",
            "capability_profile_sha256": "invalid",
        },
    ],
)
@pytest.mark.parametrize("factory", [extraction_event, health_event])
def test_event_capability_binding_is_closed_paired_and_safe(
    factory: object, changes: dict[str, object]
) -> None:
    assert callable(factory)
    with pytest.raises(ValueError, match="capability") as error:
        factory(**changes)
    assert "synthetic-private-account" not in str(error.value)


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("now", datetime(2026, 9, 30, 8)),
        ("checkpoint_at", datetime(2026, 9, 30, 7)),
        ("last_success_at", datetime(2026, 9, 30, 7)),
    ],
)
def test_health_time_inputs_must_be_timezone_aware_utc(field: str, bad: datetime) -> None:
    with pytest.raises(ValueError, match=field):
        evaluate_health(**{field: bad})


@pytest.mark.parametrize("field", ["disk_free_bytes", "disk_total_bytes"])
@pytest.mark.parametrize("bad", [True, -1, MAX_EVENT_INTEGER + 1])
def test_disk_capacity_inputs_are_bounded_nonnegative_integers(field: str, bad: object) -> None:
    with pytest.raises((TypeError, ValueError), match=field):
        evaluate_health(**{field: bad})


def test_disk_capacity_rejects_zero_total_and_free_greater_than_total() -> None:
    with pytest.raises(ValueError, match="disk_total_bytes"):
        evaluate_health(disk_free_bytes=0, disk_total_bytes=0)
    with pytest.raises(ValueError, match="disk_free_bytes"):
        evaluate_health(disk_free_bytes=101, disk_total_bytes=100)


@pytest.mark.parametrize(
    ("tool_delta", "credential_delta", "tool_state", "credential_state", "alerts"),
    [
        (
            timedelta(seconds=0),
            timedelta(days=30),
            ExpiryState.EXPIRED,
            ExpiryState.HEALTHY,
            (AlertCode.TOOL_EXPIRED,),
        ),
        (
            timedelta(days=7),
            timedelta(days=30),
            ExpiryState.NEAR_EXPIRY,
            ExpiryState.HEALTHY,
            (AlertCode.TOOL_NEAR_EXPIRY,),
        ),
        (
            timedelta(days=7, seconds=1),
            timedelta(days=30),
            ExpiryState.HEALTHY,
            ExpiryState.HEALTHY,
            (),
        ),
        (
            timedelta(days=30),
            timedelta(seconds=-1),
            ExpiryState.HEALTHY,
            ExpiryState.EXPIRED,
            (AlertCode.CREDENTIAL_EXPIRED,),
        ),
        (
            timedelta(days=30),
            timedelta(days=7),
            ExpiryState.HEALTHY,
            ExpiryState.NEAR_EXPIRY,
            (AlertCode.CREDENTIAL_NEAR_EXPIRY,),
        ),
    ],
)
def test_tool_and_credential_expiry_alert_boundaries(
    tool_delta: timedelta,
    credential_delta: timedelta,
    tool_state: ExpiryState,
    credential_state: ExpiryState,
    alerts: tuple[AlertCode, ...],
) -> None:
    event = evaluate_health(
        tool_health=tool_health(
            tool_expires_at=NOW + tool_delta,
            credential_expires_at=NOW + credential_delta,
        )
    )
    assert event.tool_expiry_state is tool_state
    assert event.credential_expiry_state is credential_state
    assert event.alert_codes == alerts


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("SMARTBI_AUTHENTICATION_FAILED", AlertCode.AUTHENTICATION_FAILURE),
        ("SMARTBI_SCHEMA_ERROR", AlertCode.SOURCE_SCHEMA_MISMATCH),
        ("SMARTBI_ROW_COUNT_MISMATCH", AlertCode.SOURCE_COUNT_MISMATCH),
    ],
)
def test_failure_alert_decisions(failure: str, expected: AlertCode) -> None:
    assert evaluate_health(failure=failure).alert_codes == (expected,)


def test_checkpoint_disk_transient_and_missing_success_alert_boundaries() -> None:
    assert (
        evaluate_health(checkpoint_at=NOW - timedelta(hours=35, minutes=59, seconds=59)).alert_codes
        == ()
    )
    assert evaluate_health(checkpoint_at=NOW - timedelta(hours=36)).alert_codes == (
        AlertCode.CHECKPOINT_STALE,
    )
    assert evaluate_health(disk_free_bytes=11, disk_total_bytes=100).alert_codes == ()
    assert evaluate_health(disk_free_bytes=10, disk_total_bytes=100).alert_codes == (
        AlertCode.DISK_LOW,
    )
    assert evaluate_health(consecutive_transient_failures=2).alert_codes == ()
    assert evaluate_health(consecutive_transient_failures=3).alert_codes == (
        AlertCode.REPEATED_TRANSIENT_FAILURE,
    )
    assert evaluate_health(last_success_at=None).alert_codes == (AlertCode.MISSING_LAST_SUCCESS,)


def test_alerts_have_deterministic_precedence_and_are_deduplicated() -> None:
    event = evaluate_health(
        tool_health=tool_health(
            tool_expires_at=NOW,
            credential_expires_at=NOW,
        ),
        checkpoint_at=NOW - timedelta(hours=36),
        last_success_at=None,
        disk_free_bytes=10,
        disk_total_bytes=100,
        consecutive_transient_failures=3,
        failure="SMARTBI_TOOL_EXPIRED",
    )

    assert event.alert_codes == (
        AlertCode.TOOL_EXPIRED,
        AlertCode.CREDENTIAL_EXPIRED,
        AlertCode.MISSING_LAST_SUCCESS,
        AlertCode.CHECKPOINT_STALE,
        AlertCode.DISK_LOW,
        AlertCode.REPEATED_TRANSIENT_FAILURE,
    )
    assert event.as_dict()["alert_codes"] == [code.value for code in event.alert_codes]


def test_direct_health_event_canonicalizes_alert_order_and_duplicates() -> None:
    event = health_event(
        state=HealthState.UNHEALTHY,
        tool_expiry_state=ExpiryState.EXPIRED,
        disk_status=DiskStatus.LOW,
        alert_codes=(
            AlertCode.DISK_LOW,
            AlertCode.TOOL_EXPIRED,
            AlertCode.DISK_LOW,
        ),
    )

    assert event.alert_codes == (AlertCode.TOOL_EXPIRED, AlertCode.DISK_LOW)


def test_direct_health_event_rejects_alert_not_supported_by_facts() -> None:
    with pytest.raises(ValueError, match="alert_codes"):
        health_event(state=HealthState.DEGRADED, alert_codes=(AlertCode.DISK_LOW,))


def test_direct_health_event_rejects_state_that_disagrees_with_alert_severity() -> None:
    with pytest.raises(ValueError, match="state"):
        health_event(
            state=HealthState.HEALTHY,
            disk_status=DiskStatus.LOW,
            alert_codes=(AlertCode.DISK_LOW,),
        )


@pytest.mark.parametrize(
    ("changes", "required"),
    [
        (
            {"tool_expiry_state": ExpiryState.EXPIRED},
            AlertCode.TOOL_EXPIRED,
        ),
        (
            {"credential_expiry_state": ExpiryState.EXPIRED},
            AlertCode.CREDENTIAL_EXPIRED,
        ),
        ({"disk_status": DiskStatus.LOW}, AlertCode.DISK_LOW),
        (
            {"safe_error_code": SmartBiErrorCode.AUTHENTICATION_FAILED},
            AlertCode.AUTHENTICATION_FAILURE,
        ),
        (
            {"consecutive_transient_failures": 3},
            AlertCode.REPEATED_TRANSIENT_FAILURE,
        ),
        (
            {"checkpoint_age_seconds": 36 * 60 * 60},
            AlertCode.CHECKPOINT_STALE,
        ),
    ],
)
def test_direct_health_event_rejects_missing_required_alerts(
    changes: dict[str, object], required: AlertCode
) -> None:
    with pytest.raises(ValueError, match="alert_codes"):
        health_event(**changes)

    compatible = dict(changes)
    compatible["alert_codes"] = (required,)
    compatible["state"] = (
        HealthState.UNHEALTHY
        if required
        in {
            AlertCode.TOOL_EXPIRED,
            AlertCode.CREDENTIAL_EXPIRED,
            AlertCode.AUTHENTICATION_FAILURE,
        }
        else HealthState.DEGRADED
    )
    assert required in health_event(**compatible).alert_codes


@pytest.mark.parametrize(
    "error",
    [SmartBiErrorCode.TRANSIENT_FAILURE, SmartBiErrorCode.UNMAPPED_SOURCE_ERROR],
)
def test_current_nonfatal_error_is_degraded_without_inventing_alert(
    error: SmartBiErrorCode,
) -> None:
    event = evaluate_health(failure=error)
    assert event.state is HealthState.DEGRADED
    assert event.alert_codes == ()

    with pytest.raises(ValueError, match="state"):
        health_event(safe_error_code=error)


class HostileAliasString(str):
    def __repr__(self) -> str:
        return "pass" + "word=REJECTED-CONTAMINATION\\nC:\\\\Users\\\\operator\\\\profile.json"

    def __str__(self) -> str:
        return self.__repr__()


@pytest.mark.parametrize(
    ("constructor", "safe_value"),
    [
        (SourceAlias, "source.safe"),
        (InstitutionAlias, "institution.safe"),
    ],
)
def test_task9_alias_boundary_rejects_hostile_str_subclass_without_echo(
    constructor: type[SourceAlias] | type[InstitutionAlias], safe_value: str
) -> None:
    hostile = HostileAliasString(safe_value)
    with pytest.raises(TypeError) as exc_info:
        constructor(hostile)

    rendered = repr(exc_info.value)
    assert "REJECTED-CONTAMINATION" not in rendered
    assert "operator" not in rendered

    payload = health_event(
        source_alias=SourceAlias("source.safe"),
        institution_alias=InstitutionAlias("institution.safe"),
    ).as_dict()
    assert type(payload["source_alias"]) is str
    assert type(payload["institution_alias"]) is str
    assert "REJECTED-CONTAMINATION" not in repr(payload)
    assert "REJECTED-CONTAMINATION" not in json.dumps(payload)


@pytest.mark.parametrize("field", ["checkpoint_at", "last_success_at"])
def test_health_time_inputs_reject_future_evidence(field: str) -> None:
    with pytest.raises(ValueError, match=field):
        evaluate_health(**{field: NOW + timedelta(seconds=1)})


def test_health_state_reflects_alert_severity() -> None:
    assert evaluate_health().state is HealthState.HEALTHY
    assert evaluate_health(disk_free_bytes=10, disk_total_bytes=100).state is HealthState.DEGRADED
    assert evaluate_health(failure="SMARTBI_AUTHENTICATION_FAILED").state is HealthState.UNHEALTHY


def test_health_factory_omits_missing_tool_fields_and_does_not_invent_values() -> None:
    event = evaluate_health(tool_health=None)

    assert event.tool_version is None
    assert event.tool_expiry_state is ExpiryState.UNKNOWN
    assert event.credential_expiry_state is ExpiryState.UNKNOWN
    assert "tool_version" not in event.as_dict()


@pytest.mark.parametrize("state", list(ExtractionState))
@pytest.mark.parametrize("error", [None, SmartBiErrorCode.AUTHENTICATION_FAILED])
def test_public_extraction_state_error_truth_table(
    state: ExtractionState, error: SmartBiErrorCode | None
) -> None:
    valid = (state in {ExtractionState.STARTED, ExtractionState.SUCCEEDED}) == (error is None)

    if valid:
        event = extraction_event(state=state, safe_error_code=error)
        assert event.state is state
        assert event.safe_error_code is error
    else:
        with pytest.raises(ValueError, match="safe_error_code|state"):
            extraction_event(state=state, safe_error_code=error)


@pytest.mark.parametrize("failure", [None, SafeExtractionFailure("SMARTBI_TIMEOUT", True)])
@pytest.mark.parametrize("state", list(ExtractionState))
def test_failure_factory_obeys_extraction_state_error_truth_table(
    state: ExtractionState, failure: SafeExtractionFailure | None
) -> None:
    kwargs = {
        "run_id": RUN_ID,
        "source_alias": SOURCE,
        "institution_alias": INSTITUTION,
        "business_date": BUSINESS_DATE,
        "state": state,
        "stage": ExtractionStage.SOURCE_RESULT,
        "attempt": 1,
        "duration_ms": 1,
        "failure": failure,
    }

    valid = (state in {ExtractionState.STARTED, ExtractionState.SUCCEEDED}) == (failure is None)
    if valid:
        expected = None if failure is None else SmartBiErrorCode.TRANSIENT_FAILURE
        assert SmartBiExtractionEvent.from_failure(**kwargs).safe_error_code is expected
    else:
        with pytest.raises(ValueError, match="safe_error_code|state"):
            SmartBiExtractionEvent.from_failure(**kwargs)


def _tool_presence_health_event(
    tool_version: str | None,
    tool_state: ExpiryState,
    credential_state: ExpiryState,
) -> SmartBiHealthEvent:
    alerts: list[AlertCode] = []
    for expiry_state, expired, near in (
        (tool_state, AlertCode.TOOL_EXPIRED, AlertCode.TOOL_NEAR_EXPIRY),
        (
            credential_state,
            AlertCode.CREDENTIAL_EXPIRED,
            AlertCode.CREDENTIAL_NEAR_EXPIRY,
        ),
    ):
        if expiry_state is ExpiryState.EXPIRED:
            alerts.append(expired)
        elif expiry_state is ExpiryState.NEAR_EXPIRY:
            alerts.append(near)
    state = (
        HealthState.UNHEALTHY
        if any(alert in {AlertCode.TOOL_EXPIRED, AlertCode.CREDENTIAL_EXPIRED} for alert in alerts)
        else HealthState.DEGRADED
        if alerts
        else HealthState.HEALTHY
    )
    return health_event(
        state=state,
        tool_version=tool_version,
        tool_expiry_state=tool_state,
        credential_expiry_state=credential_state,
        alert_codes=tuple(alerts),
    )


@pytest.mark.parametrize("tool_version", [None, "1.0.0"])
@pytest.mark.parametrize("tool_state", list(ExpiryState))
@pytest.mark.parametrize("credential_state", list(ExpiryState))
def test_public_health_tool_presence_truth_table(
    tool_version: str | None,
    tool_state: ExpiryState,
    credential_state: ExpiryState,
) -> None:
    valid = (
        tool_version is None
        and tool_state is ExpiryState.UNKNOWN
        and credential_state is ExpiryState.UNKNOWN
    ) or (
        tool_version is not None
        and tool_state is not ExpiryState.UNKNOWN
        and credential_state is not ExpiryState.UNKNOWN
    )

    if valid:
        event = _tool_presence_health_event(tool_version, tool_state, credential_state)
        assert event.tool_version == tool_version
        assert event.tool_expiry_state is tool_state
        assert event.credential_expiry_state is credential_state
    else:
        with pytest.raises(ValueError, match="tool_version|expiry"):
            _tool_presence_health_event(tool_version, tool_state, credential_state)


@pytest.mark.parametrize(
    "tool_delta",
    [timedelta(seconds=0), timedelta(days=7), timedelta(days=8)],
)
@pytest.mark.parametrize(
    "credential_delta",
    [timedelta(seconds=0), timedelta(days=7), timedelta(days=8)],
)
def test_health_factory_emits_only_complete_present_tool_evidence(
    tool_delta: timedelta, credential_delta: timedelta
) -> None:
    event = evaluate_health(
        tool_health=tool_health(
            tool_expires_at=NOW + tool_delta,
            credential_expires_at=NOW + credential_delta,
        )
    )

    assert event.tool_version == "1.0.0"
    assert event.tool_expiry_state is not ExpiryState.UNKNOWN
    assert event.credential_expiry_state is not ExpiryState.UNKNOWN


class HostileFailureCode(str):
    calls = 0

    def _attack(self) -> None:
        type(self).calls += 1
        raise RuntimeError("pass" + "word=HOSTILE-FAILURE-CODE")

    def __hash__(self) -> int:
        self._attack()

    def __repr__(self) -> str:
        self._attack()

    def __str__(self) -> str:
        self._attack()


def _forged_failure_with_hostile_code() -> SafeExtractionFailure:
    failure = object.__new__(SafeExtractionFailure)
    object.__setattr__(failure, "code", HostileFailureCode("SMARTBI_TIMEOUT"))
    object.__setattr__(failure, "retryable", True)
    return failure


def test_hostile_failure_code_is_non_echoing_across_all_task9_boundaries() -> None:
    HostileFailureCode.calls = 0
    failure = _forged_failure_with_hostile_code()

    assert map_smartbi_error(failure) is SmartBiErrorCode.UNMAPPED_SOURCE_ERROR
    extraction = SmartBiExtractionEvent.from_failure(
        run_id=RUN_ID,
        source_alias=SOURCE,
        institution_alias=INSTITUTION,
        business_date=BUSINESS_DATE,
        state=ExtractionState.FAILED,
        stage=ExtractionStage.SOURCE_RESULT,
        attempt=1,
        duration_ms=1,
        failure=failure,
    )
    health = evaluate_health(failure=failure)

    assert extraction.safe_error_code is SmartBiErrorCode.UNMAPPED_SOURCE_ERROR
    assert health.safe_error_code is SmartBiErrorCode.UNMAPPED_SOURCE_ERROR
    assert HostileFailureCode.calls == 0
    for rendered in (repr(extraction.as_dict()), repr(health.as_dict())):
        assert "HOSTILE-FAILURE-CODE" not in rendered
        assert "password" not in rendered
