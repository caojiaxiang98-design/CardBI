"""Concrete adapter/core lease composition with deterministic clocks; no SQL/source."""

from contextlib import contextmanager
from datetime import timedelta
import inspect

import pytest

from cardbi.local_validation.contracts import LocalErrorCode, LocalPolicy
from cardbi.local_validation.repository import LocalRepositoryError, _fail
from tests.helpers.local_validation import principal
from tests.unit.local_validation.dashboard.test_build_inputs import model


class RecordingLease:
    def __init__(self, state):
        self.state, self.limits, self.until, self.failure = state, [], None, None

    def limit(self, deadline):
        self.limits.append(deadline)
        self.until = min(self.until, deadline) if self.until else deadline
        self.assert_valid()

    def assert_valid(self):
        if self.failure:
            _fail(self.failure)
        if self.until is not None and self.state.now >= self.until:
            _fail(LocalErrorCode.LEASE_LOST)


def test_actual_hold_signature_accepts_optional_keyword_lease_and_requires_clock(monkeypatch):
    module, authority, _, _, receipts, scope, _, _, _ = model(monkeypatch)
    inspect.signature(authority.hold_exact).bind(scope, receipts, principal(), None, lease=None)
    assert (
        inspect.signature(module.DashboardFixedInputAuthority).parameters["clock"].default
        is inspect.Parameter.empty
    )
    assert (
        inspect.signature(module.MySqlDashboardInitialSelection).parameters["clock"].default
        is inspect.Parameter.empty
    )


def test_each_receipt_and_native_deadline_is_disclosed_before_further_work(monkeypatch):
    _, authority, repo, _, receipts, scope, state, events, _ = model(monkeypatch)
    lease = RecordingLease(state)
    original_hold, original_read = repo._authority.hold_pinned, repo._read_one
    by_attempt = {r.attempt_id: r for r in receipts}
    retention = timedelta(days=LocalPolicy().data_retention_days)
    state.raw_age = 10

    @contextmanager
    def native(attempt, *, retention_limit=None):
        assert by_attempt[attempt].committed_at_utc + retention in lease.limits
        with original_hold(attempt, retention_limit=retention_limit) as pin:
            yield pin

    def read(connection, receipt, candidate):
        assert lease.limits[-1] == candidate.evidence.finished_at_utc + retention
        return original_read(connection, receipt, candidate)

    repo._authority.hold_pinned, repo._read_one = native, read
    with authority.hold_exact(scope, receipts, principal(), None, lease=lease) as held:
        assert lease.until == held.valid_until
        assert not any(event == "close" for event, _ in events)


def test_deadline_revealed_after_long_acquisition_stops_before_sql_fact_read(monkeypatch):
    _, authority, repo, _, receipts, scope, state, events, _ = model(monkeypatch)
    receipt_end = min(r.committed_at_utc for r in receipts) + timedelta(days=30)
    state.now = receipt_end - timedelta(seconds=100)
    lease = RecordingLease(state)
    state.raw_age = 80
    original_hold = repo._authority.hold_pinned
    reads = []

    @contextmanager
    def delayed(attempt, *, retention_limit=None):
        with original_hold(attempt, retention_limit=retention_limit) as pin:
            state.now += timedelta(seconds=30)
            yield pin

    repo._authority.hold_pinned = delayed
    repo._read_one = lambda *args: reads.append(args)
    with pytest.raises(LocalRepositoryError):
        with authority.hold_exact(scope, receipts, principal(), None, lease=lease):
            pytest.fail("expired native deadline yielded a build capability")
    assert reads == []
    assert (
        sum(event == "open" for event, _ in events)
        == sum(event == "close" for event, _ in events)
        == 1
    )


def test_unknown_keeper_failure_during_read_prevents_next_native_acquisition(monkeypatch):
    _, authority, repo, _, receipts, scope, state, events, _ = model(monkeypatch)
    lease = RecordingLease(state)
    original = repo._read_one

    def read(*args):
        lease.failure = LocalErrorCode.COMMIT_UNKNOWN
        return original(*args)

    repo._read_one = read
    with pytest.raises(LocalRepositoryError) as error:
        with authority.hold_exact(scope, receipts, principal(), None, lease=lease):
            pytest.fail("sticky keeper failure ignored")
    assert error.value.code is LocalErrorCode.COMMIT_UNKNOWN
    assert (
        sum(event == "open" for event, _ in events)
        == sum(event == "close" for event, _ in events)
        == 1
    )


@pytest.mark.parametrize("tight", [False, True])
def test_real_pump_adapter_keeper_and_writer_compose_during_long_acquisition(monkeypatch, tight):
    from tests.unit.local_validation.dashboard.test_build_leases import long_harness

    h, scheduler, renewals = long_harness()
    module, _, repo, _, receipts, scope, state, events, _ = model(monkeypatch)
    raw_end = h.clock.now + timedelta(seconds=1100)
    if tight:
        state.raw_age = (
            receipts[0].committed_at_utc + timedelta(days=30) - raw_end
        ).total_seconds()
    repo._clock = lambda: h.clock.now
    authority = module.DashboardFixedInputAuthority(
        repo, reauthorize=lambda actor: h.actor.current, clock=lambda: h.clock.now
    )
    original = repo._authority.hold_pinned

    @contextmanager
    def slow(attempt, *, retention_limit=None):
        scheduler.advance(90)
        with original(attempt, retention_limit=retention_limit) as pin:
            yield pin

    repo._authority.hold_pinned = slow
    h.pump._inputs = authority
    h.storage.native = object()  # SQL transport seam; actual pump/keeper/writer classes
    request = h.api.submit(scope, h.context.actor, "concrete-lease")
    assert h.pump.tick("worker")
    assert h.api.get(request.build_id, h.context.actor).state.value == "succeeded"
    assert len(renewals) > 8 and {row.fence for row in renewals} == {1}
    assert (
        sum(event == "open" for event, _ in events)
        == sum(event == "close" for event, _ in events)
        == 4
    )
    assert not any(task.active for task in scheduler.tasks)
    if tight:
        assert h.storage.builds[request.build_id].expires_at_utc == raw_end


def test_real_native_deadline_callback_precedes_conversion_and_parsing(tmp_path, monkeypatch):
    import os

    if os.name != "nt":
        pytest.skip("synthetic Windows native file holds")
    from tests.unit.local_validation.dashboard.test_pinned_authority import pinned_case
    from cardbi.local_validation import source_authority as native

    authority, _, attempt, evidence, *_ = pinned_case(tmp_path)
    disclosed = []
    original = native.canonicalize_smartbi_csv

    def convert(*args, **kwargs):
        assert disclosed == [evidence.finished_at_utc + timedelta(days=30)]
        return original(*args, **kwargs)

    monkeypatch.setattr(native, "canonicalize_smartbi_csv", convert)
    with authority.hold_pinned(attempt, retention_limit=disclosed.append) as pin:
        pin.assert_identity()
    assert len(disclosed) == 1


def test_native_deadline_rejection_stops_conversion_and_preserves_keeper_error(
    tmp_path, monkeypatch
):
    import os

    if os.name != "nt":
        pytest.skip("synthetic Windows native file holds")
    from tests.unit.local_validation.dashboard.test_pinned_authority import pinned_case
    from cardbi.local_validation import source_authority as native

    authority, _, attempt, *_ = pinned_case(tmp_path)
    failure = LocalRepositoryError(LocalErrorCode.COMMIT_UNKNOWN)

    def reject(deadline):
        raise failure

    monkeypatch.setattr(
        native,
        "canonicalize_smartbi_csv",
        lambda *a, **k: pytest.fail("converted after lease veto"),
    )
    with pytest.raises(LocalRepositoryError) as error:
        with authority.hold_pinned(attempt, retention_limit=reject):
            pytest.fail("native lease veto ignored")
    assert error.value is failure
