"""A pipe-gated, session-contained child; safe in a multithreaded collector.

Only this stdlib bootstrap runs before the launch transaction commits. EOF on
the private pipe means abort (including parent death); one byte authorizes exec.
No preexec_fn runs in the forked multithreaded Python process.
"""

import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any


def prepare(argv: tuple[str, ...], **kwargs: Any) -> subprocess.Popen[bytes]:
    approved_fds = tuple(kwargs.get("pass_fds", ()))
    if len(approved_fds) > 1:
        raise ValueError("exactly one approved executable descriptor is supported")
    kwargs["stdin"] = subprocess.PIPE
    kwargs["start_new_session"] = True
    bootstrap_argv: tuple[str, ...] = (
        sys.executable,
        "-I",
        "-S",
        str(Path(__file__).resolve()),
    )
    if approved_fds:
        bootstrap_argv += ("--cardbi-executable-fd", str(approved_fds[0]))
    bootstrap_argv += argv
    return subprocess.Popen(bootstrap_argv, **kwargs)


class PosixProcessOwner:
    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        if process.stdin is None or getattr(os, "getpgid")(process.pid) != process.pid:
            raise OSError("source containment unavailable")
        self._process = process
        self._gate = process.stdin
        self._released = False
        self._closed = False

    def resume(self) -> bool:
        if self._closed or self._released or self._gate.closed:
            return False
        self._released = True
        try:
            self._gate.write(b"1")
            self._gate.flush()
            self._gate.close()
            return True
        except OSError:
            return False

    def close(self) -> bool:
        if self._closed:
            return False
        self._closed = True
        try:
            if not self._gate.closed:
                self._gate.close()
            try:
                getattr(os, "killpg")(self._process.pid, getattr(signal, "SIGKILL"))
            except ProcessLookupError:
                pass
            self._process.wait(timeout=2)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    getattr(os, "killpg")(self._process.pid, 0)
                except ProcessLookupError:
                    return False
                time.sleep(0.01)
        except OSError:
            pass
        except subprocess.TimeoutExpired:
            pass
        return True


def _main() -> int:
    try:
        if os.read(0, 1) != b"1" or len(sys.argv) < 2:
            return 1
        # Source commands receive the same noninteractive stdin as Windows.
        with open(os.devnull, "rb") as empty:
            os.dup2(empty.fileno(), 0)
        if sys.argv[1] == "--cardbi-executable-fd":
            descriptor = int(sys.argv[2])
            if os.execve not in os.supports_fd:
                return 1
            os.set_inheritable(descriptor, False)
            os.execve(descriptor, sys.argv[3:], dict(os.environ))
        os.execve(sys.argv[1], sys.argv[1:], dict(os.environ))
    except Exception:
        # Never forward executable names, arguments, paths or credentials.
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(_main())
