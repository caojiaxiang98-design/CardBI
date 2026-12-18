"""Worker-side zero-source planning. Proposals are saved only by finish_plan."""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4
from zoneinfo import ZoneInfo

from cardbi.contracts.access import Principal
from cardbi.contracts.report_input import DateWindow, SnapshotContractError, _canonical, _utc, _wire
from cardbi.contracts.report_metrics import ReportFilters
from cardbi.ingestion.card_order2.schema import (
    CARD_ORDER2_DEDUP_VERSION,
    CARD_ORDER2_PARSER_VERSION,
)
from cardbi.local_validation.contracts import (
    LocalAttempt,
    LocalAttemptState,
    LocalDimension,
    LocalDimensionOptions,
    LocalDimensionScope,
    LocalErrorCode,
    LocalJob,
    LocalLaunchKey,
    LocalPlan,
    LocalPolicy,
    LocalReportSpec,
    LocalReuseKey,
    LocalRetryConfirmation,
    LocalRetryReason,
    LocalUnit,
)
from cardbi.local_validation.control_contracts import (
    CoverageState,
    LocalCoverageUnit,
    LocalQueuedPreflight,
)
from cardbi.local_validation.ports import (
    LocalInputRepository,
    LocalNativeCleanupInspector,
    LocalQueryRepository,
)
from cardbi.local_validation.policy import validate_report_spec
from cardbi.local_validation.report_builder import local_report_request_sha256
from cardbi.local_validation.repository import LocalRepositoryError
from cardbi.local_validation.storage import LocalPreflight


def utc_now() -> datetime:
    return datetime.now(UTC)


def _error_code(error: Exception) -> LocalErrorCode:
    """Keep closed errors, never propagate driver/source/path text to services."""
    value = getattr(error, "code", None)
    if isinstance(value, str) and value in LocalErrorCode._value2member_map_:
        return LocalErrorCode(value)
    if isinstance(error, SnapshotContractError):
        return LocalErrorCode.QUALITY_FAILED
    return LocalErrorCode.SOURCE_INCOMPLETE


def _plan_digest(plan: LocalPlan, actor: Principal) -> str:
    # The current actor scope is deliberately bound; a role/scope change needs a
    # new preview. The existing request hash remains the shared full-spec hash.
    return sha256(
        _canonical(
            {
                "domain": "cardbi.local-plan-proposal.v1",
                "actor": _wire(actor),
                "plan": _wire(replace(plan, plan_sha256="0" * 64)),
            }
        )
    ).hexdigest()


def _selected_options(spec: LocalReportSpec, options: LocalDimensionOptions) -> None:
    choices = {(item.dimension, item.value, item.merchant_key) for item in options.options}
    for dimension, values in (
        (LocalDimension.PAYMENT_CHANNEL, spec.filters.payment_channel_ids),
        (LocalDimension.OWNING_CHANNEL, spec.filters.owning_channel_ids),
        (LocalDimension.CURRENCY, spec.filters.currencies),
        (LocalDimension.CARD_TYPE, spec.filters.card_types),
        (LocalDimension.PAYMENT_TYPE, spec.filters.payment_type_ids),
        (LocalDimension.THREE_DS, spec.filters.three_ds_tags),
    ):
        if any((dimension, value, None) not in choices for value in values):
            raise LocalRepositoryError(LocalErrorCode.DIMENSIONS_NOT_READY)
    if any(
        (LocalDimension.MERCHANT, key.merchant_id, key) not in choices for key in spec.merchant_keys
    ):
        raise LocalRepositoryError(LocalErrorCode.DIMENSIONS_NOT_READY)
    if len(choices) > 10_000:
        raise LocalRepositoryError(LocalErrorCode.LIMIT_EXCEEDED)


class LocalPlanningService:
    def __init__(
        self,
        queries: LocalQueryRepository,
        inputs: LocalInputRepository,
        *,
        preflight: Callable[[], LocalPreflight],
        native_inspector: LocalNativeCleanupInspector,
        policy: LocalPolicy = LocalPolicy(),
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._queries, self._inputs = queries, inputs
        self._preflight, self._native = preflight, native_inspector
        self._policy, self._clock = policy, clock

    def _metadata(self, spec: LocalReportSpec, actor: Principal) -> LocalPreflight:
        now = self._clock()
        _utc(now)
        validate_report_spec(
            spec, actor, self._policy, now.astimezone(ZoneInfo("Asia/Shanghai")).date()
        )
        facts = self._preflight()
        if not isinstance(facts, LocalPreflight) or facts.local_ready is not True:
            raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
        return facts

    def check_current(self, job: LocalJob, actor: Principal) -> None:
        facts = self._metadata(job.request, actor)
        if job.actor_ref != actor.actor_ref or job.policy != self._policy:
            raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
        for unit in job.units:
            if unit.reuse_key != self._reuse(unit.reuse_key.launch_key, facts):
                raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)

    @staticmethod
    def _reuse(key: LocalLaunchKey, facts: LocalPreflight) -> LocalReuseKey:
        return LocalReuseKey(
            key,
            facts.binding_generation,
            facts.artifact_sha256,
            facts.capability_sha256,
            CARD_ORDER2_PARSER_VERSION,
            CARD_ORDER2_DEDUP_VERSION,
        )

    def _options(self, scope: LocalDimensionScope, actor: Principal) -> LocalDimensionOptions:
        options = self._inputs.dimension_options(scope, actor)
        covered = tuple(r.reuse_key.launch_key for r in scope.receipts)
        if (
            options.scope != scope
            or options.covered_units != covered
            or options.complete != (set(covered) == set(scope.request.launch_keys))
        ):
            raise LocalRepositoryError(LocalErrorCode.DIMENSIONS_NOT_READY)
        _selected_options(scope.request, options)
        return options

    def _propose(
        self,
        spec: LocalReportSpec,
        actor: Principal,
        prior: LocalAttempt | None = None,
        reason: LocalRetryReason | None = None,
        remote_risk_accepted: bool = False,
    ) -> tuple[LocalPlan, LocalDimensionOptions]:
        facts = self._metadata(spec, actor)
        coverage = self._queries.coverage(spec, actor)
        now = self._clock()
        if (
            tuple(item.key for item in coverage.units) != spec.launch_keys
            or coverage.checked_at_utc > now
        ):
            raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
        units = []
        for index, item in enumerate(coverage.units):
            key = self._reuse(item.key, facts)
            candidate = item.receipt
            retry = prior is not None and item.attempt_id == prior.attempt_id
            if retry:
                assert prior is not None
                if candidate is not None or item.key != prior.reuse_key.launch_key:
                    raise LocalRepositoryError(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
            elif item.state in (CoverageState.BLOCKED, CoverageState.IN_FLIGHT):
                raise LocalRepositoryError(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
            elif candidate is not None:
                if (
                    item.state is not CoverageState.COMMITTED
                    or candidate.reuse_key != key
                    or not candidate.committed_at_utc
                    <= now
                    < candidate.committed_at_utc + timedelta(days=self._policy.data_retention_days)
                ):
                    raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
            elif item.state is not CoverageState.MISSING:
                raise LocalRepositoryError(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
            elif (
                item.key.institution_id == "100570000001"
                and item.key.business_date.isoformat() == "2026-08-09"
            ):
                # No authorized historical-file loader/import port exists here.
                raise LocalRepositoryError(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
            elif item.attempt_id is not None:
                latest = self._queries.get_attempt(item.attempt_id, actor)
                if latest.reserved_at_utc is not None or latest.state not in (
                    LocalAttemptState.CANCELLED,
                    LocalAttemptState.FAILED,
                    LocalAttemptState.TIMED_OUT,
                ):
                    raise LocalRepositoryError(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
            units.append(
                LocalUnit(
                    uuid4().hex,
                    key,
                    index,
                    candidate,
                    prior_attempt_id=prior.attempt_id if retry and prior else None,
                )
            )
        scope = LocalDimensionScope(
            spec, tuple(u.input_receipt for u in units if u.input_receipt is not None)
        )
        # Actual Worker adapter authenticates scope/RAW/member/retention here.
        options = self._options(scope, actor)
        completed = self._clock()
        if completed < now:
            raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
        now = completed
        identity, expiry = uuid4().hex, now + timedelta(seconds=self._policy.preview_ttl_seconds)
        tickets: tuple[LocalRetryConfirmation, ...] = ()
        if prior is not None:
            if (
                reason is None
                or prior.cleanup is None
                or not any(u.prior_attempt_id for u in units)
            ):
                raise LocalRepositoryError(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
            tickets = (
                LocalRetryConfirmation(
                    uuid4().hex,
                    prior.attempt_id,
                    identity,
                    actor.actor_ref,
                    reason,
                    prior.cleanup,
                    remote_risk_accepted,
                    expiry,
                ),
            )
        plan = LocalPlan(
            identity,
            actor.actor_ref,
            spec,
            local_report_request_sha256(spec),
            coverage.generation,
            facts.binding_generation,
            facts.artifact_sha256,
            facts.capability_sha256,
            self._policy,
            tuple(units),
            now,
            expiry,
            "0" * 64,
            tickets,
        )
        return replace(plan, plan_sha256=_plan_digest(plan, actor)), options

    def propose(
        self, spec: LocalReportSpec, actor: Principal
    ) -> tuple[LocalPlan, LocalDimensionOptions]:
        return self._propose(spec, actor)

    def preview(self, spec: LocalReportSpec, actor: Principal) -> LocalPlan:
        return self.propose(spec, actor)[0]

    def retry_preview(
        self,
        attempt_id: str,
        reason: LocalRetryReason,
        actor: Principal,
        *,
        remote_risk_accepted: bool = False,
    ) -> LocalPlan:
        if not isinstance(reason, LocalRetryReason) or type(remote_risk_accepted) is not bool:
            raise LocalRepositoryError(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
        prior = self._queries.get_attempt(attempt_id, actor)
        self._retry(prior, actor, remote_risk_accepted)
        key = prior.reuse_key.launch_key
        window = DateWindow(key.business_date, key.business_date)
        request = LocalReportSpec(
            window,
            None,
            (key.institution_id,),
            ReportFilters(window, (key.institution_id,), (), (), (), (), (), (), (), ()),
        )
        return self._propose(request, actor, prior, reason, remote_risk_accepted)[0]

    def _retry(self, prior: LocalAttempt, actor: Principal, risk: bool) -> None:
        proof, now = prior.cleanup, self._clock()
        if (
            prior.confirmed_by != actor.actor_ref
            or prior.reserved_at_utc is None
            or prior.state
            not in (
                LocalAttemptState.FAILED,
                LocalAttemptState.TIMED_OUT,
                LocalAttemptState.CANCELLED,
                LocalAttemptState.UNKNOWN,
            )
            or proof is None
            or proof.attempt_id != prior.attempt_id
            or proof.active_process_count != 0
            or not proof.containment_verified
            or not prior.reserved_at_utc <= proof.checked_at_utc <= now
            or proof.remote_effect_unknown
            and not risk
        ):
            raise LocalRepositoryError(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
        fresh = self._native.inspect_local_cleanup(prior)
        now = self._clock()
        if (
            fresh.attempt_id != prior.attempt_id
            or fresh.active_process_count != 0
            or not fresh.containment_verified
            or fresh.checked_at_utc > now
            or fresh.checked_at_utc < proof.checked_at_utc
        ):
            raise LocalRepositoryError(LocalErrorCode.CLEANUP_UNKNOWN)

    def check_queued(self, candidate: LocalQueuedPreflight, actor: Principal) -> None:
        candidate.__post_init__()
        plan, job, now = candidate.plan, candidate.job, self._clock()
        self.check_current(job, actor)
        if (
            not plan.created_at_utc <= job.created_at_utc < plan.expires_at_utc
            or job.created_at_utc > now
        ):
            raise LocalRepositoryError(LocalErrorCode.PLAN_EXPIRED)
        recovered = any(unit.attempt is not None for unit in job.units)
        if (
            job.cancel_requested
            or recovered
            and (
                job.owner_token is not None
                or job.worker_id is not None
                or job.lease_expires_at_utc is not None
                or job.fencing_token <= 0
            )
        ):
            raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
        if plan.plan_sha256 != _plan_digest(
            plan, actor
        ) or plan.request_sha256 != local_report_request_sha256(plan.request):
            raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
        coverage = self._queries.coverage(plan.request, actor)
        if not recovered and coverage.generation != plan.coverage_generation:
            raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
        if tuple(item.key for item in coverage.units) != plan.request.launch_keys:
            raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
        for unit, item in zip(job.units, coverage.units, strict=True):
            if unit.input_receipt != item.receipt:
                raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
            if recovered:
                # B's generation necessarily reflects our own allocation. It is
                # not rewritten into the frozen plan and is never treated as C's
                # SQL stamp. Only this exact still-unconsumed shape may proceed
                # to C's gated allocation-binding/latch/event revalidation.
                self._check_recovered_unit(job, plan, unit, item, actor)
            if unit.prior_attempt_id:
                ticket = next(
                    (
                        t
                        for t in plan.retry_confirmations
                        if t.prior_attempt_id == unit.prior_attempt_id
                    ),
                    None,
                )
                if ticket is None or not recovered and item.attempt_id != unit.prior_attempt_id:
                    raise LocalRepositoryError(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
                prior = self._queries.get_attempt(unit.prior_attempt_id, actor)
                self._retry(prior, actor, ticket.remote_risk_accepted)
                if ticket.cleanup != prior.cleanup:
                    raise LocalRepositoryError(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
            elif (
                not recovered
                and unit.input_receipt is None
                and item.state is not CoverageState.MISSING
            ):
                raise LocalRepositoryError(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
        scope = LocalDimensionScope(
            plan.request, tuple(u.input_receipt for u in plan.units if u.input_receipt is not None)
        )
        self._options(scope, actor)

    def _check_recovered_unit(
        self,
        job: LocalJob,
        plan: LocalPlan,
        unit: LocalUnit,
        item: LocalCoverageUnit,
        actor: Principal,
    ) -> None:
        receipt = unit.input_receipt
        if receipt is not None:
            if (
                unit.attempt is not None
                or item.state is not CoverageState.COMMITTED
                or item.attempt_id != receipt.attempt_id
            ):
                raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
            return
        attempt = unit.attempt
        ticket = next(
            (
                value
                for value in plan.retry_confirmations
                if value.prior_attempt_id == unit.prior_attempt_id
            ),
            None,
        )
        if (
            attempt is None
            or attempt.job_id != job.job_id
            or attempt.reuse_key != unit.reuse_key
            or attempt.state is not LocalAttemptState.PLANNED
            or attempt.reserved_at_utc is not None
            or attempt.cleanup is not None
            or attempt.ordinal < 1
            or attempt.confirmed_by != actor.actor_ref
            or attempt.confirmed_at_utc != job.created_at_utc
            or attempt.timeout_seconds != job.policy.timeout_seconds
            or attempt.prior_attempt_id != unit.prior_attempt_id
            or attempt.retry_confirmation != ticket
            or item.state is not CoverageState.IN_FLIGHT
            or item.attempt_id != attempt.attempt_id
            or item.job_id != job.job_id
        ):
            raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
        if self._queries.get_attempt(attempt.attempt_id, actor) != attempt:
            raise LocalRepositoryError(LocalErrorCode.PLAN_STALE)
