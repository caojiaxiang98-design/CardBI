"""Private, one-shot Windows process supervision for the local console.

The source assembler owns authorization, budget reservation, held home/output,
and durable event storage. This module owns only executable/process lifetimes.
Callbacks must be bounded local operations; lease refresh belongs to the caller.
"""

from collections.abc import Callable, Mapping
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
import hashlib
import math
import os
from pathlib import Path
import subprocess
import time
from typing import Any, IO
from uuid import uuid4

from cardbi.connector.smartbi.command import SmartBiCommand
from cardbi.connector.smartbi.runner import (
    _JobExtendedLimitInformation,
    _open_executable_lease,
    _WINDOWS_CREATE_SUSPENDED,
)

_SUPPORTED_HOST = os.name == "nt"
_ENVIRONMENT_KEYS = frozenset(
    {
        "SYSTEMROOT",
        "WINDIR",
        "SYSTEMDRIVE",
        "TEMP",
        "TMP",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
    }
)
_POLL_SECONDS = 0.01


class ProcessStatus(StrEnum):
    """Internal local statuses, deliberately independent of managed runner policy."""

    SUCCEEDED = "succeeded"
    NONZERO_EXIT = "nonzero_exit"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    LEASE_LOST = "lease_lost"
    OUTPUT_LIMIT_EXCEEDED = "output_limit_exceeded"
    DESCENDANT_ALIVE = "descendant_alive"
    CLEANUP_FAILED = "cleanup_failed"
    RECORD_FAILED = "record_failed"
    LAUNCH_FAILED = "launch_failed"
    UNTRUSTED_EXECUTABLE = "untrusted_executable"
    UNSUPPORTED_HOST = "unsupported_host"


@dataclass(frozen=True, slots=True, repr=False)
class LocalContainedChild:
    """Protected evidence only: never serialize into public DTOs or plaintext logs."""

    process_id: int
    creation_time: int  # exact Windows FILETIME ticks, avoiding float identity loss
    containment_name: str
    process_identity_sha256: str


@dataclass(frozen=True, slots=True, repr=False)
class LocalProcessOutcome:
    status: ProcessStatus
    exit_code: int | None
    started_at_utc: datetime
    finished_at_utc: datetime
    stdout: bytes = field(repr=False)
    stderr: bytes = field(repr=False)
    cleanup_confirmed: bool
    active_process_count: int | None
    contained_child: LocalContainedChild | None = field(repr=False)


class _JobAccounting(ctypes.Structure):
    _fields_ = [
        ("user_time", ctypes.c_longlong),
        ("kernel_time", ctypes.c_longlong),
        ("period_user_time", ctypes.c_longlong),
        ("period_kernel_time", ctypes.c_longlong),
        ("page_fault_count", wintypes.DWORD),
        ("total_processes", wintypes.DWORD),
        ("active_processes", wintypes.DWORD),
        ("terminated_processes", wintypes.DWORD),
    ]


class _JobProcessIds(ctypes.Structure):
    _fields_ = [
        ("assigned", wintypes.DWORD),
        ("listed", wintypes.DWORD),
        ("ids", ctypes.c_size_t * 64),
    ]


def _kernel32() -> Any:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    signatures = {
        "CreateJobObjectW": ([wintypes.LPVOID, wintypes.LPCWSTR], wintypes.HANDLE),
        "SetInformationJobObject": (
            [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD],
            wintypes.BOOL,
        ),
        "QueryInformationJobObject": (
            [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID],
            wintypes.BOOL,
        ),
        "AssignProcessToJobObject": ([wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
        "TerminateJobObject": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
        "GetProcessTimes": (
            [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4,
            wintypes.BOOL,
        ),
        "PeekNamedPipe": (
            [
                wintypes.HANDLE,
                wintypes.LPVOID,
                wintypes.DWORD,
                wintypes.LPVOID,
                ctypes.POINTER(wintypes.DWORD),
                wintypes.LPVOID,
            ],
            wintypes.BOOL,
        ),
    }
    for name, (args, result) in signatures.items():
        function = getattr(kernel, name)
        function.argtypes = args
        function.restype = result
    return kernel


class _WindowsJob:
    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        self.kernel = _kernel32()
        self.name = "Local\\CardBI-" + uuid4().hex
        ctypes.set_last_error(0)
        self.handle = self.kernel.CreateJobObjectW(None, self.name)
        if not self.handle:
            raise OSError("LOCAL_CONTAINMENT_UNAVAILABLE")
        try:
            if ctypes.get_last_error() == 183:  # must own a fresh, non-inheritable Job
                raise OSError("LOCAL_CONTAINMENT_UNAVAILABLE")
            limits = _JobExtendedLimitInformation()
            limits.basic.limit_flags = 0x00002000  # KILL_ON_JOB_CLOSE, no breakaway flags
            if not self.kernel.SetInformationJobObject(
                self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)
            ) or not self.kernel.AssignProcessToJobObject(
                self.handle, int(getattr(process, "_handle"))
            ):
                raise OSError("LOCAL_CONTAINMENT_UNAVAILABLE")
        except BaseException:
            self.close()
            raise

    def identity(
        self, process: subprocess.Popen[bytes], executable_sha256: str
    ) -> LocalContainedChild:
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not self.kernel.GetProcessTimes(
            int(getattr(process, "_handle")),
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            raise OSError("LOCAL_PROCESS_IDENTITY_UNAVAILABLE")
        creation_time = (created.dwHighDateTime << 32) | created.dwLowDateTime
        evidence = f"{process.pid}\n{creation_time}\n{self.name}\n{executable_sha256}"
        return LocalContainedChild(
            process.pid,
            creation_time,
            self.name,
            hashlib.sha256(evidence.encode("ascii")).hexdigest(),
        )

    def resume(self, process: subprocess.Popen[bytes]) -> None:
        native = ctypes.WinDLL("ntdll", use_last_error=True)
        native.NtResumeProcess.argtypes = [wintypes.HANDLE]
        native.NtResumeProcess.restype = ctypes.c_long
        if native.NtResumeProcess(int(getattr(process, "_handle"))) != 0:
            raise OSError("LOCAL_PROCESS_RESUME_FAILED")

    def active_count(self) -> int | None:
        accounting = _JobAccounting()
        if not self.kernel.QueryInformationJobObject(
            self.handle, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None
        ):
            return None
        return int(accounting.active_processes)

    def has_descendants(self, direct_pid: int) -> bool | None:
        members = _JobProcessIds()
        if not self.kernel.QueryInformationJobObject(
            self.handle, 3, ctypes.byref(members), ctypes.sizeof(members), None
        ):
            # A full fixed buffer already proves additional processes; don't allocate
            # memory proportional to an uncontrolled process tree.
            return True if ctypes.get_last_error() == 234 else None
        if members.listed > 64:
            return None
        return any(pid != direct_pid for pid in members.ids[: members.listed])

    def terminate(self) -> None:
        if not self.kernel.TerminateJobObject(self.handle, 1):
            raise OSError("LOCAL_PROCESS_TERMINATION_FAILED")

    def close(self) -> None:
        handle, self.handle = self.handle, None
        if handle and not self.kernel.CloseHandle(handle):
            raise OSError("LOCAL_CONTAINMENT_CLOSE_FAILED")


def _abort_status(
    deadline: float, cancellation_requested: Callable[[], bool], lease_valid: Callable[[], bool]
) -> ProcessStatus | None:
    # Check again after callbacks: a slow check must never turn a late exit into success.
    if time.monotonic() >= deadline:
        return ProcessStatus.TIMED_OUT
    try:
        cancelled = cancellation_requested()
    except Exception:
        return ProcessStatus.CANCELLED
    try:
        valid = lease_valid()
    except Exception:
        valid = False
    if time.monotonic() >= deadline:
        return ProcessStatus.TIMED_OUT
    if cancelled:
        return ProcessStatus.CANCELLED
    if not valid:
        return ProcessStatus.LEASE_LOST
    return None


def _read_available(
    kernel: Any, stream: IO[bytes], captured: bytearray, limit: int
) -> tuple[bool, bool]:
    """One bounded nonblocking read: (overflow, has unread bytes)."""
    import msvcrt

    available = wintypes.DWORD()
    if not kernel.PeekNamedPipe(
        msvcrt.get_osfhandle(stream.fileno()), None, 0, None, ctypes.byref(available), None
    ):
        if ctypes.get_last_error() in (109, 232):  # all writers closed
            return False, False
        raise OSError("LOCAL_PIPE_READ_FAILED")
    if not available.value:
        return False, False
    chunk = os.read(stream.fileno(), min(8192, available.value, limit - len(captured) + 1))
    remaining = limit - len(captured)
    captured.extend(chunk[:remaining])
    return len(chunk) > remaining, True


class LocalProcessSupervisor:
    """Create at most one suspended process, with bounded diagnostics and cleanup."""

    def __init__(
        self, *, max_output_bytes: int = 65536, cleanup_timeout_seconds: float = 2
    ) -> None:
        if type(max_output_bytes) is not int or not 0 < max_output_bytes <= 1048576:
            raise ValueError("LOCAL_PROCESS_LIMIT_INVALID")
        if not math.isfinite(cleanup_timeout_seconds) or not 0 < cleanup_timeout_seconds <= 10:
            raise ValueError("LOCAL_PROCESS_LIMIT_INVALID")
        self._max_output_bytes = max_output_bytes
        self._cleanup_seconds = cleanup_timeout_seconds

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
    ) -> LocalProcessOutcome:
        started = datetime.now(UTC)
        deadline = time.monotonic() + timeout_seconds

        def unlaunched(status: ProcessStatus) -> LocalProcessOutcome:
            return LocalProcessOutcome(
                status, None, started, datetime.now(UTC), b"", b"", True, 0, None
            )

        if not _SUPPORTED_HOST:
            return unlaunched(ProcessStatus.UNSUPPORTED_HOST)
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            return unlaunched(ProcessStatus.LAUNCH_FAILED)
        abort = _abort_status(deadline, cancellation_requested, lease_valid)
        if abort is not None:
            return unlaunched(abort)
        try:
            executable = Path(command.argv[0])
            if not executable.is_absolute() or executable.suffix.lower() != ".exe":
                return unlaunched(ProcessStatus.UNTRUSTED_EXECUTABLE)
            # The caller supplies held-home inputs. No parent environment is inherited.
            child_environment = {
                key.upper(): value
                for key, value in environment.items()
                if key.upper() in _ENVIRONMENT_KEYS
            }
            if any("\0" in value for value in child_environment.values()):
                return unlaunched(ProcessStatus.LAUNCH_FAILED)
            with _open_executable_lease(executable) as held:
                digest = hashlib.sha256()
                while chunk := held.read(65536):
                    digest.update(chunk)
                if digest.hexdigest() != executable_sha256:
                    return unlaunched(ProcessStatus.UNTRUSTED_EXECUTABLE)
                named, opened = executable.stat(), os.fstat(held.fileno())
                if (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino):
                    return unlaunched(ProcessStatus.UNTRUSTED_EXECUTABLE)
                abort = _abort_status(deadline, cancellation_requested, lease_valid)
                if abort is not None:
                    return unlaunched(abort)
                return self._execute(
                    command,
                    executable_sha256,
                    child_environment,
                    started,
                    deadline,
                    record_contained,
                    cancellation_requested,
                    lease_valid,
                )
        except OSError, ValueError, IndexError:
            return unlaunched(ProcessStatus.LAUNCH_FAILED)

    def _execute(
        self,
        command: SmartBiCommand,
        executable_sha256: str,
        environment: dict[str, str],
        started: datetime,
        deadline: float,
        record_contained: Callable[[LocalContainedChild], None],
        cancellation_requested: Callable[[], bool],
        lease_valid: Callable[[], bool],
    ) -> LocalProcessOutcome:
        process: subprocess.Popen[bytes] | None = None
        job: _WindowsJob | None = None
        child: LocalContainedChild | None = None
        status = ProcessStatus.LAUNCH_FAILED
        stdout, stderr = bytearray(), bytearray()
        active: int | None = None
        cleaned = False
        try:
            # Hide a newly allocated console and otherwise inherit the worker's
            # existing console. CREATE_NO_WINDOW creates a separate hidden conhost
            # on this host which can outlive an otherwise completed child; strict
            # Job membership must not exempt that process from cleanup evidence.
            startup = subprocess.STARTUPINFO()
            startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startup.wShowWindow = subprocess.SW_HIDE
            process = subprocess.Popen(
                command.argv,
                executable=command.argv[0],
                shell=False,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                close_fds=True,
                creationflags=_WINDOWS_CREATE_SUSPENDED,
                startupinfo=startup,
            )
            job = _WindowsJob(process)
            child = job.identity(process, executable_sha256)
            try:
                record_contained(child)
            except Exception:
                status = ProcessStatus.RECORD_FAILED
            else:
                abort = _abort_status(deadline, cancellation_requested, lease_valid)
                if abort is not None:
                    status = abort
                else:
                    job.resume(process)
                    status = self._monitor(
                        process, job, stdout, stderr, deadline, cancellation_requested, lease_valid
                    )
        except Exception:
            status = ProcessStatus.LAUNCH_FAILED
        finally:
            if process is not None:
                active, cleaned = self._cleanup(process, job)
                if not cleaned:
                    status = ProcessStatus.CLEANUP_FAILED
                elif status in (ProcessStatus.SUCCEEDED, ProcessStatus.NONZERO_EXIT):
                    abort = _abort_status(deadline, cancellation_requested, lease_valid)
                    if abort is not None:
                        status = abort
        return LocalProcessOutcome(
            status,
            None
            if process is None or process.returncode is None
            else ctypes.c_int32(process.returncode).value,
            started,
            datetime.now(UTC),
            bytes(stdout),
            bytes(stderr),
            cleaned,
            active,
            child,
        )

    def _monitor(
        self,
        process: subprocess.Popen[bytes],
        job: _WindowsJob,
        stdout: bytearray,
        stderr: bytearray,
        deadline: float,
        cancellation_requested: Callable[[], bool],
        lease_valid: Callable[[], bool],
    ) -> ProcessStatus:
        assert process.stdout is not None and process.stderr is not None
        while True:
            abort = _abort_status(deadline, cancellation_requested, lease_valid)
            if abort is not None:
                return abort
            out_overflow, _ = _read_available(
                job.kernel, process.stdout, stdout, self._max_output_bytes
            )
            err_overflow, _ = _read_available(
                job.kernel, process.stderr, stderr, self._max_output_bytes
            )
            if out_overflow or err_overflow:
                return ProcessStatus.OUTPUT_LIMIT_EXCEEDED
            code = process.poll()
            abort = _abort_status(deadline, cancellation_requested, lease_valid)
            if abort is not None:
                return abort
            if code is not None:
                active = job.active_count()
                if active is None:
                    return ProcessStatus.CLEANUP_FAILED
                if active:
                    descendants = job.has_descendants(process.pid)
                    if descendants is None:
                        return ProcessStatus.CLEANUP_FAILED
                    if descendants:
                        return ProcessStatus.DESCENDANT_ALIVE
                    # Native accounting can lag the signaled process handle with
                    # an empty member list. Still require actual active=0 before
                    # success; the deadline/controls remain checked each iteration.
                else:
                    # Earlier empty peeks precede exit observation. Once the whole
                    # Job is zero no child can append again: collect the final
                    # pipe contents before accepting success or closing handles.
                    while True:
                        abort = _abort_status(deadline, cancellation_requested, lease_valid)
                        if abort is not None:
                            return abort
                        out_overflow, out_pending = _read_available(
                            job.kernel, process.stdout, stdout, self._max_output_bytes
                        )
                        err_overflow, err_pending = _read_available(
                            job.kernel, process.stderr, stderr, self._max_output_bytes
                        )
                        abort = _abort_status(deadline, cancellation_requested, lease_valid)
                        if abort is not None:
                            return abort
                        if out_overflow or err_overflow:
                            return ProcessStatus.OUTPUT_LIMIT_EXCEEDED
                        if not out_pending and not err_pending:
                            return (
                                ProcessStatus.SUCCEEDED if code == 0 else ProcessStatus.NONZERO_EXIT
                            )
            time.sleep(_POLL_SECONDS)

    def _cleanup(
        self, process: subprocess.Popen[bytes], job: _WindowsJob | None
    ) -> tuple[int | None, bool]:
        deadline = time.monotonic() + self._cleanup_seconds
        active: int | None = None
        clean = True
        try:
            if job is None:
                # Never resumed, but no Job accounting proof exists: conservatively unknown.
                process.kill()
            else:
                active = job.active_count()
                if active != 0:
                    job.terminate()
                while active != 0 and time.monotonic() < deadline:
                    time.sleep(_POLL_SECONDS)
                    active = job.active_count()
            process.wait(timeout=max(0.001, deadline - time.monotonic()))
        except Exception:
            clean = False
        finally:
            # active=0 is recorded while the Job handle is still open, never inferred
            # from successful close/kill or the direct child's exit code.
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        clean = False
            if job is not None:
                try:
                    job.close()
                except OSError:
                    clean = False
            if process.returncode is None:
                try:
                    process.wait(timeout=max(0.001, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    clean = False
            try:
                getattr(process, "_handle").Close()
            except OSError:
                clean = False
        return active, clean and active == 0 and process.returncode is not None
