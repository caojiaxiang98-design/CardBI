"""Evidence-first orchestration for one managed SmartBI extraction unit."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
from pathlib import Path
import shutil
import tempfile
import threading
import time
from typing import Protocol, cast

from cardbi.connector.models import (
    ExtractionRequest,
    ExtractionResult,
    ExtractionStatus,
)
from cardbi.connector.smartbi.command import SmartBiCommand, build_card_order2_managed_command
from cardbi.connector.smartbi.artifact import SmartBiArtifactEvidence, SmartBiArtifactInspector
from cardbi.connector.smartbi.capability import (
    SmartBiProfileMode,
    SmartBiCliCapabilityProfile,
    load_capability_profile,
)
from cardbi.connector.smartbi.profile import ExistingCliProfileBinding, ProfileBindingError
from cardbi.connector.smartbi.native_result import (
    NormalizedExtractionResult,
    normalize_native_result,
)
from cardbi.connector.smartbi.output import reserve_output, OutputIdentityError
from cardbi.connector.smartbi.launch import LaunchRecorder
from cardbi.connector.smartbi.encoding import (
    CanonicalCsvEvidence,
    CsvConversionError,
    StagingOrphanIdentity,
    canonicalize_smartbi_csv,
)
from cardbi.connector.smartbi.ledger import (
    AttemptIdentity,
    AttemptKind,
    AttemptOutcome,
    ExtractionLedgerService,
    Lease,
    LeaseLostError,
    OrphanIdentity,
    OrphanKind,
    OrphanLocation,
    PackageConflictError,
    PackageEvidence,
    PublicationReservation,
    RecoveryAction,
    UnitIdentity,
)
from cardbi.connector.smartbi.package import (
    PackageError,
    PackageErrorCode,
    PackageOrphanIdentity,
    PublishedRawPackage,
    PublicationEffect,
    RawPackagePublisher,
    SafeExtractorMetadata,
)
from cardbi.connector.smartbi.result import (
    SafeExtractionFailure,
    SmartBiToolHealth,
)
from cardbi.connector.smartbi.runner import ProcessOutcome, SmartBiProcessRunner
from cardbi.connector.smartbi.settings import SmartBiSettings
from cardbi.contracts.card_order2 import CARD_ORDER2_COLUMNS
from cardbi.ingestion.raw_verifier import RawPackageVerificationError, verify_raw_package
from cardbi.persistence.errors import SafePersistenceError

_EXTRACTOR_VERSION = "cardbi.smartbi.extractor.v1"
_RETRYABLE_SOURCE_CODES = frozenset(
    {"SMARTBI_SOURCE_UNAVAILABLE", "SMARTBI_CONNECTION_RESET", "SMARTBI_TIMEOUT"}
)


class RetryPolicy(Protocol):
    """Bounded, cancellation-aware source retry policy."""

    max_attempts: int

    def wait(self, retry_number: int, cancelled: Callable[[], bool]) -> bool: ...


Waiter = Callable[[float, Callable[[], bool]], bool]


@dataclass(frozen=True, slots=True)
class BoundedRetryPolicy:
    """Fixed bounded delays with an injectable wait boundary."""

    max_attempts: int
    backoff_seconds: tuple[float, ...]
    waiter: Waiter = lambda seconds, cancelled: _interruptible_wait(seconds, cancelled)

    def __post_init__(self) -> None:
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 6:
            raise ValueError("max_attempts must be between 1 and 6")
        if len(self.backoff_seconds) != self.max_attempts - 1:
            raise ValueError("exactly one bounded delay is required for every possible retry")
        if any(
            type(delay) not in {int, float} or not 0 <= delay <= 60
            for delay in self.backoff_seconds
        ):
            raise ValueError("backoff delays must be between 0 and 60 seconds")

    def wait(self, retry_number: int, cancelled: Callable[[], bool]) -> bool:
        if not 1 <= retry_number < self.max_attempts:
            raise ValueError("retry_number is outside the bounded policy")
        return self.waiter(float(self.backoff_seconds[retry_number - 1]), cancelled)


class _Runner(Protocol):
    def run(
        self,
        command: SmartBiCommand,
        timeout: float,
        *,
        launch_guard: Callable[[], AbstractContextManager[LaunchRecorder | None]],
    ) -> ProcessOutcome: ...


class _Publisher(Protocol):
    def inspect_candidate(
        self,
        request: ExtractionRequest,
        *,
        candidate_reserver: Callable[[str], None],
    ) -> PackageOrphanIdentity | None: ...

    def publish(
        self,
        request: ExtractionRequest,
        outcome: NormalizedExtractionResult,
        evidence: CanonicalCsvEvidence,
        metadata: SafeExtractorMetadata,
        *,
        artifact: SmartBiArtifactEvidence,
        capability: SmartBiCliCapabilityProfile,
        publication_guard: Callable[[PublicationEffect], None],
        candidate_reserver: Callable[[str], None],
        candidate_observer: Callable[[PackageOrphanIdentity], None],
        atomic_candidate_observer: Callable[[PublishedRawPackage], None],
    ) -> PublishedRawPackage: ...


Clock = Callable[[], datetime]
WorkspaceFactory = Callable[[Path], AbstractContextManager[Path]]
CommandBuilder = Callable[
    [ExtractionRequest, SmartBiSettings, Path, ExistingCliProfileBinding], SmartBiCommand
]
RunnerFactory = Callable[[ExistingCliProfileBinding], _Runner]
ResultParser = Callable[..., NormalizedExtractionResult | SafeExtractionFailure]
Converter = Callable[..., CanonicalCsvEvidence]
PackageVerifier = Callable[[str], PackageEvidence]


class SmartBiCliExtractor:
    """Run the managed CLI once per fenced attempt and publish immutable RAW evidence."""

    def __init__(
        self,
        *,
        settings: SmartBiSettings,
        profile_binding: ExistingCliProfileBinding,
        artifact_inspector: SmartBiArtifactInspector,
        ledger: ExtractionLedgerService,
        publisher: RawPackagePublisher | _Publisher,
        package_verifier: PackageVerifier | None = None,
        retry_policy: RetryPolicy | None = None,
        clock: Clock,
        workspace_factory: WorkspaceFactory | None = None,
        command_builder: CommandBuilder = build_card_order2_managed_command,
        runner_factory: RunnerFactory | None = None,
        result_parser: ResultParser = normalize_native_result,
        converter: Converter = canonicalize_smartbi_csv,
        cancellation_requested: Callable[[], bool] = lambda: False,
    ) -> None:
        self._settings = settings
        if (
            settings.profile_mode is not SmartBiProfileMode.MANAGED_SERVICE
            or profile_binding.mode is not SmartBiProfileMode.MANAGED_SERVICE
        ):
            raise ValueError("SMARTBI_PROFILE_MODE_INVALID")
        if (
            settings.account_key != profile_binding.account_key
            or settings.profile_root != profile_binding.profile_root
        ):
            raise ValueError("SMARTBI_PROFILE_BINDING_INVALID")
        self._profile_binding = profile_binding
        self._artifact_inspector = artifact_inspector
        self._artifact: SmartBiArtifactEvidence | None = None
        self._ledger = ledger
        self._publisher = publisher
        self._clock = clock
        self._workspace_factory = workspace_factory or _temporary_workspace
        self._command_builder = command_builder
        self._runner_factory = runner_factory or self._default_runner
        self._result_parser = result_parser
        self._converter = converter
        self._cancelled = cancellation_requested
        self._effect_cancelled: Callable[[], bool] = cancellation_requested
        self._force_effect_termination: Callable[[], bool] = lambda: False
        self._retry = retry_policy or BoundedRetryPolicy(
            settings.max_attempts,
            tuple(min(float(2**index), 60.0) for index in range(settings.max_attempts - 1)),
        )
        self._package_verifier = package_verifier or self._verify_package

    @property
    def max_source_attempts(self) -> int:
        """Expose the effective retry policy for strict P0 construction gates."""
        return self._retry.max_attempts

    def extract(self, request: ExtractionRequest) -> ExtractionResult:
        """Resolve durable state, then perform only authorized one-way effects."""
        started_at = self._clock()
        identity = UnitIdentity(
            request.batch_identity.source_resource_id,
            request.batch_identity.institution_id,
            request.batch_identity.business_date,
        )
        lease_duration = timedelta(seconds=self._settings.lease_seconds)
        lease_owner = _lease_owner(self._settings.node_id, request)
        try:
            recovery = self._ledger.recover_unit(
                identity,
                lease_owner,
                lease_duration,
                self._package_verifier,
                started_at,
            )
        except PackageConflictError:
            return self._failed(started_at, "SMARTBI_RECOVERY_REQUIRED", None)
        except LeaseLostError:
            return self._failed(started_at, "SMARTBI_LEASE_UNAVAILABLE", None)
        except SafePersistenceError, RawPackageVerificationError:
            return self._failed(started_at, "SMARTBI_RECOVERY_REQUIRED", None)
        if recovery in {
            RecoveryAction.PACKAGE_CONFIRMED,
            RecoveryAction.ALREADY_CONFIRMED,
            RecoveryAction.ALREADY_ACKNOWLEDGED,
        }:
            return ExtractionResult(
                ExtractionStatus.EXTRACTED,
                None,
                0,
                started_at,
                self._clock(),
                None,
                recovery_action=recovery.value,
            )
        if recovery is RecoveryAction.RECOVERY_REQUIRED:
            return self._failed(started_at, "SMARTBI_RECOVERY_REQUIRED", None)
        health_failure = self._managed_health_failure(self._clock())
        if health_failure is not None:
            return self._failed(started_at, health_failure, None)
        try:
            self._capability = load_capability_profile(
                self._settings.capability_profile_path, self._settings.capability_profile_sha256
            )
            self._artifact = self._artifact_inspector.inspect()
            if (
                self._artifact.executable_sha256 != self._settings.executable_sha256
                or self._artifact.capability_profile_sha256 != self._capability.sha256
                or self._artifact.capability_profile_id != self._capability.profile_id
            ):
                raise ValueError("artifact binding mismatch")
            with self._profile_binding.hold():
                self._profile_binding.assert_identity()
        except OSError, ValueError:
            return self._failed(started_at, "SMARTBI_MANAGED_BINDING_INVALID", None)

        for source_attempt in range(1, self._retry.max_attempts + 1):
            if self._cancelled():
                return self._failed(started_at, "SMARTBI_CANCELLED", source_attempt - 1 or None)
            now = self._clock()
            try:
                lease = self._ledger.acquire_unit(identity, lease_owner, lease_duration, now)
            except SafePersistenceError:
                return self._failed(
                    started_at, "SMARTBI_LEDGER_UNAVAILABLE", source_attempt - 1 or None
                )
            if lease is None:
                return self._failed(
                    started_at, "SMARTBI_LEASE_UNAVAILABLE", source_attempt - 1 or None
                )
            attempt_identity = _attempt_record(request, source_attempt)
            try:
                current_lease = lease
                lease_lock = threading.Lock()
                heartbeat_lost = threading.Event()
                self._effect_cancelled = lambda: self._cancelled() or heartbeat_lost.is_set()
                self._force_effect_termination = lambda: heartbeat_lost.is_set()

                def gate() -> None:
                    nonlocal current_lease
                    if self._cancelled():
                        raise _AttemptFailure(0, "SMARTBI_CANCELLED", False)
                    if heartbeat_lost.is_set():
                        raise LeaseLostError()
                    with lease_lock:
                        current_lease = self._ledger.renew_unit(
                            current_lease, lease_duration, self._clock()
                        )
                    if self._cancelled():
                        raise _AttemptFailure(0, "SMARTBI_CANCELLED", False)

                def register_publication_evidence(
                    attempt_id: int,
                    *,
                    package: PublishedRawPackage | None = None,
                    orphan: PackageOrphanIdentity | None = None,
                ) -> None:
                    gate()
                    self._ledger.record_publication_evidence(
                        current_lease,
                        attempt_id,
                        self._clock(),
                        package=_package_evidence(package, self._clock()),
                        orphan=_orphan(orphan),
                    )
                    gate()

                def reserve_publication_candidate(attempt_id: int, candidate_name: str) -> None:
                    gate()
                    self._ledger.reserve_publication_candidate(
                        current_lease,
                        attempt_id,
                        PublicationReservation(candidate_name),
                        self._clock(),
                    )
                    gate()

                def mark_source_effect_active(attempt_id: int) -> int:
                    return self._ledger.mark_source_effect_active(
                        current_lease, attempt_id, self._clock()
                    )

                def source_launch_guard(
                    attempt_id: int, generation: int
                ) -> AbstractContextManager[LaunchRecorder]:
                    return self._ledger.source_launch_guard(
                        current_lease, attempt_id, generation, self._clock
                    )

                def mark_source_effect_unknown(attempt_id: int) -> None:
                    self._ledger.mark_source_effect_unknown(
                        current_lease, attempt_id, self._clock()
                    )

                def mark_source_effect_stopped(attempt_id: int) -> None:
                    self._ledger.mark_source_effect_stopped(
                        current_lease, attempt_id, self._clock()
                    )

                def heartbeat() -> None:
                    nonlocal current_lease
                    try:
                        with lease_lock:
                            current_lease = self._ledger.renew_unit(
                                current_lease, lease_duration, self._clock()
                            )
                    except LeaseLostError, SafePersistenceError:
                        heartbeat_lost.set()

                with _lease_heartbeat(
                    heartbeat,
                    heartbeat_lost,
                    interval_seconds=max(0.05, min(self._settings.lease_seconds / 3, 5.0)),
                ):
                    attempt_id, parsed, package = cast(
                        tuple[int, NormalizedExtractionResult, PublishedRawPackage],
                        self._ledger.run_source(
                            lease,
                            attempt_identity,
                            now,
                            lambda attempt_id: self._run_attempt(
                                request,
                                attempt_id,
                                source_attempt,
                                gate,
                                register_publication_evidence,
                                reserve_publication_candidate,
                                mark_source_effect_active,
                                mark_source_effect_unknown,
                                mark_source_effect_stopped,
                                source_launch_guard,
                            ),
                        ),
                    )
                    if heartbeat_lost.is_set():
                        raise LeaseLostError()
                lease = current_lease
            except LeaseLostError:
                return self._failed(started_at, "SMARTBI_LEASE_LOST", source_attempt)
            except SafePersistenceError, PackageConflictError:
                return self._failed(started_at, "SMARTBI_RECOVERY_REQUIRED", source_attempt)
            except _AttemptFailure as failure:
                lease = current_lease
                try:
                    self._record_failure(lease, failure.attempt_id, failure)
                except SafePersistenceError, PackageConflictError, LeaseLostError:
                    return self._failed(started_at, "SMARTBI_RECOVERY_REQUIRED", source_attempt)
                if (
                    not failure.retryable
                    or failure.code not in _RETRYABLE_SOURCE_CODES
                    or source_attempt >= self._retry.max_attempts
                ):
                    return self._failed(started_at, failure.code, source_attempt)
                if not self._retry.wait(source_attempt, self._cancelled):
                    if not self._record_cancellation(
                        identity,
                        request,
                        source_attempt + 1,
                        lease_duration,
                        lease_owner,
                    ):
                        return self._failed(started_at, "SMARTBI_RECOVERY_REQUIRED", source_attempt)
                    return self._failed(started_at, "SMARTBI_CANCELLED", source_attempt)
                continue

            try:
                candidate_evidence = PackageEvidence(
                    package.relative_directory,
                    package.manifest.data_file_sha256,
                    self._clock(),
                    package.manifest.raw_row_count,
                    package.manifest.raw_row_count,
                    package.manifest.raw_row_count,
                    package.manifest.raw_row_count,
                )
                gate()
                lease = current_lease
                package_evidence = self._package_verifier(package.relative_directory)
                if (
                    package_evidence.relative_identity != candidate_evidence.relative_identity
                    or package_evidence.package_sha256 != candidate_evidence.package_sha256
                ):
                    raise PackageConflictError()
                gate()
                lease = current_lease
                self._ledger.confirm_package(lease, attempt_id, package_evidence, self._clock())
            except (
                SafePersistenceError,
                PackageConflictError,
                LeaseLostError,
                RawPackageVerificationError,
            ):
                return self._failed(started_at, "SMARTBI_RECOVERY_REQUIRED", source_attempt)
            except _AttemptFailure:
                return self._failed(started_at, "SMARTBI_CANCELLED", source_attempt)
            try:
                gate()
            except _AttemptFailure:
                return self._failed(started_at, "SMARTBI_CANCELLED", source_attempt)
            except LeaseLostError, SafePersistenceError:
                return self._failed(started_at, "SMARTBI_RECOVERY_REQUIRED", source_attempt)
            return ExtractionResult(
                ExtractionStatus.PACKAGED,
                package.relative_directory,
                parsed.returned_rows,
                started_at,
                self._clock(),
                None,
                attempts_used=source_attempt,
                source_tool_version=parsed.artifact.reported_version,
                source_tool_expires_at=parsed.tool_expires_at,
            )
        return self._failed(started_at, "SMARTBI_INTERNAL_FAILURE", self._retry.max_attempts)

    def _run_attempt(
        self,
        request: ExtractionRequest,
        attempt_id: int,
        source_attempt: int,
        gate: Callable[[], None],
        register_publication_evidence: Callable[..., None],
        reserve_publication_candidate: Callable[[int, str], None],
        mark_source_effect_active: Callable[[int], int],
        mark_source_effect_unknown: Callable[[int], None],
        mark_source_effect_stopped: Callable[[int], None],
        source_launch_guard: Callable[[int, int], AbstractContextManager[LaunchRecorder]],
    ) -> tuple[int, NormalizedExtractionResult, PublishedRawPackage]:
        attempt_started_at = self._clock()
        source_effect_unresolved = False
        try:
            gate()
            existing_candidate = self._publisher.inspect_candidate(
                request,
                candidate_reserver=lambda name: reserve_publication_candidate(attempt_id, name),
            )
            if existing_candidate is not None:
                register_publication_evidence(attempt_id, orphan=existing_candidate)
                raise _AttemptFailure(
                    attempt_id,
                    PackageErrorCode.PUBLICATION_INDETERMINATE.value,
                    False,
                    _orphan(existing_candidate),
                )
            gate()
            with (
                self._workspace_factory(self._settings.staging_root) as workspace,
                ExitStack() as outputs,
            ):
                output_path = workspace / "source.csv"
                gate()
                with self._profile_binding.hold():
                    try:
                        command = self._command_builder(
                            request, self._settings, output_path, self._profile_binding
                        )
                    except ValueError:
                        raise _AttemptFailure(attempt_id, "SMARTBI_BATCH_MISMATCH", False) from None
                    gate()
                    generation = mark_source_effect_active(attempt_id)
                    try:
                        reserved = outputs.enter_context(reserve_output(output_path))
                        process = self._runner_factory(self._profile_binding).run(
                            command,
                            float(self._settings.timeout_seconds),
                            launch_guard=lambda: source_launch_guard(attempt_id, generation),
                        )
                    except Exception:
                        source_effect_unresolved = True
                        mark_source_effect_unknown(attempt_id)
                        raise _AttemptFailure(
                            attempt_id, "SMARTBI_RECOVERY_REQUIRED", False
                        ) from None
                    mark_source_effect_stopped(attempt_id)
                    reserved.assert_identity()
                    gate()
                    assert self._artifact is not None
                    parsed = self._result_parser(
                        process,
                        request.batch_identity,
                        output_path,
                        artifact=self._artifact,
                        tool_expires_at=self._settings.tool_expires_at,
                        credential_expires_at=self._settings.credential_expires_at,
                        result_contract=self._capability.result_contract,
                        now=self._clock(),
                    )
                    if isinstance(parsed, SafeExtractionFailure):
                        raise _AttemptFailure(attempt_id, parsed.code, parsed.retryable)
                    if (
                        type(parsed) is not NormalizedExtractionResult
                        or parsed.artifact != self._artifact
                        or parsed.tool_expires_at != self._settings.tool_expires_at
                        or parsed.credential_expires_at != self._settings.credential_expires_at
                    ):
                        raise _AttemptFailure(attempt_id, "SMARTBI_HEALTH_EVIDENCE_MISMATCH", False)
                    gate()
                    with self._converter(
                        output_path,
                        CARD_ORDER2_COLUMNS,
                        parsed.total_rows,
                        private_candidate_root=workspace,
                        reserved_output=reserved,
                    ) as evidence:
                        try:
                            _gated_evidence(evidence, gate).validate_source_unit(
                                request.batch_identity
                            )
                        except ValueError:
                            raise _AttemptFailure(
                                attempt_id, "SMARTBI_SOURCE_SECURITY_REJECTED", False
                            ) from None
                        finished_at = self._clock()
                        gate()
                        package = self._publisher.publish(
                            request,
                            parsed,
                            _gated_evidence(evidence, gate),
                            SafeExtractorMetadata(
                                source_name="card_order2.v1",
                                extractor_type="smartbi_cli",
                                extractor_version=_EXTRACTOR_VERSION,
                                source_node_id=self._settings.node_id,
                                classification="confidential",
                                source_encoding=evidence.source_encoding,
                                started_at=attempt_started_at,
                                finished_at=finished_at,
                                actual_source_attempts=source_attempt,
                            ),
                            artifact=self._artifact,
                            capability=self._capability,
                            publication_guard=lambda _effect: gate(),
                            candidate_reserver=lambda name: reserve_publication_candidate(
                                attempt_id, name
                            ),
                            candidate_observer=lambda orphan: register_publication_evidence(
                                attempt_id, orphan=orphan
                            ),
                            atomic_candidate_observer=lambda package: register_publication_evidence(
                                attempt_id, package=package
                            ),
                        )
                        return attempt_id, parsed, package
        except _AttemptFailure as failure:
            if failure.attempt_id == 0:
                failure.attempt_id = attempt_id
            raise
        except LeaseLostError, SafePersistenceError:
            raise
        except PackageError as error:
            raise _AttemptFailure(
                attempt_id,
                error.code.value,
                False,
                _orphan(error.orphan),
                _package_evidence(error.package_candidate, self._clock()),
            ) from None
        except CsvConversionError as error:
            raise _AttemptFailure(
                attempt_id, error.code.value, False, _orphan(error.orphan)
            ) from None
        except OutputIdentityError:
            raise _AttemptFailure(attempt_id, "SMARTBI_OUTPUT_IDENTITY_MISMATCH", False) from None
        except ProfileBindingError:
            raise _AttemptFailure(attempt_id, "SMARTBI_PROFILE_BINDING_INVALID", False) from None
        except KeyboardInterrupt, SystemExit, GeneratorExit:
            raise
        except Exception:
            code = (
                "SMARTBI_RECOVERY_REQUIRED"
                if source_effect_unresolved
                else "SMARTBI_INTERNAL_FAILURE"
            )
            raise _AttemptFailure(attempt_id, code, False) from None

    def _record_failure(self, lease: Lease, attempt_id: int, failure: _AttemptFailure) -> None:
        outcome = (
            AttemptOutcome.extracted(failure.package, orphan=failure.orphan)
            if failure.package is not None
            else AttemptOutcome.failed(failure.code, orphan=failure.orphan)
        )
        self._ledger.record_attempt(
            lease,
            attempt_id,
            outcome,
            self._clock(),
        )

    def _record_cancellation(
        self,
        identity: UnitIdentity,
        request: ExtractionRequest,
        retry_ordinal: int,
        lease_duration: timedelta,
        lease_owner: str,
    ) -> bool:
        try:
            now = self._clock()
            lease = self._ledger.acquire_unit(identity, lease_owner, lease_duration, now)
            if lease is None:
                return False
            attempt_id = cast(
                int,
                self._ledger.run_source(
                    lease,
                    _attempt_record(request, retry_ordinal, cancellation=True),
                    now,
                    lambda value: value,
                ),
            )
            self._ledger.record_attempt(
                lease,
                attempt_id,
                AttemptOutcome.failed("SMARTBI_CANCELLED"),
                self._clock(),
            )
            return True
        except SafePersistenceError, PackageConflictError, LeaseLostError:
            return False

    def _default_runner(self, profile_binding: ExistingCliProfileBinding) -> SmartBiProcessRunner:
        return SmartBiProcessRunner(
            profile_binding=profile_binding,
            executable=self._settings.executable,
            executable_sha256=self._settings.executable_sha256,
            cancellation_requested=lambda: self._effect_cancelled(),
            force_termination_requested=lambda: self._force_effect_termination(),
        )

    def _managed_health_failure(self, now: datetime) -> str | None:
        if self._settings.tool_expires_at <= now:
            return "SMARTBI_TOOL_EXPIRED"
        if self._settings.credential_expires_at <= now:
            return "SMARTBI_CREDENTIAL_EXPIRED"
        return None

    def _verify_package(self, relative: str) -> PackageEvidence:
        verified = verify_raw_package(
            self._settings.raw_root / relative,
            expected_version=1,
            max_bytes=2**63 - 1,
        )
        row_count = verified.manifest.raw_row_count
        return PackageEvidence(
            relative,
            verified.actual_sha256,
            self._clock(),
            row_count,
            row_count,
            verified.parsed_row_count,
            row_count,
        )

    def _failed(
        self, started_at: datetime, code: str, attempts_used: int | None
    ) -> ExtractionResult:
        return ExtractionResult(
            ExtractionStatus.FAILED,
            None,
            0,
            started_at,
            self._clock(),
            code,
            attempts_used=attempts_used,
        )

    def operational_events(
        self, request: ExtractionRequest, result: ExtractionResult
    ) -> tuple[dict[str, object], dict[str, object]]:
        """Build the two safe production events from ledger, disk, and result facts."""
        from cardbi.connector.smartbi.events import (
            ExtractionStage,
            ExtractionState,
            SmartBiExtractionEvent,
            SmartBiHealthEvent,
        )
        from cardbi.observability.safe_events import InstitutionAlias, SourceAlias

        identity = UnitIdentity(
            request.batch_identity.source_resource_id,
            request.batch_identity.institution_id,
            request.batch_identity.business_date,
        )
        facts = self._ledger.operational_facts(identity)
        usage = shutil.disk_usage(self._settings.raw_root)
        source_alias = SourceAlias("source.card-order2")
        institution_digest = hashlib.blake2s(
            request.batch_identity.institution_id.encode("utf-8"), digest_size=8
        ).hexdigest()
        institution_alias = InstitutionAlias(f"institution.{institution_digest}")
        succeeded = result.status in {ExtractionStatus.PACKAGED, ExtractionStatus.EXTRACTED}
        duration_ms = (
            max(0, int((result.finished_at - result.started_at).total_seconds() * 1000))
            if result.started_at is not None and result.finished_at is not None
            else 0
        )
        if succeeded:
            extraction = SmartBiExtractionEvent(
                run_id=request.run_id,
                source_alias=source_alias,
                institution_alias=institution_alias,
                business_date=request.batch_identity.business_date,
                state=ExtractionState.SUCCEEDED,
                stage=ExtractionStage.RAW_PACKAGE,
                attempt=result.attempts_used or request.attempt,
                duration_ms=duration_ms,
                raw_row_count=result.raw_row_count,
                parsed_row_count=result.raw_row_count,
            )
        else:
            extraction = SmartBiExtractionEvent.from_failure(
                run_id=request.run_id,
                source_alias=source_alias,
                institution_alias=institution_alias,
                business_date=request.batch_identity.business_date,
                state=ExtractionState.FAILED,
                stage=ExtractionStage.SOURCE_RESULT,
                attempt=result.attempts_used or request.attempt,
                duration_ms=duration_ms,
                failure=result.safe_error_code,
            )
        health = SmartBiHealthEvent.evaluate(
            run_id=request.run_id,
            source_alias=source_alias,
            institution_alias=institution_alias,
            business_date=request.batch_identity.business_date,
            now=self._clock(),
            tool_health=SmartBiToolHealth(
                "smartbiaic",
                (
                    self._artifact.reported_version
                    if self._artifact is not None
                    else self._settings.approved_tool_version
                ),
                self._settings.tool_expires_at,
                self._settings.credential_expires_at,
            ),
            checkpoint_at=facts.checkpoint_at,
            last_success_at=facts.last_success_at,
            disk_free_bytes=usage.free,
            disk_total_bytes=usage.total,
            consecutive_transient_failures=facts.consecutive_transient_failures,
            failure=result.safe_error_code,
        )
        return (
            {"event": "SMARTBI_EXTRACTION", **extraction.as_dict()},
            {"event": "SMARTBI_HEALTH", **health.as_dict()},
        )


class _AttemptFailure(Exception):
    def __init__(
        self,
        attempt_id: int,
        code: str,
        retryable: bool,
        orphan: OrphanIdentity | None = None,
        package: PackageEvidence | None = None,
    ) -> None:
        self.attempt_id = attempt_id
        self.code = code
        self.retryable = retryable
        self.orphan = orphan
        self.package = package
        super().__init__(code)


class _GatedEvidence:
    def __init__(self, evidence: CanonicalCsvEvidence, gate: Callable[[], None]) -> None:
        self._evidence = evidence
        self._gate = gate

    def __getattr__(self, name: str) -> object:
        return getattr(self._evidence, name)

    def copy_source_snapshot_to(self, destination: Path) -> object:
        self._gate()
        return self._evidence.copy_source_snapshot_to(destination)

    def copy_canonical_to(self, destination: Path) -> object:
        self._gate()
        return self._evidence.copy_canonical_to(destination)


def _gated_evidence(
    evidence: CanonicalCsvEvidence, gate: Callable[[], None]
) -> CanonicalCsvEvidence:
    if isinstance(evidence, CanonicalCsvEvidence):
        return evidence.with_effect_gate(gate)
    return cast(CanonicalCsvEvidence, _GatedEvidence(evidence, gate))


def _attempt_identity(
    request: ExtractionRequest, retry_ordinal: int, *, cancellation: bool = False
) -> str:
    if type(retry_ordinal) is not int or not 1 <= retry_ordinal <= 6:
        raise ValueError("retry ordinal must be between 1 and 6")
    run_bytes = request.run_id.encode("utf-8")
    digest = hashlib.blake2b(digest_size=24, person=b"cardbi-att-v2")
    digest.update(len(run_bytes).to_bytes(2, "big"))
    digest.update(run_bytes)
    digest.update(request.attempt.to_bytes(4, "big", signed=False))
    digest.update(retry_ordinal.to_bytes(1, "big"))
    digest.update(b"C" if cancellation else b"S")
    return f"sbi2-{digest.hexdigest()}"


def _lease_owner(node_id: str, request: ExtractionRequest) -> str:
    digest = hashlib.blake2b(
        request.run_id.encode("utf-8"), digest_size=12, person=b"cardbi-own-v1"
    ).hexdigest()
    return f"{node_id}.{digest}"


def _attempt_record(
    request: ExtractionRequest, retry_ordinal: int, *, cancellation: bool = False
) -> AttemptIdentity:
    return AttemptIdentity(
        _attempt_identity(request, retry_ordinal, cancellation=cancellation),
        request.run_id,
        request.attempt,
        retry_ordinal,
        AttemptKind.CANCELLATION if cancellation else AttemptKind.SOURCE,
    )


def _orphan(
    value: PackageOrphanIdentity | StagingOrphanIdentity | None,
) -> OrphanIdentity | None:
    if value is None:
        return None
    candidate_name = (
        value.candidate_name if isinstance(value, PackageOrphanIdentity) else value.staging_name
    )
    kind = (
        OrphanKind.RAW_PACKAGE_DIRECTORY
        if isinstance(value, PackageOrphanIdentity)
        else OrphanKind.RETAINED_COPY_FILE
    )
    return OrphanIdentity(
        candidate_name,
        value.volume_id,
        value.object_id,
        kind,
        OrphanLocation.MANAGED_STAGING,
    )


def _package_evidence(
    package: PublishedRawPackage | None, verified_at: datetime
) -> PackageEvidence | None:
    if package is None:
        return None
    return PackageEvidence(
        package.relative_directory,
        package.manifest.data_file_sha256,
        verified_at,
        package.manifest.raw_row_count,
        package.manifest.raw_row_count,
        package.manifest.raw_row_count,
        package.manifest.raw_row_count,
    )


@contextmanager
def _temporary_workspace(root: Path) -> Iterator[Path]:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="source-", dir=root) as directory:
        yield Path(directory)


def _interruptible_wait(seconds: float, cancelled: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        if cancelled():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        time.sleep(min(remaining, 0.1))


@contextmanager
def _lease_heartbeat(
    renew: Callable[[], None], lost: threading.Event, *, interval_seconds: float
) -> Iterator[None]:
    stop = threading.Event()

    def work() -> None:
        while not stop.wait(interval_seconds):
            try:
                renew()
            except Exception:
                lost.set()
                return
            if lost.is_set():
                return

    thread = threading.Thread(target=work, name="cardbi-smartbi-lease", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=max(1.0, interval_seconds * 2))
        if thread.is_alive():
            lost.set()
