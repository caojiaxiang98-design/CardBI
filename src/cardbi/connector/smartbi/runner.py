"""Shell-free, bounded execution of one approved SmartBI command."""

from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
import ctypes
from ctypes import wintypes
import hashlib
from io import BytesIO
import os
from pathlib import Path
import subprocess
import threading
import time
from typing import Any, BinaryIO, Final, Iterator, Protocol
from uuid import uuid4

from cardbi.connector.smartbi.command import SmartBiCommand
from cardbi.connector.smartbi.launch import LaunchIdentity, LaunchRecorder, LaunchUnresolvedError
from cardbi.connector.smartbi.credentials import (
    CredentialSetupError,
    DirectoryLease,
    PathSecurity,
    RaceHook,
    hold_cli_home,
)
from cardbi.connector.smartbi.profile import ExistingCliProfileBinding, ProfileBindingError

_ENV_ALLOWLIST: Final = ("COMSPEC", "PATHEXT", "SYSTEMDRIVE", "SYSTEMROOT", "TEMP", "TMP", "WINDIR")
_WINDOWS_NEW_PROCESS_GROUP: Final = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
_WINDOWS_CREATE_SUSPENDED: Final = getattr(subprocess, "CREATE_SUSPENDED", 0x00000004)
_READ_SIZE: Final = 8192


@contextmanager
def _open_executable_lease(path: Path) -> Iterator[BinaryIO]:
    """Hold the verified Windows file object against write/delete replacement through launch."""
    if os.name != "nt":
        with path.open("rb") as stream:
            yield stream
        return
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
    handle = create_file(str(path), 0x80000000, 0x00000001, None, 3, 0x00000080, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    import msvcrt

    descriptor = msvcrt.open_osfhandle(int(handle), os.O_RDONLY | os.O_BINARY)
    with os.fdopen(descriptor, "rb", closefd=True) as stream:
        yield stream


class ProcessStatus(StrEnum):
    SUCCEEDED = "succeeded"
    NONZERO_EXIT = "nonzero_exit"
    TIMED_OUT = "timed_out"
    NOT_FOUND = "not_found"
    LAUNCH_FAILED = "launch_failed"
    UNTRUSTED_HOME = "untrusted_home"
    CLEANUP_FAILED = "cleanup_failed"
    UNTRUSTED_EXECUTABLE = "untrusted_executable"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class ProcessOutcome:
    status: ProcessStatus
    stdout: bytes = field(repr=False)
    stderr: bytes = field(repr=False)
    exit_code: int | None
    started_at: datetime
    finished_at: datetime
    timed_out: bool
    output_file_observed: bool
    cleanup_failed: bool = False


class RunningProcess(Protocol):
    pid: int
    returncode: int | None
    stdout: BinaryIO | None
    stderr: BinaryIO | None

    def wait(self, timeout: float | None = None) -> int: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...


ProcessLauncher = Callable[..., RunningProcess]
Clock = Callable[[], datetime]
TreeTerminator = Callable[[int, bool, float], None]


class ProcessOwner(Protocol):
    def resume(self) -> bool: ...
    def close(self) -> bool: ...


ProcessOwnerFactory = Callable[[RunningProcess], ProcessOwner]
DrainCanceller = Callable[[threading.Thread, BinaryIO], bool]
StreamCloser = Callable[[BinaryIO], bool]
PipeHandleCloser = Callable[[BinaryIO], bool]


class _OwnedRawPipe:
    _OPEN: Final = 0
    _CLOSING: Final = 1
    _CLOSED: Final = 2

    def __init__(self, descriptor: int) -> None:
        self._descriptor = descriptor
        self._state = self._OPEN
        self._lock = threading.Lock()

    def fileno(self) -> int:
        with self._lock:
            if self._state != self._OPEN:
                raise ValueError("pipe is closed")
            return self._descriptor

    def read(self, size: int = -1) -> bytes:
        descriptor = self.fileno()
        return os.read(descriptor, _READ_SIZE if size < 0 else size)

    def close(self) -> None:
        with self._lock:
            if self._state == self._CLOSED:
                return
            descriptor = self._descriptor
            self._state = self._CLOSING
            close_started = False
            try:
                if os.name == "nt":
                    import msvcrt

                    handle = msvcrt.get_osfhandle(descriptor)
                    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                    kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
                    kernel32.CancelIoEx.restype = wintypes.BOOL
                    kernel32.CancelIoEx(handle, None)
                close_started = True
                os.close(descriptor)
            except BaseException:
                self._state = self._CLOSED if close_started else self._OPEN
                if close_started:
                    self._descriptor = -1
                raise
            self._descriptor = -1
            self._state = self._CLOSED

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._state == self._CLOSED


class _BoundedDrain:
    def __init__(self, stream: BinaryIO, limit: int) -> None:
        self._stream = stream
        self._limit = limit
        self._retained = bytearray()
        self._thread = threading.Thread(
            target=self._drain,
            daemon=True,
            name=f"cardbi-smartbi-drain-{id(self):x}",
        )
        self._started = False

    def start(self) -> None:
        self._thread.start()
        self._started = True

    def finish(
        self,
        timeout: float,
        canceller: DrainCanceller,
        closer: StreamCloser,
        fallback_closer: PipeHandleCloser,
    ) -> tuple[bytes, bool]:
        interruption: BaseException | None = None
        fallback_closed = False
        if self._started:
            try:
                self._thread.join(timeout)
            except BaseException as exc:
                interruption = exc
        failed = False
        if self._started and self._thread.is_alive():
            try:
                failed = not canceller(self._thread, self._stream)
            except BaseException:
                failed = True
            try:
                self._thread.join(timeout)
            except BaseException as exc:
                interruption = interruption or exc
                failed = True
        if self._started and self._thread.is_alive():
            try:
                fallback_closed = fallback_closer(self._stream)
                failed = not fallback_closed or failed
            except BaseException:
                failed = True
            try:
                self._thread.join(timeout)
            except BaseException as exc:
                interruption = interruption or exc
                failed = True
        if self._started and self._thread.is_alive():
            failed = True
        if not fallback_closed:
            try:
                failed = not closer(self._stream) or failed
            except BaseException:
                failed = True
        if interruption is not None:
            raise interruption
        return bytes(self._retained), failed

    def _drain(self) -> None:
        try:
            while True:
                chunk = self._stream.read(_READ_SIZE)
                if not chunk:
                    return
                remaining = self._limit - len(self._retained)
                if remaining > 0:
                    self._retained.extend(chunk[:remaining])
        except OSError, ValueError:
            return


class SmartBiProcessRunner:
    def __init__(
        self,
        cli_home: Path | None = None,
        temp_root: Path | None = None,
        *,
        launcher: ProcessLauncher | None = None,
        clock: Clock | None = None,
        max_diagnostic_bytes: int = 65_536,
        terminate_tree: TreeTerminator | None = None,
        path_security: PathSecurity | None = None,
        race_hook: RaceHook | None = None,
        grace_seconds: float = 2.0,
        force_seconds: float = 2.0,
        reap_seconds: float = 1.0,
        drain_seconds: float = 1.0,
        operation_seconds: float = 2.0,
        process_owner_factory: ProcessOwnerFactory | None = None,
        drain_canceller: DrainCanceller | None = None,
        stream_closer: StreamCloser | None = None,
        pipe_handle_closer: PipeHandleCloser | None = None,
        executable: Path | None = None,
        executable_sha256: str | None = None,
        cancellation_requested: Callable[[], bool] | None = None,
        force_termination_requested: Callable[[], bool] | None = None,
        profile_binding: ExistingCliProfileBinding | None = None,
    ) -> None:
        limits = (
            max_diagnostic_bytes,
            grace_seconds,
            force_seconds,
            reap_seconds,
            drain_seconds,
            operation_seconds,
        )
        if max_diagnostic_bytes < 0 or any(value <= 0 for value in limits[1:]):
            raise ValueError("runner limits must be positive")
        if profile_binding is None and (cli_home is None or temp_root is None):
            raise ValueError("runner home binding required")
        if profile_binding is not None and (cli_home is not None or temp_root is not None):
            raise ValueError("runner home bindings conflict")
        if profile_binding is not None and (executable is None or not executable.is_absolute()):
            raise ValueError("approved executable required for existing profile")
        self._cli_home = cli_home
        self._temp_root = temp_root
        self._profile_binding = profile_binding
        self._launcher = launcher or _popen
        self._clock = clock or _utc_now
        self._max_diagnostic_bytes = max_diagnostic_bytes
        self._terminate_tree = terminate_tree or _terminate_process_tree
        self._path_security = path_security
        self._race_hook = race_hook or (lambda stage: None)
        self._grace_seconds = grace_seconds
        self._force_seconds = force_seconds
        self._reap_seconds = reap_seconds
        self._drain_seconds = drain_seconds
        self._operation_seconds = operation_seconds
        self._process_owner_factory = process_owner_factory or _default_process_owner
        self._drain_canceller = drain_canceller or _cancel_drain
        self._stream_closer = stream_closer or _close_owned_pipe
        self._pipe_handle_closer = pipe_handle_closer or _close_owned_pipe
        if (executable is None) != (executable_sha256 is None):
            raise ValueError("executable and digest must be configured together")
        if executable_sha256 is not None and (
            len(executable_sha256) != 64
            or any(character not in "0123456789abcdef" for character in executable_sha256)
        ):
            raise ValueError("approved executable SHA-256 is invalid")
        self._executable = executable
        self._executable_sha256 = executable_sha256
        self._cancellation_requested = cancellation_requested
        self._force_termination_requested = force_termination_requested

    def run(
        self,
        command: SmartBiCommand,
        timeout: float,
        *,
        launch_guard: Callable[[], AbstractContextManager[LaunchRecorder | None]] = nullcontext,
    ) -> ProcessOutcome:
        if not isinstance(command, SmartBiCommand):
            raise TypeError("command must be SmartBiCommand")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        started_at = self._clock()
        output_path = _output_path(command.argv)
        try:
            with self._held_home() as (cli_home, lease):
                executable_identity = self._executable_identity(command)
                self._race_hook("before_launch")
                lease.assert_identity()
                with self._hold_approved_executable(
                    command, executable_identity
                ) as approved_executable:
                    approved, executable_descriptor = approved_executable
                    if not approved:
                        return self._failure(
                            ProcessStatus.UNTRUSTED_EXECUTABLE, started_at, output_path
                        )
                    self._race_hook("launcher_boundary")
                    return self._run_held(
                        command,
                        timeout,
                        started_at,
                        output_path,
                        lease,
                        cli_home,
                        launch_guard,
                        executable_descriptor,
                    )
        except CredentialSetupError, ProfileBindingError:
            return self._failure(ProcessStatus.UNTRUSTED_HOME, started_at, output_path)
        except FileNotFoundError:
            return self._failure(ProcessStatus.NOT_FOUND, started_at, output_path)
        except OSError:
            return self._failure(ProcessStatus.LAUNCH_FAILED, started_at, output_path)

    def _executable_identity(self, command: SmartBiCommand) -> tuple[int, int, int, int] | None:
        if self._executable is None:
            return None
        if Path(command.argv[0]) != self._executable:
            raise OSError("command executable is not approved")
        details = self._executable.stat()
        return (details.st_dev, details.st_ino, details.st_size, details.st_mtime_ns)

    @contextmanager
    def _held_home(self) -> Iterator[tuple[Path, DirectoryLease]]:
        if self._profile_binding is not None:
            with self._profile_binding.held_for_run() as cli_home:
                yield cli_home, self._profile_binding
            return
        assert self._cli_home is not None and self._temp_root is not None
        with hold_cli_home(self._cli_home, self._temp_root, self._path_security) as lease:
            yield self._cli_home, lease

    @contextmanager
    def _hold_approved_executable(
        self, command: SmartBiCommand, expected_identity: tuple[int, int, int, int] | None
    ) -> Iterator[tuple[bool, int | None]]:
        if self._executable is None or self._executable_sha256 is None:
            yield True, None
            return
        if Path(command.argv[0]) != self._executable:
            yield False, None
            return
        with ExitStack() as stack:
            try:
                stream = stack.enter_context(_open_executable_lease(self._executable))
                algorithm = hashlib.sha256()
                while chunk := stream.read(_READ_SIZE):
                    algorithm.update(chunk)
                digest = algorithm.hexdigest()
                details = os.fstat(stream.fileno())
                opened_identity = (
                    details.st_dev,
                    details.st_ino,
                    details.st_size,
                    details.st_mtime_ns,
                )
                named = self._executable.stat()
                named_identity = (named.st_dev, named.st_ino, named.st_size, named.st_mtime_ns)
                approved = (
                    expected_identity == opened_identity == named_identity
                    and digest == self._executable_sha256
                )
            except OSError:
                yield False, None
                return
            yield approved, stream.fileno() if approved and os.name != "nt" else None

    def _run_held(
        self,
        command: SmartBiCommand,
        timeout: float,
        started_at: datetime,
        output_path: Path,
        lease: DirectoryLease,
        cli_home: Path,
        launch_guard: Callable[[], AbstractContextManager[LaunchRecorder | None]],
        executable_descriptor: int | None,
    ) -> ProcessOutcome:
        lease.assert_identity()
        process: RunningProcess | None = None
        launch_committed = False
        recording_launch = False
        drains: list[_BoundedDrain] = []
        owner: ProcessOwner | None = None
        timed_out = False
        cancelled = False
        force_termination_required = False
        shutdown_attempted = False
        stdout = b""
        stderr = b""
        cleanup_failed = False
        setup_failed = False
        body_exception: BaseException | None = None
        try:
            # Prepare only: Windows creates suspended, then assigns the Job. A
            # database disconnect may release the locks, but cannot release this
            # child. The context must acknowledge COMMIT before resume is possible.
            with launch_guard() as record_launch:
                launch_options: dict[str, object] = {}
                if executable_descriptor is not None:
                    launch_options["pass_fds"] = (executable_descriptor,)
                process = self._launcher(
                    command.argv,
                    shell=False,
                    cwd=cli_home,
                    env=_sanitized_environment(cli_home),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    creationflags=(
                        _WINDOWS_NEW_PROCESS_GROUP | _WINDOWS_CREATE_SUSPENDED
                        if os.name == "nt"
                        else 0
                    ),
                    **launch_options,
                )
                self._register_drains(process, drains)
                owner = self._process_owner_factory(process)
                recording_launch = True
                if record_launch is not None:
                    record_launch(LaunchIdentity(uuid4().hex, process.pid))
            launch_committed = True
            try:
                if not owner.resume():
                    raise OSError("process resume unavailable")
            except OSError:
                setup_failed = True
            if not setup_failed:
                self._start_drains(drains)
                if self._cancellation_requested is None:
                    try:
                        process.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        cleanup_failed = not self._shutdown(process) or cleanup_failed
                        shutdown_attempted = True
                else:
                    deadline = time.monotonic() + timeout
                    while process.returncode is None:
                        if (
                            self._force_termination_requested is not None
                            and self._force_termination_requested()
                        ):
                            cancelled = True
                            force_termination_required = True
                            cleanup_failed = not self._force_shutdown(process) or cleanup_failed
                            shutdown_attempted = True
                            break
                        if self._cancellation_requested():
                            cancelled = True
                            cleanup_failed = not self._shutdown(process) or cleanup_failed
                            shutdown_attempted = True
                            break
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            timed_out = True
                            cleanup_failed = not self._shutdown(process) or cleanup_failed
                            shutdown_attempted = True
                            break
                        try:
                            process.wait(timeout=min(0.1, remaining))
                        except subprocess.TimeoutExpired:
                            continue
        except BaseException as exc:
            if process is None:
                raise
            if isinstance(exc, OSError) and not recording_launch:
                setup_failed = True
            else:
                body_exception = (
                    LaunchUnresolvedError()
                    if recording_launch and not launch_committed and isinstance(exc, Exception)
                    else exc
                )
        finally:
            cleanup_exception: BaseException | None = None
            if process is not None and process.returncode is None and not shutdown_attempted:
                try:
                    cleanup_failed = (
                        not (
                            self._shutdown(process)
                            if launch_committed
                            else self._force_shutdown(process)
                        )
                        or cleanup_failed
                    )
                except BaseException:
                    cleanup_failed = True
            if owner is not None:
                try:
                    cleanup_failed = owner.close() or cleanup_failed
                except BaseException:
                    cleanup_failed = True
            try:
                stdout, stderr, drain_failed = self._finish_drains(drains)
                cleanup_failed = cleanup_failed or drain_failed
            except BaseException as exc:
                cleanup_failed = True
                cleanup_exception = exc
            if process is not None and process.returncode is None:
                try:
                    cleanup_failed = not self._native_terminate_and_reap(process) or cleanup_failed
                except BaseException:
                    cleanup_failed = True
            try:
                if process is not None:
                    cleanup_failed = not _close_process_handle(process) or cleanup_failed
            except BaseException:
                cleanup_failed = True
            if force_termination_required and process is not None and process.returncode is None:
                raise RuntimeError("source process termination was not confirmed")
            if body_exception is None and cleanup_exception is not None:
                raise cleanup_exception
        if body_exception is not None:
            raise body_exception from None
        assert process is not None
        status = (
            ProcessStatus.LAUNCH_FAILED
            if setup_failed
            else ProcessStatus.CANCELLED
            if cancelled
            else ProcessStatus.CLEANUP_FAILED
            if cleanup_failed
            else ProcessStatus.TIMED_OUT
            if timed_out
            else ProcessStatus.SUCCEEDED
            if process.returncode == 0
            else ProcessStatus.NONZERO_EXIT
        )
        return ProcessOutcome(
            status,
            stdout,
            stderr,
            process.returncode,
            started_at,
            self._clock(),
            timed_out,
            output_path.is_file() and not cleanup_failed and not setup_failed,
            cleanup_failed,
        )

    def _register_drains(
        self,
        process: RunningProcess,
        drains: list[_BoundedDrain],
    ) -> None:
        for stream_name in ("stdout", "stderr"):
            stream = getattr(process, stream_name)
            if stream is not None:
                drains.append(_BoundedDrain(_transfer_pipe(stream), self._max_diagnostic_bytes))

    def _start_drains(self, drains: list[_BoundedDrain]) -> None:
        for drain in drains:
            drain.start()

    def _finish_drains(
        self,
        drains: list[_BoundedDrain],
    ) -> tuple[bytes, bytes, bool]:
        results: list[tuple[bytes, bool]] = []
        interruption: BaseException | None = None
        for drain in drains:
            try:
                results.append(
                    drain.finish(
                        self._drain_seconds,
                        self._drain_canceller,
                        self._stream_closer,
                        self._pipe_handle_closer,
                    )
                )
            except BaseException as exc:
                results.append((b"", True))
                interruption = interruption or exc
        if interruption is not None:
            raise interruption
        stdout = results[0][0] if results else b""
        stderr = results[1][0] if len(results) > 1 else b""
        return stdout, stderr, any(result[1] for result in results)

    def _shutdown(self, process: RunningProcess) -> bool:
        _call_bounded(
            self._terminate_tree,
            self._operation_seconds,
            process.pid,
            False,
            self._operation_seconds,
        )
        if _wait_bounded(process, self._grace_seconds):
            return True
        _call_bounded(
            self._terminate_tree,
            self._operation_seconds,
            process.pid,
            True,
            self._operation_seconds,
        )
        if _wait_bounded(process, self._force_seconds):
            return True
        return self._native_terminate_and_reap(process)

    def _force_shutdown(self, process: RunningProcess) -> bool:
        _call_bounded(
            self._terminate_tree,
            self._operation_seconds,
            process.pid,
            True,
            self._operation_seconds,
        )
        if _wait_bounded(process, self._force_seconds):
            return process.returncode is not None
        return self._native_terminate_and_reap(process)

    def _native_terminate_and_reap(self, process: RunningProcess) -> bool:
        terminated = _native_force_terminate(process)
        reaped = _wait_bounded(process, self._reap_seconds)
        return terminated and reaped and process.returncode is not None

    def _failure(
        self, status: ProcessStatus, started_at: datetime, output_path: Path
    ) -> ProcessOutcome:
        return ProcessOutcome(
            status, b"", b"", None, started_at, self._clock(), False, output_path.is_file(), False
        )


def _wait_bounded(process: RunningProcess, timeout: float) -> bool:
    try:
        process.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired, OSError:
        return False
    except BaseException:
        return False


def _close_process_handle(process: RunningProcess) -> bool:
    if process.returncode is None:
        return False
    try:
        close = getattr(process, "close", None)
        if callable(close):
            close()
            return True
        handle = getattr(process, "_handle", None)
        close_handle = getattr(handle, "Close", None)
        if callable(close_handle):
            close_handle()
        return True
    except BaseException:
        return False


def _cancel_drain(thread: threading.Thread, stream: BinaryIO) -> bool:
    if os.name == "nt":
        native_id = thread.native_id
        if native_id is None:
            return False
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenThread.restype = wintypes.HANDLE
        kernel32.CancelSynchronousIo.argtypes = [wintypes.HANDLE]
        kernel32.CancelSynchronousIo.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenThread(0x0001, False, native_id)
        if not handle:
            return False
        try:
            return bool(kernel32.CancelSynchronousIo(handle))
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.close(stream.fileno())
        return True
    except AttributeError, OSError, ValueError:
        return False


def _transfer_pipe(stream: BinaryIO) -> BinaryIO:
    try:
        descriptor = stream.fileno()
    except AttributeError, OSError, ValueError:
        return stream
    duplicate = os.dup(descriptor)
    try:
        stream.close()
    except BaseException:
        os.close(duplicate)
        raise
    return _OwnedRawPipe(duplicate)  # type: ignore[return-value]


def _close_owned_pipe(stream: BinaryIO) -> bool:
    try:
        stream.fileno()
    except AttributeError, OSError, ValueError:
        if isinstance(stream, BytesIO):
            stream.close()
            return True
        return False
    try:
        stream.close()
        return True
    except OSError, ValueError:
        return False


def _native_force_terminate(process: RunningProcess) -> bool:
    if process.returncode is not None:
        return True
    if os.name == "nt":
        handle = getattr(process, "_handle", None)
        if handle is None:
            return False
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateProcess.restype = wintypes.BOOL
        return bool(kernel32.TerminateProcess(handle, 1))
    try:
        process.kill()
        return True
    except OSError, ProcessLookupError:
        return False


def _call_bounded(function: TreeTerminator, timeout: float, *args: object) -> None:
    completed = threading.Event()

    def invoke() -> None:
        try:
            function(*args)  # type: ignore[arg-type]
        except BaseException:
            pass
        finally:
            completed.set()

    threading.Thread(target=invoke, daemon=True).start()
    completed.wait(timeout)


def _sanitized_environment(cli_home: Path) -> dict[str, str]:
    environment = {name: os.environ[name] for name in _ENV_ALLOWLIST if name in os.environ}
    environment["HOME"] = environment["USERPROFILE"] = str(cli_home)
    return environment


def _output_path(argv: tuple[str, ...]) -> Path:
    try:
        return Path(argv[argv.index("--output") + 1])
    except ValueError, IndexError:
        return Path("__cardbi_no_output__")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _popen(argv: tuple[str, ...], **kwargs: Any) -> RunningProcess:
    if os.name != "nt":
        from cardbi.connector.smartbi.posix_launch import prepare

        return prepare(argv, **kwargs)  # type: ignore[return-value]
    return subprocess.Popen(argv, **kwargs)  # type: ignore[return-value]


def _terminate_process_tree(pid: int, force: bool, timeout: float) -> None:
    if os.name == "nt":
        argv = ["taskkill", "/PID", str(pid), "/T"]
        if force:
            argv.append("/F")
        subprocess.run(
            argv,
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        return
    try:
        getattr(os, "killpg")(pid, 9 if force else 15)
    except ProcessLookupError:
        pass


class _NoopProcessOwner:
    def resume(self) -> bool:
        return True

    def close(self) -> bool:
        return False


class _JobBasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("per_process_time", ctypes.c_longlong),
        ("per_job_time", ctypes.c_longlong),
        ("limit_flags", wintypes.DWORD),
        ("minimum_working_set", ctypes.c_size_t),
        ("maximum_working_set", ctypes.c_size_t),
        ("active_process_limit", wintypes.DWORD),
        ("affinity", ctypes.c_size_t),
        ("priority_class", wintypes.DWORD),
        ("scheduling_class", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("read_operations", ctypes.c_ulonglong),
        ("write_operations", ctypes.c_ulonglong),
        ("other_operations", ctypes.c_ulonglong),
        ("read_bytes", ctypes.c_ulonglong),
        ("write_bytes", ctypes.c_ulonglong),
        ("other_bytes", ctypes.c_ulonglong),
    ]


class _JobExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("basic", _JobBasicLimitInformation),
        ("io", _IoCounters),
        ("process_memory_limit", ctypes.c_size_t),
        ("job_memory_limit", ctypes.c_size_t),
        ("peak_process_memory", ctypes.c_size_t),
        ("peak_job_memory", ctypes.c_size_t),
    ]


class _WindowsJobOwner:
    def __init__(self, process_handle: int) -> None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise OSError("process ownership unavailable")
        self._kernel32 = kernel32
        self._handle = handle
        self._process_handle = process_handle
        information = _JobExtendedLimitInformation()
        information.basic.limit_flags = 0x00002000
        if not kernel32.SetInformationJobObject(
            handle, 9, ctypes.byref(information), ctypes.sizeof(information)
        ):
            kernel32.CloseHandle(handle)
            raise OSError("process ownership unavailable")
        if not kernel32.AssignProcessToJobObject(handle, process_handle):
            kernel32.CloseHandle(handle)
            raise OSError("process ownership unavailable")

    def resume(self) -> bool:
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
        ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
        ntdll.NtResumeProcess.restype = ctypes.c_long
        return bool(ntdll.NtResumeProcess(self._process_handle) == 0)

    def close(self) -> bool:
        if self._handle is None:
            return False
        succeeded = bool(self._kernel32.CloseHandle(self._handle))
        self._handle = None
        return not succeeded


def _default_process_owner(process: RunningProcess) -> ProcessOwner:
    if os.name != "nt":
        if isinstance(process, subprocess.Popen):
            from cardbi.connector.smartbi.posix_launch import PosixProcessOwner

            return PosixProcessOwner(process)
        return _NoopProcessOwner()
    handle = getattr(process, "_handle", None)
    if handle is None:
        return _NoopProcessOwner()
    return _WindowsJobOwner(int(handle))
