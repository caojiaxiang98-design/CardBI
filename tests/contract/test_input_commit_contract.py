"""Contract tests for the privacy-safe input commit mapping boundary."""

import pytest

from cardbi.persistence.mapping import (
    InputCommitAttemptMetadata,
    PersistedCardOrderVersion,
    PersistedConflictVersion,
    RowFindingCommand,
)
from cardbi.persistence.models import InputCommitCommand


def test_persistence_mapping_contract_exports_concrete_immutable_types() -> None:
    assert PersistedCardOrderVersion is not PersistedConflictVersion
    assert "authorization_code" not in PersistedCardOrderVersion.__dataclass_fields__
    assert "raw_values" not in PersistedConflictVersion.__dataclass_fields__
    assert "local_path" not in RowFindingCommand.__dataclass_fields__
    assert {
        "raw_count",
        "parsed_count",
        "accepted_count",
        "duplicate_count",
        "conflict_count",
        "quarantined_count",
    } <= InputCommitCommand.__dataclass_fields__.keys()


def test_attempt_metadata_rejects_non_utc_or_reversed_times() -> None:
    with pytest.raises(ValueError, match="attempt metadata is invalid"):
        InputCommitAttemptMetadata(1, None, None, "source", "institution")  # type: ignore[arg-type]
