"""Safe extraction of source row controls from CLI evidence."""

from dataclasses import dataclass
import json
from pathlib import Path


class SourceRowControlsError(ValueError):
    """Raised when approved CLI row controls cannot be trusted."""


@dataclass(frozen=True, slots=True)
class SourceRowControls:
    returned_rows: int
    total_rows: int

    def __post_init__(self) -> None:
        for name, value in (("returned_rows", self.returned_rows), ("total_rows", self.total_rows)):
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a nonnegative integer")
        if self.returned_rows > self.total_rows:
            raise ValueError("returned_rows must not exceed total_rows")


def _strict_nonnegative_integer(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError
    return value


def read_source_row_controls(path: Path) -> SourceRowControls:
    """Read only approved aggregate controls without exposing other CLI fields."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError
        if "schemaVersion" in raw:
            if raw.get("schemaVersion") != "cardbi.smartbi-cli-result.v1":
                raise ValueError
            rows = raw.get("rows")
            if not isinstance(rows, dict):
                raise ValueError
        else:
            rows = raw
        return SourceRowControls(
            returned_rows=_strict_nonnegative_integer(rows["rowCount"]),
            total_rows=_strict_nonnegative_integer(rows["totalRows"]),
        )
    except (KeyError, OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as error:
        raise SourceRowControlsError("source row controls are invalid") from error
