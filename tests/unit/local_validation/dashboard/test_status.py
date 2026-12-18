"""Latest published metadata is held and never probes a source or builds data."""

from dataclasses import replace
from datetime import UTC, datetime
import importlib
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import SQLAlchemyError

from cardbi.contracts.report_input import CapabilityState, SnapshotContractError
from tests.helpers.local_validation import principal
from tests.unit.local_validation.dashboard.test_query import make_dataset
from tests.unit.local_validation.dashboard.test_query_service import Reader


class Latest:
    def __init__(self, identity):
        self.identity = identity
        self.calls = []

    def latest_snapshot(self, actor, now):
        self.calls.append(actor.actor_ref)
        return self.identity


def service(latest, reader):
    module = importlib.import_module("cardbi.local_validation.dashboard.status")
    return module.DashboardStatusService(
        latest, reader, clock=lambda: datetime(2026, 10, 27, tzinfo=UTC)
    )


def test_no_snapshot_is_unavailable_not_zero_and_no_hold():
    reader = Reader(make_dataset())
    value = service(Latest(None), reader).status(principal())
    assert value.state is CapabilityState.UNAVAILABLE
    assert value.snapshot_id is None and value.coverage is None and value.scope is None
    assert value.worker_ready is False and value.source_ready is False
    assert value.formal_enabled is False and not reader.calls


def test_latest_status_uses_authenticated_held_dataset():
    dataset = make_dataset()
    reader = Reader(dataset)
    latest = Latest(dataset.snapshot_id)
    value = service(latest, reader).status(principal())
    assert value.state is CapabilityState.AVAILABLE
    assert value.dataset_sha256 == dataset.dataset_sha256
    assert value.scope == dataset.scope and value.coverage.current_complete
    assert len(reader.calls) == 1 and len(latest.calls) == 1


def test_status_hold_exit_expiry_is_not_hidden():
    dataset = make_dataset()
    with pytest.raises(SnapshotContractError):
        service(Latest(dataset.snapshot_id), Reader(dataset, True)).status(principal())


def test_latest_statement_is_published_scoped_bounded_and_parameterized():
    module = importlib.import_module("cardbi.local_validation.dashboard.query_repository")
    actor = replace(principal(), actor_ref="owner' OR 'x'='x")
    statement = module.latest_snapshot_statement(actor, datetime(2026, 10, 27, tzinfo=UTC))
    compiled = statement.compile(dialect=mysql.dialect())
    sql = str(compiled)
    assert actor.actor_ref not in sql and actor.actor_ref in compiled.params.values()
    assert "local_dashboard_publication" in sql and "local_dashboard_pointer" in sql
    assert "EXISTS" in sql and "LIMIT" in sql
    assert "local_ods" not in sql and "local_source" not in sql


def test_latest_repository_driver_failure_is_closed():
    module = importlib.import_module("cardbi.local_validation.dashboard.query_repository")

    def fail():
        raise SQLAlchemyError("synthetic-private-driver-message")

    engine = SimpleNamespace(dialect=SimpleNamespace(name="mysql"), connect=fail)
    with pytest.raises(SnapshotContractError) as failure:
        module.MySqlDashboardLatest(engine).latest_snapshot(
            principal(), datetime(2026, 10, 27, tzinfo=UTC)
        )
    assert "synthetic-private" not in str(failure.value)
