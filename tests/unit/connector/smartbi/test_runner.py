from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
import os
import hashlib
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

import cardbi.connector.smartbi.runner as runner_module
from cardbi.connector.smartbi.command import SmartBiCommand, SmartBiCommandIdentity
from cardbi.connector.smartbi.runner import ProcessStatus, SmartBiProcessRunner
from cardbi.connector.smartbi.capability import SmartBiProfileMode
from cardbi.connector.smartbi.profile import ExistingCliProfileBinding


class TrackedPipe(BytesIO):
    pass


class ContinuousPipe:
    def __init__(self) -> None:
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        if self.closed:
            return b""
        return b"x" * (8192 if size < 0 else size)

    def close(self) -> None:
        self.closed = True


class BlockingClosePipe:
    def __init__(self, content: bytes) -> None:
        self._content = content

    def read(self, size: int = -1) -> bytes:
        content, self._content = self._content, b""
        return content

    def close(self) -> None:
        threading.Event().wait(60)


class CancellablePipe:
    def __init__(self) -> None:
        self.released = threading.Event()
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        self.released.wait(60)
        return b""

    def close(self) -> None:
        self.closed = True


class FakeProcess:
    def __init__(
        self,
        stdout: Any = None,
        stderr: Any = None,
        returncode: int | None = 0,
        waits: list[BaseException | int] | None = None,
    ) -> None:
        self.stdout = stdout if stdout is not None else TrackedPipe(b"stdout-sensitive")
        self.stderr = stderr if stderr is not None else TrackedPipe(b"stderr-sensitive")
        self.returncode = returncode
        self.waits = list(waits or [])
        self.wait_timeouts: list[float | None] = []
        self.pid = 9876
        self.closed = False

    def wait(self, timeout: float | None = None) -> int:
        self.wait_timeouts.append(timeout)
        if self.waits:
            result = self.waits.pop(0)
            if isinstance(result, BaseException):
                raise result
            self.returncode = result
        if self.returncode is None:
            raise subprocess.TimeoutExpired("redacted", timeout)
        return self.returncode

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class FakeLease:
    def __init__(self) -> None:
        self.trusted = True
        self.active = False
        self.validations = 0

    def assert_identity(self) -> None:
        self.validations += 1
        if not self.trusted:
            raise OSError("untrusted")


class FakePathSecurity:
    def __init__(self) -> None:
        self.lease = FakeLease()

    @contextmanager
    def hold_directory(self, path: Path, root: Path) -> Iterator[FakeLease]:
        self.lease.active = True
        try:
            yield self.lease
        finally:
            self.lease.active = False


def _command(output_path: Path) -> SmartBiCommand:
    return SmartBiCommand(
        argv=("smart" + "biaic.exe", "businessView", "query", "--output", str(output_path)),
        safe_identity=SmartBiCommandIdentity(
            "card_order2.v1", "safe-alias", "2026-08-01", "2026-08-01"
        ),
    )


def _clock() -> Any:
    values = iter(
        [datetime(2026, 9, 23, 1, 0, tzinfo=UTC), datetime(2026, 9, 23, 1, 0, 2, tzinfo=UTC)]
    )
    return lambda: next(values)


def _runner(tmp_path: Path, process: FakeProcess, **kwargs: Any) -> SmartBiProcessRunner:
    cli_home = tmp_path / "home"
    cli_home.mkdir(exist_ok=True)
    kwargs.setdefault("path_security", FakePathSecurity())
    kwargs.setdefault("grace_seconds", 0.01)
    kwargs.setdefault("force_seconds", 0.01)
    kwargs.setdefault("reap_seconds", 0.01)
    kwargs.setdefault("drain_seconds", 0.01)
    kwargs.setdefault("operation_seconds", 0.01)
    launcher = kwargs.pop("launcher", lambda *args, **launch_kwargs: process)
    return SmartBiProcessRunner(cli_home, tmp_path, launcher=launcher, clock=_clock(), **kwargs)


def _approved_fixture(tmp_path: Path) -> tuple[Path, str, SmartBiCommand]:
    executable = tmp_path / "smartbiaic.exe"
    executable.write_bytes(b"approved synthetic executable")
    digest = hashlib.sha256(b"approved synthetic executable").hexdigest()
    command = _command(tmp_path / "out.csv")
    return (
        executable,
        digest,
        SmartBiCommand((str(executable), *command.argv[1:]), command.safe_identity),
    )


def test_runner_accepts_held_existing_profile_without_legacy_home(tmp_path: Path) -> None:
    root = tmp_path / "dedicated"
    (root / ".smartbiaic").mkdir(parents=True)
    (root / ".smartbiaic" / "config.json").write_bytes(b"synthetic opaque profile evidence")
    binding = ExistingCliProfileBinding(
        root,
        "account-01",
        SmartBiProfileMode.MANAGED_SERVICE,
        "cli-existing-encrypted-profile-v1",
        acl_verifier=lambda _: True,
    )
    executable, digest, command = _approved_fixture(tmp_path)
    launched = []

    def launch(argv: tuple[str, ...], **kwargs: Any) -> FakeProcess:
        binding.assert_identity()
        launched.append(kwargs)
        return FakeProcess()

    outcome = SmartBiProcessRunner(
        profile_binding=binding,
        executable=executable,
        executable_sha256=digest,
        launcher=launch,
        clock=_clock(),
    ).run(command, timeout=1)
    assert outcome.status is ProcessStatus.SUCCEEDED
    assert launched[0]["cwd"] == root
    assert launched[0]["env"]["HOME"] == str(root)
    assert launched[0]["env"]["USERPROFILE"] == str(root)
    assert launched[0]["shell"] is False


def test_existing_profile_runner_preserves_launcher_failure_status(tmp_path: Path) -> None:
    root = tmp_path / "dedicated"
    (root / ".smartbiaic").mkdir(parents=True)
    (root / ".smartbiaic" / "config.json").write_bytes(b"synthetic opaque profile evidence")
    binding = ExistingCliProfileBinding(
        root,
        "account-01",
        SmartBiProfileMode.MANAGED_SERVICE,
        "cli-existing-encrypted-profile-v1",
        acl_verifier=lambda _: True,
    )
    executable, digest, command = _approved_fixture(tmp_path)

    def fail_launch(*_args: object, **_kwargs: object) -> FakeProcess:
        raise OSError("synthetic launch failure")

    outcome = SmartBiProcessRunner(
        profile_binding=binding,
        executable=executable,
        executable_sha256=digest,
        launcher=fail_launch,
        clock=_clock(),
    ).run(command, timeout=1)
    assert outcome.status is ProcessStatus.LAUNCH_FAILED


def test_existing_profile_runner_requires_approved_executable(tmp_path: Path) -> None:
    root = tmp_path / "dedicated"
    (root / ".smartbiaic").mkdir(parents=True)
    (root / ".smartbiaic" / "config.json").write_bytes(b"synthetic opaque profile evidence")
    binding = ExistingCliProfileBinding(
        root,
        "account-01",
        SmartBiProfileMode.MANAGED_SERVICE,
        "cli-existing-encrypted-profile-v1",
        acl_verifier=lambda _: True,
    )
    with pytest.raises(ValueError, match="executable"):
        SmartBiProcessRunner(profile_binding=binding)


def test_durable_launch_commits_contained_child_before_resume_and_wait(tmp_path):
    held = []
    recorded = []
    process = FakeProcess()

    @contextmanager
    def guard():
        held.append(True)
        try:
            yield lambda identity: recorded.append(identity)
        finally:
            held.pop()

    class Owner:
        def resume(self):
            assert not held, "source must not execute before launch commit"
            assert len(recorded) == 1 and recorded[0].process_id == process.pid
            return True

        def close(self):
            return False

    original_wait = process.wait

    def wait(timeout=None):
        assert not held, "launch lock must not cover source execution"
        return original_wait(timeout)

    process.wait = wait
    outcome = _runner(tmp_path, process, process_owner_factory=lambda _: Owner()).run(
        _command(tmp_path / "out.csv"), 1, launch_guard=guard
    )
    assert outcome.status is ProcessStatus.SUCCEEDED


def test_unknown_launch_guard_commit_closes_process_and_pipes(tmp_path):
    process = FakeProcess()

    @contextmanager
    def guard():
        yield
        raise RuntimeError("synthetic commit uncertainty")

    with pytest.raises(RuntimeError, match="smartbi.launch_unresolved"):
        _runner(tmp_path, process).run(_command(tmp_path / "out.csv"), 1, launch_guard=guard)
    assert process.closed
    assert process.stdout.closed and process.stderr.closed


def test_failed_launch_commit_never_resumes_and_forces_abort(tmp_path):
    process = FakeProcess(returncode=None)
    resumed = []
    forced = []

    class Owner:
        def resume(self):
            resumed.append(True)
            return True

        def close(self):
            return False

    @contextmanager
    def guard():
        yield lambda _identity: None
        raise OSError("secret-dsn-must-not-escape")

    def terminate(_pid, force, _timeout):
        forced.append(force)
        process.returncode = 9

    with pytest.raises(RuntimeError, match="smartbi.launch_unresolved") as error:
        _runner(
            tmp_path, process, process_owner_factory=lambda _: Owner(), terminate_tree=terminate
        ).run(_command(tmp_path / "out.csv"), 1, launch_guard=guard)
    assert "secret-dsn" not in str(error.value)
    assert resumed == [] and forced == [True]
    assert process.closed and process.stdout.closed and process.stderr.closed


def test_runner_uses_shell_free_argv_sanitized_environment_and_held_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    process = FakeProcess()
    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    security = FakePathSecurity()
    monkeypatch.setenv("CARDBI_SMARTBI_PASSWORD", "inherited-sensitive")

    def launch(argv: tuple[str, ...], **kwargs: Any) -> FakeProcess:
        assert security.lease.active
        calls.append((argv, kwargs))
        return process

    cli_home = tmp_path / "home"
    cli_home.mkdir()
    outcome = SmartBiProcessRunner(
        cli_home, tmp_path, launcher=launch, clock=_clock(), path_security=security
    ).run(_command(tmp_path / "out.csv"), timeout=5)

    argv, kwargs = calls[0]
    assert isinstance(argv, tuple)
    assert kwargs["shell"] is False
    assert kwargs["cwd"] == cli_home
    assert kwargs["stdout"] == subprocess.PIPE and kwargs["stderr"] == subprocess.PIPE
    assert kwargs["env"]["HOME"] == str(cli_home)
    assert kwargs["env"]["USERPROFILE"] == str(cli_home)
    assert "CARDBI_SMARTBI_PASSWORD" not in kwargs["env"]
    assert security.lease.validations >= 2
    assert outcome.status is ProcessStatus.SUCCEEDED


def test_runner_reverifies_approved_cli_at_launch_boundary_and_never_runs_replacement(
    tmp_path: Path,
) -> None:
    executable = tmp_path / "smartbiaic.exe"
    executable.write_bytes(b"approved")
    approved = hashlib.sha256(b"approved").hexdigest()
    launched = False

    def replace(stage: str) -> None:
        if stage == "before_launch":
            executable.write_bytes(b"replacement")

    def launch(*_args: object, **_kwargs: object) -> FakeProcess:
        nonlocal launched
        launched = True
        return FakeProcess()

    runner = _runner(
        tmp_path,
        FakeProcess(),
        launcher=launch,
        race_hook=replace,
        executable=executable,
        executable_sha256=approved,
    )
    command = _command(tmp_path / "out.csv")
    approved_command = SmartBiCommand((str(executable), *command.argv[1:]), command.safe_identity)
    outcome = runner.run(approved_command, timeout=1)

    assert outcome.status is ProcessStatus.UNTRUSTED_EXECUTABLE
    assert not launched


@pytest.mark.skipif(os.name != "nt", reason="Windows executable sharing contract")
def test_verified_windows_cli_is_held_against_replacement_at_actual_launcher_boundary(
    tmp_path: Path,
) -> None:
    executable = tmp_path / "smartbiaic.exe"
    executable.write_bytes(b"approved")
    replacement_denied = False
    launched_bytes = b""

    def race(stage: str) -> None:
        nonlocal replacement_denied
        if stage != "launcher_boundary":
            return
        replacement = tmp_path / "replacement.exe"
        replacement.write_bytes(b"replacement")
        try:
            replacement.replace(executable)
        except PermissionError:
            replacement_denied = True

    def launch(*_args: object, **_kwargs: object) -> FakeProcess:
        nonlocal launched_bytes
        launched_bytes = executable.read_bytes()
        return FakeProcess()

    runner = _runner(
        tmp_path,
        FakeProcess(),
        launcher=launch,
        race_hook=race,
        executable=executable,
        executable_sha256=hashlib.sha256(b"approved").hexdigest(),
    )
    command = _command(tmp_path / "out.csv")
    approved_command = SmartBiCommand((str(executable), *command.argv[1:]), command.safe_identity)

    outcome = runner.run(approved_command, timeout=1)

    assert outcome.status is ProcessStatus.SUCCEEDED
    assert replacement_denied
    assert launched_bytes == b"approved"


def test_runner_incrementally_discards_high_volume_output(tmp_path: Path) -> None:
    process = FakeProcess(
        stdout=TrackedPipe(b"a" * 2_000_000), stderr=TrackedPipe(b"b" * 2_000_000), returncode=4
    )
    outcome = _runner(tmp_path, process, max_diagnostic_bytes=1024).run(
        _command(tmp_path / "out.csv"), timeout=5
    )
    assert outcome.status is ProcessStatus.NONZERO_EXIT
    assert outcome.stdout == b"a" * 1024 and outcome.stderr == b"b" * 1024
    assert process.stdout.closed and process.stderr.closed
    assert process.closed


def test_runner_bounds_continuous_output_and_hung_termination(tmp_path: Path) -> None:
    process = FakeProcess(
        stdout=ContinuousPipe(),
        stderr=ContinuousPipe(),
        returncode=None,
        waits=[subprocess.TimeoutExpired("x", 0.01)] * 4,
    )
    calls: list[tuple[bool, float]] = []

    def hung_terminate(pid: int, force: bool, timeout: float) -> None:
        calls.append((force, timeout))
        threading.Event().wait(60)

    started = time.monotonic()
    outcome = _runner(
        tmp_path,
        process,
        max_diagnostic_bytes=64,
        terminate_tree=hung_terminate,
        drain_canceller=lambda thread, stream: setattr(stream, "closed", True) is None,
        stream_closer=lambda stream: True,
        drain_seconds=0.2,
    ).run(_command(tmp_path / "out.csv"), timeout=0.01)
    assert time.monotonic() - started < 1
    assert outcome.status is ProcessStatus.CLEANUP_FAILED
    assert outcome.cleanup_failed is True
    assert len(outcome.stdout) <= 64 and len(outcome.stderr) <= 64
    assert calls == [(False, 0.01), (True, 0.01)]
    assert process.stdout.closed and process.stderr.closed
    assert not process.closed
    assert all(value is not None for value in process.wait_timeouts)


def test_runner_reports_blocked_pipe_close_without_blocking(tmp_path: Path) -> None:
    process = FakeProcess(stdout=BlockingClosePipe(b"done"), stderr=TrackedPipe(b"done"))
    started = time.monotonic()
    outcome = _runner(tmp_path, process, drain_seconds=0.02).run(
        _command(tmp_path / "out.csv"), timeout=1
    )
    assert time.monotonic() - started < 1
    assert outcome.cleanup_failed is True
    assert outcome.status is ProcessStatus.CLEANUP_FAILED
    assert outcome.output_file_observed is False


def test_runner_cancels_drain_before_closing_stream(tmp_path: Path) -> None:
    pipe = CancellablePipe()
    process = FakeProcess(stdout=pipe)
    threads: list[threading.Thread] = []

    def cancel(thread: threading.Thread, stream: Any) -> bool:
        threads.append(thread)
        stream.released.set()
        return True

    outcome = _runner(
        tmp_path,
        process,
        drain_canceller=cancel,
        stream_closer=lambda stream: stream.close() is None,
    ).run(_command(tmp_path / "out.csv"), timeout=1)
    assert outcome.status is ProcessStatus.SUCCEEDED
    assert pipe.closed
    assert threads and not threads[0].is_alive()


def test_runner_guards_every_cleanup_and_reports_failure(tmp_path: Path) -> None:
    output = tmp_path / "out.csv"
    output.write_bytes(b"not-for-publication")
    process = FakeProcess()
    process.close = lambda: (_ for _ in ()).throw(OSError("close failed"))  # type: ignore[method-assign]

    class Owner:
        def resume(self) -> bool:
            return True

        def close(self) -> bool:
            raise RuntimeError("owner close failed")

    outcome = _runner(tmp_path, process, process_owner_factory=lambda unused: Owner()).run(
        _command(output), timeout=1
    )
    assert process.stdout.closed and process.stderr.closed
    assert outcome.status is ProcessStatus.CLEANUP_FAILED
    assert outcome.cleanup_failed is True
    assert outcome.output_file_observed is False


def test_runner_preserves_interruption_while_all_cleanup_is_attempted(tmp_path: Path) -> None:
    interruption = KeyboardInterrupt()
    process = FakeProcess(returncode=None, waits=[interruption, 9])
    process.close = lambda: (_ for _ in ()).throw(SystemExit())  # type: ignore[method-assign]
    events: list[str] = []

    class Owner:
        def resume(self) -> bool:
            return True

        def close(self) -> bool:
            events.append("owner-close")
            raise GeneratorExit()

    with pytest.raises(KeyboardInterrupt) as raised:
        _runner(tmp_path, process, process_owner_factory=lambda unused: Owner()).run(
            _command(tmp_path / "out.csv"), timeout=1
        )
    assert raised.value is interruption
    assert events == ["owner-close"]
    assert process.stdout.closed and process.stderr.closed


def test_runner_gives_bounded_grace_before_force(tmp_path: Path) -> None:
    process = FakeProcess(
        returncode=None,
        waits=[subprocess.TimeoutExpired("x", 1), subprocess.TimeoutExpired("x", 0.01), 9],
    )
    calls: list[bool] = []
    outcome = _runner(
        tmp_path, process, terminate_tree=lambda pid, force, timeout: calls.append(force)
    ).run(_command(tmp_path / "out.csv"), timeout=1)
    assert outcome.status is ProcessStatus.TIMED_OUT
    assert calls == [False, True]
    assert process.wait_timeouts[:3] == [1, 0.01, 0.01]


def test_lease_loss_skips_graceful_shutdown_and_confirms_forced_tree_exit(
    tmp_path: Path,
) -> None:
    process = FakeProcess(returncode=None)
    force_requested = threading.Event()
    termination_calls: list[bool] = []

    def terminate(_pid: int, force: bool, _timeout: float) -> None:
        termination_calls.append(force)
        assert force
        process.returncode = 9

    runner = _runner(
        tmp_path,
        process,
        terminate_tree=terminate,
        cancellation_requested=lambda: force_requested.is_set(),
        force_termination_requested=lambda: force_requested.is_set(),
    )
    force_requested.set()

    outcome = runner.run(_command(tmp_path / "out.csv"), timeout=1)

    assert outcome.status is ProcessStatus.CANCELLED
    assert termination_calls == [True]
    assert process.returncode == 9
    assert process.closed


@pytest.mark.parametrize("interruption", [KeyboardInterrupt(), SystemExit(), GeneratorExit()])
def test_runner_preserves_base_exception_and_cleans_child(
    tmp_path: Path, interruption: BaseException
) -> None:
    process = FakeProcess(
        returncode=None, waits=[interruption, subprocess.TimeoutExpired("x", 0.01), 9]
    )
    calls: list[bool] = []
    with pytest.raises(type(interruption)) as raised:
        _runner(
            tmp_path, process, terminate_tree=lambda pid, force, timeout: calls.append(force)
        ).run(_command(tmp_path / "out.csv"), timeout=1)
    assert raised.value is interruption
    assert calls == [False, True]
    assert process.stdout.closed and process.stderr.closed


def test_runner_cleans_child_when_drain_setup_is_interrupted(tmp_path: Path) -> None:
    class InterruptingProcess(FakeProcess):
        @property
        def stdout(self) -> Any:
            raise KeyboardInterrupt()

        @stdout.setter
        def stdout(self, value: Any) -> None:
            pass

    process = InterruptingProcess(returncode=None, waits=[9])
    calls: list[bool] = []
    with pytest.raises(KeyboardInterrupt):
        _runner(
            tmp_path,
            process,
            terminate_tree=lambda pid, force, timeout: calls.append(force),
        ).run(_command(tmp_path / "out.csv"), timeout=1)
    assert calls == [True]


def test_runner_closes_pipe_registered_before_second_pipe_access_is_interrupted(
    tmp_path: Path,
) -> None:
    stdout = TrackedPipe(b"")

    class InterruptingProcess(FakeProcess):
        @property
        def stderr(self) -> Any:
            raise KeyboardInterrupt()

        @stderr.setter
        def stderr(self, value: Any) -> None:
            pass

    process = InterruptingProcess(stdout=stdout, returncode=None, waits=[9])
    with pytest.raises(KeyboardInterrupt):
        _runner(tmp_path, process).run(_command(tmp_path / "out.csv"), timeout=1)
    assert stdout.closed
    assert process.returncode == 9


@pytest.mark.parametrize("failing_start", [1, 2])
def test_runner_cleans_every_registered_drain_when_thread_start_is_interrupted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failing_start: int
) -> None:
    process = FakeProcess(returncode=None, waits=[9])
    original_start = threading.Thread.start
    starts = 0

    def start(thread: threading.Thread) -> None:
        nonlocal starts
        starts += 1
        if starts == failing_start:
            raise KeyboardInterrupt()
        original_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    with pytest.raises(KeyboardInterrupt):
        _runner(tmp_path, process).run(_command(tmp_path / "out.csv"), timeout=1)
    assert process.closed
    assert process.stdout.closed and process.stderr.closed


def test_runner_assigns_owner_before_resuming_suspended_process(tmp_path: Path) -> None:
    process = FakeProcess()
    events: list[str] = []
    flags: list[int] = []

    class Owner:
        def resume(self) -> bool:
            events.append("resume")
            return True

        def close(self) -> bool:
            return False

    def launch(*args: Any, **kwargs: Any) -> FakeProcess:
        events.append("launch")
        flags.append(kwargs["creationflags"])
        return process

    def own(unused: Any) -> Owner:
        events.append("assign")
        return Owner()

    outcome = _runner(tmp_path, process, launcher=launch, process_owner_factory=own).run(
        _command(tmp_path / "out.csv"), timeout=1
    )
    assert flags[0] & 0x4
    assert events[:3] == ["launch", "assign", "resume"]
    assert outcome.status is ProcessStatus.SUCCEEDED


@pytest.mark.parametrize("failure", ["assign", "resume"])
def test_runner_fails_closed_when_process_ownership_setup_fails(
    tmp_path: Path, failure: str
) -> None:
    process = FakeProcess(returncode=None, waits=[9])

    class Owner:
        def resume(self) -> bool:
            if failure == "resume":
                raise OSError("resume failed")
            return True

        def close(self) -> bool:
            return False

    def own(unused: Any) -> Owner:
        if failure == "assign":
            raise OSError("assign failed")
        return Owner()

    outcome = _runner(tmp_path, process, process_owner_factory=own).run(
        _command(tmp_path / "out.csv"), timeout=1
    )
    assert outcome.status is ProcessStatus.LAUNCH_FAILED
    assert process.closed


@pytest.mark.skipif(os.name != "nt", reason="Windows suspended-process regression")
@pytest.mark.parametrize("failure", ["assign", "resume"])
def test_real_owner_setup_failure_reaps_child_and_preserves_popen_lifecycle(
    tmp_path: Path, failure: str
) -> None:
    cli_home = tmp_path / "home"
    cli_home.mkdir()
    processes: list[subprocess.Popen[bytes]] = []

    def launch(argv: tuple[str, ...], **kwargs: Any) -> subprocess.Popen[bytes]:
        process = subprocess.Popen(argv, **kwargs)
        processes.append(process)
        return process

    class ResumeFailureOwner:
        def __init__(self, process: Any) -> None:
            self._owner = runner_module._default_process_owner(process)

        def resume(self) -> bool:
            return False

        def close(self) -> bool:
            return self._owner.close()

    def own(unused: Any) -> ResumeFailureOwner:
        if failure == "assign":
            raise OSError("assign failed")
        return ResumeFailureOwner(unused)

    command = SmartBiCommand(
        argv=(sys.executable, "-c", "import time; time.sleep(30)"),
        safe_identity=SmartBiCommandIdentity("test", "test", "2026-01-01", "2026-01-01"),
    )
    outcome = SmartBiProcessRunner(
        cli_home,
        tmp_path,
        launcher=launch,
        process_owner_factory=own,
        grace_seconds=0.05,
        force_seconds=0.05,
        reap_seconds=0.2,
        drain_seconds=0.1,
        operation_seconds=0.05,
        path_security=FakePathSecurity(),
    ).run(command, timeout=1)

    process = processes[0]
    assert outcome.status is ProcessStatus.LAUNCH_FAILED
    assert outcome.cleanup_failed is False
    assert outcome.exit_code is not None
    assert not _windows_pid_exists(process.pid)
    assert process.stdout is not None and process.stdout.closed
    assert process.stderr is not None and process.stderr.closed
    assert process.poll() == outcome.exit_code
    process.__del__()


def test_failed_drain_cancellation_closes_native_pipe_and_reaps_reader_thread(
    tmp_path: Path,
) -> None:
    pipe = CancellablePipe()
    process = FakeProcess(stdout=pipe)
    native_closes: list[object] = []

    def native_close(stream: Any) -> bool:
        native_closes.append(stream)
        stream.closed = True
        stream.released.set()
        return True

    outcome = _runner(
        tmp_path,
        process,
        drain_seconds=0.05,
        drain_canceller=lambda thread, stream: False,
        pipe_handle_closer=native_close,
        stream_closer=lambda stream: True,
    ).run(_command(tmp_path / "out.csv"), timeout=1)

    assert outcome.status is ProcessStatus.CLEANUP_FAILED
    assert outcome.cleanup_failed is True
    assert native_closes == [pipe]
    assert pipe.closed
    assert not [
        thread
        for thread in threading.enumerate()
        if thread.name.startswith("cardbi-smartbi-drain-")
    ]


def test_join_interruption_preserves_identity_after_all_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    interruption = KeyboardInterrupt()
    stdout = CancellablePipe()
    stderr = CancellablePipe()
    process = FakeProcess(stdout=stdout, stderr=stderr)
    original_join = threading.Thread.join
    interrupted = False
    cancellations: list[Any] = []

    def join(thread: threading.Thread, timeout: float | None = None) -> None:
        nonlocal interrupted
        if thread.name.startswith("cardbi-smartbi-drain-") and not interrupted:
            interrupted = True
            raise interruption
        original_join(thread, timeout)

    def cancel(thread: threading.Thread, stream: Any) -> bool:
        cancellations.append(stream)
        stream.released.set()
        return True

    monkeypatch.setattr(threading.Thread, "join", join)
    with pytest.raises(KeyboardInterrupt) as raised:
        _runner(
            tmp_path,
            process,
            drain_canceller=cancel,
            stream_closer=lambda stream: stream.close() is None,
        ).run(_command(tmp_path / "out.csv"), timeout=1)

    assert raised.value is interruption
    assert cancellations == [stdout, stderr]
    assert stdout.closed and stderr.closed
    assert process.closed
    assert not [
        thread
        for thread in threading.enumerate()
        if thread.name.startswith("cardbi-smartbi-drain-")
    ]


@pytest.mark.skipif(os.name != "nt", reason="Windows raw-pipe close transaction regression")
@pytest.mark.parametrize("interruption", [KeyboardInterrupt(), SystemExit()])
@pytest.mark.parametrize(
    "stage",
    [
        "get_osfhandle",
        "load_kernel32",
        "cancel_io",
        "close_before",
        "close_after",
    ],
)
def test_owned_raw_pipe_close_interruption_keeps_live_fd_recoverable_and_reuse_safe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stage: str,
    interruption: BaseException,
) -> None:
    import msvcrt

    read_fd, write_fd = os.pipe()
    owned_pipe = runner_module._OwnedRawPipe(read_fd)
    real_close = os.close
    real_get_osfhandle = msvcrt.get_osfhandle
    real_windll = runner_module.ctypes.WinDLL
    successful_owned_closes = 0
    armed = True
    sentinel_fd: int | None = None
    sentinel_path = tmp_path / f"{stage}-{type(interruption).__name__}.bin"

    class InterruptingCancelIo:
        argtypes: object = None
        restype: object = None

        def __call__(self, handle: int, overlapped: object) -> int:
            nonlocal armed
            if stage == "cancel_io" and armed:
                armed = False
                raise interruption
            return 1

    class FakeKernel32:
        CancelIoEx = InterruptingCancelIo()

    def get_osfhandle(descriptor: int) -> int:
        nonlocal armed
        if stage == "get_osfhandle" and armed:
            armed = False
            raise interruption
        return real_get_osfhandle(descriptor)

    def load_library(name: str, *, use_last_error: bool) -> object:
        nonlocal armed
        if stage == "load_kernel32" and armed:
            armed = False
            raise interruption
        if stage == "cancel_io":
            return FakeKernel32()
        return real_windll(name, use_last_error=use_last_error)

    def close(descriptor: int) -> None:
        nonlocal armed, sentinel_fd, successful_owned_closes
        if descriptor == read_fd and stage == "close_before" and armed:
            armed = False
            raise interruption
        real_close(descriptor)
        if descriptor == read_fd:
            successful_owned_closes += 1
            if stage == "close_after" and armed:
                armed = False
                sentinel_fd = os.open(sentinel_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
                assert sentinel_fd == read_fd
                raise interruption

    monkeypatch.setattr(msvcrt, "get_osfhandle", get_osfhandle)
    monkeypatch.setattr(runner_module.ctypes, "WinDLL", load_library)
    monkeypatch.setattr(os, "close", close)

    try:
        with pytest.raises(type(interruption)) as raised:
            owned_pipe.close()
        assert raised.value is interruption

        if stage in {"close_before", "close_after"}:
            assert owned_pipe.closed
            if stage == "close_before":
                os.fstat(read_fd)
                owned_pipe.close()
                assert successful_owned_closes == 0
        else:
            assert not owned_pipe.closed
            assert owned_pipe.fileno() == read_fd
            os.fstat(read_fd)
            monkeypatch.setattr(msvcrt, "get_osfhandle", real_get_osfhandle)
            monkeypatch.setattr(runner_module.ctypes, "WinDLL", real_windll)
            owned_pipe.close()

        if stage != "close_before" and sentinel_fd is None:
            sentinel_fd = os.open(sentinel_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
            assert sentinel_fd == read_fd
        if sentinel_fd is not None:
            owned_pipe.close()
            os.write(sentinel_fd, b"reused-descriptor-is-safe")
            assert successful_owned_closes == 1
    finally:
        monkeypatch.setattr(os, "close", real_close)
        if sentinel_fd is not None:
            real_close(sentinel_fd)
        elif stage == "close_before":
            real_close(read_fd)
        elif not owned_pipe.closed:
            real_close(read_fd)
        real_close(write_fd)

    if stage != "close_before":
        assert sentinel_path.read_bytes() == b"reused-descriptor-is-safe"


@pytest.mark.skipif(os.name != "nt", reason="Windows anonymous-pipe reuse regression")
def test_owned_raw_pipe_close_after_os_close_is_terminal_for_waiting_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import msvcrt

    interruption = KeyboardInterrupt()
    read_fd, write_fd = os.pipe()
    owned_pipe = runner_module._OwnedRawPipe(read_fd)
    original_identity = (msvcrt.get_osfhandle(read_fd), os.fstat(read_fd))
    real_get_osfhandle = msvcrt.get_osfhandle
    real_close = os.close
    close_entered = threading.Event()
    allow_close = threading.Event()
    replacement: tuple[int, int] | None = None
    first_result: list[BaseException] = []
    second_result: list[BaseException] = []

    def get_osfhandle(descriptor: int) -> int:
        if descriptor == read_fd:
            return original_identity[0]
        return real_get_osfhandle(descriptor)

    def close_and_reuse(descriptor: int) -> None:
        nonlocal replacement
        if descriptor == read_fd and replacement is None:
            close_entered.set()
            assert allow_close.wait(1)
            real_close(descriptor)
            replacement = os.pipe()
            assert replacement[0] == read_fd
            assert os.fstat(replacement[0]) == original_identity[1]
            raise interruption
        real_close(descriptor)

    def close(pipe: runner_module._OwnedRawPipe, errors: list[BaseException]) -> None:
        try:
            pipe.close()
        except BaseException as error:
            errors.append(error)

    monkeypatch.setattr(msvcrt, "get_osfhandle", get_osfhandle)
    monkeypatch.setattr(os, "close", close_and_reuse)
    first = threading.Thread(target=close, args=(owned_pipe, first_result))
    second = threading.Thread(target=close, args=(owned_pipe, second_result))
    first.start()
    assert close_entered.wait(1)
    second.start()
    allow_close.set()
    first.join(1)
    second.join(1)

    try:
        assert not first.is_alive()
        assert not second.is_alive()
        assert len(first_result) == 1
        assert first_result[0] is interruption
        assert second_result == []
        assert owned_pipe.closed
        assert replacement is not None
        os.write(replacement[1], b"replacement-pipe-is-live")
        assert os.read(replacement[0], 24) == b"replacement-pipe-is-live"
        owned_pipe.close()
        os.write(replacement[1], b"idempotent-close-is-safe")
        assert os.read(replacement[0], 24) == b"idempotent-close-is-safe"
    finally:
        monkeypatch.setattr(os, "close", real_close)
        if replacement is not None:
            with suppress(OSError):
                real_close(replacement[0])
            with suppress(OSError):
                real_close(replacement[1])
        elif not owned_pipe.closed:
            real_close(read_fd)
        real_close(write_fd)


@pytest.mark.skipif(os.name != "nt", reason="Windows raw-pipe ownership regression")
def test_real_blocked_pipe_fallback_cannot_close_reused_descriptor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    process = subprocess.Popen(
        (sys.executable, "-c", "import time; time.sleep(30)"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdout is not None
    original_wrapper = process.stdout
    owned_pipe = runner_module._transfer_pipe(original_wrapper)
    drain = runner_module._BoundedDrain(owned_pipe, 64)
    drain.start()
    assert original_wrapper.closed
    active_handles = _windows_handle_count()

    real_close = os.close
    sentinel_path = tmp_path / "sentinel.bin"
    sentinel_fd: int | None = None
    owned_fd = owned_pipe.fileno()

    def close_and_reuse(descriptor: int) -> None:
        nonlocal sentinel_fd
        real_close(descriptor)
        if descriptor == owned_fd and sentinel_fd is None:
            sentinel_fd = os.open(sentinel_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
            assert sentinel_fd == owned_fd

    monkeypatch.setattr(os, "close", close_and_reuse)
    started = time.monotonic()
    try:
        output, failed = drain.finish(
            0.05,
            lambda thread, pipe: False,
            runner_module._close_owned_pipe,
            runner_module._close_owned_pipe,
        )
        assert output == b""
        assert failed is True
        assert time.monotonic() - started < 1
        assert sentinel_fd is not None
        os.write(sentinel_fd, b"still-open")
        assert _windows_handle_count() <= active_handles
        assert not [
            thread
            for thread in threading.enumerate()
            if thread.name.startswith("cardbi-smartbi-drain-")
        ]
    finally:
        monkeypatch.setattr(os, "close", real_close)
        if sentinel_fd is not None:
            real_close(sentinel_fd)
        process.kill()
        process.wait(timeout=2)
        if process.stderr is not None:
            process.stderr.close()
        process._handle.Close()  # type: ignore[attr-defined]

    assert sentinel_path.read_bytes() == b"still-open"


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object regression")
def test_real_child_descendant_inheriting_pipes_returns_within_cleanup_budget(
    tmp_path: Path,
) -> None:
    cli_home = tmp_path / "home"
    cli_home.mkdir()
    pid_file = tmp_path / "descendant.pid"
    script = (
        "import pathlib,subprocess,sys;"
        "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'],"
        "stdout=sys.stdout,stderr=sys.stderr);"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid))"
    )
    command = SmartBiCommand(
        argv=(sys.executable, "-c", script),
        safe_identity=SmartBiCommandIdentity("test", "test", "2026-01-01", "2026-01-01"),
    )
    runner = SmartBiProcessRunner(
        cli_home,
        tmp_path,
        max_diagnostic_bytes=64,
        grace_seconds=0.1,
        force_seconds=0.1,
        reap_seconds=0.1,
        drain_seconds=0.1,
        operation_seconds=0.1,
        path_security=FakePathSecurity(),
    )
    result: list[object] = []
    worker = threading.Thread(
        target=lambda: result.append(runner.run(command, timeout=2)), daemon=True
    )
    started = time.monotonic()
    worker.start()
    worker.join(3)
    assert not worker.is_alive()
    assert time.monotonic() - started < 3
    assert result and result[0].cleanup_failed is False  # type: ignore[union-attr]
    descendant_pid = int(pid_file.read_text())
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and _windows_pid_exists(descendant_pid):
        time.sleep(0.02)
    assert not _windows_pid_exists(descendant_pid)


def _windows_pid_exists(pid: int) -> bool:
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(0x00100000, False, pid)
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) == 258
    finally:
        kernel32.CloseHandle(handle)


def _windows_handle_count() -> int:
    import ctypes

    count = ctypes.c_ulong()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.GetProcessHandleCount.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel32.GetProcessHandleCount.restype = ctypes.c_int
    assert kernel32.GetProcessHandleCount(kernel32.GetCurrentProcess(), ctypes.byref(count))
    return count.value


def test_runner_launch_race_is_rejected_while_identity_handle_is_held(tmp_path: Path) -> None:
    security = FakePathSecurity()
    launched: list[object] = []
    cli_home = tmp_path / "home"
    cli_home.mkdir()

    def race(stage: str) -> None:
        if stage == "before_launch":
            security.lease.trusted = False

    outcome = SmartBiProcessRunner(
        cli_home,
        tmp_path,
        launcher=lambda *args, **kwargs: launched.append(args) or FakeProcess(),
        clock=_clock(),
        path_security=security,
        race_hook=race,
    ).run(_command(tmp_path / "out.csv"), timeout=1)
    assert outcome.status is ProcessStatus.UNTRUSTED_HOME
    assert launched == []


@pytest.mark.skipif(os.name != "nt", reason="Windows no-delete-share behavior")
def test_real_windows_home_lease_denies_rename_at_launch_hook(tmp_path: Path) -> None:
    cli_home = tmp_path / "home"
    cli_home.mkdir()
    attempted: list[bool] = []

    def race(stage: str) -> None:
        if stage == "before_launch":
            with pytest.raises(OSError):
                cli_home.rename(tmp_path / "substituted")
            attempted.append(True)

    outcome = SmartBiProcessRunner(
        cli_home,
        tmp_path,
        launcher=lambda *a, **k: FakeProcess(),
        clock=_clock(),
        race_hook=race,
    ).run(_command(tmp_path / "out.csv"), timeout=1)
    assert attempted == [True]
    assert outcome.status is ProcessStatus.SUCCEEDED


def test_runner_observes_output_without_reading_or_publishing_it(tmp_path: Path) -> None:
    output = tmp_path / "output.csv"
    output.write_bytes(b"source-row-sensitive")
    outcome = _runner(tmp_path, FakeProcess()).run(_command(output), timeout=1)
    assert outcome.output_file_observed is True
    assert b"source-row-sensitive" not in outcome.stdout + outcome.stderr


@pytest.mark.parametrize("timeout", [0, -1])
def test_runner_rejects_unbounded_timeout(tmp_path: Path, timeout: float) -> None:
    with pytest.raises(ValueError, match="timeout"):
        _runner(tmp_path, FakeProcess()).run(_command(tmp_path / "out.csv"), timeout=timeout)
