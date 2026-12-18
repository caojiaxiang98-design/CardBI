"""Scheduler tests use only local callbacks and their own short-lived threads."""

import importlib
from datetime import UTC, datetime
from threading import Event, Thread, get_ident

import pytest


def module():
    return importlib.import_module("cardbi.local_validation.dashboard.worker_scheduler")


def make(**changes):
    options = dict(
        startup=lambda: None,
        heartbeat=lambda: None,
        source_tick=lambda now: None,
        collection_tick=lambda now: None,
        build_tick=lambda: None,
        archive_tick=lambda: None,
        clock=lambda: datetime.now(UTC),
        pump_interval=0.01,
        heartbeat_interval=0.02,
        join_timeout=0.1,
    )
    options.update(changes)
    return module().Scheduler(**options)


def test_inert_start_qualifies_once_then_immediate_heartbeat_and_owner_tick():
    events, beats = [], Event()
    owner = get_ident()
    scheduler = make(
        startup=lambda: events.append("qualified"),
        heartbeat=lambda: (events.append("heartbeat"), beats.set()),
        collection_tick=lambda now: events.append(("collection", get_ident(), now)),
        source_tick=lambda now: events.append(("source", get_ident(), now)),
    )
    assert events == []
    scheduler.start()
    try:
        assert beats.wait(0.5)
        scheduler.start()
        scheduler.tick()
        assert events[0] == "qualified" and events.count("qualified") == 1
        foreground = [item for item in events if isinstance(item, tuple)]
        assert [item[0] for item in foreground] == ["collection", "source"]
        assert all(
            item[1] == owner and item[2].utcoffset().total_seconds() == 0 for item in foreground
        )
    finally:
        scheduler.close()
    assert scheduler.shutdown_complete


def test_qualification_failure_starts_nothing_and_never_requalifies():
    calls = []

    def fail():
        calls.append("startup")
        raise ValueError("secret-password")

    scheduler = make(startup=fail, heartbeat=lambda: calls.append("heartbeat"))
    with pytest.raises(module().SchedulerError, match="STARTUP_FAILED") as error:
        scheduler.start()
    assert "secret" not in str(error.value)
    with pytest.raises(module().SchedulerError):
        scheduler.start()
    with pytest.raises(module().SchedulerError):
        scheduler.tick()
    scheduler.close()
    assert calls == ["startup"]


def test_long_build_and_archive_do_not_block_health_or_foreground_and_never_overlap():
    release, built, archived, healthy = Event(), Event(), Event(), Event()
    counts = dict(build=0, archive=0, heartbeat=0)

    def work(name, entered):
        counts[name] += 1
        entered.set()
        release.wait(1)

    def heartbeat():
        counts["heartbeat"] += 1
        if counts["heartbeat"] >= 3:
            healthy.set()

    scheduler = make(
        build_tick=lambda: work("build", built),
        archive_tick=lambda: work("archive", archived),
        heartbeat=heartbeat,
    )
    scheduler.start()
    try:
        assert built.wait(0.5) and archived.wait(0.5) and healthy.wait(0.5)
        scheduler.tick()
        assert counts["build"] == counts["archive"] == 1
    finally:
        release.set()
        scheduler.close()


def test_heartbeat_failure_recovers_without_qualification_retry():
    calls, recovered = [], Event()

    def heartbeat():
        calls.append("beat")
        if calls.count("beat") == 1:
            raise RuntimeError("secret")
        recovered.set()

    scheduler = make(startup=lambda: calls.append("startup"), heartbeat=heartbeat)
    scheduler.start()
    try:
        assert recovered.wait(0.5)
        assert calls.count("startup") == 1
        assert "HEARTBEAT_FAILED" in scheduler.errors
        assert "secret" not in repr(scheduler.errors)
    finally:
        scheduler.close()


@pytest.mark.parametrize("lane", ["build", "archive"])
def test_pump_failure_is_latched_without_automatic_replay(lane):
    calls, failed, beats = [], Event(), Event()

    def build():
        calls.append(1)
        failed.set()
        raise RuntimeError("secret")

    scheduler = make(**{f"{lane}_tick": build}, heartbeat=lambda: beats.set())
    scheduler.start()
    try:
        assert failed.wait(0.5) and beats.wait(0.5)
        assert not Event().wait(0.05)
        assert calls == [1] and f"{lane.upper()}_FAILED" in scheduler.errors
    finally:
        scheduler.close()


def test_close_exposes_live_callback_and_can_be_joined_again():
    release, entered = Event(), Event()

    def build():
        entered.set()
        release.wait(1)

    scheduler = make(build_tick=build, join_timeout=0.01)
    scheduler.start()
    try:
        assert entered.wait(0.5)
        with pytest.raises(module().SchedulerError, match="SHUTDOWN_INCOMPLETE"):
            scheduler.close()
        assert not scheduler.shutdown_complete
    finally:
        release.set()
        scheduler.close()
    assert scheduler.shutdown_complete
    with pytest.raises(module().SchedulerError):
        scheduler.start()


def test_tick_stays_on_start_thread_and_failure_does_not_replay_source():
    calls, errors = [], []

    def source(now):
        calls.append(get_ident())
        raise ValueError("secret")

    scheduler = make(source_tick=source)
    scheduler.start()

    def wrong_thread():
        try:
            scheduler.tick()
        except module().SchedulerError as error:
            errors.append(str(error))

    thread = Thread(target=wrong_thread)
    thread.start()
    thread.join(0.5)
    try:
        assert errors == ["WRONG_TICK_THREAD"] and calls == []
        with pytest.raises(module().SchedulerError, match="SOURCE_FAILED"):
            scheduler.tick()
        with pytest.raises(module().SchedulerError):
            scheduler.tick()
        assert calls == [get_ident()]
    finally:
        scheduler.close()


def test_non_utc_clock_fails_before_foreground_callbacks():
    calls = []
    scheduler = make(clock=lambda: datetime(2026, 10, 27), source_tick=lambda now: calls.append(1))
    scheduler.start()
    try:
        with pytest.raises(module().SchedulerError, match="CLOCK_INVALID"):
            scheduler.tick()
        assert calls == []
    finally:
        scheduler.close()


def test_close_during_startup_never_launches_background_tasks():
    entered, release = Event(), Event()
    calls, errors = [], []

    def qualify():
        entered.set()
        release.wait(1)

    scheduler = make(startup=qualify, heartbeat=lambda: calls.append(1))

    def start():
        try:
            scheduler.start()
        except module().SchedulerError as error:
            errors.append(str(error))

    thread = Thread(target=start)
    thread.start()
    try:
        assert entered.wait(0.5)
        with pytest.raises(module().SchedulerError, match="SHUTDOWN_INCOMPLETE"):
            scheduler.close()
        assert not scheduler.shutdown_complete
    finally:
        release.set()
        thread.join(0.5)
        scheduler.close()
    assert calls == [] and errors == ["NOT_RUNNING"]


def test_close_during_collection_prevents_source_and_reports_foreground_active():
    entered, release = Event(), Event()
    calls, errors = [], []
    scheduler = make(
        collection_tick=lambda now: (entered.set(), release.wait(1)),
        source_tick=lambda now: calls.append(1),
    )

    def host():
        scheduler.start()
        scheduler.tick()

    thread = Thread(target=host)
    thread.start()
    try:
        assert entered.wait(0.5)
        with pytest.raises(module().SchedulerError, match="SHUTDOWN_INCOMPLETE"):
            scheduler.close()
        errors.extend(scheduler.errors)
    finally:
        release.set()
        thread.join(0.5)
        scheduler.close()
    assert calls == [] and "SHUTDOWN_INCOMPLETE" in errors


def test_collection_failure_does_not_run_source_or_retry_collection():
    calls = []

    def collection(now):
        calls.append("collection")
        raise RuntimeError("secret")

    scheduler = make(collection_tick=collection, source_tick=lambda now: calls.append("source"))
    scheduler.start()
    try:
        with pytest.raises(module().SchedulerError, match="COLLECTION_FAILED"):
            scheduler.tick()
        with pytest.raises(module().SchedulerError):
            scheduler.tick()
        assert calls == ["collection"]
    finally:
        scheduler.close()


def test_source_system_exit_is_safe_and_latched():
    calls = []

    def source(now):
        calls.append(1)
        raise SystemExit("secret-token")

    scheduler = make(source_tick=source)
    scheduler.start()
    try:
        with pytest.raises(module().SchedulerError, match="SOURCE_FAILED") as error:
            scheduler.tick()
        assert "secret" not in str(error.value)
        with pytest.raises(module().SchedulerError):
            scheduler.tick()
        assert calls == [1]
    finally:
        scheduler.close()


def test_thread_start_lost_ack_tracks_live_thread_for_shutdown(monkeypatch):
    entered, release = Event(), Event()
    real_thread = Thread

    class LostAckThread(real_thread):
        def start(self):
            super().start()
            if self.name.endswith("build"):
                assert entered.wait(0.5)
                raise RuntimeError("secret-start-ack")

    monkeypatch.setattr(module(), "Thread", LostAckThread)
    scheduler = make(build_tick=lambda: (entered.set(), release.wait(1)), join_timeout=0.01)
    try:
        with pytest.raises(module().SchedulerError, match="STARTUP_FAILED"):
            scheduler.start()
        with pytest.raises(module().SchedulerError, match="SHUTDOWN_INCOMPLETE"):
            scheduler.close()
        assert not scheduler.shutdown_complete
    finally:
        release.set()
        scheduler.close()


def test_long_legacy_source_tick_keeps_heartbeat_independent():
    entered, release, healthy = Event(), Event(), Event()
    beats = []

    def heartbeat():
        beats.append(1)
        if len(beats) >= 3:
            healthy.set()

    scheduler = make(source_tick=lambda now: (entered.set(), release.wait(1)), heartbeat=heartbeat)

    def host():
        scheduler.start()
        scheduler.tick()

    thread = Thread(target=host)
    thread.start()
    try:
        assert entered.wait(0.5) and healthy.wait(0.5)
    finally:
        release.set()
        thread.join(0.5)
        scheduler.close()


def test_close_never_joins_unrelated_threads_and_wakes_idle_waits():
    release, ready = Event(), Event()
    unrelated = Thread(target=lambda: (ready.set(), release.wait(1)))
    unrelated.start()
    scheduler = make(heartbeat_interval=5, pump_interval=5)
    try:
        assert ready.wait(0.5)
        scheduler.start()
        scheduler.close()
        assert scheduler.shutdown_complete and unrelated.is_alive()
    finally:
        release.set()
        unrelated.join(0.5)


@pytest.mark.parametrize("failure", [False, SystemExit("synthetic-secret")])
def test_failed_qualification_never_invokes_any_lane(failure):
    calls = []

    def startup():
        if isinstance(failure, BaseException):
            raise failure
        return failure

    scheduler = make(
        startup=startup,
        heartbeat=lambda: calls.append("heartbeat"),
        build_tick=lambda: calls.append("build"),
        archive_tick=lambda: calls.append("archive"),
    )
    with pytest.raises(module().SchedulerError, match="STARTUP_FAILED"):
        scheduler.start()
    scheduler.close()
    assert calls == [] and scheduler.shutdown_complete
