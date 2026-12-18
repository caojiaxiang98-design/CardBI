"""Control routes never invoke a source or accept client-controlled report paths."""

import pytest

from tests.contract.test_local_api import BASE, client

PATH = BASE + "/dashboard/local-runs"


class Service:
    calls = None

    def __init__(self):
        self.calls = []

    def submit(self, body, actor, key):
        self.calls.append(("submit", body, key))
        return {"run_id": "a" * 32, "state": "queued"}

    def retry(self, identity, body, actor, key):
        self.calls.append(("retry", identity, body, key))
        return {"run_id": "b" * 32, "state": "queued"}

    def get(self, identity, actor):
        self.calls.append(("get", identity))
        return {"run_id": identity, "state": "running"}

    def list(self, actor):
        self.calls.append(("list",))
        return ()

    def report(self, identity, actor):
        self.calls.append(("report", identity))
        return b"<!doctype html><title>nonformal</title>"


def mounted(logged=True):
    from cardbi.local_validation.dashboard.local_runs.api import router
    test, ports, sessions = client(logged)
    service = Service()
    test.app.include_router(router(sessions, service))
    return test, ports, service


def test_post_is_only_control_and_retry_is_explicit_new_submission():
    test, ports, service = mounted()
    body = {"start_date": "2026-11-01", "end_date": "2026-11-02",
            "institution_ids": ["100570000001"], "accepted_once": True}
    assert test.post(PATH, json=body).status_code == 202
    assert test.post(PATH + "/" + "a" * 32 + "/retry", json={"accepted_once": True}).status_code == 202
    assert [call[0] for call in service.calls] == ["submit", "retry"]
    assert ports.source_calls == 0


@pytest.mark.parametrize("mode", ["anonymous", "csrf", "extra", "false", "duplicate", "path"])
def test_invalid_control_never_reaches_service(mode):
    test, ports, service = mounted(mode != "anonymous")
    if mode == "csrf":
        del test.headers["X-CSRF-Token"]
    body = {"accepted_once": mode != "false"}
    if mode == "extra":
        body["path"] = "private"
    path = PATH + "/" + ("invalid" if mode == "path" else "a" * 32) + "/retry"
    response = test.post(path, content=b'{"accepted_once":true,"accepted_once":true}',
                         headers={"Content-Type": "application/json"}) if mode == "duplicate" \
        else test.post(path, json=body)
    assert response.status_code in {401, 403, 422}
    assert service.calls == []
    assert ports.source_calls == 0


def test_readonly_session_can_poll_and_read_opaque_origin_report():
    test, ports, service = mounted()
    del test.headers["X-CSRF-Token"]
    assert test.get(PATH).status_code == 200
    assert test.get(PATH + "/" + "a" * 32).status_code == 200
    response = test.get(PATH + "/" + "a" * 32 + "/report")
    assert response.status_code == 200
    assert response.headers["Content-Security-Policy"] == "sandbox allow-scripts; frame-ancestors 'self'"
    assert ports.source_calls == 0
