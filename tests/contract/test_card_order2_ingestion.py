import csv
import hashlib
import json
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest

from cardbi.connector.smartbi.encoding import canonicalize_gb18030_csv
from cardbi.ingestion.card_order2.pipeline import ingest_verified_card_order2
from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMNS, CARD_ORDER2_COLUMN_INDEX
from cardbi.ingestion.card_order2.validation import BatchRejectionCode, CardOrder2BatchRejected
from cardbi.ingestion.raw_verifier import verify_raw_package


def row(trace: str = "synthetic-trace-1", status: str = "成功") -> list[str]:
    values = [f"synthetic-{index}" for index in range(29)]
    updates = {
        "交易时间": "2026/8/1 0:46",
        "系统流水号": trace,
        "机构编号": "institution-synthetic-a",
        "商户币种": "PHP",
        "交易金额": "10.00",
        "交易状态": status,
        "授权码": "",
        "卡号前六位": "411111",
        "卡号": "411111******1111",
        "3DS费用": "0",
    }
    for name, value in updates.items():
        values[CARD_ORDER2_COLUMN_INDEX[name]] = value
    return values


def package(
    root: Path,
    rows: list[list[str]],
    *,
    total: int | None = None,
    columns: tuple[str, ...] = CARD_ORDER2_COLUMNS,
):
    root.mkdir()
    data = root / "data.csv"
    with data.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(columns)
        writer.writerows(rows)
    content = data.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    manifest = {
        "contract_version": 1,
        "run_id": "01K5N7PYN6H0W7M4G3N9C3D2AA",
        "source_resource_id": "resource-synthetic-card-order-2",
        "source_name": "synthetic-card-order-2",
        "institution_id": "institution-synthetic-a",
        "business_date": "2026-08-01",
        "extractor_type": "synthetic-test",
        "extractor_version": "1.0.0",
        "source_tool_version": "test-only",
        "started_at": "2026-08-01T01:00:00Z",
        "finished_at": "2026-08-01T01:01:00Z",
        "raw_row_count": len(rows),
        "data_file": "data.csv",
        "data_file_size": len(content),
        "data_file_sha256": digest,
        "columns": columns,
        "status": "success" if rows else "zero_rows",
        "safe_error_code": None,
        "attempt": 1,
        "source_node_id": "synthetic-node",
        "classification": "sensitive",
    }
    (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    (root / "cli-result.json").write_text(
        json.dumps({"rowCount": len(rows), "totalRows": len(rows) if total is None else total}),
        encoding="utf-8",
    )
    (root / "data.csv.sha256").write_text(f"{digest}  data.csv\n", encoding="ascii")
    (root / "COMPLETE").write_bytes(b"")
    return verify_raw_package(root, 1, 1_000_000)


def test_complete_synthetic_batch_produces_candidate(tmp_path: Path) -> None:
    verified = package(tmp_path / "raw", [row(), row(), row("synthetic-trace-2", "失败")])
    result = ingest_verified_card_order2(verified)
    assert result.classification.accepted_count == 2
    assert result.classification.duplicate_count == 1
    assert [item.row_number for item in result.classification.parsed_records] == [2, 3, 4]
    assert result.candidate is not None


def test_truncated_batch_is_rejected(tmp_path: Path) -> None:
    verified = package(tmp_path / "raw", [row()], total=2)
    with pytest.raises(CardOrder2BatchRejected) as exc:
        ingest_verified_card_order2(verified)
    assert exc.value.code is BatchRejectionCode.TRUNCATED_BATCH


def test_quarantine_prevents_candidate(tmp_path: Path) -> None:
    bad = row()
    bad[CARD_ORDER2_COLUMN_INDEX["交易金额"]] = "bad"
    result = ingest_verified_card_order2(package(tmp_path / "raw", [bad]))
    assert result.classification.quarantined_count == 1
    assert result.candidate is None


def test_zero_row_batch_produces_stable_candidate(tmp_path: Path) -> None:
    first = ingest_verified_card_order2(package(tmp_path / "first", []))
    second = ingest_verified_card_order2(package(tmp_path / "second", []))
    assert first.candidate is not None
    assert first.candidate.input_version_id == second.candidate.input_version_id


def test_conflict_prevents_candidate(tmp_path: Path) -> None:
    changed = row()
    changed[CARD_ORDER2_COLUMN_INDEX["交易金额"]] = "11.00"
    result = ingest_verified_card_order2(package(tmp_path / "raw", [row(), changed]))
    assert result.classification.conflict_count == 2
    assert result.candidate is None


def test_wrong_institution_rejects_batch(tmp_path: Path) -> None:
    changed = row()
    changed[CARD_ORDER2_COLUMN_INDEX["机构编号"]] = "institution-synthetic-b"
    with pytest.raises(CardOrder2BatchRejected) as exc:
        ingest_verified_card_order2(package(tmp_path / "raw", [changed]))
    assert exc.value.code is BatchRejectionCode.INSTITUTION_MISMATCH


def test_full_pan_rejects_batch_without_echo(tmp_path: Path) -> None:
    changed = row()
    changed[CARD_ORDER2_COLUMN_INDEX["卡号"]] = "411111" + "1111111111"
    with pytest.raises(CardOrder2BatchRejected) as exc:
        ingest_verified_card_order2(package(tmp_path / "raw", [changed]))
    assert str(exc.value) == "PROHIBITED_CARD_DATA"


def test_ingestion_does_not_modify_raw_package(tmp_path: Path) -> None:
    verified = package(tmp_path / "raw", [row()])
    before = {path.name: path.read_bytes() for path in (tmp_path / "raw").iterdir()}
    ingest_verified_card_order2(verified)
    after = {path.name: path.read_bytes() for path in (tmp_path / "raw").iterdir()}
    assert before == after


@pytest.mark.parametrize(
    ("column", "value", "code"),
    [
        ("卡号", "411111" + "1111111111", BatchRejectionCode.PROHIBITED_CARD_DATA),
        ("机构编号", "institution-synthetic-b", BatchRejectionCode.INSTITUTION_MISMATCH),
        ("交易时间", "2026/8/2 0:46", BatchRejectionCode.BUSINESS_DATE_MISMATCH),
    ],
)
def test_hard_gates_apply_even_when_row_money_is_invalid(
    tmp_path: Path, column: str, value: str, code: BatchRejectionCode
) -> None:
    changed = row()
    changed[CARD_ORDER2_COLUMN_INDEX["交易金额"]] = "bad"
    changed[CARD_ORDER2_COLUMN_INDEX[column]] = value
    with pytest.raises(CardOrder2BatchRejected) as exc:
        ingest_verified_card_order2(package(tmp_path / "raw", [changed]))
    assert exc.value.code is code


def test_manifest_schema_drift_is_a_batch_rejection(tmp_path: Path) -> None:
    verified = package(tmp_path / "raw", [row()])
    drifted_manifest = verified.manifest.model_copy(
        update={"columns": tuple(reversed(CARD_ORDER2_COLUMNS))}
    )
    with pytest.raises(CardOrder2BatchRejected) as exc:
        ingest_verified_card_order2(replace(verified, manifest=drifted_manifest))
    assert exc.value.code is BatchRejectionCode.SCHEMA_DRIFT


def test_result_is_immutable_and_has_safe_repr(tmp_path: Path) -> None:
    result = ingest_verified_card_order2(package(tmp_path / "raw", [row("secret-trace")]))
    with pytest.raises(FrozenInstanceError):
        result.candidate = None  # type: ignore[misc]
    assert "secret-trace" not in repr(result)
    assert "institution-synthetic-a" not in repr(result)


def test_reordered_verified_header_is_rejected_as_schema_drift(tmp_path: Path) -> None:
    reordered = (CARD_ORDER2_COLUMNS[1], CARD_ORDER2_COLUMNS[0], *CARD_ORDER2_COLUMNS[2:])
    with pytest.raises(CardOrder2BatchRejected) as exc:
        ingest_verified_card_order2(package(tmp_path / "raw", [row()], columns=reordered))
    assert exc.value.code is BatchRejectionCode.SCHEMA_DRIFT


@pytest.mark.parametrize("width", [28, 30])
def test_invalid_row_width_is_rejected_end_to_end(tmp_path: Path, width: int) -> None:
    with pytest.raises(CardOrder2BatchRejected) as exc:
        ingest_verified_card_order2(package(tmp_path / "raw", [["x"] * width]))
    assert exc.value.code is BatchRejectionCode.INVALID_CSV


def test_invalid_utf8_contract_data_is_rejected_before_ingestion(tmp_path: Path) -> None:
    root = tmp_path / "raw"
    package(root, [row()])
    data = root / "data.csv"
    content = data.read_bytes() + b"\xff"
    data.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    manifest["data_file_size"] = len(content)
    manifest["data_file_sha256"] = digest
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (root / "data.csv.sha256").write_text(f"{digest}  data.csv\n", encoding="ascii")
    from cardbi.ingestion.raw_verifier import RawPackageVerificationError

    with pytest.raises(RawPackageVerificationError, match="UTF-8"):
        verify_raw_package(root, 1, 1_000_000)


def test_canonicalized_smartbi_export_crosses_raw_and_parser_boundary(tmp_path: Path) -> None:
    source = tmp_path / "source-export.csv"
    source_row = row()
    source_row[CARD_ORDER2_COLUMN_INDEX["商户名称"]] = "𠀀号商户"
    with source.open("w", encoding="gb18030", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\r\n")
        writer.writerow(CARD_ORDER2_COLUMNS)
        writer.writerow(source_row)
    source_bytes = source.read_bytes()

    direct_root = tmp_path / "direct"
    package(direct_root, [source_row])
    _replace_package_data(direct_root, source_bytes)
    from cardbi.ingestion.raw_verifier import RawPackageVerificationError

    with pytest.raises(RawPackageVerificationError, match="UTF-8"):
        verify_raw_package(direct_root, 1, 1_000_000)

    canonical_root = tmp_path / "canonical"
    canonical_root.mkdir()
    canonical = canonical_root / "converted.csv"
    with canonicalize_gb18030_csv(
        source,
        CARD_ORDER2_COLUMNS,
        1,
        private_candidate_root=canonical_root,
    ) as evidence:
        evidence.copy_canonical_to(canonical)
        package_root = tmp_path / "packaged"
        package(package_root, [source_row])
        _replace_package_data(package_root, canonical.read_bytes())

        verified = verify_raw_package(package_root, 1, 1_000_000)
        result = ingest_verified_card_order2(verified)

        assert source.read_bytes() == source_bytes
        assert verified.actual_sha256 == evidence.canonical_sha256
        assert result.classification.accepted_count == 1


def _replace_package_data(root: Path, content: bytes) -> None:
    data = root / "data.csv"
    data.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    manifest["data_file_size"] = len(content)
    manifest["data_file_sha256"] = digest
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (root / "data.csv.sha256").write_text(f"{digest}  data.csv\n", encoding="ascii")


def test_duplicate_only_batch_is_committable(tmp_path: Path) -> None:
    result = ingest_verified_card_order2(package(tmp_path / "raw", [row(), row()]))
    assert result.classification.accepted_count == 1
    assert result.classification.duplicate_count == 1
    assert result.candidate is not None


def test_multiple_currencies_remain_independent_records(tmp_path: Path) -> None:
    usd = row("synthetic-trace-usd")
    usd[CARD_ORDER2_COLUMN_INDEX["商户币种"]] = "USD"
    result = ingest_verified_card_order2(package(tmp_path / "raw", [row(), usd]))
    assert {item.currency for item in result.classification.accepted_records} == {"PHP", "USD"}
    assert result.classification.accepted_count == 2


def test_nonzero_batch_replay_is_path_independent(tmp_path: Path) -> None:
    rows = [row(), row(), row("synthetic-trace-2", "失败")]
    first = ingest_verified_card_order2(package(tmp_path / "first", rows))
    second = ingest_verified_card_order2(package(tmp_path / "second", rows))
    assert first.classification == second.classification
    assert first.candidate == second.candidate
