"""Parent-only rendered proof against an explicitly synthetic app on fixed loopback.

No fixture starts a server or Worker. Parent supplies CARDBI_TASK9_SYNTHETIC=1,
CARDBI_TASK9_BOOTSTRAP and CARDBI_TASK9_EVIDENCE (outside source tree).
Browser plugin not available; use existing Python Playwright if installed.
"""

from collections import Counter
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

import pytest


def _proven_pending(origin, url, method, status, body):
    """Only the existing durable-control HTTP contract can explain a resource 503."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if f"{parsed.scheme}://{parsed.netloc}" != origin or parsed.fragment or status != 503:
        return False
    path = parsed.path.removeprefix("/api/v1/local-validation")
    if not parsed.path.startswith("/api/v1/local-validation/"):
        return False
    endpoint = (
        method == "GET"
        and path == "/dimensions"
        or method == "POST"
        and not parsed.query
        and (
            path == "/plans"
            or re.fullmatch(r"/attempts/[A-Za-z0-9][A-Za-z0-9_-]{0,127}/retry-plans", path)
        )
    )
    if not endpoint or not isinstance(body, dict):
        return False
    detail = body.get("detail")
    if not isinstance(detail, dict) or detail.get("code") != "CONTROL_PENDING":
        return False
    identity = detail.get("request_id")
    return (
        isinstance(identity, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", identity) is not None
    )


def unexpected_browser_errors(origin, console_errors, responses):
    """Correlate exact resource errors one-for-one with observed response bodies.

    Response tuples are (url, request_method, status, decoded_body_or_none).
    All unexpected HTTP failures remain failures even if another response at the
    same URL was pending. Page exceptions are asserted separately, unfiltered.
    """
    expected = Counter()
    failures = []
    for url, method, status, body in responses:
        if _proven_pending(origin, url, method, status, body):
            expected[url] += 1
        elif status >= 400:
            failures.append(f"HTTP {status} {method} {url}")
    resource_error = (
        "Failed to load resource: the server responded with a status of 503 (Service Unavailable)"
    )
    for url, text in console_errors:
        if text == resource_error and expected[url] > 0:
            expected[url] -= 1
        else:
            failures.append(f"console {url}: {text}")
    return failures


@pytest.mark.parametrize(
    "path,method",
    [
        ("/plans", "POST"),
        ("/dimensions?plan_id=plan1&limit=25&offset=0", "GET"),
        ("/attempts/attempt1/retry-plans", "POST"),
    ],
)
def test_console_classifier_accepts_only_proven_pending_response(path, method):
    origin = "http://127.0.0.1:8091"
    url = origin + "/api/v1/local-validation" + path
    message = (
        "Failed to load resource: the server responded with a status of 503 (Service Unavailable)"
    )
    body = {"detail": {"code": "CONTROL_PENDING", "request_id": "request_1-2"}}
    assert unexpected_browser_errors(origin, [(url, message)], [(url, method, 503, body)]) == []


@pytest.mark.parametrize(
    "mutation",
    [
        "no_response",
        "wrong_url",
        "foreign_origin",
        "wrong_path",
        "wrong_method",
        "wrong_status",
        "wrong_code",
        "missing_id",
        "empty_id",
        "numeric_id",
        "long_id",
        "path_id",
        "unicode_id",
        "control_char_id",
        "malformed_body",
        "malformed_detail",
        "javascript_error",
        "other_status_message",
        "extra_message",
        "mixed_same_url_failure",
        "other_http_failure",
    ],
)
def test_console_classifier_keeps_unrelated_resource_and_javascript_errors(mutation):
    origin = "http://127.0.0.1:8091"
    url = origin + "/api/v1/local-validation/plans"
    console_url, method, status = url, "POST", 503
    message = (
        "Failed to load resource: the server responded with a status of 503 (Service Unavailable)"
    )
    body = {"detail": {"code": "CONTROL_PENDING", "request_id": "request1"}}
    if mutation == "wrong_url":
        console_url += "/different"
    elif mutation == "foreign_origin":
        url = console_url = "http://evil.example/api/v1/local-validation/plans"
    elif mutation == "wrong_path":
        url = console_url = origin + "/api/v1/local-validation/jobs"
    elif mutation == "wrong_method":
        method = "GET"
    elif mutation == "wrong_status":
        status = 500
    elif mutation == "wrong_code":
        body["detail"]["code"] = "SOURCE_INCOMPLETE"
    elif mutation == "missing_id":
        del body["detail"]["request_id"]
    elif mutation in (
        "empty_id",
        "numeric_id",
        "long_id",
        "path_id",
        "unicode_id",
        "control_char_id",
    ):
        body["detail"]["request_id"] = {
            "empty_id": "",
            "numeric_id": 123,
            "long_id": "x" * 129,
            "path_id": "../secret",
            "unicode_id": "请求1",
            "control_char_id": "req\n1",
        }[mutation]
    elif mutation == "malformed_body":
        body = None
    elif mutation == "malformed_detail":
        body = {"detail": []}
    elif mutation == "javascript_error":
        message = "TypeError: Cannot read properties of undefined"
    elif mutation == "other_status_message":
        message = "Failed to load resource: the server responded with a status of 500 (Internal Server Error)"
    console = [(console_url, message)]
    responses = [(url, method, status, body)]
    if mutation == "no_response":
        responses = []
    elif mutation == "extra_message":
        console.append((console_url, message))
    elif mutation == "mixed_same_url_failure":
        responses.append((url, method, 503, {"detail": {"code": "SOURCE_FAILED"}}))
    elif mutation == "other_http_failure":
        responses.append((origin + "/unrelated", "GET", 503, body))
    assert unexpected_browser_errors(origin, console, responses), mutation


def synthetic_app():
    """Return (app, one-use bootstrap, probes); parent alone starts its server.

    All data is generated by existing synthetic fixed-input builders. This facade
    fixture has no SQL, runner, Worker, CLI, credential or source dependencies.
    Requires the parent-owned create_local_app mounting change for browser use.
    """
    from dataclasses import replace
    from cardbi.local_validation.app import create_local_app
    from cardbi.local_validation.ports import LocalServices
    from cardbi.local_validation.security import LocalSessionAuthenticator
    from cardbi.local_validation.contracts import (
        LocalDimension,
        LocalDimensionOption,
        LocalJobState,
        LocalMerchantKey,
        LocalStage,
    )
    from cardbi.local_validation.control_contracts import (
        ControlKind,
        ControlState,
        LocalDimensionsResult,
        LocalJobSummary,
        LocalPage,
    )
    from tests.contract.test_local_api import settings
    from tests.helpers.local_validation import NOW, principal
    from tests.unit.local_validation.test_console_service import WebPorts, service
    from tests.unit.local_validation.test_report_builder import builder, fixture
    from cardbi.local_validation.rendering import render_local_html

    bundle, receipts = fixture()

    class BrowserPorts(WebPorts):
        def __init__(self):
            super().__init__()
            self.complete_after = 43  # first bounded facade wait returns durable pending
            self.preview_keys = {}
            self.job_keys = {}
            self.confirm_count = 0
            self.report_value = builder(bundle).build(receipts, self.plan.request)
            self.html_cache = {self.report_value.snapshot_id: render_local_html(self.report_value)}
            self.plan = replace(
                self.plan,
                units=tuple(
                    replace(unit, input_receipt=receipt)
                    for unit, receipt in zip(self.plan.units, receipts, strict=True)
                ),
            )

        def submit_preview(self, request, actor, key, correlation):
            self.authorized(actor)
            if key in self.preview_keys:
                self.plan = self.preview_keys[key]
                return self.status
            assert request.institution_ids == self.plan.request.institution_ids
            self.plan = replace(
                self.plan, plan_id="plan" + str(len(self.preview_keys) + 1), request=request
            )
            self.preview_keys[key] = self.plan
            self.polls = 0
            self.complete_after = 43 if len(self.preview_keys) == 1 else 1
            self.status = replace(
                self.status,
                request_id="request" + str(len(self.preview_keys)),
                kind=ControlKind.PREVIEW,
                state=ControlState.QUEUED,
                plan_id=None,
                target_id=None,
                completion_recorded=False,
            )
            return self.status

        def confirm_plan(self, identity, digest, actor, key):
            self.get_plan(identity, actor)
            assert digest == "d" * 64
            if key not in self.job_keys:
                self.confirm_count += 1
                self.report_value = builder(bundle).build(receipts, self.plan.request)
                self.html_cache[self.report_value.snapshot_id] = render_local_html(
                    self.report_value
                )
                self.job_value = replace(
                    self.job_value,
                    job_id="job" + str(self.confirm_count),
                    plan_id=identity,
                    request=self.plan.request,
                    units=self.plan.units,
                    state=LocalJobState.RUNNING
                    if self.confirm_count == 1
                    else LocalJobState.SUCCEEDED,
                    stage=LocalStage.BUILDING if self.confirm_count == 1 else LocalStage.PUBLISHING,
                    snapshot_id=None if self.confirm_count == 1 else self.report_value.snapshot_id,
                    cancel_requested=False,
                )
                self.job_keys[key] = self.job_value
            return self.job_keys[key]

        def inspect_job(self, identity, actor):
            self.authorized(actor)
            assert identity == self.job_value.job_id
            return self.job_value

        def request_cancel(self, identity, actor):
            self.inspect_job(identity, actor)
            self.job_value = replace(
                self.job_value, cancel_requested=True, state=LocalJobState.CANCELLED
            )
            return self.job_value

        def get_options(self, identity, actor, page):
            self.authorized(actor)
            observed = (
                LocalDimensionOption(LocalDimension.PAYMENT_CHANNEL, "pc1"),
                LocalDimensionOption(LocalDimension.OWNING_CHANNEL, "oc1"),
                LocalDimensionOption(LocalDimension.CURRENCY, "USD"),
                LocalDimensionOption(LocalDimension.CARD_TYPE, "Visa"),
                LocalDimensionOption(LocalDimension.PAYMENT_TYPE, "pay1"),
                LocalDimensionOption(LocalDimension.THREE_DS, "non 3DS"),
                LocalDimensionOption(
                    LocalDimension.MERCHANT,
                    "0003/branch",
                    LocalMerchantKey("100570000001", "0003/branch"),
                ),
                LocalDimensionOption(
                    LocalDimension.MERCHANT,
                    "0003/branch",
                    LocalMerchantKey("101590000109", "0003/branch"),
                ),
            )
            # Explicitly synthetic candidates put the real selected pc1 beyond25.
            # These extra option IDs are never passed into the report fixture.
            options = (
                *(
                    LocalDimensionOption(
                        LocalDimension.PAYMENT_CHANNEL, f"synthetic-option-{index:02d}"
                    )
                    for index in range(24)
                ),
                LocalDimensionOption(LocalDimension.OWNING_CHANNEL, "oc1"),
                *(
                    option
                    for option in observed
                    if option.dimension is not LocalDimension.OWNING_CHANNEL
                ),
            )
            return LocalDimensionsResult(
                identity,
                self.plan.plan_id,
                self.plan.plan_id,
                tuple(receipt.input_version_id for receipt in receipts),
                LocalPage(
                    options[page.offset : page.offset + page.limit],
                    page.limit,
                    page.offset,
                    page.offset + page.limit < len(options),
                ),
                self.plan.request.launch_keys,
                True,
                NOW,
                self.plan.expires_at_utc,
            )

        def list_jobs(self, actor, page):
            self.authorized(actor)
            job = self.job_value
            items = (
                ()
                if not self.confirm_count
                else (
                    LocalJobSummary(
                        job.job_id,
                        job.plan_id,
                        job.state,
                        job.stage,
                        job.created_at_utc,
                        job.request.window,
                        None,
                        job.request.institution_ids,
                        True,
                        job.cancel_requested,
                        job.safe_error,
                        job.snapshot_id,
                    ),
                )
            )
            return LocalPage(items, page.limit, page.offset, False)

        def resolve(self, identity, actor):
            self.authorized(actor)
            assert identity == self.report_value.snapshot_id
            return self.report_value

        def resolve_html(self, identity, actor):
            self.resolve(identity, actor)
            return self.html_cache[identity]

    ports = BrowserPorts()
    sessions = LocalSessionAuthenticator(
        actor_ref=principal().actor_ref,
        institution_ids=principal().institution_ids,
        allowed_institution_ids=principal().institution_ids,
        clock=lambda: NOW,
    )
    app = create_local_app(LocalServices(sessions, service(ports)[0]), settings())
    return app, sessions.take_bootstrap_for_terminal(), ports


def test_local_console_synthetic_browser():
    if os.environ.get("CARDBI_TASK9_SYNTHETIC") != "1":
        pytest.skip("Parent-owned synthetic server/browser gate; no runtime started")
    playwright = pytest.importorskip("playwright.sync_api")
    evidence = Path(os.environ["CARDBI_TASK9_EVIDENCE"]).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    origin = "http://127.0.0.1:8091"
    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        errors, foreign, job_posts, console_errors, responses, plan_posts = [], [], [], [], [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on(
            "console",
            lambda message: (
                console_errors.append((message.location.get("url", ""), message.text))
                if message.type == "error"
                else None
            ),
        )

        def response_evidence(response):
            if response.status < 400:
                return
            body = None
            if response.status == 503:
                try:
                    body = response.json()
                except ValueError, playwright.Error:
                    pass  # Missing/invalid body cannot qualify as expected pending.
            responses.append((response.url, response.request.method, response.status, body))

        page.on("response", response_evidence)
        page.on(
            "request",
            lambda request: (
                plan_posts.append(request.post_data_json)
                if request.method == "POST"
                and request.url == origin + "/api/v1/local-validation/plans"
                else None
            ),
        )
        page.on(
            "request",
            lambda request: (
                foreign.append(request.url) if not request.url.startswith(origin + "/") else None
            ),
        )
        page.on(
            "request",
            lambda request: (
                job_posts.append(request.url)
                if request.method == "POST"
                and request.url == origin + "/api/v1/local-validation/jobs"
                else None
            ),
        )
        page.goto(origin + "/local-validation/login")
        page.get_by_label("一次性本机登录码").fill(os.environ["CARDBI_TASK9_BOOTSTRAP"])
        page.get_by_role("button", name="登录本机控制台").click()
        page.get_by_role("heading", name="本机任务工作台").wait_for()
        assert page.get_by_role("button", name="正式采集", exact=True).is_disabled()
        page.get_by_role("link", name="新建任务", exact=True).first.click()
        page.get_by_label("开始日期", exact=True).fill("2026-10-17")
        page.get_by_label("结束日期", exact=True).fill("2026-10-18")
        page.get_by_role("checkbox", name="100570000001", exact=False).check()
        page.get_by_role("checkbox", name="101590000109", exact=False).check()
        page.get_by_role("button", name="零来源预览", exact=True).click()
        page.locator("#plan-summary").get_by_text("冻结计划", exact=False).wait_for()
        page.get_by_role("button", name="加载更多选项", exact=True).click()
        page.get_by_label("支付通道", exact=True).select_option("pc1")
        page.get_by_role("button", name="零来源预览", exact=True).click()
        page.wait_for_function("!document.querySelector('#consent').disabled")
        assert page.get_by_label("支付通道", exact=True).input_value() == "pc1"
        page.get_by_label("所属渠道", exact=True).select_option("oc1")
        page.get_by_role("button", name="零来源预览", exact=True).click()
        page.locator("#consent").wait_for(state="visible")
        page.wait_for_function("!document.querySelector('#consent').disabled")
        assert plan_posts[-1]["filters"]["payment_channel_ids"] == ["pc1"]
        assert plan_posts[-1]["filters"]["owning_channel_ids"] == ["oc1"]
        assert page.get_by_label("支付通道", exact=True).input_value() == "pc1"
        visible_spec = json.loads(page.locator("#plan-summary pre").inner_text())
        assert visible_spec["filters"]["payment_channel_ids"] == ["pc1"]
        page.locator("#consent").check()
        page.locator("#confirm-plan").evaluate("button => { button.click(); button.click(); }")
        page.get_by_role("heading", name="任务详情").wait_for()
        page.screenshot(path=str(evidence / "task9-desktop.png"), full_page=True)
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path=str(evidence / "task9-mobile.png"), full_page=True)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.get_by_role("button", name="请求取消任务", exact=True).click()
        page.locator("#job-status").get_by_text("已取消", exact=False).wait_for()
        assert len(job_posts) == 1
        page.get_by_role("link", name="新建任务", exact=True).first.click()
        page.get_by_label("开始日期", exact=True).fill("2026-10-17")
        page.get_by_label("结束日期", exact=True).fill("2026-10-18")
        page.get_by_role("checkbox", name="100570000001", exact=False).check()
        page.get_by_role("checkbox", name="101590000109", exact=False).check()
        page.get_by_role("button", name="零来源预览", exact=True).click()
        page.wait_for_function("!document.querySelector('#consent').disabled")
        page.locator("#consent").check()
        page.locator("#confirm-plan").click()
        page.get_by_role("heading", name="任务详情").wait_for()
        page.locator("#job-report").get_by_role("link", name="打开固定报告").wait_for()
        assert len(job_posts) == 2
        page.reload()
        page.get_by_role("heading", name="任务详情").wait_for()
        assert len(job_posts) == 2
        page.get_by_role("link", name="任务工作台", exact=True).click()
        page.get_by_role("link", name="打开固定报告", exact=True).click()
        frame = page.frame_locator("iframe[title='非正式验证固定八章快照']")
        frame.get_by_text("非正式验证 / 本机个人 CLI", exact=False).wait_for()
        assert frame.locator("section.chapter").count() == 8
        frame_url = page.locator("iframe").get_attribute("src")
        frozen = page.request.get(origin + frame_url).body()
        with page.expect_download() as download:
            page.get_by_role("link", name="下载同一快照 HTML").click()
        saved = download.value.path()
        assert Path(saved).read_bytes() == frozen
        page.screenshot(path=str(evidence / "task9-report-mobile.png"), full_page=True)
        errors.extend(unexpected_browser_errors(origin, console_errors, responses))
        assert not errors, errors
        assert not foreign, foreign
        browser.close()
