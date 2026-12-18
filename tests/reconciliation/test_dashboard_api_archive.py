"""The authenticated JSON view and offline HTML consume one selected snapshot."""

import json

from cardbi.local_validation.dashboard.archive_rendering import render_dashboard_archive
from cardbi.local_validation.dashboard.contracts import DashboardView
from cardbi.local_validation.dashboard.serialization import from_json
from cardbi.web.presentation import metric_text
from tests.contract.test_local_dashboard_api import PREFIX, mounted


def test_selected_api_view_is_the_archive_input_without_another_dataset_read():
    test, ports, reader, body = mounted()
    body["selection"]["currencies"] = ["PHP"]
    body["selection"]["payment_channel_ids"] = ["01"]
    response = test.post(PREFIX + "/query", json=body)
    assert response.status_code == 200, response.text
    view = from_json(json.dumps(response.json()["view"]).encode(), DashboardView)
    html = render_dashboard_archive(view).decode()
    assert view.tables
    for identity in (view.snapshot_id, view.dataset_sha256, view.query_sha256):
        assert identity in html
    for metric in view.kpis:
        assert metric_text(metric) in html
    assert "PHP" in html
    assert len(reader.calls) == 1
    assert ports.source_calls == 0 and ports.calls == []
