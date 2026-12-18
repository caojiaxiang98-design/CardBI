"""In-process ASGI contracts with synthetic injected Web-only ports."""

from dataclasses import replace
from datetime import timedelta
from importlib import import_module
import asyncio
import json
import selectors
import time

from fastapi.testclient import TestClient
import pytest

from cardbi.local_validation.security import LocalSessionAuthenticator
from cardbi.local_validation.settings import LocalWebSettings
from cardbi.local_validation.contracts import LocalErrorCode
from cardbi.local_validation.repository import LocalRepositoryError
from tests.helpers.local_validation import NOW, principal
from tests.unit.local_validation.test_console_service import service

from sqlalchemy import URL

SYNTHETIC_CREDENTIAL = "synthetic"

BASE = "/api/v1/local-validation"
WRITE = {"Origin": "http://127.0.0.1:8091", "Sec-Fetch-Site": "same-origin"}


class _MemorySelector(selectors.SelectSelector):
    def select(self, timeout=None):
        # ASGI transport has no file/network descriptors. Poll thread-safe callbacks
        # without Python/Windows' loopback socketpair fallback in this sandbox.
        assert not self.get_map()
        time.sleep(min(timeout, 0.001) if timeout is not None else 0.001)
        return []


class _MemoryLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        super().__init__(_MemorySelector())

    def _make_self_pipe(self):
        pass

    def _close_self_pipe(self):
        pass

    def _write_to_self(self):
        pass


def settings():
    return LocalWebSettings(
        URL.create(
            "mysql+pymysql",
            username="cardbi_local_control",
            password=SYNTHETIC_CREDENTIAL,
            host="127.0.0.1",
            port=3306,
            database="cardbi_local_test",
        ).render_as_string(hide_password=False),
        URL.create(
            "mysql+pymysql",
            username="cardbi_local_read",
            password=SYNTHETIC_CREDENTIAL,
            host="127.0.0.1",
            port=3306,
            database="cardbi_local_test",
        ).render_as_string(hide_password=False),
    )


def client(logged_in=True):
    facade, ports, _ = service()
    sessions = LocalSessionAuthenticator(
        actor_ref=principal().actor_ref,
        institution_ids=principal().institution_ids,
        allowed_institution_ids=principal().institution_ids,
        clock=lambda: NOW,
    )
    bundle = import_module("cardbi.local_validation.ports").LocalServices(sessions, facade)
    app = import_module("cardbi.local_validation.app").create_local_app(bundle, settings())
    test = TestClient(
        app, base_url="http://127.0.0.1:8091", backend_options={"loop_factory": _MemoryLoop}
    )
    test.headers.update(WRITE)
    if logged_in:
        response = test.post(
            BASE + "/auth/session",
            content="bootstrap_code=" + sessions.take_bootstrap_for_terminal(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert response.status_code == 200, response.text
        test.headers["X-CSRF-Token"] = response.json()["csrf_token"]
        test.headers["Idempotency-Key"] = "synthetic-key"
    return test, ports, sessions


def plan_body():
    return {
        "window": {"start": "2026-10-17", "end": "2026-10-18"},
        "institution_ids": list(principal().institution_ids),
    }


def test_login_status_logout_and_no_publication_prerequisite():
    test, ports, _ = client()
    status = test.get(BASE + "/auth/status")
    assert status.json()["authenticated"] is True
    assert "csrf_token" not in status.json() and "cookie" not in status.text
    assert test.get(BASE + "/capabilities").json()["formal_enabled"] is False
    assert test.post(BASE + "/auth/logout", json={}).status_code == 200
    assert test.get(BASE + "/jobs").status_code == 401
    assert ports.source_calls == 0


def test_pending_shape_completed_replay_actual_job_202_and_zero_source_reads():
    test, ports, _ = client()
    pending = test.post(BASE + "/plans", json=plan_body())
    assert pending.status_code == 503
    assert pending.headers["Retry-After"] == "2"
    assert set(pending.json()) == {"detail"}
    assert set(pending.json()["detail"]) == {"code", "correlation_id", "request_id", "control"}
    assert pending.json()["detail"]["code"] == "CONTROL_PENDING"
    ports.complete_after = 1
    plan = test.post(BASE + "/plans", json=plan_body())
    assert plan.status_code == 200
    assert plan.json()["digest"] == "d" * 64
    accepted = test.post(
        BASE + "/jobs", json={"plan_id": "plan1", "digest": "d" * 64, "confirmation": True}
    )
    assert accepted.status_code == 202 and accepted.json()["job_id"] == "job1"
    for path in (
        "/jobs",
        "/jobs/job1",
        "/coverage?plan_id=plan1",
        "/dimensions?plan_id=plan1",
        "/control-requests/request1",
    ):
        response = test.get(BASE + path)
        assert response.status_code == 200, response.text
        assert "SECRET-owner" not in response.text and "fencing_token" not in response.text
        assert response.headers["Cache-Control"] == "no-store"
    for path in ("/reports/snapshot1/html", "/reports/snapshot1/preview"):
        response = test.get(BASE + path)
        assert response.content == ports.html_bytes
        assert "sandbox" in response.headers["Content-Security-Policy"]
    assert ports.source_calls == 0


@pytest.mark.parametrize(
    "path,body",
    [
        ("/plans", {"mode": "formal"}),
        ("/jobs", {"mode": "managed"}),
        ("/attempts/attempt1/retry-plans", {"mode": "formal"}),
    ],
)
def test_formal409_before_enqueue(path, body):
    test, ports, _ = client()
    response = test.post(BASE + path, json=body)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "FORMAL_COLLECTION_DISABLED"
    assert ports.calls == []


@pytest.mark.parametrize(
    "headers",
    [
        [("Host", "127.0.0.1:8091"), ("Host", "evil")],
        [("X-Forwarded-Host", "127.0.0.1:8091")],
        [("Origin", "http://evil")],
        [("Sec-Fetch-Site", "cross-site")],
        [("X-CSRF-Token", "forged")],
        [("X-CSRF-Token", "x"), ("X-CSRF-Token", "y")],
    ],
)
def test_guards_before_any_effect(headers):
    test, ports, _ = client()
    response = test.post(BASE + "/plans", json=plan_body(), headers=headers)
    assert response.status_code in (401, 403, 422)
    assert ports.calls == []


def test_body_stream_cap_without_trusting_content_length_and_safe_errors():
    test, ports, _ = client()
    response = test.post(
        BASE + "/plans",
        content=iter([b" " * 32768] * 3),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413 and ports.calls == []
    for raw in (
        b'{"window":1,"window":2}',
        json.dumps({**plan_body(), "profile": "SECRET"}).encode(),
    ):
        response = test.post(
            BASE + "/plans", content=raw, headers={"Content-Type": "application/json"}
        )
        assert response.status_code == 422 and "SECRET" not in response.text


def test_unauthorized_scope_reads_actions_and_downloads_fail_closed():
    test, ports, _ = client()
    ports.plan = replace(ports.plan, actor_ref="other-actor")
    for path in (
        "/jobs/job1",
        "/coverage?plan_id=plan1",
        "/dimensions?plan_id=plan1",
        "/reports/snapshot1",
        "/reports/snapshot1/html",
        "/reports/snapshot1/preview",
    ):
        assert test.get(BASE + path).status_code == 403
    assert test.post(BASE + "/jobs/job1/cancel", json={}).status_code == 403


def test_reconcile_resume_are_only_accepted_controls_and_queuefull_is429():
    test, ports, _ = client()
    for path in ("/attempts/attempt1/reconcile-local", "/jobs/job1/resume-offline"):
        response = test.post(BASE + path, json={})
        assert response.status_code == 202 and "control" in response.json()

    def full(*args):
        raise LocalRepositoryError(LocalErrorCode.LIMIT_EXCEEDED)

    ports.submit_preview = full
    response = test.post(BASE + "/plans", json=plan_body())
    assert response.status_code == 429 and ports.source_calls == 0


def test_anonymous_login_form_is_strict_and_bootstrap_is_single_use():
    test, _, sessions = client(False)
    code = sessions.take_bootstrap_for_terminal()
    for data in ("bootstrap_code=" + code + "&role=admin", "bootstrap_code=x&bootstrap_code=y"):
        assert (
            test.post(
                BASE + "/auth/session",
                content=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            ).status_code
            == 422
        )
    response = test.post(
        BASE + "/auth/session",
        content="bootstrap_code=" + code,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 200
    assert "HttpOnly" in response.headers["Set-Cookie"]
    assert "SameSite=strict" in response.headers["Set-Cookie"]
    assert (
        test.post(
            BASE + "/auth/session",
            content="bootstrap_code=" + code,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ).status_code
        == 401
    )


def test_unavailable_before_control_has_no_invented_request_id_or_input_echo():
    test, ports, _ = client()

    def unavailable(*args):
        raise LocalRepositoryError(LocalErrorCode.SOURCE_FAILED, 503)

    ports.submit_preview = unavailable
    response = test.post(BASE + "/plans", json=plan_body())
    assert response.status_code == 503
    assert set(response.json()["detail"]) == {"code", "correlation_id"}

    def unknown(*args):
        raise RuntimeError("SECRET-profile-path-password")

    ports.submit_preview = unknown
    response = test.post(BASE + "/plans", json=plan_body())
    assert response.status_code == 503 and "SECRET" not in response.text


def test_expired_cookie_duplicate_key_and_missing_auth_fail_before_ports():
    test, ports, sessions = client()
    response = test.post(
        BASE + "/plans",
        json=plan_body(),
        headers=[("Idempotency-Key", "one"), ("Idempotency-Key", "two")],
    )
    assert response.status_code in (403, 422) and ports.calls == []
    sessions._clock = lambda: NOW + timedelta(minutes=30)
    assert test.get(BASE + "/jobs").status_code == 401
    assert ports.calls == []


def test_body_reader_stops_at_cap_before_consuming_remaining_stream():
    api = import_module("cardbi.local_validation.api")
    consumed = []

    class RequestStream:
        headers = {"content-type": "application/json"}

        async def stream(self):
            for index, chunk in enumerate((b" " * 65536, b"x", b"never-read")):
                consumed.append(index)
                yield chunk

    loop = _MemoryLoop()
    try:
        with pytest.raises(api.HttpFailure) as caught:
            loop.run_until_complete(api._body(RequestStream()))
        assert caught.value.status == 413
        assert consumed == [0, 1]
    finally:
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.close()


def test_unknown_route_and_method_errors_keep_closed_envelope():
    test, ports, _ = client()
    for method, path, status in (("GET", "/unknown-sensitive-path", 404), ("DELETE", "/jobs", 405)):
        response = test.request(method, BASE + path)
        assert response.status_code == status
        assert set(response.json()["detail"]) == {"code", "correlation_id"}
        assert "sensitive" not in response.text
    assert ports.calls == []


def test_report_json_is_existing_envelope_codec_not_a_second_model():
    from tests.unit.local_validation.test_report_builder import fixture, builder, spec
    from cardbi.local_validation.serialization import local_report_envelope_to_json

    bundle, receipts = fixture()
    envelope = builder(bundle).build(receipts, spec())
    test, ports, _ = client()

    def resolve(identity, actor):
        ports.authorized(actor)
        assert identity == envelope.snapshot_id
        return envelope

    ports.resolve = resolve
    response = test.get(BASE + "/reports/" + envelope.snapshot_id)
    assert response.status_code == 200
    assert response.content == local_report_envelope_to_json(envelope)
    assert response.json()["mode"] == "local_nonformal" and ports.source_calls == 0


def test_reduced_institution_scope_cannot_read_job_report_options_or_html():
    test, ports, sessions = client(False)
    from cardbi.local_validation.security import LocalSessionAuthenticator

    # New trusted server configuration grants a strict subset, not a request override.
    narrow = LocalSessionAuthenticator(
        actor_ref=principal().actor_ref,
        institution_ids=("100570000001",),
        allowed_institution_ids=principal().institution_ids,
        clock=lambda: NOW,
    )
    facade = service(ports)[0]
    ports_module = import_module("cardbi.local_validation.ports")
    app = import_module("cardbi.local_validation.app").create_local_app(
        ports_module.LocalServices(narrow, facade), settings()
    )
    test = TestClient(
        app, base_url="http://127.0.0.1:8091", backend_options={"loop_factory": _MemoryLoop}
    )
    test.headers.update(WRITE)
    response = test.post(
        BASE + "/auth/session",
        content="bootstrap_code=" + narrow.take_bootstrap_for_terminal(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    test.headers["X-CSRF-Token"] = response.json()["csrf_token"]
    test.headers["Idempotency-Key"] = "scope-key"
    for path in (
        "/jobs/job1",
        "/dimensions?plan_id=plan1",
        "/reports/snapshot1",
        "/reports/snapshot1/html",
    ):
        assert test.get(BASE + path).status_code == 403
