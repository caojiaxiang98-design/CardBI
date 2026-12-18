"""Synthetic Web ports: durable semantics without Worker, SQL or source capabilities."""

from dataclasses import replace
from datetime import timedelta
from importlib import import_module
from threading import Event, Thread
from time import monotonic

import pytest

from cardbi.contracts.report_input import SafeCode, SnapshotContractError
from cardbi.local_validation.api_models import Pagination
from cardbi.local_validation.contracts import (
    LocalErrorCode,
    LocalJob,
    LocalJobState,
    LocalPlan,
    LocalPolicy,
    LocalReportSpec,
    LocalReuseKey,
    LocalStage,
    LocalUnit,
)
from cardbi.local_validation.control_contracts import (
    ControlKind,
    ControlState,
    CoverageState,
    LocalControlStatus,
    LocalCoverage,
    LocalCoverageUnit,
    LocalDimensionsResult,
    LocalPage,
    LocalPendingReply,
)
from cardbi.local_validation.repository import LocalRepositoryError
from tests.helpers.local_validation import NOW, filters, principal


def spec():
    f = filters()
    return LocalReportSpec(f.window, None, f.institution_ids, f)


class Clock:
    value = 0.0

    def now(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


class WebPorts:
    def __init__(self):
        request = spec()
        self.plan = LocalPlan(
            "plan1",
            principal().actor_ref,
            request,
            "a" * 64,
            "coverage",
            "binding",
            "b" * 64,
            "c" * 64,
            LocalPolicy(),
            tuple(
                LocalUnit(
                    f"unit{i}", LocalReuseKey(k, "binding", "b" * 64, "c" * 64, "v1", "v1"), i
                )
                for i, k in enumerate(request.launch_keys)
            ),
            NOW,
            NOW + timedelta(minutes=10),
            "d" * 64,
        )
        self.job_value = LocalJob(
            "job1",
            self.plan.plan_id,
            self.plan.actor_ref,
            request,
            self.plan.policy,
            LocalJobState.QUEUED,
            LocalStage.PREFLIGHT,
            self.plan.units,
            NOW,
            owner_token="SECRET-owner",
            fencing_token=7,
        )
        self.status = LocalControlStatus(
            "request1",
            ControlKind.PREVIEW,
            ControlState.QUEUED,
            None,
            None,
            None,
            None,
            NOW,
            NOW + timedelta(minutes=10),
            False,
        )
        self.calls = []
        self.complete_after = None
        self.polls = 0
        self.source_calls = 0
        self.download_audits = []
        self.audit_error = None
        self.html_bytes = b"<!doctype html><title>frozen historical report</title>"

    def authorized(self, actor):
        if actor.actor_ref != self.plan.actor_ref or not set(
            self.plan.request.institution_ids
        ) <= set(actor.institution_ids):
            raise LocalRepositoryError(LocalErrorCode.UNAUTHORIZED, 403)

    def get_plan(self, identity, actor):
        self.authorized(actor)
        assert identity == self.plan.plan_id
        return self.plan

    def get_attempt(self, identity, actor):
        self.authorized(actor)
        raise LocalRepositoryError(LocalErrorCode.UNAUTHORIZED, 403)

    def get_control(self, identity, actor):
        self.authorized(actor)
        assert identity == self.status.request_id
        self.polls += 1
        if self.complete_after is not None and self.polls >= self.complete_after:
            self.status = replace(
                self.status,
                state=ControlState.COMPLETED,
                plan_id=self.plan.plan_id,
                completion_recorded=True,
            )
        return self.status

    def submit_preview(self, request, actor, key, correlation):
        self.authorized(actor)
        assert request == self.plan.request
        self.calls.append(("preview", key))
        return self.status

    def submit_retry(self, identity, reason, risk, actor, key, correlation):
        self.authorized(actor)
        self.calls.append(("retry", identity, reason, risk, key))
        return self.status

    def submit_dimensions(self, identity, actor, key, correlation):
        self.get_plan(identity, actor)
        self.calls.append(("dimensions", identity, key))
        self.status = replace(self.status, kind=ControlKind.DIMENSIONS, target_id=identity)
        return self.status

    def get_options(self, identity, actor, page):
        self.authorized(actor)
        return LocalDimensionsResult(
            identity,
            "plan1",
            "plan1",
            (),
            LocalPage((), page.limit, page.offset, False),
            (),
            False,
            NOW,
            NOW + timedelta(minutes=10),
        )

    def submit_reconcile(self, identity, actor, key, correlation):
        self.authorized(actor)
        self.calls.append(("reconcile", identity, key))
        return replace(self.status, kind=ControlKind.RECONCILE_LOCAL, target_id=identity)

    def submit_resume(self, identity, actor, key, correlation):
        self.authorized(actor)
        self.calls.append(("resume", identity, key))
        return replace(self.status, kind=ControlKind.RESUME_OFFLINE, target_id=identity)

    def confirm_plan(self, identity, digest, actor, key):
        self.get_plan(identity, actor)
        if digest != self.plan.plan_sha256:
            raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
        self.calls.append(("confirm", key))
        return self.job_value

    def inspect_job(self, identity, actor):
        self.authorized(actor)
        assert identity == "job1"
        return self.job_value

    def request_cancel(self, identity, actor):
        self.inspect_job(identity, actor)
        self.job_value = replace(self.job_value, cancel_requested=True)
        return self.job_value

    def list_jobs(self, actor, page):
        self.authorized(actor)
        return LocalPage((), page.limit, page.offset, False)

    def coverage(self, request, actor):
        self.authorized(actor)
        return LocalCoverage(
            tuple(
                LocalCoverageUnit(k, None, None, None, CoverageState.MISSING)
                for k in request.launch_keys
            ),
            "coverage",
            NOW,
        )

    def resolve_html(self, identity, actor):
        self.authorized(actor)
        assert identity == "snapshot1"
        return self.html_bytes

    def record_html_download(self, identity, actor, correlation):
        self.authorized(actor)
        if self.audit_error is not None:
            raise self.audit_error
        self.download_audits.append((identity, actor, correlation))

    def resolve(self, identity, actor):
        self.authorized(actor)
        raise LocalRepositoryError(LocalErrorCode.SOURCE_INCOMPLETE)


def service(ports=None, **kwargs):
    ports = ports or WebPorts()
    clock = Clock()
    cls = import_module("cardbi.local_validation.console_service").LocalConsoleService
    return (
        cls(ports, ports, ports, ports, monotonic=clock.now, sleep=clock.sleep, **kwargs),
        ports,
        clock,
    )


def test_download_reads_then_audits_before_returning_historical_bytes():
    facade, ports, _ = service()
    events = []
    read, audit = ports.resolve_html, ports.record_html_download

    def resolve(identity, actor):
        events.append("read")
        return read(identity, actor)

    def record(identity, actor, correlation):
        assert events == ["read"]
        audit(identity, actor, correlation)
        events.append("durable")

    ports.resolve_html, ports.record_html_download = resolve, record
    assert facade.download_html("snapshot1", principal(), "a" * 32) == ports.html_bytes
    assert events == ["read", "durable"]
    assert ports.download_audits == [("snapshot1", principal(), "a" * 32)]


@pytest.mark.parametrize("failure", ["audit", "read", "oversize"])
def test_download_failure_never_returns_artifact(failure):
    facade, ports, _ = service()
    if failure == "audit":
        ports.audit_error = LocalRepositoryError(LocalErrorCode.SOURCE_INCOMPLETE, 503)
    elif failure == "oversize":
        ports.html_bytes = b"x" * (LocalPolicy().max_html_bytes + 1)
    else:

        def unavailable(*args):
            raise SnapshotContractError(SafeCode.NOT_PUBLISHED.value)

        ports.resolve_html = unavailable
    with pytest.raises((LocalRepositoryError, SnapshotContractError)):
        facade.download_html("snapshot1", principal(), "a" * 32)
    assert ports.download_audits == []


def test_preview_html_remains_read_only_even_when_audit_unavailable():
    facade, ports, _ = service()
    ports.audit_error = RuntimeError("audit unavailable")
    assert facade.html("snapshot1", principal()) == ports.html_bytes
    assert ports.download_audits == []


def test_download_does_not_return_while_durable_audit_is_pending():
    facade, ports, _ = service()
    entered, release, returned = Event(), Event(), Event()
    result = []
    errors = []
    audit = ports.record_html_download

    def record(identity, actor, correlation):
        entered.set()
        assert release.wait(2)
        audit(identity, actor, correlation)

    def download():
        try:
            result.append(facade.download_html("snapshot1", principal(), "a" * 32))
        except Exception as error:
            errors.append(error)
        finally:
            returned.set()

    ports.record_html_download = record
    thread = Thread(target=download)
    thread.start()
    try:
        assert entered.wait(1)
        assert not returned.wait(0.05)
        assert result == [] and ports.download_audits == []
    finally:
        release.set()
        thread.join(2)
    assert returned.is_set() and errors == []
    assert result == [ports.html_bytes]
    assert ports.download_audits == [("snapshot1", principal(), "a" * 32)]


def test_pending_wait_is_bounded_and_submits_only_once():
    facade, ports, clock = service()
    result = facade.preview(spec(), principal(), "key1", "corr1")
    assert isinstance(result, LocalPendingReply)
    assert result.request_id == "request1"
    assert clock.value == pytest.approx(2)
    assert ports.calls == [("preview", "key1")]
    assert ports.source_calls == 0


def test_completed_replay_preserves_saved_plan_and_actual_job_state():
    facade, ports, _ = service()
    ports.complete_after = 2
    result = facade.preview(spec(), principal(), "key1", "corr1")
    assert result.plan_id == "plan1" and result.digest == "d" * 64
    assert result.expires_at_utc == ports.plan.expires_at_utc
    accepted = facade.confirm_job("plan1", "d" * 64, principal(), "job-key", "corr2")
    assert accepted.job_id == "job1" and accepted.state is LocalJobState.QUEUED
    ports.job_value = replace(
        ports.job_value, state=LocalJobState.RUNNING, stage=LocalStage.COLLECTING
    )
    replay = facade.confirm_job("plan1", "d" * 64, principal(), "job-key", "corr3")
    assert replay.job_id == "job1" and replay.stage is LocalStage.COLLECTING


@pytest.mark.parametrize("state", [ControlState.FAILED, ControlState.UNKNOWN, ControlState.EXPIRED])
def test_terminal_control_never_becomes_pending_or_refreshes(state):
    facade, ports, clock = service()
    ports.status = replace(
        ports.status, state=state, safe_error=LocalErrorCode.PLAN_STALE, completion_recorded=True
    )
    with pytest.raises(LocalRepositoryError):
        facade.preview(spec(), principal(), "key", "corr")
    assert clock.value == 0


def test_dimensions_pages_share_identity_and_do_not_touch_source():
    facade, ports, _ = service()
    ports.complete_after = 1
    first = facade.dimensions("plan1", principal(), Pagination(1, 0), "same-key", "corr1")
    second = facade.dimensions("plan1", principal(), Pagination(1, 1), "same-key", "corr2")
    assert first.request_id == second.request_id == "request1"
    assert (first.options.offset, second.options.offset) == (0, 1)
    assert ports.source_calls == 0


def test_slow_status_read_cannot_extend_two_second_worker_wait():
    ports = WebPorts()
    release = Event()
    started = Event()

    def blocked(identity, actor):
        started.set()
        release.wait(3)
        return ports.status

    ports.get_control = blocked
    cls = import_module("cardbi.local_validation.console_service").LocalConsoleService
    facade = cls(ports, ports, ports, ports)
    begin = monotonic()
    try:
        result = facade.preview(spec(), principal(), "key", "corr")
        assert started.is_set()
        assert isinstance(result, LocalPendingReply)
        assert monotonic() - begin < 2.5
    finally:
        release.set()


def test_submission_timeout_never_invents_durable_request_identity():
    ports = WebPorts()
    release = Event()

    def blocked(*args):
        release.wait(3)
        return ports.status

    ports.submit_preview = blocked
    cls = import_module("cardbi.local_validation.console_service").LocalConsoleService
    facade = cls(ports, ports, ports, ports)
    begin = monotonic()
    try:
        with pytest.raises(LocalRepositoryError) as caught:
            facade.preview(spec(), principal(), "same-key", "corr")
        assert caught.value.status_code == 503
        assert monotonic() - begin < 2.5
    finally:
        release.set()
