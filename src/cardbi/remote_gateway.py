"""Loopback-only remote gateway for an authenticated tunnel and a fixed local API."""

import base64
import binascii
from collections import OrderedDict, deque
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
from starlette.applications import Starlette
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

UPSTREAM = "http://127.0.0.1:8092"
BODY_LIMIT = 128 * 1024
ROOT = Path(__file__).resolve().parents[2]
IDENTIFIER = r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}"
ENDPOINTS = (
    (re.compile(r"/api/collection/sources"), {"GET", "HEAD"}),
    (re.compile(r"/api/collection/jobs"), {"GET", "HEAD", "POST"}),
    (re.compile(r"/api/collection/jobs/" + IDENTIFIER), {"GET", "HEAD"}),
    (re.compile(r"/api/collection/jobs/" + IDENTIFIER + r"/retry"), {"POST"}),
    (re.compile(r"/api/reports"), {"POST"}),
    (re.compile(r"/api/reports/" + IDENTIFIER), {"GET", "HEAD"}),
)
HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


def _error(code: str, status: int, headers: dict[str, str] | None = None) -> Response:
    return JSONResponse({"error": code}, status_code=status, headers=headers)


def _same_origin(origin: str, request: Request) -> bool:
    try:
        parsed = urlsplit(origin)
        host = urlsplit("http://" + request.headers["host"])
        default_port = 443 if parsed.scheme == "https" else 80
        return (
            parsed.scheme in ("http", "https")
            and parsed.scheme == request.url.scheme
            and parsed.hostname is not None
            and parsed.hostname.lower() == (request.url.hostname or "").lower()
            and parsed.username is None
            and parsed.password is None
            and not parsed.path
            and not parsed.query
            and not parsed.fragment
            and (parsed.port or default_port) == (host.port or default_port)
        )
    except ValueError, KeyError:
        return False


class _Gate:
    def __init__(self, app: ASGIApp, username: str, password: str):
        self.app = app
        self.salt = secrets.token_bytes(32)
        self.user_hash = hashlib.sha256(username.encode("utf-8")).digest()
        self.password_hash = hashlib.sha256(self.salt + password.encode("utf-8")).digest()
        self.failures: OrderedDict[str, deque[float]] = OrderedDict()

    def _authenticated(self, headers: Headers) -> bool:
        values = headers.getlist("authorization")
        if len(values) != 1 or len(values[0]) > 2048:
            return False
        parts = values[0].split()
        if len(parts) != 2 or parts[0].lower() != "basic":
            return False
        try:
            decoded = base64.b64decode(parts[1], validate=True).decode("utf-8")
        except ValueError, UnicodeError, binascii.Error:
            return False
        user, separator, password = decoded.partition(":")
        user_matches = hmac.compare_digest(
            hashlib.sha256(user.encode("utf-8")).digest(), self.user_hash
        )
        password_matches = hmac.compare_digest(
            hashlib.sha256(self.salt + password.encode("utf-8")).digest(), self.password_hash
        )
        return bool(separator) and user_matches and password_matches

    def _denied_login(self, scope: Scope) -> Response:
        client = scope.get("client")
        ip = str(client[0]) if client else "unknown"
        now = time.monotonic()
        if ip not in self.failures:
            if len(self.failures) >= 1024:
                self.failures.popitem(last=False)
            self.failures[ip] = deque()
        attempts = self.failures[ip]
        self.failures.move_to_end(ip)
        while attempts and now - attempts[0] >= 60:
            attempts.popleft()
        if len(attempts) >= 10:
            return _error("LOGIN_RATE_LIMITED", 429, {"Retry-After": "60"})
        attempts.append(now)
        return _error(
            "LOGIN_REQUIRED", 401, {"WWW-Authenticate": 'Basic realm="CardBI", charset="UTF-8"'}
        )

    def _request_error(self, scope: Scope, headers: Headers) -> Response | None:
        method = scope["method"]
        if method not in ("GET", "HEAD", "POST"):
            return _error("METHOD_NOT_ALLOWED", 405)
        hosts = headers.getlist("host")
        if len(hosts) != 1 or not hosts[0] or re.search(r"[\s/@\\?#%,]", hosts[0]):
            return _error("INVALID_HOST", 400)
        try:
            host = urlsplit("http://" + hosts[0])
            if not host.hostname or (host.port is not None and host.port <= 0):
                return _error("INVALID_HOST", 400)
        except ValueError:
            return _error("INVALID_HOST", 400)
        origins = headers.getlist("origin")
        if (
            len(origins) > 1
            or headers.get("sec-fetch-site", "").lower() == "cross-site"
            or (origins and not _same_origin(origins[0], Request(scope)))
        ):
            return _error("ORIGIN_DENIED", 403)
        if method == "POST" and not origins and "sec-fetch-site" in headers:
            return _error("ORIGIN_REQUIRED", 403)
        path = scope["path"]
        if (
            path.startswith("//")
            or any(char in path for char in ("%", "\\", "\0"))
            or any(part in (".", "..") or part.startswith(".") for part in path.split("/") if part)
        ):
            return _error("INVALID_PATH", 400)
        lengths = headers.getlist("content-length")
        if lengths:
            if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,12}", lengths[0]):
                return _error("INVALID_CONTENT_LENGTH", 400)
            if int(lengths[0]) > BODY_LIMIT:
                return _error("BODY_TOO_LARGE", 413)
        if path.startswith("/api/"):
            allowed = next(
                (methods for pattern, methods in ENDPOINTS if pattern.fullmatch(path)), None
            )
            if allowed is None:
                return _error("NOT_FOUND", 404)
            if method not in allowed:
                return _error("METHOD_NOT_ALLOWED", 405)
        elif path not in ("/", "/index.html") and not path.startswith("/assets/"):
            return _error("NOT_FOUND", 404)
        elif method == "POST":
            return _error("METHOD_NOT_ALLOWED", 405)
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        started = False

        async def secure_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "private, no-store"
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Referrer-Policy"] = "no-referrer"
                headers["X-Frame-Options"] = "DENY"
                headers["Content-Security-Policy"] = "frame-ancestors 'none'"
            await send(message)

        headers = Headers(scope=scope)
        # Authentication runs before body access, routing, static reads or upstream requests.
        if not self._authenticated(headers):
            await self._denied_login(scope)(scope, receive, secure_send)
            return
        problem = self._request_error(scope, headers)
        if problem is not None:
            await problem(scope, receive, secure_send)
            return
        try:
            await self.app(scope, receive, secure_send)
        except Exception:
            if not started:
                await _error("GATEWAY_ERROR", 500)(scope, receive, secure_send)


async def _bounded_body(request: Request) -> bytes | Response:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > BODY_LIMIT:
            return _error("BODY_TOO_LARGE", 413)
        body.extend(chunk)
    declared = request.headers.get("content-length")
    if declared is not None and len(body) != int(declared):
        return _error("CONTENT_LENGTH_MISMATCH", 400)
    return bytes(body)


def _invalid_constant(value: str) -> Any:
    raise ValueError("Invalid JSON numeric literal")


def create_app(
    *,
    username: str | None = None,
    password: str | None = None,
    static_root: str | Path | None = None,
    backend: str = UPSTREAM,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ASGIApp:
    """uvicorn cardbi.remote_gateway:create_app --factory --host 127.0.0.1 --port 8088."""
    user = os.environ.get("CARDBI_REMOTE_USERNAME") if username is None else username
    secret = os.environ.get("CARDBI_REMOTE_PASSWORD") if password is None else password
    if (
        not user
        or not secret
        or ":" in user
        or len(user) > 128
        or any(ord(c) < 32 for c in user)
        or len(secret.encode("utf-8")) < 32
    ):
        raise ValueError(
            "Remote gateway requires a username and a high-entropy password of at least 32 bytes"
        )
    if backend != UPSTREAM:
        raise ValueError("Remote gateway upstream must be the fixed local CardBI backend")
    root = Path(static_root) if static_root is not None else ROOT / "frontend/dist"
    root = root.resolve()
    if root.name != "dist" or not root.is_dir() or not (root / "index.html").is_file():
        raise ValueError("Remote gateway requires a built frontend/dist directory")

    async def proxy(request: Request) -> Response:
        if (
            request.method == "POST"
            and request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            != "application/json"
        ):
            return _error("JSON_REQUIRED", 415)
        body = await _bounded_body(request)
        if isinstance(body, Response):
            return body
        if request.method == "POST":
            try:
                json.loads(body.decode("utf-8"), parse_constant=_invalid_constant)
            except ValueError, UnicodeError, RecursionError:
                return _error("INVALID_JSON", 400)
        elif body:
            return _error("UNEXPECTED_BODY", 400)
        target = httpx.URL(UPSTREAM).copy_with(
            path=request.url.path, query=request.scope.get("query_string", b"")
        )
        incoming_hops = HOP_HEADERS | {
            token.strip().lower() for token in request.headers.get("connection", "").split(",")
        }
        forwarded = {
            key: request.headers[key]
            for key in ("accept", "content-type")
            if key in request.headers and key not in incoming_hops
        }
        try:
            async with httpx.AsyncClient(
                transport=transport,
                trust_env=False,
                timeout=httpx.Timeout(120, connect=5),
                follow_redirects=False,
            ) as client:
                upstream = await client.request(
                    request.method, target, content=body, headers=forwarded
                )
        except httpx.TimeoutException:
            return _error("UPSTREAM_TIMEOUT", 504)
        except httpx.HTTPError:
            return _error("UPSTREAM_UNAVAILABLE", 502)
        if 300 <= upstream.status_code < 400:
            return _error("UPSTREAM_REDIRECT_BLOCKED", 502)
        excluded = HOP_HEADERS | {
            token.strip().lower() for token in upstream.headers.get("connection", "").split(",")
        }
        excluded |= {
            "authorization",
            "cookie",
            "set-cookie",
            "www-authenticate",
            "content-length",
            "content-encoding",
        }
        response_headers = {
            key: value
            for key, value in upstream.headers.items()
            if key.lower() not in excluded and not key.lower().startswith("access-control-")
        }
        return Response(
            upstream.content, status_code=upstream.status_code, headers=response_headers
        )

    app = Starlette(
        routes=[
            Route("/api/{path:path}", proxy, methods=["GET", "HEAD", "POST"]),
            Mount("/", StaticFiles(directory=root, html=True, follow_symlink=False)),
        ]
    )
    return _Gate(app, user, secret)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        create_app(),
        host="127.0.0.1",
        port=8088,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
    )
