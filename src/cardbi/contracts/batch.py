"""Stable logical identity for a source batch."""

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True, slots=True)
class BatchIdentity:
    """Stable source, institution, and business-date batch identity."""

    source_resource_id: str
    institution_id: str
    business_date: date

    def __post_init__(self) -> None:
        """Enforce strict wire-level identity types without coercion."""
        _require_nonempty_string("source_resource_id", self.source_resource_id)
        _require_nonempty_string("institution_id", self.institution_id)
        if type(self.business_date) is not date:
            raise TypeError("business_date must be a date")


def _require_nonempty_string(field_name: str, value: object) -> None:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    if not value:
        raise ValueError(f"{field_name} must not be empty")
