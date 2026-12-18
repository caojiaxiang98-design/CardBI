"""Bounded retry and unknown-outcome recovery for input commits."""

from collections.abc import Callable
from dataclasses import replace
from typing import Protocol

from sqlalchemy.exc import DBAPIError
from sqlalchemy.engine import Connection, Engine

from cardbi.config.database import DatabaseSettings, create_mysql_engine
from cardbi.persistence.errors import (
    PersistenceErrorCode,
    SafePersistenceError,
    classify_mysql_error,
)
from cardbi.persistence.models import CommitDisposition, InputCommitCommand, InputCommitResult
from cardbi.persistence.repository import (
    CommitEvidence,
    MySqlInputCommitRepository,
    PersistenceIntegrityError,
)
from cardbi.observability.safe_events import (
    EventStage,
    InputCommitEvent,
    PersistenceEventCode,
)


class PersistenceConnection(Protocol):
    """Minimal connection lifecycle needed by the retry boundary."""

    def rollback(self) -> None: ...

    def close(self) -> None: ...


class InputCommitRepository(Protocol):
    """Repository operations used by the retry boundary."""

    def commit(self, command: InputCommitCommand) -> InputCommitResult: ...

    def inspect_commit(self, input_version_id: str) -> CommitEvidence: ...


class InputCommitService:
    """Run complete commit transactions with bounded safe recovery."""

    def __init__(
        self,
        *,
        connection_factory: Callable[[], PersistenceConnection],
        repository_factory: Callable[[PersistenceConnection], InputCommitRepository],
        max_attempts: int,
        retry_backoff_seconds: float,
        sleeper: Callable[[float], None],
        event_sink: Callable[[InputCommitEvent], None] | None = None,
        engine_disposer: Callable[[], None] | None = None,
    ) -> None:
        if type(max_attempts) is not int or not 1 <= max_attempts <= 6:
            raise ValueError("max_attempts must be between 1 and 6")
        if (
            type(retry_backoff_seconds) not in (int, float)
            or retry_backoff_seconds < 0
            or retry_backoff_seconds > 60
        ):
            raise ValueError("retry_backoff_seconds must be between 0 and 60")
        self._connection_factory = connection_factory
        self._repository_factory = repository_factory
        self._max_attempts = max_attempts
        self._retry_backoff_seconds = float(retry_backoff_seconds)
        self._sleeper = sleeper
        self._event_sink = event_sink
        self._engine_disposer = engine_disposer

    @classmethod
    def from_ingestion_settings(
        cls,
        settings: DatabaseSettings,
        *,
        sleeper: Callable[[float], None],
        event_sink: Callable[[InputCommitEvent], None] | None = None,
    ) -> "InputCommitService":
        """Build the production ingestion boundary from validated settings."""
        if (
            type(settings) is not DatabaseSettings
            or settings.database != "cardbi_dev"
            or settings.username != "cardbi_ingestion"
        ):
            raise ValueError("ingestion database settings are required")
        engine: Engine = create_mysql_engine(settings)

        def repository_factory(connection: PersistenceConnection) -> InputCommitRepository:
            if not isinstance(connection, Connection):
                raise TypeError("SQLAlchemy connection is required")
            return MySqlInputCommitRepository(connection)

        return cls(
            connection_factory=engine.connect,
            repository_factory=repository_factory,
            max_attempts=settings.retry_count + 1,
            retry_backoff_seconds=settings.retry_backoff_ms / 1000,
            sleeper=sleeper,
            event_sink=event_sink,
            engine_disposer=engine.dispose,
        )

    def close(self) -> None:
        """Dispose the owned runtime engine when this service created it."""
        if self._engine_disposer is not None:
            self._engine_disposer()
            self._engine_disposer = None

    def commit(self, command: InputCommitCommand) -> InputCommitResult:
        """Commit once logically, recovering only allowlisted transient failures."""
        for attempt_index in range(self._max_attempts):
            connection: PersistenceConnection | None = None
            try:
                connection = self._connection_factory()
                repository = self._repository_factory(connection)
                result = repository.commit(command)
                self._emit(command, EventStage.INPUT_COMMIT_COMMITTED, result=result)
                return result
            except (SafePersistenceError, DBAPIError) as caught:
                error = (
                    caught
                    if isinstance(caught, SafePersistenceError)
                    else SafePersistenceError(classify_mysql_error(caught).code)
                )
                if connection is not None:
                    self._rollback(connection)
                if error.code is PersistenceErrorCode.CONNECTION_LOST:
                    if connection is not None:
                        recovered = self._recover(command)
                        if recovered is not None:
                            self._emit(command, EventStage.INPUT_COMMIT_RECOVERED, result=recovered)
                            return recovered
                elif error.code not in (
                    PersistenceErrorCode.DEADLOCK,
                    PersistenceErrorCode.LOCK_TIMEOUT,
                ):
                    self._emit(
                        command,
                        EventStage.INPUT_COMMIT_FAILED,
                        error_code=error.code,
                    )
                    raise
                if attempt_index + 1 >= self._max_attempts:
                    self._emit(
                        command,
                        EventStage.INPUT_COMMIT_FAILED,
                        error_code=error.code,
                    )
                    raise
                self._emit(
                    command,
                    EventStage.INPUT_COMMIT_RETRYING,
                    error_code=error.code,
                )
                self._sleeper(min(self._retry_backoff_seconds * (attempt_index + 1), 60.0))
            finally:
                if connection is not None:
                    self._close(connection)
        raise PersistenceIntegrityError

    def _recover(self, command: InputCommitCommand) -> InputCommitResult | None:
        candidate = getattr(command, "candidate", None)
        input_version_id = getattr(candidate, "input_version_id", None)
        if type(input_version_id) is not str:
            return None
        connection = self._connection_factory()
        repository = self._repository_factory(connection)
        try:
            try:
                evidence = repository.inspect_commit(input_version_id)
            except SafePersistenceError as error:
                if error.code is PersistenceErrorCode.CONNECTION_LOST:
                    return None
                raise
        finally:
            self._close(connection)
        if evidence.is_fully_committed:
            if evidence.result is None:
                raise PersistenceIntegrityError
            return replace(evidence.result, disposition=CommitDisposition.ALREADY_COMMITTED)
        if _has_partial_evidence(evidence):
            raise PersistenceIntegrityError
        return None

    def _emit(
        self,
        command: InputCommitCommand,
        stage: EventStage,
        *,
        result: InputCommitResult | None = None,
        error_code: PersistenceErrorCode | None = None,
    ) -> None:
        if self._event_sink is None:
            return
        try:
            event = InputCommitEvent(
                run_id=command.run_id,
                source_alias=command.source_alias,
                institution_alias=command.institution_alias,
                business_date=command.batch_identity.business_date,
                stage=stage,
                attempt_number=command.attempt_number,
                accepted_count=(result.accepted_count if result else command.accepted_count),
                duplicate_count=(result.duplicate_count if result else command.duplicate_count),
                conflict_count=(result.conflict_count if result else command.conflict_count),
                quarantined_count=(
                    result.quarantined_count if result else command.quarantined_count
                ),
                safe_error_code=(
                    PersistenceEventCode(error_code.value.upper())
                    if error_code is not None
                    else None
                ),
            )
        except AttributeError, TypeError, ValueError:
            return
        self._event_sink(event)

    @staticmethod
    def _rollback(connection: PersistenceConnection) -> None:
        try:
            connection.rollback()
        except Exception:
            return

    @staticmethod
    def _close(connection: PersistenceConnection) -> None:
        try:
            connection.close()
        except Exception:
            return


def _has_partial_evidence(evidence: CommitEvidence) -> bool:
    return any(
        (
            evidence.result is not None,
            evidence.attempt_status is not None,
            evidence.batch_status is not None,
            evidence.attempt_input_version_id is not None,
            bool(evidence.member_row_version_ids),
            bool(evidence.current_row_version_ids),
            evidence.checkpoint_is_consistent,
            evidence.member_identities_are_valid,
            evidence.finding_counts_match,
        )
    )
