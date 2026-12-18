import os
from contextlib import ExitStack
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

import cardbi.ingestion.raw_verifier as raw_verifier


@pytest.mark.skipif(os.name != "nt", reason="Windows native source evidence handle contract")
@pytest.mark.parametrize(
    "name", ["source-evidence.json", "source-export.csv", "source-export.csv.sha256"]
)
def test_source_evidence_handles_deny_mutation_until_verification_ends(
    tmp_path: Path, name: str
) -> None:
    path = tmp_path / name
    path.write_bytes(b"synthetic evidence")
    with ExitStack() as stack:
        held = raw_verifier._open_stable_file(stack, path, "source_evidence")
        with pytest.raises(PermissionError):
            path.write_bytes(b"changed")
        with pytest.raises(PermissionError):
            path.unlink()
        raw_verifier._assert_stable(held)
    assert path.read_bytes() == b"synthetic evidence"


@pytest.mark.skipif(os.name != "nt", reason="Windows CreateFile contract")
def test_windows_open_uses_read_only_sharing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    def create_handle(
        path: Path,
        desired_access: int,
        share_mode: int,
        creation_disposition: int,
        flags: int,
    ) -> int:
        captured.update(
            path=path,
            desired_access=desired_access,
            share_mode=share_mode,
            creation_disposition=creation_disposition,
            flags=flags,
        )
        return 41

    monkeypatch.setattr(raw_verifier, "_create_windows_handle", create_handle, raising=False)
    monkeypatch.setattr(raw_verifier, "_windows_handle_to_fd", lambda handle: 42, raising=False)

    assert raw_verifier._open_windows_no_follow(tmp_path / "data.csv") == 42
    assert captured == {
        "path": tmp_path / "data.csv",
        "desired_access": 0x80000000,
        "share_mode": 0x00000001,
        "creation_disposition": 3,
        "flags": 0x00000080 | 0x00200000,
    }


@pytest.mark.skipif(os.name != "nt", reason="Windows native handle contract")
def test_windows_native_handle_is_closed_when_fd_conversion_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[int] = []
    conversion_error = OSError("conversion failed")
    monkeypatch.setattr(raw_verifier, "_create_windows_handle", lambda *args: 73, raising=False)

    def fail_conversion(handle: int) -> int:
        raise conversion_error

    monkeypatch.setattr(raw_verifier, "_windows_handle_to_fd", fail_conversion, raising=False)
    monkeypatch.setattr(raw_verifier, "_close_windows_handle", closed.append, raising=False)

    with pytest.raises(OSError) as exc_info:
        raw_verifier._open_windows_no_follow(tmp_path / "data.csv")

    assert exc_info.value is conversion_error
    assert closed == [73]


@pytest.mark.parametrize("reparse_side", ["path", "handle"])
def test_rejects_reparse_attribute_on_path_or_opened_handle(reparse_side: str) -> None:
    regular = SimpleNamespace(
        st_mode=stat.S_IFREG,
        st_file_attributes=0,
    )
    reparse = SimpleNamespace(
        st_mode=stat.S_IFREG,
        st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
    )
    path_stat = reparse if reparse_side == "path" else regular
    handle_stat = reparse if reparse_side == "handle" else regular

    with pytest.raises(OSError, match="reparse"):
        raw_verifier._validate_opened_file_stats(path_stat, handle_stat)
