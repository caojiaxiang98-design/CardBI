"""Real-MySQL recovery and concurrency coverage for input commits."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier, Event, Lock
from typing import cast

from sqlalchemy import Connection, Engine, select, update

from cardbi.persistence import (
    CommitDisposition,
    InputCommitCommand,
    InputCommitResult,
    InputCommitService,
    MySqlInputCommitRepository,
    PersistenceErrorCode,
    SafePersistenceError,
)
from cardbi.persistence.schema import ingestion_checkpoint, metadata
from cardbi.observability.safe_events import EventStage, InputCommitEvent
from tests.integration.mysql.test_input_commit import _committable_command


def _service(
    engine: Engine,
    repository_factory: Callable[[Connection], object] = MySqlInputCommitRepository,
) -> InputCommitService:
    return InputCommitService(
        connection_factory=engine.connect,
        repository_factory=cast(Callable, repository_factory),
        max_attempts=3,
        retry_backoff_seconds=0.01,
        sleeper=lambda _seconds: None,
    )


def test_concurrent_identical_commit_has_one_logical_input(
    mysql_engine: Engine,
    migrated_schema: None,
) -> None:
    committable_command = _committable_command(date(2026, 9, 1), run_id="concurrent-run")
    barrier = Barrier(2)

    def worker() -> InputCommitResult:
        barrier.wait(timeout=5)
        return _service(mysql_engine).commit(committable_command)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(lambda _index: worker(), range(2)))

    assert {result.disposition for result in results} == {
        CommitDisposition.COMMITTED,
        CommitDisposition.ALREADY_COMMITTED,
    }
    with mysql_engine.connect() as connection:
        counts = {
            name: connection.exec_driver_sql(f"SELECT COUNT(*) FROM `{name}`").scalar_one()
            for name in (
                "input_version",
                "input_version_member",
                "ods_card_order_current",
                "ingestion_checkpoint",
            )
        }
    assert counts == {
        "input_version": 1,
        "input_version_member": len(committable_command.accepted_versions),
        "ods_card_order_current": len(committable_command.accepted_versions),
        "ingestion_checkpoint": 1,
    }


def test_forced_first_batch_creation_race_converges_idempotently(
    mysql_engine: Engine,
    migrated_schema: None,
) -> None:
    command = _committable_command(date(2026, 9, 1), run_id="forced-batch-race")
    insertion_barrier = Barrier(2)
    insertion_calls = 0
    insertion_lock = Lock()

    class SynchronizedBatchInsertRepository(MySqlInputCommitRepository):
        def _insert_batch(self, command: InputCommitCommand) -> int:
            nonlocal insertion_calls
            with insertion_lock:
                insertion_calls += 1
            insertion_barrier.wait(timeout=5)
            return super()._insert_batch(command)

    def worker() -> InputCommitResult:
        return _service(mysql_engine, SynchronizedBatchInsertRepository).commit(command)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(lambda _index: worker(), range(2)))

    assert {result.disposition for result in results} == {
        CommitDisposition.COMMITTED,
        CommitDisposition.ALREADY_COMMITTED,
    }
    assert insertion_calls == 2


def test_post_commit_connection_loss_recovers_from_durable_evidence(
    mysql_engine: Engine,
    migrated_schema: None,
) -> None:
    committable_command = _committable_command(date(2026, 9, 1), run_id="post-loss-run")
    raised = False
    lock = Lock()

    class LoseAfterCommit(MySqlInputCommitRepository):
        def commit(self, command: InputCommitCommand) -> InputCommitResult:
            nonlocal raised
            result = super().commit(command)
            with lock:
                if not raised:
                    raised = True
                    raise SafePersistenceError(PersistenceErrorCode.CONNECTION_LOST)
            return result

    result = _service(mysql_engine, LoseAfterCommit).commit(committable_command)

    assert result.disposition is CommitDisposition.ALREADY_COMMITTED


def test_precommit_connection_loss_retries_from_clean_state(
    mysql_engine: Engine,
    migrated_schema: None,
) -> None:
    committable_command = _committable_command(date(2026, 9, 1), run_id="pre-loss-run")
    raised = False
    lock = Lock()

    class LoseBeforeCommit(MySqlInputCommitRepository):
        def commit(self, command: InputCommitCommand) -> InputCommitResult:
            nonlocal raised
            with lock:
                if not raised:
                    raised = True
                    raise SafePersistenceError(PersistenceErrorCode.CONNECTION_LOST)
            return super().commit(command)

    result = _service(mysql_engine, LoseBeforeCommit).commit(committable_command)

    assert result.disposition is CommitDisposition.COMMITTED


def test_adjacent_business_dates_converge_to_highest_contiguous_checkpoint(
    mysql_engine: Engine,
    migrated_schema: None,
) -> None:
    commands = (
        _committable_command(
            date(2026, 9, 1), run_id="adjacent-1", rows=(("adjacent-key-1", "one"),)
        ),
        _committable_command(
            date(2026, 9, 2), run_id="adjacent-2", rows=(("adjacent-key-2", "two"),)
        ),
    )
    barrier = Barrier(2)

    def worker(command: InputCommitCommand) -> InputCommitResult:
        barrier.wait(timeout=5)
        return _service(mysql_engine).commit(command)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(worker, commands))

    with mysql_engine.connect() as connection:
        checkpoint = connection.execute(
            select(ingestion_checkpoint.c.confirmed_business_date)
        ).scalar_one()
    assert all(result.disposition is CommitDisposition.COMMITTED for result in results)
    assert checkpoint == date(2026, 9, 2)


def test_real_lock_wait_rolls_back_before_bounded_retry(
    mysql_engine: Engine,
    migrated_schema: None,
) -> None:
    seed = _committable_command(
        date(2026, 9, 1), run_id="lock-seed", rows=(("lock-seed-key", "seed"),)
    )
    command = _committable_command(
        date(2026, 9, 1), run_id="lock-retry", rows=(("lock-retry-key", "retry"),)
    )
    _service(mysql_engine).commit(seed)
    retry_seen = Event()
    release_retry = Event()

    def connection_factory() -> Connection:
        connection = mysql_engine.connect()
        connection.exec_driver_sql("SET SESSION innodb_lock_wait_timeout = 1")
        connection.commit()
        return connection

    def sleeper(_seconds: float) -> None:
        retry_seen.set()
        assert release_retry.wait(timeout=5)

    def event_sink(event: InputCommitEvent) -> None:
        if event.stage is EventStage.INPUT_COMMIT_RETRYING:
            retry_seen.set()

    service = InputCommitService(
        connection_factory=connection_factory,
        repository_factory=cast(Callable, MySqlInputCommitRepository),
        max_attempts=2,
        retry_backoff_seconds=0.01,
        sleeper=sleeper,
        event_sink=event_sink,
    )
    blocker = mysql_engine.connect()
    transaction = blocker.begin()
    blocker.execute(update(metadata.tables["ingestion_batch"]).values(status="committed"))
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(service.commit, command)
            assert retry_seen.wait(timeout=5)
            transaction.commit()
            release_retry.set()
            result = future.result(timeout=10)
    finally:
        if transaction.is_active:
            transaction.rollback()
        blocker.close()

    assert result.disposition is CommitDisposition.COMMITTED
