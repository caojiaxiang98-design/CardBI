"""Local HTML presentation only; mount beside the frozen API in the local app."""

from datetime import datetime, timedelta
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, RedirectResponse, Response

from cardbi.local_validation.api import HttpFailure, _cookie, headers, public
from cardbi.local_validation.api_models import (
    RequestDecodeError,
    decode_pagination,
    decode_path_id,
)
from cardbi.local_validation.ports import LocalServices
from cardbi.local_validation.security import LocalSecurityError, SecurityCode
from cardbi.local_validation.settings import LocalWebSettings
from cardbi.local_validation.dashboard.contracts import ChartModel
from cardbi.local_validation.dashboard.serialization import to_json
from cardbi.contracts.report_input import CapabilityState, SafeCode
from cardbi.local_validation.dashboard.labels import (
    CHART_LABELS,
    MODULE_LABELS,
    METRIC_LABELS,
    FIELD_LABELS,
)
from cardbi.metrics.definitions import METRIC_DEFINITIONS_V1
from cardbi.web.presentation import reason_label

PREFIX = "/local-validation"
_WEB = Path(__file__).parents[1] / "web"
_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "frame-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self'; "
    "object-src 'none'; frame-ancestors 'none'"
)
_ASSETS = {
    "dashboard.css": "text/css",
    "dashboard-charts.js": "text/javascript",
    "dashboard-controller.js": "text/javascript",
    "dashboard-renderer.js": "text/javascript",
    "dashboard.js": "text/javascript",
    "dashboard-actions.js": "text/javascript",
    "dashboard-shell.js": "text/javascript",
    "observed-reports.js": "text/javascript",
    "dashboard-local-runs.js": "text/javascript",
    "vendor/tabler.min.css": "text/css",
    "vendor/tom-select.min.css": "text/css",
    "vendor/tom-select.min.js": "text/javascript",
    "vendor/tabler.LICENSE": "text/plain",
    "vendor/tom-select.LICENSE": "text/plain",
    "vendor/ui-manifest.json": "application/json",
    "vendor/echarts.min.js": "text/javascript",
    "vendor/echarts.LICENSE": "text/plain",
    "vendor/manifest.json": "application/json",
    "app.css": "text/css",
    "local-validation.css": "text/css",
    "local-validation.js": "text/javascript",
}


def router(
    services: LocalServices,
    settings: LocalWebSettings,
    *,
    options_batch: bool = False,
    analysis_build: bool = False,
    archives: bool = False,
    local_runs: bool = False,
) -> APIRouter:
    """Integration: app.include_router(router(services, settings)); no API duplication."""
    if type(settings) is not LocalWebSettings:
        raise TypeError("LOCAL_SETTINGS_INVALID")
    settings.__post_init__()
    if any(type(value) is not bool for value in (options_batch, analysis_build, archives, local_runs)):
        raise TypeError("INVALID_CAPABILITY")
    result = APIRouter()
    environment = Environment(
        loader=FileSystemLoader(_WEB / "templates"),
        autoescape=True,
        undefined=StrictUndefined,
    )

    async def asset(request: Request) -> Response:
        headers(request)
        if request.query_params:
            raise RequestDecodeError()
        name = request.path_params["asset"]
        if name not in _ASSETS:
            raise HttpFailure("INVALID_ID", 404)
        return Response(
            (_WEB / "static" / name).read_bytes(),
            media_type=_ASSETS[name],
            headers={"Content-Security-Policy": _CSP},
        )

    async def page(request: Request) -> Response:
        pairs = headers(request)
        path = request.url.path[len(PREFIX) :]
        if path != "" and request.query_params:
            raise RequestDecodeError()
        actor = None
        try:
            actor = services.sessions.authenticate(_cookie(request), method="GET", headers=pairs)
        except LocalSecurityError as error:
            if error.code is not SecurityCode.AUTHENTICATION_REQUIRED:
                raise
            if path != "/login":
                return RedirectResponse(PREFIX + "/login", status_code=303)
        context: dict[str, object] = {"actor": actor, "view": "login"}
        name = "login"
        template = "local_validation"
        if path == "/dashboard":
            template = "dashboard"
            name = "index"
            titles = (
                "总体汇总",
                "历史数据对比分析",
                "卡组细分分析",
                "商户维度分析",
                "发卡行维度分析（用户行为/金额/时段）",
                "失败原因分析",
                "用户交易行为分析（时段/金额）",
                "数据结论",
            )
            slots = (
                (("chartDay", "日度交易趋势"),),
                (("chartHistAmt", "历史成功金额对比"), ("chartHistRate", "历史成功率对比")),
                (
                    ("chartGrpAmt", "卡类型成功金额"),
                    ("chartGrpPie", "卡类型占比"),
                    ("chartGrpRate", "卡类型成功率"),
                ),
                (("chartMerch", "商户交易排名"), ("chartCountry", "BIN6 排名（非国家）")),
                (
                    ("chartIssuer", "发卡行交易排名"),
                    ("chartIssuerAvg", "发卡行平均金额"),
                    ("chartIssuerHour", "发卡行交易时段"),
                ),
                (("chartFailPie", "原始失败响应码占比"), ("chartFailBar", "失败响应码 TopN")),
                (("chartHour", "24小时交易分布"), ("chartAmtBucket", "分币种成功金额区间")),
                (),
            )
            charts = tuple(
                ChartModel(
                    identity, "bar", CapabilityState.UNAVAILABLE, ("MISSING_EVIDENCE",), (), ()
                )
                for chapter in slots
                for identity, _ in chapter
            )
            context.update(
                view="dashboard",
                dashboard_local_runs=local_runs,
                dashboard_read_capabilities={"options_batch": options_batch},
                dashboard_actions_capabilities={
                    "analysis_build": analysis_build,
                    "archives": archives,
                },
                chapters=tuple(zip(titles, slots, strict=True)),
                charts=[json.loads(to_json(chart)) for chart in charts],
                dashboard_labels={
                    "charts": CHART_LABELS,
                    "modules": MODULE_LABELS,
                    "metrics": METRIC_LABELS,
                    "fields": FIELD_LABELS,
                    "reasons": {code.value: reason_label(code.value) for code in SafeCode},
                    "units": {
                        f"{metric.metric_id}@{metric.version}": metric.unit
                        for metric in METRIC_DEFINITIONS_V1
                    },
                    "chapters": [
                        {"title": title, "charts": [identity for identity, _ in chapter_slots]}
                        for title, chapter_slots in zip(titles, slots, strict=True)
                    ],
                    "filters": {
                        "payment_channel_ids": "支付通道",
                        "owning_channel_ids": "所属渠道",
                        "merchant_keys": "商户（机构 + MID）",
                        "currencies": "币种",
                        "card_types": "卡类型",
                        "payment_type_ids": "原始支付类型",
                        "three_ds_tags": "3DS 标签",
                    },
                },
            )
        elif path == "":
            assert actor is not None
            paging = decode_pagination(tuple(request.query_params.multi_items()))
            jobs = await run_in_threadpool(services.console.list_jobs, actor, paging)
            context.update(view="index", jobs=jobs)
            name = "index"
        elif path == "/new":
            yesterday = (datetime.now(ZoneInfo("Asia/Shanghai")) - timedelta(days=1)).date()
            context.update(view="new", yesterday=yesterday.isoformat())
            name = "new"
        elif path.startswith("/jobs/"):
            assert actor is not None
            identity = decode_path_id(request.path_params["id"])
            job = await run_in_threadpool(services.console.job, identity, actor)
            context.update(view="job", job=public(job))
            name = "job"
        elif path.startswith("/reports/"):
            assert actor is not None
            identity = decode_path_id(request.path_params["id"])
            # Authorized envelope supplies metadata only. The iframe/download use frozen bytes.
            envelope = await run_in_threadpool(services.console.report, identity, actor)
            context.update(view="report", envelope=envelope, report_scope=public(envelope.request))
            name = "report"
        return HTMLResponse(
            environment.get_template(f"{template}/{name}.html").render(**context),
            headers={"Content-Security-Policy": _CSP},
        )

    async def entry(request: Request) -> Response:
        headers(request)
        if request.query_params:
            raise RequestDecodeError()
        return RedirectResponse(PREFIX + "/dashboard", status_code=303)

    result.add_api_route("/", entry, methods=["GET"], response_model=None)
    result.add_api_route(
        PREFIX + "/assets/{asset:path}", asset, methods=["GET"], response_model=None
    )
    for path in ("", "/dashboard", "/login", "/new", "/jobs/{id}", "/reports/{id}"):
        result.add_api_route(PREFIX + path, page, methods=["GET"], response_model=None)
    return result
