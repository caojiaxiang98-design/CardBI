"""Closed archive routes use synthetic audited-byte service, never source/Worker."""

from datetime import timedelta

import pytest

from cardbi.local_validation.dashboard.archive_contracts import DashboardArchiveStatus
from cardbi.local_validation.dashboard.query import DashboardQueryService
from cardbi.contracts.report_input import SafeCode, SnapshotContractError
from tests.contract.test_local_api import BASE, client
from tests.contract.test_local_dashboard_api import mounted as read_only
from tests.contract.test_dashboard_request_models import query_body
from tests.helpers.local_validation import NOW
from tests.unit.local_validation.dashboard.test_query import make_dataset
from tests.unit.local_validation.dashboard.test_query_service import Reader

PREFIX = BASE + "/dashboard"
IDENTITY = "a" * 64


class Archives:
    def __init__(self):
        self.calls, self.failed_audit = [], False
        self.value = DashboardArchiveStatus(
            IDENTITY,
            "queued",
            "b" * 64,
            "c" * 64,
            "d" * 64,
            NOW,
            NOW + timedelta(hours=1),
            None,
        )

    def submit(self, query, actor, key):
        self.calls.append(("submit", query, actor, key))
        return self.value

    def get(self, identity, actor):
        self.calls.append(("get", identity, actor))
        return self.value

    def download(self, identity, actor, correlation):
        self.calls.append(("audited-download", identity, actor, correlation))
        if self.failed_audit:
            raise SnapshotContractError(SafeCode.PUBLICATION_FAILED)
        return b"<!doctype html><html><body>synthetic archive</body></html>"


def mounted(logged_in=True):
    from cardbi.local_validation.dashboard.api import router

    test, ports, sessions = client(logged_in)
    archives = Archives()
    reads = DashboardQueryService(
        Reader(make_dataset()), cursor_key=b"synthetic-api-key-32bytes-exactly!"
    )
    test.app.include_router(router(sessions, reads, archives=archives))
    return test, ports, archives


def test_archive_submission_and_status_are_closed_and_source_free():
    test, ports, service = mounted()
    response = test.post(PREFIX + "/archives", json=query_body())
    assert response.status_code == 202, response.text
    assert set(response.json()) == {"archive", "correlation_id"}
    assert set(response.json()["archive"]) == {
        "archive_id",
        "state",
        "snapshot_id",
        "query_sha256",
        "dataset_sha256",
        "submitted_at",
        "expires_at",
        "safe_error",
        "version",
    }
    assert service.calls[0][0] == "submit" and service.calls[0][-1] == "synthetic-key"
    del test.headers["X-CSRF-Token"]
    response = test.get(PREFIX + "/archives/" + IDENTITY)
    assert response.status_code == 200 and service.calls[-1][0] == "get"
    assert ports.calls == [] and ports.source_calls == 0


def test_download_is_attachment_only_after_audited_service_returns():
    test, ports, service = mounted()
    del test.headers["X-CSRF-Token"]
    response = test.get(PREFIX + "/archives/" + IDENTITY + "/download")
    assert response.status_code == 200, response.text
    assert response.content.startswith(b"<!doctype html>")
    assert response.headers["Content-Disposition"].startswith("attachment;")
    assert "sandbox" in response.headers["Content-Security-Policy"]
    assert "no-store" in response.headers["Cache-Control"]
    assert service.calls[-1][0] == "audited-download"
    assert service.calls[-1][-1] == response.headers["X-Correlation-ID"]
    service.failed_audit = True
    failed = test.get(PREFIX + "/archives/" + IDENTITY + "/download")
    assert failed.status_code >= 400 and b"synthetic archive" not in failed.content
    assert ports.calls == [] and ports.source_calls == 0


@pytest.mark.parametrize("mode", ["anonymous", "csrf", "key", "extra", "query"])
def test_archive_invalid_submit_never_reaches_service(mode):
    test, _, service = mounted(mode != "anonymous")
    path, body = PREFIX + "/archives", query_body()
    if mode == "csrf":
        del test.headers["X-CSRF-Token"]
    elif mode == "key":
        del test.headers["Idempotency-Key"]
    elif mode == "extra":
        body["kind"] = "arbitrary"
    elif mode == "query":
        path += "?path=arbitrary"
    assert test.post(path, json=body).status_code in {401, 403, 422}
    assert service.calls == []


def test_archive_routes_not_mounted_without_explicit_service():
    test, ports, reader, _ = read_only()
    assert test.post(PREFIX + "/archives", json=query_body()).status_code == 404
    assert test.get(PREFIX + "/archives/" + IDENTITY + "/download").status_code == 404
    assert ports.calls == [] and ports.source_calls == 0 and not reader.calls


def test_invalid_or_anonymous_archive_reads_are_rejected_before_service():
    test, _, service = mounted(False)
    assert test.get(PREFIX + "/archives/" + IDENTITY + "/download").status_code == 401
    assert service.calls == []
    test, _, service = mounted()
    assert (
        test.get(PREFIX + "/archives/" + IDENTITY + "/download?path=arbitrary").status_code == 422
    )
    assert test.get(PREFIX + "/archives/invalid%20id/download").status_code == 422
    assert service.calls == []


def test_oversized_artifact_service_result_is_not_released():
    test, _, service = mounted()
    service.download = lambda *args: b"x" * (20 * 1024 * 1024 + 1)
    response = test.get(PREFIX + "/archives/" + IDENTITY + "/download")
    assert response.status_code == 422
    assert len(response.content) < 1024
