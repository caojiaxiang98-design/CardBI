import importlib
import pytest
from cardbi.local_validation.dashboard.query import DashboardQueryService
from tests.contract.test_local_dashboard_api import PREFIX, mounted as old_mounted
from tests.contract.test_local_api import client, WRITE
from tests.contract.test_dashboard_request_models import query_body
from tests.unit.local_validation.dashboard.test_query import make_dataset
from tests.unit.local_validation.dashboard.test_query_service import Reader


def mounted(logged_in=True):
    test, ports, sessions = client(logged_in)
    reader = Reader(make_dataset())
    reads = DashboardQueryService(reader, cursor_key=b"synthetic-api-key-32bytes-exactly!")
    api = importlib.import_module("cardbi.local_validation.dashboard.api")
    test.app.include_router(api.router(sessions, reads, options_batch=True))
    body = query_body()
    body["selection"]["payment_channel_ids"] = []
    body["selection"]["merchant_keys"] = []
    body["snapshot_id"] = reader.dataset.snapshot_id
    return test, ports, reader, body


def test_batch_wire_and_old_more_parity():
    test, ports, reader, body = mounted()
    response = test.post(PREFIX + "/options-batch", json={"query": body, "limit": 1})
    assert response.status_code == 200, response.text
    value = response.json()
    assert set(value) == {"batch", "correlation_id"}
    batch = value["batch"]
    assert set(batch) == {"version", "snapshot_id", "dataset_sha256", "query_sha256", "pages"}
    assert len(reader.calls) == 1
    assert len(batch["pages"]) == 7
    for dimension, page in batch["pages"].items():
        single = test.post(
            PREFIX + "/options", json={"query": body, "dimension": dimension, "limit": 1}
        )
        assert single.json()["page"] == page
    assert ports.source_calls == 0 and ports.calls == []


@pytest.mark.parametrize(
    "extra", [{"after": None}, {"dimensions": []}, {"limit": True}, {"limit": 0}, {"limit": 101}]
)
def test_closed_batch_body_before_hold(extra):
    test, _, reader, body = mounted()
    assert test.post(PREFIX + "/options-batch", json={"query": body} | extra).status_code == 422
    assert not reader.calls


def test_default_disabled_and_auth_before_hold():
    old, _, _, body = old_mounted()
    assert old.post(PREFIX + "/options-batch", json={"query": body}).status_code == 404
    test, _, reader, body = mounted(False)
    assert test.post(PREFIX + "/options-batch", json={"query": body}).status_code == 401
    assert not reader.calls
    test, _, reader, body = mounted()
    assert (
        test.post(
            PREFIX + "/options-batch",
            json={"query": body},
            headers=WRITE | {"Origin": "https://hostile.invalid"},
        ).status_code
        == 403
    )
    del test.headers["X-CSRF-Token"]
    assert test.post(PREFIX + "/options-batch", json={"query": body}).status_code == 403
    assert not reader.calls


def test_read_capability_is_separate_and_default_false():
    import json
    import re
    from tests.contract.test_local_pages import mounted, UI

    html = mounted()[0].get(UI + "/dashboard").text
    match = re.search(r'id="dashboard-read-capabilities"[^>]*>(.*?)</script>', html, re.S)
    assert match is not None
    assert json.loads(match[1]) == {"options_batch": False}


def test_actual_compose_advertises_batch_without_connecting(tmp_path, monkeypatch):
    from sqlalchemy.engine import Engine
    from fastapi.testclient import TestClient
    from cardbi.local_validation import cli
    from cardbi.local_validation.dashboard.runtime_web import DashboardWebConfiguration
    from cardbi.local_validation.settings import LocalReportReadSettings
    from tests.contract.test_local_api import settings, _MemoryLoop, WRITE
    from tests.helpers.local_validation import principal

    monkeypatch.setattr(Engine, "connect", lambda *a, **k: pytest.fail("SQL"))
    runtime = cli.build_console(
        settings(),
        LocalReportReadSettings(tmp_path, tmp_path / "reports"),
        principal(),
        dashboard=DashboardWebConfiguration(b"x" * 32),
    )
    try:
        with TestClient(
            runtime.app,
            base_url="http://127.0.0.1:8091",
            backend_options={"loop_factory": _MemoryLoop},
        ) as test:
            test.headers.update(WRITE)
            assert test.post(PREFIX + "/options-batch").status_code == 401
    finally:
        runtime.close()


def test_duplicate_json_and_query_parameters_fail_closed():
    import json

    test, _, reader, body = mounted()
    raw = '{"query":' + json.dumps(body) + ',"limit":1,"limit":2}'
    assert (
        test.post(
            PREFIX + "/options-batch", content=raw, headers={"Content-Type": "application/json"}
        ).status_code
        == 422
    )
    assert test.post(PREFIX + "/options-batch?limit=1", json={"query": body}).status_code == 422
    assert not reader.calls


def test_batch_exit_revocation_returns_no_partial_batch():
    test, _, reader, body = mounted()
    reader.fail_exit = True
    response = test.post(PREFIX + "/options-batch", json={"query": body})
    assert response.status_code != 200
    assert "batch" not in response.json()
    assert len(reader.calls) == 1


@pytest.mark.parametrize("enabled,reads_present", [(False, True), (True, True), (True, False)])
def test_app_static_capability_requires_reads_and_preserves_actions(enabled, reads_present):
    import json
    import re
    from fastapi.testclient import TestClient
    from cardbi.local_validation.app import create_local_app
    from cardbi.local_validation.ports import LocalServices
    from tests.contract.test_local_api import settings, _MemoryLoop
    from tests.unit.local_validation.test_console_service import service

    original, ports, sessions = client()
    reads = DashboardQueryService(Reader(make_dataset()), cursor_key=b"x" * 32)
    app = create_local_app(
        LocalServices(sessions, service(ports)[0]),
        settings(),
        dashboard_reads=reads if reads_present else None,
        dashboard_options_batch=enabled,
    )
    test = TestClient(
        app, base_url="http://127.0.0.1:8091", backend_options={"loop_factory": _MemoryLoop}
    )
    test.cookies.update(original.cookies)
    html = test.get("/local-validation/dashboard").text

    def script(name):
        match = re.search(r'id="' + name + r'"[^>]*>(.*?)</script>', html, re.S)
        assert match is not None
        return json.loads(match[1])

    assert script("dashboard-read-capabilities") == {"options_batch": enabled and reads_present}
    assert script("dashboard-actions-capabilities") == {"analysis_build": False, "archives": False}
    assert ports.source_calls == 0


def test_batch_reader_limit_propagates_429_without_fallback(monkeypatch):
    from contextlib import contextmanager
    from cardbi.contracts.report_input import SnapshotContractError

    test, ports, reader, body = mounted()

    @contextmanager
    def refused(snapshot_id, actor):
        reader.calls.append((snapshot_id, actor.actor_ref))
        raise SnapshotContractError("LIMIT_EXCEEDED")
        yield

    monkeypatch.setattr(reader, "hold", refused)
    response = test.post(PREFIX + "/options-batch", json={"query": body})
    assert response.status_code == 429
    assert "batch" not in response.json()
    assert len(reader.calls) == 1 and ports.source_calls == 0


def test_cli_old_services_without_flag_keep_batch_disabled(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from sqlalchemy.engine import Engine
    from fastapi.testclient import TestClient
    from cardbi.local_validation import cli
    from cardbi.local_validation.dashboard import runtime_web
    from cardbi.local_validation.settings import LocalReportReadSettings
    from tests.contract.test_local_api import settings, _MemoryLoop
    from tests.helpers.local_validation import principal

    monkeypatch.setattr(Engine, "connect", lambda *a, **k: pytest.fail("SQL"))
    # Old fake exposes no batch method and no capability. No dynamic method probe.
    fake = SimpleNamespace(
        reads=object(), status=None, collections=None, archives=None, builds=None
    )
    monkeypatch.setattr(runtime_web, "compose_web", lambda *a: fake)
    runtime = cli.build_console(
        settings(),
        LocalReportReadSettings(tmp_path, tmp_path / "reports"),
        principal(),
        dashboard=runtime_web.DashboardWebConfiguration(b"x" * 32),
    )
    try:
        with TestClient(
            runtime.app,
            base_url="http://127.0.0.1:8091",
            backend_options={"loop_factory": _MemoryLoop},
        ) as test:
            test.headers.update(WRITE)
            assert test.post(PREFIX + "/options-batch").status_code == 404
    finally:
        runtime.close()
