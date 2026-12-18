"""Closed local-only control/read API, independent of complete publication."""

import re
from typing import Any

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

from cardbi.connector.smartbi.native_result import _parse_json
from cardbi.local_validation.api import _body, _cookie, _key, headers
from cardbi.local_validation.api_models import RequestDecodeError
from cardbi.local_validation.security import LocalSessionAuthenticator
from .service import LocalRunService

PREFIX = "/api/v1/local-validation/dashboard/local-runs"


def _identity(value: str) -> str:
    if re.fullmatch(r"[0-9a-f]{32}", value) is None:
        raise RequestDecodeError()
    return value


def _decode(raw: bytes, *, retry: bool = False) -> dict[str, Any]:
    parsed = _parse_json(raw)
    keys = {"accepted_once"} if retry else {
        "start_date", "end_date", "institution_ids", "accepted_once"}
    if type(parsed) is not dict or set(parsed) != keys or parsed["accepted_once"] is not True:
        raise RequestDecodeError()
    if not retry and (
        any(type(parsed[key]) is not str or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", parsed[key]) is None
            for key in ("start_date", "end_date"))
        or type(parsed["institution_ids"]) is not list
        or not 1 <= len(parsed["institution_ids"]) <= 2
        or any(type(value) is not str or len(value) > 128 for value in parsed["institution_ids"])
    ):
        raise RequestDecodeError()
    return parsed


def router(sessions: LocalSessionAuthenticator, service: LocalRunService) -> APIRouter:
    result = APIRouter(prefix=PREFIX)

    def authenticate(request: Request) -> Any:
        if request.query_params:
            raise RequestDecodeError()
        return sessions.authenticate(_cookie(request), method=request.method,
                                      headers=headers(request),
                                      csrf_token=request.headers.get("x-csrf-token"))

    def envelope(request: Request, run: Any) -> JSONResponse:
        return JSONResponse({"run": run, "correlation_id": request.state.correlation_id})

    @result.post("")
    async def submit(request: Request) -> JSONResponse:
        actor = authenticate(request)
        body = _decode(await _body(request))
        value = await run_in_threadpool(service.submit, body, actor, _key(request))
        response = envelope(request, value)
        response.status_code = 202
        return response

    @result.get("")
    async def list_runs(request: Request) -> JSONResponse:
        actor = authenticate(request)
        values = await run_in_threadpool(service.list, actor)
        return JSONResponse({"runs": list(values), "correlation_id": request.state.correlation_id})

    @result.get("/{run_id}")
    async def status(request: Request, run_id: str) -> JSONResponse:
        actor = authenticate(request)
        return envelope(request, await run_in_threadpool(service.get, _identity(run_id), actor))

    @result.post("/{run_id}/retry")
    async def retry(request: Request, run_id: str) -> JSONResponse:
        actor = authenticate(request)
        body = _decode(await _body(request), retry=True)
        value = await run_in_threadpool(service.retry, _identity(run_id), body, actor, _key(request))
        response = envelope(request, value)
        response.status_code = 202
        return response

    @result.get("/{run_id}/report")
    async def report(request: Request, run_id: str) -> Response:
        actor = authenticate(request)
        content = await run_in_threadpool(service.report, _identity(run_id), actor)
        return Response(content, media_type="text/html", headers={
            "Content-Security-Policy": "sandbox allow-scripts; frame-ancestors 'self'",
            "Content-Disposition": 'inline; filename="cardbi-local-nonformal-report.html"',
        })

    return result
