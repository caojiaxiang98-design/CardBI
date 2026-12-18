"""Native process supervision; every launched executable is synthetic Python."""

from collections.abc import Callable
import ctypes
from ctypes import wintypes
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import ModuleType
from typing import Any

import pytest

from cardbi.connector.smartbi.command import SmartBiCommand, SmartBiCommandIdentity


SYNTHETIC_CREDENTIAL = "explicit-secret"
SYNTHETIC_CREDENTIAL_2 = "parent-secret"


def _process() -> ModuleType:
    assert importlib.util.find_spec("cardbi.local_validation.process") is not None, (
        "the local process supervisor is missing"
    )
    return importlib.import_module("cardbi.local_validation.process")


native = pytest.mark.skipif(os.name != "nt", reason="requires actual Windows Job Objects")


@native
@pytest.mark.parametrize(
    "case", ["final-json", "final-stderr", "trailing-invalid", "trailing-oversize"]
)
def test_final_pipe_write_between_empty_read_and_native_exit_is_not_discarded(
    tmp_path: Path, environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # Force the real child to write AFTER the stale empty read, then prove Job0
    # before poll() can observe exit. No fake process, pipe, or accounting result.
    api = _process()
    ready, release = tmp_path / "final-ready", tmp_path / "final-release"
    prefix = b'{"ok":true}' if case.startswith("trailing") else b""
    suffix = (
        b"x" * 65
        if case == "trailing-oversize"
        else (b'{"ok":false}' if case == "trailing-invalid" else b'{"ok":true}')
    )
    captured_child: list[Any] = []
    original_read = api._read_available
    calls = 0
    released = False

    def read(kernel: Any, stream: Any, captured: bytearray, limit: int) -> tuple[bool, bool]:
        nonlocal calls, released
        calls += 1
        if calls == 1:
            _wait_for(ready, 8)
        result = original_read(kernel, stream, captured, limit)
        if calls == (4 if prefix else 2):
            assert result == (False, False)
            release.touch()
            child = captured_child[0]
            kernel.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
            kernel.OpenJobObjectW.restype = wintypes.HANDLE
            job = kernel.OpenJobObjectW(4, False, child.containment_name)
            assert job
            try:
                until = time.monotonic() + 8
                while True:
                    accounting = api._JobAccounting()
                    assert kernel.QueryInformationJobObject(
                        job, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None
                    )
                    if accounting.active_processes == 0 and not _alive(child.process_id):
                        break
                    assert time.monotonic() < until
                    threading.Event().wait(0.005)
            finally:
                kernel.CloseHandle(job)
            released = True
        return result

    monkeypatch.setattr(api, "_read_available", read)
    body = (
        "import sys,time;from pathlib import Path;"
        f"sys.stdout.buffer.write({prefix!r});sys.stdout.buffer.flush();"
        "Path(sys.argv[1]).touch();\n"
        "while not Path(sys.argv[2]).exists(): time.sleep(.005)\n"
        f"sys.{'stderr' if case == 'final-stderr' else 'stdout'}.buffer.write({suffix!r});"
        f"sys.{'stderr' if case == 'final-stderr' else 'stdout'}.buffer.flush()"
    )
    outcome = _run(
        body,
        environment,
        supervisor=api.LocalProcessSupervisor(max_output_bytes=64),
        timeout=20,
        record=captured_child.append,
        arguments=(str(ready), str(release)),
    )
    assert released and outcome.cleanup_confirmed and outcome.active_process_count == 0
    if case == "trailing-oversize":
        assert outcome.status.value == "output_limit_exceeded"
        assert len(outcome.stdout) == 64
    elif case == "final-stderr":
        assert outcome.status.value == "succeeded" and outcome.stderr == suffix
    else:
        assert outcome.status.value == "succeeded" and outcome.stdout == prefix + suffix
        if case == "trailing-invalid":
            with pytest.raises(ValueError):
                json.loads(outcome.stdout)


@pytest.fixture
def environment(tmp_path: Path) -> dict[str, str]:
    return {
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", "C:\\Windows"),
        "TEMP": str(tmp_path),
        "TMP": str(tmp_path),
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
    }


def _run(
    body: str,
    environment: dict[str, str],
    *,
    supervisor: Any = None,
    timeout: float = 3,
    record: Callable[[Any], None] = lambda child: None,
    cancel: Callable[[], bool] = lambda: False,
    lease: Callable[[], bool] = lambda: True,
    executable: Path | None = None,
    digest: str | None = None,
    arguments: tuple[str, ...] = (),
) -> Any:
    api = _process()
    executable = executable or Path(sys.executable)
    command = SmartBiCommand(
        (str(executable), "-I", "-c", body, *arguments),
        SmartBiCommandIdentity("synthetic", "synthetic", "2026-01-01", "2026-01-01"),
    )
    with executable.open("rb") as held:
        approved_digest = digest or hashlib.file_digest(held, "sha256").hexdigest()
    return (supervisor or api.LocalProcessSupervisor()).run(
        command,
        executable_sha256=approved_digest,
        environment=environment,
        timeout_seconds=timeout,
        record_contained=record,
        cancellation_requested=cancel,
        lease_valid=lease,
    )


def _wait_for(path: Path, seconds: float = 3) -> None:
    deadline = time.monotonic() + seconds
    while not path.exists():
        assert time.monotonic() < deadline, "synthetic child handshake timed out"
        threading.Event().wait(0.01)


def _alive(pid: int) -> bool:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x00100000, False, pid)
    if not handle:
        return False
    try:
        return bool(kernel.WaitForSingleObject(handle, 0) == 258)
    finally:
        kernel.CloseHandle(handle)


@native
def test_success_has_zero_active_proof_and_private_identity(environment: dict[str, str]) -> None:
    # Removing Job accounting or exposing child/output repr breaks this test.
    children: list[Any] = []
    result = _run("print('synthetic secret')", environment, record=children.append)
    assert result.status.value == "succeeded"
    assert result.exit_code == 0
    assert result.stdout == b"synthetic secret\r\n"
    assert result.stderr == b""
    assert result.cleanup_confirmed is True
    assert result.active_process_count == 0
    assert result.started_at_utc.tzinfo is not None
    assert result.finished_at_utc >= result.started_at_utc
    assert len(children) == 1
    child = children[0]
    assert result.contained_child is child
    assert child.process_id > 0 and child.creation_time > 0
    assert len(child.process_identity_sha256) == 64
    assert child.containment_name
    assert not _alive(child.process_id)
    assert "synthetic secret" not in repr(result)
    assert str(child.process_id) not in repr(child)
    assert child.containment_name not in repr(result)
    with pytest.raises((AttributeError, TypeError)):
        child.process_id = 1


@native
def test_child_body_cannot_run_before_durable_recorder_returns(
    tmp_path: Path, environment: dict[str, str]
) -> None:
    _process()  # Fail in the test thread when the implementation is missing.
    marker = tmp_path / "body"
    entered = threading.Event()
    release = threading.Event()
    results: list[Any] = []

    def record(child: Any) -> None:
        assert _alive(child.process_id)
        entered.set()
        assert release.wait(3)

    worker = threading.Thread(
        target=lambda: results.append(
            _run(
                f"from pathlib import Path; Path({str(marker)!r}).touch()",
                environment,
                record=record,
            )
        )
    )
    worker.start()
    try:
        assert entered.wait(3)
        assert not marker.exists()
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert marker.exists()
    assert results[0].status.value == "succeeded"


@native
def test_recorder_failure_kills_suspended_child_without_body_or_retry(
    tmp_path: Path, environment: dict[str, str]
) -> None:
    marker = tmp_path / "body"
    children: list[Any] = []

    def record(child: Any) -> None:
        children.append(child)
        raise RuntimeError("private database diagnostic")

    result = _run(
        f"from pathlib import Path; Path({str(marker)!r}).touch()", environment, record=record
    )
    assert result.status.value == "record_failed"
    assert result.cleanup_confirmed and result.active_process_count == 0
    assert not marker.exists() and len(children) == 1
    assert not _alive(children[0].process_id)
    assert "private database diagnostic" not in repr(result)


@native
@pytest.mark.parametrize("reason", ["timed_out", "cancelled", "lease_lost"])
def test_abort_after_recording_prevents_resume(
    reason: str, tmp_path: Path, environment: dict[str, str]
) -> None:
    marker = tmp_path / "body"
    recorded = False

    def record(child: Any) -> None:
        nonlocal recorded
        recorded = True
        if reason == "timed_out":
            threading.Event().wait(0.15)

    result = _run(
        f"from pathlib import Path; Path({str(marker)!r}).touch()",
        environment,
        timeout=0.1 if reason == "timed_out" else 3,
        record=record,
        cancel=lambda: recorded and reason == "cancelled",
        lease=lambda: not (recorded and reason == "lease_lost"),
    )
    assert result.status.value == reason
    assert result.cleanup_confirmed and result.active_process_count == 0
    assert not marker.exists()


@native
@pytest.mark.parametrize("reason", ["timed_out", "cancelled", "lease_lost"])
def test_abort_beats_exit_zero_and_late_complete_output(
    reason: str, tmp_path: Path, environment: dict[str, str]
) -> None:
    # Child acknowledges execution, then exits 0 while a callback crosses the deadline.
    ready = tmp_path / "ready"
    release = tmp_path / "release"
    completed = tmp_path / "complete"
    body = (
        "from pathlib import Path\nimport time\n"
        f"Path({str(ready)!r}).touch()\n"
        f"while not Path({str(release)!r}).exists(): time.sleep(0.005)\n"
        f"Path({str(completed)!r}).write_text('complete')\nprint('complete')\n"
    )
    triggered = False
    children: list[Any] = []

    def cancel() -> bool:
        nonlocal triggered
        if ready.exists() and not triggered:
            triggered = True
            release.touch()
            _wait_for(completed)
            deadline = time.monotonic() + 3
            while _alive(children[0].process_id):
                assert time.monotonic() < deadline
                threading.Event().wait(0.005)
            if reason == "timed_out":
                threading.Event().wait(1.1)
            return reason == "cancelled"
        return triggered and reason == "cancelled"

    result = _run(
        body,
        environment,
        timeout=1 if reason == "timed_out" else 3,
        cancel=cancel,
        lease=lambda: not (triggered and reason == "lease_lost"),
        record=children.append,
    )
    assert completed.exists()
    assert result.exit_code == 0
    assert result.status.value == reason
    assert result.cleanup_confirmed and result.active_process_count == 0


@native
@pytest.mark.parametrize("reason", ["timed_out", "cancelled", "lease_lost"])
def test_running_tree_is_terminated_on_abort(
    reason: str, tmp_path: Path, environment: dict[str, str]
) -> None:
    pid_file = tmp_path / "descendant"
    body = (
        "import subprocess,sys,time; from pathlib import Path; "
        "p=subprocess.Popen([sys.executable,'-I','-c','import time; time.sleep(30)']); "
        f"Path({str(pid_file)!r}).write_text(str(p.pid)); time.sleep(30)"
    )
    result = _run(
        body,
        environment,
        timeout=2 if reason == "timed_out" else 3,
        cancel=lambda: reason == "cancelled" and pid_file.exists(),
        lease=lambda: not (reason == "lease_lost" and pid_file.exists()),
    )
    assert result.status.value == reason
    assert result.active_process_count == 0 and result.cleanup_confirmed
    assert not _alive(int(pid_file.read_text()))
    assert not _alive(result.contained_child.process_id)


@native
def test_parent_exit_with_live_descendant_is_failure(
    tmp_path: Path, environment: dict[str, str]
) -> None:
    pid_file = tmp_path / "descendant"
    body = (
        "import subprocess,sys; from pathlib import Path; "
        "p=subprocess.Popen([sys.executable,'-I','-c','import time; time.sleep(30)']); "
        f"Path({str(pid_file)!r}).write_text(str(p.pid))"
    )
    result = _run(body, environment)
    assert result.exit_code == 0
    assert result.status.value == "descendant_alive"
    assert result.cleanup_confirmed and result.active_process_count == 0
    assert not _alive(int(pid_file.read_text()))


@native
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_stream_overflow_is_bounded_failure_even_at_exit_zero(
    stream: str, environment: dict[str, str]
) -> None:
    result = _run(
        f"import sys; sys.{stream}.buffer.write(b'x' * 200000); sys.{stream}.flush()",
        environment,
        supervisor=_process().LocalProcessSupervisor(max_output_bytes=1024),
    )
    assert result.status.value == "output_limit_exceeded"
    assert len(result.stdout) <= 1024 and len(result.stderr) <= 1024
    assert result.cleanup_confirmed and result.active_process_count == 0


@native
def test_explicit_environment_excludes_parent_and_unapproved_inputs(
    environment: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CARDBI_SYNTHETIC_SECRET", SYNTHETIC_CREDENTIAL_2)
    environment["PYTHONPATH"] = "injected"
    environment["CARDBI_SYNTHETIC_SECRET"] = SYNTHETIC_CREDENTIAL
    result = _run(
        "import os; print(os.getenv('CARDBI_SYNTHETIC_SECRET')); "
        "print(os.getenv('PYTHONPATH')); print(os.getenv('HOME'))",
        environment,
    )
    assert result.status.value == "succeeded"
    assert result.stdout.decode().splitlines() == ["None", "None", environment["HOME"]]


@native
def test_wrong_executable_hash_never_creates_child(environment: dict[str, str]) -> None:
    children: list[Any] = []
    result = _run(
        "raise AssertionError('must not run')", environment, digest="0" * 64, record=children.append
    )
    assert result.status.value == "untrusted_executable"
    assert result.contained_child is None and children == []


@native
def test_held_executable_cannot_be_replaced_during_recording(
    tmp_path: Path, environment: dict[str, str]
) -> None:
    import shutil

    executable = tmp_path / "held-python.exe"
    shutil.copyfile(sys.executable, executable)
    # Python needs its runtime beside it; this test never resumes the copied executable.
    attempts: list[bool] = []

    def record(child: Any) -> None:
        with pytest.raises(OSError):
            executable.rename(tmp_path / "replaced.exe")
        with pytest.raises(OSError):
            executable.open("wb")
        attempts.append(True)
        raise RuntimeError("stop while suspended")

    result = _run("pass", environment, executable=executable, record=record)
    assert result.status.value == "record_failed" and attempts == [True]
    assert result.cleanup_confirmed


@native
def test_signed_nonzero_exit_is_preserved(environment: dict[str, str]) -> None:
    result = _run("import ctypes; ctypes.windll.kernel32.ExitProcess(0xFFFFFFFF)", environment)
    assert result.status.value == "nonzero_exit" and result.exit_code == -1
    assert result.cleanup_confirmed and result.active_process_count == 0


@native
@pytest.mark.parametrize("reason", ["cancelled", "lease_lost"])
def test_preflight_abort_creates_no_child(reason: str, environment: dict[str, str]) -> None:
    children: list[Any] = []
    result = _run(
        "pass",
        environment,
        record=children.append,
        cancel=lambda: reason == "cancelled",
        lease=lambda: reason != "lease_lost",
    )
    assert result.status.value == reason
    assert result.contained_child is None and children == []


def test_unsupported_host_fails_closed_without_launch(
    environment: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    api = _process()
    monkeypatch.setattr(api, "_SUPPORTED_HOST", False)
    result = _run("raise AssertionError('must not run')", environment)
    assert result.status.value == "unsupported_host" and result.contained_child is None


@native
def test_unavailable_job_accounting_returns_unknown_not_synthetic_zero(
    environment: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only the OS accounting read is faulted; creation, Job, pipes, and kill remain native.
    api = _process()

    def unavailable(job: Any) -> None:
        return None

    monkeypatch.setattr(api._WindowsJob, "active_count", unavailable)
    result = _run("pass", environment)
    assert result.status.value == "cleanup_failed"
    assert result.cleanup_confirmed is False and result.active_process_count is None
    assert not _alive(result.contained_child.process_id)


@native
def test_repeated_runs_release_native_handles_and_stdin_is_eof(environment: dict[str, str]) -> None:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]

    def handles() -> int:
        count = wintypes.DWORD()
        assert kernel.GetProcessHandleCount(kernel.GetCurrentProcess(), ctypes.byref(count))
        return count.value

    _run("pass", environment)  # warm imports / runtime handles before measuring
    before = handles()
    for _ in range(6):
        result = _run("import sys; print(repr(sys.stdin.buffer.read()))", environment)
        assert result.status.value == "succeeded"
        assert result.stdout == b"b''\r\n"
        assert result.active_process_count == 0
    assert handles() <= before + 2


@native
@pytest.mark.parametrize("reason", ["timed_out", "cancelled", "lease_lost"])
def test_abort_during_final_cleanup_dominates_exit_zero(
    reason: str, environment: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    api = _process()
    original = api.LocalProcessSupervisor._cleanup
    finished = False

    def cleanup(supervisor: Any, child: Any, job: Any) -> Any:
        nonlocal finished
        result = original(supervisor, child, job)
        finished = True
        if reason == "timed_out":
            threading.Event().wait(1.1)
        return result

    monkeypatch.setattr(api.LocalProcessSupervisor, "_cleanup", cleanup)
    result = _run(
        "pass",
        environment,
        timeout=1 if reason == "timed_out" else 3,
        cancel=lambda: finished and reason == "cancelled",
        lease=lambda: not (finished and reason == "lease_lost"),
    )
    assert result.exit_code == 0 and result.cleanup_confirmed
    assert result.status.value == reason


@native
def test_job_close_failure_dominates_exit_zero(
    environment: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    api = _process()
    original = api._WindowsJob.close

    def close(job: Any) -> None:
        original(job)  # retain actual native resource cleanup
        raise OSError("synthetic close acknowledgement failure")

    monkeypatch.setattr(api._WindowsJob, "close", close)
    result = _run("pass", environment)
    assert result.exit_code == 0 and result.active_process_count == 0
    assert result.status.value == "cleanup_failed" and not result.cleanup_confirmed


@native
def test_job_disallows_descendant_breakaway(tmp_path: Path, environment: dict[str, str]) -> None:
    name_file = tmp_path / "synthetic-private-job"
    child_body = (
        "import ctypes,sys; from ctypes import wintypes; "
        "k=ctypes.WinDLL('kernel32',use_last_error=True); "
        "k.GetCurrentProcess.restype=wintypes.HANDLE; "
        "k.OpenJobObjectW.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.LPCWSTR]; "
        "k.OpenJobObjectW.restype=wintypes.HANDLE; "
        "k.IsProcessInJob.argtypes=[wintypes.HANDLE,wintypes.HANDLE,ctypes.POINTER(wintypes.BOOL)]; "
        "k.CloseHandle.argtypes=[wintypes.HANDLE]; "
        "job=k.OpenJobObjectW(4,False,sys.argv[1]); member=wintypes.BOOL(); "
        "ok=k.IsProcessInJob(k.GetCurrentProcess(),job,ctypes.byref(member)) if job else False; "
        "k.CloseHandle(job) if job else None; "
        "print('contained' if ok and member.value else 'escaped')"
    )
    body = (
        "import subprocess,sys\nfrom pathlib import Path\n"
        "try:\n"
        f"    subprocess.Popen([sys.executable,'-I','-c',{child_body!r}, "
        f"Path({str(name_file)!r}).read_text()], "
        "creationflags=subprocess.CREATE_BREAKAWAY_FROM_JOB).wait(timeout=2)\n"
        "except OSError:\n"
        "    print('denied')\n"
    )

    def record(child: Any) -> None:
        name_file.write_text(child.containment_name)

    result = _run(body, environment, record=record)
    assert result.status.value == "succeeded"
    assert result.stdout in (b"denied\r\n", b"contained\r\n")
    assert result.cleanup_confirmed and result.active_process_count == 0


@native
def test_argument_metacharacters_are_literal_without_a_shell(environment: dict[str, str]) -> None:
    result = _run(
        "import sys; print(sys.argv[1])", environment, arguments=('literal & echo NO | > "quoted"',)
    )
    assert result.status.value == "succeeded"
    assert result.stdout == b'literal & echo NO | > "quoted"\r\n'


@native
def test_owner_crash_closes_job_and_kills_native_child(
    tmp_path: Path, environment: dict[str, str]
) -> None:
    pid_file = tmp_path / "synthetic-child"
    child_body = (
        "import os,time; from pathlib import Path; "
        f"Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(10)"
    )
    source_root = Path(__file__).resolve().parents[3] / "src"
    driver = (
        "import sys,os,hashlib\nfrom pathlib import Path\n"
        f"sys.path.insert(0,{str(source_root)!r})\n"
        "from cardbi.local_validation.process import LocalProcessSupervisor\n"
        "from cardbi.connector.smartbi.command import SmartBiCommand,SmartBiCommandIdentity\n"
        "with open(sys.executable,'rb') as f: digest=hashlib.file_digest(f,'sha256').hexdigest()\n"
        f"command=SmartBiCommand((sys.executable,'-I','-c',{child_body!r}),"
        "SmartBiCommandIdentity('synthetic','synthetic','2026-01-01','2026-01-01'))\n"
        "def cancel():\n"
        f"    if Path({str(pid_file)!r}).exists(): os._exit(75)\n"
        "    return False\n"
        "LocalProcessSupervisor().run(command,executable_sha256=digest,environment=dict(os.environ),"
        "timeout_seconds=3,record_contained=lambda child:None,"
        "cancellation_requested=cancel,lease_valid=lambda:True)\n"
    )
    startup = subprocess.STARTUPINFO()
    startup.dwFlags = subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    with subprocess.Popen(
        [sys.executable, "-I", "-c", driver],
        env=environment,
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        startupinfo=startup,
    ) as owner:
        try:
            assert owner.wait(timeout=5) == 75
            assert pid_file.exists()
            child_pid = int(pid_file.read_text())
            deadline = time.monotonic() + 2
            while _alive(child_pid) and time.monotonic() < deadline:
                threading.Event().wait(0.01)
            assert not _alive(child_pid)
        finally:
            if owner.poll() is None:
                owner.kill()
                owner.wait(timeout=2)
            if pid_file.exists() and _alive(int(pid_file.read_text())):
                # Best-effort fallback restricted to this test's exact synthetic child.
                kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
                kernel.OpenProcess.restype = wintypes.HANDLE
                kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
                kernel.CloseHandle.argtypes = [wintypes.HANDLE]
                handle = kernel.OpenProcess(1, False, int(pid_file.read_text()))
                if handle:
                    kernel.TerminateProcess(handle, 1)
                    kernel.CloseHandle(handle)
