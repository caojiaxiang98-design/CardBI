"""No database: MySQL compilation and scripted repository contract checks."""

from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from unittest.mock import MagicMock
from hashlib import sha256
import json

import pytest
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateTable

from cardbi.contracts.access import ApplicationRole, Principal
from cardbi.local_validation.repository import LocalRepositoryError


NOW = datetime(2026, 11, 5, tzinfo=UTC)
ACTOR = Principal("admin", ApplicationRole.ADMINISTRATOR, ("100570000001",))
SPEC = {"start_date": "2026-11-01", "end_date": "2026-11-01",
        "institution_ids": ["100570000001"], "accepted_once": True}


def run(**changes):
    return dict(run_id="a" * 32, actor_ref="admin", window_start=date(2026, 11, 1),
                window_end=date(2026, 11, 1), institution_ids=["100570000001"],
                state="running", owner="b" * 32, fence=1, lease_seconds=60,
                lease_expires_at_utc=NOW + timedelta(seconds=60), created_at_utc=NOW,
                updated_at_utc=NOW, report_id=None, safe_error=None, parent_run_id=None,
                **changes)


def unit():
    return dict(unit_id="c" * 32, run_id="a" * 32, attempt_id="d" * 32,
                institution_id="100570000001", business_date=date(2026, 11, 1),
                state="pending", source_slot=None, raw_sha256=None, safe_error=None,
                reused_attempt_id=None, prior_attempt_id=None)


class ScriptedEngine:
    def __init__(self, *rows):
        self.rows = list(rows)
        self.statements = []

    def execution_options(self, **options):
        assert options == {"isolation_level": "REPEATABLE READ"}
        return self

    @contextmanager
    def begin(self):
        yield self

    def execute(self, statement):
        self.statements.append(statement)
        result = MagicMock()
        result.rowcount = 1
        if statement.is_select:
            value = self.rows.pop(0)
            result.mappings.return_value.first.return_value = value
            result.mappings.return_value.all.return_value = value if isinstance(value, list) else []
        return result


def test_schema_is_three_mysql_innodb_tables():
    from cardbi.local_validation.dashboard.local_runs.schema import metadata
    assert set(metadata.tables) == {"local_dashboard_run_v1", "local_dashboard_run_unit_v1",
                                    "local_dashboard_run_event_v1"}
    ddl = "\n".join(str(CreateTable(t).compile(dialect=mysql.dialect()))
                    for t in metadata.sorted_tables)
    assert "InnoDB" in ddl and "utf8mb4" in ddl
    assert "source_slot" in ddl and "UNIQUE (institution_id, business_date, source_slot)" in ddl


def test_constructor_has_no_io_and_invalid_scope_never_connects():
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    engine = MagicMock()
    repo = Repo(engine, lambda: NOW)
    engine.assert_not_called()
    engine.execution_options.assert_called_once_with(isolation_level="REPEATABLE READ")
    engine.connect.assert_not_called()
    for bad in ({**SPEC, "accepted_once": False}, {**SPEC, "end_date": "2026-11-06"},
                {**SPEC, "start_date": "2026-08-01"}, {**SPEC, "path": "SECRET"}):
        with pytest.raises(LocalRepositoryError):
            repo.submit(ACTOR, bad, "key")
    engine.begin.assert_not_called()


def test_get_public_result_omits_owner_and_requires_actor_scope():
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    engine = ScriptedEngine(run(), [unit()])
    result = Repo(engine, lambda: NOW).get("a" * 32, ACTOR)
    assert "owner" not in result and "fence" not in result
    assert result["coverage"] == "unverified" and result["nonformal"] is True
    assert result["units"][0]["business_date"] == "2026-11-01"
    other = Principal("other", ApplicationRole.ADMINISTRATOR, ACTOR.institution_ids)
    with pytest.raises(LocalRepositoryError) as caught:
        Repo(ScriptedEngine(run()), lambda: NOW).get("a" * 32, other)
    assert caught.value.status_code == 403


def test_reserve_once_under_lease_and_never_repeat_reserved():
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    engine = ScriptedEngine(unit(), run(), unit(), None)
    result = Repo(engine, lambda: NOW).reserve_launch("d" * 32, "b" * 32)
    assert result["state"] == "reserved"
    update = next(s for s in engine.statements if s.is_update)
    assert update.compile().params["source_slot"] == 1
    reserved = {**unit(), "state": "reserved", "source_slot": 1}
    with pytest.raises(LocalRepositoryError):
        Repo(ScriptedEngine(reserved, run(), reserved), lambda: NOW).reserve_launch(
            "d" * 32, "b" * 32)


def test_expired_or_wrong_fence_cannot_mutate():
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    expired = {**run(), "lease_expires_at_utc": NOW}
    with pytest.raises(LocalRepositoryError):
        Repo(ScriptedEngine(unit(), expired), lambda: NOW).reserve_launch("d" * 32, "b" * 32)
    assert Repo(ScriptedEngine(run()), lambda: NOW).renew("a" * 32, "b" * 32, 2) is False


@pytest.mark.parametrize("state,cleanup,expected", [
    ("unknown", True, 1), ("failed", False, 1), ("failed", True, None),
    ("ready", True, None),
])
def test_finish_preserves_uncertain_source_slot(state, cleanup, expected):
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    reserved = {**unit(), "state": "reserved", "source_slot": 1}
    engine = ScriptedEngine(reserved, run(), reserved)
    Repo(engine, lambda: NOW).finish_unit("d" * 32, "b" * 32, state=state,
        raw_sha256="e" * 64 if state == "ready" else None, confirmed_cleanup=cleanup)
    statement = next(s for s in engine.statements if s.is_update)
    assert statement.compile().params["source_slot"] == expected


def test_ready_run_requires_report_and_all_units_successful():
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    with pytest.raises(LocalRepositoryError):
        Repo(ScriptedEngine(run(), [unit()]), lambda: NOW).finish_run(
            "a" * 32, "b" * 32, 1, state="ready", report_id="e" * 64)
    with pytest.raises(LocalRepositoryError):
        Repo(ScriptedEngine(), lambda: NOW).finish_run(
            "a" * 32, "b" * 32, 1, state="ready")


def test_audit_actions_are_closed_and_cannot_store_secrets():
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    engine = MagicMock()
    with pytest.raises(LocalRepositoryError):
        Repo(engine, lambda: NOW).event("d" * 32, "b" * 32, "mysql://SECRET")
    engine.begin.assert_not_called()


def test_stale_claim_marks_unknown_without_replaying_reserved_units():
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    engine = ScriptedEngine(run(), None)
    assert Repo(engine, lambda: NOW).claim("worker") is None
    updates = [statement.compile().params for statement in engine.statements if statement.is_update]
    assert all(values["state"] == "unknown" for values in updates)
    assert not any("source_slot" in values for values in updates)
    sql = str(engine.statements[0].compile(dialect=mysql.dialect()))
    assert "SKIP LOCKED" in sql and "LIMIT" in sql


def test_same_key_different_payload_or_parent_fails_closed():
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    previous = {**run(), "payload_sha256": "0" * 64}
    with pytest.raises(LocalRepositoryError):
        Repo(ScriptedEngine(previous), lambda: NOW).submit(ACTOR, SPEC, "same-key")


def test_existing_validated_artifact_reuse_does_not_reserve_source():
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    engine = ScriptedEngine(unit(), run(), unit())
    Repo(engine, lambda: NOW).reuse_existing("d" * 32, "b" * 32,
        source_attempt_id="e" * 32, raw_sha256="f" * 64, fence=1)
    values = next(s for s in engine.statements if s.is_update).compile().params
    assert values["state"] == "reused" and values["source_slot"] is None
    assert values["reused_attempt_id"] == "e" * 32


def test_retry_reuse_points_to_original_artifact_not_unlaunched_parent_attempt():
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    current = {**unit(), "prior_attempt_id": "e" * 32}
    parent = {**unit(), "attempt_id": "e" * 32, "run_id": "9" * 32,
              "state": "reused", "reused_attempt_id": "f" * 32, "raw_sha256": "8" * 64}
    parent_run = {**run(), "parent_run_id": "9" * 32}
    engine = ScriptedEngine(current, parent_run, current, parent)
    Repo(engine, lambda: NOW).finish_unit("d" * 32, "b" * 32, state="reused",
        reused_attempt_id="f" * 32, raw_sha256="8" * 64, cleanup_confirmed=True)


@pytest.mark.parametrize("verified,count", [(False, 0), (True, 1), (True, False)])
def test_unknown_release_requires_real_confirmed_cleanup(verified, count):
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    engine = MagicMock()
    with pytest.raises(LocalRepositoryError):
        Repo(engine, lambda: NOW).release_unknown("d" * 32, "admin",
            containment_verified=verified, active_process_count=count)
    engine.begin.assert_not_called()


def test_unknown_release_keeps_old_failure_state_and_audits():
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    old = {**unit(), "state": "unknown", "source_slot": 1}
    terminal = {**run(), "state": "unknown", "owner": None, "lease_expires_at_utc": None}
    engine = ScriptedEngine(old, terminal, old)
    Repo(engine, lambda: NOW).release_unknown("d" * 32, "admin",
        containment_verified=True, active_process_count=0)
    values = next(s for s in engine.statements if s.is_update).compile().params
    assert values["source_slot"] is None and "state" not in values
    assert any(s.is_insert and s.table.name.endswith("event_v1") for s in engine.statements)


def submitted_row(retry_of=None):
    payload = sha256(json.dumps([SPEC["start_date"], SPEC["end_date"],
        SPEC["institution_ids"], True, retry_of], separators=(",", ":")).encode()).hexdigest()
    return {**run(), "state": "queued", "payload_sha256": payload, "parent_run_id": retry_of}


def test_expired_queued_budget_is_failed_not_claimed():
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    old = {**run(), "state": "queued", "created_at_utc": NOW - timedelta(seconds=600)}
    engine = ScriptedEngine(None, old)
    assert Repo(engine, lambda: NOW).claim("worker") is None
    values = next(s for s in engine.statements if s.is_update).compile().params
    assert values["state"] == "failed" and values["safe_error"] == "PLAN_EXPIRED"


def test_queue_limit_rejects_new_work_but_exempts_idempotent_replay():
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    engine = ScriptedEngine(submitted_row(), [], [{"run_id": str(i)} for i in range(20)])
    with pytest.raises(LocalRepositoryError) as caught:
        Repo(engine, lambda: NOW).submit(ACTOR, SPEC, "key")
    assert caught.value.code.value == "LIMIT_EXCEEDED"
    replay = ScriptedEngine(submitted_row(), [unit()])
    assert Repo(replay, lambda: NOW).submit(ACTOR, SPEC, "key")["units"]
    assert not replay.rows


def test_successful_run_cannot_be_retried():
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    parent_id = "9" * 32
    parent = {**run(), "state": "ready"}
    engine = ScriptedEngine(submitted_row(parent_id), [], [], parent)
    with pytest.raises(LocalRepositoryError) as caught:
        Repo(engine, lambda: NOW).submit(ACTOR, SPEC, "key", retry_of=parent_id)
    assert caught.value.code.value == "RETRY_CONFIRMATION_REQUIRED"


def test_cannot_reconcile_another_actors_unknown_attempt():
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    old = {**unit(), "state": "unknown", "source_slot": 1}
    engine = ScriptedEngine(old, {**run(), "state": "unknown"}, old)
    with pytest.raises(LocalRepositoryError) as caught:
        Repo(engine, lambda: NOW).release_unknown("d" * 32, "other",
            containment_verified=True, active_process_count=0)
    assert caught.value.status_code == 403
    assert not any(statement.is_update for statement in engine.statements)


def test_safe_error_is_closed_before_any_write():
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    engine = MagicMock()
    with pytest.raises(LocalRepositoryError):
        Repo(engine, lambda: NOW).finish_unit("d" * 32, "b" * 32, state="failed",
                                             safe_error="PRIVATE_DSN")
    engine.execution_options.return_value.begin.assert_not_called()


@pytest.mark.parametrize("prior_state", ["failed", "unknown"])
def test_root_run_cannot_bypass_explicit_retry_after_prior_reserved_failure(prior_state):
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    prior = {**unit(), "unit_id": "e" * 32, "state": prior_state,
             "reserved_at_utc": NOW - timedelta(seconds=30), "source_slot": None}
    engine = ScriptedEngine(unit(), run(), unit(), prior)
    with pytest.raises(LocalRepositoryError) as caught:
        Repo(engine, lambda: NOW).reserve_launch("d" * 32, "b" * 32)
    assert caught.value.code.value == "RETRY_CONFIRMATION_REQUIRED"
    assert not any(statement.is_update for statement in engine.statements)


def test_explicit_parent_retry_can_reserve_after_cleanup_release():
    from cardbi.local_validation.dashboard.local_runs.repository import Repo
    retry = {**run(), "parent_run_id": "9" * 32}
    engine = ScriptedEngine(unit(), retry, unit())
    result = Repo(engine, lambda: NOW).reserve_launch("d" * 32, "b" * 32)
    assert result["state"] == "reserved" and result["source_slot"] == 1

