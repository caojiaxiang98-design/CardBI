import csv
import hashlib
import json
import os
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

import cardbi.ingestion.raw_verifier as raw_verifier
from cardbi.ingestion.raw_manifest import SourceEvidenceV1
from cardbi.ingestion.raw_verifier import RawPackageVerificationError, verify_raw_package
from cardbi.security.safe_path import UnsafePackagePath

COLUMNS = ["transaction_id", "amount", "masked_pan"]
ROWS = [
    ["txn-invented-001", "12.34", "411111******1111"],
    ["txn-invented-002", "56.78", "555555******4444"],
]
COMMITTED_FIXTURE = Path(__file__).parents[1] / "fixtures" / "raw_package_v1"


def _write_csv(path: Path, columns: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(columns)
        writer.writerows(rows)


def build_package(
    root: Path,
    *,
    rows: list[list[str]] | None = None,
    status: str = "success",
) -> dict[str, Any]:
    root.mkdir()
    package_rows = ROWS if rows is None else rows
    data_path = root / "data.csv"
    _write_csv(data_path, COLUMNS, package_rows)
    data_bytes = data_path.read_bytes()
    digest = hashlib.sha256(data_bytes).hexdigest()
    manifest: dict[str, Any] = {
        "contract_version": 1,
        "run_id": "01K5N7PYN6H0W7M4G3N9C3D2AA",
        "source_resource_id": "resource-synthetic-card-order-2",
        "source_name": "synthetic-card-order-2",
        "institution_id": "institution-invented-001",
        "business_date": "2026-08-01",
        "extractor_type": "synthetic-test",
        "extractor_version": "1.0.0",
        "source_tool_version": "test-only",
        "started_at": "2026-08-01T01:00:00Z",
        "finished_at": "2026-08-01T01:01:00Z",
        "raw_row_count": len(package_rows),
        "data_file": "data.csv",
        "data_file_size": len(data_bytes),
        "data_file_sha256": digest,
        "columns": COLUMNS,
        "status": status,
        "safe_error_code": None,
        "attempt": 1,
        "source_node_id": "synthetic-node",
        "classification": "sensitive",
    }
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (root / "cli-result.json").write_text("{}\n", encoding="utf-8")
    (root / "data.csv.sha256").write_text(f"{digest}  data.csv\n", encoding="ascii")
    (root / "COMPLETE").write_bytes(b"")
    return manifest


def _verify(root: Path, *, max_bytes: int = 10_000):
    return verify_raw_package(root, expected_version=1, max_bytes=max_bytes)


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError as exc:
        if exc.winerror != 1314:
            raise
        _create_wsl_symlink_or_skip(link, target)


def _validated_wsl_path(path: Path) -> str:
    resolved = path.resolve(strict=False)
    temp_root = Path(tempfile.gettempdir()).resolve()
    if (
        not resolved.is_absolute()
        or resolved.drive.casefold() != "c:"
        or not resolved.is_relative_to(temp_root)
        or "\n" in str(resolved)
        or "\x00" in str(resolved)
    ):
        raise ValueError("WSL symlink fallback accepts only generated C: temp paths")
    posix = resolved.as_posix()
    return f"/mnt/c/{posix[3:]}"


def _create_wsl_symlink_or_skip(link: Path, target: Path) -> None:
    command = [
        "wsl.exe",
        "--",
        "ln",
        "-s",
        "--",
        _validated_wsl_path(target),
        _validated_wsl_path(link),
    ]
    try:
        result = subprocess.run(command, capture_output=True, check=False)
    except FileNotFoundError:
        pytest.skip("Windows symlink privilege unavailable and WSL is not installed")
    if result.returncode != 0:
        pytest.skip(
            f"Windows symlink privilege unavailable and WSL ln -s failed (exit {result.returncode})"
        )
    attributes = getattr(link.lstat(), "st_file_attributes", 0)
    if not attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise AssertionError("WSL ln -s succeeded but Windows did not expose a reparse point")


def test_valid_package_passes(tmp_path: Path) -> None:
    root = tmp_path / "package"
    manifest = build_package(root)

    verified = _verify(root)

    assert verified.manifest.model_dump(mode="json") == manifest
    assert verified.paths.data == root.resolve() / "data.csv"
    assert verified.actual_bytes == manifest["data_file_size"]
    assert verified.actual_sha256 == manifest["data_file_sha256"]
    assert verified.parsed_row_count == 2


def test_committed_synthetic_fixture_passes() -> None:
    before = {
        path.name: path.read_bytes() for path in COMMITTED_FIXTURE.iterdir() if path.is_file()
    }
    verified = _verify(COMMITTED_FIXTURE)

    assert verified.parsed_row_count == 2
    assert verified.actual_bytes == 113
    assert {
        path.name: path.read_bytes() for path in COMMITTED_FIXTURE.iterdir() if path.is_file()
    } == before


@pytest.mark.parametrize("mutation", ["none", "source", "digest", "missing", "unknown", "schema"])
def test_historical_v1_sidecar_is_verified_without_rewriting(tmp_path: Path, mutation: str) -> None:
    root = tmp_path / "historical"
    build_package(root)
    source = b"original synthetic bytes"
    digest = hashlib.sha256(source).hexdigest()
    payload = {
        "schema_version": 1,
        "file": "source-export.csv",
        "digest_file": "source-export.csv.sha256",
        "encoding": "gb18030",
        "file_size": len(source),
        "sha256": digest,
        "retention": "raw-package",
    }
    (root / "source-export.csv").write_bytes(source)
    (root / "source-export.csv.sha256").write_bytes(f"{digest}  source-export.csv\n".encode())
    if mutation == "source":
        (root / "source-export.csv").write_bytes(b"changed")
    elif mutation == "digest":
        (root / "source-export.csv.sha256").write_bytes(b"bad")
    elif mutation == "unknown":
        payload["unexpected"] = 1
    elif mutation == "schema":
        payload["schema_version"] = True
    (root / "source-evidence.json").write_text(json.dumps(payload), encoding="utf-8")
    if mutation == "missing":
        (root / "source-evidence.json").unlink()
    before = {p.name: p.read_bytes() for p in root.iterdir()}
    if mutation == "none":
        assert _verify(root).manifest.contract_version == 1
    else:
        with pytest.raises(RawPackageVerificationError):
            _verify(root)
    assert {p.name: p.read_bytes() for p in root.iterdir()} == before


def test_missing_complete_fails(tmp_path: Path) -> None:
    root = tmp_path / "package"
    build_package(root)
    (root / "COMPLETE").unlink()

    with pytest.raises(RawPackageVerificationError, match="COMPLETE"):
        _verify(root)


def test_candidate_can_be_verified_only_when_complete_is_absent(tmp_path: Path) -> None:
    root = tmp_path / "package"
    build_package(root)
    (root / "COMPLETE").unlink()

    verified = verify_raw_package(
        root, expected_version=1, max_bytes=10_000, require_complete=False
    )
    assert verified.parsed_row_count == 2

    (root / "COMPLETE").write_bytes(b"")
    with pytest.raises(RawPackageVerificationError, match="must not exist"):
        verify_raw_package(root, expected_version=1, max_bytes=10_000, require_complete=False)


def test_source_evidence_sidecar_is_strict_and_versioned() -> None:
    payload = {
        "schema_version": 1,
        "file": "source-export.csv",
        "digest_file": "source-export.csv.sha256",
        "encoding": "gb18030",
        "file_size": 7,
        "sha256": "a" * 64,
        "retention": "raw-package",
    }
    assert SourceEvidenceV1.model_validate(payload).model_dump(mode="json") == payload

    for key, value in (("schema_version", 2), ("file", "secret.csv"), ("encoding", "utf-8")):
        invalid = dict(payload)
        invalid[key] = value
        with pytest.raises(ValueError):
            SourceEvidenceV1.model_validate(invalid)

    unknown = dict(payload)
    unknown["unexpected"] = "rejected"
    with pytest.raises(ValueError):
        SourceEvidenceV1.model_validate(unknown)


@pytest.mark.parametrize(
    "file_name",
    ["COMPLETE", "manifest.json", "data.csv", "cli-result.json", "data.csv.sha256"],
)
@pytest.mark.parametrize("target_location", ["inside", "outside"])
def test_verifier_rejects_linked_contract_files(
    tmp_path: Path, file_name: str, target_location: str
) -> None:
    root = tmp_path / "package"
    build_package(root)
    contract_path = root / file_name
    target_root = root if target_location == "inside" else tmp_path
    target = target_root / f"link-target-{file_name.replace('.', '-')}"
    target.write_bytes(contract_path.read_bytes())
    contract_path.unlink()
    _symlink_or_skip(contract_path, target)

    with pytest.raises(RawPackageVerificationError) as exc_info:
        _verify(root)

    assert str(tmp_path.resolve()) not in str(exc_info.value)


def test_parent_data_path_fails_without_leaking_resolved_path(tmp_path: Path) -> None:
    root = tmp_path / "package"
    manifest = build_package(root)
    manifest["data_file"] = "../secret.csv"
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(RawPackageVerificationError) as exc_info:
        _verify(root)

    assert "manifest" in str(exc_info.value)
    assert str(tmp_path.resolve()) not in str(exc_info.value)


def test_declared_size_must_equal_actual_size(tmp_path: Path) -> None:
    root = tmp_path / "package"
    manifest = build_package(root)
    manifest["data_file_size"] = int(manifest["data_file_size"]) + 1
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(RawPackageVerificationError, match="size"):
        _verify(root)


def test_post_completion_modification_changes_hash(tmp_path: Path) -> None:
    root = tmp_path / "package"
    build_package(root)
    data_path = root / "data.csv"
    original_size = data_path.stat().st_size
    changed = data_path.read_bytes().replace(b"12.34", b"98.76")
    assert len(changed) == original_size
    data_path.write_bytes(changed)

    with pytest.raises(RawPackageVerificationError, match="SHA-256"):
        _verify(root)


def test_rejects_data_path_replacement_after_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "package"
    build_package(root)
    original_hash = raw_verifier._hash_file

    def hash_then_replace(file: raw_verifier._StableFile) -> str:
        digest = original_hash(file)
        replacement = file.path.with_suffix(".replacement")
        replacement.write_bytes(file.path.read_bytes().replace(b"12.34", b"98.76"))
        replacement.replace(file.path)
        return digest

    monkeypatch.setattr(raw_verifier, "_hash_file", hash_then_replace)

    with pytest.raises(RawPackageVerificationError, match="data_file|changed during verification"):
        _verify(root)


def test_rejects_data_mutation_after_hash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "package"
    build_package(root)
    original_hash = raw_verifier._hash_file

    def hash_then_mutate(file: raw_verifier._StableFile) -> str:
        digest = original_hash(file)
        file.path.write_bytes(file.path.read_bytes().replace(b"12.34", b"98.76"))
        return digest

    monkeypatch.setattr(raw_verifier, "_hash_file", hash_then_mutate)

    with pytest.raises(RawPackageVerificationError, match="data_file|changed during verification"):
        _verify(root)


@pytest.mark.skipif(os.name == "nt", reason="POSIX no-follow mutation detection")
def test_posix_rejects_mid_verification_mutation_without_sharing_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "package"
    build_package(root)
    original_hash = raw_verifier._hash_file
    mutated = False

    def hash_then_mutate_once(file: raw_verifier._StableFile) -> str:
        nonlocal mutated
        digest = original_hash(file)
        if not mutated:
            file.path.write_bytes(file.path.read_bytes().replace(b"12.34", b"98.76"))
            mutated = True
        return digest

    monkeypatch.setattr(raw_verifier, "_hash_file", hash_then_mutate_once)

    with pytest.raises(RawPackageVerificationError, match="changed during verification"):
        _verify(root)


@pytest.mark.skipif(os.name != "nt", reason="Windows mandatory sharing locks")
def test_windows_denies_data_mutation_while_verifier_retains_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "package"
    build_package(root)
    original_hash = raw_verifier._hash_file
    denied: list[OSError] = []

    def hash_then_attempt_mutation(file: raw_verifier._StableFile) -> str:
        digest = original_hash(file)
        try:
            file.path.write_bytes(file.path.read_bytes().replace(b"12.34", b"98.76"))
        except OSError as exc:
            denied.append(exc)
        return digest

    monkeypatch.setattr(raw_verifier, "_hash_file", hash_then_attempt_mutation)

    verified = _verify(root)

    assert verified.actual_sha256 == hashlib.sha256((root / "data.csv").read_bytes()).hexdigest()
    assert denied


@pytest.mark.skipif(os.name != "nt", reason="Windows mandatory sharing locks")
def test_windows_denies_data_replacement_while_verifier_retains_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "package"
    build_package(root)
    original_hash = raw_verifier._hash_file
    denied: list[OSError] = []

    def hash_then_attempt_replacement(file: raw_verifier._StableFile) -> str:
        digest = original_hash(file)
        replacement = file.path.with_suffix(".replacement")
        replacement.write_bytes(file.path.read_bytes())
        try:
            replacement.replace(file.path)
        except OSError as exc:
            denied.append(exc)
            replacement.unlink()
        return digest

    monkeypatch.setattr(raw_verifier, "_hash_file", hash_then_attempt_replacement)

    verified = _verify(root)

    assert verified.actual_sha256 == hashlib.sha256((root / "data.csv").read_bytes()).hexdigest()
    assert denied


def test_digest_sidecar_must_equal_manifest(tmp_path: Path) -> None:
    root = tmp_path / "package"
    build_package(root)
    (root / "data.csv.sha256").write_text(f"{'0' * 64}  data.csv\n", encoding="ascii")

    with pytest.raises(RawPackageVerificationError, match="sidecar"):
        _verify(root)


def test_csv_header_order_must_equal_manifest(tmp_path: Path) -> None:
    root = tmp_path / "package"
    manifest = build_package(root)
    manifest["columns"] = list(reversed(COLUMNS))
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(RawPackageVerificationError, match="header"):
        _verify(root)


def test_parsed_row_count_must_equal_manifest(tmp_path: Path) -> None:
    root = tmp_path / "package"
    manifest = build_package(root)
    manifest["raw_row_count"] = 1
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(RawPackageVerificationError, match="row count"):
        _verify(root)


def test_package_over_max_bytes_fails(tmp_path: Path) -> None:
    root = tmp_path / "package"
    build_package(root)

    with pytest.raises(RawPackageVerificationError, match="max_bytes"):
        _verify(root, max_bytes=1)


def test_unknown_manifest_field_fails(tmp_path: Path) -> None:
    root = tmp_path / "package"
    manifest = build_package(root)
    manifest["unknown"] = "rejected"
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(RawPackageVerificationError, match="manifest"):
        _verify(root)


def test_zero_row_package_uses_zero_rows_and_header_only(tmp_path: Path) -> None:
    root = tmp_path / "package"
    build_package(root, rows=[], status="zero_rows")

    verified = _verify(root)

    assert verified.parsed_row_count == 0
    assert verified.manifest.status == "zero_rows"
    assert (root / "data.csv").read_text(encoding="utf-8").count("\n") == 1


def test_zero_rows_with_success_fails(tmp_path: Path) -> None:
    root = tmp_path / "package"
    build_package(root, rows=[], status="success")

    with pytest.raises(RawPackageVerificationError, match="manifest"):
        _verify(root)


def _assert_redacted_failure(
    exc_info: pytest.ExceptionInfo[RawPackageVerificationError],
    secret_path: Path,
    cause_type: type[BaseException],
) -> None:
    assert str(secret_path) not in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, cause_type)


def test_unsafe_path_failure_is_translated_and_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "package"
    build_package(root)
    secret_path = tmp_path / "private" / "target"

    def fail_resolve(package_root: Path, name: str, label: str) -> Path:
        raise UnsafePackagePath(f"unsafe resolved path: {secret_path}")

    monkeypatch.setattr(raw_verifier, "resolve_safe_package_path", fail_resolve)

    with pytest.raises(RawPackageVerificationError) as exc_info:
        _verify(root)

    _assert_redacted_failure(exc_info, secret_path, UnsafePackagePath)


def test_inconsistent_resolved_path_is_translated_and_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "package"
    build_package(root)
    secret_path = tmp_path / "private" / "data.csv"
    original_resolve = raw_verifier.resolve_safe_package_path

    def inconsistent_resolve(package_root: Path, name: str, label: str) -> Path:
        if label == "data_file":
            return secret_path
        return original_resolve(package_root, name, label)

    monkeypatch.setattr(raw_verifier, "resolve_safe_package_path", inconsistent_resolve)

    with pytest.raises(RawPackageVerificationError) as exc_info:
        _verify(root)

    _assert_redacted_failure(exc_info, secret_path, ValueError)


def test_handle_stat_failure_is_translated_and_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "package"
    build_package(root)
    secret_path = tmp_path / "private" / "stat"

    def fail_fstat(file_descriptor: int) -> os.stat_result:
        raise OSError(f"stat denied: {secret_path}")

    monkeypatch.setattr(raw_verifier.os, "fstat", fail_fstat)

    with pytest.raises(RawPackageVerificationError) as exc_info:
        _verify(root)

    _assert_redacted_failure(exc_info, secret_path, OSError)


def test_secure_open_failure_is_translated_and_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "package"
    build_package(root)
    secret_path = tmp_path / "private" / "open"

    def fail_open(path: Path) -> int:
        raise OSError(f"open denied: {secret_path}")

    monkeypatch.setattr(raw_verifier, "_open_no_follow", fail_open)

    with pytest.raises(RawPackageVerificationError) as exc_info:
        _verify(root)

    _assert_redacted_failure(exc_info, secret_path, OSError)


def test_hash_read_failure_is_translated_and_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "package"
    build_package(root)
    secret_path = tmp_path / "private" / "hash"

    def fail_hash(file: raw_verifier._StableFile) -> str:
        raise OSError(f"hash read denied: {secret_path}")

    monkeypatch.setattr(raw_verifier, "_hash_file", fail_hash)

    with pytest.raises(RawPackageVerificationError) as exc_info:
        _verify(root)

    _assert_redacted_failure(exc_info, secret_path, OSError)


def test_csv_read_failure_is_translated_and_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "package"
    build_package(root)
    secret_path = tmp_path / "private" / "csv"

    def fail_csv(file: raw_verifier._StableFile, columns: tuple[str, ...]) -> int:
        raise OSError(f"CSV read denied: {secret_path}")

    monkeypatch.setattr(raw_verifier, "_stream_csv", fail_csv)

    with pytest.raises(RawPackageVerificationError) as exc_info:
        _verify(root)

    _assert_redacted_failure(exc_info, secret_path, OSError)
