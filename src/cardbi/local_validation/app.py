"""Local ASGI construction is side-effect free and independent of formal publication."""

from collections.abc import Awaitable, Callable
from uuid import uuid4
from typing import TYPE_CHECKING

from fastapi import FastAPI, Request
from starlette.responses import Response
from starlette.exceptions import HTTPException

from cardbi.local_validation.api import headers, router, safe_error, HttpFailure
from cardbi.local_validation.pages import router as local_pages_router
from cardbi.local_validation.ports import LocalServices
from cardbi.local_validation.settings import LocalWebSettings

if TYPE_CHECKING:
    from cardbi.local_validation.dashboard.build_service import DashboardBuildService
    from cardbi.local_validation.dashboard.archive import DashboardArchiveService
    from cardbi.local_validation.dashboard.collection import CollectionService
    from cardbi.local_validation.dashboard.query import DashboardQueryService
    from cardbi.local_validation.dashboard.status import DashboardStatusService
    from cardbi.local_validation.dashboard.observed_catalog import ObservedReportCatalog
    from cardbi.local_validation.dashboard.local_runs.service import LocalRunService


def create_local_app(
    services: LocalServices,
    settings: LocalWebSettings,
    *,
    dashboard_options_batch: bool = False,
    dashboard_reads: "DashboardQueryService | None" = None,
    dashboard_status: "DashboardStatusService | None" = None,
    dashboard_collections: "CollectionService | None" = None,
    dashboard_archives: "DashboardArchiveService | None" = None,
    dashboard_builds: "DashboardBuildService | None" = None,
    dashboard_observed_reports: "ObservedReportCatalog | None" = None,
    dashboard_local_runs: "LocalRunService | None" = None,
) -> FastAPI:
    if type(dashboard_options_batch) is not bool:
        raise TypeError("INVALID_CAPABILITY")
    if type(settings) is not LocalWebSettings:
        raise TypeError("LOCAL_SETTINGS_INVALID")
    settings.__post_init__()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(HTTPException)
    async def closed_route_error(request: Request, error: HTTPException) -> Response:
        status = error.status_code if error.status_code in {404, 405} else 422
        return safe_error(HttpFailure("INVALID_ID", status), request.state.correlation_id)

    @app.middleware("http")
    async def protect(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        correlation = uuid4().hex
        request.state.correlation_id = correlation
        try:
            headers(request)
            response = await call_next(request)
        except Exception as error:
            response = safe_error(error, correlation)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Correlation-ID"] = correlation
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers.setdefault(
            "Content-Security-Policy", "default-src 'none'; frame-ancestors 'self'"
        )
        return response

    app.include_router(router(services, settings))
    app.include_router(
        local_pages_router(
            services,
            settings,
            analysis_build=dashboard_reads is not None and dashboard_builds is not None,
            options_batch=dashboard_reads is not None and dashboard_options_batch,
            archives=dashboard_reads is not None and dashboard_archives is not None,
            local_runs=dashboard_local_runs is not None,
        )
    )
    if dashboard_reads is not None:
        from cardbi.local_validation.dashboard.api import router as dashboard_router

        app.include_router(
            dashboard_router(
                services.sessions,
                dashboard_reads,
                options_batch=dashboard_options_batch,
                status=dashboard_status,
                collections=dashboard_collections,
                archives=dashboard_archives,
                builds=dashboard_builds,
                observed_reports=dashboard_observed_reports,
            )
        )
    if dashboard_local_runs is not None:
        from cardbi.local_validation.dashboard.local_runs.api import router as local_runs_router
        app.include_router(local_runs_router(services.sessions, dashboard_local_runs))
    return app
