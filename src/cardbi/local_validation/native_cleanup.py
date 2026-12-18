"""Read-only native cleanup inspection; no Runner, launch, repair or ledger mutation."""

from collections.abc import Callable
import ctypes
from ctypes import wintypes
from datetime import UTC, datetime
import hashlib
import os
import re

from cardbi.connector.smartbi.runner import _JobExtendedLimitInformation
from cardbi.local_validation.contracts import LocalAttempt, LocalCleanupProof, LocalErrorCode
from cardbi.local_validation.local_source_artifacts import (
    LocalSourceArtifactStore,
    LocalSourceError,
    _binding,
    _digest,
)
from cardbi.local_validation.process import _JobAccounting, _kernel32


class ProtectedLocalNativeCleanupInspector:
    """Authenticate protected containment and inspect current/historical native zero once."""

    def __init__(
        self,
        artifact_store: LocalSourceArtifactStore,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = artifact_store
        self._clock: Callable[[], datetime] = (
            (lambda: datetime.now(UTC)) if clock is None else clock
        )

    def inspect_local_cleanup(self, attempt: LocalAttempt) -> LocalCleanupProof:
        """Read-only current owned Job accounting, or verified historical tree-zero."""
        try:
            with self._store._read_contained(attempt) as (contained, record_sha, check):
                child = contained["child"]
                if os.name != "nt":
                    raise LocalSourceError(LocalErrorCode.CLEANUP_UNKNOWN)
                pid, created, name = (
                    child["process_id"],
                    child["creation_time"],
                    child["containment_name"],
                )
                if (
                    type(pid) is not int
                    or pid <= 0
                    or type(created) is not int
                    or created <= 0
                    or type(name) is not str
                    or re.fullmatch(r"Local\\CardBI-[0-9a-f]{32}", name) is None
                    or hashlib.sha256(
                        f"{pid}\n{created}\n{name}\n{attempt.reuse_key.artifact_sha256}".encode(
                            "ascii"
                        )
                    ).hexdigest()
                    != child["process_identity_sha256"]
                ):
                    raise LocalSourceError(LocalErrorCode.CLEANUP_UNKNOWN)
                kernel = _kernel32()
                kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
                kernel.OpenProcess.restype = wintypes.HANDLE
                kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
                kernel.WaitForSingleObject.restype = wintypes.DWORD
                kernel.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
                kernel.OpenJobObjectW.restype = wintypes.HANDLE
                handle = kernel.OpenProcess(0x101000, False, pid)
                if handle:
                    try:
                        born, exited, kt, ut = (wintypes.FILETIME() for _ in range(4))
                        if (
                            not kernel.GetProcessTimes(
                                handle,
                                ctypes.byref(born),
                                ctypes.byref(exited),
                                ctypes.byref(kt),
                                ctypes.byref(ut),
                            )
                            or (born.dwHighDateTime << 32) | born.dwLowDateTime != created
                            or kernel.WaitForSingleObject(handle, 0) != 0
                        ):
                            raise LocalSourceError(LocalErrorCode.CLEANUP_UNKNOWN)
                    finally:
                        kernel.CloseHandle(handle)
                elif ctypes.get_last_error() != 87:
                    raise LocalSourceError(LocalErrorCode.CLEANUP_UNKNOWN)
                job = kernel.OpenJobObjectW(4, False, name)
                if job:
                    try:
                        accounting = _JobAccounting()
                        limits = _JobExtendedLimitInformation()
                        if (
                            not kernel.QueryInformationJobObject(
                                job, 9, ctypes.byref(limits), ctypes.sizeof(limits), None
                            )
                            or not limits.basic.limit_flags & 0x2000
                            or limits.basic.limit_flags & 0x1800
                            or not kernel.QueryInformationJobObject(
                                job, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None
                            )
                            or accounting.active_processes != 0
                        ):
                            raise LocalSourceError(LocalErrorCode.CLEANUP_UNKNOWN)
                    finally:
                        kernel.CloseHandle(job)
                else:
                    if ctypes.get_last_error() != 2:
                        raise LocalSourceError(LocalErrorCode.CLEANUP_UNKNOWN)
                    # Job destruction alone cannot prove that all descendants exited.
                    with self._store._read_private(attempt) as (record, _, _, historical_check):
                        outcome = record["outcome"]
                        if (
                            outcome.get("child") != child
                            or outcome.get("cleanup_confirmed") is not True
                            or type(outcome.get("active_process_count")) is not int
                            or outcome["active_process_count"] != 0
                            or not record.get("cleanup")
                            or record["cleanup"]["evidence_sha256"] != _digest(outcome)
                        ):
                            raise LocalSourceError(LocalErrorCode.CLEANUP_UNKNOWN)
                        historical_check()
                check()
                return LocalCleanupProof(
                    attempt.attempt_id,
                    self._clock(),
                    0,
                    True,
                    True,
                    _digest(
                        {
                            "record_sha256": record_sha,
                            "process_identity_sha256": child["process_identity_sha256"],
                            "native_current_zero": True,
                        }
                    ),
                )
        except Exception:
            return LocalCleanupProof(
                attempt.attempt_id,
                self._clock(),
                None,
                False,
                True,
                _digest({"binding": _binding(attempt), "inspection": "unknown"}),
            )
