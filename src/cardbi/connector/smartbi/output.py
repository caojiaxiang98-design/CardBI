"""Exclusive output reservation in an owned run workspace."""

from contextlib import contextmanager
from collections.abc import Iterator
import os
from pathlib import Path
import stat


class OutputIdentityError(ValueError):
    def __init__(self) -> None:
        super().__init__("SMARTBI_OUTPUT_IDENTITY_MISMATCH")


class ReservedOutput:
    """Borrowed original object identity; contains no managed-effect dependencies."""

    def __init__(self, path: Path, descriptor: int) -> None:
        self.path = path
        self._descriptor: int | None = descriptor
        details = os.fstat(descriptor)
        self._identity = (details.st_dev, details.st_ino)

    @property
    def descriptor(self) -> int:
        if self._descriptor is None:
            raise OutputIdentityError()
        return self._descriptor

    def assert_identity(self) -> None:
        try:
            held = os.fstat(self.descriptor)
            named = self.path.lstat()
            if (
                not stat.S_ISREG(named.st_mode)
                or int(getattr(named, "st_file_attributes", 0)) & 0x400
                or self._identity != (held.st_dev, held.st_ino)
                or self._identity != (named.st_dev, named.st_ino)
            ):
                raise OutputIdentityError()
        except OSError:
            raise OutputIdentityError() from None

    def close(self) -> None:
        if self._descriptor is not None:
            descriptor, self._descriptor = self._descriptor, None
            os.close(descriptor)


@contextmanager
def reserve_output(path: Path) -> Iterator[ReservedOutput]:
    """Fail closed on collisions or replacement of the exclusively created object."""
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_BINARY", 0)
    descriptor = os.open(path, flags, 0o600)
    reserved = ReservedOutput(path, descriptor)
    try:
        yield reserved
        reserved.assert_identity()
    finally:
        reserved.close()
