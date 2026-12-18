"""Synthetic planning boundaries: no SQL, native source or filesystem evidence."""

from dataclasses import replace
from datetime import timedelta, date
from importlib import import_module

import pytest

from cardbi.contracts.report_input import DateWindow
from cardbi.ingestion.card_order2.schema import (
    CARD_ORDER2_PARSER_VERSION,
    CARD_ORDER2_DEDUP_VERSION,
)
from cardbi.local_validation.contracts import (
    LocalAttempt,
    LocalAttemptState,
    LocalCleanupProof,
    LocalDimensionOptions,
    LocalDimensionOption,
    LocalDimension,
    LocalErrorCode,
    LocalInputReceipt,
    LocalPolicy,
    LocalReportSpec,
    LocalReuseKey,
    LocalRetryReason,
    LocalJob,
    LocalJobState,
    LocalStage,
)
from cardbi.local_validation.control_contracts import (
    CoverageState,
    LocalCoverage,
    LocalCoverageUnit,
    LocalQueuedPreflight,
)
from cardbi.local_validation.repository import LocalRepositoryError
from cardbi.local_validation.storage import LocalPreflight
from tests.helpers.local_validation import NOW, AUB, filters, principal


def spec():
    return LocalReportSpec(filters().window, None, filters().institution_ids, filters())


def reuse(key):
    return LocalReuseKey(
        key, "binding", "a" * 64, "b" * 64, CARD_ORDER2_PARSER_VERSION, CARD_ORDER2_DEDUP_VERSION
    )


def receipt(key, index=0):
    return LocalInputReceipt(
        f"receipt{index}",
        f"input{index}",
        f"attempt{index}",
        reuse(key),
        "c" * 64,
        "d" * 64,
        "e" * 64,
        NOW - timedelta(hours=1),
        0,
        0,
        0,
    )


class Queries:
    def __init__(self, request=None, complete=False):
        self.request = request or spec()
        self.units = tuple(
            LocalCoverageUnit(
                key,
                receipt(key, i) if complete else None,
                None,
                None,
                CoverageState.COMMITTED if complete else CoverageState.MISSING,
            )
            for i, key in enumerate(self.request.launch_keys)
        )
        self.generation = "coverage"
        self.attempts = {}
        self.plans = {}
        self.saved = 0
        self.sources = 0

    def coverage(self, request, actor):
        assert request == self.request
        assert actor.actor_ref == principal().actor_ref
        return LocalCoverage(self.units, self.generation, NOW)

    def get_attempt(self, identity, actor):
        return self.attempts[identity]

    def get_plan(self, identity, actor):
        return self.plans[identity]

    def save_plan(self, plan):
        self.saved += 1
        raise AssertionError("planning must not persist")


class Inputs:
    def __init__(self):
        self.options = ()
        self.reject = False
        self.scopes = []

    def dimension_options(self, scope, actor):
        self.scopes.append(scope)
        if self.reject:
            raise LocalRepositoryError(LocalErrorCode.SOURCE_INCOMPLETE)
        covered = tuple(r.reuse_key.launch_key for r in scope.receipts)
        return LocalDimensionOptions(
            scope, self.options, covered, set(covered) == set(scope.request.launch_keys)
        )


class Native:
    def inspect_local_cleanup(self, attempt):
        return attempt.cleanup


def planning(queries=None, inputs=None, **kwargs):
    module = import_module("cardbi.local_validation.planning")
    return module.LocalPlanningService(
        queries or Queries(),
        inputs or Inputs(),
        preflight=kwargs.pop(
            "preflight", lambda: LocalPreflight(True, "binding", "a" * 64, "b" * 64, 0, 10**12)
        ),
        native_inspector=kwargs.pop("native_inspector", Native()),
        clock=kwargs.pop("clock", lambda: NOW),
        **kwargs,
    )


def queued(plan):
    return LocalJob(
        "job",
        plan.plan_id,
        plan.actor_ref,
        plan.request,
        plan.policy,
        LocalJobState.QUEUED,
        LocalStage.PREFLIGHT,
        plan.units,
        NOW,
    )


def test_preview_is_unsaved_ten_minute_proposal_and_launches_zero_sources():
    query = Queries()
    plan = planning(query).preview(spec(), principal())
    assert query.saved == query.sources == 0
    assert len(plan.units) == 4
    assert all(u.attempt is None and u.input_receipt is None for u in plan.units)
    assert plan.expires_at_utc == NOW + timedelta(minutes=10)
    assert len(plan.plan_sha256) == 64


def test_complete_authentication_and_options_make_filter_only_plan():
    query, inputs = Queries(complete=True), Inputs()
    inputs.options = (LocalDimensionOption(LocalDimension.CARD_TYPE, "VISA"),)
    request = replace(spec(), filters=replace(filters(), card_types=("VISA",)))
    query.request = request
    plan, options = planning(query, inputs).propose(request, principal())
    assert all(u.input_receipt is not None for u in plan.units)
    assert options.complete is True
    assert len(inputs.scopes) == 1
    assert query.sources == query.saved == 0


def test_filter_without_authenticated_option_refuses_before_source():
    request = replace(spec(), filters=replace(filters(), currencies=("USD",)))
    query = Queries(request)
    with pytest.raises(LocalRepositoryError) as failure:
        planning(query).preview(request, principal())
    assert failure.value.code is LocalErrorCode.DIMENSIONS_NOT_READY
    assert query.sources == 0


@pytest.mark.parametrize("bad", ["expired", "binding", "unreadable", "blocked", "inflight"])
def test_candidate_metadata_never_grants_a_new_budget(bad):
    query, inputs = Queries(complete=True), Inputs()
    first = query.units[0]
    if bad == "expired":
        first = replace(
            first, receipt=replace(first.receipt, committed_at_utc=NOW - timedelta(days=30))
        )
    elif bad == "binding":
        first = replace(
            first,
            receipt=replace(
                first.receipt, reuse_key=replace(first.receipt.reuse_key, binding_generation="old")
            ),
        )
    elif bad == "unreadable":
        inputs.reject = True
    else:
        first = replace(
            first, state=CoverageState.BLOCKED if bad == "blocked" else CoverageState.IN_FLIGHT
        )
    query.units = (first, *query.units[1:])
    with pytest.raises(LocalRepositoryError):
        planning(query, inputs).preview(spec(), principal())
    assert query.sources == 0


def test_queue_precheck_accepts_late_execution_only_after_timely_confirmation():
    query = Queries()
    service = planning(query)
    plan = service.preview(spec(), principal())
    candidate = LocalQueuedPreflight(queued(plan), plan, "f" * 64)
    late = planning(query, clock=lambda: NOW + timedelta(hours=1))
    late.check_queued(candidate, principal())
    with pytest.raises(LocalRepositoryError) as failure:
        late.check_queued(
            replace(candidate, job=replace(candidate.job, created_at_utc=plan.expires_at_utc)),
            principal(),
        )
    assert failure.value.code is LocalErrorCode.PLAN_EXPIRED


@pytest.mark.parametrize("bad", ["generation", "actor", "policy", "metadata", "digest"])
def test_queue_drift_rejects_without_allocating(bad):
    query = Queries()
    plan = planning(query).preview(spec(), principal())
    candidate = LocalQueuedPreflight(queued(plan), plan, "f" * 64)
    actor = principal()
    kwargs = {}
    if bad == "generation":
        query.generation = "changed"
    elif bad == "actor":
        actor = replace(actor, institution_ids=(AUB,))
    elif bad == "policy":
        kwargs["policy"] = LocalPolicy(timeout_seconds=120)
    elif bad == "metadata":
        kwargs["preflight"] = lambda: LocalPreflight(True, "changed", "a" * 64, "b" * 64, 0, 10**12)
    else:
        changed = replace(plan, plan_sha256="1" * 64)
        candidate = replace(candidate, plan=changed)
    with pytest.raises((LocalRepositoryError, ValueError)):
        planning(query, **kwargs).check_queued(candidate, actor)
    assert query.sources == 0


def test_retry_is_unsaved_separate_prior_bound_and_risk_explicit():
    request = spec()
    query = Queries(request)
    key = request.launch_keys[0]
    proof = LocalCleanupProof("prior", NOW - timedelta(minutes=1), 0, True, True, "c" * 64)
    prior = LocalAttempt(
        "prior",
        "oldjob",
        reuse(key),
        1,
        LocalAttemptState.TIMED_OUT,
        1800,
        principal().actor_ref,
        NOW - timedelta(hours=1),
        reserved_at_utc=NOW - timedelta(minutes=30),
        cleanup=proof,
    )
    query.attempts["prior"] = prior
    query.units = (
        replace(query.units[0], state=CoverageState.BLOCKED, attempt_id="prior"),
        *query.units[1:],
    )
    service = planning(query)
    with pytest.raises(LocalRepositoryError):
        service.retry_preview("prior", LocalRetryReason.OPERATOR_REVIEWED, principal())
    # Retry scope is one exact unit, not an automatic continuation of suffix days.
    one = LocalReportSpec(
        DateWindow(key.business_date, key.business_date),
        None,
        (AUB,),
        replace(
            filters(),
            window=DateWindow(key.business_date, key.business_date),
            institution_ids=(AUB,),
        ),
    )
    query.request, query.units = one, (query.units[0],)
    plan = service.retry_preview(
        "prior", LocalRetryReason.OPERATOR_REVIEWED, principal(), remote_risk_accepted=True
    )
    assert len(plan.units) == len(plan.retry_confirmations) == 1
    assert plan.units[0].prior_attempt_id == "prior"
    assert plan.retry_confirmations[0].cleanup == proof
    assert plan.retry_confirmations[0].plan_id == plan.plan_id
    assert query.saved == query.sources == 0


def test_aug9_missing_history_is_blocked_without_reading_real_summary():
    window = DateWindow(date(2026, 8, 9), date(2026, 8, 9))
    request = LocalReportSpec(
        window, None, (AUB,), replace(filters(), window=window, institution_ids=(AUB,))
    )
    query = Queries(request)
    with pytest.raises(LocalRepositoryError) as failure:
        planning(query).preview(request, principal())
    assert failure.value.code is LocalErrorCode.RETRY_CONFIRMATION_REQUIRED
    assert query.sources == 0


def test_never_reserved_cancelled_suffix_needs_new_explicit_plan_not_retry_ticket():
    query = Queries()
    key = query.units[0].key
    old = LocalAttempt(
        "suffix",
        "old",
        reuse(key),
        1,
        LocalAttemptState.CANCELLED,
        1800,
        principal().actor_ref,
        NOW - timedelta(minutes=2),
    )
    query.attempts["suffix"] = old
    query.units = (replace(query.units[0], attempt_id="suffix"), *query.units[1:])
    service = planning(query)
    first = service.preview(spec(), principal())
    second = service.preview(spec(), principal())
    assert first.plan_id != second.plan_id
    assert first.retry_confirmations == second.retry_confirmations == ()
    assert query.sources == 0


def test_queue_reauthenticates_exact_option_scope_not_a_forged_complete_flag():
    query, inputs = Queries(complete=True), Inputs()
    service = planning(query, inputs)
    plan = service.preview(spec(), principal())
    candidate = LocalQueuedPreflight(queued(plan), plan, "f" * 64)
    inputs.dimension_options = lambda scope, actor: LocalDimensionOptions(scope, (), (), True)
    with pytest.raises(LocalRepositoryError) as failure:
        service.check_queued(candidate, principal())
    assert failure.value.code is LocalErrorCode.DIMENSIONS_NOT_READY


def test_proposal_timestamps_follow_actual_metadata_and_input_authentication_completion():
    query, inputs, now = Queries(), Inputs(), [NOW]
    coverage, options = query.coverage, inputs.dimension_options

    def checked(request, actor):
        now[0] += timedelta(seconds=1)
        return replace(coverage(request, actor), checked_at_utc=now[0])

    def authenticated(scope, actor):
        now[0] += timedelta(seconds=2)
        return options(scope, actor)

    query.coverage, inputs.dimension_options = checked, authenticated
    plan = planning(query, inputs, clock=lambda: now[0]).preview(spec(), principal())
    assert plan.created_at_utc == NOW + timedelta(seconds=3)
    assert plan.expires_at_utc == NOW + timedelta(seconds=603)


def test_retry_current_native_check_can_finish_after_inspection_started():
    window = DateWindow(spec().window.start, spec().window.start)
    request = LocalReportSpec(
        window, None, (AUB,), replace(filters(), window=window, institution_ids=(AUB,))
    )
    query, now = Queries(request), [NOW]
    proof = LocalCleanupProof("prior", NOW - timedelta(minutes=1), 0, True, True, "c" * 64)
    prior = LocalAttempt(
        "prior",
        "old",
        reuse(request.launch_keys[0]),
        1,
        LocalAttemptState.FAILED,
        1800,
        principal().actor_ref,
        NOW - timedelta(hours=1),
        reserved_at_utc=NOW - timedelta(minutes=30),
        cleanup=proof,
    )
    query.attempts["prior"] = prior
    query.units = (replace(query.units[0], state=CoverageState.BLOCKED, attempt_id="prior"),)

    class Inspector:
        def inspect_local_cleanup(self, attempt):
            now[0] += timedelta(seconds=1)
            return replace(proof, checked_at_utc=now[0])

    plan = planning(query, clock=lambda: now[0], native_inspector=Inspector()).retry_preview(
        "prior", LocalRetryReason.OPERATOR_REVIEWED, principal(), remote_risk_accepted=True
    )
    assert plan.retry_confirmations[0].cleanup == proof
    assert plan.created_at_utc == NOW + timedelta(seconds=1)


def recovered_job(query, plan):
    job = replace(queued(plan), fencing_token=1)
    units, coverage = [], []
    for unit in plan.units:
        if unit.input_receipt is not None:
            units.append(unit)
            coverage.append(
                LocalCoverageUnit(
                    unit.reuse_key.launch_key,
                    unit.input_receipt,
                    unit.input_receipt.attempt_id,
                    "input-producer",
                    CoverageState.COMMITTED,
                )
            )
            continue
        attempt = LocalAttempt(
            f"recovered{unit.sequence}",
            job.job_id,
            unit.reuse_key,
            1,
            LocalAttemptState.PLANNED,
            job.policy.timeout_seconds,
            job.actor_ref,
            job.created_at_utc,
            prior_attempt_id=unit.prior_attempt_id,
            retry_confirmation=next(
                (
                    ticket
                    for ticket in plan.retry_confirmations
                    if ticket.prior_attempt_id == unit.prior_attempt_id
                ),
                None,
            ),
        )
        units.append(replace(unit, attempt=attempt))
        query.attempts[attempt.attempt_id] = attempt
        coverage.append(
            LocalCoverageUnit(
                unit.reuse_key.launch_key,
                None,
                attempt.attempt_id,
                job.job_id,
                CoverageState.IN_FLIGHT,
            )
        )
    query.units, query.generation = tuple(coverage), "after-own-allocation"
    return replace(job, units=tuple(units))


@pytest.mark.parametrize("with_reused_prefix", [False, True])
def test_recovered_precheck_authenticates_same_unreserved_attempts_without_rewriting_plan(
    with_reused_prefix,
):
    query, inputs = Queries(), Inputs()
    if with_reused_prefix:
        item = query.units[0]
        query.units = (
            replace(item, receipt=receipt(item.key), state=CoverageState.COMMITTED),
            *query.units[1:],
        )
    service = planning(query, inputs)
    plan = service.preview(spec(), principal())
    original_digest, original_generation = plan.plan_sha256, plan.coverage_generation
    job = recovered_job(query, plan)
    candidate = LocalQueuedPreflight(job, plan, "f" * 64)
    service.check_queued(candidate, principal())
    assert plan.plan_sha256 == original_digest and plan.coverage_generation == original_generation
    assert plan.coverage_generation == "coverage" and query.generation == "after-own-allocation"
    assert all(unit.attempt is None for unit in plan.units)
    assert query.sources == query.saved == 0


@pytest.mark.parametrize(
    "bad",
    [
        "missing-coverage",
        "foreign-coverage",
        "changed-coverage-attempt",
        "changed-durable-attempt",
        "cleanup",
        "confirmation",
        "cancel",
        "owner",
        "fence",
    ],
)
def test_recovered_precheck_refuses_unproven_allocation_even_if_original_generation_is_supplied(
    bad,
):
    query = Queries()
    service = planning(query)
    plan = service.preview(spec(), principal())
    job = recovered_job(query, plan)
    first, attempt = query.units[0], job.units[0].attempt
    query.generation = plan.coverage_generation  # matching string is NOT authority
    if bad == "missing-coverage":
        first = replace(first, attempt_id=None, job_id=None, state=CoverageState.MISSING)
    elif bad == "foreign-coverage":
        first = replace(first, job_id="foreign")
    elif bad == "changed-coverage-attempt":
        first = replace(first, attempt_id="replacement")
    elif bad == "changed-durable-attempt":
        query.attempts[attempt.attempt_id] = replace(attempt, ordinal=2)
    elif bad == "cleanup":
        proof = LocalCleanupProof(attempt.attempt_id, NOW, 0, True, True, "c" * 64)
        job = replace(
            job,
            units=(replace(job.units[0], attempt=replace(attempt, cleanup=proof)), *job.units[1:]),
        )
    elif bad == "confirmation":
        job = replace(
            job,
            units=(
                replace(
                    job.units[0],
                    attempt=replace(attempt, confirmed_at_utc=NOW - timedelta(seconds=1)),
                ),
                *job.units[1:],
            ),
        )
    elif bad == "cancel":
        job = replace(job, cancel_requested=True)
    elif bad == "owner":
        job = replace(job, owner_token="old-owner")
    else:
        job = replace(job, fencing_token=0)
    query.units = (first, *query.units[1:])
    candidate = LocalQueuedPreflight(job, plan, "f" * 64)
    with pytest.raises(LocalRepositoryError):
        service.check_queued(candidate, principal())
    assert query.sources == query.saved == 0
