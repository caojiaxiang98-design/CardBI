"""Crash-visible filesystem queue with one immutable file per state transition."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
import importlib
import json
import os
from pathlib import Path
import re
import threading
import uuid

from cardbi.contracts.access import ApplicationRole, Principal
from cardbi.contracts.report_input import SafeCode, SnapshotContractError

_HEX = re.compile(r"[0-9a-f]{64}\Z")
_JOB_ID = re.compile(r"[0-9a-f]{32}\Z")
_REPORT_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}\Z")


class ExportFormat(StrEnum):
    HTML = "html"
    CSV = "csv"
    PDF = "pdf"


class ExportState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETE = "complete"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class ExportJob:
    job_id: str
    actor_ref: str
    role: str
    institution_ids: tuple[str, ...]
    report_id: str
    snapshot_id: str
    format: ExportFormat
    state: ExportState
    requested_at_utc: str
    expires_at_utc: str
    claimed_at_utc: str | None = None
    output_sha256: str | None = None
    output_size: int | None = None
    safe_error_code: str | None = None


class FileExportQueue:
    """A bounded queue intended for one protected export volume."""

    def __init__(
        self,
        root: Path,
        *,
        maximum_pending_jobs: int,
        retention_seconds: int,
        maximum_output_bytes: int,
        running_timeout_seconds: int,
    ) -> None:
        if (
            not root.is_absolute()
            or maximum_pending_jobs < 1
            or retention_seconds < 60
            or maximum_output_bytes < 1024
            or running_timeout_seconds < 60
        ):
            raise ValueError("export settings are invalid")
        self.root = root.resolve()
        self.maximum_pending_jobs = maximum_pending_jobs
        self.retention_seconds = retention_seconds
        self.maximum_output_bytes = maximum_output_bytes
        self.running_timeout_seconds = running_timeout_seconds
        self._thread_lock = threading.Lock()
        for name in (
            "pending",
            "running",
            "complete",
            "failed",
            "output",
            "audit",
            "tmp",
            "corrupt",
        ):
            directory = self.root / name
            directory.mkdir(parents=True, exist_ok=True)
            if directory.is_symlink() or not directory.is_dir():
                raise ValueError("export directory is invalid")
        lock_descriptor = os.open(self.root / "queue.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.fstat(lock_descriptor).st_size == 0:
                self._write_all(lock_descriptor, b"\0")
                os.fsync(lock_descriptor)
        finally:
            os.close(lock_descriptor)

    def enqueue(
        self,
        principal: Principal,
        report_id: str,
        snapshot_id: str,
        output_format: ExportFormat,
        *,
        artifact_institution_ids: tuple[str, ...],
    ) -> ExportJob:
        principal.__post_init__()
        artifact_scope = tuple(sorted(set(artifact_institution_ids)))
        if (
            _HEX.fullmatch(snapshot_id) is None
            or _REPORT_ID.fullmatch(report_id) is None
            or not isinstance(output_format, ExportFormat)
            or not artifact_scope
            or not set(artifact_scope) <= set(principal.institution_ids)
        ):
            raise SnapshotContractError(SafeCode.INVALID_CONTRACT)
        with self._capacity_guard():
            pending = sum(1 for _ in (self.root / "pending").glob("*.json"))
            running = sum(1 for _ in (self.root / "running").glob("*.json"))
            if pending + running >= self.maximum_pending_jobs:
                raise SnapshotContractError(SafeCode.LIMIT_EXCEEDED)
            now = datetime.now(timezone.utc)
            job = ExportJob(
                job_id=uuid.uuid4().hex,
                actor_ref=principal.actor_ref,
                role=principal.role.value,
                institution_ids=artifact_scope,
                report_id=report_id,
                snapshot_id=snapshot_id,
                format=output_format,
                state=ExportState.PENDING,
                requested_at_utc=now.isoformat(timespec="microseconds").replace("+00:00", "Z"),
                expires_at_utc=(now + timedelta(seconds=self.retention_seconds))
                .isoformat(timespec="microseconds")
                .replace("+00:00", "Z"),
            )
            self._create(self.root / "pending" / f"{job.job_id}.json", job)
        self.audit(job.job_id, principal.actor_ref, "requested")
        return job

    def get(self, job_id: str) -> ExportJob | None:
        if _JOB_ID.fullmatch(job_id) is None:
            return None
        for state in (
            ExportState.COMPLETE,
            ExportState.FAILED,
            ExportState.RUNNING,
            ExportState.PENDING,
        ):
            path = self.root / state.value / f"{job_id}.json"
            if path.is_file():
                try:
                    return self._read(path)
                except OSError, ValueError, TypeError, KeyError:
                    self._quarantine(path)
                    return None
        return None

    def claim(self) -> ExportJob | None:
        for pending in sorted((self.root / "pending").glob("*.json")):
            running = self.root / "running" / pending.name
            try:
                pending.replace(running)
            except FileNotFoundError:
                continue
            try:
                job = self._read(running)
            except OSError, ValueError, TypeError, KeyError:
                self._quarantine(running)
                continue
            claimed_at = (
                datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
            )
            claimed = ExportJob(
                **{
                    **asdict(job),
                    "format": job.format,
                    "state": ExportState.RUNNING,
                    "claimed_at_utc": claimed_at,
                }
            )
            self._replace(running, claimed)
            self.audit(job.job_id, "export-worker", "started")
            return claimed
        return None

    def finish(self, job: ExportJob, *, output_sha256: str, output_size: int) -> ExportJob:
        if (
            _HEX.fullmatch(output_sha256) is None
            or not 0 <= output_size <= self.maximum_output_bytes
        ):
            raise SnapshotContractError(SafeCode.LIMIT_EXCEEDED)
        completed = ExportJob(
            **{
                **asdict(job),
                "format": job.format,
                "state": ExportState.COMPLETE,
                "output_sha256": output_sha256,
                "output_size": output_size,
            }
        )
        self._transition(job.job_id, ExportState.RUNNING, ExportState.COMPLETE, completed)
        self.audit(job.job_id, "export-worker", "completed")
        return completed

    def fail(self, job: ExportJob, safe_code: SafeCode) -> ExportJob:
        self._discard_output(job)
        failed = ExportJob(
            **{
                **asdict(job),
                "format": job.format,
                "state": ExportState.FAILED,
                "safe_error_code": safe_code.value,
            }
        )
        self._transition(job.job_id, ExportState.RUNNING, ExportState.FAILED, failed)
        self.audit(job.job_id, "export-worker", "failed")
        return failed

    def maintain(self) -> tuple[int, int]:
        """Recover abandoned work and remove expired job payloads.

        Audit records are intentionally retained outside the job retention lifecycle.
        """
        now = datetime.now(timezone.utc)
        with self._capacity_guard():
            recovered = self._recover_abandoned(now)
            expired = self._remove_expired(now)
        return recovered, expired

    def output_path(self, job: ExportJob) -> Path:
        return self.root / "output" / f"{job.job_id}.{job.format.value}"

    def audit(self, job_id: str, actor_ref: str, event: str) -> None:
        stamp = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        event_id = uuid.uuid4().hex
        payload = {
            "job_id": job_id,
            "actor_ref": actor_ref,
            "event": event,
            "created_at_utc": stamp,
        }
        self._create_json(
            self.root / "audit" / f"{stamp.replace(':', '')}-{event_id}.json", payload
        )

    def _transition(
        self, job_id: str, source: ExportState, target: ExportState, job: ExportJob
    ) -> None:
        source_path = self.root / source.value / f"{job_id}.json"
        target_path = self.root / target.value / f"{job_id}.json"
        if target_path.exists():
            raise FileExistsError(target_path)
        self._replace(source_path, job)
        source_path.replace(target_path)

    def _recover_abandoned(self, now: datetime) -> int:
        recovered = 0
        cutoff = now - timedelta(seconds=self.running_timeout_seconds)
        for running_path in sorted((self.root / "running").glob("*.json")):
            try:
                job = self._read(running_path)
            except OSError, ValueError, TypeError, KeyError:
                self._quarantine(running_path)
                continue
            if job.claimed_at_utc is None:
                claimed_at = datetime.fromtimestamp(running_path.stat().st_mtime, timezone.utc)
            else:
                claimed_at = _utc(job.claimed_at_utc)
            if claimed_at > cutoff:
                continue
            self._discard_output(job)
            pending = ExportJob(
                **{
                    **asdict(job),
                    "format": job.format,
                    "state": ExportState.PENDING,
                    "claimed_at_utc": None,
                    "output_sha256": None,
                    "output_size": None,
                    "safe_error_code": None,
                }
            )
            self._transition(job.job_id, ExportState.RUNNING, ExportState.PENDING, pending)
            self.audit(job.job_id, "export-worker", "recovered")
            recovered += 1
        return recovered

    def _remove_expired(self, now: datetime) -> int:
        removed = 0
        for state in (ExportState.PENDING, ExportState.COMPLETE, ExportState.FAILED):
            for path in sorted((self.root / state.value).glob("*.json")):
                try:
                    job = self._read(path)
                except OSError, ValueError, TypeError, KeyError:
                    self._quarantine(path)
                    continue
                if _utc(job.expires_at_utc) > now:
                    continue
                self.audit(job.job_id, "export-worker", "expired")
                self._discard_output(job)
                path.unlink(missing_ok=True)
                removed += 1
        corrupt_cutoff = now - timedelta(seconds=self.retention_seconds)
        for path in sorted((self.root / "corrupt").glob("*.json")):
            if datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) > corrupt_cutoff:
                continue
            path.unlink(missing_ok=True)
            removed += 1
        return removed

    def _discard_output(self, job: ExportJob) -> None:
        self.output_path(job).unlink(missing_ok=True)
        self.output_path(job).with_suffix(f".{job.format.value}.tmp").unlink(missing_ok=True)

    def _read(self, path: Path) -> ExportJob:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("institution_ids"), list):
            raise ValueError("invalid export metadata")
        payload["institution_ids"] = tuple(payload["institution_ids"])
        payload["format"] = ExportFormat(payload["format"])
        payload["state"] = ExportState(payload["state"])
        job = ExportJob(**payload)
        self._validate_job(job)
        return job

    def _validate_job(self, job: ExportJob) -> None:
        requested = _utc(job.requested_at_utc)
        expires = _utc(job.expires_at_utc)
        claimed = _utc(job.claimed_at_utc) if job.claimed_at_utc is not None else None
        Principal(job.actor_ref, ApplicationRole(job.role), job.institution_ids)
        if (
            _JOB_ID.fullmatch(job.job_id) is None
            or _REPORT_ID.fullmatch(job.report_id) is None
            or _HEX.fullmatch(job.snapshot_id) is None
            or expires <= requested
            or claimed is not None
            and claimed < requested
            or job.output_size is not None
            and not 0 <= job.output_size <= self.maximum_output_bytes
            or job.output_sha256 is not None
            and _HEX.fullmatch(job.output_sha256) is None
            or job.safe_error_code is not None
            and job.safe_error_code not in {code.value for code in SafeCode}
        ):
            raise ValueError("invalid export metadata")
        if job.state is ExportState.PENDING and any(
            value is not None
            for value in (
                job.claimed_at_utc,
                job.output_sha256,
                job.output_size,
                job.safe_error_code,
            )
        ):
            raise ValueError("invalid pending export metadata")
        if job.state is ExportState.RUNNING and (
            claimed is None
            or any(
                value is not None
                for value in (job.output_sha256, job.output_size, job.safe_error_code)
            )
        ):
            raise ValueError("invalid running export metadata")
        if job.state is ExportState.COMPLETE and (
            claimed is None
            or job.output_sha256 is None
            or job.output_size is None
            or job.safe_error_code is not None
        ):
            raise ValueError("invalid complete export metadata")
        if job.state is ExportState.FAILED and (claimed is None or job.safe_error_code is None):
            raise ValueError("invalid failed export metadata")

    def _create(self, path: Path, job: ExportJob) -> None:
        self._create_json(path, asdict(job))

    def _create_json(self, path: Path, payload: object) -> None:
        data = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=lambda value: value.value,
        ).encode("utf-8")
        temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            self._write_all(descriptor, data)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        try:
            os.link(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def _replace(self, path: Path, job: ExportJob) -> None:
        temporary = self.root / "tmp" / f"{job.job_id}-{uuid.uuid4().hex}.json"
        self._create(temporary, job)
        os.replace(temporary, path)

    @staticmethod
    def _write_all(descriptor: int, data: bytes) -> None:
        offset = 0
        while offset < len(data):
            written = os.write(descriptor, data[offset:])
            if written <= 0:
                raise OSError("short metadata write")
            offset += written

    @contextmanager
    def _capacity_guard(self) -> Iterator[None]:
        with self._thread_lock:
            descriptor = os.open(self.root / "queue.lock", os.O_RDWR)
            module = importlib.import_module("msvcrt" if os.name == "nt" else "fcntl")
            try:
                os.lseek(descriptor, 0, os.SEEK_SET)
                if os.name == "nt":
                    module.locking(descriptor, module.LK_LOCK, 1)
                else:
                    module.flock(descriptor, module.LOCK_EX)
                yield
            finally:
                os.lseek(descriptor, 0, os.SEEK_SET)
                if os.name == "nt":
                    module.locking(descriptor, module.LK_UNLCK, 1)
                else:
                    module.flock(descriptor, module.LOCK_UN)
                os.close(descriptor)

    def _quarantine(self, path: Path) -> None:
        target = self.root / "corrupt" / f"{path.stem}-{uuid.uuid4().hex}.json"
        try:
            path.replace(target)
        except FileNotFoundError:
            return
        if _JOB_ID.fullmatch(path.stem) is not None:
            for output_format in ExportFormat:
                output = self.root / "output" / f"{path.stem}.{output_format.value}"
                output.unlink(missing_ok=True)
                output.with_suffix(f".{output_format.value}.tmp").unlink(missing_ok=True)
            self.audit(path.stem, "export-worker", "quarantined")


def _utc(value: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError("timestamp must be text")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return parsed.astimezone(timezone.utc)


__all__ = ["ExportFormat", "ExportJob", "ExportState", "FileExportQueue"]
