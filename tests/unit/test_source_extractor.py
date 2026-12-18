import ast
from dataclasses import FrozenInstanceError
from datetime import date, datetime, timedelta, timezone
from importlib.util import find_spec
from pathlib import Path
from typing import Any

import pytest

from cardbi.connector.models import ExtractionRequest, ExtractionResult, ExtractionStatus
from cardbi.connector.source_extractor import SourceExtractor
from cardbi.ingestion.raw_manifest import BatchIdentity


def test_connector_contract_does_not_import_ingestion() -> None:
    connector_spec = find_spec("cardbi.connector")
    assert connector_spec is not None
    assert connector_spec.submodule_search_locations is not None
    connector_root = Path(next(iter(connector_spec.submodule_search_locations)))

    imported_modules: set[str] = set()
    for module_path in connector_root.glob("*.py"):
        tree = ast.parse(module_path.read_text(encoding="utf-8"))
        imported_modules.update(
            node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        )
        imported_modules.update(
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        )

    assert not any(name.startswith("cardbi.ingestion") for name in imported_modules)


def test_ingestion_reexports_neutral_batch_identity() -> None:
    from cardbi.contracts.batch import BatchIdentity as ContractBatchIdentity

    assert BatchIdentity is ContractBatchIdentity


def request_fixture(
    *, run_id: str = "run-a", attempt: int = 1, source_parameters: dict[str, str] | None = None
) -> ExtractionRequest:
    return ExtractionRequest(
        batch_identity=BatchIdentity(
            source_resource_id="00123",
            institution_id="00456",
            business_date=date(2026, 8, 1),
        ),
        run_id=run_id,
        attempt=attempt,
        source_parameters=source_parameters or {"report": "daily"},
    )


class SyntheticExtractor:
    def extract(self, request: ExtractionRequest) -> ExtractionResult:
        return ExtractionResult(
            status=ExtractionStatus.PACKAGED,
            package_directory=f"{request.run_id}/attempt-{request.attempt}",
            raw_row_count=2,
            started_at=datetime(2026, 8, 1, 1, tzinfo=timezone.utc),
            finished_at=datetime(2026, 8, 1, 1, 1, tzinfo=timezone.utc),
            safe_error_code=None,
        )


def result_fixture(**updates: object) -> ExtractionResult:
    values: dict[str, object] = {
        "status": ExtractionStatus.PACKAGED,
        "package_directory": "run-a/attempt-1",
        "raw_row_count": 2,
        "started_at": datetime(2026, 8, 1, 1, tzinfo=timezone.utc),
        "finished_at": datetime(2026, 8, 1, 1, 1, tzinfo=timezone.utc),
        "safe_error_code": None,
    }
    values.update(updates)
    return ExtractionResult(**values)  # type: ignore[arg-type]


def test_extraction_request_separates_batch_identity_run_and_attempt() -> None:
    first = request_fixture()
    retry = request_fixture(attempt=2)
    separate_run = request_fixture(run_id="run-b")

    assert first.batch_identity == retry.batch_identity == separate_run.batch_identity
    assert first.run_id == retry.run_id
    assert first.attempt != retry.attempt
    assert first.run_id != separate_run.run_id


def test_extraction_request_preserves_string_ids_and_copies_immutable_parameters() -> None:
    source_parameters = {"source_node_id": "00007"}
    request = request_fixture(source_parameters=source_parameters)
    source_parameters["source_node_id"] = "changed"

    assert request.batch_identity.source_resource_id == "00123"
    assert request.batch_identity.institution_id == "00456"
    assert request.source_parameters["source_node_id"] == "00007"
    with pytest.raises(TypeError):
        request.source_parameters["source_node_id"] = "changed"  # type: ignore[index]


@pytest.mark.parametrize(
    ("field_name", "invalid_value"),
    [
        ("source_resource_id", ""),
        ("source_resource_id", 123),
        ("institution_id", ""),
        ("institution_id", 456),
        ("business_date", "2026-08-01"),
        ("business_date", datetime(2026, 8, 1, tzinfo=timezone.utc)),
    ],
)
def test_batch_identity_rejects_invalid_runtime_values(
    field_name: str, invalid_value: object
) -> None:
    values: dict[str, object] = {
        "source_resource_id": "00123",
        "institution_id": "00456",
        "business_date": date(2026, 8, 1),
    }
    values[field_name] = invalid_value

    with pytest.raises((TypeError, ValueError), match=field_name):
        BatchIdentity(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize("run_id", ["", 123])
def test_extraction_request_rejects_invalid_run_id(run_id: object) -> None:
    with pytest.raises((TypeError, ValueError), match="run_id"):
        request_fixture(run_id=run_id)  # type: ignore[arg-type]


@pytest.mark.parametrize("attempt", [0, -1, True, 1.5, "1"])
def test_extraction_request_rejects_nonpositive_or_nonstrict_attempt(attempt: object) -> None:
    with pytest.raises((TypeError, ValueError), match="attempt"):
        request_fixture(attempt=attempt)  # type: ignore[arg-type]


def test_extraction_request_rejects_non_batch_identity() -> None:
    with pytest.raises(TypeError, match="batch_identity"):
        ExtractionRequest(
            batch_identity=object(),  # type: ignore[arg-type]
            run_id="run-a",
            attempt=1,
            source_parameters={},
        )


@pytest.mark.parametrize(
    "source_parameters",
    [
        {1: "value"},
        {"name": 1},
        {"name": ["mutable"]},
        [("name", "value")],
    ],
)
def test_extraction_request_rejects_non_string_or_non_mapping_parameters(
    source_parameters: object,
) -> None:
    with pytest.raises(TypeError, match="source_parameters"):
        request_fixture(source_parameters=source_parameters)  # type: ignore[arg-type]


def test_parameter_validation_error_does_not_expose_sensitive_value() -> None:
    sensitive_value = "credential-value-must-not-leak"

    with pytest.raises(TypeError) as error:
        request_fixture(source_parameters={"query": [sensitive_value]})  # type: ignore[dict-item]

    assert sensitive_value not in str(error.value)


def test_request_and_result_are_frozen_value_objects() -> None:
    request = request_fixture()
    result = SyntheticExtractor().extract(request)

    with pytest.raises(FrozenInstanceError):
        request.run_id = "changed"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        result.raw_row_count = 3  # type: ignore[misc]


def test_extraction_status_contains_only_source_extraction_states() -> None:
    assert {status.value for status in ExtractionStatus} == {
        "pending",
        "running",
        "extracted",
        "packaged",
        "failed",
    }


@pytest.mark.parametrize(
    "package_directory",
    [
        "",
        "/tmp/package",
        "C:\\package",
        "C:package",
        ".",
        "./package",
        "package/.",
        "..",
        "../package",
        "package/../escape",
        "package\\nested",
        "package/nested\\mixed",
        "package//nested",
    ],
)
def test_packaged_result_rejects_noncanonical_package_directory(
    package_directory: str,
) -> None:
    with pytest.raises(
        ValueError, match="package_directory must be a canonical POSIX relative path"
    ):
        result_fixture(package_directory=package_directory)


def test_packaged_result_accepts_canonical_posix_relative_package_directory() -> None:
    result = result_fixture(package_directory="source/2026-08-01/run-a")

    assert result.package_directory == "source/2026-08-01/run-a"


@pytest.mark.parametrize(
    ("status", "updates"),
    [
        (
            ExtractionStatus.PENDING,
            {
                "package_directory": None,
                "raw_row_count": 0,
                "started_at": None,
                "finished_at": None,
            },
        ),
        (
            ExtractionStatus.RUNNING,
            {"package_directory": None, "finished_at": None},
        ),
        (
            ExtractionStatus.EXTRACTED,
            {"package_directory": None},
        ),
        (ExtractionStatus.PACKAGED, {}),
        (
            ExtractionStatus.FAILED,
            {
                "package_directory": None,
                "raw_row_count": 0,
                "safe_error_code": "SOURCE_TIMEOUT",
            },
        ),
    ],
)
def test_result_accepts_each_documented_synchronous_state(
    status: ExtractionStatus, updates: dict[str, object]
) -> None:
    result = result_fixture(status=status, **updates)

    assert result.status is status


@pytest.mark.parametrize("raw_row_count", [-1, True, 1.5, "1"])
def test_result_rejects_negative_or_nonstrict_row_count(raw_row_count: object) -> None:
    with pytest.raises((TypeError, ValueError), match="raw_row_count"):
        result_fixture(raw_row_count=raw_row_count)


@pytest.mark.parametrize(
    ("field_name", "timestamp"),
    [
        ("started_at", datetime(2026, 8, 1, 1)),
        ("finished_at", datetime(2026, 8, 1, 1, 1)),
        ("started_at", datetime(2026, 8, 1, 9, tzinfo=timezone(timedelta(hours=8)))),
        ("finished_at", datetime(2026, 8, 1, 9, 1, tzinfo=timezone(timedelta(hours=8)))),
    ],
)
def test_result_rejects_non_utc_timestamps(field_name: str, timestamp: datetime) -> None:
    with pytest.raises(ValueError, match=f"{field_name} must be UTC-aware"):
        result_fixture(**{field_name: timestamp})


def test_result_rejects_finish_before_start() -> None:
    with pytest.raises(ValueError, match="finished_at must not be earlier than started_at"):
        result_fixture(finished_at=datetime(2026, 8, 1, 0, 59, tzinfo=timezone.utc))


@pytest.mark.parametrize(
    ("status", "updates", "message"),
    [
        (
            ExtractionStatus.PENDING,
            {"started_at": datetime(2026, 8, 1, 1, tzinfo=timezone.utc)},
            "pending result",
        ),
        (ExtractionStatus.PENDING, {"raw_row_count": 1}, "pending result"),
        (ExtractionStatus.RUNNING, {"started_at": None}, "running result"),
        (
            ExtractionStatus.RUNNING,
            {"finished_at": datetime(2026, 8, 1, 1, 1, tzinfo=timezone.utc)},
            "running result",
        ),
        (ExtractionStatus.EXTRACTED, {"finished_at": None}, "extracted result"),
        (ExtractionStatus.EXTRACTED, {"package_directory": "package"}, "extracted result"),
        (ExtractionStatus.PACKAGED, {"package_directory": None}, "packaged result"),
        (ExtractionStatus.PACKAGED, {"finished_at": None}, "packaged result"),
        (
            ExtractionStatus.FAILED,
            {"package_directory": "package", "safe_error_code": "FAILED"},
            "failed result",
        ),
        (ExtractionStatus.FAILED, {"safe_error_code": None}, "failed result"),
        (ExtractionStatus.FAILED, {"safe_error_code": ""}, "safe_error_code"),
        (ExtractionStatus.FAILED, {"safe_error_code": "BAD\nDETAIL"}, "safe_error_code"),
        (
            ExtractionStatus.FAILED,
            {"finished_at": None, "safe_error_code": "FAILED"},
            "failed result",
        ),
        (
            ExtractionStatus.RUNNING,
            {
                "package_directory": None,
                "safe_error_code": "FAILED",
                "finished_at": None,
            },
            "non-failed result",
        ),
    ],
)
def test_result_rejects_status_invariant_violations(
    status: ExtractionStatus, updates: dict[str, object], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        result_fixture(status=status, **updates)


def test_result_rejects_non_status_value_without_echoing_it() -> None:
    sensitive_value = "credential-value-must-not-leak"

    with pytest.raises(TypeError, match="status must be an ExtractionStatus") as error:
        result_fixture(status=sensitive_value)

    assert sensitive_value not in str(error.value)


def test_synthetic_extractor_satisfies_protocol() -> None:
    extractor: SourceExtractor = SyntheticExtractor()
    result = extractor.extract(request_fixture())

    assert result.status is ExtractionStatus.PACKAGED
    assert result.package_directory == "run-a/attempt-1"


def test_protocol_return_value_exposes_complete_result_contract() -> None:
    extractor: SourceExtractor = SyntheticExtractor()
    result: Any = extractor.extract(request_fixture())

    assert result.raw_row_count == 2
    assert result.started_at == datetime(2026, 8, 1, 1, tzinfo=timezone.utc)
    assert result.finished_at == datetime(2026, 8, 1, 1, 1, tzinfo=timezone.utc)
    assert result.safe_error_code is None
    assert result.attempts_used is None
    assert result.source_tool_version is None
    assert result.source_tool_expires_at is None
    assert result.recovery_action is None


def test_result_accepts_safe_source_attempt_metadata() -> None:
    expires_at = datetime(2026, 8, 2, tzinfo=timezone.utc)

    result = result_fixture(
        attempts_used=2,
        source_tool_version="smartbi-cli-1.2.3",
        source_tool_expires_at=expires_at,
    )

    assert result.attempts_used == 2
    assert result.source_tool_version == "smartbi-cli-1.2.3"
    assert result.source_tool_expires_at == expires_at


def test_recovery_action_is_explicit_only_for_extracted_no_op() -> None:
    result = result_fixture(
        status=ExtractionStatus.EXTRACTED,
        package_directory=None,
        raw_row_count=0,
        recovery_action="already_acknowledged",
    )

    assert result.recovery_action == "already_acknowledged"
    with pytest.raises(ValueError, match="recovery_action"):
        result_fixture(recovery_action="already_acknowledged")


@pytest.mark.parametrize("attempts_used", [0, -1, True, 1.5, "1"])
def test_result_rejects_nonpositive_or_nonstrict_attempts_used(attempts_used: object) -> None:
    with pytest.raises((TypeError, ValueError), match="attempts_used"):
        result_fixture(attempts_used=attempts_used)


@pytest.mark.parametrize("source_tool_version", ["", 123])
def test_result_rejects_invalid_source_tool_version(source_tool_version: object) -> None:
    with pytest.raises((TypeError, ValueError), match="source_tool_version"):
        result_fixture(source_tool_version=source_tool_version)


@pytest.mark.parametrize(
    "source_tool_expires_at",
    [
        "2026-08-02T00:00:00Z",
        datetime(2026, 8, 2),
        datetime(2026, 8, 2, 8, tzinfo=timezone(timedelta(hours=8))),
    ],
)
def test_result_rejects_non_datetime_or_non_utc_tool_expiry(
    source_tool_expires_at: object,
) -> None:
    with pytest.raises((TypeError, ValueError), match="source_tool_expires_at"):
        result_fixture(source_tool_expires_at=source_tool_expires_at)


@pytest.mark.parametrize(
    ("status", "updates"),
    [
        (ExtractionStatus.PENDING, {"attempts_used": 1}),
        (ExtractionStatus.PENDING, {"source_tool_version": "1.2.3"}),
        (
            ExtractionStatus.RUNNING,
            {"source_tool_expires_at": datetime(2026, 8, 2, tzinfo=timezone.utc)},
        ),
    ],
)
def test_result_rejects_completion_metadata_before_extraction_finishes(
    status: ExtractionStatus, updates: dict[str, object]
) -> None:
    base_updates: dict[str, object] = {
        "package_directory": None,
        "raw_row_count": 0,
        "started_at": None,
        "finished_at": None,
    }
    if status is ExtractionStatus.RUNNING:
        base_updates["started_at"] = datetime(2026, 8, 1, 1, tzinfo=timezone.utc)
    base_updates.update(updates)

    with pytest.raises(ValueError, match="metadata"):
        result_fixture(status=status, **base_updates)
