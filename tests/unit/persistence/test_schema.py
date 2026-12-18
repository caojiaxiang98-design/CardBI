"""Schema and immutable persistence-boundary contract tests."""

from dataclasses import FrozenInstanceError
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import ForeignKeyConstraint, UniqueConstraint
from sqlalchemy.dialects.mysql import BINARY, DATETIME, DECIMAL, VARCHAR

from cardbi.contracts import BatchIdentity
from cardbi.ingestion.card_order2.input_version import InputVersionCandidate
from cardbi.persistence.models import (
    CommitDisposition,
    InputCommitCommand,
    InputCommitResult,
)
from cardbi.persistence.schema import metadata


EXPECTED_TABLES = {
    "ingestion_batch",
    "ingestion_attempt",
    "ods_card_order_version",
    "ods_card_order_conflict_version",
    "ods_card_order_current",
    "ingestion_row_finding",
    "input_version",
    "input_version_member",
    "ingestion_checkpoint",
}


def _candidate(*, batch: BatchIdentity, run_id: str, raw_sha256: str) -> InputVersionCandidate:
    return InputVersionCandidate(
        input_version_id="a" * 64,
        batch_identity=batch,
        run_id=run_id,
        raw_sha256=raw_sha256,
        schema_version="card_order2.v1",
        parser_version="card_order2.parser.v2",
        dedup_version="card_order2.dedup.v1",
        accepted_content_sha256="b" * 64,
        raw_count=3,
        parsed_count=3,
        accepted_count=2,
        duplicate_count=1,
        conflict_count=0,
        quarantined_count=0,
    )


def test_schema_preserves_all_round_1b_tables_and_mysql_types() -> None:
    assert EXPECTED_TABLES <= set(metadata.tables)
    amount = metadata.tables["ods_card_order_version"].c.amount.type
    assert isinstance(amount, DECIMAL)
    assert (amount.precision, amount.scale) == (65, 2)


def test_schema_uses_binary_digests_and_microsecond_utc_storage() -> None:
    version = metadata.tables["ods_card_order_version"]
    assert isinstance(version.c.candidate_key_digest.type, BINARY)
    assert version.c.candidate_key_digest.type.length == 32
    assert isinstance(version.c.canonical_digest.type, BINARY)
    assert version.c.canonical_digest.type.length == 32
    assert isinstance(version.c.transaction_time_utc.type, DATETIME)
    assert version.c.transaction_time_utc.type.fsp == 6


def test_schema_uses_binary_collated_source_identities() -> None:
    source_resource_id = metadata.tables["ingestion_batch"].c.source_resource_id.type
    assert isinstance(source_resource_id, VARCHAR)
    assert source_resource_id.collation == "utf8mb4_0900_bin"


def test_schema_contains_no_plain_trace_or_prohibited_columns() -> None:
    names = {column.name for table in metadata.tables.values() for column in table.columns}
    assert not names & {
        "system_trace_no",
        "system_reference_no",
        "third_party_order_no",
        "authorization_code",
        "pan",
        "raw_values",
    }


def test_schema_fences_conflict_versions_from_current_and_membership() -> None:
    foreign_key_targets = {
        foreign_key.target_fullname
        for table in (
            metadata.tables["ods_card_order_current"],
            metadata.tables["input_version_member"],
        )
        for foreign_key in table.foreign_keys
    }
    assert all("ods_card_order_conflict_version" not in target for target in foreign_key_targets)
    assert "ods_card_order_version.row_version_id" in foreign_key_targets


def test_schema_has_closed_status_checks_and_required_identity_constraints() -> None:
    batch = metadata.tables["ingestion_batch"]
    attempt = metadata.tables["ingestion_attempt"]
    checkpoint = metadata.tables["ingestion_checkpoint"]
    assert any(constraint.name == "uq_ingestion_batch_identity" for constraint in batch.constraints)
    assert any(
        constraint.name == "uq_ingestion_attempt_identity" for constraint in attempt.constraints
    )
    assert any(
        constraint.name == "uq_ingestion_checkpoint_identity"
        for constraint in checkpoint.constraints
    )
    assert any(
        constraint.name == "ck_ingestion_attempt_status" for constraint in attempt.constraints
    )


def _foreign_key_pairs(table_name: str) -> set[tuple[tuple[str, ...], tuple[str, ...]]]:
    table = metadata.tables[table_name]
    return {
        (
            tuple(element.parent.name for element in constraint.elements),
            tuple(element.target_fullname for element in constraint.elements),
        )
        for constraint in table.constraints
        if isinstance(constraint, ForeignKeyConstraint)
    }


def _unique_column_sets(table_name: str) -> set[tuple[str, ...]]:
    return {
        tuple(column.name for column in constraint.columns)
        for constraint in metadata.tables[table_name].constraints
        if isinstance(constraint, UniqueConstraint)
    }


def test_input_version_is_bound_to_the_exact_attempt_identity() -> None:
    assert (
        ("batch_id", "run_id", "attempt_number"),
        (
            "ingestion_attempt.batch_id",
            "ingestion_attempt.run_id",
            "ingestion_attempt.attempt_number",
        ),
    ) in _foreign_key_pairs("input_version")
    assert ("batch_id", "run_id", "attempt_number") in _unique_column_sets("ingestion_attempt")


def test_committed_input_version_cannot_belong_to_a_different_attempt() -> None:
    assert (
        ("batch_id", "run_id", "attempt_number", "committed_input_version_id"),
        (
            "input_version.batch_id",
            "input_version.run_id",
            "input_version.attempt_number",
            "input_version.input_version_id",
        ),
    ) in _foreign_key_pairs("ingestion_attempt")
    assert ("batch_id", "run_id", "attempt_number", "input_version_id") in _unique_column_sets(
        "input_version"
    )


def test_current_pointer_matches_the_referenced_candidate_key_digest() -> None:
    assert (
        ("candidate_key_digest", "row_version_id"),
        (
            "ods_card_order_version.candidate_key_digest",
            "ods_card_order_version.row_version_id",
        ),
    ) in _foreign_key_pairs("ods_card_order_current")
    assert ("candidate_key_digest", "row_version_id") in _unique_column_sets(
        "ods_card_order_version"
    )


def test_input_commit_command_binds_candidate_to_attempt_and_redacts_repr() -> None:
    batch = BatchIdentity("source-001", "institution-001", date(2026, 9, 23))
    raw_sha256 = "c" * 64
    candidate = _candidate(batch=batch, run_id="run-001", raw_sha256=raw_sha256)

    command = InputCommitCommand(
        batch_identity=batch,
        run_id="run-001",
        attempt_number=1,
        candidate=candidate,
        raw_size_bytes=123,
        raw_sha256=raw_sha256,
        raw_count=3,
        parsed_count=3,
        accepted_count=2,
        duplicate_count=1,
        conflict_count=0,
        quarantined_count=0,
        started_at=datetime(2026, 9, 23, tzinfo=timezone.utc),
        finished_at=datetime(2026, 9, 23, 0, 1, tzinfo=timezone.utc),
        source_alias="source",
        institution_alias="institution",
    )

    assert command.candidate is candidate
    assert raw_sha256 not in repr(command)
    assert candidate.input_version_id not in repr(command)
    assert "raw_count=3" in repr(command)
    assert "parsed_count=3" in repr(command)
    assert "accepted_count=2" in repr(command)
    with pytest.raises(FrozenInstanceError):
        command.run_id = "another-run"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("batch_identity", BatchIdentity("other-source", "institution-001", date(2026, 9, 23))),
        ("run_id", "different-run"),
        ("raw_sha256", "d" * 64),
    ],
)
def test_input_commit_command_rejects_mismatched_candidate_identity(
    field: str, value: object
) -> None:
    batch = BatchIdentity("source-001", "institution-001", date(2026, 9, 23))
    candidate = _candidate(batch=batch, run_id="run-001", raw_sha256="c" * 64)
    values: dict[str, object] = {
        "batch_identity": batch,
        "run_id": "run-001",
        "attempt_number": 1,
        "candidate": candidate,
        "raw_size_bytes": 123,
        "raw_sha256": "c" * 64,
        "raw_count": 3,
        "parsed_count": 3,
        "accepted_count": 2,
        "duplicate_count": 1,
        "conflict_count": 0,
        "quarantined_count": 0,
        "started_at": datetime(2026, 9, 23, tzinfo=timezone.utc),
        "finished_at": datetime(2026, 9, 23, 0, 1, tzinfo=timezone.utc),
        "source_alias": "source",
        "institution_alias": "institution",
    }
    values[field] = value

    with pytest.raises(ValueError, match="input commit command is invalid"):
        InputCommitCommand(**values)  # type: ignore[arg-type]


def test_input_commit_result_exposes_only_safe_commit_outcome() -> None:
    result = InputCommitResult(
        disposition=CommitDisposition.COMMITTED,
        input_version_id="a" * 64,
        raw_count=3,
        parsed_count=3,
        accepted_count=2,
        duplicate_count=1,
        conflict_count=0,
        quarantined_count=0,
        checkpoint_business_date=date(2026, 9, 23),
    )

    assert result.disposition is CommitDisposition.COMMITTED
    assert "a" * 64 not in repr(result)
    with pytest.raises(FrozenInstanceError):
        result.raw_count = 0  # type: ignore[misc]
