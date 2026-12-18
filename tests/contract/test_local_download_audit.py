"""Attachment release requires successful CONTROL audit; preview remains read-only."""

import re

import pytest

from cardbi.contracts.report_input import SafeCode, SnapshotContractError
from cardbi.local_validation.contracts import LocalErrorCode, LocalPolicy
from cardbi.local_validation.repository import LocalRepositoryError
from tests.contract.test_local_api import BASE, client
from tests.helpers.local_validation import principal


def test_attachment_audits_actual_actor_and_server_correlation_before_release():
    test, ports, _ = client()
    response = test.get(
        BASE + "/reports/snapshot1/html", headers={"X-Correlation-ID": "client-forged"}
    )
    assert response.status_code == 200
    correlation = response.headers["X-Correlation-ID"]
    assert re.fullmatch("[0-9a-f]{32}", correlation)
    assert ports.download_audits == [("snapshot1", principal(), correlation)]
    assert response.content == ports.html_bytes
    assert response.headers["Content-Disposition"].startswith("attachment;")
    assert "sandbox" in response.headers["Content-Security-Policy"]


@pytest.mark.parametrize(
    "error",
    [
        LocalRepositoryError(LocalErrorCode.SOURCE_INCOMPLETE, 503),
        RuntimeError("private audit diagnostic"),
    ],
)
def test_audit_failure_closes_response_without_artifact_or_diagnostic(error):
    test, ports, _ = client()
    ports.audit_error = error
    response = test.get(BASE + "/reports/snapshot1/html")
    assert response.status_code == 503
    assert response.json() == {
        "detail": {
            "code": "SOURCE_INCOMPLETE",
            "correlation_id": response.headers["X-Correlation-ID"],
        }
    }
    assert ports.html_bytes not in response.content
    assert "Content-Disposition" not in response.headers
    assert ports.download_audits == []


def test_preview_does_not_require_or_write_download_audit():
    test, ports, _ = client()
    ports.audit_error = RuntimeError("audit unavailable")
    response = test.get(BASE + "/reports/snapshot1/preview")
    assert response.status_code == 200
    assert response.content == ports.html_bytes
    assert response.headers["Content-Disposition"].startswith("inline;")
    assert ports.download_audits == []


@pytest.mark.parametrize(
    "failure", ["unauthenticated", "guard", "scope", "unpublished", "oversize"]
)
def test_denied_download_never_audits_or_releases_artifact(failure):
    test, ports, _ = client(logged_in=failure != "unauthenticated")
    headers = {}
    if failure == "guard":
        headers["Origin"] = "http://untrusted.invalid"
    elif failure == "scope":

        def denied(*args):
            raise LocalRepositoryError(LocalErrorCode.UNAUTHORIZED, 403)

        ports.resolve_html = denied
    elif failure == "unpublished":

        def missing(*args):
            raise SnapshotContractError(SafeCode.NOT_PUBLISHED.value)

        ports.resolve_html = missing
    elif failure == "oversize":
        ports.html_bytes = b"x" * (LocalPolicy().max_html_bytes + 1)
    response = test.get(BASE + "/reports/snapshot1/html", headers=headers)
    assert response.status_code >= 400
    if failure == "unpublished":
        assert response.json()["detail"]["code"] == "NOT_PUBLISHED"
    assert "Content-Disposition" not in response.headers
    assert ports.html_bytes not in response.content
    assert ports.download_audits == []
