"""Synthetic precommit DTO structure, independent of source or durable authority."""

from dataclasses import FrozenInstanceError, replace
import importlib
import os
from pathlib import Path
import subprocess
import sys

import pytest

from cardbi.contracts.report_input import SnapshotContractError
from cardbi.ingestion.card_order2.models import CardOrder2Record
from cardbi.ingestion.card_order2.parsing import parse_card_order2_row
from cardbi.local_validation.contracts import LocalAttemptState
from cardbi.persistence.mapping import map_card_order2_analytical_row
from cardbi.contracts.card_order2 import CARD_ORDER2_COLUMN_INDEX
from tests.helpers.local_validation import source_evidence
from tests.unit.local_validation.test_ingestion import api, row


def candidate():
    """Real parser/projection; hashes are structural synthetic values, not file proof."""
    evidence = replace(
        source_evidence(),
        state=LocalAttemptState.EXTRACTED,
        raw_sha256="a" * 64,
        raw_size_bytes=100,
        authoritative_count=2,
    )
    parsed = parse_card_order2_row(2, row())
    assert isinstance(parsed, CardOrder2Record)
    mapped = map_card_order2_analytical_row(
        parsed,
        CARD_ORDER2_COLUMN_INDEX,
        source_resource_id=evidence.reuse_key.launch_key.source,
        run_id=evidence.attempt_id,
        raw_sha256=evidence.raw_sha256,
    )
    return api().LocalValidationCandidate(
        evidence=evidence,
        rows=(mapped,),
        source_encoding="utf-8",
        canonical_sha256="b" * 64,
        canonical_size_bytes=90,
        raw_count=2,
        parsed_count=2,
        accepted_count=1,
        duplicate_count=1,
        accepted_content_sha256="c" * 64,
        member_sha256="d" * 64,
    )


def test_neutral_candidate_import_does_not_load_infrastructure():
    # Cold import, not sys.modules state polluted by this test runner's imports.
    script = """
import sys
from cardbi.local_validation.validation_contracts import LocalValidationCandidate
blocked = ('sqlalchemy', 'pymysql', 'cardbi.persistence', 'cardbi.connector',
           'cardbi.operations', 'cardbi.config', 'cardbi.ingestion',
           'cardbi.local_validation.ingestion', 'cardbi.local_validation.source',
           'cardbi.local_validation.repository', 'cardbi.local_validation.input_repository')
assert not any(name == prefix or name.startswith(prefix + '.')
               for name in sys.modules for prefix in blocked)
"""
    environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[3] / "src"))
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=environment,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, "candidate contract import boundary failed"


def test_ingestion_reexports_the_same_neutral_candidate_class():
    neutral = importlib.import_module("cardbi.local_validation.validation_contracts")
    assert api().LocalValidationCandidate is neutral.LocalValidationCandidate
    value = candidate()
    assert type(value) is neutral.LocalValidationCandidate
    assert not hasattr(value, "__dict__")
    assert not hasattr(value, "committed_at_utc")
    assert not hasattr(value, "input_version_id")
    with pytest.raises(FrozenInstanceError):
        value.duplicate_count = 3
    assert "private" not in repr(value)
    assert "synthetic-attempt" not in repr(value)


@pytest.mark.parametrize(
    "name",
    ["raw_count", "parsed_count", "accepted_count", "duplicate_count", "canonical_size_bytes"],
)
@pytest.mark.parametrize("invalid", [-1, True, 1.0, None, 2**64])
def test_candidate_rejects_invalid_count_types_and_bounds(name, invalid):
    value = candidate()
    with pytest.raises(SnapshotContractError) as error:
        replace(value, **{name: invalid})
    assert str(error.value) == "INVALID_COUNT"


@pytest.mark.parametrize(
    "changes",
    [
        {"raw_count": 3},
        {"parsed_count": 3},
        {"accepted_count": 0},
        {"duplicate_count": 0},
        {"rows": ()},
    ],
)
def test_candidate_rejects_inconsistent_classification_counts(changes):
    with pytest.raises(SnapshotContractError):
        replace(candidate(), **changes)


@pytest.mark.parametrize("name", ["canonical_sha256", "accepted_content_sha256", "member_sha256"])
@pytest.mark.parametrize("invalid", ["", "a" * 63, "g" * 64, "A" * 64, None])
def test_candidate_rejects_invalid_hash_shapes_without_echoing_values(name, invalid):
    with pytest.raises(SnapshotContractError) as error:
        replace(candidate(), **{name: invalid})
    assert str(error.value) == "INVALID_DIGEST"


@pytest.mark.parametrize("encoding", ["utf-16", "UTF-8", "", None, ["utf-8"]])
def test_candidate_rejects_unknown_or_mutable_encoding(encoding):
    with pytest.raises(SnapshotContractError):
        replace(candidate(), source_encoding=encoding)


@pytest.mark.parametrize("broken", ["list", "wrong-row", "wrong-evidence", "nested-mutable"])
def test_candidate_rejects_mutable_or_wrong_typed_members(broken):
    value = candidate()
    if broken == "list":
        changes = {"rows": list(value.rows)}
    elif broken == "wrong-row":
        changes = {"rows": ("not-a-record",)}
    elif broken == "wrong-evidence":
        changes = {"evidence": "not-source-evidence"}
    else:
        changes = {"rows": (replace(value.rows[0], merchant_id=["mutable"]),)}
    with pytest.raises(SnapshotContractError):
        replace(value, **changes)


@pytest.mark.parametrize(
    "field, invalid",
    [
        ("row_version_id", "invalid"),
        ("candidate_key_digest", "invalid"),
        ("canonical_digest", "invalid"),
        ("raw_sha256", "invalid"),
        ("row_number", True),
    ],
)
def test_candidate_validates_existing_row_structure(field, invalid):
    value = candidate()
    with pytest.raises(SnapshotContractError):
        replace(value, rows=(replace(value.rows[0], **{field: invalid}),))


@pytest.mark.parametrize(
    "changes",
    [
        {"source_resource_id": "other-source"},
        {"institution_id": "other-institution"},
        {"first_observed_run_id": "other-attempt"},
        {"raw_sha256": "e" * 64},
    ],
)
def test_candidate_rejects_row_provenance_mismatch(changes):
    value = candidate()
    with pytest.raises(SnapshotContractError):
        replace(value, rows=(replace(value.rows[0], **changes),))


@pytest.mark.parametrize("count", [None, 0, 3])
def test_candidate_counts_cannot_replace_unknown_or_different_source_count(count):
    value = candidate()
    with pytest.raises(SnapshotContractError):
        replace(value, evidence=replace(value.evidence, authoritative_count=count))


@pytest.mark.parametrize("same_content", [False, True])
def test_candidate_rejects_duplicate_or_conflicting_accepted_keys(same_content):
    value = candidate()
    second = replace(
        value.rows[0],
        row_number=3,
        row_version_id=value.rows[0].row_version_id if same_content else "e" * 64,
        canonical_digest=value.rows[0].canonical_digest if same_content else "f" * 64,
    )
    with pytest.raises(SnapshotContractError):
        replace(value, rows=(value.rows[0], second), accepted_count=2, duplicate_count=0)


def test_candidate_structure_is_not_source_authority_or_receipt_hash_verification():
    value = candidate()
    # Shape checks do not authenticate source status or well-formed digest content.
    changed = replace(
        value,
        evidence=replace(value.evidence, state=LocalAttemptState.FAILED),
        member_sha256="e" * 64,
        accepted_content_sha256="f" * 64,
    )
    assert changed.evidence.state is LocalAttemptState.FAILED
    assert changed.member_sha256 == "e" * 64
    assert not hasattr(changed, "receipt_id")


def test_candidate_structure_preserves_unknown_cleanup_count_for_authority_gate():
    value = candidate()
    proof = replace(value.evidence.cleanup, active_process_count=None)
    changed = replace(value, evidence=replace(value.evidence, cleanup=proof))
    assert changed.evidence.cleanup.active_process_count is None
