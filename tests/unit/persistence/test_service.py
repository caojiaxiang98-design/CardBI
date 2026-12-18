"""Deterministic unit tests for bounded input-commit recovery."""

from dataclasses import replace
from datetime import date

import pytest
from pymysql.err import OperationalError as PyMySqlOperationalError
from sqlalchemy.exc import OperationalError

from cardbi.persistence import (
    AttemptStatus,
    CommitDisposition,
    InputCommitResult,
    PersistenceErrorCode,
    PersistenceIntegrityError,
    SafePersistenceError,
)
from cardbi.persistence.repository import CommitEvidence
from cardbi.persistence.service import InputCommitService
from cardbi.config.database import DatabaseRole, DatabaseSettings
import cardbi.persistence.service as service_module
from tests.unit.persistence.helpers import set_database_env


SYNTHETIC_CREDENTIAL = "must-not-escape"


class FakeConnection:
    def __init__(self) -> None:
        self.rollback_count = 0
        self.close_count = 0

    def rollback(self) -> None:
        self.rollback_count += 1

    def close(self) -> None:
        self.close_count += 1


class FakeRepository:
    def __init__(self, outcomes: list[object], evidence: CommitEvidence | BaseException) -> None:
        self.outcomes = outcomes
        self.evidence = evidence
        self.commit_count = 0
        self.inspect_count = 0

    def commit(self, _command: object) -> InputCommitResult:
        self.commit_count += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        assert isinstance(outcome, InputCommitResult)
        return outcome

    def inspect_commit(self, _input_version_id: str) -> CommitEvidence:
        self.inspect_count += 1
        if isinstance(self.evidence, BaseException):
            raise self.evidence
        return self.evidence


def _result(disposition: CommitDisposition = CommitDisposition.COMMITTED) -> InputCommitResult:
    return InputCommitResult(
        disposition=disposition,
        input_version_id="a" * 64,
        raw_count=1,
        parsed_count=1,
        accepted_count=1,
        duplicate_count=0,
        conflict_count=0,
        quarantined_count=0,
        checkpoint_business_date=date(2026, 9, 1),
    )


def _evidence(*, complete: bool) -> CommitEvidence:
    result = _result(CommitDisposition.ALREADY_COMMITTED) if complete else None
    return CommitEvidence(
        input_version_id="a" * 64,
        result=result,
        attempt_status=AttemptStatus.COMMITTED if complete else None,
        batch_status=AttemptStatus.COMMITTED if complete else None,
        attempt_input_version_id="a" * 64 if complete else None,
        member_row_version_ids=("b" * 64,) if complete else (),
        current_row_version_ids=("b" * 64,) if complete else (),
        checkpoint_is_consistent=complete,
        member_identities_are_valid=complete,
        finding_counts_match=complete,
    )


def _service(
    repository: FakeRepository,
    connections: list[FakeConnection],
    sleeps: list[float],
    *,
    max_attempts: int = 2,
) -> InputCommitService:
    def connection_factory() -> FakeConnection:
        connection = FakeConnection()
        connections.append(connection)
        return connection

    return InputCommitService(
        connection_factory=connection_factory,
        repository_factory=lambda _connection: repository,
        max_attempts=max_attempts,
        retry_backoff_seconds=0.25,
        sleeper=sleeps.append,
    )


def test_deadlock_rolls_back_then_retries_with_bounded_backoff() -> None:
    repository = FakeRepository(
        [SafePersistenceError(PersistenceErrorCode.DEADLOCK), _result()], _evidence(complete=False)
    )
    connections: list[FakeConnection] = []
    sleeps: list[float] = []

    result = _service(repository, connections, sleeps).commit(object())

    assert result.disposition is CommitDisposition.COMMITTED
    assert sum(connection.rollback_count for connection in connections) == 1
    assert sleeps == [0.25]


def test_permission_error_is_not_retried_or_exposed() -> None:
    repository = FakeRepository(
        [SafePersistenceError(PersistenceErrorCode.PERMISSION)], _evidence(complete=False)
    )
    connections: list[FakeConnection] = []
    sleeps: list[float] = []

    with pytest.raises(SafePersistenceError) as error:
        _service(repository, connections, sleeps, max_attempts=3).commit(object())

    assert repository.commit_count == 1
    assert sleeps == []
    assert str(error.value) == "persistence.permission"


def test_unknown_outcome_returns_only_fully_reconciled_commit() -> None:
    repository = FakeRepository(
        [SafePersistenceError(PersistenceErrorCode.CONNECTION_LOST)], _evidence(complete=True)
    )
    connections: list[FakeConnection] = []

    result = _service(repository, connections, []).commit(
        type(
            "Command", (), {"candidate": type("Candidate", (), {"input_version_id": "a" * 64})()}
        )()
    )

    assert result.disposition is CommitDisposition.ALREADY_COMMITTED
    assert repository.inspect_count == 1


def test_unknown_outcome_with_partial_evidence_is_integrity_failure() -> None:
    partial = replace(_evidence(complete=True), member_identities_are_valid=False)
    repository = FakeRepository(
        [SafePersistenceError(PersistenceErrorCode.CONNECTION_LOST)], partial
    )

    with pytest.raises(PersistenceIntegrityError):
        _service(repository, [], [], max_attempts=3).commit(
            type(
                "Command",
                (),
                {"candidate": type("Candidate", (), {"input_version_id": "a" * 64})()},
            )()
        )

    assert repository.commit_count == 1


def test_connection_loss_while_inspecting_unknown_outcome_retries_commit() -> None:
    repository = FakeRepository(
        [SafePersistenceError(PersistenceErrorCode.CONNECTION_LOST), _result()],
        SafePersistenceError(PersistenceErrorCode.CONNECTION_LOST),
    )
    sleeps: list[float] = []

    result = _service(repository, [], sleeps).commit(
        type(
            "Command", (), {"candidate": type("Candidate", (), {"input_version_id": "a" * 64})()}
        )()
    )

    assert result.disposition is CommitDisposition.COMMITTED
    assert sleeps == [0.25]


def test_connection_factory_transient_failure_is_bounded_and_retried() -> None:
    repository = FakeRepository([_result()], _evidence(complete=False))
    outcomes: list[FakeConnection | BaseException] = [
        SafePersistenceError(PersistenceErrorCode.CONNECTION_LOST),
        FakeConnection(),
    ]
    sleeps: list[float] = []

    def connection_factory() -> FakeConnection:
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    service = InputCommitService(
        connection_factory=connection_factory,
        repository_factory=lambda _connection: repository,
        max_attempts=2,
        retry_backoff_seconds=0.25,
        sleeper=sleeps.append,
    )

    result = service.commit(object())

    assert result.disposition is CommitDisposition.COMMITTED
    assert sleeps == [0.25]


def test_connection_factory_raw_dbapi_failure_is_safely_classified_and_retried() -> None:
    repository = FakeRepository([_result()], _evidence(complete=False))
    outcomes: list[FakeConnection | BaseException] = [
        OperationalError(
            statement="synthetic",
            params={"password": SYNTHETIC_CREDENTIAL},
            orig=PyMySqlOperationalError(2003, "must-not-escape"),
        ),
        FakeConnection(),
    ]

    def connection_factory() -> FakeConnection:
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    service = InputCommitService(
        connection_factory=connection_factory,
        repository_factory=lambda _connection: repository,
        max_attempts=2,
        retry_backoff_seconds=0,
        sleeper=lambda _seconds: None,
    )

    assert service.commit(object()).disposition is CommitDisposition.COMMITTED


def test_ingestion_settings_factory_owns_configured_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_database_env(monkeypatch, role=DatabaseRole.INGESTION)
    settings = DatabaseSettings.from_env(DatabaseRole.INGESTION)
    repository = FakeRepository([_result()], _evidence(complete=False))

    class FakeEngine:
        disposed = False

        def connect(self) -> FakeConnection:
            return FakeConnection()

        def dispose(self) -> None:
            self.disposed = True

    engine = FakeEngine()
    monkeypatch.setattr(service_module, "create_mysql_engine", lambda _settings: engine)
    monkeypatch.setattr(service_module, "Connection", FakeConnection)
    monkeypatch.setattr(
        service_module, "MySqlInputCommitRepository", lambda _connection: repository
    )

    service = InputCommitService.from_ingestion_settings(settings, sleeper=lambda _seconds: None)
    result = service.commit(object())
    service.close()

    assert result.disposition is CommitDisposition.COMMITTED
    assert engine.disposed
