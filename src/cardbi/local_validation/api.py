"""Bounded authenticated HTTP adapter with explicit public response projections."""

from datetime import date, datetime
from enum import StrEnum
import re
from urllib.parse import parse_qsl
from uuid import uuid4

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

from cardbi.contracts.access import Principal
from cardbi.contracts.report_input import DateWindow, SafeCode
from cardbi.local_validation import api_models as models
from cardbi.local_validation.contracts import (
    LocalJob,
    LocalUnit,
    LocalReportSpec,
    LocalMerchantKey,
    LocalDimensionOption,
    LocalLaunchKey,
    LocalErrorCode,
)
from cardbi.local_validation.control_contracts import (
    LocalControlStatus,
    LocalControlReply,
    LocalPlanReply,
    LocalUnitPreview,
    LocalJobAccepted,
    LocalCoveragePreview,
    LocalCoverageReply,
    LocalDimensionsReply,
    LocalPendingReply,
    LocalPage,
    LocalJobSummary,
)
from cardbi.local_validation.ports import LocalServices
from cardbi.local_validation.security import guard_request, LocalSecurityError, SecurityCode
from cardbi.local_validation.settings import LocalWebSettings

PREFIX = "/api/v1/local-validation"
ROUTES = (
    ("GET", "/auth/status"),
    ("POST", "/auth/session"),
    ("POST", "/auth/logout"),
    ("GET", "/capabilities"),
    ("POST", "/plans"),
    ("POST", "/jobs"),
    ("GET", "/jobs"),
    ("GET", "/jobs/{id}"),
    ("POST", "/jobs/{id}/cancel"),
    ("GET", "/coverage"),
    ("GET", "/dimensions"),
    ("GET", "/control-requests/{id}"),
    ("POST", "/attempts/{id}/retry-plans"),
    ("POST", "/attempts/{id}/reconcile-local"),
    ("POST", "/jobs/{id}/resume-offline"),
    ("GET", "/reports/{id}"),
    ("GET", "/reports/{id}/html"),
    ("GET", "/reports/{id}/preview"),
)


class HttpFailure(Exception):
    def __init__(self, code: str, status: int) -> None:
        self.code, self.status = code, status
        super().__init__(code)


def safe_error(error: Exception, correlation: str) -> JSONResponse:
    code, status = "SOURCE_INCOMPLETE", 503
    known = (
        {c.value for c in LocalErrorCode}
        | {c.value for c in SafeCode}
        | {c.value for c in SecurityCode}
    )
    candidate = getattr(error, "code", None)
    if isinstance(candidate, str) and candidate in known:
        code = str(candidate)
        status = 409
        adapter_status = getattr(error, "status_code", None)
        if type(adapter_status) is int and adapter_status in {403, 404, 409, 422, 429, 503}:
            status = adapter_status
        if isinstance(error, HttpFailure):
            status = error.status
        elif isinstance(error, models.RequestDecodeError):
            status = 409 if code == "FORMAL_COLLECTION_DISABLED" else 422
        elif isinstance(error, LocalSecurityError):
            status = 403 if code == "REQUEST_REJECTED" else 401
        elif code == "UNAUTHORIZED":
            status = 403
        elif code == "LIMIT_EXCEEDED":
            status = 429
        elif code in {"INVALID_CONTRACT", "INVALID_ID", "INVALID_WINDOW", "UNKNOWN_DIMENSION"}:
            status = 422
    return JSONResponse(
        {"detail": {"code": code, "correlation_id": correlation}}, status_code=status
    )


def headers(request: Request) -> tuple[tuple[str, str], ...]:
    pairs = tuple((k.decode("latin-1"), v.decode("latin-1")) for k, v in request.scope["headers"])
    guard_request(method=request.method, headers=pairs)
    for name in ("cookie", "x-csrf-token", "idempotency-key", "content-type", "content-length"):
        if sum(k.lower() == name for k, _ in pairs) > 1:
            raise LocalSecurityError(SecurityCode.REQUEST_REJECTED)
    return pairs


def _cookie(request: Request) -> str | None:
    raw = request.headers.get("cookie", "")
    if len(raw) > 4096:
        raise LocalSecurityError(SecurityCode.REQUEST_REJECTED)
    tokens = [
        part.strip().partition("=")[2]
        for part in raw.split(";")
        if part.strip().partition("=")[0] == "cardbi_local_session"
    ]
    if len(tokens) > 1:
        raise LocalSecurityError(SecurityCode.REQUEST_REJECTED)
    return tokens[0] if tokens else None


def _key(request: Request) -> str:
    key = request.headers.get("idempotency-key", "")
    if not 1 <= len(key) <= 128 or any(ord(c) < 32 or ord(c) == 127 for c in key):
        raise models.RequestDecodeError()
    return key


async def _body(request: Request, *, form: bool = False) -> bytes:
    content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if content_type != ("application/x-www-form-urlencoded" if form else "application/json"):
        raise models.RequestDecodeError()
    result = bytearray()
    async for chunk in request.stream():
        if len(result) + len(chunk) > models.MAX_BODY_BYTES:
            raise HttpFailure("LIMIT_EXCEEDED", 413)
        result.extend(chunk)
    return bytes(result)


def _actor_status(actor: Principal | None) -> dict[str, object]:
    return {
        "authenticated": actor is not None,
        "actor_ref": actor.actor_ref if actor else None,
        "role": actor.role.value if actor else None,
        "institution_ids": list(actor.institution_ids) if actor else [],
    }


# Every traversed DTO has an explicit allowlist; new private fields never auto-publish.
_FIELDS: dict[type[object], tuple[str, ...]] = {
    DateWindow: ("start", "end"),
    LocalMerchantKey: ("institution_id", "merchant_id"),
    LocalLaunchKey: ("mode", "source", "institution_id", "business_date"),
    LocalControlStatus: (
        "request_id",
        "kind",
        "state",
        "target_id",
        "plan_id",
        "job_id",
        "safe_error",
        "created_at_utc",
        "expires_at_utc",
        "completion_recorded",
    ),
    LocalControlReply: ("control", "correlation_id"),
    LocalPlanReply: (
        "request_id",
        "plan_id",
        "digest",
        "spec",
        "units",
        "timeout_seconds",
        "source_unit_count",
        "created_at_utc",
        "expires_at_utc",
        "correlation_id",
    ),
    LocalUnitPreview: (
        "unit_id",
        "key",
        "disposition",
        "input_version_id",
        "prior_attempt_id",
        "existing_job_id",
        "safe_error",
    ),
    LocalJobAccepted: ("job_id", "state", "stage", "correlation_id"),
    LocalCoveragePreview: ("key", "state", "input_version_id", "attempt_id", "job_id"),
    LocalCoverageReply: ("units", "generation", "checked_at_utc", "correlation_id"),
    LocalDimensionsReply: (
        "request_id",
        "plan_id",
        "result_plan_id",
        "input_version_ids",
        "options",
        "covered_units",
        "complete",
        "checked_at_utc",
        "expires_at_utc",
        "correlation_id",
    ),
    LocalDimensionOption: ("dimension", "value", "merchant_key"),
    LocalPage: ("items", "limit", "offset", "has_more"),
    LocalJobSummary: (
        "job_id",
        "plan_id",
        "state",
        "stage",
        "created_at_utc",
        "window",
        "comparison_window",
        "institution_ids",
        "report_only",
        "cancel_requested",
        "safe_error",
        "snapshot_id",
    ),
    LocalJob: (
        "job_id",
        "plan_id",
        "state",
        "stage",
        "request",
        "created_at_utc",
        "cancel_requested",
        "safe_error",
        "snapshot_id",
        "units",
    ),
}


def public(value: object) -> object:
    if value is None or type(value) in (str, int, bool):
        return value
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, tuple):
        return [public(v) for v in value]
    if isinstance(value, LocalReportSpec):
        return {
            "window": public(value.window),
            "comparison_window": public(value.comparison_window),
            "institution_ids": public(value.institution_ids),
            "merchant_keys": public(value.merchant_keys),
            "filters": {
                name: public(getattr(value.filters, name))
                for name in (
                    "payment_channel_ids",
                    "owning_channel_ids",
                    "currencies",
                    "card_types",
                    "payment_type_ids",
                    "three_ds_tags",
                )
            },
        }
    if isinstance(value, LocalUnit):
        attempt = value.attempt
        return {
            "unit_id": value.unit_id,
            "key": public(value.reuse_key.launch_key),
            "input_version_id": value.input_receipt.input_version_id
            if value.input_receipt
            else None,
            "attempt_id": attempt.attempt_id if attempt else None,
            "state": attempt.state.value if attempt else None,
            "prior_attempt_id": value.prior_attempt_id,
        }
    names = _FIELDS.get(type(value))
    if names is None:
        raise HttpFailure("INVALID_CONTRACT", 503)
    return {name: public(getattr(value, name)) for name in names}


def _reply(value: object, status: int = 200) -> JSONResponse:
    if isinstance(value, LocalPendingReply):
        return JSONResponse(
            {
                "detail": {
                    "code": "CONTROL_PENDING",
                    "correlation_id": value.correlation_id,
                    "request_id": value.request_id,
                    "control": public(value.control),
                }
            },
            status_code=503,
            headers={"Retry-After": "2"},
        )
    return JSONResponse(public(value), status_code=status)


def router(services: LocalServices, settings: LocalWebSettings) -> APIRouter:
    result = APIRouter(prefix=PREFIX)

    async def endpoint(request: Request) -> Response:
        pairs = headers(request)
        correlation: str = request.state.correlation_id
        path = request.url.path[len(PREFIX) :]
        query = tuple(request.query_params.multi_items())
        cookie = _cookie(request)
        if path not in ("/dimensions", "/coverage", "/jobs") and query:
            raise models.RequestDecodeError()
        if path == "/auth/session":
            raw = await _body(request, form=True)
            try:
                text = raw.decode("utf-8")
                if re.search(r"%(?![0-9a-fA-F]{2})", text):
                    raise ValueError()
                form = parse_qsl(
                    text,
                    strict_parsing=True,
                    keep_blank_values=True,
                    encoding="utf-8",
                    errors="strict",
                    max_num_fields=2,
                )
                if len(form) != 1 or form[0][0] != "bootstrap_code" or len(form[0][1]) > 128:
                    raise ValueError()
            except ValueError, UnicodeError:
                raise models.RequestDecodeError() from None
            grant = services.sessions.exchange_bootstrap(form[0][1], headers=pairs)
            response = JSONResponse(
                {**_actor_status(grant.principal), "csrf_token": grant.csrf_token}
            )
            c = grant.cookie
            response.set_cookie(
                c.name,
                c.value,
                httponly=c.httponly,
                samesite=c.samesite,
                secure=c.secure,
                path=c.path,
            )
            return response
        if path == "/auth/status":
            try:
                actor = services.sessions.authenticate(cookie, method="GET", headers=pairs)
            except LocalSecurityError as error:
                if error.code is not SecurityCode.AUTHENTICATION_REQUIRED:
                    raise
                actor = None
            return JSONResponse(_actor_status(actor))
        actor = services.sessions.authenticate(
            cookie,
            method=request.method,
            headers=pairs,
            csrf_token=request.headers.get("x-csrf-token"),
        )
        facade = services.console
        if path == "/auth/logout":
            models.decode_empty_action(await _body(request))
            services.sessions.logout(
                cookie, headers=pairs, csrf_token=request.headers.get("x-csrf-token")
            )
            response = JSONResponse({"authenticated": False})
            response.delete_cookie(
                "cardbi_local_session", path="/", httponly=True, samesite="strict"
            )
            return response
        if path == "/capabilities":
            return JSONResponse(
                {
                    "mode": "local_nonformal",
                    "local_enabled": True,
                    "formal_enabled": False,
                    "institution_ids": list(actor.institution_ids),
                    "source": settings.policy.source,
                    "account_key": settings.policy.account_key,
                    "worker_ready": None,
                    "source_ready": None,
                }
            )
        if path == "/plans":
            body = models.decode_plan_request(await _body(request))
            return _reply(
                await run_in_threadpool(
                    facade.preview, body.to_spec(), actor, _key(request), correlation
                )
            )
        if path == "/jobs" and request.method == "POST":
            if query:
                raise models.RequestDecodeError()
            job = models.decode_job_request(await _body(request))
            return _reply(
                await run_in_threadpool(
                    facade.confirm_job, job.plan_id, job.digest, actor, _key(request), correlation
                ),
                202,
            )
        if path == "/jobs":
            return _reply(
                await run_in_threadpool(facade.list_jobs, actor, models.decode_pagination(query))
            )
        if path == "/coverage":
            if len(query) != 1 or query[0][0] != "plan_id":
                raise models.RequestDecodeError()
            return _reply(
                await run_in_threadpool(
                    facade.coverage, models.decode_path_id(query[0][1]), actor, correlation
                )
            )
        if path == "/dimensions":
            dimensions = models.decode_dimensions_query(query)
            return _reply(
                await run_in_threadpool(
                    facade.dimensions,
                    dimensions.plan_id,
                    actor,
                    dimensions.page,
                    _key(request),
                    correlation,
                )
            )
        identity = models.decode_path_id(request.path_params["id"])
        if path.startswith("/control-requests/"):
            return _reply(
                await run_in_threadpool(facade.control_status, identity, actor, correlation)
            )
        if path.startswith("/attempts/"):
            if path.endswith("/retry-plans"):
                retry = models.decode_retry_request(await _body(request))
                return _reply(
                    await run_in_threadpool(
                        facade.retry_preview,
                        identity,
                        retry.reason,
                        retry.remote_risk_accepted,
                        actor,
                        _key(request),
                        correlation,
                    )
                )
            models.decode_empty_action(await _body(request))
            return _reply(
                await run_in_threadpool(
                    facade.reconcile, identity, actor, _key(request), correlation
                ),
                202,
            )
        if path.startswith("/jobs/"):
            if request.method == "GET":
                return _reply(await run_in_threadpool(facade.job, identity, actor))
            models.decode_empty_action(await _body(request))
            if path.endswith("/cancel"):
                return _reply(await run_in_threadpool(facade.cancel, identity, actor))
            return _reply(
                await run_in_threadpool(facade.resume, identity, actor, _key(request), correlation),
                202,
            )
        if path.endswith(("/html", "/preview")):
            if path.endswith("/html"):
                content = await run_in_threadpool(
                    facade.download_html, identity, actor, correlation
                )
            else:
                content = await run_in_threadpool(facade.html, identity, actor)
            if len(content) > settings.policy.max_html_bytes:
                raise HttpFailure("LIMIT_EXCEEDED", 503)
            disposition = "attachment" if path.endswith("/html") else "inline"
            return Response(
                content,
                media_type="text/html",
                headers={
                    "Content-Disposition": f'{disposition}; filename="local-report-{uuid4().hex}.html"',
                    "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'",
                },
            )
        from cardbi.local_validation.serialization import local_report_envelope_to_json

        envelope = await run_in_threadpool(facade.report, identity, actor)
        return Response(local_report_envelope_to_json(envelope), media_type="application/json")

    for method, path in ROUTES:
        result.add_api_route(path, endpoint, methods=[method], response_model=None)
    return result
