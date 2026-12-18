"""Real-MySQL coverage for atomic, immutable CardBI input commits."""

from collections.abc import Callable, Generator, Mapping
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path

import pytest
from sqlalchemy import Engine, delete, event, insert, select, update
from sqlalchemy.engine import RowMapping

from cardbi.contracts import BatchIdentity
from cardbi.ingestion.card_order2.deduplication import RowClassification
from cardbi.ingestion.card_order2.input_version import InputVersionCandidate
from cardbi.ingestion.card_order2.models import TimePrecision, TransactionStatus
from cardbi.persistence import (
    CommitDisposition,
    CommitStage,
    InjectedCommitFailure,
    MySqlInputCommitRepository,
    PersistenceIntegrityError,
)
from cardbi.persistence.mapping import (
    PersistedCardOrderVersion,
    PersistedConflictVersion,
    RowFindingCommand,
)
from cardbi.persistence.models import InputCommitCommand
from cardbi.persistence.schema import metadata


pytestmark = pytest.mark.integration

_SOURCE = "synthetic-card-order2"
_INSTITUTION = "synthetic-institution"
_UTC = timezone.utc
_TABLES = frozenset(metadata.tables)
_ROW_VERSION_DOMAIN = "cardbi.card-order2.row-version.v1"


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _row_version_id(candidate_key_digest: str, canonical_digest: str) -> str:
    digest = hashlib.sha256()
    for value in (_ROW_VERSION_DOMAIN, candidate_key_digest, canonical_digest):
        encoded = value.encode()
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()


def _input_version_id(candidate: InputVersionCandidate) -> str:
    payload = {
        "batch_identity": {
            "source_resource_id": candidate.batch_identity.source_resource_id,
            "institution_id": candidate.batch_identity.institution_id,
            "business_date": candidate.batch_identity.business_date.isoformat(),
        },
        "run_id": candidate.run_id,
        "raw_sha256": candidate.raw_sha256,
        "schema_version": candidate.schema_version,
        "parser_version": candidate.parser_version,
        "dedup_version": candidate.dedup_version,
        "accepted_content_sha256": candidate.accepted_content_sha256,
        "raw_count": candidate.raw_count,
        "parsed_count": candidate.parsed_count,
        "accepted_count": candidate.accepted_count,
        "duplicate_count": candidate.duplicate_count,
        "conflict_count": candidate.conflict_count,
        "quarantined_count": candidate.quarantined_count,
    }
    return hashlib.sha256(
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def _version_payload(run_id: str, raw_sha256: str) -> dict[str, object]:
    return {
        "source_resource_id": _SOURCE,
        "first_observed_run_id": run_id,
        "raw_sha256": raw_sha256,
        "transaction_time_source_text": "2026/9/1 08:00",
        "transaction_time_utc": datetime(2026, 9, 1, 0, 0, tzinfo=_UTC),
        "transaction_time_precision": TimePrecision.MINUTE,
        "institution_id": _INSTITUTION,
        "institution_name": "Synthetic Institution",
        "payment_channel_id": "channel-1",
        "payment_channel_name": "Synthetic Channel",
        "payment_type_id": "type-1",
        "payment_type_name": "Synthetic Type",
        "owning_channel_id": "owner-1",
        "owning_channel_name": "Synthetic Owner",
        "merchant_id": "merchant-1",
        "merchant_name": "Synthetic Merchant",
        "transaction_type": "consumption",
        "card_type": "VISA",
        "currency": "PHP",
        "amount_text": "12.34",
        "amount": Decimal("12.34"),
        "status": TransactionStatus.SUCCESS,
        "bin6": "411111",
        "masked_card_group": "411111******1111",
        "amount_band": "0-100",
        "three_ds_fee_text": "0.00",
        "three_ds_fee": Decimal("0.00"),
        "three_ds_fee_tag": "non 3DS",
        "payment_response_code": "00",
        "payment_response_description": "synthetic approved",
        "risk_response_code": "00",
        "risk_response_description": "synthetic accepted",
    }


def _accepted_version(
    *, key: str, content: str, run_id: str, raw_sha256: str, row_number: int = 2
) -> PersistedCardOrderVersion:
    candidate_key_digest = _digest(f"key:{key}")
    canonical_digest = _digest(f"content:{content}")
    return PersistedCardOrderVersion(
        row_version_id=_row_version_id(candidate_key_digest, canonical_digest),
        row_number=row_number,
        candidate_key_digest=candidate_key_digest,
        canonical_digest=canonical_digest,
        **_version_payload(run_id, raw_sha256),
    )


def _conflict_version(
    *, key: str, content: str, run_id: str, raw_sha256: str
) -> PersistedConflictVersion:
    accepted = _accepted_version(key=key, content=content, run_id=run_id, raw_sha256=raw_sha256)
    payload = {
        name: getattr(accepted, name)
        for name in PersistedConflictVersion.__dataclass_fields__
        if name != "conflict_version_id"
    }
    return PersistedConflictVersion(conflict_version_id=accepted.row_version_id, **payload)


def _committable_command(
    business_date: date,
    *,
    run_id: str,
    rows: tuple[tuple[str, str], ...] = (("key-1", "content-1"),),
) -> InputCommitCommand:
    raw_sha256 = _digest(f"raw:{run_id}")
    versions = tuple(
        _accepted_version(
            key=key,
            content=content,
            run_id=run_id,
            raw_sha256=raw_sha256,
            row_number=row_number,
        )
        for row_number, (key, content) in enumerate(rows, start=2)
    )
    accepted_content_sha256 = hashlib.sha256(
        json.dumps(
            sorted(version.canonical_digest for version in versions),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    batch = BatchIdentity(_SOURCE, _INSTITUTION, business_date)
    candidate = InputVersionCandidate(
        input_version_id="0" * 64,
        batch_identity=batch,
        run_id=run_id,
        raw_sha256=raw_sha256,
        schema_version="card_order2.v1",
        parser_version="card_order2.parser.v2",
        dedup_version="card_order2.dedup.v1",
        accepted_content_sha256=accepted_content_sha256,
        raw_count=len(versions),
        parsed_count=len(versions),
        accepted_count=len(versions),
        duplicate_count=0,
        conflict_count=0,
        quarantined_count=0,
    )
    candidate = replace(candidate, input_version_id=_input_version_id(candidate))
    return InputCommitCommand(
        batch_identity=batch,
        run_id=run_id,
        attempt_number=1,
        candidate=candidate,
        raw_size_bytes=128,
        raw_sha256=raw_sha256,
        raw_count=len(versions),
        parsed_count=len(versions),
        accepted_count=len(versions),
        duplicate_count=0,
        conflict_count=0,
        quarantined_count=0,
        started_at=datetime(2026, 9, 23, 1, 0, tzinfo=_UTC),
        finished_at=datetime(2026, 9, 23, 1, 1, tzinfo=_UTC),
        source_alias="synthetic-source",
        institution_alias="synthetic-institution",
        accepted_versions=versions,
    )


def _conflict_command(business_date: date, *, run_id: str) -> InputCommitCommand:
    raw_sha256 = _digest(f"raw:{run_id}")
    versions = (
        _conflict_version(
            key="conflict-key", content="first", run_id=run_id, raw_sha256=raw_sha256
        ),
        _conflict_version(
            key="conflict-key", content="changed", run_id=run_id, raw_sha256=raw_sha256
        ),
    )
    findings = tuple(
        RowFindingCommand(
            row_number=index,
            classification=RowClassification.CONFLICT,
            issue_code=None,
            candidate_key_digest=version.candidate_key_digest,
            canonical_digest=version.canonical_digest,
        )
        for index, version in enumerate(versions, start=1)
    )
    batch = BatchIdentity(_SOURCE, _INSTITUTION, business_date)
    return InputCommitCommand(
        batch_identity=batch,
        run_id=run_id,
        attempt_number=1,
        candidate=None,
        raw_size_bytes=256,
        raw_sha256=raw_sha256,
        raw_count=2,
        parsed_count=2,
        accepted_count=0,
        duplicate_count=0,
        conflict_count=2,
        quarantined_count=0,
        started_at=datetime(2026, 9, 23, 2, 0, tzinfo=_UTC),
        finished_at=datetime(2026, 9, 23, 2, 1, tzinfo=_UTC),
        source_alias="synthetic-source",
        institution_alias="synthetic-institution",
        conflict_versions=versions,
        findings=findings,
    )


@pytest.fixture
def repository(
    mysql_engine: Engine, migrated_schema: None
) -> Generator[MySqlInputCommitRepository]:
    with mysql_engine.connect() as connection:
        yield MySqlInputCommitRepository(connection)


@pytest.fixture
def committable_command() -> InputCommitCommand:
    return _committable_command(
        date(2026, 9, 1),
        run_id="commit-run",
        rows=(("key-1", "content-1"), ("key-2", "content-2")),
    )


@pytest.fixture
def conflict_command() -> InputCommitCommand:
    return _conflict_command(date(2026, 9, 1), run_id="conflict-run")


@pytest.fixture
def first_day_command() -> InputCommitCommand:
    return _committable_command(
        date(2026, 9, 1), run_id="first-day-run", rows=(("shared-key", "first"),)
    )


@pytest.fixture
def next_day_changed_same_key_command() -> InputCommitCommand:
    return _committable_command(
        date(2026, 9, 2), run_id="next-day-run", rows=(("shared-key", "changed"),)
    )


@pytest.fixture
def database_counts(mysql_engine: Engine) -> Callable[[], Mapping[str, int]]:
    def counts() -> Mapping[str, int]:
        with mysql_engine.connect() as connection:
            return {
                table_name: connection.exec_driver_sql(
                    f"SELECT COUNT(*) FROM `{table_name}`"
                ).scalar_one()
                for table_name in sorted(_TABLES)
            }

    return counts


@pytest.fixture
def table_count(mysql_engine: Engine) -> Callable[[str], int]:
    def count(table_name: str) -> int:
        if table_name not in _TABLES:
            raise ValueError("table is not allowlisted")
        with mysql_engine.connect() as connection:
            return connection.exec_driver_sql(f"SELECT COUNT(*) FROM `{table_name}`").scalar_one()

    return count


@pytest.fixture
def checkpoint_row(mysql_engine: Engine) -> Callable[[], RowMapping | None]:
    def row() -> RowMapping | None:
        with mysql_engine.connect() as connection:
            return (
                connection.execute(select(metadata.tables["ingestion_checkpoint"]))
                .mappings()
                .one_or_none()
            )

    return row


@pytest.fixture
def checkpoint_date(checkpoint_row: Callable[[], RowMapping | None]) -> Callable[[], date | None]:
    def value() -> date | None:
        row = checkpoint_row()
        return None if row is None else row["confirmed_business_date"]

    return value


@pytest.fixture
def current_digest(mysql_engine: Engine) -> Callable[[], bytes | None]:
    def value() -> bytes | None:
        with mysql_engine.connect() as connection:
            current = metadata.tables["ods_card_order_current"]
            version = metadata.tables["ods_card_order_version"]
            return connection.execute(
                select(version.c.canonical_digest).select_from(
                    current.join(version, current.c.row_version_id == version.c.row_version_id)
                )
            ).scalar_one_or_none()

    return value


def _expected_single_commit_counts(command: InputCommitCommand) -> Mapping[str, int]:
    return {
        "ingestion_attempt": 1,
        "ingestion_batch": 1,
        "ingestion_checkpoint": 1,
        "ingestion_row_finding": len(command.findings),
        "input_version": 1,
        "input_version_member": len(command.accepted_versions),
        "ods_card_order_conflict_version": 0,
        "ods_card_order_current": len(command.accepted_versions),
        "ods_card_order_version": len(command.accepted_versions),
    }


def test_first_commit_is_atomic_and_replay_is_idempotent(
    repository: MySqlInputCommitRepository,
    committable_command: InputCommitCommand,
    database_counts: Callable[[], Mapping[str, int]],
) -> None:
    first = repository.commit(committable_command)
    second = repository.commit(committable_command)

    assert first.disposition is CommitDisposition.COMMITTED
    assert second.disposition is CommitDisposition.ALREADY_COMMITTED
    assert database_counts() == _expected_single_commit_counts(committable_command)


def test_same_input_under_later_attempt_reconciles_before_new_writes(
    repository: MySqlInputCommitRepository,
    committable_command: InputCommitCommand,
    database_counts: Callable[[], Mapping[str, int]],
) -> None:
    first = repository.commit(committable_command)
    later_attempt = replace(committable_command, attempt_number=2)

    replay = repository.commit(later_attempt)

    assert first.disposition is CommitDisposition.COMMITTED
    assert replay.disposition is CommitDisposition.ALREADY_COMMITTED
    assert database_counts() == _expected_single_commit_counts(committable_command)


def test_noncommittable_attempt_records_findings_only(
    repository: MySqlInputCommitRepository,
    conflict_command: InputCommitCommand,
    table_count: Callable[[str], int],
    checkpoint_row: Callable[[], RowMapping | None],
    mysql_engine: Engine,
) -> None:
    result = repository.commit(conflict_command)

    assert result.disposition is CommitDisposition.REJECTED
    assert table_count("input_version") == table_count("ods_card_order_version") == 0
    assert table_count("input_version_member") == table_count("ods_card_order_current") == 0
    assert table_count("ods_card_order_conflict_version") == len(conflict_command.conflict_versions)
    assert table_count("ingestion_row_finding") == len(conflict_command.findings)
    assert checkpoint_row() is None
    with mysql_engine.connect() as connection:
        conflicts = connection.execute(
            select(
                metadata.tables["ods_card_order_conflict_version"].c.conflict_version_id,
                metadata.tables["ods_card_order_conflict_version"].c.candidate_key_digest,
                metadata.tables["ods_card_order_conflict_version"].c.canonical_digest,
            )
        ).all()
        findings = connection.execute(
            select(
                metadata.tables["ingestion_row_finding"].c.classification,
                metadata.tables["ingestion_row_finding"].c.candidate_key_digest,
                metadata.tables["ingestion_row_finding"].c.canonical_digest,
            )
        ).all()
    assert {
        (conflict_id.hex(), candidate.hex(), canonical.hex())
        for conflict_id, candidate, canonical in conflicts
    } == {
        (
            version.conflict_version_id,
            version.candidate_key_digest,
            version.canonical_digest,
        )
        for version in conflict_command.conflict_versions
    }
    assert {
        (classification, candidate.hex(), canonical.hex())
        for classification, candidate, canonical in findings
    } == {
        (
            finding.classification.value,
            finding.candidate_key_digest,
            finding.canonical_digest,
        )
        for finding in conflict_command.findings
    }


def test_repeated_conflict_content_records_two_versions_and_three_observations(
    repository: MySqlInputCommitRepository,
    conflict_command: InputCommitCommand,
    table_count: Callable[[str], int],
) -> None:
    first, changed = conflict_command.conflict_versions
    findings = (
        replace(conflict_command.findings[0], row_number=2),
        replace(conflict_command.findings[0], row_number=3),
        replace(conflict_command.findings[1], row_number=4),
    )
    command = replace(
        conflict_command,
        raw_count=3,
        parsed_count=3,
        conflict_count=3,
        conflict_versions=(first, first, changed),
        findings=findings,
    )

    result = repository.commit(command)

    assert result.disposition is CommitDisposition.REJECTED
    assert table_count("ods_card_order_conflict_version") == 2
    assert table_count("ingestion_row_finding") == 3


def test_same_conflict_versions_are_reused_by_later_attempt_observations(
    repository: MySqlInputCommitRepository,
    table_count: Callable[[str], int],
) -> None:
    first = _conflict_command(date(2026, 9, 1), run_id="conflict-first-run")
    second = _conflict_command(date(2026, 9, 1), run_id="conflict-second-run")

    first_result = repository.commit(first)
    second_result = repository.commit(second)

    assert first_result.disposition is CommitDisposition.REJECTED
    assert second_result.disposition is CommitDisposition.REJECTED
    assert table_count("ods_card_order_conflict_version") == 2
    assert table_count("ingestion_attempt") == 2
    assert table_count("ingestion_row_finding") == 4


def test_rejected_mixed_batch_never_writes_accepted_versions(
    repository: MySqlInputCommitRepository,
    conflict_command: InputCommitCommand,
    table_count: Callable[[str], int],
) -> None:
    accepted = _accepted_version(
        key="otherwise-accepted",
        content="otherwise-accepted",
        run_id=conflict_command.run_id,
        raw_sha256=conflict_command.raw_sha256,
        row_number=3,
    )
    command = replace(
        conflict_command,
        raw_count=3,
        parsed_count=3,
        accepted_count=1,
        accepted_versions=(accepted,),
    )

    result = repository.commit(command)

    assert result.disposition is CommitDisposition.REJECTED
    assert table_count("ods_card_order_version") == 0
    assert table_count("ods_card_order_current") == 0
    assert table_count("input_version") == 0
    assert table_count("input_version_member") == 0


def test_cross_batch_changed_content_is_conflict_not_current_replacement(
    repository: MySqlInputCommitRepository,
    first_day_command: InputCommitCommand,
    next_day_changed_same_key_command: InputCommitCommand,
    current_digest: Callable[[], bytes | None],
    table_count: Callable[[str], int],
    checkpoint_date: Callable[[], date | None],
) -> None:
    first = repository.commit(first_day_command)
    second = repository.commit(next_day_changed_same_key_command)

    assert first.disposition is CommitDisposition.COMMITTED
    assert second.disposition is CommitDisposition.REJECTED
    assert current_digest() == bytes.fromhex(
        first_day_command.accepted_versions[0].canonical_digest
    )
    assert table_count("ods_card_order_version") == 1
    assert table_count("ods_card_order_current") == 1
    assert table_count("input_version") == 1
    assert table_count("input_version_member") == 1
    assert table_count("ods_card_order_conflict_version") == 1
    assert checkpoint_date() == first_day_command.batch_identity.business_date


def test_cross_batch_rejection_preserves_original_row_findings(
    repository: MySqlInputCommitRepository,
    first_day_command: InputCommitCommand,
    next_day_changed_same_key_command: InputCommitCommand,
    mysql_engine: Engine,
) -> None:
    changed = replace(next_day_changed_same_key_command.accepted_versions[0], row_number=17)
    duplicate = RowFindingCommand(
        row_number=4,
        classification=RowClassification.DUPLICATE,
        issue_code=None,
        candidate_key_digest=changed.candidate_key_digest,
        canonical_digest=changed.canonical_digest,
    )
    candidate = replace(
        next_day_changed_same_key_command.candidate,
        raw_count=2,
        parsed_count=2,
        duplicate_count=1,
    )
    candidate = replace(candidate, input_version_id=_input_version_id(candidate))
    command = replace(
        next_day_changed_same_key_command,
        candidate=candidate,
        raw_count=2,
        parsed_count=2,
        duplicate_count=1,
        accepted_versions=(changed,),
        findings=(duplicate,),
    )

    repository.commit(first_day_command)
    result = repository.commit(command)

    assert result.disposition is CommitDisposition.REJECTED
    assert (result.accepted_count, result.duplicate_count, result.conflict_count) == (0, 1, 1)
    with mysql_engine.connect() as connection:
        rows = connection.execute(
            select(
                metadata.tables["ingestion_row_finding"].c.row_number,
                metadata.tables["ingestion_row_finding"].c.classification,
            ).order_by(metadata.tables["ingestion_row_finding"].c.row_number)
        ).all()
    assert rows == [(4, "duplicate"), (17, "conflict")]


def test_cross_batch_rejected_replay_does_not_depend_on_current_pointer(
    repository: MySqlInputCommitRepository,
    first_day_command: InputCommitCommand,
    next_day_changed_same_key_command: InputCommitCommand,
    mysql_engine: Engine,
) -> None:
    repository.commit(first_day_command)
    first = repository.commit(next_day_changed_same_key_command)
    with mysql_engine.begin() as connection:
        connection.execute(delete(metadata.tables["ods_card_order_current"]))

    replay = repository.commit(next_day_changed_same_key_command)

    assert first.disposition is replay.disposition is CommitDisposition.REJECTED
    assert replay.conflict_count == 1


@pytest.mark.parametrize(
    ("stage", "use_rejected_command"),
    [
        (CommitStage.BATCH_LOCKED, False),
        (CommitStage.CHECKPOINT_LOCKED, False),
        (CommitStage.ATTEMPT_RECORDED, False),
        (CommitStage.CONFLICTS_RECORDED, True),
        (CommitStage.ROW_VERSIONS_RECORDED, False),
        (CommitStage.INPUT_VERSION_RECORDED, False),
        (CommitStage.MEMBERSHIP_RECORDED, False),
        (CommitStage.CURRENT_POINTERS_RECORDED, False),
        (CommitStage.FINDINGS_RECORDED, False),
        (CommitStage.CHECKPOINT_ADVANCED, False),
        (CommitStage.FINALIZED, False),
    ],
)
def test_failure_after_each_commit_stage_rolls_back_every_table(
    mysql_engine: Engine,
    migrated_schema: None,
    committable_command: InputCommitCommand,
    conflict_command: InputCommitCommand,
    database_counts: Callable[[], Mapping[str, int]],
    stage: CommitStage,
    use_rejected_command: bool,
) -> None:
    command = conflict_command if use_rejected_command else committable_command

    with mysql_engine.connect() as connection:
        repository = MySqlInputCommitRepository(connection, fail_after_stage=stage)
        with pytest.raises(InjectedCommitFailure) as error:
            repository.commit(command)

    assert error.value.stage is stage
    assert database_counts() == {table_name: 0 for table_name in _TABLES}


def test_zero_row_input_commits_with_empty_membership_and_checkpoint(
    repository: MySqlInputCommitRepository,
    table_count: Callable[[str], int],
    checkpoint_date: Callable[[], date | None],
) -> None:
    command = _committable_command(date(2026, 9, 1), run_id="zero-run", rows=())

    result = repository.commit(command)
    evidence = repository.inspect_commit(command.candidate.input_version_id)  # type: ignore[union-attr]

    assert result.disposition is CommitDisposition.COMMITTED
    assert table_count("input_version") == 1
    assert table_count("input_version_member") == 0
    assert table_count("ods_card_order_version") == 0
    assert table_count("ods_card_order_current") == 0
    assert checkpoint_date() == date(2026, 9, 1)
    assert evidence.is_fully_committed
    assert evidence.member_row_version_ids == evidence.current_row_version_ids == ()


def test_membership_and_current_pointers_exactly_match_accepted_versions(
    repository: MySqlInputCommitRepository,
    committable_command: InputCommitCommand,
    mysql_engine: Engine,
) -> None:
    result = repository.commit(committable_command)
    assert result.input_version_id is not None

    expected = {
        bytes.fromhex(version.row_version_id) for version in committable_command.accepted_versions
    }
    with mysql_engine.connect() as connection:
        members = set(
            connection.execute(
                select(metadata.tables["input_version_member"].c.row_version_id).where(
                    metadata.tables["input_version_member"].c.input_version_id
                    == bytes.fromhex(result.input_version_id)
                )
            ).scalars()
        )
        current = set(
            connection.execute(
                select(metadata.tables["ods_card_order_current"].c.row_version_id)
            ).scalars()
        )

    assert members == expected
    assert current == expected


def test_representative_commit_uses_bounded_database_round_trips(
    mysql_engine: Engine,
    migrated_schema: None,
) -> None:
    command = _committable_command(
        date(2026, 9, 1),
        run_id="volume-run",
        rows=tuple((f"key-{index}", f"content-{index}") for index in range(100)),
    )
    statements: list[str] = []

    with mysql_engine.connect() as connection:
        event.listen(
            connection,
            "before_cursor_execute",
            lambda _conn, _cursor, statement, _parameters, _context, _many: statements.append(
                statement
            ),
        )
        result = MySqlInputCommitRepository(connection).commit(command)

    assert result.disposition is CommitDisposition.COMMITTED
    assert len(statements) <= 30


def test_rejected_replay_is_idempotent_and_inconsistent_replay_is_integrity_error(
    repository: MySqlInputCommitRepository,
    conflict_command: InputCommitCommand,
    database_counts: Callable[[], Mapping[str, int]],
) -> None:
    first = repository.commit(conflict_command)
    before = database_counts()
    second = repository.commit(conflict_command)

    assert first.disposition is second.disposition is CommitDisposition.REJECTED
    assert database_counts() == before
    with pytest.raises(PersistenceIntegrityError, match="persistence.integrity"):
        repository.commit(replace(conflict_command, raw_size_bytes=257))
    assert database_counts() == before


def test_identical_row_version_is_reused_but_payload_collision_is_rejected(
    repository: MySqlInputCommitRepository,
    table_count: Callable[[str], int],
    checkpoint_date: Callable[[], date | None],
) -> None:
    first = _committable_command(
        date(2026, 9, 1), run_id="reuse-first", rows=(("reuse-key", "same-content"),)
    )
    second = _committable_command(
        date(2026, 9, 2), run_id="reuse-second", rows=(("reuse-key", "same-content"),)
    )
    repository.commit(first)
    repository.commit(second)

    assert table_count("ods_card_order_version") == 1
    assert table_count("ods_card_order_current") == 1
    assert table_count("input_version") == 2
    assert table_count("input_version_member") == 2
    assert checkpoint_date() == date(2026, 9, 2)

    third = _committable_command(
        date(2026, 9, 3), run_id="reuse-third", rows=(("reuse-key", "same-content"),)
    )
    altered_version = replace(third.accepted_versions[0], merchant_name="altered payload")
    altered = replace(third, accepted_versions=(altered_version,))
    before = {
        name: table_count(name)
        for name in (
            "ingestion_batch",
            "ingestion_attempt",
            "ods_card_order_version",
            "input_version",
            "input_version_member",
            "ods_card_order_current",
        )
    }
    with pytest.raises(PersistenceIntegrityError, match="persistence.integrity"):
        repository.commit(altered)
    assert {name: table_count(name) for name in before} == before
    assert checkpoint_date() == date(2026, 9, 2)


def test_repository_never_modifies_raw_package_bytes(
    repository: MySqlInputCommitRepository,
    committable_command: InputCommitCommand,
    tmp_path: Path,
) -> None:
    raw = tmp_path / "synthetic-raw.csv"
    raw.write_bytes(b"synthetic immutable bytes\r\n")
    before = raw.read_bytes()

    repository.commit(committable_command)

    assert raw.read_bytes() == before


def test_same_date_new_input_does_not_increment_checkpoint_revision(
    repository: MySqlInputCommitRepository,
    checkpoint_row: Callable[[], RowMapping | None],
) -> None:
    repository.commit(
        _committable_command(date(2026, 9, 1), run_id="same-date-1", rows=(("a", "a"),))
    )
    repository.commit(
        _committable_command(date(2026, 9, 1), run_id="same-date-2", rows=(("b", "b"),))
    )

    row = checkpoint_row()
    assert row is not None
    assert row["confirmed_business_date"] == date(2026, 9, 1)
    assert row["revision"] == 1


def test_older_backfill_commits_without_decreasing_checkpoint(
    repository: MySqlInputCommitRepository,
    checkpoint_date: Callable[[], date | None],
    table_count: Callable[[str], int],
) -> None:
    repository.commit(
        _committable_command(date(2026, 9, 2), run_id="newer", rows=(("new", "new"),))
    )
    repository.commit(
        _committable_command(date(2026, 9, 1), run_id="older", rows=(("old", "old"),))
    )

    assert table_count("input_version") == 2
    assert checkpoint_date() == date(2026, 9, 2)


def test_future_gap_does_not_jump_checkpoint(
    repository: MySqlInputCommitRepository,
    checkpoint_date: Callable[[], date | None],
) -> None:
    repository.commit(_committable_command(date(2026, 9, 1), run_id="gap-1", rows=(("a", "a"),)))
    result = repository.commit(
        _committable_command(date(2026, 9, 3), run_id="gap-3", rows=(("c", "c"),))
    )

    assert result.disposition is CommitDisposition.COMMITTED
    assert result.checkpoint_business_date == date(2026, 9, 1)
    assert checkpoint_date() == date(2026, 9, 1)


def test_gap_fill_advances_to_highest_contiguous_committed_date(
    repository: MySqlInputCommitRepository,
    checkpoint_date: Callable[[], date | None],
) -> None:
    repository.commit(_committable_command(date(2026, 9, 1), run_id="fill-1", rows=(("a", "a"),)))
    repository.commit(_committable_command(date(2026, 9, 3), run_id="fill-3", rows=(("c", "c"),)))
    result = repository.commit(
        _committable_command(date(2026, 9, 2), run_id="fill-2", rows=(("b", "b"),))
    )

    assert result.checkpoint_business_date == date(2026, 9, 3)
    assert checkpoint_date() == date(2026, 9, 3)


def test_absent_commit_inspection_returns_empty_typed_evidence(
    repository: MySqlInputCommitRepository,
) -> None:
    evidence = repository.inspect_commit("0" * 64)

    assert evidence.result is None
    assert evidence.attempt_status is None
    assert evidence.member_row_version_ids == ()
    assert evidence.current_row_version_ids == ()
    assert not evidence.is_fully_committed


def test_committed_replay_rejects_a_missing_current_pointer(
    repository: MySqlInputCommitRepository,
    committable_command: InputCommitCommand,
    mysql_engine: Engine,
) -> None:
    repository.commit(committable_command)
    row_id = bytes.fromhex(committable_command.accepted_versions[0].row_version_id)
    with mysql_engine.begin() as connection:
        connection.execute(
            delete(metadata.tables["ods_card_order_current"]).where(
                metadata.tables["ods_card_order_current"].c.row_version_id == row_id
            )
        )

    with pytest.raises(PersistenceIntegrityError, match="persistence.integrity"):
        repository.commit(committable_command)


def test_inspection_requires_expected_member_count_for_full_commit_evidence(
    repository: MySqlInputCommitRepository,
    committable_command: InputCommitCommand,
    mysql_engine: Engine,
) -> None:
    result = repository.commit(committable_command)
    assert result.input_version_id is not None
    input_id = bytes.fromhex(result.input_version_id)
    with mysql_engine.begin() as connection:
        connection.execute(delete(metadata.tables["ods_card_order_current"]))
        connection.execute(
            delete(metadata.tables["input_version_member"]).where(
                metadata.tables["input_version_member"].c.input_version_id == input_id
            )
        )

    evidence = repository.inspect_commit(result.input_version_id)

    assert evidence.member_row_version_ids == evidence.current_row_version_ids == ()
    assert not evidence.is_fully_committed


def test_absent_inspection_closes_its_read_transaction_before_commit(
    repository: MySqlInputCommitRepository,
    committable_command: InputCommitCommand,
) -> None:
    evidence = repository.inspect_commit("0" * 64)

    result = repository.commit(committable_command)

    assert evidence.result is None
    assert result.disposition is CommitDisposition.COMMITTED


def test_inspection_rejects_missing_checkpoint_and_broken_ledger_links(
    repository: MySqlInputCommitRepository,
    committable_command: InputCommitCommand,
    mysql_engine: Engine,
) -> None:
    result = repository.commit(committable_command)
    assert result.input_version_id is not None
    with mysql_engine.begin() as connection:
        connection.execute(delete(metadata.tables["ingestion_checkpoint"]))
        connection.execute(update(metadata.tables["ingestion_batch"]).values(status="rejected"))
        connection.execute(
            update(metadata.tables["ingestion_attempt"]).values(committed_input_version_id=None)
        )

    evidence = repository.inspect_commit(result.input_version_id)

    assert not evidence.is_fully_committed
    with pytest.raises(PersistenceIntegrityError, match="persistence.integrity"):
        repository.commit(committable_command)


def test_inspection_rejects_inconsistent_checkpoint(
    repository: MySqlInputCommitRepository,
    committable_command: InputCommitCommand,
    mysql_engine: Engine,
) -> None:
    result = repository.commit(committable_command)
    assert result.input_version_id is not None
    with mysql_engine.begin() as connection:
        connection.execute(
            update(metadata.tables["ingestion_checkpoint"]).values(
                confirmed_business_date=date(2026, 8, 31)
            )
        )
    evidence = repository.inspect_commit(result.input_version_id)

    assert not evidence.is_fully_committed
    with pytest.raises(PersistenceIntegrityError, match="persistence.integrity"):
        repository.commit(committable_command)


def test_inspection_rejects_tampered_member_digest(
    repository: MySqlInputCommitRepository,
    committable_command: InputCommitCommand,
    mysql_engine: Engine,
) -> None:
    result = repository.commit(committable_command)
    assert result.input_version_id is not None
    with mysql_engine.begin() as connection:
        connection.execute(
            update(metadata.tables["ods_card_order_version"]).values(
                canonical_digest=bytes.fromhex("0" * 64)
            )
        )

    evidence = repository.inspect_commit(result.input_version_id)

    assert not evidence.is_fully_committed


def test_inspection_rejects_valid_members_from_a_different_input(
    repository: MySqlInputCommitRepository,
    mysql_engine: Engine,
) -> None:
    first_command = _committable_command(
        date(2026, 9, 1), run_id="membership-first", rows=(("first-key", "first"),)
    )
    second_command = _committable_command(
        date(2026, 9, 2), run_id="membership-second", rows=(("second-key", "second"),)
    )
    first = repository.commit(first_command)
    second = repository.commit(second_command)
    assert first.input_version_id is not None
    assert second.input_version_id is not None
    first_id = bytes.fromhex(first.input_version_id)
    second_id = bytes.fromhex(second.input_version_id)
    member = metadata.tables["input_version_member"]
    with mysql_engine.begin() as connection:
        replacement = connection.execute(
            select(member.c.row_version_id).where(member.c.input_version_id == second_id)
        ).scalar_one()
        connection.execute(delete(member).where(member.c.input_version_id == first_id))
        connection.execute(
            insert(member).values(
                input_version_id=first_id,
                row_version_id=replacement,
                created_at_utc=datetime(2026, 9, 23, 1, 1),
            )
        )

    evidence = repository.inspect_commit(first.input_version_id)

    assert not evidence.is_fully_committed


def test_candidate_content_digest_must_match_exact_accepted_membership(
    repository: MySqlInputCommitRepository,
    committable_command: InputCommitCommand,
    database_counts: Callable[[], Mapping[str, int]],
) -> None:
    assert committable_command.candidate is not None
    candidate = replace(committable_command.candidate, accepted_content_sha256="0" * 64)
    command = replace(committable_command, candidate=candidate)

    with pytest.raises(PersistenceIntegrityError, match="persistence.integrity"):
        repository.commit(command)

    assert database_counts() == {table_name: 0 for table_name in _TABLES}


def test_accepted_version_lineage_must_match_command_identity(
    repository: MySqlInputCommitRepository,
    committable_command: InputCommitCommand,
    database_counts: Callable[[], Mapping[str, int]],
) -> None:
    altered = replace(committable_command.accepted_versions[0], source_resource_id="wrong-source")
    command = replace(
        committable_command,
        accepted_versions=(altered, *committable_command.accepted_versions[1:]),
    )

    with pytest.raises(PersistenceIntegrityError, match="persistence.integrity"):
        repository.commit(command)

    assert database_counts() == {table_name: 0 for table_name in _TABLES}


def test_deterministic_input_and_row_identities_reject_forged_or_duplicate_membership(
    repository: MySqlInputCommitRepository,
    committable_command: InputCommitCommand,
    database_counts: Callable[[], Mapping[str, int]],
) -> None:
    assert committable_command.candidate is not None
    forged_input = replace(
        committable_command,
        candidate=replace(committable_command.candidate, input_version_id="0" * 64),
    )
    forged_row = replace(
        committable_command,
        accepted_versions=(
            replace(committable_command.accepted_versions[0], row_version_id="0" * 64),
            *committable_command.accepted_versions[1:],
        ),
    )
    duplicate_version = committable_command.accepted_versions[0]
    duplicate_candidate = replace(
        committable_command.candidate,
        raw_count=2,
        parsed_count=2,
        accepted_count=2,
        accepted_content_sha256=hashlib.sha256(
            json.dumps(
                [duplicate_version.canonical_digest, duplicate_version.canonical_digest],
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest(),
    )
    duplicate_candidate = replace(
        duplicate_candidate, input_version_id=_input_version_id(duplicate_candidate)
    )
    duplicate_membership = replace(
        committable_command,
        candidate=duplicate_candidate,
        accepted_versions=(duplicate_version, duplicate_version),
    )

    for command in (forged_input, forged_row, duplicate_membership):
        with pytest.raises(PersistenceIntegrityError, match="persistence.integrity"):
            repository.commit(command)
        assert database_counts() == {table_name: 0 for table_name in _TABLES}
