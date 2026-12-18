"""Source-free deterministic overlapping refresh reproduction."""

from dataclasses import replace
import pytest

from datetime import timedelta
from threading import Event, Thread
from types import SimpleNamespace
from tests.unit.local_validation.test_job_lease_shutdown import case
from tests.helpers.local_validation import NOW


def test_old_inspection_cannot_overwrite_successful_heartbeat():
    m, _, _, job, actor, actors = case()
    captured, release = Event(), Event()
    clock = [NOW]
    errors = []

    def inspect(*args):
        if not captured.is_set():
            captured.set()
            assert release.wait(2)
        return job

    lease = m._JobLease(
        SimpleNamespace(inspect_job=inspect, heartbeat=lambda *a: None),
        job,
        actor,
        actors,
        lambda: clock[0],
    )

    def stale_refresh():
        try:
            lease.refresh()
        except Exception as error:
            errors.append(error)

    thread = Thread(target=stale_refresh)
    thread.start()
    try:
        assert captured.wait(2)
        clock[0] = NOW + timedelta(seconds=25)
        lease.refresh(heartbeat=True)
        assert lease._expiry == NOW + timedelta(seconds=55)
        clock[0] = NOW + timedelta(seconds=31)
    finally:
        release.set()
        thread.join(2)
    assert not thread.is_alive()
    assert not errors, "stale read permanently revoked successfully renewed lease"
    lease.check()


def make_lease():
    m, _, _, job, actor, actors = case()
    clock = [NOW]
    jobs = SimpleNamespace(inspect_job=lambda *a: job, heartbeat=lambda *a: None)
    return m, m._JobLease(jobs, job, actor, actors, lambda: clock[0]), jobs, job, clock


def test_failure_latch_never_heals():
    m, lease, _, _, _ = make_lease()
    lease._fail(m.LocalErrorCode.CANCELLED)
    with pytest.raises(m.LocalRepositoryError, match="CANCELLED"):
        lease.refresh(heartbeat=True)
    with pytest.raises(m.LocalRepositoryError, match="CANCELLED"):
        lease.check()


@pytest.mark.parametrize(
    "field,value", [("owner_token", "other"), ("fencing_token", 2), ("lease_expires_at_utc", NOW)]
)
def test_invalid_observation_still_fails_closed(field, value):
    m, lease, jobs, job, _ = make_lease()
    jobs.inspect_job = lambda *a: replace(job, **{field: value})
    with pytest.raises(m.LocalRepositoryError, match="LEASE_LOST"):
        lease.refresh()
    jobs.inspect_job = lambda *a: job
    with pytest.raises(m.LocalRepositoryError, match="LEASE_LOST"):
        lease.refresh(heartbeat=True)


def test_local_expiry_still_latches():
    m, lease, _, _, clock = make_lease()
    clock[0] = NOW + timedelta(seconds=30)
    with pytest.raises(m.LocalRepositoryError, match="LEASE_LOST"):
        lease.check()
    clock[0] = NOW
    assert not lease.valid()


def test_safe_heartbeat_diagnostic(caplog):
    m, lease, jobs, _, _ = make_lease()

    def fail(*args):
        raise RuntimeError("SECRET_DSN_AND_TOKEN")

    jobs.heartbeat = fail
    with pytest.raises(m.LocalRepositoryError):
        lease.refresh(heartbeat=True)
    record = next(r for r in caplog.records if r.message.startswith("local_lease_refresh_failed "))
    assert record.lease_stage == "heartbeat"
    assert record.lease_error_class == "RuntimeError"
    assert record.lease_db_errno is None
    assert "SECRET" not in caplog.text


def test_valid_older_snapshot_retains_new_expiry():
    _, lease, _, _, clock = make_lease()
    clock[0] = NOW + timedelta(seconds=10)
    lease.refresh(heartbeat=True)
    renewed = lease._expiry
    lease.refresh()
    assert lease._expiry == renewed
    lease.check()


def test_safe_driver_errno_without_driver_message(caplog):
    m, lease, jobs, _, _ = make_lease()

    def fail(*args):
        error = RuntimeError("SECRET_SQL")
        error.orig = OSError(1205, "SECRET_DSN")
        raise error

    jobs.heartbeat = fail
    with pytest.raises(m.LocalRepositoryError):
        lease.refresh(heartbeat=True)
    record = next(r for r in caplog.records if r.message.startswith("local_lease_refresh_failed "))
    assert record.lease_db_errno == 1205
    assert "SECRET" not in caplog.text
