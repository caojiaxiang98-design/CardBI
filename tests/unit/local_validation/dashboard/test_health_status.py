"""Trusted readiness is independent of dataset existence and measured after reads."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest

from cardbi.local_validation.dashboard.status import DashboardStatusService
from tests.helpers.local_validation import principal
from tests.unit.local_validation.dashboard.test_query import make_dataset
from tests.unit.local_validation.dashboard.test_query_service import Reader
from tests.unit.local_validation.dashboard.test_status import Latest

NOW = datetime(2026, 10, 27, tzinfo=UTC)


class Health:
    def __init__(self, result):
        self.result, self.calls = result, []

    def ready(self, actor, now):
        self.calls.append((actor, now))
        return self.result


@pytest.mark.parametrize("has_data", [False, True])
@pytest.mark.parametrize("ready", [False, True])
def test_cached_qualified_health_only_exposes_closed_readiness(has_data, ready):
    dataset = make_dataset()
    health = Health(ready)
    service = DashboardStatusService(
        Latest(dataset.snapshot_id if has_data else None),
        Reader(dataset),
        health=health,
        clock=lambda: NOW,
    )
    value = service.status(principal())
    assert value.worker_ready is ready and value.source_ready is ready
    assert value.formal_enabled is False
    assert value.snapshot_id == (dataset.snapshot_id if has_data else None)
    assert health.calls == [(principal(), NOW)]


def test_health_clock_taken_after_full_reader_exit():
    dataset = make_dataset()
    now = [NOW]

    class SlowReader:
        @contextmanager
        def hold(self, identity, actor):
            yield dataset
            now[0] += timedelta(seconds=16)

    health = Health(False)
    value = DashboardStatusService(
        Latest(dataset.snapshot_id),
        SlowReader(),
        health=health,
        clock=lambda: now[0],
    ).status(principal())
    assert not value.worker_ready
    assert health.calls[0][1] == NOW + timedelta(seconds=16)


@pytest.mark.parametrize("value", [1, "ready", None])
def test_nonboolean_health_cannot_enable_controls(value):
    health = Health(value)
    status = DashboardStatusService(
        Latest(None),
        Reader(make_dataset()),
        health=health,
        clock=lambda: NOW,
    ).status(principal())
    assert status.worker_ready is False and status.source_ready is False
