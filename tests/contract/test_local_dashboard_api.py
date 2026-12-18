"""Actual ASGI auth/CSRF with synthetic held aggregate inputs only."""

import importlib

from cardbi.local_validation.dashboard.query import DashboardQueryService
from tests.contract.test_dashboard_request_models import query_body
from tests.contract.test_local_api import client, BASE, WRITE
from tests.unit.local_validation.dashboard.test_query import make_dataset
from tests.unit.local_validation.dashboard.test_query_service import Reader


PREFIX = BASE + "/dashboard"


def mounted(logged_in=True):
    test, ports, sessions = client(logged_in)
    reader = Reader(make_dataset())
    reads = DashboardQueryService(reader, cursor_key=b"synthetic-api-key-32bytes-exactly!")
    router = importlib.import_module("cardbi.local_validation.dashboard.api").router
    test.app.include_router(router(sessions, reads))
    body = query_body()
    body["selection"]["payment_channel_ids"] = []
    body["selection"]["merchant_keys"] = []
    body["snapshot_id"] = reader.dataset.snapshot_id
    return test, ports, reader, body


def test_query_returns_single_bound_view_without_source_capability():
    test, ports, reader, body = mounted()
    result = test.post(PREFIX + "/query", json=body)
    assert result.status_code == 200, result.text
    value = result.json()
    assert value["view"]["snapshot_id"] == reader.dataset.snapshot_id
    assert len(value["view"]["chapters"]) == 8
    assert len(value["view"]["charts"]) == 15
    assert value["correlation_id"] == result.headers["X-Correlation-ID"]
    assert ports.source_calls == 0 and ports.calls == []


def test_options_cursor_page_is_closed_and_uses_wire_dimension():
    test, ports, _, body = mounted()
    request = {"query": body, "dimension": "payment_channel_id", "limit": 1}
    first = test.post(PREFIX + "/options", json=request)
    assert first.status_code == 200, first.text
    page = first.json()["page"]
    assert page["dimension"] == "payment_channel_id" and page["next_cursor"]
    assert set(page["options"][0]) == {"value", "merchant_key", "label"}
    second = test.post(PREFIX + "/options", json=request | {"after": page["next_cursor"]})
    assert second.status_code == 200, second.text
    assert second.json()["page"]["options"] != page["options"]
    assert ports.calls == [] and ports.source_calls == 0


def test_unauthenticated_and_missing_csrf_reject_before_reader():
    test, _, reader, body = mounted(False)
    assert test.post(PREFIX + "/query", json=body).status_code == 401
    assert not reader.calls
    test, _, reader, body = mounted()
    del test.headers["X-CSRF-Token"]
    assert test.post(PREFIX + "/query", json=body).status_code == 403
    assert not reader.calls


def test_hostile_origin_unknown_fields_and_querystring_reject_before_reader():
    test, _, reader, body = mounted()
    assert (
        test.post(
            PREFIX + "/query", json=body, headers=WRITE | {"Origin": "https://hostile.invalid"}
        ).status_code
        == 403
    )
    assert test.post(PREFIX + "/query", json=body | {"private": True}).status_code == 422
    assert test.post(PREFIX + "/query?extra=1", json=body).status_code == 422
    assert not reader.calls


def test_read_routes_do_not_accept_formal_collection_or_worker_actions():
    test, ports, reader, body = mounted()
    assert test.post(PREFIX + "/collect", json=body).status_code == 404
    assert test.post(PREFIX + "/query", json=body | {"mode": "formal"}).status_code == 422
    assert not reader.calls and ports.calls == [] and ports.source_calls == 0


def test_factory_mounts_only_explicitly_injected_dashboard_reads():
    from fastapi.testclient import TestClient
    from cardbi.local_validation.app import create_local_app
    from cardbi.local_validation.ports import LocalServices
    from tests.contract.test_local_api import settings, _MemoryLoop
    from tests.unit.local_validation.test_console_service import service

    test, _, sessions = client(False)
    facade, _, _ = service()
    services = LocalServices(sessions, facade)
    reads = DashboardQueryService(
        Reader(make_dataset()), cursor_key=b"synthetic-factory-key-32bytes!!!!"
    )
    app = create_local_app(services, settings(), dashboard_reads=reads)
    with TestClient(
        app,
        base_url="http://127.0.0.1:8091",
        headers=WRITE,
        backend_options={"loop_factory": _MemoryLoop},
    ) as bound:
        assert bound.post(PREFIX + "/query", json=query_body()).status_code == 401
    assert test.post(PREFIX + "/query", json=query_body()).status_code == 404


def test_status_get_uses_held_metadata_without_csrf_or_source_calls():
    from cardbi.local_validation.dashboard.api import router
    from cardbi.local_validation.dashboard.status import DashboardStatusService
    from tests.unit.local_validation.dashboard.test_status import Latest

    test, ports, sessions = client()
    reader = Reader(make_dataset())
    reads = DashboardQueryService(reader, cursor_key=b"synthetic-status-key-32bytes!!!!!")
    status = DashboardStatusService(Latest(reader.dataset.snapshot_id), reader)
    test.app.include_router(router(sessions, reads, status=status))
    del test.headers["X-CSRF-Token"]
    response = test.get(PREFIX + "/status")
    assert response.status_code == 200, response.text
    result = response.json()["status"]
    assert result["snapshot_id"] == reader.dataset.snapshot_id
    assert result["state"] == "available" and result["coverage"]["current_complete"]
    assert result["worker_ready"] is False and result["source_ready"] is False
    assert result["formal_enabled"] is False and ports.source_calls == 0 and ports.calls == []


def test_default_status_is_truthful_unavailable_and_never_reads_dataset():
    test, ports, reader, _ = mounted()
    response = test.get(PREFIX + "/status")
    assert response.status_code == 200
    value = response.json()["status"]
    assert value["state"] == "unavailable" and value["snapshot_id"] is None
    assert value["coverage"] is None and not reader.calls
    assert ports.source_calls == 0 and ports.calls == []
