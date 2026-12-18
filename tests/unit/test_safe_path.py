import stat
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from cardbi.security.safe_path import (
    UnsafePackagePath,
    is_windows_reparse_point,
    resolve_safe_package_path,
)


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError as exc:
        if exc.winerror != 1314:
            raise
        _create_wsl_symlink_or_skip(link, target)


def _validated_wsl_path(path: Path) -> str:
    resolved = path.resolve(strict=False)
    temp_root = Path(tempfile.gettempdir()).resolve()
    if (
        not resolved.is_absolute()
        or resolved.drive.casefold() != "c:"
        or not resolved.is_relative_to(temp_root)
        or "\n" in str(resolved)
        or "\x00" in str(resolved)
    ):
        raise ValueError("WSL symlink fallback accepts only generated C: temp paths")
    posix = resolved.as_posix()
    return f"/mnt/c/{posix[3:]}"


def _create_wsl_symlink_or_skip(link: Path, target: Path) -> None:
    command = [
        "wsl.exe",
        "--",
        "ln",
        "-s",
        "--",
        _validated_wsl_path(target),
        _validated_wsl_path(link),
    ]
    try:
        result = subprocess.run(command, capture_output=True, check=False)
    except FileNotFoundError:
        pytest.skip("Windows symlink privilege unavailable and WSL is not installed")
    if result.returncode != 0:
        pytest.skip(
            f"Windows symlink privilege unavailable and WSL ln -s failed (exit {result.returncode})"
        )
    attributes = getattr(link.lstat(), "st_file_attributes", 0)
    if not attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise AssertionError("WSL ln -s succeeded but Windows did not expose a reparse point")


def test_detects_windows_reparse_attribute_without_creating_a_link() -> None:
    reparse_stat = SimpleNamespace(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
    regular_stat = SimpleNamespace(st_file_attributes=0)

    assert is_windows_reparse_point(reparse_stat)
    assert not is_windows_reparse_point(regular_stat)


def test_resolves_plain_basename_beneath_package_root(tmp_path: Path) -> None:
    package_root = tmp_path / "package"
    package_root.mkdir()

    assert resolve_safe_package_path(package_root, "data.csv", "data_file") == (
        package_root.resolve() / "data.csv"
    )


@pytest.mark.parametrize(
    "unsafe_name",
    [
        "/tmp/data.csv",
        "C:/temp/data.csv",
        "../secret.csv",
        "nested/data.csv",
        r"nested\data.csv",
    ],
)
def test_rejects_names_that_are_not_plain_basenames(tmp_path: Path, unsafe_name: str) -> None:
    with pytest.raises(UnsafePackagePath) as exc_info:
        resolve_safe_package_path(tmp_path, unsafe_name, "data_file")

    assert "data_file" in str(exc_info.value)
    assert str(tmp_path.resolve()) not in str(exc_info.value)


def test_rejects_symlink_even_when_target_is_inside_package(tmp_path: Path) -> None:
    target = tmp_path / "target.csv"
    target.write_text("header\n", encoding="utf-8")
    link = tmp_path / "data.csv"
    _symlink_or_skip(link, target)

    with pytest.raises(UnsafePackagePath) as exc_info:
        resolve_safe_package_path(tmp_path, "data.csv", "data_file")

    assert "data_file" in str(exc_info.value)
    assert str(target.resolve()) not in str(exc_info.value)


def test_rejects_resolved_file_outside_package_root(tmp_path: Path) -> None:
    package_root = tmp_path / "package"
    package_root.mkdir()
    outside = tmp_path / "outside.csv"
    outside.write_text("header\n", encoding="utf-8")
    _symlink_or_skip(package_root / "data.csv", outside)

    with pytest.raises(UnsafePackagePath) as exc_info:
        resolve_safe_package_path(package_root, "data.csv", "data_file")

    assert "data_file" in str(exc_info.value)
    assert str(outside.resolve()) not in str(exc_info.value)
