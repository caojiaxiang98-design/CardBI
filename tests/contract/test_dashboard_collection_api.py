"""HTTP collection delegation only; synthetic service has no source capability."""

from datetime import timedelta

import pytest

from cardbi.local_validation.dashboard.contracts import CollectionState, CollectionStatus
from tests.contract.test_local_api import BASE, WRITE, client
from tests.helpers.local_validation import NOW, AUB
from tests.unit.local_validation.dashboard.test_query import make_dataset
from tests.unit.local_validation.dashboard.test_query_service import Reader
from cardbi.local_validation.dashboard.query import DashboardQueryService

PREFIX = BASE + "/dashboard"


class Collections:
    def __init__(self):
        self.calls = []
        self.value = CollectionStatus(
            "synthetic-collection", CollectionState.QUEUED, NOW, NOW + timedelta(seconds=600)
        )

    def submit(self, spec, actor, key, correlation):
        self.calls.append(("submit", spec, actor, key, correlation))
        return self.value

    def get(self, identity, actor):
        self.calls.append(("get", identity, actor))
        return self.value


def mounted(logged_in=True):
    from cardbi.local_validation.dashboard.api import router

    test, ports, sessions = client(logged_in)
    collections = Collections()
    reads = DashboardQueryService(
        Reader(make_dataset()), cursor_key=b"synthetic-api-key-32bytes-exactly!"
    )
    test.app.include_router(router(sessions, reads, collections=collections))
    body = {
        "scope": {
            "window": {"start": "2026-10-17", "end": "2026-10-17"},
            "institution_ids": [AUB],
        },
        "accepted_once": True,
    }
    return test, ports, collections, body


def test_submit_delegates_durable_request_only_and_returns_closed_status():
    test, ports, service, body = mounted()
    response = test.post(PREFIX + "/collect", json=body)
    assert response.status_code == 202, response.text
    value = response.json()
    assert value["collection"]["request_id"] == "synthetic-collection"
    assert set(value) == {"collection", "correlation_id"}
    assert set(value["collection"]) == {
        "request_id",
        "state",
        "submitted_at",
        "consent_expires_at",
        "plan_id",
        "job_id",
        "snapshot_id",
        "safe_error",
        "version",
    }
    assert len(service.calls) == 1
    kind, spec, actor, key, correlation = service.calls[0]
    assert kind == "submit" and spec.accepted_once
    assert actor.actor_ref and key == "synthetic-key"
    assert correlation == response.headers["X-Correlation-ID"] == value["correlation_id"]
    assert ports.calls == [] and ports.source_calls == 0


@pytest.mark.parametrize(
    "mode", ["anonymous", "csrf", "origin", "key", "query", "body", "formal", "consent"]
)
def test_invalid_collection_never_reaches_service(mode):
    test, ports, service, body = mounted(mode != "anonymous")
    path, headers = PREFIX + "/collect", {}
    if mode == "csrf":
        del test.headers["X-CSRF-Token"]
    elif mode == "origin":
        headers = WRITE | {"Origin": "https://hostile.invalid"}
    elif mode == "key":
        del test.headers["Idempotency-Key"]
    elif mode == "query":
        path += "?extra=1"
    elif mode == "body":
        body["extra"] = True
    elif mode == "formal":
        body["mode"] = "formal"
    elif mode == "consent":
        body["accepted_once"] = False
    assert test.post(path, json=body, headers=headers).status_code in {401, 403, 422}
    assert service.calls == [] and ports.calls == [] and ports.source_calls == 0


def test_get_requires_session_but_no_csrf_and_only_delegates_actor_bound_poll():
    test, ports, service, _ = mounted()
    del test.headers["X-CSRF-Token"]
    response = test.get(PREFIX + "/collections/synthetic-collection")
    assert response.status_code == 200, response.text
    assert service.calls[0][0:2] == ("get", "synthetic-collection")
    assert service.calls[0][2].actor_ref
    assert ports.calls == [] and ports.source_calls == 0
    service.calls.clear()
    assert test.get(PREFIX + "/collections/synthetic-collection?extra=1").status_code == 422
    assert service.calls == []
