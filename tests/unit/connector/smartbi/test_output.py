"""Exclusive output reservation holds object identity without credentials."""

from pathlib import Path
import os

import pytest

from cardbi.connector.smartbi.output import reserve_output


def test_reserved_output_carries_readable_original_descriptor(tmp_path: Path):
    output = tmp_path / "output.csv"
    with reserve_output(output) as reserved:
        output.write_bytes(b"synthetic-export")
        assert reserved is not None, "reservation identity must survive the runner boundary"
        reserved.assert_identity()
        os.lseek(reserved.descriptor, 0, os.SEEK_SET)
        assert os.read(reserved.descriptor, 100) == b"synthetic-export"


def test_output_collision_preserves_existing_bytes(tmp_path: Path):
    output = tmp_path / "output.csv"
    output.write_bytes(b"existing-synthetic")
    with pytest.raises(FileExistsError):
        with reserve_output(output):
            pytest.fail("must not enter")
    assert output.read_bytes() == b"existing-synthetic"


def test_output_is_writable_but_cannot_be_replaced_while_held_on_windows(tmp_path: Path):
    output = tmp_path / "output.csv"
    with reserve_output(output):
        output.write_bytes(b"synthetic-export")
        if os.name == "nt":
            with pytest.raises(OSError):
                output.unlink()
            with pytest.raises(OSError):
                output.rename(tmp_path / "substituted.csv")
    assert output.read_bytes() == b"synthetic-export"
