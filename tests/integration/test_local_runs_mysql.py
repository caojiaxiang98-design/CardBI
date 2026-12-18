"""Opt-in MySQL ledger checks; DSNs point only to harness-owned cardbi_test objects."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import os
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from cardbi.local_validation.cli import _engine
from cardbi.local_validation.dashboard.local_runs.repository import LocalRunRepository
from cardbi.local_validation.repository import LocalRepositoryError
from tests.helpers.local_validation import principal

pytestmark = pytest.mark.skipif(not os.environ.get("CARDBI_RUN_TEST_CONTROL_DSN"),
                                reason="explicit isolated ledger harness required")


@pytest.fixture
def ports():
    engines = [_engine(os.environ["CARDBI_RUN_TEST_" + role + "_DSN"])
               for role in ("CONTROL", "WORKER", "READ")]
    clock = [datetime.now(UTC)]
    try:
        yield [LocalRunRepository(engine, lambda: clock[0]) for engine in engines], clock, engines
    finally:
        for engine in engines:
            engine.dispose()


def spec(day="2026-11-01", end="2026-11-02"):
    return {"start_date": day, "end_date": end,
            "institution_ids": ["100570000001"], "accepted_once": True}


def test_atomic_idempotency_explicit_retry_reuse_and_unknown_cleanup(ports):
    (web, worker, read), clock, _ = ports
    actor = principal()
    key = uuid4().hex
    with ThreadPoolExecutor(max_workers=2) as executor:
        values = list(executor.map(lambda _: web.submit(actor, spec(), key), range(2)))
    assert values[0]["run_id"] == values[1]["run_id"]
    assert values[0]["units"] == values[1]["units"]
    with pytest.raises(LocalRepositoryError):
        web.submit(actor, spec(end="2026-11-01"), key)
    run = worker.claim("test-worker")
    assert run and run["run_id"] == values[0]["run_id"]
    one, two = run["units"]
    worker.reserve_launch(one["attempt_id"], run["owner"])
    with pytest.raises(LocalRepositoryError):
        worker.reserve_launch(one["attempt_id"], run["owner"])
    worker.event(one["attempt_id"], run["owner"], "contained")
    worker.finish_unit(one["attempt_id"], run["owner"], state="ready", raw_sha256="a" * 64,
                       cleanup_confirmed=True)
    worker.reserve_launch(two["attempt_id"], run["owner"])
    worker.finish_unit(two["attempt_id"], run["owner"], state="failed", safe_error="SOURCE_FAILED",
                       cleanup_confirmed=True)
    worker.finish_run(run["run_id"], run["owner"], run["fence"], state="failed",
                      safe_error="SOURCE_FAILED")
    assert read.get(run["run_id"], actor)["state"] == "failed"

    retry = web.submit(actor, spec(), uuid4().hex, retry_of=run["run_id"])
    new = worker.claim("test-worker")
    assert new["run_id"] == retry["run_id"]
    first, second = new["units"]
    worker.finish_unit(first["attempt_id"], new["owner"], state="reused", raw_sha256="a" * 64,
                       reused_attempt_id=one["attempt_id"], cleanup_confirmed=True)
    worker.reserve_launch(second["attempt_id"], new["owner"])
    worker.finish_unit(second["attempt_id"], new["owner"], state="unknown",
                       safe_error="CLEANUP_UNKNOWN")
    worker.finish_run(new["run_id"], new["owner"], new["fence"], state="unknown",
                      safe_error="CLEANUP_UNKNOWN")
    assert read.get(new["run_id"], actor)["units"][1]["source_slot"] == 1
    with pytest.raises(LocalRepositoryError):
        worker.release_unknown(second["attempt_id"], actor.actor_ref,
                               containment_verified=False, active_process_count=0)
    worker.release_unknown(second["attempt_id"], actor.actor_ref,
                           containment_verified=True, active_process_count=0)
    assert read.get(new["run_id"], actor)["units"][1]["source_slot"] is None

    third = web.submit(actor, spec(), uuid4().hex, retry_of=new["run_id"])
    latest = worker.claim("test-worker")
    assert latest["run_id"] == third["run_id"]
    a, b = latest["units"]
    worker.finish_unit(a["attempt_id"], latest["owner"], state="reused", raw_sha256="a" * 64,
                       reused_attempt_id=one["attempt_id"], cleanup_confirmed=True)
    worker.reserve_launch(b["attempt_id"], latest["owner"])
    worker.finish_unit(b["attempt_id"], latest["owner"], state="ready", raw_sha256="b" * 64,
                       cleanup_confirmed=True)
    worker.finish_run(latest["run_id"], latest["owner"], latest["fence"], state="ready",
                      report_id="c" * 64)
    assert read.get(latest["run_id"], actor)["state"] == "ready"


def test_lease_expiry_does_not_replay_source_and_root_post_cannot_bypass_retry(ports):
    (web, worker, read), clock, _ = ports
    actor = principal()
    submitted = web.submit(actor, spec("2026-11-03", "2026-11-03"), uuid4().hex)
    run = worker.claim("test-expiry", lease_seconds=5)
    assert run["run_id"] == submitted["run_id"]
    item = run["units"][0]
    worker.reserve_launch(item["attempt_id"], run["owner"])
    clock[0] += timedelta(seconds=6)
    assert worker.claim("new-worker") is None
    assert read.get(run["run_id"], actor)["state"] == "unknown"
    assert read.get(run["run_id"], actor)["units"][0]["source_slot"] == 1
    assert worker.renew(run["run_id"], run["owner"], run["fence"]) is False
    worker.release_unknown(item["attempt_id"], actor.actor_ref,
                           containment_verified=True, active_process_count=0)
    web.submit(actor, spec("2026-11-03", "2026-11-03"), uuid4().hex)
    fresh = worker.claim("new-worker")
    with pytest.raises(LocalRepositoryError):
        worker.reserve_launch(fresh["units"][0]["attempt_id"], fresh["owner"])


def test_table_privileges_deny_source_writes_from_web_and_all_read_writes(ports):
    _, _, engines = ports
    control, worker, read = engines
    for engine, sql in ((control, "UPDATE local_dashboard_run_unit_v1 SET state='ready' WHERE 1=0"),
                         (read, "UPDATE local_dashboard_run_v1 SET state='ready' WHERE 1=0"),
                         (worker, "DELETE FROM local_dashboard_run_unit_v1 WHERE 1=0")):
        with pytest.raises(DBAPIError):
            with engine.begin() as connection:
                connection.execute(text(sql))
