"""Authenticated observed files stay outside complete snapshot and source APIs."""

import pytest

from cardbi.local_validation.dashboard.query import DashboardQueryService
from tests.contract.test_local_api import BASE, client
from tests.unit.local_validation.dashboard.test_query import make_dataset
from tests.unit.local_validation.dashboard.test_query_service import Reader


class Catalog:
    def __init__(self):
        self.calls = []

    def list(self, actor):
        self.calls.append(("list", actor))
        return ({"report_id": "a" * 64, "business_date": "2026-11-01",
                 "institution_id": "100570000001", "coverage": "unverified",
                 "title": "非正式验证"},)

    def read_html(self, identity, actor):
        self.calls.append(("read", identity, actor))
        return b"<!doctype html><title>nonformal</title>"


def mounted(logged=True):
    from cardbi.local_validation.dashboard.api import router

    test, ports, sessions = client(logged)
    catalog = Catalog()
    reads = DashboardQueryService(Reader(make_dataset()), cursor_key=b"synthetic-key-32bytes-exactly!!!!")
    test.app.include_router(router(sessions, reads, observed_reports=catalog))
    return test, ports, catalog


def test_readonly_list_and_html_use_session_without_write_csrf():
    test, ports, catalog = mounted()
    del test.headers["X-CSRF-Token"]
    response = test.get(BASE + "/dashboard/observed-reports")
    assert response.status_code == 200, response.text
    assert response.json()["reports"][0]["coverage"] == "unverified"
    html = test.get(BASE + "/dashboard/observed-reports/" + "a" * 64 + "/html")
    assert html.status_code == 200
    assert "sandbox allow-scripts" in html.headers["Content-Security-Policy"]
    assert "allow-same-origin" not in html.headers["Content-Security-Policy"]
    assert html.headers["Cache-Control"] == "no-store"
    assert len(catalog.calls) == 2
    assert ports.source_calls == 0


@pytest.mark.parametrize("mode", ["anonymous", "query", "invalid-id"])
def test_invalid_access_never_reads_private_files(mode):
    test, ports, catalog = mounted(mode != "anonymous")
    path = BASE + "/dashboard/observed-reports"
    if mode == "query":
        path += "?path=private"
    elif mode == "invalid-id":
        path += "/not-a-digest/html"
    assert test.get(path).status_code in {401, 403, 422}
    assert catalog.calls == []
    assert ports.source_calls == 0
