"""Retained path security tests after removal of plaintext provisioning.

Existing encrypted-profile ACL/identity/cleanup coverage lives in test_profile.py;
legacy profile creation is rejected in test_probe.py.
"""

from pathlib import Path
import subprocess
import pytest
import cardbi.connector.smartbi.credentials as credential_module
from cardbi.connector.smartbi.credentials import WindowsPathSecurity


def test_windows_acl_utility_is_shell_free_bounded_and_fail_closed(tmp_path: Path) -> None:
    calls: list[tuple[tuple[str, ...], dict[str, object]]] = []

    def run(argv: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 1)

    with pytest.raises(OSError, match="ACL"):
        WindowsPathSecurity(command_timeout=3.0, command_runner=run).restrict_path(
            tmp_path, directory=True
        )

    argv, kwargs = calls[0]
    assert argv[0] == "powershell.exe"
    assert kwargs["shell"] is False
    assert kwargs["timeout"] == 3.0
    assert kwargs["env"]["CARDBI_ACL_PATH"] == str(tmp_path)  # type: ignore[index]


def test_windows_lease_rejects_replacement_at_same_approved_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    approved = tmp_path / ".smartbiaic"
    approved.mkdir()
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    handles: dict[int, tuple[int, int, int]] = {}

    def open_directory(path: Path) -> int:
        inode = path.lstat().st_ino
        handle = len(handles) + 1
        handles[handle] = (0, inode >> 32, inode & 0xFFFFFFFF)
        return handle

    monkeypatch.setattr(credential_module, "_open_windows_directory", open_directory)
    monkeypatch.setattr(credential_module, "_windows_identity", handles.__getitem__)
    monkeypatch.setattr(credential_module, "_close_windows_handle", lambda _: None)
    lease = credential_module._WindowsLease(approved, tmp_path)
    try:
        lease.assert_identity()
        approved.rename(tmp_path / "old")
        replacement.rename(approved)
        with pytest.raises(OSError, match="untrusted"):
            lease.assert_identity()
    finally:
        lease.close()
