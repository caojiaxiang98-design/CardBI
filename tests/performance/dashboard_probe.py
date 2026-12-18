"""Explicit single synthetic probe. Import/pytest never starts a 200k build."""

import argparse
import json
import multiprocessing
from pathlib import Path
import platform
import tempfile
from time import perf_counter

BUDGETS = {
    "startup": 30.0,
    "build": 600.0,
    "validate": 120.0,
    "cold": 5.0,
    "query": 3.0,
    "oracle": 120.0,
}
DEADLINE_GRACE = 0.25  # supervisor scheduling allowance, NOT a relaxed passing budget


def timed_operation(send, stage, operation, *, clock=perf_counter):
    started = clock()
    send({"event": "start", "stage": stage, "started": started})
    value = operation()
    elapsed = clock() - started
    passed = elapsed <= BUDGETS[stage]
    send(
        {
            "event": "result",
            "stage": stage,
            "seconds": elapsed,
            "completed": True,
            "status": "WITHIN_BUDGET" if passed else "FAIL_BUDGET",
            "budget_seconds": BUDGETS[stage],
            "p95": "UNRUN",
        }
    )
    return value if passed else None


def _worker(connection):
    # Deferred import: parent startup and test collection do not build a fixture.
    from tests.performance.test_dashboard_baseline import (
        make_baseline_fixture,
        make_cases,
        project_case,
        assert_view_reconciles,
    )

    send = connection.send
    try:
        fixture = timed_operation(send, "build", make_baseline_fixture)
        if fixture is None:
            return
        assert len(fixture.bundle.rows) == len(fixture.dataset.members) == 200000
        assert fixture.dataset.cell_count <= 100000
        assert len({r.record.candidate_key_digest for r in fixture.bundle.rows}) == 200000
        assert len(fixture.bundle.evidence) == 62
        assert len({r.channel for r in fixture.oracle}) == 16
        assert len({r.owning for r in fixture.oracle}) == 64
        assert len({(r.institution, r.merchant) for r in fixture.oracle}) == 5000
        assert {r.currency for r in fixture.oracle} == {"USD", "HKD", "PHP"}
        send(
            {
                "event": "fixture",
                "synthetic": True,
                "rows": 200000,
                "cells": fixture.dataset.cell_count,
                "build_seconds": fixture.build_seconds,
                "fixture_seconds": fixture.fixture_seconds,
                "dataset_sha256": fixture.dataset.dataset_sha256,
            }
        )

        def validate():
            fixture.dataset.revalidate()
            return True

        if timed_operation(send, "validate", validate) is None:
            return
        cases = make_cases(fixture)
        # Exactly one cold and at most one subsequent query; no warmup/repeat loop.
        for stage, case in (("cold", cases[0]), ("query", cases[1])):
            view = timed_operation(send, stage, lambda: project_case(fixture, case))
            if view is None:
                return

            def reconcile():
                assert_view_reconciles(view, fixture.oracle, case.query)
                return True

            if timed_operation(send, "oracle", reconcile) is None:
                return
            send(
                {
                    "event": "reconciled",
                    "case": case.name,
                    "counts_and_per_currency": True,
                    "query_sha256": view.query_sha256,
                }
            )
        send(
            {
                "event": "done",
                "status": "SINGLE_PROBE_WITHIN_BUDGET",
                "p95": "UNRUN",
                "end_to_end": False,
            }
        )
    except BaseException as exc:
        send({"event": "error", "status": "FAIL_ERROR", "type": type(exc).__name__, "p95": "UNRUN"})
    finally:
        connection.close()


def _stop_owned(child):
    if child.is_alive():
        child.terminate()  # only the Process handle created by this invocation
        child.join(5)
        if child.is_alive():
            child.kill()
            child.join(5)


def supervise(child, connection, emit, *, clock=perf_counter):
    stage, started = "startup", clock()
    while True:
        if connection.poll(0.05):
            try:
                event = connection.recv()
            except EOFError:
                event = {"event": "error", "status": "FAIL_CHILD_EOF", "p95": "UNRUN"}
            emit(event)
            if event["event"] == "start":
                stage, started = event["stage"], event["started"]
            elif event.get("status", "").startswith("FAIL"):
                _stop_owned(child)
                return 1
            elif event["event"] == "done":
                child.join(5)
                return 0 if child.exitcode == 0 else 1
        elapsed = clock() - started
        if elapsed > BUDGETS[stage] + DEADLINE_GRACE:
            _stop_owned(child)
            emit(
                {
                    "event": "deadline",
                    "stage": stage,
                    "status": "FAIL_DEADLINE",
                    "completed": False,
                    "elapsed_lower_bound_seconds": elapsed,
                    "budget_seconds": BUDGETS[stage],
                    "owned_pid": child.pid,
                    "owned_child_stopped": not child.is_alive(),
                    "p95": "UNRUN",
                }
            )
            return 1
        if not child.is_alive() and not connection.poll(0):
            emit(
                {
                    "event": "error",
                    "status": "FAIL_CHILD_EXIT",
                    "exitcode": child.exitcode,
                    "p95": "UNRUN",
                }
            )
            return 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-single-200k", action="store_true", required=True)
    parser.parse_args()
    ledger = Path(__file__).resolve().parents[2] / ".superpowers/sdd/2026-10-26-sample-dashboard"
    directory = Path(tempfile.mkdtemp(prefix="task8-single-probe-", dir=ledger))
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    child = context.Process(target=_worker, args=(sender,), name="cardbi-owned-synthetic-probe")
    with (directory / "events.jsonl").open("x", encoding="utf8") as output:

        def emit(event):
            line = json.dumps(event, ensure_ascii=False, sort_keys=True)
            output.write(line + "\n")
            output.flush()
            print(line, flush=True)

        emit(
            {
                "event": "machine",
                "platform": platform.platform(),
                "python": platform.python_version(),
                "processor": platform.processor(),
                "output": str(directory),
                "p95": "UNRUN",
            }
        )
        child.start()
        sender.close()
        emit({"event": "owned_child", "pid": child.pid})
        try:
            return supervise(child, receiver, emit)
        finally:
            _stop_owned(child)
            receiver.close()
            emit(
                {
                    "event": "cleanup",
                    "owned_pid": child.pid,
                    "owned_child_stopped": not child.is_alive(),
                    "exitcode": child.exitcode,
                }
            )


if __name__ == "__main__":
    raise SystemExit(main())
