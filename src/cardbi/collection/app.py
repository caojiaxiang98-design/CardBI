"""FastAPI entry point for collection jobs with an in-process executor."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
import os
from pathlib import Path
from threading import Event
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import make_url

from cardbi.collection.planning import load_configuration, plan
from cardbi.collection.repository import Queue, jobs, units
from cardbi.collection.report import ReportService, snapshots
from cardbi.collection.runtime import Collector

CHINA = ZoneInfo("Asia/Shanghai")


class NewJob(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_date: date
    end_date: date | None = None
    profiles: list[str] = Field(default_factory=list, max_length=16)
    institution_id: str | None = Field(default=None, min_length=1, max_length=64)
    payment_channel_id: str | None = Field(default=None, min_length=1, max_length=64)


class Retry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    unit_ids: list[str] = Field(min_length=1, max_length=1000)
    confirmed_source_idle: bool = False


class NewReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_date: date
    end_date: date
    currency: str | None = Field(default=None, pattern="^[A-Z]{3}$")
    payment_channel_id: str | None = Field(default=None, pattern="^[0-9]{1,20}$")
    comparison_start_date: date | None = None
    comparison_end_date: date | None = None
    narrative_variables: dict[str, str] = Field(default_factory=dict, max_length=16)
    narrative_overrides: dict[str, str] = Field(default_factory=dict, max_length=40)


def build_app(queue: Queue, config: Path, collector: Collector | None,
              reports: ReportService | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if not {jobs.name, units.name} <= set(inspect(queue.engine).get_table_names()):
            raise RuntimeError("Install the CardBI collection queue migration before startup")
        if reports is not None and not inspect(reports.engine).has_table(snapshots.name):
            raise RuntimeError("Install the CardBI report snapshot migration before startup")
        stop = Event()
        service = asyncio.create_task(asyncio.to_thread(collector.serve, stop)) if collector else None
        try:
            yield
        finally:
            stop.set()
            if service is not None:
                await service

    app = FastAPI(title="CardBI collection", lifespan=lifespan)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/collection/sources")
    def sources() -> dict[str, Any]:
        definition, digest = load_configuration(config)
        return {"configuration": digest, "sources": definition["backend_collection"],
                "default_end_date": datetime.now(CHINA).date() - timedelta(days=1)}

    @app.post("/api/collection/jobs", status_code=202)
    def create(payload: NewJob) -> dict[str, str | int]:
        today = datetime.now(CHINA).date()
        end = payload.end_date or today - timedelta(days=1)
        if end > today:
            raise HTTPException(422, "End date cannot be in the future")
        definition, digest = load_configuration(config)
        try:
            items = plan(definition, payload.start_date, end, payload.profiles,
                         payload.institution_id, payload.payment_channel_id, today)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        key = queue.create(payload.start_date, end, digest, items)
        return {"job_id": key, "planned_units": len(items)}

    @app.get("/api/collection/jobs")
    def list_jobs(limit: Annotated[int, Query(ge=1, le=100)] = 30) -> list[dict[str, Any]]:
        return queue.list_recent(limit)

    @app.get("/api/collection/jobs/{job_id}")
    def detail(job_id: str) -> dict[str, Any]:
        job = queue.get(job_id)
        if job is None:
            raise HTTPException(404, "Job not found")
        return job

    @app.post("/api/collection/jobs/{job_id}/retry", status_code=202)
    def retry(job_id: str, request: Retry) -> dict[str, str]:
        try:
            return {"job_id": queue.retry(job_id, list(dict.fromkeys(request.unit_ids)),
                                          request.confirmed_source_idle)}
        except LookupError as error:
            raise HTTPException(404, "Job not found") from error
        except ValueError as error:
            raise HTTPException(409, str(error)) from error

    @app.post("/api/reports", status_code=201)
    def build_report(payload: NewReport) -> dict[str, Any]:
        if reports is None:
            raise HTTPException(503, "Report service unavailable")
        try:
            return reports.create(payload.start_date, payload.end_date, payload.currency,
                                  payload.payment_channel_id,
                                  comparison_start_date=payload.comparison_start_date,
                                  comparison_end_date=payload.comparison_end_date,
                                  narrative_variables=payload.narrative_variables,
                                  narrative_overrides=payload.narrative_overrides)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.get("/api/reports/{report_id}")
    def get_report(report_id: str) -> dict[str, Any]:
        if reports is None:
            raise HTTPException(503, "Report service unavailable")
        result = reports.get(report_id)
        if result is None:
            raise HTTPException(404, "Report not found")
        return result

    return app


def create_app() -> FastAPI:
    root = Path(os.environ.get("CARDBI_PROJECT_ROOT", ".")).resolve()
    config = root / "docs/operations/report-source-collection-config.json"
    queue_url = make_url(os.environ["CARDBI_COLLECTION_DATABASE_URL"])
    ingestion = os.environ["CARDBI_SCOPED_INGESTION_DSN"]
    ingestion_url = make_url(ingestion)
    report_url = make_url(os.environ.get("CARDBI_REPORT_DATABASE_URL", ingestion))
    if (queue_url.drivername != "mysql+pymysql" or ingestion_url.drivername != "mysql+pymysql"
            or report_url.drivername != "mysql+pymysql" or not queue_url.database
            or queue_url.database != ingestion_url.database or queue_url.database != report_url.database):
        raise RuntimeError("Configure MySQL URLs for the collection queue and scoped ingestion")
    account = os.environ.get("CARDBI_SMARTBI_ACCOUNT_KEY", "cardbi-v220")
    engine = create_engine(queue_url, pool_pre_ping=True, hide_parameters=True,
                           connect_args={"connect_timeout": 5, "read_timeout": 10, "write_timeout": 10})
    queue = Queue(engine)
    report_engine = create_engine(report_url, pool_pre_ping=True, hide_parameters=True,
                                  isolation_level="REPEATABLE READ",
                                  connect_args={"connect_timeout": 5, "read_timeout": 30, "write_timeout": 15})
    return build_app(queue, config, Collector(queue, root, config, ingestion, account),
                     ReportService(report_engine, config))
