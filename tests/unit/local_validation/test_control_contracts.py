"""Control boundaries reject malformed or unbounded durable work before persistence."""

from dataclasses import replace
from datetime import timedelta
from importlib import import_module

import pytest

from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.contracts import LocalReportSpec
from tests.helpers.local_validation import NOW, WINDOW, AUB, SWIFTPASS, filters


def spec() -> LocalReportSpec:
    return LocalReportSpec(WINDOW, None, (AUB, SWIFTPASS), filters())


def test_payload_kind_is_closed_and_cannot_be_supplied_by_caller() -> None:
    c = import_module("cardbi.local_validation.control_contracts")
    payload = c.PreviewPayload(spec())
    assert payload.kind is c.ControlKind.PREVIEW
    with pytest.raises(TypeError):
        c.PreviewPayload(spec(), kind=c.ControlKind.RESUME_OFFLINE)
    with pytest.raises(SnapshotContractError):
        c.LocalControlWork(
            "request", "actor", {"kind": "preview"}, NOW, NOW + timedelta(seconds=600)
        )


@pytest.mark.parametrize("seconds", [0, 601, -1])
def test_work_requires_positive_at_most_600_second_validity(seconds: int) -> None:
    c = import_module("cardbi.local_validation.control_contracts")
    with pytest.raises(SnapshotContractError):
        c.LocalControlWork(
            "request", "actor", c.PreviewPayload(spec()), NOW, NOW + timedelta(seconds=seconds)
        )


def test_payload_rejects_oversized_selection_and_scope() -> None:
    c = import_module("cardbi.local_validation.control_contracts")
    selected = replace(
        spec(), filters=replace(filters(), payment_channel_ids=tuple(str(i) for i in range(101)))
    )
    with pytest.raises(SnapshotContractError):
        c.PreviewPayload(selected)
    from cardbi.contracts.report_input import DateWindow

    window = DateWindow(WINDOW.start, WINDOW.start + timedelta(days=7))
    with pytest.raises(SnapshotContractError):
        c.PreviewPayload(replace(spec(), window=window, filters=replace(filters(), window=window)))


@pytest.mark.parametrize("limit,offset", [(0, 0), (101, 0), (25, -1), (25, 1000001), (True, 0)])
def test_page_rejects_invalid_bounds(limit: int, offset: int) -> None:
    c = import_module("cardbi.local_validation.control_contracts")
    with pytest.raises(SnapshotContractError):
        c.LocalPage((), limit, offset, False)


def test_page_rejects_mutable_items_and_more_than_requested() -> None:
    c = import_module("cardbi.local_validation.control_contracts")
    with pytest.raises(SnapshotContractError):
        c.LocalPage([], 25, 0, False)
    with pytest.raises(SnapshotContractError):
        c.LocalPage(("a", "b"), 1, 0, False)
    assert c.LocalPage(("a",), 1, 0, True).has_more


def test_target_and_claim_ids_use_existing_path_rules_and_utc() -> None:
    c = import_module("cardbi.local_validation.control_contracts")
    with pytest.raises(ValueError):
        c.ResumePayload("../job")
    with pytest.raises(SnapshotContractError):
        c.LocalControlClaim("request", "claim", "worker", NOW.replace(tzinfo=None))


def test_retry_risk_must_be_explicit_boolean_and_reason_closed() -> None:
    c = import_module("cardbi.local_validation.control_contracts")
    from cardbi.local_validation.contracts import LocalRetryReason

    with pytest.raises(SnapshotContractError):
        c.RetryPayload("attempt", LocalRetryReason.OPERATOR_REVIEWED, 1)
    with pytest.raises(SnapshotContractError):
        c.RetryPayload("attempt", "anything", False)


POLICY_BYTES = (
    b"cardbi.local-control-policy.v1\n"
    b'{"account_key":"cardbi-v220","automatic_source_retries":0,"backup_retention_days":30,'
    b'"data_retention_days":30,"export_formats":["html"],"formal_enabled":false,'
    b'"frozen_window":{"end":"2026-08-07","start":"2026-08-01"},"heartbeat_seconds":5,'
    b'"hidden_poll_seconds":15,"institution_ids":["100570000001","101590000109"],'
    b'"launch_budget_per_confirmation":1,"lease_seconds":30,"limit":0,'
    b'"listen_host":"127.0.0.1","listen_port":8091,"max_days":7,"max_html_bytes":20971520,'
    b'"max_page_size":100,"max_source_bytes":268435456,"max_storage_bytes":10737418240,'
    b'"max_timeout_seconds":3600,"max_units":14,"metadata_retention_days":180,'
    b'"min_timeout_seconds":60,"mode":"local_nonformal","poll_seconds":3,'
    b'"preserve_launch_tombstones":true,"preview_ttl_seconds":600,"queue_limit":20,'
    b'"scheduling_enabled":false,"session_idle_seconds":1800,"session_max_seconds":28800,'
    b'"source":"card_order2.v1","source_concurrency":1,"source_timezone":"Asia/Shanghai",'
    b'"timeout_seconds":1800,"version":"cardbi.local-policy.v1"}'
)


def test_policy_digest_has_exact_domain_and_canonical_bytes() -> None:
    from hashlib import sha256
    from cardbi.local_validation.contracts import LocalPolicy

    c = import_module("cardbi.local_validation.control_contracts")
    assert c.local_control_policy_sha256(LocalPolicy()) == sha256(POLICY_BYTES).hexdigest()
    assert c.local_control_policy_sha256(LocalPolicy(60)) != sha256(POLICY_BYTES).hexdigest()


def test_policy_digest_revalidates_even_forged_frozen_policy() -> None:
    from cardbi.local_validation.contracts import LocalPolicy

    c = import_module("cardbi.local_validation.control_contracts")
    policy = LocalPolicy()
    object.__setattr__(policy, "timeout_seconds", 0)
    with pytest.raises(SnapshotContractError):
        c.local_control_policy_sha256(policy)


def dimensions_args() -> dict[str, object]:
    c = import_module("cardbi.local_validation.control_contracts")
    return dict(
        request_id="request",
        plan_id="plan",
        result_plan_id="result",
        input_version_ids=("input",),
        options=c.LocalPage((), 25, 0, False),
        covered_units=spec().launch_keys,
        complete=True,
        checked_at_utc=NOW,
        expires_at_utc=NOW + timedelta(seconds=600),
    )


@pytest.mark.parametrize(
    "field,bad",
    [
        ("request_id", "../request"),
        ("plan_id", ""),
        ("result_plan_id", "a/b"),
        ("input_version_ids", ["input"]),
        ("input_version_ids", ("../input",)),
        ("covered_units", []),
        ("covered_units", ("not-a-key",)),
        ("complete", 1),
        ("options", ()),
        ("checked_at_utc", NOW.replace(tzinfo=None)),
        ("expires_at_utc", NOW.replace(tzinfo=None)),
    ],
)
def test_dimensions_result_and_reply_validate_every_boundary(field: str, bad: object) -> None:
    c = import_module("cardbi.local_validation.control_contracts")
    args = dimensions_args() | {field: bad}
    with pytest.raises(ValueError):
        c.LocalDimensionsResult(**args)
    with pytest.raises(ValueError):
        c.LocalDimensionsReply(**args, correlation_id="trace")


def test_dimensions_rejects_wrong_option_type_and_overlarge_coverage() -> None:
    c = import_module("cardbi.local_validation.control_contracts")
    with pytest.raises(ValueError):
        c.LocalDimensionsResult(
            **(dimensions_args() | {"options": c.LocalPage(("bad",), 25, 0, False)})
        )
    with pytest.raises(ValueError):
        c.LocalDimensionsResult(**(dimensions_args() | {"covered_units": spec().launch_keys * 8}))
    assert c.LocalDimensionsResult(**dimensions_args()).complete is True


@pytest.mark.parametrize("state", ["completed", "reconciled", "unknown", "failed", "expired"])
def test_pending_requires_matching_original_request_and_pending_state(state: str) -> None:
    c = import_module("cardbi.local_validation.control_contracts")
    control = c.LocalControlStatus(
        "request",
        c.ControlKind.PREVIEW,
        c.ControlState(state),
        None,
        None,
        None,
        None,
        NOW,
        NOW + timedelta(seconds=600),
        True,
    )
    with pytest.raises(ValueError):
        c.LocalPendingReply("CONTROL_PENDING", "trace", "request", control)
    queued = replace(control, state=c.ControlState.QUEUED, completion_recorded=False)
    with pytest.raises(ValueError):
        c.LocalPendingReply("CONTROL_PENDING", "trace", "different", queued)
    assert c.LocalPendingReply("CONTROL_PENDING", "trace", "request", queued).control == queued


def test_queued_preflight_binds_the_exact_job_plan_and_queue_stamp() -> None:
    c = import_module("cardbi.local_validation.control_contracts")
    from cardbi.local_validation.contracts import LocalJob, LocalJobState, LocalStage
    from tests.integration.local_validation.conftest import synthetic_plan

    plan = synthetic_plan()
    job = LocalJob(
        "job",
        plan.plan_id,
        plan.actor_ref,
        plan.request,
        plan.policy,
        LocalJobState.QUEUED,
        LocalStage.PREFLIGHT,
        plan.units,
        plan.created_at_utc,
    )
    value = c.LocalQueuedPreflight(job, plan, "e" * 64)
    assert value.job == job and value.plan == plan
    assert value.coverage_state_sha256 == "e" * 64
    for bad in (
        replace(job, plan_id="other"),
        replace(job, actor_ref="other"),
        replace(job, state=LocalJobState.RUNNING),
        replace(job, stage=LocalStage.COLLECTING),
        replace(job, units=job.units[:-1]),
    ):
        with pytest.raises(SnapshotContractError):
            c.LocalQueuedPreflight(bad, plan, "e" * 64)
    with pytest.raises(SnapshotContractError):
        c.LocalQueuedPreflight(job, plan, "not-a-sha")


@pytest.mark.parametrize(
    "snapshot_id,revision",
    [(None, True), (None, -1), (None, 2**64), ("snapshot", 0), ("../snapshot", 1)],
)
def test_pointer_candidate_rejects_noncanonical_revision_or_snapshot(snapshot_id, revision) -> None:
    c = import_module("cardbi.local_validation.control_contracts")
    with pytest.raises(ValueError):
        c.LocalReportPointerCandidate(snapshot_id, revision)


def test_pointer_candidate_can_hide_foreign_snapshot_but_keep_actual_revision() -> None:
    c = import_module("cardbi.local_validation.control_contracts")
    assert c.LocalReportPointerCandidate(None, 0).revision == 0
    assert c.LocalReportPointerCandidate(None, 9).snapshot_id is None
    assert c.LocalReportPointerCandidate("snapshot", 9).revision == 9


def recovered_queued_job():
    from cardbi.local_validation.contracts import (
        LocalAttempt,
        LocalAttemptState,
        LocalJob,
        LocalJobState,
        LocalStage,
    )
    from tests.integration.local_validation.conftest import synthetic_plan

    plan = synthetic_plan()
    units = tuple(
        replace(
            unit,
            attempt=LocalAttempt(
                f"owned-{index}",
                "recovered-job",
                unit.reuse_key,
                1,
                LocalAttemptState.PLANNED,
                plan.policy.timeout_seconds,
                plan.actor_ref,
                plan.created_at_utc,
                prior_attempt_id=unit.prior_attempt_id,
            ),
        )
        for index, unit in enumerate(plan.units)
    )
    job = LocalJob(
        "recovered-job",
        plan.plan_id,
        plan.actor_ref,
        plan.request,
        plan.policy,
        LocalJobState.QUEUED,
        LocalStage.PREFLIGHT,
        units,
        plan.created_at_utc,
    )
    return job, plan


def test_queued_preflight_accepts_only_same_owned_unreserved_allocation_without_refresh() -> None:
    c = import_module("cardbi.local_validation.control_contracts")
    job, plan = recovered_queued_job()
    original = (
        plan.plan_sha256,
        plan.coverage_generation,
        plan.created_at_utc,
        plan.expires_at_utc,
        tuple(unit.attempt.attempt_id for unit in job.units),
    )
    candidate = c.LocalQueuedPreflight(job, plan, "e" * 64)
    assert candidate.job is job and candidate.plan is plan
    assert (
        candidate.plan.plan_sha256,
        candidate.plan.coverage_generation,
        candidate.plan.created_at_utc,
        candidate.plan.expires_at_utc,
        tuple(unit.attempt.attempt_id for unit in candidate.job.units),
    ) == original


@pytest.mark.parametrize(
    "bad", ["foreign", "reserved", "launched", "reuse", "actor", "timeout", "prior", "unit_binding"]
)
def test_recovered_queued_preflight_rejects_altered_or_consumed_attempt(bad) -> None:
    c = import_module("cardbi.local_validation.control_contracts")
    from cardbi.local_validation.contracts import LocalAttemptState

    job, plan = recovered_queued_job()
    unit = job.units[0]
    attempt = unit.attempt
    if bad == "foreign":
        attempt = replace(attempt, job_id="foreign-job")
    elif bad == "reserved":
        attempt = replace(attempt, reserved_at_utc=job.created_at_utc)
    elif bad == "launched":
        attempt = replace(attempt, state=LocalAttemptState.LAUNCHED)
    elif bad == "reuse":
        attempt = replace(attempt, reuse_key=replace(attempt.reuse_key, binding_generation="drift"))
    elif bad == "actor":
        attempt = replace(attempt, confirmed_by="other")
    elif bad == "timeout":
        attempt = replace(attempt, timeout_seconds=60)
    elif bad == "prior":
        attempt = replace(attempt, prior_attempt_id="other")
    else:
        unit = replace(unit, reuse_key=replace(unit.reuse_key, binding_generation="drift"))
        attempt = replace(attempt, reuse_key=unit.reuse_key)
    altered = replace(job, units=(replace(unit, attempt=attempt), *job.units[1:]))
    with pytest.raises(SnapshotContractError):
        c.LocalQueuedPreflight(altered, plan, "e" * 64)
