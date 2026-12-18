"""FastAPI application bound exclusively to immutable published snapshots."""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from datetime import datetime, timezone
import hashlib
import re
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from cardbi.contracts.access import ApplicationRole, Principal, authorize_model
from cardbi.contracts.report_input import SafeCode, SnapshotContractError, _wire
from cardbi.contracts.report_models import DetailQuery
from cardbi.contracts.report_ports import PublicationRepository, PublishedDetailReader
from cardbi.contracts.report_snapshot import PublishedReport
from cardbi.exporting.queue import ExportFormat, ExportState, FileExportQueue
from cardbi.web.presentation import (
    capability_label,
    first_metric,
    metric_text,
    money_metrics,
    page_context,
    reason_label,
)
from cardbi.web.security import IdentityResolver

_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}\Z")
_ROOT = Path(__file__).resolve().parent


def _safe_id(value: str) -> str:
    if _ID.fullmatch(value) is None:
        raise HTTPException(status_code=404, detail={"code": SafeCode.NOT_PUBLISHED.value})
    return value


def _resolve(
    repository: PublicationRepository, report_id: str, snapshot_id: str | None = None
) -> PublishedReport:
    try:
        return repository.resolve(_safe_id(report_id), snapshot_id)
    except SnapshotContractError as error:
        status = 404 if error.code == SafeCode.NOT_PUBLISHED.value else 409
        raise HTTPException(status_code=status, detail={"code": error.code}) from None
    except Exception:
        raise HTTPException(
            status_code=503, detail={"code": SafeCode.SOURCE_UNAVAILABLE.value}
        ) from None


def _principal(
    request: Request, resolver: IdentityResolver | None, allowed: tuple[ApplicationRole, ...]
) -> Principal:
    principal = None if resolver is None else resolver(request)
    if principal is None or principal.role not in allowed:
        raise HTTPException(status_code=403, detail={"code": SafeCode.UNAUTHORIZED.value})
    return principal


def _authorized(
    repository: PublicationRepository,
    principal: Principal,
    report_id: str,
    snapshot_id: str | None = None,
) -> PublishedReport:
    published = _resolve(repository, report_id, snapshot_id)
    if published.snapshot is not None:
        try:
            authorize_model(principal, published.snapshot.model)
        except SnapshotContractError:
            raise HTTPException(
                status_code=403, detail={"code": SafeCode.UNAUTHORIZED.value}
            ) from None
    return published


def create_app(
    publications: PublicationRepository,
    details: PublishedDetailReader,
    *,
    default_report_id: str,
    identity_resolver: IdentityResolver | None = None,
    export_queue: FileExportQueue | None = None,
) -> FastAPI:
    """Create an app with explicit repositories; no import-time database connection."""
    report_id = _safe_id(default_report_id)
    app = FastAPI(
        title="CardBI",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self' 'unsafe-inline'; script-src 'self'; "
            "connect-src 'self'; font-src 'self'; base-uri 'none'; frame-ancestors 'none'; "
            "form-action 'self'"
        )
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
        )
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    app.mount("/static", StaticFiles(directory=_ROOT / "static"), name="static")
    templates = Jinja2Templates(directory=_ROOT / "templates")
    templates.env.filters["metric"] = metric_text
    templates.env.globals.update(
        capability_label=capability_label,
        reason_label=reason_label,
        first_metric=first_metric,
        money_metrics=money_metrics,
    )

    @app.get("/health/live", include_in_schema=False)
    def live() -> dict[str, str]:
        return {"status": "live"}

    @app.get("/health/ready", include_in_schema=False)
    def ready() -> Response:
        try:
            published = publications.resolve(report_id)
        except Exception:
            return Response(status_code=503)
        return JSONResponse({"status": "ready", "publication": published.state.value})

    def render(
        request: Request,
        template: str,
        *,
        active: str,
        principal: Principal,
        requested_report_id: str = report_id,
        extra: dict[str, Any] | None = None,
    ) -> Response:
        published = _authorized(publications, principal, requested_report_id)
        context: dict[str, Any] = {
            "request": request,
            "active": active,
            "report_id": requested_report_id,
            "page": page_context(published),
            "principal": principal,
        }
        if extra:
            context.update(extra)
        return templates.TemplateResponse(request, template, context)

    @app.get("/", response_class=HTMLResponse)
    def overview(
        request: Request, report: str = Query(default=report_id, max_length=64)
    ) -> Response:
        principal = _principal(request, identity_resolver, tuple(ApplicationRole))
        return render(
            request,
            "overview.html",
            active="overview",
            principal=principal,
            requested_report_id=report,
        )

    @app.get("/report", response_class=HTMLResponse)
    def dynamic_report(
        request: Request, report: str = Query(default=report_id, max_length=64)
    ) -> Response:
        principal = _principal(request, identity_resolver, tuple(ApplicationRole))
        return render(
            request, "report.html", active="report", principal=principal, requested_report_id=report
        )

    @app.get("/observations", response_class=HTMLResponse)
    def observations(
        request: Request, report: str = Query(default=report_id, max_length=64)
    ) -> Response:
        principal = _principal(
            request,
            identity_resolver,
            (ApplicationRole.ANALYST, ApplicationRole.ADMINISTRATOR),
        )
        scope = principal.detail_scope()
        return render(
            request,
            "observations.html",
            active="observations",
            principal=principal,
            requested_report_id=report,
            extra={"scope": scope},
        )

    @app.get("/reports", response_class=HTMLResponse)
    def report_center(
        request: Request, report: str = Query(default=report_id, max_length=64)
    ) -> Response:
        principal = _principal(request, identity_resolver, (ApplicationRole.ADMINISTRATOR,))
        return render(
            request, "center.html", active="center", principal=principal, requested_report_id=report
        )

    @app.get("/api/v1/reports/{requested_report_id}")
    def report_api(
        request: Request, requested_report_id: str, snapshot_id: str | None = None
    ) -> dict[str, object]:
        principal = _principal(request, identity_resolver, tuple(ApplicationRole))
        published = _authorized(publications, principal, requested_report_id, snapshot_id)
        if published.snapshot is None:
            raise HTTPException(status_code=404, detail={"code": SafeCode.NOT_PUBLISHED.value})
        snapshot = published.snapshot
        return {
            "snapshot_id": snapshot.identity.snapshot_id,
            "manifest_sha256": snapshot.identity.manifest_sha256,
            "content_sha256": snapshot.content_sha256,
            "model": _wire(snapshot.model),
        }

    @app.get("/api/v1/reports/{requested_report_id}/transactions")
    def transaction_api(
        request: Request,
        requested_report_id: str,
        page_size: int = Query(default=100, ge=1, le=500),
        after: str | None = Query(default=None, min_length=64, max_length=64),
    ) -> object:
        principal = _principal(
            request,
            identity_resolver,
            (ApplicationRole.ANALYST, ApplicationRole.ADMINISTRATOR),
        )
        published = _authorized(publications, principal, requested_report_id)
        if published.snapshot is None:
            raise HTTPException(status_code=404, detail={"code": SafeCode.NOT_PUBLISHED.value})
        scope = principal.detail_scope()
        model = published.snapshot.model
        filters = replace(
            model.request.filters,
            institution_ids=tuple(
                value
                for value in model.request.filters.institution_ids
                if value in scope.institution_ids
            ),
        )
        query = DetailQuery(filters, after, page_size)
        try:
            page = details.details(published.snapshot.identity.snapshot_id, scope, query)
        except SnapshotContractError as error:
            status = 403 if error.code == SafeCode.UNAUTHORIZED.value else 422
            raise HTTPException(status_code=status, detail={"code": error.code}) from None
        return _wire(page)

    @app.get("/api/v1/reports/{requested_report_id}/card-groups")
    def card_group_api(
        request: Request,
        requested_report_id: str,
        page_size: int = Query(default=100, ge=1, le=500),
        after: str | None = Query(default=None, min_length=64, max_length=64),
    ) -> object:
        principal = _principal(
            request,
            identity_resolver,
            (ApplicationRole.ANALYST, ApplicationRole.ADMINISTRATOR),
        )
        published = _authorized(publications, principal, requested_report_id)
        if published.snapshot is None:
            raise HTTPException(status_code=404, detail={"code": SafeCode.NOT_PUBLISHED.value})
        scope = principal.detail_scope()
        model = published.snapshot.model
        filters = replace(
            model.request.filters,
            institution_ids=tuple(
                value
                for value in model.request.filters.institution_ids
                if value in scope.institution_ids
            ),
        )
        try:
            page = details.card_groups(
                published.snapshot.identity.snapshot_id,
                scope,
                DetailQuery(filters, after, page_size),
            )
        except SnapshotContractError as error:
            status = 403 if error.code == SafeCode.UNAUTHORIZED.value else 422
            raise HTTPException(status_code=status, detail={"code": error.code}) from None
        return _wire(page)

    @app.post("/api/v1/reports/{requested_report_id}/exports")
    def request_export(
        request: Request,
        requested_report_id: str,
        output_format: ExportFormat = Query(..., alias="format"),
    ) -> dict[str, object]:
        principal = _principal(request, identity_resolver, tuple(ApplicationRole))
        queue = export_queue
        if request.headers.get("x-cardbi-export-intent") != "1" or queue is None:
            raise HTTPException(status_code=403, detail={"code": SafeCode.UNAUTHORIZED.value})
        published = _authorized(publications, principal, requested_report_id)
        if published.snapshot is None:
            raise HTTPException(status_code=404, detail={"code": SafeCode.NOT_PUBLISHED.value})
        try:
            job = queue.enqueue(
                principal,
                requested_report_id,
                published.snapshot.identity.snapshot_id,
                output_format,
                artifact_institution_ids=(published.snapshot.model.request.filters.institution_ids),
            )
        except SnapshotContractError as error:
            raise HTTPException(status_code=429, detail={"code": error.code}) from None
        return {
            "job_id": job.job_id,
            "snapshot_id": job.snapshot_id,
            "state": job.state.value,
            "expires_at_utc": job.expires_at_utc,
        }

    @app.get("/api/v1/exports/{job_id}")
    def export_status(request: Request, job_id: str) -> dict[str, object]:
        principal = _principal(request, identity_resolver, tuple(ApplicationRole))
        queue = export_queue
        if queue is None:
            raise HTTPException(status_code=404, detail={"code": SafeCode.NOT_PUBLISHED.value})
        job = queue.get(job_id)
        if job is None or not _can_read_export(principal, job.actor_ref, job.institution_ids):
            raise HTTPException(status_code=404, detail={"code": SafeCode.NOT_PUBLISHED.value})
        return {
            "job_id": job.job_id,
            "snapshot_id": job.snapshot_id,
            "format": job.format.value,
            "state": job.state.value,
            "expires_at_utc": job.expires_at_utc,
            "safe_error_code": job.safe_error_code,
        }

    @app.get("/api/v1/exports/{job_id}/download")
    def download_export(request: Request, job_id: str) -> Response:
        principal = _principal(request, identity_resolver, tuple(ApplicationRole))
        queue = export_queue
        if queue is None:
            raise HTTPException(status_code=404, detail={"code": SafeCode.NOT_PUBLISHED.value})
        job = queue.get(job_id)
        if (
            job is None
            or job.state is not ExportState.COMPLETE
            or not _can_read_export(principal, job.actor_ref, job.institution_ids)
        ):
            raise HTTPException(status_code=404, detail={"code": SafeCode.NOT_PUBLISHED.value})
        expires = datetime.fromisoformat(job.expires_at_utc.replace("Z", "+00:00"))
        target = queue.output_path(job)
        if expires <= datetime.now(timezone.utc) or not target.is_file():
            raise HTTPException(status_code=404, detail={"code": SafeCode.NOT_PUBLISHED.value})
        content = target.read_bytes()
        if (
            len(content) != job.output_size
            or hashlib.sha256(content).hexdigest() != job.output_sha256
        ):
            raise HTTPException(status_code=409, detail={"code": SafeCode.DIGEST_MISMATCH.value})
        queue.audit(job.job_id, principal.actor_ref, "downloaded")
        filename = f"cardbi-{job.snapshot_id[:12]}.{job.format.value}"
        return Response(
            content,
            media_type={
                ExportFormat.HTML: "text/html; charset=utf-8",
                ExportFormat.CSV: "text/csv; charset=utf-8",
                ExportFormat.PDF: "application/pdf",
            }[job.format],
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    return app


def _can_read_export(
    principal: Principal, actor_ref: str, institution_ids: tuple[str, ...]
) -> bool:
    same_actor_or_admin = (
        actor_ref == principal.actor_ref or principal.role is ApplicationRole.ADMINISTRATOR
    )
    return same_actor_or_admin and set(institution_ids) <= set(principal.institution_ids)


__all__ = ["create_app"]
