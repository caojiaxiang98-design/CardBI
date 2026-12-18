"""Guard protocol tests only; never start the full synthetic probe in pytest."""

from tests.performance import dashboard_probe as probe


def test_completed_budget_failure_stops_before_next_query():
    events = []
    called = []

    def operation():
        called.append(True)
        return object()

    ticks = iter((10.0, 15.01))
    result = probe.timed_operation(events.append, "cold", operation, clock=lambda: next(ticks))
    assert result is None and len(called) == 1
    assert events[-1]["status"] == "FAIL_BUDGET"
    assert events[-1]["seconds"] > 5
    assert events[-1]["completed"] is True
    assert probe.BUDGETS["query"] == 3 and probe.BUDGETS["cold"] == 5


def test_success_keeps_actual_result_for_oracle():
    events = []
    expected = object()
    ticks = iter((0.0, 2.0))
    assert (
        probe.timed_operation(events.append, "query", lambda: expected, clock=lambda: next(ticks))
        is expected
    )
    assert events[-1]["seconds"] == 2 and events[-1]["completed"] is True


def test_supervisor_deadline_only_terminates_owned_child():
    class Pipe:
        def __init__(self):
            self.messages = [{"event": "start", "stage": "cold", "started": 0.0}]

        def poll(self, timeout):
            return bool(self.messages)

        def recv(self):
            return self.messages.pop(0)

    class Owned:
        pid = 12345
        exitcode = None

        def __init__(self):
            self.stopped = False

        def is_alive(self):
            return not self.stopped

        def terminate(self):
            self.stopped = True

        def join(self, timeout):
            pass

    child = Owned()
    ticks = iter((0.0, 5.5))
    events = []
    assert probe.supervise(child, Pipe(), events.append, clock=lambda: next(ticks)) == 1
    assert child.stopped
    failure = events[-1]
    assert failure["status"] == "FAIL_DEADLINE"
    assert failure["completed"] is False and failure["owned_pid"] == 12345
    assert failure["elapsed_lower_bound_seconds"] > 5
    assert failure["p95"] == "UNRUN"
