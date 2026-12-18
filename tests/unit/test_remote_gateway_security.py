"""Independent gateway boundary probes using an in-memory upstream only."""

import base64

import httpx
import pytest
from starlette.testclient import TestClient

from cardbi.remote_gateway import create_app


@pytest.fixture
def remote(tmp_path):
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("<html>synthetic</html>", encoding="utf-8")
    (root / "assets" / "export-report.js").write_text(
        "export const synthetic = 1;", encoding="utf-8"
    )
    calls = []

    async def upstream(request):
        calls.append(request)
        return httpx.Response(200, json={"synthetic": True})

    app = create_app(
        username="reviewer",
        password="synthetic-review-password-at-least-32-bytes",
        static_root=root,
        transport=httpx.MockTransport(upstream),
    )
    authorization = "Basic " + base64.b64encode(
        b"reviewer:synthetic-review-password-at-least-32-bytes"
    ).decode("ascii")
    with TestClient(
        app, base_url="https://gateway.example", headers={"Authorization": authorization}
    ) as client:
        yield client, calls


@pytest.mark.parametrize("path", ["/", "/assets/export-report.js", "/api/collection/sources"])
def test_gateway_blocks_cross_site_framing(remote, path):
    client, _ = remote
    response = client.get(path)
    assert response.status_code == 200
    directives = response.headers.get("content-security-policy", "").split(";")
    assert response.headers.get("x-frame-options", "").lower() == "deny" or any(
        value.strip() == "frame-ancestors 'none'" for value in directives
    )


def test_https_gateway_rejects_http_origin_on_same_host(remote):
    client, calls = remote
    response = client.post("/api/reports", json={}, headers={"Origin": "http://gateway.example"})
    assert response.status_code == 403
    assert calls == []


@pytest.mark.parametrize("path", ["/assets/export-report.js", "/api/reports/synthetic-report"])
def test_duplicate_auth_headers_do_not_bypass_basic(remote, path):
    client, calls = remote
    valid = "Basic " + base64.b64encode(
        b"reviewer:synthetic-review-password-at-least-32-bytes"
    ).decode("ascii")
    response = client.get(
        path, auth=None, headers=[("authorization", valid), ("authorization", valid)]
    )
    assert response.status_code == 401
    assert calls == []


def test_proxy_keeps_encoded_targets_on_fixed_upstream(remote):
    client, calls = remote
    response = client.get("/api/reports/synthetic-report?next=https%3A%2F%2Fevil.example%2F")
    assert response.status_code == 200
    assert len(calls) == 1
    assert calls[0].url.host == "127.0.0.1"
    assert calls[0].url.port == 8092
    assert "authorization" not in calls[0].headers


def test_authorized_same_origin_report_request_reaches_only_mock(remote):
    client, calls = remote
    response = client.post("/api/reports", json={}, headers={"Origin": "https://gateway.example"})
    assert response.status_code == 200
    assert len(calls) == 1
    assert calls[0].url.host == "127.0.0.1"
