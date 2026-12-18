"""Safe resolution of files declared by an immutable package contract."""

import stat
from pathlib import Path, PurePosixPath, PureWindowsPath


class UnsafePackagePath(ValueError):
    """Raised when a logical package file could escape its package root."""


def is_windows_reparse_point(value: object) -> bool:
    """Return whether a stat result carries the Windows reparse-point bit."""
    attributes = getattr(value, "st_file_attributes", 0)
    return bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def resolve_safe_package_path(package_root: Path, name: str, label: str) -> Path:
    """Resolve a contract-v1 basename without exposing physical paths in errors."""
    posix_name = PurePosixPath(name)
    windows_name = PureWindowsPath(name)
    if (
        not name
        or posix_name.is_absolute()
        or windows_name.is_absolute()
        or posix_name.name != name
        or windows_name.name != name
        or name in {".", ".."}
    ):
        raise UnsafePackagePath(f"unsafe package path for {label}")

    resolved_root = package_root.resolve()
    candidate = resolved_root / name
    try:
        path_stat = candidate.lstat()
    except FileNotFoundError:
        path_stat = None
    if candidate.is_symlink() or (path_stat is not None and is_windows_reparse_point(path_stat)):
        raise UnsafePackagePath(f"unsafe package path for {label}")

    resolved_candidate = candidate.resolve()
    if not resolved_candidate.is_relative_to(resolved_root):
        raise UnsafePackagePath(f"unsafe package path for {label}")
    return resolved_candidate
