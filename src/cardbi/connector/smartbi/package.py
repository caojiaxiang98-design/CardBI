"""Immutable RAW package construction and same-volume atomic publication."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import stat
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Callable, Final, Protocol

from cardbi.connector.models import ExtractionRequest
from cardbi.connector.smartbi.encoding import CanonicalCsvEvidence
from cardbi.connector.smartbi.result import SmartBiCliResult, SmartBiToolHealth
from cardbi.connector.smartbi.artifact import SmartBiArtifactEvidence
from cardbi.connector.smartbi.capability import SmartBiCliCapabilityProfile
from cardbi.connector.smartbi.native_result import NormalizedExtractionResult
from cardbi.ingestion.raw_manifest import (
    RawManifestV1,
    SourceEvidence,
    SourceEvidenceV1,
    SourceEvidenceV2,
    parse_source_evidence,
)
from cardbi.ingestion.raw_package import RawSourceEvidencePaths
from cardbi.ingestion.raw_verifier import RawPackageVerificationError, verify_raw_package

_SOURCE_ALIAS: Final = "card_order2.v1"
_SOURCE_FILES: Final = (
    "source-export.csv",
    "source-export.csv.sha256",
    "source-evidence.json",
)
_PRODUCER_FILES: Final = ("producer-result.json", "producer-result.json.sha256")
_PACKAGE_FILES: Final = (
    "manifest.json",
    "data.csv",
    "cli-result.json",
    "data.csv.sha256",
    *_PRODUCER_FILES,
    *_SOURCE_FILES,
    "COMPLETE",
)


class PackageErrorCode(StrEnum):
    INVALID_INPUT = "INVALID_INPUT"
    UNSAFE_PATH = "UNSAFE_PATH"
    CROSS_VOLUME = "CROSS_VOLUME"
    PACKAGE_CONFLICT = "PACKAGE_CONFLICT"
    PACKAGE_WRITE_FAILED = "PACKAGE_WRITE_FAILED"
    PUBLICATION_INDETERMINATE = "PUBLICATION_INDETERMINATE"


class PublicationEffect(StrEnum):
    CANDIDATE_CREATE = "candidate_create"
    CANONICAL_COPY = "canonical_copy"
    SOURCE_COPY = "source_copy"
    MANIFEST_WRITE = "manifest_write"
    MANIFEST_FLUSH = "manifest_flush"
    CLI_RESULT_WRITE = "cli_result_write"
    CLI_RESULT_FLUSH = "cli_result_flush"
    DATA_DIGEST_WRITE = "data_digest_write"
    DATA_DIGEST_FLUSH = "data_digest_flush"
    SOURCE_DIGEST_WRITE = "source_digest_write"
    SOURCE_DIGEST_FLUSH = "source_digest_flush"
    SOURCE_METADATA_WRITE = "source_metadata_write"
    SOURCE_METADATA_FLUSH = "source_metadata_flush"
    PRODUCER_RESULT_WRITE = "producer_result_write"
    PRODUCER_RESULT_FLUSH = "producer_result_flush"
    PRODUCER_DIGEST_WRITE = "producer_digest_write"
    PRODUCER_DIGEST_FLUSH = "producer_digest_flush"
    COMPLETE_WRITE = "complete_write"
    COMPLETE_FLUSH = "complete_flush"
    CANDIDATE_DURABILITY = "candidate_durability"
    ATOMIC_PUBLISH = "atomic_publish"
    FINAL_DURABILITY = "final_durability"


class PublicationGuard(Protocol):
    def __call__(self, effect: PublicationEffect) -> None: ...


class CandidateObserver(Protocol):
    def __call__(self, identity: "PackageOrphanIdentity") -> None: ...


class CandidateReserver(Protocol):
    def __call__(self, candidate_name: str) -> None: ...


class AtomicCandidateObserver(Protocol):
    def __call__(self, candidate: "PublishedRawPackage") -> None: ...


class PackageError(ValueError):
    def __init__(
        self,
        code: PackageErrorCode,
        *,
        orphan: "PackageOrphanIdentity | None" = None,
        package_candidate: "PublishedRawPackage | None" = None,
    ) -> None:
        self.code = code
        self.orphan = orphan
        self.package_candidate = package_candidate
        super().__init__(code.value)

    def __repr__(self) -> str:
        return f"PackageError(code={self.code.value!r})"


@dataclass(frozen=True, slots=True)
class SafeExtractorMetadata:
    source_name: str
    extractor_type: str
    extractor_version: str
    source_node_id: str
    classification: str
    source_encoding: str
    started_at: datetime
    finished_at: datetime
    actual_source_attempts: int = 1

    def __post_init__(self) -> None:
        for name in (
            "source_name",
            "extractor_type",
            "extractor_version",
            "source_node_id",
            "classification",
        ):
            _require_safe_text(name, getattr(self, name))
        if self.source_encoding not in {"gb18030", "utf-8", "utf-8-sig"}:
            raise ValueError("source_encoding invalid")
        for name in ("started_at", "finished_at"):
            value = getattr(self, name)
            if (
                not isinstance(value, datetime)
                or value.tzinfo is None
                or value.utcoffset() != timedelta(0)
            ):
                raise ValueError(f"{name} must be UTC-aware")
        if self.finished_at < self.started_at:
            raise ValueError("finished_at must not precede started_at")
        if (
            type(self.actual_source_attempts) is not int
            or not 1 <= self.actual_source_attempts <= 6
        ):
            raise ValueError("actual_source_attempts must be between 1 and 6")


@dataclass(frozen=True, slots=True)
class PublishedRawPackage:
    relative_directory: str
    manifest: RawManifestV1
    source_evidence: SourceEvidence
    producer_result: bytes
    producer_result_sha256: str


@dataclass(frozen=True, slots=True, repr=False)
class PackageOrphanIdentity:
    candidate_name: str
    volume_id: int
    object_id: int


class OrphanReclaimDisposition(StrEnum):
    DELETED = "deleted"
    REPLACED = "replaced"
    INDETERMINATE = "indeterminate"


class OrphanReclaimer(Protocol):
    """Closed filesystem boundary for reclaiming one recorded package candidate."""

    def reclaim(
        self, identity: PackageOrphanIdentity, claim_token: str
    ) -> OrphanReclaimDisposition: ...


class ManagedPackageOrphanReclaimer:
    """Conservatively inspect candidates below one held managed staging root.

    Python exposes no cross-platform primitive that recursively removes a directory by its
    already-open handle. Consequently this implementation never deletes after a path lookup;
    an exact live object is retained as indeterminate for bounded operator recovery.
    """

    def __init__(self, staging_root: Path, *, max_scan_entries: int) -> None:
        if type(max_scan_entries) is not int or not 1 <= max_scan_entries <= 10_000:
            raise ValueError("bounded orphan scan quota required")
        self._staging_root = _existing_directory(staging_root)
        self._max_scan_entries = max_scan_entries

    def reclaim(
        self, identity: PackageOrphanIdentity, claim_token: str
    ) -> OrphanReclaimDisposition:
        if not claim_token or len(claim_token) > 64 or not claim_token.isascii():
            raise ValueError("safe claim token required")
        inspected = 0
        replacement_seen = False
        for parent, directories, _files in os.walk(self._staging_root, followlinks=False):
            directories.sort()
            for name in directories:
                inspected += 1
                if inspected > self._max_scan_entries:
                    return OrphanReclaimDisposition.INDETERMINATE
                if name != identity.candidate_name:
                    continue
                candidate = Path(parent) / name
                try:
                    guard = _open_held_directory(candidate, share_delete=False)
                except OSError:
                    return OrphanReclaimDisposition.INDETERMINATE
                try:
                    if guard.identity == (identity.volume_id, identity.object_id):
                        return OrphanReclaimDisposition.INDETERMINATE
                    replacement_seen = True
                finally:
                    guard.close()
        return (
            OrphanReclaimDisposition.REPLACED
            if replacement_seen
            else OrphanReclaimDisposition.INDETERMINATE
        )


class _RawPackagePublisherBase:
    """Build and atomically expose one immutable RAW package."""

    def __init__(self, *, staging_root: Path, raw_root: Path, max_data_bytes: int) -> None:
        if type(max_data_bytes) is not int or max_data_bytes < 0:
            raise ValueError("max_data_bytes must be a nonnegative integer")
        self._staging_root = _existing_directory(staging_root)
        self._raw_root = _existing_directory(raw_root)
        if _device(self._staging_root) != _device(self._raw_root):
            raise PackageError(PackageErrorCode.CROSS_VOLUME)
        self._max_data_bytes = max_data_bytes
        self._event_hook: Callable[[str], None] = lambda _event: None

    def inspect_candidate(
        self,
        request: ExtractionRequest,
        *,
        candidate_reserver: CandidateReserver,
    ) -> PackageOrphanIdentity | None:
        """Open an existing deterministic candidate without following or modifying it."""
        relative = _relative_directory(request)
        candidate_name = f"{request.run_id}.partial"
        try:
            parent, guards = _ensure_safe_chain(self._staging_root, relative.parent, create=False)
        except PackageError as error:
            if error.code is PackageErrorCode.PACKAGE_CONFLICT:
                return None
            candidate_reserver(candidate_name)
            raise
        except OSError:
            candidate_reserver(candidate_name)
            raise PackageError(PackageErrorCode.PUBLICATION_INDETERMINATE) from None
        candidate_guard: _HeldDirectory | None = None
        try:
            try:
                entries = os.listdir(
                    guards[-1].path if guards[-1].windows_handle else guards[-1].descriptor
                )
            except OSError:
                candidate_reserver(candidate_name)
                raise PackageError(PackageErrorCode.PUBLICATION_INDETERMINATE) from None
            matches = [entry for entry in entries if entry.casefold() == candidate_name.casefold()]
            if not matches:
                return None
            candidate_reserver(candidate_name)
            if matches != [candidate_name]:
                raise PackageError(PackageErrorCode.UNSAFE_PATH)
            try:
                candidate_guard = _open_held_child_directory(guards[-1], candidate_name)
                _assert_held_directory_named(guards[-1])
                return _package_orphan(parent / candidate_name, candidate_guard)
            except OSError:
                raise PackageError(PackageErrorCode.PUBLICATION_INDETERMINATE) from None
        finally:
            if candidate_guard is not None:
                candidate_guard.close()
            _close_guards(guards)

    def _publish(
        self,
        request: ExtractionRequest,
        outcome: SmartBiCliResult,
        evidence: CanonicalCsvEvidence,
        metadata: SafeExtractorMetadata,
        *,
        source_evidence: SourceEvidence,
        publication_guard: PublicationGuard = lambda _effect: None,
        candidate_reserver: CandidateReserver = lambda _candidate_name: None,
        candidate_observer: CandidateObserver = lambda _identity: None,
        atomic_candidate_observer: AtomicCandidateObserver = lambda _candidate: None,
    ) -> PublishedRawPackage:
        _validate_inputs(request, outcome, evidence, metadata, self._max_data_bytes)
        relative = _relative_directory(request)
        staging_guards: list[_HeldDirectory] = []
        final_guards: list[_HeldDirectory] = []
        candidate_guard: _HeldDirectory | None = None
        candidate: Path | None = None
        published: PublishedRawPackage | None = None
        atomic_entered = False
        try:
            staging_parent, staging_guards = _ensure_safe_chain(
                self._staging_root, relative.parent, create=True
            )
            final_parent, final_guards = _ensure_safe_chain(
                self._raw_root, relative.parent, create=True
            )
            candidate = staging_parent / f"{request.run_id}.partial"
            final = final_parent / request.run_id
            candidate_reserver(candidate.name)
            if candidate.exists():
                raise PackageError(PackageErrorCode.PACKAGE_CONFLICT)
            publication_guard(PublicationEffect.CANDIDATE_CREATE)
            candidate.mkdir(mode=0o700)
            candidate_guard = _open_held_directory(candidate, share_delete=True)
            candidate_observer(_package_orphan(candidate, candidate_guard))
            published = _published_value(
                relative, request, outcome, evidence, metadata, source_evidence
            )
            _build_candidate(
                candidate,
                published,
                outcome,
                evidence,
                self._event_hook,
                publication_guard,
            )
            _assert_held_directory_named(candidate_guard)
            _assert_held_directory_named(staging_guards[-1])
            _assert_held_directory_named(final_guards[-1])
            if _held_volume(candidate_guard) != _held_volume(final_guards[-1]):
                raise PackageError(PackageErrorCode.CROSS_VOLUME)
            try:
                atomic_candidate_observer(published)
                publication_guard(PublicationEffect.ATOMIC_PUBLISH)
                atomic_entered = True
                _publish_directory_no_replace(
                    staging_guards[-1], candidate.name, final_guards[-1], final.name
                )
            except FileExistsError:
                raise PackageError(PackageErrorCode.PACKAGE_CONFLICT) from None
            except OSError:
                raise PackageError(PackageErrorCode.PUBLICATION_INDETERMINATE) from None
            self._event_hook("published")
            try:
                publication_guard(PublicationEffect.FINAL_DURABILITY)
                _fsync_directory(final_parent)
            except BaseException:
                try:
                    published_guard = _open_held_directory(final, share_delete=True)
                    try:
                        if published_guard.identity != candidate_guard.identity:
                            raise PackageError(PackageErrorCode.PUBLICATION_INDETERMINATE)
                    finally:
                        published_guard.close()
                    _publish_directory_no_replace(
                        final_guards[-1], final.name, staging_guards[-1], candidate.name
                    )
                    _fsync_directory(final_parent)
                    _fsync_directory(staging_parent)
                except OSError, PackageError:
                    raise PackageError(
                        PackageErrorCode.PUBLICATION_INDETERMINATE,
                        orphan=_package_orphan(candidate, candidate_guard),
                        package_candidate=published,
                    ) from None
                raise PackageError(
                    PackageErrorCode.PUBLICATION_INDETERMINATE,
                    orphan=_package_orphan(candidate, candidate_guard),
                    package_candidate=published,
                ) from None
            return published
        except PackageError as error:
            if candidate_guard is not None and error.orphan is None:
                raise PackageError(
                    error.code,
                    orphan=_package_orphan(candidate, candidate_guard),
                    package_candidate=(
                        error.package_candidate or published if atomic_entered else None
                    ),
                ) from None
            raise
        except BaseException as error:
            if candidate_guard is not None:
                raise PackageError(
                    PackageErrorCode.PUBLICATION_INDETERMINATE,
                    orphan=_package_orphan(candidate, candidate_guard),
                    package_candidate=published if atomic_entered else None,
                ) from None
            if isinstance(error, (OSError, RawPackageVerificationError, ValueError)):
                raise PackageError(PackageErrorCode.PACKAGE_WRITE_FAILED) from None
            raise
        finally:
            if candidate_guard is not None:
                candidate_guard.close()
            _close_guards(staging_guards)
            _close_guards(final_guards)

    def _recover(
        self,
        request: ExtractionRequest,
        outcome: SmartBiCliResult,
        evidence: CanonicalCsvEvidence,
        metadata: SafeExtractorMetadata,
        source_evidence: SourceEvidence,
    ) -> PublishedRawPackage:
        """Recover only a stable, exact package after an uncertain outcome."""
        _validate_inputs(request, outcome, evidence, metadata, self._max_data_bytes)
        relative = _relative_directory(request)
        final_parent, guards = _ensure_safe_chain(self._raw_root, relative.parent, create=False)
        expected = _published_value(relative, request, outcome, evidence, metadata, source_evidence)
        try:
            if not _exact_package(guards[-1], relative.name, expected, self._max_data_bytes):
                raise PackageError(PackageErrorCode.PACKAGE_CONFLICT)
            return expected
        finally:
            _close_guards(guards)


class HistoricalRawPackagePublisher(_RawPackagePublisherBase):
    """Temporary V1-only service route; remove new-use wiring in Task 7."""

    def publish(
        self,
        request: ExtractionRequest,
        outcome: SmartBiCliResult,
        evidence: CanonicalCsvEvidence,
        metadata: SafeExtractorMetadata,
        *,
        publication_guard: PublicationGuard = lambda _effect: None,
        candidate_reserver: CandidateReserver = lambda _name: None,
        candidate_observer: CandidateObserver = lambda _identity: None,
        atomic_candidate_observer: AtomicCandidateObserver = lambda _candidate: None,
    ) -> PublishedRawPackage:
        source = _historical_source(outcome, evidence, metadata)
        return self._publish(
            request,
            outcome,
            evidence,
            metadata,
            source_evidence=source,
            publication_guard=publication_guard,
            candidate_reserver=candidate_reserver,
            candidate_observer=candidate_observer,
            atomic_candidate_observer=atomic_candidate_observer,
        )

    def recover(
        self,
        request: ExtractionRequest,
        outcome: SmartBiCliResult,
        evidence: CanonicalCsvEvidence,
        metadata: SafeExtractorMetadata,
    ) -> PublishedRawPackage:
        return self._recover(
            request, outcome, evidence, metadata, _historical_source(outcome, evidence, metadata)
        )


class RawPackagePublisher(_RawPackagePublisherBase):
    """Normalized production boundary: always V2, with no version option/fallback."""

    def publish(
        self,
        request: ExtractionRequest,
        outcome: NormalizedExtractionResult,
        evidence: CanonicalCsvEvidence,
        metadata: SafeExtractorMetadata,
        *,
        artifact: SmartBiArtifactEvidence,
        capability: SmartBiCliCapabilityProfile,
        publication_guard: PublicationGuard = lambda _effect: None,
        candidate_reserver: CandidateReserver = lambda _name: None,
        candidate_observer: CandidateObserver = lambda _identity: None,
        atomic_candidate_observer: AtomicCandidateObserver = lambda _candidate: None,
    ) -> PublishedRawPackage:
        source, audit = _v2_source(outcome, evidence, metadata, artifact, capability)
        return self._publish(
            request,
            audit,
            evidence,
            metadata,
            source_evidence=source,
            publication_guard=publication_guard,
            candidate_reserver=candidate_reserver,
            candidate_observer=candidate_observer,
            atomic_candidate_observer=atomic_candidate_observer,
        )

    def recover(
        self,
        request: ExtractionRequest,
        outcome: NormalizedExtractionResult,
        evidence: CanonicalCsvEvidence,
        metadata: SafeExtractorMetadata,
        *,
        artifact: SmartBiArtifactEvidence,
        capability: SmartBiCliCapabilityProfile,
    ) -> PublishedRawPackage:
        source, audit = _v2_source(outcome, evidence, metadata, artifact, capability)
        return self._recover(request, audit, evidence, metadata, source)


def _historical_source(
    outcome: SmartBiCliResult, evidence: CanonicalCsvEvidence, metadata: SafeExtractorMetadata
) -> SourceEvidenceV1:
    if (
        type(outcome) is not SmartBiCliResult
        or evidence.source_encoding != "gb18030"
        or metadata.source_encoding != "gb18030"
    ):
        raise PackageError(PackageErrorCode.INVALID_INPUT)
    return SourceEvidenceV1(
        schema_version=1,
        file="source-export.csv",
        digest_file="source-export.csv.sha256",
        encoding="gb18030",
        file_size=evidence.source_file_size,
        sha256=evidence.source_sha256,
        retention="raw-package",
    )


def _v2_source(
    outcome: NormalizedExtractionResult,
    evidence: CanonicalCsvEvidence,
    metadata: SafeExtractorMetadata,
    artifact: SmartBiArtifactEvidence,
    capability: SmartBiCliCapabilityProfile,
) -> tuple[SourceEvidenceV2, SmartBiCliResult]:
    try:
        if (
            type(outcome) is not NormalizedExtractionResult
            or type(artifact) is not SmartBiArtifactEvidence
            or type(capability) is not SmartBiCliCapabilityProfile
            or type(evidence) is not CanonicalCsvEvidence
            or type(metadata) is not SafeExtractorMetadata
        ):
            raise ValueError
        if (
            outcome.artifact != artifact
            or capability.sha256 != artifact.capability_profile_sha256
            or capability.profile_id != artifact.capability_profile_id
            or evidence.source_encoding != metadata.source_encoding
        ):
            raise ValueError
        source = SourceEvidenceV2(
            schema_version=2,
            file="source-export.csv",
            digest_file="source-export.csv.sha256",
            encoding=evidence.source_encoding,
            encoding_contract="exact-card-order2-header-detect-v1",
            file_size=evidence.source_file_size,
            sha256=evidence.source_sha256,
            retention="raw-package",
            executable_sha256=artifact.executable_sha256,
            reported_version=artifact.reported_version,
            capability_profile_id="smartbi-native-query-v1",
            capability_profile_sha256=artifact.capability_profile_sha256,
        )
        audit = SmartBiCliResult(
            outcome.batch_identity,
            outcome.returned_rows,
            outcome.total_rows,
            SmartBiToolHealth(
                "smartbiaic",
                artifact.reported_version,
                outcome.tool_expires_at,
                outcome.credential_expires_at,
            ),
        )
        return source, audit
    except ValueError, TypeError:
        raise PackageError(PackageErrorCode.INVALID_INPUT) from None


def _package_orphan(
    candidate: Path | None, candidate_guard: _HeldDirectory
) -> PackageOrphanIdentity:
    return PackageOrphanIdentity(
        candidate.name if candidate is not None else "",
        candidate_guard.identity[0],
        candidate_guard.identity[1],
    )


def _published_value(
    relative: Path,
    request: ExtractionRequest,
    outcome: SmartBiCliResult,
    evidence: CanonicalCsvEvidence,
    metadata: SafeExtractorMetadata,
    source: SourceEvidence,
) -> PublishedRawPackage:
    manifest = RawManifestV1(
        contract_version=1,
        run_id=request.run_id,
        source_resource_id=request.batch_identity.source_resource_id,
        source_name=metadata.source_name,
        institution_id=request.batch_identity.institution_id,
        business_date=request.batch_identity.business_date,
        extractor_type=metadata.extractor_type,
        extractor_version=metadata.extractor_version,
        source_tool_version=outcome.health.tool_version,
        started_at=metadata.started_at,
        finished_at=metadata.finished_at,
        raw_row_count=outcome.row_count,
        data_file="data.csv",
        data_file_size=evidence.canonical_file_size,
        data_file_sha256=evidence.canonical_sha256,
        columns=evidence.columns,
        status="zero_rows" if outcome.row_count == 0 else "success",
        safe_error_code=None,
        attempt=request.attempt,
        source_node_id=metadata.source_node_id,
        classification=metadata.classification,
    )
    producer_result = _producer_result_bytes(request, outcome, metadata.actual_source_attempts)
    if type(source) is SourceEvidenceV2:
        payload = json.loads(producer_result)
        payload["schemaVersion"] = "cardbi.smartbi-producer-result.v2"
        payload["sourceEvidence"] = source.model_dump(mode="json")
        producer_result = _json_bytes(payload)
    return PublishedRawPackage(
        relative.as_posix(),
        manifest,
        source,
        producer_result,
        hashlib.sha256(producer_result).hexdigest(),
    )


def _build_candidate(
    candidate: Path,
    published: PublishedRawPackage,
    outcome: SmartBiCliResult,
    evidence: CanonicalCsvEvidence,
    event_hook: Callable[[str], None],
    publication_guard: PublicationGuard,
) -> None:
    source_paths = RawSourceEvidencePaths.from_root(candidate)
    publication_guard(PublicationEffect.CANONICAL_COPY)
    evidence.copy_canonical_to(candidate / "data.csv")
    publication_guard(PublicationEffect.SOURCE_COPY)
    evidence.copy_source_snapshot_to(source_paths.source_export)
    _write_bytes(
        candidate / "manifest.json",
        _json_bytes(published.manifest.model_dump(mode="json")),
        publication_guard,
        PublicationEffect.MANIFEST_WRITE,
        PublicationEffect.MANIFEST_FLUSH,
    )
    _write_bytes(
        candidate / "cli-result.json",
        _cli_result_bytes(outcome),
        publication_guard,
        PublicationEffect.CLI_RESULT_WRITE,
        PublicationEffect.CLI_RESULT_FLUSH,
    )
    _write_bytes(
        candidate / "producer-result.json",
        published.producer_result,
        publication_guard,
        PublicationEffect.PRODUCER_RESULT_WRITE,
        PublicationEffect.PRODUCER_RESULT_FLUSH,
    )
    _write_bytes(
        candidate / "producer-result.json.sha256",
        (f"{published.producer_result_sha256}  producer-result.json\n").encode("ascii"),
        publication_guard,
        PublicationEffect.PRODUCER_DIGEST_WRITE,
        PublicationEffect.PRODUCER_DIGEST_FLUSH,
    )
    _write_bytes(
        candidate / "data.csv.sha256",
        f"{published.manifest.data_file_sha256}  data.csv\n".encode("ascii"),
        publication_guard,
        PublicationEffect.DATA_DIGEST_WRITE,
        PublicationEffect.DATA_DIGEST_FLUSH,
    )
    _write_bytes(
        source_paths.digest,
        f"{published.source_evidence.sha256}  source-export.csv\n".encode("ascii"),
        publication_guard,
        PublicationEffect.SOURCE_DIGEST_WRITE,
        PublicationEffect.SOURCE_DIGEST_FLUSH,
    )
    _write_bytes(
        source_paths.metadata,
        _json_bytes(published.source_evidence.model_dump(mode="json")),
        publication_guard,
        PublicationEffect.SOURCE_METADATA_WRITE,
        PublicationEffect.SOURCE_METADATA_FLUSH,
    )
    verify_raw_package(
        candidate,
        expected_version=1,
        max_bytes=published.manifest.data_file_size,
        require_complete=False,
    )
    _verify_source_evidence(candidate, published.source_evidence)
    event_hook("candidate_verified")
    _write_bytes(
        candidate / "COMPLETE",
        b"",
        publication_guard,
        PublicationEffect.COMPLETE_WRITE,
        PublicationEffect.COMPLETE_FLUSH,
    )
    event_hook("complete_flushed")
    publication_guard(PublicationEffect.CANDIDATE_DURABILITY)
    _fsync_directory(candidate)


def _write_bytes(
    path: Path,
    content: bytes,
    publication_guard: PublicationGuard,
    write_effect: PublicationEffect,
    flush_effect: PublicationEffect,
) -> None:
    publication_guard(write_effect)
    with path.open("xb") as stream:
        stream.write(content)
        publication_guard(flush_effect)
        _fsync_file(stream)


def _fsync_file(stream: object) -> None:
    stream.flush()  # type: ignore[attr-defined]
    os.fsync(stream.fileno())  # type: ignore[attr-defined]


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish_directory_no_replace(
    candidate_parent: _HeldDirectory,
    candidate_name: str,
    final_parent: _HeldDirectory,
    final_name: str,
) -> None:
    if os.name == "nt":
        from ctypes import wintypes

        move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
        move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
        move.restype = wintypes.BOOL
        if not move(
            str(candidate_parent.path / candidate_name),
            str(final_parent.path / final_name),
            0x00000008,
        ):
            error = ctypes.get_last_error()
            if error in {80, 183}:
                raise FileExistsError
            raise OSError(error, "atomic package publication failed")
        return
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise OSError("atomic no-replace rename unavailable")
    renameat2.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    renameat2.restype = ctypes.c_int
    if renameat2(
        candidate_parent.descriptor,
        os.fsencode(candidate_name),
        final_parent.descriptor,
        os.fsencode(final_name),
        1,
    ):
        error = ctypes.get_errno()
        if error == 17:
            raise FileExistsError
        raise OSError(error, "atomic package publication failed")


def _exact_package(
    final_parent: _HeldDirectory,
    final_name: str,
    expected: PublishedRawPackage,
    max_data_bytes: int,
) -> bool:
    try:
        files = _read_package_snapshot(final_parent, final_name)
        if set(files) != set(_PACKAGE_FILES):
            return False
        manifest = RawManifestV1.model_validate_json(files["manifest.json"])
        source_metadata = parse_source_evidence(files["source-evidence.json"])
        if manifest != expected.manifest or source_metadata != expected.source_evidence:
            return False
        if (
            files["producer-result.json"] != expected.producer_result
            or hashlib.sha256(files["producer-result.json"]).hexdigest()
            != expected.producer_result_sha256
        ):
            return False
        data = files["data.csv"]
        source = files["source-export.csv"]
        if len(data) > max_data_bytes:
            return False
        if (
            len(data) != manifest.data_file_size
            or hashlib.sha256(data).hexdigest() != manifest.data_file_sha256
        ):
            return False
        if (
            len(source) != source_metadata.file_size
            or hashlib.sha256(source).hexdigest() != source_metadata.sha256
        ):
            return False
        expected_bytes = _expected_package_bytes(expected)
        if any(files[name] != content for name, content in expected_bytes.items()):
            return False
        return True
    except OSError, ValueError:
        return False


def _expected_package_bytes(expected: PublishedRawPackage) -> dict[str, bytes]:
    return {
        "manifest.json": _json_bytes(expected.manifest.model_dump(mode="json")),
        "cli-result.json": _json_bytes(json.loads(expected.producer_result)["result"]),
        "producer-result.json": expected.producer_result,
        "producer-result.json.sha256": (
            f"{expected.producer_result_sha256}  producer-result.json\n".encode("ascii")
        ),
        "data.csv.sha256": f"{expected.manifest.data_file_sha256}  data.csv\n".encode("ascii"),
        "source-export.csv.sha256": (
            f"{expected.source_evidence.sha256}  source-export.csv\n".encode("ascii")
        ),
        "source-evidence.json": _json_bytes(expected.source_evidence.model_dump(mode="json")),
        "COMPLETE": b"",
    }


@dataclass(slots=True)
class _HeldDirectory:
    path: Path
    descriptor: int
    identity: tuple[int, int]
    windows_handle: bool

    def close(self) -> None:
        if self.windows_handle:
            _close_windows_handle(self.descriptor)
        else:
            os.close(self.descriptor)


def _open_held_directory(path: Path, *, share_delete: bool = False) -> _HeldDirectory:
    if os.name == "nt":
        handle = _open_windows_directory(path, share_delete=share_delete)
        identity = _windows_handle_identity(handle)
        return _HeldDirectory(path, handle, identity, True)
    descriptor = os.open(
        path,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
    )
    value = os.fstat(descriptor)
    if not stat.S_ISDIR(value.st_mode):
        os.close(descriptor)
        raise OSError("package root is not a directory")
    return _HeldDirectory(path, descriptor, (value.st_dev, value.st_ino), False)


def _open_held_child_directory(parent: _HeldDirectory, name: str) -> _HeldDirectory:
    path = parent.path / name
    if parent.windows_handle:
        return _open_held_directory(path)
    descriptor = os.open(
        name,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        dir_fd=parent.descriptor,
    )
    value = os.fstat(descriptor)
    named = os.stat(name, dir_fd=parent.descriptor, follow_symlinks=False)
    if not stat.S_ISDIR(value.st_mode) or (value.st_dev, value.st_ino) != (
        named.st_dev,
        named.st_ino,
    ):
        os.close(descriptor)
        raise OSError("package directory is not a stable directory")
    return _HeldDirectory(path, descriptor, (value.st_dev, value.st_ino), False)


def _read_package_snapshot(parent: _HeldDirectory, name: str) -> dict[str, bytes]:
    directory = _open_held_child_directory(parent, name)
    streams: list[tuple[str, int, tuple[int, int], os.stat_result]] = []
    try:
        names = set(
            os.listdir(directory.path if directory.windows_handle else directory.descriptor)
        )
        if names != set(_PACKAGE_FILES):
            raise ValueError("package files do not match the fixed contract")
        for name in _PACKAGE_FILES:
            descriptor = _open_relative_regular(directory, name)
            value = os.fstat(descriptor)
            streams.append((name, descriptor, (value.st_dev, value.st_ino), value))
        result: dict[str, bytes] = {}
        for name, descriptor, _identity, _initial in streams:
            chunks: list[bytes] = []
            while chunk := os.read(descriptor, 64 * 1024):
                chunks.append(chunk)
            result[name] = b"".join(chunks)
        for name, descriptor, identity, initial in streams:
            final = os.fstat(descriptor)
            named = _relative_lstat(directory, name)
            if identity != (named.st_dev, named.st_ino) or (
                initial.st_size,
                initial.st_mtime_ns,
                initial.st_ctime_ns,
            ) != (final.st_size, final.st_mtime_ns, final.st_ctime_ns):
                raise OSError("package file changed during recovery")
        if directory.windows_handle:
            _assert_held_directory_named(directory)
        elif directory.identity != _relative_directory_identity(parent, name):
            raise OSError("package directory identity changed during recovery")
        return result
    finally:
        for _name, descriptor, _identity, _initial in streams:
            os.close(descriptor)
        directory.close()


def _open_relative_regular(directory: _HeldDirectory, name: str) -> int:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    if os.name == "nt":
        flags |= os.O_BINARY
        descriptor = os.open(directory.path / name, flags)
    else:
        descriptor = os.open(name, flags, dir_fd=directory.descriptor)
    value = os.fstat(descriptor)
    named = _relative_lstat(directory, name)
    if (
        not stat.S_ISREG(value.st_mode)
        or getattr(named, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or (value.st_dev, value.st_ino) != (named.st_dev, named.st_ino)
    ):
        os.close(descriptor)
        raise OSError("package file is not a stable regular file")
    return descriptor


def _relative_lstat(directory: _HeldDirectory, name: str) -> os.stat_result:
    if directory.windows_handle:
        return (directory.path / name).lstat()
    return os.stat(name, dir_fd=directory.descriptor, follow_symlinks=False)


def _relative_directory_identity(parent: _HeldDirectory, name: str) -> tuple[int, int]:
    if parent.windows_handle:
        handle = _open_windows_directory(parent.path / name)
        try:
            return _windows_handle_identity(handle)
        finally:
            _close_windows_handle(handle)
    value = os.stat(name, dir_fd=parent.descriptor, follow_symlinks=False)
    return value.st_dev, value.st_ino


def _held_volume(directory: _HeldDirectory) -> int:
    return directory.identity[0]


def _assert_held_directory_named(directory: _HeldDirectory) -> None:
    if directory.windows_handle:
        handle = _open_windows_directory(directory.path)
        try:
            identity = _windows_handle_identity(handle)
        finally:
            _close_windows_handle(handle)
    else:
        named = directory.path.stat(follow_symlinks=False)
        identity = (named.st_dev, named.st_ino)
    if identity != directory.identity:
        raise OSError("package directory identity changed during recovery")


def _open_windows_directory(path: Path, *, share_delete: bool = False) -> int:
    from ctypes import wintypes

    create = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
    create.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create.restype = wintypes.HANDLE
    share_mode = 0x00000003 | (0x00000004 if share_delete else 0)
    handle = create(str(path), 0x80000000, share_mode, None, 3, 0x02200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return int(handle)


def _windows_handle_identity(handle: int) -> tuple[int, int]:
    from ctypes import wintypes

    class FileInformation(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD),
            ("creation_low", wintypes.DWORD),
            ("creation_high", wintypes.DWORD),
            ("access_low", wintypes.DWORD),
            ("access_high", wintypes.DWORD),
            ("write_low", wintypes.DWORD),
            ("write_high", wintypes.DWORD),
            ("volume_serial", wintypes.DWORD),
            ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD),
            ("links", wintypes.DWORD),
            ("index_high", wintypes.DWORD),
            ("index_low", wintypes.DWORD),
        ]

    information = FileInformation()
    get_info = ctypes.WinDLL("kernel32", use_last_error=True).GetFileInformationByHandle
    get_info.argtypes = (wintypes.HANDLE, ctypes.POINTER(FileInformation))
    get_info.restype = wintypes.BOOL
    if not get_info(handle, ctypes.byref(information)):
        raise ctypes.WinError(ctypes.get_last_error())
    if information.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError("package directory is a reparse point")
    return information.volume_serial, (information.index_high << 32) | information.index_low


def _close_windows_handle(handle: int) -> None:
    from ctypes import wintypes

    close = ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    close(handle)


def _verify_source_evidence(root: Path, expected: SourceEvidence) -> None:
    paths = RawSourceEvidencePaths.from_root(root)
    actual = parse_source_evidence(_read_stable_regular(paths.metadata))
    source = _read_stable_regular(paths.source_export)
    digest = hashlib.sha256(source).hexdigest()
    if (
        actual != expected
        or len(source) != expected.file_size
        or digest != expected.sha256
        or _read_stable_regular(paths.digest) != f"{digest}  source-export.csv\n".encode("ascii")
    ):
        raise ValueError("source evidence does not match")


def _read_stable_regular(path: Path) -> bytes:
    named_before = path.lstat()
    attributes = getattr(named_before, "st_file_attributes", 0)
    if (
        not stat.S_ISREG(named_before.st_mode)
        or path.is_symlink()
        or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("package evidence must be a regular non-reparse file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    if os.name == "nt":
        flags |= os.O_BINARY
    fd = os.open(path, flags)
    try:
        opened_before = os.fstat(fd)
        chunks: list[bytes] = []
        while chunk := os.read(fd, 64 * 1024):
            chunks.append(chunk)
        opened_after = os.fstat(fd)
        named_after = path.lstat()
    finally:
        os.close(fd)
    identity = (named_before.st_dev, named_before.st_ino)
    if (
        identity != (opened_before.st_dev, opened_before.st_ino)
        or identity != (named_after.st_dev, named_after.st_ino)
        or (opened_before.st_size, opened_before.st_mtime_ns, opened_before.st_ctime_ns)
        != (opened_after.st_size, opened_after.st_mtime_ns, opened_after.st_ctime_ns)
    ):
        raise ValueError("package evidence changed during recovery")
    return b"".join(chunks)


def _json_bytes(value: object) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")


def _format_utc(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _cli_result_mapping(outcome: SmartBiCliResult) -> dict[str, object]:
    identity = outcome.batch_identity
    return {
        "schemaVersion": "cardbi.smartbi-cli-result.v1",
        "status": "success",
        "batch": {
            "sourceResourceId": identity.source_resource_id,
            "institutionId": identity.institution_id,
            "businessDate": identity.business_date.isoformat(),
        },
        "rows": {"rowCount": outcome.row_count, "totalRows": outcome.total_rows},
        "tool": {
            "name": outcome.health.tool_name,
            "version": outcome.health.tool_version,
            "expiresAt": _format_utc(outcome.health.tool_expires_at),
        },
        "credential": {
            "expiresAt": _format_utc(outcome.health.credential_expires_at),
        },
    }


def _cli_result_bytes(outcome: SmartBiCliResult) -> bytes:
    return _json_bytes(_cli_result_mapping(outcome))


def _producer_result_bytes(
    request: ExtractionRequest, outcome: SmartBiCliResult, actual_source_attempts: int
) -> bytes:
    parameters = request.source_parameters
    return _json_bytes(
        {
            "schemaVersion": "cardbi.smartbi-producer-result.v1",
            "query": {
                "sourceAlias": parameters["source_alias"],
                "sourceResourceId": request.batch_identity.source_resource_id,
                "institutionId": parameters["institution_id"],
                "businessDate": request.batch_identity.business_date.isoformat(),
                "startDate": parameters["start_date"],
                "endDate": parameters["end_date"],
                "toolVersion": outcome.health.tool_version,
                "toolExpiresAt": _format_utc(outcome.health.tool_expires_at),
                "credentialExpiresAt": _format_utc(outcome.health.credential_expires_at),
            },
            "result": _cli_result_mapping(outcome),
            "actualSourceAttemptCount": actual_source_attempts,
        }
    )


def _validate_inputs(
    request: ExtractionRequest,
    outcome: SmartBiCliResult,
    evidence: CanonicalCsvEvidence,
    metadata: SafeExtractorMetadata,
    max_data_bytes: int,
) -> None:
    if not isinstance(request, ExtractionRequest) or not isinstance(outcome, SmartBiCliResult):
        raise TypeError("request and outcome must use SmartBI boundary types")
    if not isinstance(evidence, CanonicalCsvEvidence) or not isinstance(
        metadata, SafeExtractorMetadata
    ):
        raise TypeError("evidence and metadata must use package boundary types")
    if request.batch_identity != outcome.batch_identity:
        raise PackageError(PackageErrorCode.INVALID_INPUT)
    if outcome.row_count != outcome.total_rows or outcome.row_count != evidence.parsed_rows:
        raise PackageError(PackageErrorCode.INVALID_INPUT)
    if evidence.canonical_file_size > max_data_bytes:
        raise PackageError(PackageErrorCode.INVALID_INPUT)
    parameters = request.source_parameters
    expected_date = request.batch_identity.business_date.isoformat()
    if set(parameters) != {"source_alias", "institution_id", "start_date", "end_date"} or (
        parameters.get("source_alias") != _SOURCE_ALIAS
        or parameters.get("institution_id") != request.batch_identity.institution_id
        or parameters.get("start_date") != expected_date
        or parameters.get("end_date") != expected_date
    ):
        raise PackageError(PackageErrorCode.INVALID_INPUT)


def _relative_directory(request: ExtractionRequest) -> Path:
    parts = (
        _SOURCE_ALIAS,
        request.batch_identity.institution_id,
        request.batch_identity.business_date.isoformat(),
        request.run_id,
    )
    for part in parts:
        _require_safe_segment(part)
    return Path(*parts)


def _require_safe_segment(value: str) -> None:
    if (
        not value
        or value != unicodedata.normalize("NFC", value)
        or value in {".", ".."}
        or any(
            character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
            for character in value
        )
    ):
        raise PackageError(PackageErrorCode.UNSAFE_PATH)


def _ensure_safe_chain(
    root: Path, relative: Path, *, create: bool
) -> tuple[Path, list[_HeldDirectory]]:
    current = root
    guards = [_open_held_directory(root)]
    try:
        for part in relative.parts:
            _require_safe_segment(part)
            parent = guards[-1]
            entries = os.listdir(parent.path if parent.windows_handle else parent.descriptor)
            matches = [entry for entry in entries if entry.casefold() == part.casefold()]
            if matches and all(entry != part for entry in matches):
                raise PackageError(PackageErrorCode.UNSAFE_PATH)
            child = current / part
            if not matches:
                if not create:
                    raise PackageError(PackageErrorCode.PACKAGE_CONFLICT)
                if parent.windows_handle:
                    child.mkdir(mode=0o700)
                else:
                    os.mkdir(part, mode=0o700, dir_fd=parent.descriptor)
            guard = _open_held_directory(child)
            _assert_held_directory_named(parent)
            guards.append(guard)
            current = child
        return current, guards
    except BaseException:
        _close_guards(guards)
        raise


def _close_guards(guards: list[_HeldDirectory]) -> None:
    for guard in reversed(guards):
        guard.close()


def _existing_directory(path: Path) -> Path:
    if not isinstance(path, Path):
        raise TypeError("managed roots must be Paths")
    named = path.lstat()
    if (
        not stat.S_ISDIR(named.st_mode)
        or path.is_symlink()
        or (getattr(named, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    ):
        raise PackageError(PackageErrorCode.UNSAFE_PATH)
    resolved = path.resolve(strict=True)
    return resolved


def _device(path: Path) -> int:
    return path.stat(follow_symlinks=False).st_dev


def _require_safe_text(name: str, value: object) -> None:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 128
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
        or "/" in value
        or "\\" in value
    ):
        raise ValueError(f"{name} must be safe non-path text")
