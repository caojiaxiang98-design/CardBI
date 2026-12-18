"""Remote-only authentication and fixed local proxy boundaries, without collection."""

import asyncio
import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.testclient import TestClient
import httpx
import pytest

USER = "owner"
PASSWORD = "synthetic-only-password-with-32-bytes-minimum"


@pytest.fixture
def gateway(tmp_path):
    from cardbi.remote_gateway import create_app

    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("<html>CardBI</html>")
    (root / "assets/app.js").write_text('console.log("ready")')
    (root / "assets/.env").write_text("forbidden")
    calls = []
    backend = FastAPI()

    @backend.api_route("/{path:path}", methods=["GET", "HEAD", "POST"])
    async def echo(request: Request):
        body = await request.body()
        calls.append(
            dict(
                method=request.method,
                url=str(request.url),
                headers=dict(request.headers),
                body=body,
            )
        )
        if request.query_params.get("redirect"):
            return RedirectResponse("https://example.org/external", status_code=307)
        return JSONResponse(
            {"payload": json.loads(body) if body else None},
            status_code=int(request.query_params.get("status", "200")),
            headers={
                "set-cookie": "backend=secret",
                "connection": "keep-alive",
                "x-backend-result": "preserved",
            },
        )

    app = create_app(
        username=USER,
        password=PASSWORD,
        static_root=root,
        transport=httpx.ASGITransport(app=backend),
    )
    return app, calls, root


def test_missing_or_wrong_basic_challenges_before_proxy(gateway):
    app, calls, _ = gateway
    with TestClient(app) as client:
        for path in ("/", "/assets/app.js", "/api/collection/sources", "/api/reports/report1"):
            response = client.get(path)
            assert response.status_code == 401
            assert response.headers["www-authenticate"].startswith("Basic ")
            assert response.headers["cache-control"] == "private, no-store"
        assert client.get("/", auth=(USER, "wrong")).status_code == 401
        assert client.post("/api/collection/jobs", content=b"x" * 200000).status_code == 401
    assert calls == []


def test_authenticated_static_and_read_proxy(gateway):
    app, calls, _ = gateway
    with TestClient(app) as client:
        assert client.get("/", auth=(USER, PASSWORD)).status_code == 200
        assert client.get("/assets/app.js", auth=(USER, PASSWORD)).status_code == 200
        response = client.get(
            "/api/collection/sources",
            auth=(USER, PASSWORD),
            headers={"Cookie": "private=secret", "X-Forwarded-Host": "evil.example"},
        )
        assert response.status_code == 200
        assert "authorization" not in calls[-1]["headers"]
        assert "cookie" not in calls[-1]["headers"]
        assert "x-forwarded-host" not in calls[-1]["headers"]
        assert calls[-1]["url"].startswith("http://127.0.0.1:8092/")
        assert "set-cookie" not in response.headers
        assert response.headers["x-backend-result"] == "preserved"


def test_json_submission_and_business_error_preserved(gateway):
    app, calls, _ = gateway
    payload = {"start_date": "2026-10-18", "profiles": ["wallet_daily"]}
    with TestClient(app) as client:
        response = client.post(
            "/api/collection/jobs?status=202",
            json=payload,
            auth=(USER, PASSWORD),
            headers={"Origin": "http://testserver"},
        )
        assert response.status_code == 202 and response.json()["payload"] == payload
        assert json.loads(calls[-1]["body"]) == payload
        assert client.get("/api/reports/id?status=409", auth=(USER, PASSWORD)).status_code == 409
        assert (
            client.post(
                "/api/collection/jobs/id/retry", json={"unit_ids": ["x"]}, auth=(USER, PASSWORD)
            ).status_code
            == 200
        )
        assert client.post("/api/reports", json={}, auth=(USER, PASSWORD)).status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Origin": "https://testserver.evil.example"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Origin": "https://evil.example", "X-Forwarded-Host": "evil.example"},
    ],
)
def test_cross_origin_read_and_write_denied(gateway, headers):
    app, calls, _ = gateway
    with TestClient(app) as client:
        for method in ("GET", "POST"):
            response = client.request(
                method,
                "/api/collection/jobs",
                auth=(USER, PASSWORD),
                headers=headers,
                **({"json": {}} if method == "POST" else {}),
            )
            assert response.status_code == 403
    assert calls == []


@pytest.mark.parametrize(
    "path",
    [
        "/docs",
        "/openapi.json",
        "/.env",
        "/README.md",
        "/api/health",
        "/api/docs",
        "/api/collection/jobs/x/delete",
        "/api/http://evil.example",
        "/assets/%2e%2e/%2e%2e/.env",
        "/assets/.env",
        "/api/collection/jobs/%252e%252e",
    ],
)
def test_files_and_endpoints_outside_allowlist_denied(gateway, path):
    app, calls, _ = gateway
    with TestClient(app) as client:
        assert client.get(path, auth=(USER, PASSWORD), follow_redirects=False).status_code in (
            400,
            404,
        )
    assert calls == []


def test_invalid_methods_media_json_and_body_limits(gateway):
    app, calls, _ = gateway
    with TestClient(app) as client:
        for method in ("PUT", "DELETE", "PATCH", "OPTIONS", "TRACE"):
            assert (
                client.request(method, "/api/collection/jobs", auth=(USER, PASSWORD)).status_code
                == 405
            )
        assert (
            client.post("/api/collection/jobs", data={"x": "y"}, auth=(USER, PASSWORD)).status_code
            == 415
        )
        assert (
            client.post(
                "/api/collection/jobs",
                content=b"invalid",
                headers={"Content-Type": "application/json"},
                auth=(USER, PASSWORD),
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/collection/jobs",
                content=b" " * 131073,
                headers={"Content-Type": "application/json"},
                auth=(USER, PASSWORD),
            ).status_code
            == 413
        )
        assert (
            client.post(
                "/api/collection/jobs",
                content=iter([b" " * 70000, b" " * 70000]),
                headers={"Content-Type": "application/json"},
                auth=(USER, PASSWORD),
            ).status_code
            == 413
        )
    assert calls == []


def test_no_external_redirect_or_upstream_choice(gateway):
    app, calls, root = gateway
    from cardbi.remote_gateway import create_app

    with pytest.raises(ValueError):
        create_app(
            username=USER, password=PASSWORD, static_root=root, backend="https://evil.example"
        )
    with TestClient(app) as client:
        r = client.get(
            "/api/collection/sources?redirect=1", auth=(USER, PASSWORD), follow_redirects=False
        )
        assert r.status_code == 502 and "location" not in r.headers
    assert len(calls) == 1


def test_failed_auth_rate_limit(gateway):
    app, calls, _ = gateway
    with TestClient(app) as client:
        statuses = [client.get("/", auth=(USER, "wrong")).status_code for _ in range(12)]
        assert 429 in statuses
        assert client.get("/", auth=(USER, PASSWORD)).status_code == 200
    assert not calls


def test_empty_credentials_fail_closed(gateway, monkeypatch):
    from cardbi.remote_gateway import create_app

    monkeypatch.delenv("CARDBI_REMOTE_USERNAME", raising=False)
    monkeypatch.delenv("CARDBI_REMOTE_PASSWORD", raising=False)
    with pytest.raises(ValueError):
        create_app(static_root=gateway[2])


def test_unauthenticated_request_does_not_receive_body(gateway):
    sent = []

    async def receive():
        raise AssertionError("Unauthenticated body must never be read")

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/collection/jobs",
        "raw_path": b"/api/collection/jobs",
        "query_string": b"",
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 80),
    }
    asyncio.run(gateway[0](scope, receive, send))
    assert sent[0]["status"] == 401


def test_static_symlink_cannot_escape_build(gateway, tmp_path):
    app, _, root = gateway
    outside = tmp_path / "outside.js"
    outside.write_text("private")
    try:
        (root / "assets/leak.js").symlink_to(outside)
    except OSError:
        pytest.skip("OS does not permit synthetic symlink creation")
    with TestClient(app) as client:
        assert client.get("/assets/leak.js", auth=(USER, PASSWORD)).status_code == 404


def test_explicit_length_mismatch_and_dynamic_hop_headers(gateway):
    app, calls, _ = gateway
    with TestClient(app) as client:
        assert (
            client.post(
                "/api/collection/jobs",
                content=b"{}",
                auth=(USER, PASSWORD),
                headers={"Content-Type": "application/json", "Content-Length": "1"},
            ).status_code
            == 400
        )
        assert not calls
        response = client.get(
            "/api/collection/sources",
            auth=(USER, PASSWORD),
            headers={"Connection": "accept", "Accept": "application/custom"},
        )
        assert response.status_code == 200
        assert calls[-1]["headers"].get("accept") != "application/custom"


def test_tunnel_origin_uses_host_not_forwarded_host(gateway):
    app, calls, _ = gateway
    with TestClient(app, base_url="https://sample.trycloudflare.com") as client:
        response = client.post(
            "/api/reports",
            json={},
            auth=(USER, PASSWORD),
            headers={
                "Origin": "https://sample.trycloudflare.com",
                "X-Forwarded-Host": "untrusted.example",
            },
        )
        assert response.status_code == 200 and len(calls) == 1
        assert client.head("/assets/app.js", auth=(USER, PASSWORD)).status_code == 200


def test_browser_write_requires_origin_even_when_credentials_present(gateway):
    app, calls, _ = gateway
    with TestClient(app) as client:
        response = client.post(
            "/api/collection/jobs",
            json={},
            auth=(USER, PASSWORD),
            headers={"Sec-Fetch-Site": "same-origin"},
        )
        assert response.status_code == 403
    assert not calls


@pytest.mark.parametrize(("ip", "status"), [("127.0.0.1", 200), ("192.0.2.1", 403)])
def test_forwarded_https_is_trusted_only_from_loopback(gateway, ip, status):
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    app, calls, _ = gateway
    trusted = ProxyHeadersMiddleware(app, trusted_hosts="127.0.0.1")
    with TestClient(trusted, base_url="http://gateway.example", client=(ip, 1234)) as client:
        response = client.post(
            "/api/reports",
            json={},
            auth=(USER, PASSWORD),
            headers={
                "Origin": "https://gateway.example",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "evil.example",
            },
        )
        assert response.status_code == status
    assert len(calls) == (1 if status == 200 else 0)
