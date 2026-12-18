"""Bounded dashboard HTTP delegation; no source executor or Worker surface."""

import json
import re
from typing import TYPE_CHECKING

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response
from cardbi.contracts.access import Principal

from cardbi.local_validation.api import _body, _cookie, _key, headers
from cardbi.local_validation.api_models import RequestDecodeError, decode_path_id
from cardbi.local_validation.contracts import LocalMerchantKey
from cardbi.local_validation.security import LocalSessionAuthenticator
from .query import DashboardOptions, DashboardQueryService
from .query_contracts import DashboardOption
from .request_models import (
    decode_options_batch,
    decode_build,
    decode_collection,
    decode_options,
    decode_query,
)
from .serialization import to_json
from .status import DashboardStatus, DashboardStatusService, unavailable_status

if TYPE_CHECKING:
    from .build_service import DashboardBuildService
    from .archive import DashboardArchiveService
    from .collection import CollectionService
    from .observed_catalog import ObservedReportCatalog

PREFIX = "/api/v1/local-validation/dashboard"
DIMENSIONS = {
    "payment_channel_id": "payment_channel_ids",
    "owning_channel_id": "owning_channel_ids",
    "merchant": "merchant_keys",
    "currency": "currencies",
    "card_type": "card_types",
    "payment_type_id": "payment_type_ids",
    "three_ds_tag": "three_ds_tags",
}


def _option(option: DashboardOption) -> dict[str, object]:
    option.__post_init__()
    merchant = option.value if isinstance(option.value, LocalMerchantKey) else None
    return {
        "value": None if merchant is not None else option.value,
        "merchant_key": None
        if merchant is None
        else {
            "institution_id": merchant.institution_id,
            "merchant_id": merchant.merchant_id,
        },
        "label": option.label,
    }


def _page(page: DashboardOptions, dimension: str) -> dict[str, object]:
    page.__post_init__()
    return {
        "version": page.version,
        "snapshot_id": page.snapshot_id,
        "dataset_sha256": page.dataset_sha256,
        "query_sha256": page.query_sha256,
        "dimension": dimension,
        "options": [_option(item) for item in page.options],
        "selected": [_option(item) for item in page.selected],
        "next_cursor": page.next_cursor,
    }


def _status(value: DashboardStatus) -> dict[str, object]:
    value.__post_init__()
    return {
        "version": value.version,
        "state": value.state.value,
        "reasons": list(value.reasons),
        "snapshot_id": value.snapshot_id,
        "dataset_sha256": value.dataset_sha256,
        "scope": None if value.scope is None else json.loads(to_json(value.scope)),
        "coverage": None if value.coverage is None else json.loads(to_json(value.coverage)),
        "cutoff_utc": None
        if value.cutoff_utc is None
        else value.cutoff_utc.isoformat().replace("+00:00", "Z"),
        "worker_ready": value.worker_ready,
        "source_ready": value.source_ready,
        "formal_enabled": value.formal_enabled,
    }


def router(
    sessions: LocalSessionAuthenticator,
    reads: DashboardQueryService,
    *,
    options_batch: bool = False,
    status: DashboardStatusService | None = None,
    collections: "CollectionService | None" = None,
    archives: "DashboardArchiveService | None" = None,
    builds: "DashboardBuildService | None" = None,
    observed_reports: "ObservedReportCatalog | None" = None,
) -> APIRouter:
    if type(options_batch) is not bool:
        raise TypeError("INVALID_CAPABILITY")
    result = APIRouter(prefix=PREFIX)

    async def authenticate(request: Request) -> Principal:
        pairs = headers(request)
        if request.query_params:
            raise RequestDecodeError()
        return sessions.authenticate(
            _cookie(request),
            method=request.method,
            headers=pairs,
            csrf_token=request.headers.get("x-csrf-token"),
        )

    if observed_reports is not None:
        observed_catalog = observed_reports

        @result.get("/observed-reports")
        async def observed_list(request: Request) -> JSONResponse:
            actor = await authenticate(request)
            items = await run_in_threadpool(observed_catalog.list, actor)
            return JSONResponse({"reports": list(items),
                                 "correlation_id": request.state.correlation_id})

        @result.get("/observed-reports/{report_id}/html")
        async def observed_html(request: Request, report_id: str) -> Response:
            actor = await authenticate(request)
            if re.fullmatch(r"[0-9a-f]{64}", report_id) is None:
                raise RequestDecodeError()
            content = await run_in_threadpool(observed_catalog.read_html, report_id, actor)
            return Response(content, media_type="text/html", headers={
                "Content-Disposition": f'inline; filename="cardbi-observed-{report_id}.html"',
                # Scripted review HTML has an opaque origin and its own hash CSP.
                "Content-Security-Policy": "sandbox allow-scripts; frame-ancestors 'self'",
            })

    @result.get("/status")
    async def current_status(request: Request) -> JSONResponse:
        actor = await authenticate(request)
        value = (
            unavailable_status()
            if status is None
            else await run_in_threadpool(status.status, actor)
        )
        return JSONResponse(
            {"status": _status(value), "correlation_id": request.state.correlation_id}
        )

    @result.post("/query")
    async def query(request: Request) -> JSONResponse:
        actor = await authenticate(request)
        model = decode_query(await _body(request))
        view = await run_in_threadpool(reads.query, model, actor)
        return JSONResponse(
            {"view": json.loads(to_json(view)), "correlation_id": request.state.correlation_id}
        )

    @result.post("/options")
    async def options(request: Request) -> JSONResponse:
        actor = await authenticate(request)
        model = decode_options(await _body(request))
        page = await run_in_threadpool(
            reads.options,
            model.query,
            DIMENSIONS[model.dimension],
            model.after,
            actor,
            limit=model.limit,
        )
        return JSONResponse(
            {"page": _page(page, model.dimension), "correlation_id": request.state.correlation_id}
        )

    if options_batch:

        @result.post("/options-batch")
        async def batch_options(request: Request) -> JSONResponse:
            actor = await authenticate(request)
            model = decode_options_batch(await _body(request))
            batch = await run_in_threadpool(
                reads.options_batch, model.query, actor, limit=model.limit
            )
            batch.__post_init__()
            return JSONResponse(
                {
                    "batch": {
                        "version": batch.version,
                        "snapshot_id": batch.snapshot_id,
                        "dataset_sha256": batch.dataset_sha256,
                        "query_sha256": batch.query_sha256,
                        "pages": {
                            wire: _page(page, wire)
                            for wire, page in zip(DIMENSIONS, batch.pages, strict=True)
                        },
                    },
                    "correlation_id": request.state.correlation_id,
                }
            )

    if collections is not None:
        collection_service = collections

        @result.post("/collect")
        async def collect(request: Request) -> JSONResponse:
            actor = await authenticate(request)
            key = _key(request)
            spec = decode_collection(await _body(request))
            value = await run_in_threadpool(
                collection_service.submit, spec, actor, key, request.state.correlation_id
            )
            return JSONResponse(
                {
                    "collection": json.loads(to_json(value)),
                    "correlation_id": request.state.correlation_id,
                },
                status_code=202,
            )

        @result.get("/collections/{request_id}")
        async def collection(request: Request, request_id: str) -> JSONResponse:
            actor = await authenticate(request)
            identity = decode_path_id(request_id)
            value = await run_in_threadpool(collection_service.get, identity, actor)
            return JSONResponse(
                {
                    "collection": json.loads(to_json(value)),
                    "correlation_id": request.state.correlation_id,
                }
            )

    if archives is not None:
        archive_service = archives

        @result.post("/archives")
        async def archive_submit(request: Request) -> JSONResponse:
            actor = await authenticate(request)
            key = _key(request)
            query = decode_query(await _body(request))
            value = await run_in_threadpool(archive_service.submit, query, actor, key)
            return JSONResponse(
                {
                    "archive": json.loads(to_json(value)),
                    "correlation_id": request.state.correlation_id,
                },
                status_code=202,
            )

        @result.get("/archives/{archive_id}")
        async def archive_status(request: Request, archive_id: str) -> JSONResponse:
            actor = await authenticate(request)
            identity = decode_path_id(archive_id)
            value = await run_in_threadpool(archive_service.get, identity, actor)
            return JSONResponse(
                {
                    "archive": json.loads(to_json(value)),
                    "correlation_id": request.state.correlation_id,
                }
            )

        @result.get("/archives/{archive_id}/download")
        async def archive_download(request: Request, archive_id: str) -> Response:
            actor = await authenticate(request)
            identity = decode_path_id(archive_id)
            content = await run_in_threadpool(
                archive_service.download, identity, actor, request.state.correlation_id
            )
            if type(content) is not bytes or len(content) > 20 * 1024 * 1024:
                raise RequestDecodeError("LIMIT_EXCEEDED")
            return Response(
                content,
                media_type="text/html",
                headers={
                    "Content-Disposition": f'attachment; filename="cardbi-dashboard-{identity}.html"',
                    "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'",
                },
            )

    if builds is not None:
        build_service = builds

        @result.post("/analysis-builds")
        async def build_submit(request: Request) -> JSONResponse:
            actor = await authenticate(request)
            key = _key(request)
            scope = decode_build(await _body(request))
            value = await run_in_threadpool(build_service.submit, scope, actor, key)
            return JSONResponse(
                {
                    "build": json.loads(to_json(value)),
                    "correlation_id": request.state.correlation_id,
                },
                status_code=202,
            )

        @result.get("/analysis-builds/{build_id}")
        async def build_status(request: Request, build_id: str) -> JSONResponse:
            actor = await authenticate(request)
            identity = decode_path_id(build_id)
            value = await run_in_threadpool(build_service.get, identity, actor)
            return JSONResponse(
                {
                    "build": json.loads(to_json(value)),
                    "correlation_id": request.state.correlation_id,
                }
            )

    return result
