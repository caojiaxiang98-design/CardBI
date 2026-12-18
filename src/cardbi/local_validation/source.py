"""One-shot personal local source assembly; no SQL, discovery, or formal evidence."""

from collections.abc import Callable, Mapping
from contextlib import ExitStack
from datetime import UTC, datetime
import hashlib
import logging
import os
import time
from typing import Protocol, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

from cardbi.connector.smartbi.capability import SmartBiProfileMode
from cardbi.connector.smartbi.command import (
    SmartBiCommand,
    SmartBiCommandIdentity,
    resolve_source_resource_id,
)
from cardbi.connector.smartbi.native_result import (
    _contradicts_success,
    _native_expiry,
    _parse_json,
    parse_native_output_counts,
)
from cardbi.connector.smartbi.result import SafeExtractionFailure, _valid_observed_version
from cardbi.contracts.report_input import _wire
from cardbi.local_validation.contracts import (
    LocalAttempt,
    LocalAttemptState,
    LocalCleanupProof,
    LocalErrorCode,
    LocalLaunchEvent,
    LocalLaunchKind,
    LocalRunContext,
    LocalSourceEvidence,
)
from cardbi.local_validation.local_source_artifacts import (
    LocalHeldSourceArtifact,
    LocalSourceArtifactStore,
    LocalSourceError,
    _binding,
    _digest,
    _EVIDENCE_RESERVE_BYTES,
)
from cardbi.local_validation.ports import LocalJobRepository
from cardbi.local_validation.native_cleanup import ProtectedLocalNativeCleanupInspector
from cardbi.local_validation.process import (
    LocalContainedChild,
    LocalProcessOutcome,
    LocalProcessSupervisor,
    ProcessStatus,
)
from cardbi.local_validation.settings import LocalSettings
from cardbi.local_validation.storage import (
    AclReader,
    FreeBytesReader,
    LocalStorageError,
    hold_local_profile,
    preflight_local,
    reserve_local_output,
    reserve_local_capacity,
)

__all__ = [
    "PersonalLocalSourceRunner",
    "LocalSourceArtifactStore",
    "LocalHeldSourceArtifact",
    "LocalSourceError",
]


class _Supervisor(Protocol):
    def run(
        self,
        command: SmartBiCommand,
        *,
        executable_sha256: str,
        environment: Mapping[str, str],
        timeout_seconds: float,
        record_contained: Callable[[LocalContainedChild], None],
        cancellation_requested: Callable[[], bool],
        lease_valid: Callable[[], bool],
    ) -> LocalProcessOutcome: ...


def _now() -> datetime:
    return datetime.now(UTC)


def _log_result_rejection(failure: SafeExtractionFailure) -> None:
    """Keep the closed parser reason without emitting native JSON or file paths."""
    logging.getLogger(__name__).warning("local_source_result_rejected code=%s", failure.code)


def _outcome_record(outcome: LocalProcessOutcome) -> dict[str, object]:
    return {
        "status": outcome.status.value,
        "exit_code": outcome.exit_code,
        "started_at_utc": _wire(outcome.started_at_utc),
        "finished_at_utc": _wire(outcome.finished_at_utc),
        "cleanup_confirmed": outcome.cleanup_confirmed,
        "active_process_count": outcome.active_process_count,
        "child": _wire(outcome.contained_child),
    }


def _health(payload: bytes) -> str | None:
    """Observe actual optional version/expiry, without manufacturing formal health."""
    parsed = _parse_json(payload)
    if not isinstance(parsed, dict):
        raise LocalSourceError(LocalErrorCode.SOURCE_INCOMPLETE)
    versions: list[str] = []
    for section in (parsed, *(parsed[name] for name in ("tool", "credential") if name in parsed)):
        if not isinstance(section, dict) or _contradicts_success(section):
            raise LocalSourceError(LocalErrorCode.SOURCE_FAILED)
        if "expiresAt" in section:
            expiry = _native_expiry(section["expiresAt"])
            if expiry is None or expiry <= _now():
                raise LocalSourceError(LocalErrorCode.SOURCE_FAILED)
        if any(
            key in section and section[key] is not expected
            for key, expected in (
                ("expired", False),
                ("success", True),
                ("authenticated", True),
                ("authorized", True),
            )
        ):
            raise LocalSourceError(LocalErrorCode.SOURCE_FAILED)
        if "version" in section:
            version = section["version"]
            if not _valid_observed_version(version):
                raise LocalSourceError(LocalErrorCode.SCHEMA_DRIFT)
            versions.append(version)
    if len(set(versions)) > 1:
        raise LocalSourceError(LocalErrorCode.SCHEMA_DRIFT)
    return versions[0] if versions else None


def _authority_error(
    context: LocalRunContext,
    cancellation_requested: Callable[[], bool],
    lease_valid: Callable[[], bool],
) -> LocalErrorCode | None:
    """Authority callbacks cannot grant time past the enclosing source deadline."""
    if context.deadline_utc <= _now():
        return LocalErrorCode.TIMEOUT
    try:
        cancelled = cancellation_requested()
    except Exception:
        cancelled = True
    try:
        valid = lease_valid()
    except Exception:
        valid = False
    if context.deadline_utc <= _now():
        return LocalErrorCode.TIMEOUT
    if cancelled:
        return LocalErrorCode.CANCELLED
    if not valid:
        return LocalErrorCode.LEASE_LOST
    return None


class PersonalLocalSourceRunner:
    def __init__(
        self,
        settings: LocalSettings,
        repository: LocalJobRepository,
        *,
        cancellation_requested: Callable[[], bool],
        lease_valid: Callable[[], bool],
        process_supervisor: _Supervisor | None = None,
        artifact_store: LocalSourceArtifactStore | None = None,
        acl_reader: AclReader | None = None,
        free_bytes: FreeBytesReader | None = None,
    ) -> None:
        self._settings, self._repository = settings, repository
        self._process = (
            process_supervisor if process_supervisor is not None else LocalProcessSupervisor()
        )
        self._store = (
            artifact_store
            if artifact_store is not None
            else LocalSourceArtifactStore(settings, acl_reader=acl_reader)
        )
        if self._store.settings != settings:
            raise LocalSourceError(LocalErrorCode.PLAN_STALE)
        self._cancel, self._lease = cancellation_requested, lease_valid
        self._acl, self._free = acl_reader, free_bytes

    def _validate(self, attempt: LocalAttempt, context: LocalRunContext) -> None:
        try:
            attempt.__post_init__()
            attempt.reuse_key.__post_init__()
            attempt.reuse_key.launch_key.__post_init__()
            context.__post_init__()
            self._settings.__post_init__()
        except Exception:
            raise LocalSourceError(LocalErrorCode.PLAN_STALE) from None
        key, policy = attempt.reuse_key.launch_key, self._settings.policy
        if (
            context.policy != policy
            or attempt.timeout_seconds != policy.timeout_seconds
            or self._settings.profile_mode is not SmartBiProfileMode.PERSONAL_NONFORMAL
            or key.source != "card_order2.v1"
            or key.institution_id not in policy.institution_ids
            or key.business_date >= _now().astimezone(ZoneInfo("Asia/Shanghai")).date()
            or policy.frozen_window.start <= key.business_date <= policy.frozen_window.end
            or not context.owner_token
            or context.fencing_token <= 0
        ):
            raise LocalSourceError(LocalErrorCode.PLAN_STALE)
        if attempt.state is not LocalAttemptState.PLANNED:
            raise LocalSourceError(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
        if context.deadline_utc <= _now():
            raise LocalSourceError(LocalErrorCode.TIMEOUT)

    def run(self, attempt: LocalAttempt, context: LocalRunContext) -> LocalSourceEvidence:
        self._validate(attempt, context)
        started = _now()
        settings, key = self._settings, attempt.reuse_key.launch_key
        request: dict[str, object] = {
            "source": key.source,
            "resource_id": resolve_source_resource_id(key.source),
            "institution_id": key.institution_id,
            "start_date": key.business_date.isoformat(),
            "end_date": key.business_date.isoformat(),
            "account_key": "cardbi-v220",
            "limit": 0,
        }
        try:
            # A small exclusive local tombstone closes replay/crash gaps in the
            # idempotent reserve port. No profile/preflight/child precedes DB budget.
            with self._store._begin(attempt) as writer, ExitStack() as capacity_stack:
                try:
                    reserved = self._repository.reserve_launch(
                        attempt.attempt_id, context.owner_token
                    )
                except Exception:
                    raise LocalSourceError(LocalErrorCode.COMMIT_UNKNOWN) from None
                if (
                    _binding(reserved) != _binding(attempt)
                    or reserved.state is not LocalAttemptState.LAUNCH_RESERVED
                    or reserved.reserved_at_utc is None
                    or reserved.reserved_at_utc < started
                ):
                    raise LocalSourceError(LocalErrorCode.COMMIT_UNKNOWN)
                preflight = preflight_local(settings, acl_reader=self._acl, free_bytes=self._free)
                if (
                    preflight.binding_generation != attempt.reuse_key.binding_generation
                    or preflight.artifact_sha256 != attempt.reuse_key.artifact_sha256
                    or preflight.capability_sha256 != attempt.reuse_key.capability_sha256
                ):
                    raise LocalSourceError(LocalErrorCode.PLAN_STALE)
                capacity = capacity_stack.enter_context(
                    reserve_local_capacity(
                        settings,
                        reserve_bytes=2 * settings.policy.max_source_bytes
                        + _EVIDENCE_RESERVE_BYTES,
                        acl_reader=self._acl,
                        free_bytes=self._free,
                    )
                )
                writer.reserve_writes(capacity.before_write)
                events: list[LocalLaunchEvent] = []
                recorder_unknown = False
                limit_exceeded = False
                with (
                    hold_local_profile(settings, acl_reader=self._acl) as profile,
                    reserve_local_output(
                        attempt.attempt_id, settings, acl_reader=self._acl, free_bytes=self._free
                    ) as output,
                ):
                    capacity.bind_output(output)
                    if (
                        profile.binding_generation != attempt.reuse_key.binding_generation
                        or profile.account_key != "cardbi-v220"
                    ):
                        raise LocalSourceError(LocalErrorCode.PLAN_STALE)
                    output.assert_identity()
                    day = key.business_date.isoformat()
                    command = SmartBiCommand(
                        (
                            str(settings.executable),
                            "businessView",
                            "query",
                            "--id",
                            resolve_source_resource_id(key.source),
                            "--param",
                            f"刷卡机构编号={key.institution_id}",
                            "--param",
                            f"card_trade_time_s={day}",
                            "--param",
                            f"card_trade_time_e={day}",
                            "--output",
                            str(output.path),
                            "--account-key",
                            "cardbi-v220",
                            "--limit",
                            "0",
                        ),
                        SmartBiCommandIdentity(
                            key.source,
                            "institution."
                            + hashlib.blake2s(
                                key.institution_id.encode(), digest_size=8
                            ).hexdigest(),
                            day,
                            day,
                        ),
                    )

                    def contained(child: LocalContainedChild) -> None:
                        nonlocal recorder_unknown
                        profile.assert_identity()
                        output.assert_identity()
                        payload = {
                            "binding": _binding(attempt),
                            "request": request,
                            "command_sha256": _digest(list(command.argv)),
                            "child": _wire(child),
                        }
                        event = LocalLaunchEvent(
                            uuid4().hex,
                            attempt.attempt_id,
                            LocalLaunchKind.CONTAINED,
                            _now(),
                            _digest(payload),
                            child.process_identity_sha256,
                        )
                        events.append(event)
                        writer.json("contained.json", {**payload, "event": _wire(event)})
                        try:
                            self._repository.record_launch(
                                attempt.attempt_id, context.owner_token, event
                            )
                            # Durable permission-to-resume intent, not remote success.
                            resumed = LocalLaunchEvent(
                                uuid4().hex,
                                attempt.attempt_id,
                                LocalLaunchKind.RESUMED,
                                _now(),
                                _digest(_wire(event)),
                                child.process_identity_sha256,
                            )
                            events.append(resumed)
                            writer.json("resume-intent.json", {"event": _wire(resumed)})
                            self._repository.record_launch(
                                attempt.attempt_id, context.owner_token, resumed
                            )
                        except Exception:
                            recorder_unknown = True
                            raise LocalSourceError(LocalErrorCode.COMMIT_UNKNOWN) from None

                    last_check = 0.0

                    def lease() -> bool:
                        nonlocal limit_exceeded, last_check
                        if (
                            os.fstat(output.reserved_output.descriptor).st_size
                            > settings.policy.max_source_bytes
                        ):
                            limit_exceeded = True
                            return False
                        if time.monotonic() - last_check >= 0.25:
                            profile.assert_identity()
                            output.reserved_output.assert_identity()
                            last_check = time.monotonic()
                        return self._lease()

                    environment = {
                        name: os.environ[name]
                        for name in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE")
                        if name in os.environ
                    }
                    environment.update(
                        {
                            "HOME": str(profile.profile_root),
                            "USERPROFILE": str(profile.profile_root),
                            "APPDATA": str(profile.profile_root),
                            "LOCALAPPDATA": str(profile.profile_root),
                            "TEMP": str(settings.temp_root),
                            "TMP": str(settings.temp_root),
                        }
                    )
                    remaining = (context.deadline_utc - _now()).total_seconds()
                    if remaining <= 0:
                        raise LocalSourceError(LocalErrorCode.TIMEOUT)
                    outcome = self._process.run(
                        command,
                        executable_sha256=settings.executable_sha256,
                        environment=environment,
                        timeout_seconds=min(float(attempt.timeout_seconds), remaining),
                        record_contained=contained,
                        cancellation_requested=self._cancel,
                        lease_valid=lease,
                    )
                    writer.write("response.bin", outcome.stdout)
                    writer.write("stderr.bin", outcome.stderr)
                    verified = (
                        outcome.cleanup_confirmed is True
                        and type(outcome.active_process_count) is int
                        and outcome.active_process_count == 0
                        and outcome.contained_child is not None
                    )
                    raw: dict[str, object] | None = None
                    if verified and (
                        os.fstat(output.reserved_output.descriptor).st_size > 0
                        or (outcome.status is ProcessStatus.SUCCEEDED and bool(outcome.stdout))
                    ):
                        try:
                            raw = writer.original(output.reserved_output)
                        except LocalSourceError:
                            limit_exceeded = True
                    private_outcome = _outcome_record(outcome)
                    proof = LocalCleanupProof(
                        attempt.attempt_id,
                        _now(),
                        outcome.active_process_count
                        if outcome.contained_child is not None
                        else None,
                        verified,
                        True,
                        _digest(private_outcome),
                    )
                    error: LocalErrorCode | None = {
                        ProcessStatus.TIMED_OUT: LocalErrorCode.TIMEOUT,
                        ProcessStatus.CANCELLED: LocalErrorCode.CANCELLED,
                        ProcessStatus.LEASE_LOST: LocalErrorCode.LEASE_LOST,
                        ProcessStatus.CLEANUP_FAILED: LocalErrorCode.CLEANUP_UNKNOWN,
                        ProcessStatus.OUTPUT_LIMIT_EXCEEDED: LocalErrorCode.LIMIT_EXCEEDED,
                    }.get(outcome.status)
                    if outcome.status is not ProcessStatus.SUCCEEDED and error is None:
                        error = LocalErrorCode.SOURCE_FAILED
                    if limit_exceeded:
                        error = LocalErrorCode.LIMIT_EXCEEDED
                    if recorder_unknown:
                        error = LocalErrorCode.COMMIT_UNKNOWN
                    if not verified:
                        error = LocalErrorCode.CLEANUP_UNKNOWN
                    count: int | None = None
                    version: str | None = None
                    if error is None and (
                        type(outcome.exit_code) is not int or outcome.exit_code != 0
                    ):
                        error = LocalErrorCode.SOURCE_FAILED
                    if error is None:
                        counts = parse_native_output_counts(outcome.stdout, output.path)
                        if isinstance(counts, SafeExtractionFailure):
                            _log_result_rejection(counts)
                            error = LocalErrorCode.SOURCE_INCOMPLETE
                        else:
                            try:
                                version = _health(outcome.stdout)
                                count = counts.total_rows
                            except LocalSourceError as failure:
                                error = failure.code
                    if error is None:
                        error = _authority_error(context, self._cancel, lease)
                    if error is not None:
                        count = None
                    evidence: LocalSourceEvidence | None = None
                    if proof is not None:
                        state = (
                            LocalAttemptState.EXTRACTED
                            if error is None
                            else (
                                LocalAttemptState.UNKNOWN
                                if error is LocalErrorCode.CLEANUP_UNKNOWN
                                else LocalAttemptState.TIMED_OUT
                                if error is LocalErrorCode.TIMEOUT
                                else LocalAttemptState.CANCELLED
                                if error is LocalErrorCode.CANCELLED
                                else LocalAttemptState.FAILED
                            )
                        )
                        evidence = LocalSourceEvidence(
                            attempt.attempt_id,
                            attempt.reuse_key,
                            state,
                            outcome.started_at_utc,
                            outcome.finished_at_utc,
                            _digest(_wire(events[0])) if events else _digest(request),
                            hashlib.sha256(outcome.stdout).hexdigest() if outcome.stdout else None,
                            str(raw["sha256"]) if raw is not None else None,
                            cast(int, raw["size"]) if raw is not None else None,
                            count,
                            proof,
                            outcome.exit_code,
                            outcome.status is ProcessStatus.TIMED_OUT
                            or error is LocalErrorCode.TIMEOUT,
                            outcome.status is ProcessStatus.CANCELLED
                            or error is LocalErrorCode.CANCELLED,
                            error,
                        )
                    record_sha = writer.json(
                        "record.json",
                        {
                            "schema": "cardbi.local-source-record.v1",
                            "binding": _binding(attempt),
                            "request": request,
                            "command_sha256": _digest(list(command.argv)),
                            "outcome": private_outcome,
                            "events": [_wire(e) for e in events],
                            "cleanup": _wire(proof),
                            "evidence": _wire(evidence),
                            "observed_version": version,
                            "files": dict(writer.files),
                        },
                    )
                    if recorder_unknown:
                        raise LocalSourceError(LocalErrorCode.COMMIT_UNKNOWN)
                    cleanup_event = LocalLaunchEvent(
                        uuid4().hex,
                        attempt.attempt_id,
                        LocalLaunchKind.CLEANUP,
                        _now(),
                        _digest(_wire(proof)),
                        outcome.contained_child.process_identity_sha256
                        if outcome.contained_child
                        else None,
                        proof,
                    )
                    try:
                        self._repository.record_launch(
                            attempt.attempt_id, context.owner_token, cleanup_event
                        )
                    except Exception:
                        raise LocalSourceError(LocalErrorCode.COMMIT_UNKNOWN) from None
                    profile.assert_identity()
                    output.assert_identity()
                assert evidence is not None
                if evidence.state is LocalAttemptState.EXTRACTED:
                    authority_error = _authority_error(context, self._cancel, self._lease)
                    if authority_error is not None:
                        raise LocalSourceError(authority_error)
                    writer.json(
                        "receipt.json",
                        {
                            "record_sha256": record_sha,
                            "evidence_sha256": _digest(_wire(evidence)),
                            "cleanup_event_sha256": _digest(_wire(cleanup_event)),
                        },
                    )
                return evidence
        except LocalSourceError:
            raise
        except LocalStorageError as failure:
            raise LocalSourceError(
                LocalErrorCode.LIMIT_EXCEEDED
                if str(failure) == "LOCAL_STORAGE_LIMIT_EXCEEDED"
                else LocalErrorCode.SOURCE_FAILED
            ) from None
        except Exception:
            raise LocalSourceError() from None

    def inspect_local_cleanup(self, attempt: LocalAttempt) -> LocalCleanupProof:
        return ProtectedLocalNativeCleanupInspector(self._store).inspect_local_cleanup(attempt)
