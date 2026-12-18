"""Standalone POSIX containment tests; also runnable in an offline Linux container."""

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


@unittest.skipIf(os.name == "nt", "POSIX process-group handshake")
class PosixLaunchTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[4] / "src/cardbi/connector/smartbi/posix_launch.py"
        self.assertTrue(path.exists(), "POSIX launch must have a contained prepare/start handshake")
        spec = importlib.util.spec_from_file_location("posix_launch", path)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)
        self.marker = Path(self.workspace.name) / "source"

    def prepare(self, code=None):
        argv = (
            sys.executable,
            "-c",
            code or "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('source')",
            str(self.marker),
        )
        process = self.module.prepare(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            env={},
            cwd=self.workspace.name,
        )
        owner = self.module.PosixProcessOwner(process)
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.stdout.close)
        self.addCleanup(owner.close)
        return process, owner

    def test_no_source_before_start_and_abort_confirms_absence(self):
        process, owner = self.prepare()
        time.sleep(0.15)
        self.assertFalse(self.marker.exists())
        self.assertFalse(owner.close())
        self.assertIsNotNone(process.returncode)
        self.assertFalse(self.marker.exists())
        self.assertFalse(owner.resume(), "aborted child must never be resumed")

    def test_start_releases_exactly_once(self):
        process, owner = self.prepare()
        self.assertTrue(owner.resume())
        self.assertFalse(owner.resume())
        self.assertEqual(process.wait(timeout=3), 0)
        self.assertEqual(self.marker.read_text(), "source")

    def test_release_executes_opened_object_after_configured_path_is_replaced(self):
        approved = Path(self.workspace.name) / "approved"
        replacement = Path(self.workspace.name) / "replacement"
        shutil.copy2("/bin/sh", approved)
        shutil.copy2("/bin/false", replacement)
        descriptor = os.open(approved, os.O_RDONLY)
        self.addCleanup(os.close, descriptor)
        process = self.module.prepare(
            (str(approved), "-c", f"printf approved > {self.marker}"),
            pass_fds=(descriptor,),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            env={},
            cwd=self.workspace.name,
        )
        owner = self.module.PosixProcessOwner(process)
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.stdout.close)
        self.addCleanup(owner.close)

        os.replace(replacement, approved)
        self.assertTrue(owner.resume())
        self.assertEqual(process.wait(timeout=3), 0)
        self.assertEqual(self.marker.read_text(), "approved")

    def test_approved_descriptor_is_closed_in_source_process(self):
        approved = Path(self.workspace.name) / "python"
        shutil.copy2(sys.executable, approved)
        descriptor = os.open(approved, os.O_RDONLY)
        self.addCleanup(os.close, descriptor)
        code = (
            "import os; from pathlib import Path; "
            "fds=[p.name for p in Path('/proc/self/fd').iterdir() "
            "if p.name.isdecimal() and int(p.name)>2 and os.path.exists(p)]; "
            "Path(os.environ['MARKER']).write_text(','.join(fds))"
        )
        process = self.module.prepare(
            (str(approved), "-c", code),
            pass_fds=(descriptor,),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            env={"MARKER": str(self.marker)},
            cwd=self.workspace.name,
        )
        owner = self.module.PosixProcessOwner(process)
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.stdout.close)
        self.addCleanup(owner.close)

        self.assertTrue(owner.resume())
        self.assertEqual(process.wait(timeout=3), 0)
        self.assertEqual(self.marker.read_text(), "")

    def test_parent_gate_disappearance_cannot_run_source(self):
        process, _owner = self.prepare()
        process.stdin.close()
        self.assertNotEqual(process.wait(timeout=3), 0)
        self.assertFalse(self.marker.exists())

    def test_abort_kills_descendants_that_ignore_graceful_termination(self):
        process, owner = self.prepare(
            "import subprocess, sys, signal, time; from pathlib import Path; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "p=subprocess.Popen([sys.executable,'-c',"
            "'import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(60)']); "
            "Path(sys.argv[1]).write_text(str(p.pid)); time.sleep(60)"
        )
        self.assertTrue(owner.resume())
        deadline = time.monotonic() + 3
        while not self.marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.marker.exists())
        child_pid = int(self.marker.read_text())
        self.assertFalse(owner.close())
        self.assertIsNotNone(process.returncode)
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)


if __name__ == "__main__":
    unittest.main()
