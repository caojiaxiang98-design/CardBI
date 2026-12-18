"""Synthetic artifact binding; no CLI is launched by these tests."""

import hashlib
from pathlib import Path
from typing import BinaryIO

import pytest

from cardbi.connector.smartbi.artifact import SmartBiArtifactInspector
from cardbi.connector.smartbi.capability import SmartBiCliCapabilityProfile


def _capability() -> SmartBiCliCapabilityProfile:
    return SmartBiCliCapabilityProfile(
        1,
        "smartbi-native-query-v1",
        "business-view-query-v1",
        "native-ok-data-meta-v1",
        "explicit-limit-zero-v1",
        "exact-card-order2-header-detect-v1",
        "cli-existing-encrypted-profile-v1",
    )


def test_inspection_binds_exact_held_executable_and_opaque_future_version(tmp_path: Path) -> None:
    executable = tmp_path / "smartbiaic.exe"
    executable.write_bytes(b"synthetic executable")
    capability = tmp_path / "capability.json"
    profile = _capability()
    capability.write_bytes(profile.canonical_bytes())
    seen = []

    def read_version(held: BinaryIO, argv: tuple[str, ...]) -> bytes:
        seen.append((argv, held.read()))
        return b"SmartBI 2099.7-preview\n"

    evidence = SmartBiArtifactInspector(
        executable,
        hashlib.sha256(b"synthetic executable").hexdigest(),
        capability,
        profile.sha256,
        read_version,
    ).inspect()
    assert evidence.executable_sha256 == hashlib.sha256(b"synthetic executable").hexdigest()
    assert evidence.reported_version == "SmartBI 2099.7-preview"
    assert evidence.capability_profile_id == "smartbi-native-query-v1"
    assert evidence.capability_profile_sha256 == profile.sha256
    assert seen == [(("--version",), b"synthetic executable")]


def test_version_reader_failure_is_redacted(tmp_path: Path) -> None:
    executable = tmp_path / "smartbiaic.exe"
    executable.write_bytes(b"synthetic")
    profile = _capability()
    capability = tmp_path / "capability.json"
    capability.write_bytes(profile.canonical_bytes())

    def fail_reader(_held: BinaryIO, _argv: tuple[str, ...]) -> bytes:
        raise RuntimeError("sensitive native diagnostic")

    with pytest.raises(ValueError, match="version read unavailable") as error:
        SmartBiArtifactInspector(
            executable,
            hashlib.sha256(b"synthetic").hexdigest(),
            capability,
            profile.sha256,
            fail_reader,
        ).inspect()
    assert "sensitive" not in str(error.value)


def test_replacement_before_version_read_fails_without_reader(tmp_path: Path) -> None:
    executable = tmp_path / "smartbiaic.exe"
    executable.write_bytes(b"replacement")
    reads = []
    profile = _capability()
    capability = tmp_path / "capability.json"
    capability.write_bytes(profile.canonical_bytes())
    with pytest.raises(ValueError, match="artifact"):
        SmartBiArtifactInspector(
            executable,
            hashlib.sha256(b"approved").hexdigest(),
            capability,
            profile.sha256,
            lambda *_: reads.append(True) or b"v3",
        ).inspect()
    assert reads == []


@pytest.mark.parametrize(
    "version",
    [
        b"x" * 257,
        b"v2\x00",
        b"v2\nother",
        b"\xff",
        b" ",
        "v2\u0085future".encode("utf-8"),
        "v2\u2028future".encode("utf-8"),
        "v2\u2029future".encode("utf-8"),
        "v2\u200bfuture".encode("utf-8"),
    ],
)
def test_version_text_must_be_bounded_single_line_utf8(tmp_path: Path, version: bytes) -> None:
    executable = tmp_path / "smartbiaic.exe"
    executable.write_bytes(b"synthetic")
    profile = _capability()
    capability = tmp_path / "capability.json"
    capability.write_bytes(profile.canonical_bytes())
    with pytest.raises(ValueError, match="version"):
        SmartBiArtifactInspector(
            executable,
            hashlib.sha256(b"synthetic").hexdigest(),
            capability,
            profile.sha256,
            lambda *_: version,
        ).inspect()


def test_capability_digest_drift_prevents_version_read(tmp_path: Path) -> None:
    executable = tmp_path / "smartbiaic.exe"
    executable.write_bytes(b"synthetic")
    profile = _capability()
    capability = tmp_path / "capability.json"
    capability.write_bytes(profile.canonical_bytes())
    reads = []
    with pytest.raises(ValueError, match="capability"):
        SmartBiArtifactInspector(
            executable,
            hashlib.sha256(b"synthetic").hexdigest(),
            capability,
            "0" * 64,
            lambda *_: reads.append(True) or b"v3",
        ).inspect()
    assert reads == []


def test_bounded_version_reader_uses_only_nonbusiness_command(monkeypatch, tmp_path):
    from io import BytesIO
    from cardbi.connector.smartbi.artifact import read_artifact_version
    import cardbi.connector.smartbi.artifact as module

    calls = []

    class Process:
        stdout = BytesIO(b"future-version\n")
        returncode = 0

        def poll(self):
            return 0

        def wait(self, timeout):
            return 0

    def launch(argv, **kwargs):
        calls.append((argv, kwargs))
        return Process()

    monkeypatch.setattr(module, "_popen", launch)
    executable = tmp_path / "synthetic.bin"
    with (tmp_path / "held-input.bin").open("w+b") as held:
        assert read_artifact_version(executable, held, ("--version",)) == b"future-version\n"
    assert calls[0][0] == (str(executable), "--version")
    assert calls[0][1]["shell"] is False
    assert set(calls[0][1]["env"]) <= {"SYSTEMROOT", "WINDIR"}


def test_version_inspection_closes_process_tree_owner(monkeypatch, tmp_path):
    from io import BytesIO
    import cardbi.connector.smartbi.artifact as module

    class Process:
        stdout = BytesIO(b"future-version\n")
        returncode = 0

        def poll(self):
            return 0

        def wait(self, timeout):
            return 0

    closed = []

    class Owner:
        def resume(self):
            return True

        def close(self):
            closed.append(True)
            return False

    monkeypatch.setattr(module, "_popen", lambda *args, **kwargs: Process())
    monkeypatch.setattr(module, "_default_process_owner", lambda _: Owner(), raising=False)
    with (tmp_path / "held-input.bin").open("w+b") as held:
        module.read_artifact_version(tmp_path / "synthetic.bin", held, ("--version",))
    assert closed == [True]


def test_bounded_version_reader_rejects_oversize_and_reaps(monkeypatch, tmp_path):
    from io import BytesIO
    import pytest
    from cardbi.connector.smartbi.artifact import read_artifact_version
    import cardbi.connector.smartbi.artifact as module

    class Process:
        stdout = BytesIO(b"x" * 1024)
        killed = False
        returncode = None

        def poll(self):
            return None

        def kill(self):
            self.killed = True
            self.returncode = 0

        def wait(self, timeout):
            return 0

    process = Process()
    monkeypatch.setattr(module, "_popen", lambda *args, **kwargs: process)
    with (tmp_path / "held-input.bin").open("w+b") as held:
        with pytest.raises(ValueError, match="version output invalid"):
            read_artifact_version(tmp_path / "synthetic.bin", held, ("--version",))
    assert process.killed
