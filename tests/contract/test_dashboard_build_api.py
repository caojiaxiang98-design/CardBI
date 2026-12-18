"""Analysis-build HTTP delegates offline work; does not acquire source budget."""

from datetime import date, timedelta

import pytest

from cardbi.contracts.report_input import DateWindow
from cardbi.local_validation.dashboard.build_contracts import BuildState, BuildStatus
from cardbi.local_validation.dashboard.contracts import DashboardScope
from cardbi.local_validation.dashboard.query import DashboardQueryService
from tests.contract.test_local_api import BASE, client
from tests.helpers.local_validation import NOW, AUB, SWIFTPASS
from tests.unit.local_validation.dashboard.test_query import make_dataset
from tests.unit.local_validation.dashboard.test_query_service import Reader

PREFIX = BASE + "/dashboard"


class Builds:
    def __init__(self):
        self.calls = []

    def submit(self, scope, actor, key):
        self.calls.append(("submit", scope, actor, key))
        return BuildStatus(
            "synthetic-build", BuildState.QUEUED, scope, NOW + timedelta(hours=1), None
        )

    def get(self, identity, actor):
        self.calls.append(("get", identity, actor))
        return BuildStatus(identity, BuildState.QUEUED, scope(), NOW + timedelta(hours=1), None)


def scope():
    return DashboardScope(DateWindow(date(2026, 10, 1), date(2026, 10, 31)), None, (AUB, SWIFTPASS))


def body():
    return {
        "scope": {
            "window": {"start": "2026-10-01", "end": "2026-10-31"},
            "institution_ids": [AUB, SWIFTPASS],
        }
    }


def mounted(logged_in=True):
    from cardbi.local_validation.dashboard.api import router

    test, ports, sessions = client(logged_in)
    builds = Builds()
    reader = Reader(make_dataset())
    reads = DashboardQueryService(reader, cursor_key=b"synthetic-api-key-32bytes-exactly!")
    test.app.include_router(router(sessions, reads, builds=builds))
    return test, ports, reader, builds


def test_explicit_31_day_offline_build_and_actor_bound_poll_do_not_query_or_collect():
    test, ports, reader, service = mounted()
    response = test.post(PREFIX + "/analysis-builds", json=body())
    assert response.status_code == 202, response.text
    value = response.json()
    assert set(value) == {"build", "correlation_id"}
    assert set(value["build"]) == {
        "build_id",
        "state",
        "scope",
        "expires_at_utc",
        "snapshot_id",
        "version",
    }
    assert value["build"]["version"] == "cardbi.dashboard-build-status.v1"
    assert value["build"]["state"] == "queued" and value["build"]["snapshot_id"] is None
    assert service.calls[0][1] == scope() and service.calls[0][-1] == "synthetic-key"
    del test.headers["X-CSRF-Token"]
    assert test.get(PREFIX + "/analysis-builds/synthetic-build").status_code == 200
    assert service.calls[-1][0:2] == ("get", "synthetic-build")
    assert ports.calls == [] and ports.source_calls == 0 and reader.calls == []


@pytest.mark.parametrize("mode", ["anonymous", "csrf", "key", "extra", "query", "range"])
def test_build_rejected_before_service(mode):
    test, _, _, service = mounted(mode != "anonymous")
    path, payload = PREFIX + "/analysis-builds", body()
    if mode == "csrf":
        del test.headers["X-CSRF-Token"]
    elif mode == "key":
        del test.headers["Idempotency-Key"]
    elif mode == "extra":
        payload["accepted_once"] = True
    elif mode == "query":
        path += "?source=arbitrary"
    elif mode == "range":
        payload["scope"]["window"]["end"] = "2026-11-01"
    assert test.post(path, json=payload).status_code in {401, 403, 422}
    assert service.calls == []
