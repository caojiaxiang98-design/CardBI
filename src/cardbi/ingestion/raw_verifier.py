"""Fail-closed verification for completed RAW Package Contract v1 packages."""

import csv
import hashlib
import io
import json
import os
import re
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, cast

from pydantic import ValidationError

from cardbi.ingestion.raw_manifest import (
    RawManifestV1,
    SourceEvidence,
    SourceEvidenceV2,
    parse_source_evidence,
)
from cardbi.ingestion.raw_package import RawPackagePaths
from cardbi.security.safe_path import (
    UnsafePackagePath,
    is_windows_reparse_point,
    resolve_safe_package_path,
)

_HASH_CHUNK_BYTES = 64 * 1024
_SIDECAR_PATTERN = re.compile(r"^([0-9a-f]{64})  data\.csv(?:\r?\n)?$")
_PRODUCER_SIDECAR_PATTERN = re.compile(r"^([0-9a-f]{64})  producer-result\.json(?:\r?\n)?$")


def _canonical_utc(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


class RawPackageVerificationError(ValueError):
    """Raised when a RAW package cannot be trusted."""


@dataclass(frozen=True, slots=True)
class VerifiedRawPackage:
    """Immutable evidence produced after every package gate passes."""

    manifest: RawManifestV1
    paths: RawPackagePaths
    actual_bytes: int
    actual_sha256: str
    parsed_row_count: int


@dataclass(frozen=True, slots=True)
class _StableFile:
    path: Path
    label: str
    stream: BinaryIO
    initial_stat: os.stat_result


def _metadata(value: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _identity(value: os.stat_result) -> tuple[int, int]:
    return value.st_dev, value.st_ino


def _create_windows_handle(
    path: Path,
    desired_access: int,
    share_mode: int,
    creation_disposition: int,
    flags: int,
) -> int:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create_file.restype = wintypes.HANDLE
    handle = create_file(
        str(path),
        desired_access,
        share_mode,
        None,
        creation_disposition,
        flags,
        None,
    )
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return int(handle)


def _windows_handle_to_fd(handle: int) -> int:
    import msvcrt

    return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)


def _close_windows_handle(handle: int) -> None:
    import ctypes
    from ctypes import wintypes

    close_handle = ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL
    close_handle(handle)


def _open_windows_no_follow(path: Path) -> int:
    handle = _create_windows_handle(
        path,
        0x80000000,
        0x00000001,
        3,
        0x00000080 | 0x00200000,
    )
    try:
        return _windows_handle_to_fd(handle)
    except BaseException:
        _close_windows_handle(handle)
        raise


def _open_no_follow(path: Path) -> int:
    if os.name == "nt":
        return _open_windows_no_follow(path)
    no_follow = getattr(os, "O_NOFOLLOW", None)
    if no_follow is None:
        raise OSError("no-follow open is unavailable")
    return os.open(path, os.O_RDONLY | no_follow | getattr(os, "O_CLOEXEC", 0))


def _validate_opened_file_stats(path_stat: object, handle_stat: object) -> None:
    path_mode = getattr(path_stat, "st_mode")
    handle_mode = getattr(handle_stat, "st_mode")
    if is_windows_reparse_point(path_stat) or is_windows_reparse_point(handle_stat):
        raise OSError("path or opened handle is a reparse point")
    if not stat.S_ISREG(path_mode) or not stat.S_ISREG(handle_mode):
        raise OSError("path or opened handle is not a regular file")


def _open_stable_file(stack: ExitStack, path: Path, label: str) -> _StableFile:
    path_stat = path.lstat()
    fd = _open_no_follow(path)
    try:
        stream = stack.enter_context(os.fdopen(fd, "rb", closefd=True))
    except BaseException:
        os.close(fd)
        raise
    handle_stat = os.fstat(stream.fileno())
    _validate_opened_file_stats(path_stat, handle_stat)
    if _identity(path_stat) != _identity(handle_stat):
        raise OSError("opened handle does not identify the requested regular file")
    return _StableFile(path=path, label=label, stream=stream, initial_stat=handle_stat)


def _assert_stable(file: _StableFile) -> None:
    handle_stat = os.fstat(file.stream.fileno())
    path_stat = file.path.lstat()
    if (
        is_windows_reparse_point(path_stat)
        or not stat.S_ISREG(path_stat.st_mode)
        or _identity(path_stat) != _identity(handle_stat)
        or _metadata(handle_stat) != _metadata(file.initial_stat)
    ):
        raise OSError("file changed during verification")


def _read_handle(file: _StableFile) -> bytes:
    file.stream.seek(0)
    return file.stream.read()


def _load_manifest(file: _StableFile) -> RawManifestV1:
    try:
        raw = json.loads(_read_handle(file).decode("utf-8"))
        if not isinstance(raw, dict):
            raise ValueError
        return RawManifestV1.model_validate(raw)
    except (UnicodeError, json.JSONDecodeError, ValidationError, ValueError) as exc:
        raise RawPackageVerificationError("manifest is invalid") from exc


def _hash_file(file: _StableFile) -> str:
    digest = hashlib.sha256()
    file.stream.seek(0)
    while chunk := file.stream.read(_HASH_CHUNK_BYTES):
        digest.update(chunk)
    return digest.hexdigest()


def _read_sidecar(file: _StableFile) -> str:
    content = _read_handle(file).decode("ascii")
    match = _SIDECAR_PATTERN.fullmatch(content)
    if match is None:
        raise RawPackageVerificationError("digest sidecar is invalid")
    return match.group(1)


def _verify_smartbi_producer_result(
    producer: _StableFile,
    producer_digest: _StableFile,
    cli_result: _StableFile,
    manifest: RawManifestV1,
    source_evidence: SourceEvidence | None = None,
) -> None:
    from cardbi.connector.smartbi.result import SafeExtractionFailure, validate_result_envelope

    try:
        producer_bytes = _read_handle(producer)
        payload = json.loads(producer_bytes.decode("utf-8"))
        cli_payload = json.loads(_read_handle(cli_result).decode("utf-8"))
        digest_text = _read_handle(producer_digest).decode("ascii")
    except (UnicodeError, json.JSONDecodeError, OSError) as exc:
        raise RawPackageVerificationError("producer result evidence is invalid") from exc
    digest_match = _PRODUCER_SIDECAR_PATTERN.fullmatch(digest_text)
    if digest_match is None or digest_match.group(1) != hashlib.sha256(producer_bytes).hexdigest():
        raise RawPackageVerificationError("producer result digest is invalid")
    v2 = type(source_evidence) is SourceEvidenceV2
    fields = {
        "schemaVersion",
        "query",
        "result",
        "actualSourceAttemptCount",
    }
    if v2:
        fields.add("sourceEvidence")
    if not isinstance(payload, dict) or set(payload) != fields:
        raise RawPackageVerificationError("producer result contract is invalid")
    if isinstance(source_evidence, SourceEvidenceV2) and payload[
        "sourceEvidence"
    ] != source_evidence.model_dump(mode="json"):
        raise RawPackageVerificationError("producer source evidence binding is invalid")
    query = payload["query"]
    result = payload["result"]
    if (
        payload["schemaVersion"]
        != ("cardbi.smartbi-producer-result.v2" if v2 else "cardbi.smartbi-producer-result.v1")
        or type(payload["actualSourceAttemptCount"]) is not int
        or not 1 <= payload["actualSourceAttemptCount"] <= 6
        or not isinstance(query, dict)
        or set(query)
        != {
            "sourceAlias",
            "sourceResourceId",
            "institutionId",
            "businessDate",
            "startDate",
            "endDate",
            "toolVersion",
            "toolExpiresAt",
            "credentialExpiresAt",
        }
        or query["sourceAlias"] != "card_order2.v1"
        or query["sourceResourceId"] != manifest.source_resource_id
        or query["institutionId"] != manifest.institution_id
        or query["businessDate"] != manifest.business_date.isoformat()
        or query["startDate"] != manifest.business_date.isoformat()
        or query["endDate"] != manifest.business_date.isoformat()
        or result != cli_payload
    ):
        raise RawPackageVerificationError("producer result evidence does not match manifest")
    validated = validate_result_envelope(result, manifest.batch_identity)
    if (
        isinstance(validated, SafeExtractionFailure)
        or validated.row_count != manifest.raw_row_count
        or validated.total_rows != manifest.raw_row_count
        or validated.health.tool_version != manifest.source_tool_version
        or validated.health.tool_version != query["toolVersion"]
        or _canonical_utc(validated.health.tool_expires_at) != query["toolExpiresAt"]
        or _canonical_utc(validated.health.credential_expires_at) != query["credentialExpiresAt"]
        or (manifest.status == "zero_rows") != (validated.row_count == 0)
    ):
        raise RawPackageVerificationError("producer result evidence does not match manifest")


def _stream_csv(file: _StableFile, columns: tuple[str, ...]) -> int:
    file.stream.seek(0)
    text_stream = io.TextIOWrapper(file.stream, encoding="utf-8", newline="")
    try:
        reader = csv.reader(text_stream)
        header = next(reader, None)
        if header != list(columns):
            raise RawPackageVerificationError("CSV header does not match manifest")
        return sum(1 for _ in reader)
    finally:
        text_stream.detach()


def _safe_path(root: Path, name: str, label: str) -> Path:
    try:
        return resolve_safe_package_path(root, name, label)
    except (OSError, UnsafePackagePath) as exc:
        raise RawPackageVerificationError(f"{label} path is unsafe") from exc


def _open_contract_file(stack: ExitStack, path: Path, label: str) -> _StableFile:
    try:
        return _open_stable_file(stack, path, label)
    except OSError as exc:
        raise RawPackageVerificationError(
            f"{label} must be a stable regular non-reparse file"
        ) from exc


class _CanonicalHash(io.RawIOBase):
    """Bound canonical verification memory to the converter's existing row limits."""

    def __init__(self) -> None:
        super().__init__()
        self.digest = hashlib.sha256()
        self.size = 0

    def writable(self) -> bool:
        return True

    def write(self, data: bytes | bytearray) -> int:  # type: ignore[override]
        self.digest.update(data)
        self.size += len(data)
        return len(data)

    def tell(self) -> int:
        return self.size


def _verify_source_files(
    stack: ExitStack, root: Path, manifest: RawManifestV1
) -> tuple[SourceEvidence | None, list[_StableFile]]:
    names = ("source-evidence.json", "source-export.csv", "source-export.csv.sha256")
    present = any((root / name).exists() or (root / name).is_symlink() for name in names)
    if not present and manifest.extractor_type not in {"smartbi_cli", "managed-smartbi-cli"}:
        return None, []
    files = [
        _open_contract_file(stack, _safe_path(root, name, "source_evidence"), "source_evidence")
        for name in names
    ]
    metadata, source, digest = files
    try:
        evidence = parse_source_evidence(_read_handle(metadata))
        sha256 = _hash_file(source)
        if (
            source.initial_stat.st_size != evidence.file_size
            or sha256 != evidence.sha256
            or _read_handle(digest) != f"{sha256}  source-export.csv\n".encode("ascii")
        ):
            raise ValueError
        if type(evidence) is SourceEvidenceV2:
            from cardbi.connector.smartbi.capability import SmartBiCliCapabilityProfile
            from cardbi.connector.smartbi.encoding import (
                CsvConversionLimits,
                _convert_stream,
                _detect_source_encoding,
            )
            from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMNS

            profile = SmartBiCliCapabilityProfile(
                1,
                "smartbi-native-query-v1",
                "business-view-query-v1",
                "native-ok-data-meta-v1",
                "explicit-limit-zero-v1",
                "exact-card-order2-header-detect-v1",
                "cli-existing-encrypted-profile-v1",
            )
            if (
                evidence.capability_profile_sha256 != profile.sha256
                or evidence.reported_version != manifest.source_tool_version
                or manifest.columns != CARD_ORDER2_COLUMNS
                or manifest.extractor_type not in {"smartbi_cli", "managed-smartbi-cli"}
            ):
                raise ValueError
            limits = CsvConversionLimits(max_canonical_bytes=manifest.data_file_size)
            if (
                evidence.file_size > limits.max_source_bytes
                or _detect_source_encoding(source.stream, limits) != evidence.encoding
            ):
                raise ValueError
            source.stream.seek(0)
            canonical = _CanonicalHash()
            rows = _convert_stream(
                source.stream,
                cast(BinaryIO, canonical),
                manifest.columns,
                limits,
                evidence.encoding,
            )
            if (
                rows != manifest.raw_row_count
                or canonical.size != manifest.data_file_size
                or canonical.digest.hexdigest() != manifest.data_file_sha256
            ):
                raise ValueError
        return evidence, files
    except ValueError, UnicodeError, OSError, csv.Error:
        raise RawPackageVerificationError("source evidence is invalid") from None


def verify_raw_package(
    package_root: Path,
    expected_version: int,
    max_bytes: int,
    *,
    require_complete: bool = True,
) -> VerifiedRawPackage:
    """Validate a completed, ACL-protected RAW package in fail-closed order.

    The producer must stop publishing after COMPLETE. Retained Windows handles deny writes
    and deletes during this call; POSIX relies on repeated handle checks to detect mutation.
    Preventing same-privilege changes after return belongs to RAW-store ACL/ownership policy.
    """
    try:
        root = package_root.resolve(strict=True)
        if not root.is_dir():
            raise OSError("package root is not a directory")
    except OSError as exc:
        raise RawPackageVerificationError("package root must be an existing directory") from exc

    with ExitStack() as stack:
        complete_path = root / "COMPLETE"
        complete = None
        if require_complete:
            complete_path = _safe_path(root, "COMPLETE", "COMPLETE")
            complete = _open_contract_file(stack, complete_path, "COMPLETE")
        elif complete_path.exists():
            raise RawPackageVerificationError("candidate COMPLETE must not exist")
        manifest_path = _safe_path(root, "manifest.json", "manifest")
        manifest_file = _open_contract_file(stack, manifest_path, "manifest")
        try:
            manifest = _load_manifest(manifest_file)
        except OSError as exc:
            raise RawPackageVerificationError("manifest read failed") from exc
        if manifest.contract_version != expected_version:
            raise RawPackageVerificationError(
                "manifest contract version does not match configured version"
            )

        data_path = _safe_path(root, manifest.data_file, "data_file")
        cli_result_path = _safe_path(root, "cli-result.json", "cli_result")
        digest_path = _safe_path(root, "data.csv.sha256", "digest")
        try:
            paths = RawPackagePaths(
                manifest=manifest_path,
                data=data_path,
                cli_result=cli_result_path,
                digest=digest_path,
                complete=complete_path,
            )
        except ValueError as exc:
            raise RawPackageVerificationError("contract paths are inconsistent") from exc
        data = _open_contract_file(stack, paths.data, "data_file")
        cli_result = _open_contract_file(stack, paths.cli_result, "cli_result")
        digest = _open_contract_file(stack, paths.digest, "digest")
        producer = None
        producer_digest = None
        source_evidence, source_files = _verify_source_files(stack, root, manifest)
        if manifest.extractor_type in {"smartbi_cli", "managed-smartbi-cli"}:
            producer = _open_contract_file(
                stack,
                _safe_path(root, "producer-result.json", "producer_result"),
                "producer_result",
            )
            producer_digest = _open_contract_file(
                stack,
                _safe_path(root, "producer-result.json.sha256", "producer_result_digest"),
                "producer_result_digest",
            )
            _verify_smartbi_producer_result(
                producer, producer_digest, cli_result, manifest, source_evidence
            )

        if max_bytes < 0:
            raise RawPackageVerificationError("max_bytes must be non-negative")
        actual_bytes = data.initial_stat.st_size
        if actual_bytes > max_bytes:
            raise RawPackageVerificationError("data_file exceeds max_bytes")
        if actual_bytes != manifest.data_file_size:
            raise RawPackageVerificationError("data_file size does not match manifest")

        try:
            actual_sha256 = _hash_file(data)
        except OSError as exc:
            raise RawPackageVerificationError("data_file hash read failed") from exc
        if actual_sha256 != manifest.data_file_sha256:
            raise RawPackageVerificationError("data_file SHA-256 does not match manifest")
        try:
            sidecar_sha256 = _read_sidecar(digest)
        except (OSError, UnicodeError) as exc:
            raise RawPackageVerificationError("digest sidecar read failed") from exc
        if sidecar_sha256 != manifest.data_file_sha256:
            raise RawPackageVerificationError("digest sidecar does not match manifest")

        try:
            parsed_row_count = _stream_csv(data, manifest.columns)
        except UnicodeError as exc:
            raise RawPackageVerificationError("data_file CSV is not valid UTF-8") from exc
        except (OSError, csv.Error) as exc:
            raise RawPackageVerificationError("data_file CSV read failed") from exc
        if parsed_row_count != manifest.raw_row_count:
            raise RawPackageVerificationError("CSV row count does not match manifest")
        if (manifest.status == "zero_rows") != (parsed_row_count == 0):
            raise RawPackageVerificationError("manifest status does not match parsed row count")

        try:
            if _hash_file(data) != actual_sha256:
                raise OSError("data content changed during verification")
            files = [manifest_file, data, cli_result, digest, *source_files]
            if producer is not None and producer_digest is not None:
                files.extend((producer, producer_digest))
            if complete is not None:
                files.insert(0, complete)
            for file in files:
                _assert_stable(file)
        except OSError as exc:
            raise RawPackageVerificationError("contract file changed during verification") from exc

        return VerifiedRawPackage(
            manifest=manifest,
            paths=paths,
            actual_bytes=actual_bytes,
            actual_sha256=actual_sha256,
            parsed_row_count=parsed_row_count,
        )
