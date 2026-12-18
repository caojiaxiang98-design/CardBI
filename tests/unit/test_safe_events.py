from datetime import date, datetime, timezone
import json

import pytest

from cardbi.connector.models import ExtractionRequest, ExtractionResult, ExtractionStatus
from cardbi.contracts.batch import BatchIdentity
from cardbi.ingestion.raw_manifest import RawManifestV1
from cardbi.observability.safe_events import (
    EventStage,
    InputCommitEvent,
    InstitutionAlias,
    PersistenceEventCode,
    RawPackageEvent,
    SafeErrorCode,
    SourceAlias,
)


def test_input_commit_event_contains_only_allowlisted_aggregate_fields() -> None:
    event = InputCommitEvent(
        run_id="01K5N7PYN6H0W7M4G3N9C3D2AA",
        source_alias="source.card-order2",
        institution_alias="institution.aub",
        business_date=date(2026, 9, 1),
        stage=EventStage.INPUT_COMMIT_RETRYING,
        attempt_number=2,
        accepted_count=10,
        duplicate_count=1,
        conflict_count=0,
        quarantined_count=0,
        safe_error_code=PersistenceEventCode.DEADLOCK,
    )

    assert event.as_dict() == {
        "run_id": "01K5N7PYN6H0W7M4G3N9C3D2AA",
        "source_alias": "source.card-order2",
        "institution_alias": "institution.aub",
        "business_date": "2026-09-01",
        "stage": "input_commit_retrying",
        "attempt_number": 2,
        "accepted_count": 10,
        "duplicate_count": 1,
        "conflict_count": 0,
        "quarantined_count": 0,
        "safe_error_code": "DEADLOCK",
    }


WINDOWS_PATH = r"C:\Us" + r"ers\operator\exports\card-orders.csv"
UNIX_PATH = "/var/lib/cardbi/exports/card-orders.csv"
QUERY_DATA = "account_id=customer-42&business_date=2026-08-01"
MASKED_CARD = "622202******4242"
AUTH_VALUE = "authorization" + "_code=AUTH-908172"
DSN_VALUE = "mysql" + "://cardbi:secret@database.internal/cardbi"
SENSITIVE_VALUES = (
    WINDOWS_PATH,
    UNIX_PATH,
    QUERY_DATA,
    MASKED_CARD,
    AUTH_VALUE,
    DSN_VALUE,
    "unsafe\nvalue",
    "unsafe\x00value",
)


def sensitive_manifest() -> RawManifestV1:
    return RawManifestV1.model_validate(
        {
            "contract_version": 1,
            "run_id": "01K5N7PYN6H0W7M4G3N9C3D2AA",
            "source_resource_id": WINDOWS_PATH,
            "source_name": QUERY_DATA,
            "institution_id": "institution-internal-109",
            "business_date": "2026-08-01",
            "extractor_type": DSN_VALUE,
            "extractor_version": "1.0.0",
            "source_tool_version": "test-only",
            "started_at": "2026-08-01T01:00:00Z",
            "finished_at": "2026-08-01T01:01:00Z",
            "raw_row_count": 2,
            "data_file": "data.csv",
            "data_file_size": 256,
            "data_file_sha256": "a" * 64,
            "columns": [MASKED_CARD, AUTH_VALUE],
            "status": "success",
            "safe_error_code": None,
            "attempt": 1,
            "source_node_id": UNIX_PATH,
            "classification": "sensitive",
        }
    )


def test_manifest_event_serializes_only_allowlisted_safe_fields() -> None:
    event = RawPackageEvent.from_manifest(
        sensitive_manifest(),
        source_alias=SourceAlias("source.orders-primary"),
        institution_alias=InstitutionAlias("institution.primary-109"),
        stage=EventStage.RAW_PACKAGE_VERIFIED,
        duration_ms=1250,
        parsed_row_count=2,
    )

    payload = event.as_dict()

    assert payload == {
        "run_id": "01K5N7PYN6H0W7M4G3N9C3D2AA",
        "source_alias": "source.orders-primary",
        "institution_alias": "institution.primary-109",
        "business_date": "2026-08-01",
        "stage": "raw_package_verified",
        "duration_ms": 1250,
        "raw_row_count": 2,
        "parsed_row_count": 2,
        "safe_error_code": None,
    }
    serialized = repr(payload)
    assert all(value not in serialized for value in SENSITIVE_VALUES)


def test_extraction_event_ignores_query_credentials_and_package_path() -> None:
    request = ExtractionRequest(
        batch_identity=BatchIdentity(
            source_resource_id=DSN_VALUE,
            institution_id="institution-internal-109",
            business_date=date(2026, 8, 1),
        ),
        run_id="01K5N7PYN6H0W7M4G3N9C3D2AB",
        attempt=1,
        source_parameters={
            "query": QUERY_DATA,
            "card": MASKED_CARD,
            "authorization": AUTH_VALUE,
        },
    )
    result = ExtractionResult(
        status=ExtractionStatus.PACKAGED,
        package_directory="raw/2026-08-01/01K5N7PYN6H0W7M4G3N9C3D2AB",
        raw_row_count=3,
        started_at=datetime(2026, 8, 1, 1, tzinfo=timezone.utc),
        finished_at=datetime(2026, 8, 1, 1, 0, 2, tzinfo=timezone.utc),
        safe_error_code=None,
    )

    payload = RawPackageEvent.from_extraction(
        request,
        result,
        source_alias=SourceAlias("source.orders-primary"),
        institution_alias=InstitutionAlias("institution.primary-109"),
        stage=EventStage.SOURCE_PACKAGED,
        duration_ms=2000,
    ).as_dict()

    assert payload["raw_row_count"] == 3
    serialized = repr(payload)
    assert all(value not in serialized for value in SENSITIVE_VALUES)
    assert result.package_directory not in serialized


def assert_exception_does_not_echo(exc: BaseException, sensitive_value: str) -> None:
    message = str(exc)
    escaped = sensitive_value.encode("unicode_escape").decode("ascii")
    assert sensitive_value not in message
    assert repr(sensitive_value) not in message
    assert escaped not in message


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
def test_aliases_reject_str_subclasses_and_emit_exact_safe_primitives(
    constructor: type[SourceAlias] | type[InstitutionAlias], safe_value: str
) -> None:
    with pytest.raises(TypeError) as exc_info:
        constructor(HostileAliasString(safe_value))

    assert "REJECTED-CONTAMINATION" not in repr(exc_info.value)
    source = SourceAlias("source.safe")
    institution = InstitutionAlias("institution.safe")
    assert type(source.value) is str
    assert type(institution.value) is str
    payload = {"source_alias": source.value, "institution_alias": institution.value}
    assert "REJECTED-CONTAMINATION" not in repr(payload)
    assert "REJECTED-CONTAMINATION" not in json.dumps(payload)


def construct_semantic_field(field_name: str, sensitive_value: str) -> object:
    if field_name == "run_id":
        return RawPackageEvent(
            run_id=sensitive_value,
            source_alias=SourceAlias("source.orders-primary"),
            institution_alias=InstitutionAlias("institution.primary-109"),
            business_date=date(2026, 8, 1),
            stage=EventStage.RAW_PACKAGE_VERIFIED,
            duration_ms=10,
            raw_row_count=0,
            parsed_row_count=None,
            safe_error_code=None,
        )
    if field_name == "source_alias":
        return SourceAlias(sensitive_value)
    if field_name == "institution_alias":
        return InstitutionAlias(sensitive_value)
    if field_name == "stage":
        return EventStage(sensitive_value)
    if field_name == "safe_error_code":
        return SafeErrorCode(sensitive_value)
    raise AssertionError("unknown test field")


@pytest.mark.parametrize(
    "field_name", ["run_id", "source_alias", "institution_alias", "stage", "safe_error_code"]
)
@pytest.mark.parametrize("sensitive_value", SENSITIVE_VALUES)
def test_every_emitted_text_field_semantic_constructor_rejects_without_echoing(
    field_name: str, sensitive_value: str
) -> None:
    with pytest.raises((TypeError, ValueError)) as exc_info:
        construct_semantic_field(field_name, sensitive_value)

    assert_exception_does_not_echo(exc_info.value, sensitive_value)


def test_closed_enums_provide_safe_parse_factories() -> None:
    assert callable(getattr(EventStage, "parse", None))
    assert callable(getattr(SafeErrorCode, "parse", None))
    assert EventStage.parse("raw_package_verified") is EventStage.RAW_PACKAGE_VERIFIED
    assert SafeErrorCode.parse("SOURCE_TIMEOUT") is SafeErrorCode.SOURCE_TIMEOUT


@pytest.mark.parametrize("sensitive_value", SENSITIVE_VALUES)
@pytest.mark.parametrize("parser", [EventStage.parse, SafeErrorCode.parse])
def test_closed_enum_parsers_reject_without_echoing(parser: object, sensitive_value: str) -> None:
    with pytest.raises((TypeError, ValueError)) as exc_info:
        parser(sensitive_value)  # type: ignore[operator]

    assert_exception_does_not_echo(exc_info.value, sensitive_value)


@pytest.mark.parametrize("sensitive_value", SENSITIVE_VALUES)
def test_manifest_unknown_error_maps_to_safe_unmapped_code(sensitive_value: str) -> None:
    manifest = sensitive_manifest().model_copy(update={"safe_error_code": sensitive_value})

    event = RawPackageEvent.from_manifest(
        manifest,
        source_alias=SourceAlias("source.orders-primary"),
        institution_alias=InstitutionAlias("institution.primary-109"),
        stage=EventStage.SOURCE_FAILED,
        duration_ms=10,
    )

    payload = event.as_dict()
    assert payload["safe_error_code"] == "UNMAPPED_SOURCE_ERROR"
    assert sensitive_value not in repr(payload)


@pytest.mark.parametrize("sensitive_value", SENSITIVE_VALUES[:6])
def test_extraction_unknown_error_maps_to_safe_unmapped_code(sensitive_value: str) -> None:
    request = ExtractionRequest(
        batch_identity=BatchIdentity(
            source_resource_id="resource-card-order-2",
            institution_id="institution-internal-109",
            business_date=date(2026, 8, 1),
        ),
        run_id="01K5N7PYN6H0W7M4G3N9C3D2AC",
        attempt=1,
        source_parameters={},
    )
    result = ExtractionResult(
        status=ExtractionStatus.FAILED,
        package_directory=None,
        raw_row_count=0,
        started_at=datetime(2026, 8, 1, 1, tzinfo=timezone.utc),
        finished_at=datetime(2026, 8, 1, 1, 0, 2, tzinfo=timezone.utc),
        safe_error_code=sensitive_value,
    )

    event = RawPackageEvent.from_extraction(
        request,
        result,
        source_alias=SourceAlias("source.orders-primary"),
        institution_alias=InstitutionAlias("institution.primary-109"),
        stage=EventStage.SOURCE_FAILED,
        duration_ms=2000,
    )

    payload = event.as_dict()
    assert payload["safe_error_code"] == "UNMAPPED_SOURCE_ERROR"
    assert sensitive_value not in repr(payload)


def test_event_rejects_datetime_as_business_date() -> None:
    with pytest.raises(TypeError, match="business_date"):
        RawPackageEvent(
            run_id="01K5N7PYN6H0W7M4G3N9C3D2AA",
            source_alias=SourceAlias("source.orders-primary"),
            institution_alias=InstitutionAlias("institution.primary-109"),
            business_date=datetime(2026, 8, 1, 12, 34, 56),  # type: ignore[arg-type]
            stage=EventStage.RAW_PACKAGE_VERIFIED,
            duration_ms=10,
            raw_row_count=0,
            parsed_row_count=None,
            safe_error_code=None,
        )
