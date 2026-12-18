from dataclasses import fields
from datetime import date, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from cardbi.ingestion.raw_manifest import BatchIdentity, RawManifestV1
from cardbi.ingestion.raw_package import RawPackagePaths, RawSourceEvidencePaths
import cardbi.ingestion.raw_manifest as manifest_module
import json


def test_source_v2_is_strict_frozen_and_exact() -> None:
    payload = json.loads(
        (Path(__file__).parents[1] / "fixtures/raw_package_v2/source-evidence.json").read_bytes()
    )
    model = manifest_module.SourceEvidenceV2.model_validate(payload)
    assert model.model_dump(mode="json") == payload
    with pytest.raises(ValidationError):
        model.encoding = "gb18030"
    for field, value in [
        ("schema_version", True),
        ("schema_version", 2.0),
        ("schema_version", "2"),
        ("file_size", "7"),
        ("encoding", "UTF-8"),
        ("reported_version", "bad\nversion"),
        ("reported_version", "x" * 257),
        ("executable_sha256", "bad"),
        ("encoding_contract", "unknown"),
        ("extra", 1),
    ]:
        with pytest.raises(ValueError):
            manifest_module.SourceEvidenceV2.model_validate({**payload, field: value})


@pytest.mark.parametrize("version", [True, 1.0, "1", 2.0, "2", 3, None])
def test_source_schema_dispatch_rejects_coercion(version: object) -> None:
    payload = {
        "schema_version": version,
        "file": "source-export.csv",
        "digest_file": "source-export.csv.sha256",
        "encoding": "gb18030",
        "file_size": 7,
        "sha256": "a" * 64,
        "retention": "raw-package",
    }
    with pytest.raises(ValueError):
        manifest_module.parse_source_evidence(json.dumps(payload).encode())


def test_source_schema_dispatch_rejects_duplicate_keys() -> None:
    with pytest.raises(ValueError):
        manifest_module.parse_source_evidence(b'{"schema_version":2,"schema_version":1}')


def valid_manifest() -> dict[str, object]:
    return {
        "contract_version": 1,
        "run_id": "01K5N7PYN6H0W7M4G3N9C3D2AA",
        "source_resource_id": "resource-card-order-2",
        "source_name": "synthetic-card-order-2",
        "institution_id": "101590000109",
        "business_date": "2026-08-01",
        "extractor_type": "synthetic-test",
        "extractor_version": "1.0.0",
        "source_tool_version": "test-only",
        "started_at": "2026-08-01T01:00:00Z",
        "finished_at": "2026-08-01T01:01:00Z",
        "raw_row_count": 2,
        "data_file": "data.csv",
        "data_file_size": 256,
        "data_file_sha256": "a" * 64,
        "columns": ["交易时间", "系统流水号", "机构编号"],
        "status": "success",
        "safe_error_code": None,
        "attempt": 1,
        "source_node_id": "test-node",
        "classification": "sensitive",
    }


def test_manifest_accepts_contract_v1() -> None:
    model = RawManifestV1.model_validate(valid_manifest())
    assert model.business_date == date(2026, 8, 1)
    assert model.started_at.tzinfo == timezone.utc


def test_manifest_rejects_unknown_contract_version() -> None:
    payload = valid_manifest()
    payload["contract_version"] = 2
    with pytest.raises(ValidationError):
        RawManifestV1.model_validate(payload)


def test_manifest_rejects_non_hex_sha256() -> None:
    payload = valid_manifest()
    payload["data_file_sha256"] = "z" * 64
    with pytest.raises(ValidationError):
        RawManifestV1.model_validate(payload)


def test_manifest_rejects_finish_before_start() -> None:
    payload = valid_manifest()
    payload["finished_at"] = "2026-08-01T00:59:00Z"
    with pytest.raises(ValidationError):
        RawManifestV1.model_validate(payload)


@pytest.mark.parametrize(
    ("field_name", "invalid_value"),
    [
        ("attempt", 0),
        ("raw_row_count", -1),
        ("data_file_size", -1),
        ("columns", []),
        ("columns", ["机构编号", "机构编号"]),
        ("started_at", "2026-08-01T01:00:00"),
        ("finished_at", "2026-08-01T01:01:00+08:00"),
        ("status", "failed"),
    ],
)
def test_manifest_rejects_invalid_constrained_fields(
    field_name: str, invalid_value: object
) -> None:
    payload = valid_manifest()
    payload[field_name] = invalid_value
    with pytest.raises(ValidationError):
        RawManifestV1.model_validate(payload)


@pytest.mark.parametrize("field_name", ["attempt", "raw_row_count", "data_file_size"])
@pytest.mark.parametrize("invalid_value", [True, "2", 1.5])
def test_manifest_rejects_coercive_integer_inputs(field_name: str, invalid_value: object) -> None:
    payload = valid_manifest()
    payload[field_name] = invalid_value
    with pytest.raises(ValidationError):
        RawManifestV1.model_validate(payload)


def test_manifest_rejects_unknown_fields() -> None:
    payload = valid_manifest()
    payload["unexpected"] = "value"
    with pytest.raises(ValidationError):
        RawManifestV1.model_validate(payload)


@pytest.mark.parametrize(
    "updates",
    [
        {"data_file": "other.csv"},
        {"status": "success", "raw_row_count": 0},
        {"status": "zero_rows", "raw_row_count": 2},
    ],
)
def test_manifest_rejects_filename_and_status_row_mismatches(
    updates: dict[str, object],
) -> None:
    payload = valid_manifest()
    payload.update(updates)
    with pytest.raises(ValidationError):
        RawManifestV1.model_validate(payload)


def test_manifest_and_batch_identity_are_immutable() -> None:
    manifest = RawManifestV1.model_validate(valid_manifest())
    with pytest.raises(ValidationError):
        manifest.run_id = "replacement"

    identity = manifest.batch_identity
    assert identity == BatchIdentity(
        source_resource_id="resource-card-order-2",
        institution_id="101590000109",
        business_date=date(2026, 8, 1),
    )
    assert [field.name for field in fields(identity)] == [
        "source_resource_id",
        "institution_id",
        "business_date",
    ]


def test_manifest_columns_are_deeply_immutable_and_serialize_as_json_array() -> None:
    manifest = RawManifestV1.model_validate(valid_manifest())

    assert manifest.columns == ("交易时间", "系统流水号", "机构编号")
    with pytest.raises(AttributeError):
        manifest.columns.append("new-column")  # type: ignore[attr-defined]
    assert manifest.model_dump(mode="json")["columns"] == [
        "交易时间",
        "系统流水号",
        "机构编号",
    ]


def test_raw_package_paths_are_fixed_beneath_package_root(tmp_path: Path) -> None:
    paths = RawPackagePaths.from_root(tmp_path)
    assert paths.manifest == tmp_path / "manifest.json"
    assert paths.data == tmp_path / "data.csv"
    assert paths.cli_result == tmp_path / "cli-result.json"
    assert paths.digest == tmp_path / "data.csv.sha256"
    assert paths.complete == tmp_path / "COMPLETE"
    assert all(
        path.parent == tmp_path
        for path in (
            paths.manifest,
            paths.data,
            paths.cli_result,
            paths.digest,
            paths.complete,
        )
    )


def test_raw_package_paths_reject_mixed_roots(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="fixed files beneath one package root"):
        RawPackagePaths(
            manifest=tmp_path / "manifest.json",
            data=tmp_path / "data.csv",
            cli_result=tmp_path / "cli-result.json",
            digest=tmp_path / "data.csv.sha256",
            complete=tmp_path.parent / "COMPLETE",
        )


def test_raw_source_evidence_paths_are_fixed_beneath_package_root(tmp_path: Path) -> None:
    paths = RawSourceEvidencePaths.from_root(tmp_path)
    assert paths.source_export == tmp_path / "source-export.csv"
    assert paths.digest == tmp_path / "source-export.csv.sha256"
    assert paths.metadata == tmp_path / "source-evidence.json"

    with pytest.raises(ValueError, match="fixed files beneath one package root"):
        RawSourceEvidencePaths(
            source_export=tmp_path / "source-export.csv",
            digest=tmp_path / "source-export.csv.sha256",
            metadata=tmp_path.parent / "source-evidence.json",
        )
