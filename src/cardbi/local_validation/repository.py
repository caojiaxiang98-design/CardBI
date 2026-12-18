"""Short MySQL transactions for the local queue and permanent launch ledger.

All mutating operations lock the durable queue gate, then plan/job, then logical
units in date/institution order. No transaction contains source or file work.
Ambiguous database acknowledgements only query durable identities; they never
rerun a write or reconstruct a launch budget.
"""

from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import TYPE_CHECKING, Any, NoReturn, TypeVar, cast
from time import sleep
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import Connection, Engine, Select, and_, select, func
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from cardbi.contracts.access import ApplicationRole, Principal
from cardbi.contracts.report_input import BuildMode, DateWindow
from cardbi.contracts.report_metrics import ReportFilters
from cardbi.local_validation.contracts import (
    LocalAttempt,
    LocalAttemptState,
    LocalCleanupProof,
    LocalErrorCode,
    LocalInputReceipt,
    LocalJob,
    LocalJobState,
    LocalLaunchEvent,
    LocalLaunchKey,
    LocalLaunchKind,
    LocalMerchantKey,
    LocalPlan,
    LocalPolicy,
    LocalReportSpec,
    LocalReuseKey,
    LocalRetryConfirmation,
    LocalRetryReason,
    LocalStage,
    LocalTransition,
    LocalUnit,
)
from cardbi.local_validation.policy import validate_report_spec

if TYPE_CHECKING:
    from cardbi.local_validation.ports import LocalSnapshotRepository
    from cardbi.local_validation.control_contracts import LocalPublishedReport
from cardbi.local_validation.schema import (
    QUEUE_GATE_ID,
    local_event,
    local_input_version,
    local_job,
    local_job_filter,
    local_job_unit,
    local_launch_event,
    local_plan,
    local_report_pointer,
    local_report_snapshot,
    local_source_attempt,
    local_source_unit,
)

T = TypeVar("T")
_mutation_ids: ContextVar[tuple[list[str], list[int]] | None] = ContextVar(
    "local_mutation_ids", default=None
)
_TERMINAL = {
    LocalJobState.SUCCEEDED,
    LocalJobState.FAILED,
    LocalJobState.CANCELLED,
    LocalJobState.UNKNOWN,
}
_FILTERS = {
    "institution": "institution_ids",
    "payment_channel": "payment_channel_ids",
    "owning_channel": "owning_channel_ids",
    "currency": "currencies",
    "card_type": "card_types",
    "three_ds": "three_ds_tags",
    "payment_type": "payment_type_ids",
}


class LocalRepositoryError(Exception):
    """Safe adapter error; HTTP adapters can map status_code without DB messages."""

    def __init__(self, code: LocalErrorCode, status_code: int = 409) -> None:
        self.code = code
        self.status_code = status_code
        super().__init__(code.value)


def _fail(code: LocalErrorCode = LocalErrorCode.PLAN_STALE, status: int = 409) -> NoReturn:
    raise LocalRepositoryError(code, status)


@contextmanager
def _allocation_savepoint(connection: Connection) -> Iterator[None]:
    """Keep local rejections recoverable without masking server root rollbacks.

    InnoDB 1213 destroys all savepoints. Do not enter NestedTransaction's
    exception-exit rollback on DB failures: the outer engine.begin must roll
    back/close the entire root and propagate the original retryable error.
    Only a local validation rejection rolls back to this still-live savepoint.
    """
    nested = connection.begin_nested()
    try:
        yield
    except LocalRepositoryError:
        nested.rollback()
        raise
    else:
        nested.commit()


def _now() -> datetime:
    return datetime.now(UTC)


def _new_id() -> str:
    context = _mutation_ids.get()
    if context is None:
        return uuid4().hex
    pool, position = context
    index = position[0]
    position[0] += 1
    if index == len(pool):
        pool.append(uuid4().hex)
    return pool[index]


def _stored_policy(version: str, timeout_seconds: int) -> LocalPolicy:
    policy = LocalPolicy(timeout_seconds)
    if version != policy.version:
        _fail(LocalErrorCode.PLAN_STALE)
    return policy


def _claim_identity_matches(
    job: LocalJob, job_id: str, owner: str, fence: int, worker: str, now: datetime
) -> bool:
    return (
        job.job_id == job_id
        and job.state is LocalJobState.RUNNING
        and job.owner_token == owner
        and job.fencing_token == fence
        and job.worker_id == worker
        and job.lease_expires_at_utc is not None
        and job.lease_expires_at_utc > now
    )


def _validate_closing_proof(
    attempt_id: str, proof: LocalCleanupProof, last_process_at: datetime, now: datetime
) -> None:
    if (
        proof.attempt_id != attempt_id
        or proof.active_process_count != 0
        or not proof.containment_verified
        or proof.checked_at_utc <= last_process_at
        or proof.checked_at_utc > now
    ):
        _fail(LocalErrorCode.CLEANUP_UNKNOWN)


def _validate_event_order(
    attempt: LocalAttempt, event: LocalLaunchEvent, latest_at: datetime, now: datetime
) -> None:
    if (
        event.attempt_id != attempt.attempt_id
        or event.occurred_at_utc <= latest_at
        or event.occurred_at_utc > now
    ):
        _fail(LocalErrorCode.CLEANUP_UNKNOWN)
    if event.kind is not LocalLaunchKind.CLEANUP and attempt.cleanup is not None:
        _fail(LocalErrorCode.CLEANUP_UNKNOWN)
    if event.cleanup is not None:
        if (
            event.cleanup.checked_at_utc <= latest_at
            or event.cleanup.checked_at_utc > event.occurred_at_utc
            or attempt.cleanup is not None
            and attempt.cleanup.remote_effect_unknown
            and not event.cleanup.remote_effect_unknown
        ):
            _fail(LocalErrorCode.CLEANUP_UNKNOWN)


def _validate_reconciliation(
    job: LocalJob,
    attempt: LocalAttempt,
    proof: LocalCleanupProof,
    actor: Principal,
    last_process_at: datetime,
    now: datetime,
) -> None:
    if (
        actor.role is not ApplicationRole.ADMINISTRATOR
        or actor.actor_ref != job.actor_ref
        or not set(job.request.institution_ids) <= set(actor.institution_ids)
        or attempt.job_id != job.job_id
        or attempt.reuse_key.launch_key not in job.request.launch_keys
    ):
        _fail(LocalErrorCode.UNAUTHORIZED, 403)
    expired = (
        job.state is LocalJobState.RUNNING
        and job.lease_expires_at_utc is not None
        and job.lease_expires_at_utc <= now
    )
    if (
        job.state is not LocalJobState.UNKNOWN
        and not expired
        or attempt.reserved_at_utc is None
        or attempt.state
        not in (
            LocalAttemptState.UNKNOWN,
            LocalAttemptState.LAUNCH_RESERVED,
            LocalAttemptState.CHILD_CONTAINED,
            LocalAttemptState.LAUNCHED,
        )
    ):
        _fail(LocalErrorCode.CLEANUP_UNKNOWN)
    _validate_closing_proof(attempt.attempt_id, proof, last_process_at, now)
    if (
        attempt.cleanup is not None
        and attempt.cleanup.remote_effect_unknown
        and not proof.remote_effect_unknown
    ):
        _fail(LocalErrorCode.CLEANUP_UNKNOWN)


def _utc(now: datetime) -> None:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() != timedelta(0):
        _fail()


def _identity(value: str) -> str:
    if type(value) is not str or not value.strip() or len(value) > 128:
        _fail()
    return value


def _source_id(key: LocalLaunchKey) -> str:
    # Length-prefixed fields avoid delimiter ambiguity for opaque IDs.
    fields = (key.mode.value, key.source, key.institution_id, key.business_date.isoformat())
    return sha256("".join(f"{len(v)}:{v}" for v in fields).encode()).hexdigest()


def _reuse_values(key: LocalReuseKey) -> dict[str, Any]:
    launch = key.launch_key
    return dict(
        mode=launch.mode.value,
        source=launch.source,
        institution_id=launch.institution_id,
        business_date=launch.business_date,
        binding_generation=key.binding_generation,
        artifact_sha256=key.artifact_sha256,
        capability_sha256=key.capability_sha256,
        parser_version=key.parser_version,
        dedup_version=key.dedup_version,
    )


def _reuse(row: Mapping[Any, Any]) -> LocalReuseKey:
    return LocalReuseKey(
        LocalLaunchKey(
            BuildMode(row["mode"]), row["source"], row["institution_id"], row["business_date"]
        ),
        row["binding_generation"],
        row["artifact_sha256"],
        row["capability_sha256"],
        row["parser_version"],
        row["dedup_version"],
    )


def _cleanup_values(proof: LocalCleanupProof | None, prefix: str = "cleanup_") -> dict[str, Any]:
    names = (
        "checked_at_utc",
        "active_process_count",
        "containment_verified",
        "remote_effect_unknown",
        "evidence_sha256",
    )
    return {prefix + name: getattr(proof, name) if proof else None for name in names}


def _cleanup(
    row: Mapping[Any, Any], attempt_id: str, prefix: str = "cleanup_"
) -> LocalCleanupProof | None:
    if row[prefix + "checked_at_utc"] is None:
        return None
    return LocalCleanupProof(
        attempt_id,
        row[prefix + "checked_at_utc"],
        row[prefix + "active_process_count"],
        row[prefix + "containment_verified"],
        row[prefix + "remote_effect_unknown"],
        row[prefix + "evidence_sha256"],
    )


def _ticket(row: Mapping[Any, Any], plan_id: str) -> LocalRetryConfirmation | None:
    if row["retry_ticket_id"] is None:
        return None
    prior = row["prior_attempt_id"]
    proof = _cleanup(row, prior, "retry_cleanup_")
    if proof is None:
        _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
    assert proof is not None
    return LocalRetryConfirmation(
        row["retry_ticket_id"],
        prior,
        plan_id,
        row["retry_actor_ref"],
        LocalRetryReason(row["retry_reason"]),
        proof,
        row["remote_risk_accepted"],
        row["retry_expires_at_utc"],
    )


def _ticket_values(ticket: LocalRetryConfirmation | None) -> dict[str, Any]:
    return dict(
        retry_ticket_id=ticket.ticket_id if ticket else None,
        retry_actor_ref=ticket.actor_ref if ticket else None,
        retry_reason=ticket.reason.value if ticket else None,
        remote_risk_accepted=ticket.remote_risk_accepted if ticket else None,
        retry_expires_at_utc=ticket.expires_at_utc if ticket else None,
        **_cleanup_values(ticket.cleanup if ticket else None, "retry_cleanup_"),
    )


def _validate_plan(plan: LocalPlan) -> None:
    if not isinstance(plan, LocalPlan):
        _fail()
    plan.__post_init__()
    if (
        plan.expires_at_utc <= plan.created_at_utc
        or plan.expires_at_utc - plan.created_at_utc
        > timedelta(seconds=plan.policy.preview_ttl_seconds)
        or tuple(u.reuse_key.launch_key for u in plan.units) != plan.request.launch_keys
        or tuple(u.sequence for u in plan.units) != tuple(range(len(plan.units)))
        or len({u.unit_id for u in plan.units}) != len(plan.units)
        or len({t.ticket_id for t in plan.retry_confirmations}) != len(plan.retry_confirmations)
        or len({t.prior_attempt_id for t in plan.retry_confirmations})
        != len(plan.retry_confirmations)
    ):
        _fail()
    used: set[str] = set()
    for unit in plan.units:
        if (
            unit.attempt is not None
            or unit.reuse_key.binding_generation != plan.binding_generation
            or unit.reuse_key.artifact_sha256 != plan.artifact_sha256
            or unit.reuse_key.capability_sha256 != plan.capability_sha256
        ):
            _fail()
        if unit.input_receipt is not None and (
            unit.input_receipt.reuse_key != unit.reuse_key or unit.prior_attempt_id
        ):
            _fail()
        if unit.prior_attempt_id:
            candidates = [
                t for t in plan.retry_confirmations if t.prior_attempt_id == unit.prior_attempt_id
            ]
            if len(candidates) != 1:
                _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
            ticket = candidates[0]
            if (
                ticket.plan_id != plan.plan_id
                or ticket.actor_ref != plan.actor_ref
                or ticket.cleanup.attempt_id != unit.prior_attempt_id
                or ticket.cleanup.active_process_count != 0
                or not ticket.cleanup.containment_verified
                or ticket.cleanup.remote_effect_unknown
                and not ticket.remote_risk_accepted
                or ticket.expires_at_utc <= plan.created_at_utc
            ):
                _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
            used.add(ticket.ticket_id)
    if used != {t.ticket_id for t in plan.retry_confirmations}:
        _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)


def _validate_retry(
    ticket: LocalRetryConfirmation, prior: LocalAttempt, plan: LocalPlan, now: datetime
) -> None:
    """New budget requires a matching durable prior cleanup, never just a flag."""
    _utc(now)
    proof = prior.cleanup
    if (
        ticket.prior_attempt_id != prior.attempt_id
        or ticket.plan_id != plan.plan_id
        or ticket.actor_ref != plan.actor_ref
        or ticket.expires_at_utc <= now
        or prior.reserved_at_utc is None
        or prior.state
        not in (
            LocalAttemptState.FAILED,
            LocalAttemptState.TIMED_OUT,
            LocalAttemptState.CANCELLED,
            LocalAttemptState.UNKNOWN,
        )
        or proof is None
        or ticket.cleanup != proof
        or proof.attempt_id != prior.attempt_id
        or proof.active_process_count != 0
        or not proof.containment_verified
        or proof.checked_at_utc < prior.reserved_at_utc
        or proof.checked_at_utc > now
        or proof.remote_effect_unknown
        and not ticket.remote_risk_accepted
    ):
        _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)


def _claim_statement() -> Select[Any]:
    return (
        select(local_job)
        .where(local_job.c.state == LocalJobState.QUEUED.value)
        .order_by(local_job.c.created_at_utc, local_job.c.job_id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )


def _unresolved_statement() -> Select[Any]:
    return (
        select(local_source_attempt.c.attempt_id)
        .where(
            and_(
                local_source_attempt.c.active_slot == 1,
                local_source_attempt.c.state == LocalAttemptState.UNKNOWN.value,
            )
        )
        .limit(1)
    )


def _database_error_code(number: int | None) -> LocalErrorCode:
    if number in (1044, 1045, 1142, 1143, 1227):
        return LocalErrorCode.UNAUTHORIZED
    if number in (1054, 1146, 3819, 4025):
        return LocalErrorCode.SCHEMA_DRIFT
    if number in (1062, 1451, 1452):
        return LocalErrorCode.PLAN_STALE
    return LocalErrorCode.COMMIT_UNKNOWN


def _validate_prechecked_claim(
    job: LocalJob,
    plan: LocalPlan,
    plan_sha256: str,
    coverage_state_sha256: str,
    stored_coverage: str,
    current_coverage: str,
    confirmed_at: datetime | None,
    now: datetime,
) -> None:
    """Bind fresh Worker checks to the exact immutable queued job before allocation."""
    _utc(now)
    _validate_plan(plan)
    if job.cancel_requested:
        _fail(LocalErrorCode.CANCELLED)
    if (
        job.state is not LocalJobState.QUEUED
        or job.stage is not LocalStage.PREFLIGHT
        or job.plan_id != plan.plan_id
        or job.actor_ref != plan.actor_ref
        or job.request != plan.request
        or job.policy != plan.policy
        or plan.plan_sha256 != plan_sha256
        or coverage_state_sha256 != stored_coverage
        or stored_coverage != current_coverage
        or tuple(
            (u.unit_id, u.reuse_key, u.sequence, u.input_receipt, u.prior_attempt_id)
            for u in job.units
        )
        != tuple(
            (u.unit_id, u.reuse_key, u.sequence, u.input_receipt, u.prior_attempt_id)
            for u in plan.units
        )
    ):
        _fail(LocalErrorCode.PLAN_STALE)
    if confirmed_at is None:
        _fail(LocalErrorCode.PLAN_EXPIRED)
    _utc(confirmed_at)
    if (
        not plan.created_at_utc <= confirmed_at < plan.expires_at_utc
        or confirmed_at != job.created_at_utc
        or confirmed_at > now
    ):
        _fail(LocalErrorCode.PLAN_EXPIRED)


def _job_event_id(action: str, job_id: str, owner_token: str = "") -> str:
    return sha256(
        repr(("cardbi.local-queue-hook.v1", action, job_id, owner_token)).encode()
    ).hexdigest()


def _allocation_binding_id(job: LocalJob, plan: LocalPlan, original: str, current: str) -> str:
    """Audit identity binding an actual allocation transaction, not a payload."""
    return sha256(
        repr(
            (
                "cardbi.local-allocation-binding.v1",
                job.job_id,
                job.actor_ref,
                plan.plan_id,
                plan.plan_sha256,
                original,
                current,
                tuple(
                    (
                        u.unit_id,
                        tuple(_reuse_values(u.reuse_key).items()),
                        u.attempt.attempt_id if u.attempt else None,
                        u.input_receipt.receipt_id if u.input_receipt else None,
                    )
                    for u in job.units
                ),
            )
        ).encode()
    ).hexdigest()


def _event_state(state: LocalAttemptState, event: LocalLaunchEvent) -> LocalAttemptState:
    if event.kind is not LocalLaunchKind.CLEANUP and event.cleanup is not None:
        _fail(LocalErrorCode.CLEANUP_UNKNOWN)
    if event.kind is LocalLaunchKind.CONTAINED:
        if state is not LocalAttemptState.LAUNCH_RESERVED or event.process_identity_sha256 is None:
            _fail()
        return LocalAttemptState.CHILD_CONTAINED
    if event.kind is LocalLaunchKind.RESUMED:
        if state is not LocalAttemptState.CHILD_CONTAINED or event.process_identity_sha256 is None:
            _fail()
        return LocalAttemptState.LAUNCHED
    if event.kind is LocalLaunchKind.CLEANUP:
        proof = event.cleanup
        if (
            state is LocalAttemptState.PLANNED
            or proof is None
            or proof.attempt_id != event.attempt_id
            or proof.checked_at_utc > event.occurred_at_utc
        ):
            _fail(LocalErrorCode.CLEANUP_UNKNOWN)
        if proof.active_process_count != 0 or not proof.containment_verified:
            return LocalAttemptState.UNKNOWN
        return state
    _fail()
    raise AssertionError("unreachable")


class MySqlLocalJobRepository:
    def __init__(
        self,
        engine: Engine,
        *,
        max_attempts: int = 3,
        retry_backoff_seconds: float = 0.01,
        sleeper: Callable[[float], None] = sleep,
        published_reader: "LocalSnapshotRepository | None" = None,
    ) -> None:
        if engine.dialect.name != "mysql":
            _fail()
        self.engine = engine
        if type(max_attempts) is not int or not 1 <= max_attempts <= 6:
            raise ValueError("max_attempts must be between 1 and 6")
        if type(retry_backoff_seconds) not in (int, float) or not 0 <= retry_backoff_seconds <= 60:
            raise ValueError("retry_backoff_seconds must be between 0 and 60")
        self._max_attempts = max_attempts
        self._retry_backoff_seconds = float(retry_backoff_seconds)
        self._sleeper = sleeper
        self._published_reader = published_reader

    def _write(
        self, operation: Callable[[Connection], T], recover: Callable[[Connection], T | None]
    ) -> T:
        position = [0]
        token = _mutation_ids.set(([], position))
        try:
            for index in range(self._max_attempts):
                position[0] = 0
                try:
                    return self._write_once(operation, recover)
                except DBAPIError as error:
                    args = getattr(error.orig, "args", ())
                    if not args or args[0] not in (1205, 1213):
                        raise
                    if index + 1 >= self._max_attempts:
                        raise LocalRepositoryError(LocalErrorCode.COMMIT_UNKNOWN) from None
                    # engine.begin has already rolled back and closed the ENTIRE
                    # failed transaction before this bounded backoff/retry.
                    self._sleeper(min(self._retry_backoff_seconds * (index + 1), 60.0))
            raise AssertionError("unreachable")
        finally:
            _mutation_ids.reset(token)

    def _write_once(
        self, operation: Callable[[Connection], T], recover: Callable[[Connection], T | None]
    ) -> T:
        try:
            with self.engine.begin() as connection:
                if (
                    connection.execute(
                        select(local_event.c.event_id)
                        .where(local_event.c.event_id == QUEUE_GATE_ID)
                        .with_for_update()
                    ).first()
                    is None
                ):
                    _fail(LocalErrorCode.SCHEMA_DRIFT)
                return operation(connection)
        except DBAPIError as error:
            arguments = getattr(error.orig, "args", ())
            number = arguments[0] if arguments and type(arguments[0]) is int else None
            if number in (1205, 1213):
                raise
            code = _database_error_code(number)
            if code is not LocalErrorCode.COMMIT_UNKNOWN:
                raise LocalRepositoryError(
                    code, 403 if code is LocalErrorCode.UNAUTHORIZED else 409
                ) from None
            # Context manager rolls the entire transaction back first. A fresh
            # connection queries evidence only, even if commit was acknowledged
            # by the server before the transport failed.
            try:
                with self.engine.connect() as connection:
                    durable = recover(connection)
                    if durable is not None:
                        return durable
            except SQLAlchemyError:
                pass
            raise LocalRepositoryError(LocalErrorCode.COMMIT_UNKNOWN) from None

    def _audit(
        self, connection: Connection, actor: str, action: str, identity: str, now: datetime
    ) -> None:
        connection.execute(
            local_event.insert().values(
                event_id=_new_id(),
                actor_ref=actor,
                action=action,
                object_ref=identity,
                safe_code=None,
                correlation_id=_new_id(),
                occurred_at_utc=now,
            )
        )

    def _coverage(self, connection: Connection, plan: LocalPlan) -> str:
        values = []
        for unit in plan.units:
            row = connection.execute(
                select(local_source_unit.c.generation, local_source_unit.c.active_attempt_id).where(
                    local_source_unit.c.source_unit_id == _source_id(unit.reuse_key.launch_key)
                )
            ).first()
            values.append((_source_id(unit.reuse_key.launch_key), tuple(row) if row else None))
        return sha256(repr(values).encode()).hexdigest()

    def _save_plan_tx(self, connection: Connection, plan: LocalPlan) -> LocalPlan:
        _validate_plan(plan)
        existing = (
            connection.execute(select(local_plan).where(local_plan.c.plan_id == plan.plan_id))
            .mappings()
            .first()
        )
        if existing:
            stored = self._load_plan(connection, plan.plan_id)
            if stored != plan:
                _fail()
            return stored
        now = _now()
        if plan.created_at_utc > now or plan.expires_at_utc <= now:
            _fail(LocalErrorCode.PLAN_EXPIRED)
        validate_report_spec(
            plan.request,
            Principal(plan.actor_ref, ApplicationRole.ADMINISTRATOR, plan.request.institution_ids),
            plan.policy,
            now.astimezone(ZoneInfo("Asia/Shanghai")).date(),
        )
        connection.execute(
            local_plan.insert().values(
                plan_id=plan.plan_id,
                actor_ref=plan.actor_ref,
                request_sha256=plan.request_sha256,
                plan_sha256=plan.plan_sha256,
                coverage_generation=plan.coverage_generation,
                binding_generation=plan.binding_generation,
                artifact_sha256=plan.artifact_sha256,
                capability_sha256=plan.capability_sha256,
                coverage_state_sha256=self._coverage(connection, plan),
                policy_version=plan.policy.version,
                timeout_seconds=plan.policy.timeout_seconds,
                window_start=plan.request.window.start,
                window_end=plan.request.window.end,
                comparison_start=plan.request.comparison_window.start
                if plan.request.comparison_window
                else None,
                comparison_end=plan.request.comparison_window.end
                if plan.request.comparison_window
                else None,
                created_at_utc=plan.created_at_utc,
                expires_at_utc=plan.expires_at_utc,
            )
        )
        for dimension, attr in _FILTERS.items():
            for value in getattr(plan.request.filters, attr):
                connection.execute(
                    local_job_filter.insert().values(
                        plan_id=plan.plan_id,
                        dimension=dimension,
                        institution_id="",
                        value=value,
                    )
                )
        for merchant in plan.request.merchant_keys:
            connection.execute(
                local_job_filter.insert().values(
                    plan_id=plan.plan_id,
                    dimension="merchant",
                    institution_id=merchant.institution_id,
                    value=merchant.merchant_id,
                )
            )
        for unit in plan.units:
            if unit.input_receipt:
                if (
                    self._receipt(connection, unit.input_receipt.input_version_id)
                    != unit.input_receipt
                ):
                    _fail()
            ticket = next(
                (
                    t
                    for t in plan.retry_confirmations
                    if t.prior_attempt_id == unit.prior_attempt_id
                ),
                None,
            )
            connection.execute(
                local_job_unit.insert().values(
                    unit_id=unit.unit_id,
                    plan_id=plan.plan_id,
                    sequence=unit.sequence,
                    **_reuse_values(unit.reuse_key),
                    input_version_id=unit.input_receipt.input_version_id
                    if unit.input_receipt
                    else None,
                    prior_attempt_id=unit.prior_attempt_id,
                    **_ticket_values(ticket),
                )
            )
        self._audit(connection, plan.actor_ref, "plan_saved", plan.plan_id, now)
        return plan

    def save_plan(self, plan: LocalPlan) -> LocalPlan:
        _validate_plan(plan)

        def operation(connection: Connection) -> LocalPlan:
            return self._save_plan_tx(connection, plan)

        def recover(connection: Connection) -> LocalPlan | None:
            if connection.execute(
                select(local_plan.c.plan_id).where(local_plan.c.plan_id == plan.plan_id)
            ).first():
                stored = self._load_plan(connection, plan.plan_id)
                return stored if stored == plan else None
            return None

        return self._write(operation, recover)

    def _request(self, connection: Connection, row: Mapping[Any, Any]) -> LocalReportSpec:
        values = (
            connection.execute(
                select(local_job_filter)
                .where(local_job_filter.c.plan_id == row["plan_id"])
                .order_by(
                    local_job_filter.c.dimension,
                    local_job_filter.c.institution_id,
                    local_job_filter.c.value,
                )
            )
            .mappings()
            .all()
        )
        window = DateWindow(row["window_start"], row["window_end"])
        selected = {
            attr: tuple(v["value"] for v in values if v["dimension"] == dimension)
            for dimension, attr in _FILTERS.items()
        }
        filters = ReportFilters(window=window, merchant_ids=(), transaction_types=(), **selected)
        comparison = (
            DateWindow(row["comparison_start"], row["comparison_end"])
            if row["comparison_start"]
            else None
        )
        return LocalReportSpec(
            window,
            comparison,
            filters.institution_ids,
            filters,
            tuple(
                LocalMerchantKey(v["institution_id"], v["value"])
                for v in values
                if v["dimension"] == "merchant"
            ),
        )

    def _receipt(self, connection: Connection, identity: str) -> LocalInputReceipt:
        row = (
            connection.execute(
                select(local_input_version).where(
                    local_input_version.c.input_version_id == identity
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            _fail()
        assert row is not None
        return LocalInputReceipt(
            row["receipt_id"],
            row["input_version_id"],
            row["attempt_id"],
            _reuse(row),
            row["raw_sha256"],
            row["accepted_content_sha256"],
            row["member_sha256"],
            row["committed_at_utc"],
            row["raw_count"],
            row["accepted_count"],
            row["duplicate_count"],
        )

    def _attempt(self, connection: Connection, identity: str) -> LocalAttempt:
        row = (
            connection.execute(
                select(local_source_attempt).where(local_source_attempt.c.attempt_id == identity)
            )
            .mappings()
            .one()
        )
        return LocalAttempt(
            identity,
            row["job_id"],
            _reuse(row),
            row["ordinal"],
            LocalAttemptState(row["state"]),
            row["timeout_seconds"],
            row["confirmed_by"],
            row["confirmed_at_utc"],
            row["prior_attempt_id"],
            _ticket(row, row["retry_plan_id"]) if row["retry_ticket_id"] else None,
            row["reserved_at_utc"],
            _cleanup(row, identity),
        )

    def _units(
        self, connection: Connection, plan_id: str, *, planned: bool = False
    ) -> tuple[LocalUnit, ...]:
        rows = (
            connection.execute(
                select(local_job_unit)
                .where(local_job_unit.c.plan_id == plan_id)
                .order_by(local_job_unit.c.sequence)
            )
            .mappings()
            .all()
        )
        result = []
        for row in rows:
            input_id = row["input_version_id"]
            if not planned and input_id is None and row["attempt_id"]:
                input_id = connection.execute(
                    select(local_input_version.c.input_version_id).where(
                        local_input_version.c.attempt_id == row["attempt_id"]
                    )
                ).scalar_one_or_none()
            result.append(
                LocalUnit(
                    row["unit_id"],
                    _reuse(row),
                    row["sequence"],
                    self._receipt(connection, input_id) if input_id else None,
                    self._attempt(connection, row["attempt_id"])
                    if row["attempt_id"] and not planned
                    else None,
                    row["prior_attempt_id"],
                )
            )
        return tuple(result)

    def _load_plan(self, connection: Connection, identity: str) -> LocalPlan:
        row = (
            connection.execute(select(local_plan).where(local_plan.c.plan_id == identity))
            .mappings()
            .first()
        )
        if row is None:
            _fail()
        assert row is not None
        rows = (
            connection.execute(
                select(local_job_unit)
                .where(local_job_unit.c.plan_id == identity)
                .order_by(local_job_unit.c.sequence)
            )
            .mappings()
            .all()
        )
        return LocalPlan(
            identity,
            row["actor_ref"],
            self._request(connection, row),
            row["request_sha256"],
            row["coverage_generation"],
            row["binding_generation"],
            row["artifact_sha256"],
            row["capability_sha256"],
            _stored_policy(row["policy_version"], row["timeout_seconds"]),
            self._units(connection, identity, planned=True),
            row["created_at_utc"],
            row["expires_at_utc"],
            row["plan_sha256"],
            tuple(ticket for value in rows if (ticket := _ticket(value, identity)) is not None),
        )

    def _job(self, connection: Connection, identity: str) -> LocalJob:
        row = (
            connection.execute(select(local_job).where(local_job.c.job_id == identity))
            .mappings()
            .first()
        )
        if row is None:
            _fail(LocalErrorCode.UNAUTHORIZED, 404)
        assert row is not None
        plan = self._load_plan(connection, row["plan_id"])
        return LocalJob(
            identity,
            plan.plan_id,
            row["actor_ref"],
            plan.request,
            plan.policy,
            LocalJobState(row["state"]),
            LocalStage(row["stage"]),
            self._units(connection, plan.plan_id),
            row["created_at_utc"],
            row["cancel_requested"],
            row["owner_token"],
            row["worker_id"],
            row["fencing_token"],
            row["lease_expires_at_utc"],
            LocalErrorCode(row["safe_error"]) if row["safe_error"] else None,
            row["snapshot_id"],
            row["publication_receipt_id"],
        )

    def _authorize(
        self, job: LocalJob | LocalPlan, actor: Principal, *, write: bool = True
    ) -> None:
        if (
            not isinstance(actor, Principal)
            or actor.actor_ref != job.actor_ref
            or not set(job.request.institution_ids) <= set(actor.institution_ids)
            or write
            and actor.role is not ApplicationRole.ADMINISTRATOR
        ):
            _fail(LocalErrorCode.UNAUTHORIZED, 403)

    def confirm_plan(
        self, plan_id: str, digest: str, actor: Principal, idempotency_key: str
    ) -> LocalJob:
        key = sha256(_identity(idempotency_key).encode()).hexdigest()
        return self._write(
            lambda connection: self._confirm_plan_tx(connection, plan_id, digest, actor, key),
            lambda connection: self._confirmed_plan_tx(connection, plan_id, digest, actor, key),
        )

    def _confirmed_plan_tx(
        self, connection: Connection, plan_id: str, digest: str, actor: Principal, key: str
    ) -> LocalJob | None:
        row = connection.execute(
            select(local_job.c.job_id, local_job.c.plan_id).where(
                and_(
                    local_job.c.actor_ref == actor.actor_ref,
                    local_job.c.idempotency_key_sha256 == key,
                )
            )
        ).first()
        if row is None:
            return None
        job = self._job(connection, row.job_id)
        self._authorize(job, actor)
        plan = self._load_plan(connection, plan_id)
        if row.plan_id != plan_id or plan.plan_sha256 != digest:
            _fail()
        return job

    def _confirm_plan_tx(
        self,
        connection: Connection,
        plan_id: str,
        digest: str,
        actor: Principal,
        key: str,
        *,
        guard: Callable[[Connection, LocalPlan, LocalJob | None], datetime] | None = None,
    ) -> LocalJob:
        """Caller owns the existing queue-gated transaction; guard precedes new budget.

        Manual confirmation uses the original clock/checks. Collection supplies a
        fresh locked consent/authority/health guard and links its job in this TX.
        """
        prior = self._confirmed_plan_tx(connection, plan_id, digest, actor, key)
        if prior is not None:
            if guard is not None:
                guard(connection, self._load_plan(connection, plan_id), prior)
            return prior
        plan = self._load_plan(connection, plan_id)
        self._authorize(plan, actor)
        now = _now() if guard is None else guard(connection, plan, None)
        if digest != plan.plan_sha256:
            _fail()
        if now >= plan.expires_at_utc:
            _fail(LocalErrorCode.PLAN_EXPIRED)
        validate_report_spec(
            plan.request, actor, plan.policy, now.astimezone(ZoneInfo("Asia/Shanghai")).date()
        )
        frozen = (
            connection.execute(select(local_plan).where(local_plan.c.plan_id == plan_id))
            .mappings()
            .one()
        )
        if frozen["confirmed_at_utc"] is not None or frozen[
            "coverage_state_sha256"
        ] != self._coverage(connection, plan):
            _fail()
        queued = connection.execute(
            select(local_job.c.job_id).where(local_job.c.state == "queued")
        ).all()
        if len(queued) >= plan.policy.queue_limit:
            _fail(LocalErrorCode.LIMIT_EXCEEDED)
        if guard is not None:
            # Coverage/queue reads can block. Refresh the collection guard at
            # the NEW-job decision, not just before those earlier SQL reads.
            now = guard(connection, plan, None)
        job_id = _new_id()
        connection.execute(
            local_job.insert().values(
                job_id=job_id,
                plan_id=plan_id,
                actor_ref=actor.actor_ref,
                idempotency_key_sha256=key,
                state="queued",
                stage="preflight",
                cancel_requested=False,
                fencing_token=0,
                created_at_utc=now,
            )
        )
        for unit in plan.units:
            attempt_id = None
            if unit.input_receipt:
                if (
                    self._receipt(connection, unit.input_receipt.input_version_id)
                    != unit.input_receipt
                ):
                    _fail()
            else:
                self._check_unit_history(connection, plan, unit, now)
            connection.execute(
                local_job_unit.update()
                .where(local_job_unit.c.unit_id == unit.unit_id)
                .values(
                    job_id=job_id,
                    attempt_id=attempt_id,
                    confirmed_retry_ticket_id=next(
                        (
                            ticket.ticket_id
                            for ticket in plan.retry_confirmations
                            if ticket.prior_attempt_id == unit.prior_attempt_id
                        ),
                        None,
                    ),
                )
            )
        connection.execute(
            local_plan.update().where(local_plan.c.plan_id == plan_id).values(confirmed_at_utc=now)
        )
        connection.execute(
            local_job_filter.update()
            .where(local_job_filter.c.plan_id == plan_id)
            .values(job_id=job_id)
        )
        self._audit(connection, actor.actor_ref, "job_confirmed", job_id, now)
        return self._job(connection, job_id)

    def _check_unit_history(
        self,
        connection: Connection,
        plan: LocalPlan,
        unit: LocalUnit,
        now: datetime,
        *,
        lock: bool = False,
    ) -> tuple[Mapping[Any, Any] | None, int]:
        source_id = _source_id(unit.reuse_key.launch_key)
        statement = select(local_source_unit).where(local_source_unit.c.source_unit_id == source_id)
        source = (
            connection.execute(statement.with_for_update() if lock else statement)
            .mappings()
            .first()
        )
        ordinal = 1
        ticket = next(
            (t for t in plan.retry_confirmations if t.prior_attempt_id == unit.prior_attempt_id),
            None,
        )
        if source is not None:
            if source["active_attempt_id"] is not None:
                _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
            last = (
                connection.execute(
                    select(local_source_attempt)
                    .where(local_source_attempt.c.source_unit_id == source_id)
                    .order_by(local_source_attempt.c.ordinal.desc())
                    .limit(1)
                )
                .mappings()
                .first()
            )
            if last:
                ordinal = last["ordinal"] + 1
                if last["reserved_at_utc"] is not None:
                    if ticket is None:
                        _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
                    self_prior = self._attempt(connection, last["attempt_id"])
                    _validate_retry(ticket, self_prior, plan, now)
                    if not self._closing_proof_valid(connection, self_prior):
                        _fail(LocalErrorCode.CLEANUP_UNKNOWN)
                elif ticket is not None:
                    _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
                # Successful extraction/input can only be reused, never refreshed.
                if last["state"] in ("extracted", "validated"):
                    _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
        else:
            if ticket is not None or unit.prior_attempt_id:
                _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
            key = unit.reuse_key.launch_key
            if (
                key.institution_id == "100570000001"
                and key.business_date.isoformat() == "2026-08-09"
            ):
                _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
        return source, ordinal

    def _allocate_attempt(
        self, connection: Connection, plan: LocalPlan, unit: LocalUnit, job_id: str, now: datetime
    ) -> str:
        source_id = _source_id(unit.reuse_key.launch_key)
        source, ordinal = self._check_unit_history(connection, plan, unit, now, lock=True)
        ticket = next(
            (t for t in plan.retry_confirmations if t.prior_attempt_id == unit.prior_attempt_id),
            None,
        )
        consumed = connection.execute(
            select(local_job_unit.c.confirmed_retry_ticket_id).where(
                and_(local_job_unit.c.unit_id == unit.unit_id, local_job_unit.c.job_id == job_id)
            )
        ).scalar_one()
        if consumed != (ticket.ticket_id if ticket else None):
            _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
        if source is None:
            key = unit.reuse_key.launch_key
            connection.execute(
                local_source_unit.insert().values(
                    source_unit_id=source_id,
                    mode=key.mode.value,
                    source=key.source,
                    institution_id=key.institution_id,
                    business_date=key.business_date,
                    generation=0,
                )
            )
        if (
            ticket
            and connection.execute(
                select(local_source_attempt.c.attempt_id).where(
                    local_source_attempt.c.retry_ticket_id == ticket.ticket_id
                )
            ).first()
        ):
            _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
        attempt_id = _new_id()
        connection.execute(
            local_source_attempt.insert().values(
                attempt_id=attempt_id,
                source_unit_id=source_id,
                job_id=job_id,
                ordinal=ordinal,
                active_slot=1,
                **_reuse_values(unit.reuse_key),
                state="planned",
                timeout_seconds=plan.policy.timeout_seconds,
                confirmed_by=plan.actor_ref,
                confirmed_at_utc=connection.execute(
                    select(local_plan.c.confirmed_at_utc).where(
                        local_plan.c.plan_id == plan.plan_id
                    )
                ).scalar_one(),
                prior_attempt_id=unit.prior_attempt_id,
                retry_plan_id=plan.plan_id if ticket else None,
                **_ticket_values(ticket),
            )
        )
        connection.execute(
            local_source_unit.update()
            .where(local_source_unit.c.source_unit_id == source_id)
            .values(active_attempt_id=attempt_id, generation=local_source_unit.c.generation + 1)
        )
        return attempt_id

    def inspect_job(self, job_id: str, actor: Principal) -> LocalJob:
        with self.engine.connect() as connection:
            job = self._job(connection, job_id)
            self._authorize(job, actor, write=False)
            return job

    def reject_queued_preflight(
        self, job_id: str, actor: Principal, plan_sha256: str, error: LocalErrorCode, now: datetime
    ) -> LocalJob:
        def operation(connection: Connection) -> LocalJob:
            self._authorize(self._job(connection, job_id), actor)
            return self._reject_queued_preflight_tx(
                connection, job_id, actor.actor_ref, plan_sha256, error, now
            )

        def readback(connection: Connection) -> LocalJob | None:
            self._authorize(self._job(connection, job_id), actor)
            return self._rejected_queued_preflight_readback_tx(
                connection, job_id, actor.actor_ref, plan_sha256, error, now
            )

        return self._write(operation, readback)

    def _rejected_queued_preflight_readback_tx(
        self,
        connection: Connection,
        job_id: str,
        actor_ref: str,
        plan_sha256: str,
        error: LocalErrorCode,
        now: datetime,
    ) -> LocalJob | None:
        # Private trusted caller only: B checks current unavailable authority;
        # the public wrapper independently authorizes a real Principal.
        allowed = {
            LocalErrorCode.PLAN_STALE,
            LocalErrorCode.PLAN_EXPIRED,
            LocalErrorCode.UNAUTHORIZED,
            LocalErrorCode.FORMAL_COLLECTION_DISABLED,
            LocalErrorCode.DIMENSIONS_NOT_READY,
            LocalErrorCode.SOURCE_INCOMPLETE,
            LocalErrorCode.QUALITY_FAILED,
            LocalErrorCode.RETRY_CONFIRMATION_REQUIRED,
            LocalErrorCode.LIMIT_EXCEEDED,
        }
        _utc(now)
        if not isinstance(error, LocalErrorCode) or error not in allowed:
            _fail()
        _identity(actor_ref)
        job = self._job(connection, job_id)
        if job.actor_ref != actor_ref:
            _fail(LocalErrorCode.UNAUTHORIZED, 403)
        plan = self._load_plan(connection, job.plan_id)
        if (
            plan.plan_id != job.plan_id
            or plan.actor_ref != actor_ref
            or plan.plan_sha256 != plan_sha256
            or job.request != plan.request
            or job.policy != plan.policy
            or tuple(
                (u.unit_id, u.reuse_key, u.sequence, u.input_receipt, u.prior_attempt_id)
                for u in job.units
            )
            != tuple(
                (u.unit_id, u.reuse_key, u.sequence, u.input_receipt, u.prior_attempt_id)
                for u in plan.units
            )
            or now < job.created_at_utc
        ):
            _fail()
        if job.state in (LocalJobState.SUCCEEDED, LocalJobState.CANCELLED):
            return job  # Never replace a completed outcome with a rejection.
        identity = _job_event_id("preflight_rejected", job_id)
        event = (
            connection.execute(select(local_event).where(local_event.c.event_id == identity))
            .mappings()
            .first()
        )
        if event is None:
            return None
        if (
            event["action"] != "preflight_rejected"
            or event["object_ref"] != job_id
            or event["actor_ref"] != actor_ref
            or event["correlation_id"] != job_id
            or event["safe_code"] != error.value
            or not job.created_at_utc <= event["occurred_at_utc"] <= now
            or job.state is not LocalJobState.FAILED
            or job.safe_error is not error
            or job.stage is not LocalStage.PREFLIGHT
            or any(
                unit.attempt is not None
                and (
                    unit.attempt.job_id != job.job_id
                    or unit.attempt.reuse_key != unit.reuse_key
                    or unit.attempt.state is not LocalAttemptState.CANCELLED
                    or unit.attempt.reserved_at_utc is not None
                    or unit.attempt.cleanup is not None
                )
                for unit in job.units
            )
        ):
            _fail()
        return job

    def _reject_queued_preflight_tx(
        self,
        connection: Connection,
        job_id: str,
        actor_ref: str,
        plan_sha256: str,
        error: LocalErrorCode,
        now: datetime,
    ) -> LocalJob:
        previous = self._rejected_queued_preflight_readback_tx(
            connection, job_id, actor_ref, plan_sha256, error, now
        )
        if previous is not None:
            return previous
        job = self._job(connection, job_id)
        if job.cancel_requested:
            _fail(LocalErrorCode.CANCELLED)
        if job.state is not LocalJobState.QUEUED or job.stage is not LocalStage.PREFLIGHT:
            _fail(LocalErrorCode.LEASE_LOST)
        if any(u.attempt for u in job.units):
            plan = self._load_plan(connection, job.plan_id)
            original = connection.execute(
                select(local_plan.c.coverage_state_sha256).where(
                    local_plan.c.plan_id == plan.plan_id
                )
            ).scalar_one()
            self._verified_unreserved_allocation_tx(connection, job, plan, original, now)
            self._finish_attempts(connection, job, LocalJobState.FAILED, error)
        connection.execute(
            local_job.update()
            .where(local_job.c.job_id == job_id)
            .values(
                state="failed",
                safe_error=error.value,
            )
        )
        connection.execute(
            local_event.insert().values(
                event_id=_job_event_id("preflight_rejected", job_id),
                actor_ref=actor_ref,
                action="preflight_rejected",
                object_ref=job_id,
                safe_code=error.value,
                correlation_id=job_id,
                occurred_at_utc=now,
            )
        )
        return self._job(connection, job_id)

    def _offline_claim_readback_tx(
        self,
        connection: Connection,
        job_id: str,
        actor: Principal,
        worker_id: str,
        owner_token: str,
        fencing_token: int,
        now: datetime,
    ) -> LocalJob | None:
        job = self._job(connection, job_id)
        self._authorize(job, actor)
        if not _claim_identity_matches(job, job_id, owner_token, fencing_token, worker_id, now):
            return None
        row = (
            connection.execute(
                select(local_event).where(
                    local_event.c.event_id == _job_event_id("offline_claimed", job_id, owner_token)
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        if (
            row["action"] != "offline_claimed"
            or row["object_ref"] != job_id
            or row["actor_ref"] != worker_id
            or row["correlation_id"] != job_id
            or row["safe_code"] is not None
            or not job.created_at_utc <= row["occurred_at_utc"] <= now
        ):
            _fail(LocalErrorCode.LEASE_LOST)
        return job

    def _claim_offline_tx(
        self,
        connection: Connection,
        job_id: str,
        actor: Principal,
        worker_id: str,
        owner_token: str,
        now: datetime,
    ) -> LocalJob:
        _utc(now)
        _identity(worker_id)
        _identity(owner_token)
        job = self._job(connection, job_id)
        self._authorize(job, actor)
        previous = self._offline_claim_readback_tx(
            connection, job_id, actor, worker_id, owner_token, job.fencing_token, now
        )
        if previous is not None:
            return previous
        if (
            now < job.created_at_utc
            or job.cancel_requested
            or job.state in (LocalJobState.SUCCEEDED, LocalJobState.CANCELLED)
            or job.owner_token == owner_token
            or job.state is LocalJobState.RUNNING
            and job.lease_expires_at_utc is not None
            and job.lease_expires_at_utc > now
        ):
            _fail(LocalErrorCode.LEASE_LOST)
        other = connection.execute(
            select(local_job.c.job_id)
            .where(
                local_job.c.job_id != job_id,
                local_job.c.state == "running",
                local_job.c.lease_expires_at_utc > now,
            )
            .with_for_update()
        ).first()
        if other is not None:
            _fail(LocalErrorCode.LEASE_LOST)
        if not job.units:
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)
        for unit in job.units:
            if unit.input_receipt is not None:
                if unit.input_receipt.reuse_key != unit.reuse_key:
                    _fail(LocalErrorCode.PLAN_STALE)
                continue
            attempt = unit.attempt
            if attempt is None or attempt.job_id != job_id or attempt.reuse_key != unit.reuse_key:
                _fail(LocalErrorCode.SOURCE_INCOMPLETE)
            if attempt.state not in (LocalAttemptState.LAUNCHED, LocalAttemptState.EXTRACTED):
                _fail(LocalErrorCode.SOURCE_INCOMPLETE)
            if not self._closing_proof_valid(connection, attempt):
                _fail(LocalErrorCode.CLEANUP_UNKNOWN)
        connection.execute(
            local_job.update()
            .where(local_job.c.job_id == job_id)
            .values(
                state="running",
                owner_token=owner_token,
                worker_id=worker_id,
                fencing_token=job.fencing_token + 1,
                lease_expires_at_utc=now + timedelta(seconds=job.policy.lease_seconds),
            )
        )
        connection.execute(
            local_event.insert().values(
                event_id=_job_event_id("offline_claimed", job_id, owner_token),
                actor_ref=worker_id,
                action="offline_claimed",
                object_ref=job_id,
                safe_code=None,
                correlation_id=job_id,
                occurred_at_utc=now,
            )
        )
        return self._job(connection, job_id)

    def _build_started_tx(self, connection: Connection, job_id: str) -> datetime | None:
        job = self._job(connection, job_id)
        row = (
            connection.execute(
                select(local_event).where(
                    local_event.c.event_id == _job_event_id("report_build_started", job_id)
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        if (
            row["action"] != "report_build_started"
            or row["object_ref"] != job_id
            or row["actor_ref"] != job.actor_ref
            or row["correlation_id"] != job_id
            or row["safe_code"] is not None
            or row["occurred_at_utc"] < job.created_at_utc
        ):
            _fail(LocalErrorCode.SCHEMA_DRIFT)
        _utc(row["occurred_at_utc"])
        return cast(datetime, row["occurred_at_utc"])

    def _begin_build_tx(
        self,
        connection: Connection,
        job_id: str,
        owner_token: str,
        fencing_token: int,
        now: datetime,
    ) -> datetime:
        job = self._owned(connection, job_id, owner_token, now)
        if job.fencing_token != fencing_token or job.cancel_requested:
            _fail(LocalErrorCode.LEASE_LOST)
        existing = self._build_started_tx(connection, job_id)
        if existing is not None:
            if existing > now:
                _fail(LocalErrorCode.LEASE_LOST)
            return existing
        if job.stage is not LocalStage.BUILDING:
            _fail(LocalErrorCode.PLAN_STALE)
        connection.execute(
            local_event.insert().values(
                event_id=_job_event_id("report_build_started", job_id),
                actor_ref=job.actor_ref,
                action="report_build_started",
                object_ref=job_id,
                safe_code=None,
                correlation_id=job_id,
                occurred_at_utc=now,
            )
        )
        return now

    def _owned(
        self, connection: Connection, job_id: str, owner_token: str, now: datetime
    ) -> LocalJob:
        _utc(now)
        job = self._job(connection, job_id)
        if (
            job.state is not LocalJobState.RUNNING
            or job.owner_token != owner_token
            or not owner_token
            or now < job.created_at_utc
            or job.lease_expires_at_utc is None
            or job.lease_expires_at_utc <= now
        ):
            _fail(LocalErrorCode.LEASE_LOST)
        return job

    def _last_process_at(self, connection: Connection, attempt: LocalAttempt) -> datetime:
        latest = connection.execute(
            select(func.max(local_launch_event.c.occurred_at_utc)).where(
                and_(
                    local_launch_event.c.attempt_id == attempt.attempt_id,
                    local_launch_event.c.kind.in_(("reserved", "contained", "resumed")),
                )
            )
        ).scalar_one_or_none()
        return latest or attempt.reserved_at_utc or attempt.confirmed_at_utc

    def _proof_audit_id(self, attempt_id: str, proof: LocalCleanupProof) -> str:
        values = (
            attempt_id,
            proof.checked_at_utc.isoformat(),
            proof.active_process_count,
            proof.containment_verified,
            proof.remote_effect_unknown,
            proof.evidence_sha256,
        )
        return sha256(repr(values).encode()).hexdigest()

    def _closing_proof_valid(self, connection: Connection, attempt: LocalAttempt) -> bool:
        proof = attempt.cleanup
        if proof is None:
            return False
        try:
            _validate_closing_proof(
                attempt.attempt_id, proof, self._last_process_at(connection, attempt), _now()
            )
        except LocalRepositoryError:
            return False
        row = (
            connection.execute(
                select(local_launch_event).where(
                    and_(
                        local_launch_event.c.attempt_id == attempt.attempt_id,
                        local_launch_event.c.kind == "cleanup",
                    )
                )
            )
            .mappings()
            .first()
        )
        if row is not None and _cleanup(row, attempt.attempt_id) == proof:
            return True
        return (
            connection.execute(
                select(local_event.c.event_id).where(
                    and_(
                        local_event.c.event_id == self._proof_audit_id(attempt.attempt_id, proof),
                        local_event.c.action == "attempt_reconciled",
                    )
                )
            ).first()
            is not None
        )

    def _reconciled_attempt_tx(
        self, connection: Connection, attempt_id: str, proof: LocalCleanupProof, actor: Principal
    ) -> LocalAttempt | None:
        if not isinstance(proof, LocalCleanupProof) or proof.attempt_id != attempt_id:
            _fail(LocalErrorCode.CLEANUP_UNKNOWN)
        audit_id = self._proof_audit_id(attempt_id, proof)
        attempt = self._attempt(connection, attempt_id)
        job = self._job(connection, attempt.job_id)
        self._authorize(job, actor)
        if not any(
            unit.attempt is not None
            and unit.attempt.attempt_id == attempt_id
            and unit.reuse_key == attempt.reuse_key
            for unit in job.units
        ):
            _fail(LocalErrorCode.UNAUTHORIZED, 403)
        if connection.execute(
            select(local_event.c.event_id).where(
                and_(
                    local_event.c.event_id == audit_id,
                    local_event.c.action == "attempt_reconciled",
                )
            )
        ).first():
            if attempt.cleanup != proof:
                _fail(LocalErrorCode.CLEANUP_UNKNOWN)
            return attempt
        return None

    def _reconcile_attempt_tx(
        self, connection: Connection, attempt_id: str, proof: LocalCleanupProof, actor: Principal
    ) -> LocalAttempt:
        if not isinstance(proof, LocalCleanupProof) or proof.attempt_id != attempt_id:
            _fail(LocalErrorCode.CLEANUP_UNKNOWN)
        audit_id = self._proof_audit_id(attempt_id, proof)
        existing = self._reconciled_attempt_tx(connection, attempt_id, proof, actor)
        if existing is not None:
            return existing
        attempt = self._attempt(connection, attempt_id)
        job = self._job(connection, attempt.job_id)
        now = _now()
        _validate_reconciliation(
            job, attempt, proof, actor, self._last_process_at(connection, attempt), now
        )
        if (
            attempt.cleanup is not None
            and attempt.cleanup.active_process_count == 0
            and attempt.cleanup.containment_verified
            and attempt.cleanup != proof
        ):
            _fail(LocalErrorCode.CLEANUP_UNKNOWN)
        source_id = _source_id(attempt.reuse_key.launch_key)
        source = (
            connection.execute(
                select(local_source_unit)
                .where(local_source_unit.c.source_unit_id == source_id)
                .with_for_update()
            )
            .mappings()
            .one()
        )
        if source["active_attempt_id"] != attempt_id:
            _fail(LocalErrorCode.LEASE_LOST)
        previous = (
            connection.execute(
                select(local_launch_event).where(
                    and_(
                        local_launch_event.c.attempt_id == attempt_id,
                        local_launch_event.c.kind == "cleanup",
                    )
                )
            )
            .mappings()
            .first()
        )
        if (
            previous is not None
            and proof != _cleanup(previous, attempt_id)
            and proof.checked_at_utc <= previous["occurred_at_utc"]
        ):
            _fail(LocalErrorCode.CLEANUP_UNKNOWN)
        if job.state is LocalJobState.RUNNING:
            connection.execute(
                local_job.update()
                .where(local_job.c.job_id == job.job_id)
                .values(
                    state="unknown",
                    owner_token=None,
                    worker_id=None,
                    lease_expires_at_utc=None,
                    safe_error="LEASE_LOST",
                )
            )
            self._finish_attempts(connection, job, LocalJobState.UNKNOWN, LocalErrorCode.LEASE_LOST)
        if previous is None:
            connection.execute(
                local_launch_event.insert().values(
                    event_id=_new_id(),
                    attempt_id=attempt_id,
                    kind="cleanup",
                    occurred_at_utc=proof.checked_at_utc,
                    evidence_sha256=proof.evidence_sha256,
                    **_cleanup_values(proof),
                )
            )
        # Any earlier inconclusive cleanup remains immutable in launch_event;
        # the final proof is sealed here and identified by an immutable audit.
        connection.execute(
            local_source_attempt.update()
            .where(local_source_attempt.c.attempt_id == attempt_id)
            .values(state="unknown", active_slot=None, **_cleanup_values(proof))
        )
        connection.execute(
            local_source_unit.update()
            .where(
                and_(
                    local_source_unit.c.source_unit_id == source_id,
                    local_source_unit.c.active_attempt_id == attempt_id,
                )
            )
            .values(active_attempt_id=None, generation=local_source_unit.c.generation + 1)
        )
        connection.execute(
            local_event.insert().values(
                event_id=audit_id,
                actor_ref=actor.actor_ref,
                action="attempt_reconciled",
                object_ref=attempt_id,
                safe_code=None,
                correlation_id=proof.evidence_sha256,
                occurred_at_utc=now,
            )
        )
        return self._attempt(connection, attempt_id)

    def reconcile_attempt(
        self, attempt_id: str, proof: LocalCleanupProof, actor: Principal
    ) -> LocalAttempt:
        if not isinstance(proof, LocalCleanupProof) or proof.attempt_id != attempt_id:
            _fail(LocalErrorCode.CLEANUP_UNKNOWN)
        return self._write(
            lambda connection: self._reconcile_attempt_tx(connection, attempt_id, proof, actor),
            lambda connection: self._reconciled_attempt_tx(connection, attempt_id, proof, actor),
        )

    def _finish_attempts(
        self,
        connection: Connection,
        job: LocalJob,
        state: LocalJobState,
        error: LocalErrorCode | None,
    ) -> None:
        for unit in job.units:
            attempt = unit.attempt
            if attempt is None or attempt.state is LocalAttemptState.VALIDATED:
                continue
            target = LocalAttemptState.CANCELLED
            if attempt.reserved_at_utc is not None:
                proof = attempt.cleanup
                if proof is None or not self._closing_proof_valid(connection, attempt):
                    target = LocalAttemptState.UNKNOWN
                elif state is LocalJobState.UNKNOWN:
                    target = LocalAttemptState.UNKNOWN
                elif error is LocalErrorCode.TIMEOUT:
                    target = LocalAttemptState.TIMED_OUT
                elif state is LocalJobState.CANCELLED:
                    target = LocalAttemptState.CANCELLED
                else:
                    target = LocalAttemptState.FAILED
            locked = target is LocalAttemptState.UNKNOWN
            connection.execute(
                local_source_attempt.update()
                .where(local_source_attempt.c.attempt_id == attempt.attempt_id)
                .values(
                    state=target.value,
                    active_slot=1 if locked else None,
                    safe_error=error.value if error else None,
                )
            )
            connection.execute(
                local_source_unit.update()
                .where(
                    local_source_unit.c.source_unit_id == _source_id(attempt.reuse_key.launch_key)
                )
                .values(
                    active_attempt_id=attempt.attempt_id if locked else None,
                    generation=local_source_unit.c.generation + 1,
                )
            )

    def claim(self, worker_id: str, now: datetime) -> LocalJob | None:
        return self._claim_with_precheck(worker_id, now, None, None, None)

    @staticmethod
    def _entirely_unreserved(job: LocalJob) -> bool:
        return bool(job.units) and all(
            unit.attempt is None
            or (
                unit.attempt.job_id == job.job_id
                and unit.attempt.reuse_key == unit.reuse_key
                and unit.attempt.state is LocalAttemptState.PLANNED
                and unit.attempt.reserved_at_utc is None
                and unit.attempt.cleanup is None
            )
            for unit in job.units
        )

    def _maintain_expired_owners_tx(
        self,
        connection: Connection,
        now: datetime,
        effects: list[LocalJob],
    ) -> tuple[bool, bool]:
        _utc(now)
        limit = LocalPolicy().queue_limit
        running = (
            connection.execute(
                select(local_job.c.job_id)
                .where(local_job.c.state == "running")
                .order_by(local_job.c.job_id)
                .limit(limit + 1)
                .with_for_update()
            )
            .scalars()
            .all()
        )
        if len(running) > limit:
            _fail(LocalErrorCode.LIMIT_EXCEEDED)
        queued = (
            connection.execute(
                select(local_job.c.job_id).where(local_job.c.state == "queued").limit(limit + 1)
            )
            .scalars()
            .all()
        )
        if len(queued) > limit:
            _fail(LocalErrorCode.LIMIT_EXCEEDED)
        queued_count, live = len(queued), False
        for identity in running:
            job = self._job(connection, identity)
            if job.lease_expires_at_utc is not None and job.lease_expires_at_utc > now:
                live = True
                continue
            if now < job.created_at_utc:
                _fail(LocalErrorCode.LEASE_LOST)
            published = self._publication_for_job(connection, job)
            reserved = any(u.attempt and u.attempt.reserved_at_utc is not None for u in job.units)
            safe = self._entirely_unreserved(job)
            if safe and any(u.attempt for u in job.units) and not reserved and published is None:
                plan = self._load_plan(connection, job.plan_id)
                original = connection.execute(
                    select(local_plan.c.coverage_state_sha256).where(
                        local_plan.c.plan_id == plan.plan_id
                    )
                ).scalar_one()
                try:
                    self._verified_unreserved_allocation_tx(connection, job, plan, original, now)
                except LocalRepositoryError:
                    safe = False
            state = (
                LocalJobState.SUCCEEDED
                if published is not None
                else LocalJobState.UNKNOWN
                if reserved or not safe
                else LocalJobState.CANCELLED
                if job.cancel_requested
                else LocalJobState.QUEUED
            )
            if state is LocalJobState.QUEUED:
                queued_count += 1
                if queued_count > limit:
                    _fail(LocalErrorCode.LIMIT_EXCEEDED)
            values: dict[str, Any] = dict(
                state=state.value,
                owner_token=None,
                worker_id=None,
                lease_expires_at_utc=None,
                safe_error=LocalErrorCode.LEASE_LOST.value
                if state is LocalJobState.UNKNOWN
                else None,
            )
            if state is LocalJobState.QUEUED:
                values["stage"] = LocalStage.PREFLIGHT.value
            if published is not None:
                values.update(
                    stage=LocalStage.PUBLISHING.value,
                    snapshot_id=published["snapshot_id"],
                    publication_receipt_id=published["publication_receipt_id"],
                )
            connection.execute(
                local_job.update()
                .where(
                    local_job.c.job_id == identity,
                    local_job.c.fencing_token == job.fencing_token,
                    local_job.c.state == "running",
                )
                .values(**values)
            )
            if state is LocalJobState.CANCELLED or reserved and published is None:
                self._finish_attempts(connection, job, state, LocalErrorCode.LEASE_LOST)
            self._audit(connection, "system", "lease_expired", identity, now)
            effects.append(self._job(connection, identity))
        return bool(effects), live

    def maintain_expired_owners(self, now: datetime) -> bool:
        _utc(now)
        effects: list[LocalJob] = []

        def operation(connection: Connection) -> bool:
            effects.clear()
            return self._maintain_expired_owners_tx(connection, now, effects)[0]

        def readback(connection: Connection) -> bool | None:
            if not effects:
                return None
            return (
                True if all(self._job(connection, job.job_id) == job for job in effects) else None
            )

        return self._write(operation, readback)

    def claim_prechecked(
        self,
        job_id: str,
        worker_id: str,
        now: datetime,
        plan_sha256: str,
        coverage_state_sha256: str,
    ) -> LocalJob | None:
        _identity(job_id)
        _identity(plan_sha256)
        _identity(coverage_state_sha256)
        return self._claim_with_precheck(worker_id, now, job_id, plan_sha256, coverage_state_sha256)

    def _verified_unreserved_allocation_tx(
        self,
        connection: Connection,
        job: LocalJob,
        plan: LocalPlan,
        original_coverage: str,
        now: datetime,
    ) -> str:
        _utc(now)
        _validate_plan(plan)
        if not self._entirely_unreserved(job) or not any(u.attempt for u in job.units):
            _fail(LocalErrorCode.PLAN_STALE)
        stamp = (
            connection.execute(
                select(local_plan.c.confirmed_at_utc, local_plan.c.coverage_state_sha256).where(
                    local_plan.c.plan_id == plan.plan_id
                )
            )
            .mappings()
            .first()
        )
        if (
            stamp is None
            or stamp["coverage_state_sha256"] != original_coverage
            or stamp["confirmed_at_utc"] != job.created_at_utc
            or not plan.created_at_utc <= job.created_at_utc < plan.expires_at_utc
            or job.created_at_utc > now
            or job.plan_id != plan.plan_id
            or job.actor_ref != plan.actor_ref
            or job.request != plan.request
            or job.policy != plan.policy
            or tuple(
                (u.unit_id, u.reuse_key, u.sequence, u.input_receipt, u.prior_attempt_id)
                for u in job.units
            )
            != tuple(
                (u.unit_id, u.reuse_key, u.sequence, u.input_receipt, u.prior_attempt_id)
                for u in plan.units
            )
        ):
            _fail(LocalErrorCode.PLAN_STALE)
        current = self._coverage(connection, plan)
        event = (
            connection.execute(
                select(local_event).where(
                    local_event.c.event_id
                    == _allocation_binding_id(job, plan, original_coverage, current)
                )
            )
            .mappings()
            .first()
        )
        if (
            event is None
            or event["action"] != "allocation_bound"
            or event["actor_ref"] != "system"
            or event["object_ref"] != job.job_id
            or event["correlation_id"] != plan.plan_id
            or event["safe_code"] is not None
            or not job.created_at_utc <= event["occurred_at_utc"] <= now
        ):
            _fail(LocalErrorCode.PLAN_STALE)
        for unit in job.units:
            if unit.input_receipt is not None:
                if (
                    unit.attempt is not None
                    or self._receipt(connection, unit.input_receipt.input_version_id)
                    != unit.input_receipt
                ):
                    _fail(LocalErrorCode.PLAN_STALE)
                continue
            attempt = unit.attempt
            ticket = next(
                (
                    t
                    for t in plan.retry_confirmations
                    if t.prior_attempt_id == unit.prior_attempt_id
                ),
                None,
            )
            if (
                attempt is None
                or attempt.confirmed_by != job.actor_ref
                or attempt.confirmed_at_utc != job.created_at_utc
                or attempt.timeout_seconds != plan.policy.timeout_seconds
                or attempt.prior_attempt_id != unit.prior_attempt_id
                or attempt.retry_confirmation != ticket
            ):
                _fail(LocalErrorCode.PLAN_STALE)
            sid = _source_id(unit.reuse_key.launch_key)
            source = (
                connection.execute(
                    select(local_source_unit)
                    .where(local_source_unit.c.source_unit_id == sid)
                    .with_for_update()
                )
                .mappings()
                .first()
            )
            slot = (
                connection.execute(
                    select(
                        local_source_attempt.c.active_slot, local_source_attempt.c.source_unit_id
                    ).where(local_source_attempt.c.attempt_id == attempt.attempt_id)
                )
                .mappings()
                .first()
            )
            latest = connection.execute(
                select(func.max(local_source_attempt.c.ordinal)).where(
                    local_source_attempt.c.source_unit_id == sid
                )
            ).scalar_one_or_none()
            launched = connection.execute(
                select(local_launch_event.c.event_id)
                .where(local_launch_event.c.attempt_id == attempt.attempt_id)
                .limit(1)
            ).first()
            if (
                source is None
                or source["active_attempt_id"] != attempt.attempt_id
                or slot is None
                or slot["active_slot"] != 1
                or slot["source_unit_id"] != sid
                or latest != attempt.ordinal
                or launched is not None
            ):
                _fail(LocalErrorCode.PLAN_STALE)
        return current

    def _claim_with_precheck(
        self,
        worker_id: str,
        now: datetime,
        expected_job_id: str | None,
        plan_sha256: str | None,
        coverage_state_sha256: str | None,
    ) -> LocalJob | None:
        _identity(worker_id)
        _utc(now)
        claimed: list[tuple[str, str, int]] = []
        owner = _new_id()

        def operation(connection: Connection) -> LocalJob | None:
            if self._maintain_expired_owners_tx(connection, now, [])[1]:
                return None
            if connection.execute(_unresolved_statement()).first() is not None:
                return None
            row = connection.execute(_claim_statement()).mappings().first()
            if row is None:
                return None
            identity = row["job_id"]
            if expected_job_id is not None and identity != expected_job_id:
                return None
            job = self._job(connection, identity)
            plan = self._load_plan(connection, job.plan_id)
            allocated = any(unit.attempt for unit in job.units)
            try:
                # Roll back all new latches/attempts if any later unit became
                # incompatible while queued; persist a non-poison FAILED job.
                with _allocation_savepoint(connection):
                    if expected_job_id is not None:
                        if plan_sha256 is None or coverage_state_sha256 is None:
                            _fail()
                        stamp = (
                            connection.execute(
                                select(
                                    local_plan.c.confirmed_at_utc,
                                    local_plan.c.coverage_state_sha256,
                                ).where(local_plan.c.plan_id == plan.plan_id)
                            )
                            .mappings()
                            .one()
                        )
                        current_coverage = self._coverage(connection, plan)
                        checked_coverage = stamp["coverage_state_sha256"]
                        if allocated:
                            # Verify the original->allocated binding first. The
                            # immutable stored stamp is never overwritten.
                            checked_coverage = self._verified_unreserved_allocation_tx(
                                connection, job, plan, checked_coverage, now
                            )
                        _validate_prechecked_claim(
                            job,
                            plan,
                            plan_sha256,
                            coverage_state_sha256,
                            checked_coverage,
                            current_coverage,
                            stamp["confirmed_at_utc"],
                            now,
                        )
                    if not any(unit.attempt for unit in job.units):
                        frozen = connection.execute(
                            select(local_plan.c.coverage_state_sha256).where(
                                local_plan.c.plan_id == plan.plan_id
                            )
                        ).scalar_one()
                        if frozen != self._coverage(connection, plan):
                            _fail(LocalErrorCode.PLAN_STALE)
                    if allocated and expected_job_id is None:
                        original = connection.execute(
                            select(local_plan.c.coverage_state_sha256).where(
                                local_plan.c.plan_id == plan.plan_id
                            )
                        ).scalar_one()
                        self._verified_unreserved_allocation_tx(
                            connection, job, plan, original, now
                        )
                    for unit in job.units:
                        if unit.input_receipt is not None:
                            if (
                                self._receipt(connection, unit.input_receipt.input_version_id)
                                != unit.input_receipt
                            ):
                                _fail(LocalErrorCode.PLAN_STALE)
                        elif unit.attempt is not None:
                            source = (
                                connection.execute(
                                    select(local_source_unit)
                                    .where(
                                        local_source_unit.c.source_unit_id
                                        == _source_id(unit.reuse_key.launch_key)
                                    )
                                    .with_for_update()
                                )
                                .mappings()
                                .one()
                            )
                            if (
                                unit.attempt.job_id != identity
                                or unit.attempt.state is not LocalAttemptState.PLANNED
                                or unit.attempt.cleanup is not None
                                or source["active_attempt_id"] != unit.attempt.attempt_id
                            ):
                                _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
                        else:
                            attempt_id = self._allocate_attempt(
                                connection, plan, unit, identity, now
                            )
                            connection.execute(
                                local_job_unit.update()
                                .where(local_job_unit.c.unit_id == unit.unit_id)
                                .values(attempt_id=attempt_id)
                            )
                    if not allocated and any(u.input_receipt is None for u in job.units):
                        actual = self._job(connection, identity)
                        original = connection.execute(
                            select(local_plan.c.coverage_state_sha256).where(
                                local_plan.c.plan_id == plan.plan_id
                            )
                        ).scalar_one()
                        connection.execute(
                            local_event.insert().values(
                                event_id=_allocation_binding_id(
                                    actual, plan, original, self._coverage(connection, plan)
                                ),
                                actor_ref="system",
                                action="allocation_bound",
                                object_ref=identity,
                                correlation_id=plan.plan_id,
                                safe_code=None,
                                occurred_at_utc=now,
                            )
                        )
            except LocalRepositoryError as error:
                connection.execute(
                    local_job.update()
                    .where(local_job.c.job_id == identity)
                    .values(state="failed", safe_error=error.code.value)
                )
                self._audit(connection, worker_id, "claim_rejected", identity, now)
                return None
            connection.execute(
                local_job.update()
                .where(local_job.c.job_id == identity)
                .values(
                    state="running",
                    owner_token=owner,
                    worker_id=worker_id,
                    fencing_token=local_job.c.fencing_token + 1,
                    lease_expires_at_utc=now + timedelta(seconds=job.policy.lease_seconds),
                )
            )
            claimed.clear()
            claimed.append((identity, owner, job.fencing_token + 1))
            self._audit(connection, worker_id, "job_claimed", identity, now)
            return self._job(connection, identity)

        def recover(connection: Connection) -> LocalJob | None:
            if not claimed:
                return None
            identity, expected_owner, fence = claimed[0]
            job = self._job(connection, identity)
            return (
                job
                if _claim_identity_matches(job, identity, expected_owner, fence, worker_id, _now())
                else None
            )

        return self._write(operation, recover)

    def heartbeat(self, job_id: str, owner_token: str, now: datetime) -> None:
        def operation(connection: Connection) -> bool:
            job = self._owned(connection, job_id, owner_token, now)
            connection.execute(
                local_job.update()
                .where(local_job.c.job_id == job_id)
                .values(lease_expires_at_utc=now + timedelta(seconds=job.policy.lease_seconds))
            )
            return True

        def recover(connection: Connection) -> bool | None:
            job = self._job(connection, job_id)
            return (
                True
                if job.owner_token == owner_token
                and job.lease_expires_at_utc
                and job.lease_expires_at_utc >= now + timedelta(seconds=job.policy.lease_seconds)
                else None
            )

        self._write(operation, recover)

    def reserve_launch(self, attempt_id: str, owner_token: str) -> LocalAttempt:
        def operation(connection: Connection) -> LocalAttempt:
            attempt = self._attempt(connection, attempt_id)
            now = _now()
            job = self._owned(connection, attempt.job_id, owner_token, now)
            if job.cancel_requested:
                _fail(LocalErrorCode.CANCELLED)
            if attempt.cleanup is not None:
                _fail(LocalErrorCode.CLEANUP_UNKNOWN)
            if attempt.state is LocalAttemptState.LAUNCH_RESERVED:
                return attempt
            if attempt.state is not LocalAttemptState.PLANNED:
                _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
            for unit in job.units:
                if unit.attempt and unit.attempt.attempt_id == attempt_id:
                    break
                if unit.input_receipt is None:
                    _fail(LocalErrorCode.SOURCE_INCOMPLETE)
            connection.execute(
                local_source_attempt.update()
                .where(
                    and_(
                        local_source_attempt.c.attempt_id == attempt_id,
                        local_source_attempt.c.state == "planned",
                    )
                )
                .values(state="launch_reserved", reserved_at_utc=now)
            )
            connection.execute(
                local_launch_event.insert().values(
                    event_id=_new_id(),
                    attempt_id=attempt_id,
                    kind="reserved",
                    occurred_at_utc=now,
                    evidence_sha256=sha256(attempt_id.encode()).hexdigest(),
                )
            )
            self._audit(connection, job.actor_ref, "launch_reserved", attempt_id, now)
            return self._attempt(connection, attempt_id)

        def recover(connection: Connection) -> LocalAttempt | None:
            attempt = self._attempt(connection, attempt_id)
            job = self._owned(connection, attempt.job_id, owner_token, _now())
            if job.cancel_requested:
                return None
            return attempt if attempt.state is LocalAttemptState.LAUNCH_RESERVED else None

        return self._write(operation, recover)

    def record_launch(self, attempt_id: str, owner_token: str, event: LocalLaunchEvent) -> None:
        if (
            not isinstance(event, LocalLaunchEvent)
            or event.attempt_id != attempt_id
            or event.kind is LocalLaunchKind.RESERVED
        ):
            _fail()

        def exists(connection: Connection) -> bool | None:
            row = (
                connection.execute(
                    select(local_launch_event).where(
                        and_(
                            local_launch_event.c.attempt_id == attempt_id,
                            local_launch_event.c.kind == event.kind.value,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            if (
                row["event_id"] != event.event_id
                or row["occurred_at_utc"] != event.occurred_at_utc
                or row["evidence_sha256"] != event.evidence_sha256
                or row["process_identity_sha256"] != event.process_identity_sha256
                or _cleanup(row, attempt_id) != event.cleanup
            ):
                _fail()
            return True

        def operation(connection: Connection) -> bool:
            attempt = self._attempt(connection, attempt_id)
            job = self._owned(connection, attempt.job_id, owner_token, _now())
            if attempt.cleanup is not None and event.kind is not LocalLaunchKind.CLEANUP:
                _fail(LocalErrorCode.CLEANUP_UNKNOWN)
            if exists(connection):
                return True
            latest = connection.execute(
                select(func.max(local_launch_event.c.occurred_at_utc)).where(
                    local_launch_event.c.attempt_id == attempt_id
                )
            ).scalar_one_or_none()
            _validate_event_order(attempt, event, latest or attempt.confirmed_at_utc, _now())
            if (
                event.occurred_at_utc < (attempt.reserved_at_utc or attempt.confirmed_at_utc)
                or event.occurred_at_utc > _now()
            ):
                _fail()
            if job.cancel_requested and event.kind is not LocalLaunchKind.CLEANUP:
                _fail(LocalErrorCode.CANCELLED)
            row = (
                connection.execute(
                    select(local_source_attempt).where(
                        local_source_attempt.c.attempt_id == attempt_id
                    )
                )
                .mappings()
                .one()
            )
            if (
                event.kind is LocalLaunchKind.RESUMED
                and row["process_identity_sha256"] != event.process_identity_sha256
            ):
                _fail()
            state = _event_state(attempt.state, event)
            connection.execute(
                local_launch_event.insert().values(
                    event_id=event.event_id,
                    attempt_id=attempt_id,
                    kind=event.kind.value,
                    occurred_at_utc=event.occurred_at_utc,
                    evidence_sha256=event.evidence_sha256,
                    process_identity_sha256=event.process_identity_sha256,
                    **_cleanup_values(event.cleanup),
                )
            )
            update: dict[str, Any] = dict(state=state.value)
            if event.cleanup:
                update.update(_cleanup_values(event.cleanup))
            if event.kind is LocalLaunchKind.CONTAINED:
                update["process_identity_sha256"] = event.process_identity_sha256
            connection.execute(
                local_source_attempt.update()
                .where(local_source_attempt.c.attempt_id == attempt_id)
                .values(**update)
            )
            self._audit(
                connection,
                job.actor_ref,
                "launch_" + event.kind.value,
                attempt_id,
                event.occurred_at_utc,
            )
            return True

        self._write(operation, exists)

    def _publication_for_job(
        self, connection: Connection, job: LocalJob
    ) -> Mapping[Any, Any] | None:
        return (
            connection.execute(
                select(
                    local_report_snapshot.c.snapshot_id,
                    local_report_pointer.c.publication_receipt_id,
                )
                .join(
                    local_report_pointer,
                    local_report_pointer.c.snapshot_id == local_report_snapshot.c.snapshot_id,
                )
                .join(local_plan, local_plan.c.plan_id == job.plan_id)
                .where(
                    and_(
                        local_report_snapshot.c.job_id == job.job_id,
                        local_report_snapshot.c.state == "frozen",
                        local_report_snapshot.c.frozen_at_utc.is_not(None),
                        local_report_snapshot.c.published_at_utc.is_not(None),
                        local_report_snapshot.c.request_sha256 == local_plan.c.request_sha256,
                        local_report_snapshot.c.publication_receipt_id
                        == local_report_pointer.c.publication_receipt_id,
                    )
                )
            )
            .mappings()
            .first()
        )

    @contextmanager
    def _hold_reuse_completion(
        self,
        job_id: str,
        owner_token: str,
        fencing_token: int,
        snapshot_id: str,
        actor: Principal,
    ) -> Iterator[Callable[[Connection], LocalJob]]:
        if self._published_reader is None:
            _fail(LocalErrorCode.PLAN_STALE)
        with self._published_reader.hold_publication(snapshot_id, actor) as publication:
            active = True

            def close(connection: Connection) -> LocalJob:
                if not active:
                    _fail(LocalErrorCode.PLAN_STALE)
                now = _now()
                job = self._job(connection, job_id)
                self._authorize(job, actor)
                if job.state is LocalJobState.SUCCEEDED:
                    self._attest_held_publication_tx(connection, job, publication, actor, now)
                    self._assert_publication_association_tx(connection, job, publication)
                    return job
                job = self._owned(connection, job_id, owner_token, now)
                if job.fencing_token != fencing_token:
                    _fail(LocalErrorCode.LEASE_LOST)
                if job.cancel_requested:
                    _fail(LocalErrorCode.CANCELLED)
                self._attest_held_publication_tx(connection, job, publication, actor, now)
                receipt = publication.receipt
                identity = _job_event_id("reuse_completed", job_id, receipt.receipt_id)
                if (
                    connection.execute(
                        select(local_event.c.event_id).where(local_event.c.event_id == identity)
                    ).first()
                    is not None
                ):
                    _fail(LocalErrorCode.COMMIT_UNKNOWN)
                connection.execute(
                    local_event.insert().values(
                        event_id=identity,
                        actor_ref=actor.actor_ref,
                        action="reuse_completed",
                        object_ref=job_id,
                        safe_code=None,
                        correlation_id=snapshot_id,
                        occurred_at_utc=now,
                    )
                )
                connection.execute(
                    local_job.update()
                    .where(local_job.c.job_id == job_id)
                    .values(
                        state="succeeded",
                        stage="publishing",
                        safe_error=None,
                        snapshot_id=snapshot_id,
                        publication_receipt_id=receipt.receipt_id,
                    )
                )
                return self._job(connection, job_id)

            try:
                yield close
            finally:
                active = False

    @contextmanager
    def _hold_terminal_resume_observation(
        self,
        job_id: str,
        actor: Principal,
    ) -> Iterator[Callable[[Connection], LocalJob]]:
        # This read selects the hold, not the eventual outcome. The closing
        # connection independently rechecks the exact terminal identity.
        with self.engine.connect() as connection:
            initial = self._job(connection, job_id)
            self._authorize(initial, actor)
        with ExitStack() as stack:
            publication = None
            if initial.state is LocalJobState.SUCCEEDED:
                if self._published_reader is None or initial.snapshot_id is None:
                    _fail(LocalErrorCode.PLAN_STALE)
                publication = stack.enter_context(
                    self._published_reader.hold_publication(initial.snapshot_id, actor)
                )
            active = True

            def close(connection: Connection) -> LocalJob:
                if not active:
                    _fail(LocalErrorCode.PLAN_STALE)
                job = self._job(connection, job_id)
                self._authorize(job, actor)
                if (
                    job.state != initial.state
                    or job.stage != initial.stage
                    or job.plan_id != initial.plan_id
                    or job.request != initial.request
                    or job.policy != initial.policy
                    or job.snapshot_id != initial.snapshot_id
                    or job.publication_receipt_id != initial.publication_receipt_id
                    or job.safe_error != initial.safe_error
                ):
                    _fail(LocalErrorCode.PLAN_STALE)
                if job.state is LocalJobState.SUCCEEDED:
                    if publication is None:
                        _fail(LocalErrorCode.PLAN_STALE)
                    self._attest_held_publication_tx(connection, job, publication, actor, _now())
                    self._assert_publication_association_tx(connection, job, publication)
                elif (
                    job.state not in (LocalJobState.FAILED, LocalJobState.CANCELLED)
                    or job.snapshot_id is not None
                    or job.publication_receipt_id is not None
                ):
                    _fail(LocalErrorCode.PLAN_STALE)
                return job

            try:
                yield close
            finally:
                active = False

    def _assert_publication_association_tx(
        self,
        connection: Connection,
        job: LocalJob,
        publication: "LocalPublishedReport",
    ) -> None:
        receipt = publication.receipt
        if (
            job.snapshot_id != receipt.snapshot_id
            or job.publication_receipt_id != receipt.receipt_id
        ):
            _fail(LocalErrorCode.PLAN_STALE)
        creator = connection.execute(
            select(local_report_snapshot.c.job_id).where(
                local_report_snapshot.c.snapshot_id == receipt.snapshot_id,
                local_report_snapshot.c.publication_receipt_id == receipt.receipt_id,
            )
        ).scalar_one_or_none()
        if creator == job.job_id:
            return
        row = (
            connection.execute(
                select(local_event).where(
                    local_event.c.event_id
                    == _job_event_id("reuse_completed", job.job_id, receipt.receipt_id)
                )
            )
            .mappings()
            .first()
        )
        if (
            row is None
            or row["action"] != "reuse_completed"
            or row["object_ref"] != job.job_id
            or row["actor_ref"] != job.actor_ref
            or row["correlation_id"] != receipt.snapshot_id
            or row["safe_code"] is not None
            or not job.created_at_utc <= row["occurred_at_utc"] <= _now()
        ):
            _fail(LocalErrorCode.PLAN_STALE)

    def _attest_held_publication_tx(
        self,
        connection: Connection,
        job: LocalJob,
        publication: "LocalPublishedReport",
        actor: Principal,
        now: datetime,
    ) -> None:
        from cardbi.contracts.report_input import _canonical, _wire
        from cardbi.local_validation.schema import local_snapshot_input
        from cardbi.local_validation.report_builder import local_report_request_sha256

        self._authorize(job, actor)
        envelope, receipt = publication.envelope, publication.receipt
        plan = self._load_plan(connection, job.plan_id)
        _validate_plan(plan)
        if (
            job.actor_ref != plan.actor_ref
            or job.request != plan.request
            or job.policy != plan.policy
            or envelope.request != job.request
            or plan.request_sha256 != local_report_request_sha256(envelope.request)
            or receipt.snapshot_id != envelope.snapshot_id
            or not receipt.published_at_utc <= now
            or len(job.units) != len(envelope.provenance.receipts)
            or tuple((u.unit_id, u.reuse_key, u.sequence) for u in job.units)
            != tuple((u.unit_id, u.reuse_key, u.sequence) for u in plan.units)
        ):
            _fail(LocalErrorCode.PLAN_STALE)
        for unit, fixed in zip(job.units, envelope.provenance.receipts, strict=True):
            if (
                unit.input_receipt != fixed
                or unit.reuse_key != fixed.reuse_key
                or self._receipt(connection, fixed.input_version_id) != fixed
                or not fixed.committed_at_utc
                <= now
                < fixed.committed_at_utc + timedelta(days=job.policy.data_retention_days)
                or (
                    unit.attempt is not None
                    and (
                        unit.attempt.state is not LocalAttemptState.VALIDATED
                        or unit.attempt.attempt_id != fixed.attempt_id
                    )
                )
            ):
                _fail(LocalErrorCode.PLAN_STALE)
        snapshot = (
            connection.execute(
                select(local_report_snapshot).where(
                    local_report_snapshot.c.snapshot_id == receipt.snapshot_id
                )
            )
            .mappings()
            .first()
        )
        if (
            snapshot is None
            or snapshot["state"] != "frozen"
            or snapshot["frozen_at_utc"] is None
            or snapshot["publication_receipt_id"] != receipt.receipt_id
            or snapshot["content_sha256"] != receipt.content_sha256
            or snapshot["request_sha256"] != plan.request_sha256
            or snapshot["published_at_utc"] != receipt.published_at_utc
            or snapshot["report_id"] != receipt.report_id
        ):
            _fail(LocalErrorCode.PLAN_STALE)
        members = (
            connection.execute(
                select(local_snapshot_input).where(
                    local_snapshot_input.c.snapshot_id == receipt.snapshot_id
                )
            )
            .mappings()
            .all()
        )
        dependencies = _canonical(_wire(envelope.provenance.dependencies))
        expected = {r.input_version_id: r.member_sha256 for r in envelope.provenance.receipts}
        if len(members) != len(expected) or any(
            expected.get(row["input_version_id"]) != row["member_sha256"]
            or row["dependencies_sha256"] != sha256(dependencies).hexdigest()
            or _canonical(row["dependencies_json"]) != dependencies
            for row in members
        ):
            _fail(LocalErrorCode.PLAN_STALE)

    def request_cancel(self, job_id: str, actor: Principal) -> LocalJob:
        def operation(connection: Connection) -> LocalJob:
            job = self._job(connection, job_id)
            self._authorize(job, actor)
            if job.cancel_requested or (
                job.state in _TERMINAL and job.state is not LocalJobState.UNKNOWN
            ):
                return job
            published = self._publication_for_job(connection, job)
            if published is not None:
                connection.execute(
                    local_job.update()
                    .where(local_job.c.job_id == job_id)
                    .values(
                        state="succeeded",
                        stage="publishing",
                        safe_error=None,
                        snapshot_id=published["snapshot_id"],
                        publication_receipt_id=published["publication_receipt_id"],
                    )
                )
                self._audit(connection, actor.actor_ref, "cancel_after_publication", job_id, _now())
                return self._job(connection, job_id)
            if job.state in _TERMINAL:
                return job
            values: dict[str, Any] = dict(cancel_requested=True)
            if job.state is LocalJobState.QUEUED:
                values.update(state="cancelled", safe_error="CANCELLED")
            connection.execute(
                local_job.update().where(local_job.c.job_id == job_id).values(**values)
            )
            self._audit(connection, actor.actor_ref, "cancel_requested", job_id, _now())
            return self._job(connection, job_id)

        def recover(connection: Connection) -> LocalJob | None:
            job = self._job(connection, job_id)
            self._authorize(job, actor)
            return job if job.cancel_requested or job.state in _TERMINAL else None

        return self._write(operation, recover)

    def _assert_next_unreserved_unit_tx(
        self,
        connection: Connection,
        job: LocalJob,
        occurred_at_utc: datetime,
    ) -> None:
        # Only a durable committed prefix permits the serial-unit stage cycle.
        # No allocation, retry, reservation or source budget is created here.
        completed = 0
        for unit in job.units:
            receipt = unit.input_receipt
            if receipt is None:
                attempt = unit.attempt
                if (
                    completed == 0
                    or attempt is None
                    or attempt.job_id != job.job_id
                    or attempt.reuse_key != unit.reuse_key
                    or attempt.state is not LocalAttemptState.PLANNED
                    or attempt.reserved_at_utc is not None
                ):
                    _fail(LocalErrorCode.PLAN_STALE)
                source = (
                    connection.execute(
                        select(local_source_unit)
                        .where(
                            local_source_unit.c.source_unit_id
                            == _source_id(unit.reuse_key.launch_key)
                        )
                        .with_for_update()
                    )
                    .mappings()
                    .first()
                )
                if source is None or source["active_attempt_id"] != attempt.attempt_id:
                    _fail(LocalErrorCode.PLAN_STALE)
                return
            if (
                receipt.reuse_key != unit.reuse_key
                or receipt.committed_at_utc > occurred_at_utc
                or self._receipt(connection, receipt.input_version_id) != receipt
                or (
                    unit.attempt is not None
                    and (
                        unit.attempt.state is not LocalAttemptState.VALIDATED
                        or unit.attempt.job_id != job.job_id
                        or unit.attempt.reuse_key != unit.reuse_key
                        or unit.attempt.attempt_id != receipt.attempt_id
                    )
                )
            ):
                _fail(LocalErrorCode.PLAN_STALE)
            completed += 1
        _fail(LocalErrorCode.PLAN_STALE)  # An all-complete grid cannot collect again.

    def _transition_tx(
        self, connection: Connection, job_id: str, owner_token: str, change: LocalTransition
    ) -> LocalJob:
        if not isinstance(change, LocalTransition):
            _fail()
        now = _now()
        job = self._owned(connection, job_id, owner_token, now)
        if (
            change.fencing_token != job.fencing_token
            or change.expected_state is not job.state
            or change.expected_stage is not job.stage
            or change.occurred_at_utc > now
            or change.occurred_at_utc < job.created_at_utc
        ):
            _fail(LocalErrorCode.LEASE_LOST)
        stages = list(LocalStage)
        if change.state is LocalJobState.RUNNING:
            unit_cycle = (
                job.stage is LocalStage.INPUT_COMMITTING and change.stage is LocalStage.COLLECTING
            )
            if (
                job.cancel_requested
                or change.snapshot_id
                or change.publication_receipt_id
                or change.safe_error
                or (
                    not unit_cycle
                    and stages.index(change.stage)
                    not in (stages.index(job.stage), stages.index(job.stage) + 1)
                )
            ):
                _fail()
            if unit_cycle:
                self._assert_next_unreserved_unit_tx(connection, job, change.occurred_at_utc)
        elif change.state is LocalJobState.SUCCEEDED:
            if (
                job.cancel_requested
                or job.stage is not LocalStage.PUBLISHING
                or change.stage is not job.stage
                or change.safe_error
                or not change.snapshot_id
                or not change.publication_receipt_id
            ):
                _fail()
            published = connection.execute(
                select(local_report_snapshot.c.snapshot_id)
                .join(
                    local_report_pointer,
                    local_report_pointer.c.snapshot_id == local_report_snapshot.c.snapshot_id,
                )
                .where(
                    and_(
                        local_report_snapshot.c.snapshot_id == change.snapshot_id,
                        local_report_snapshot.c.job_id == job_id,
                        local_report_snapshot.c.state == "frozen",
                        local_report_snapshot.c.frozen_at_utc.is_not(None),
                        local_report_snapshot.c.publication_receipt_id
                        == change.publication_receipt_id,
                        local_report_pointer.c.publication_receipt_id
                        == change.publication_receipt_id,
                    )
                )
            ).first()
            if not published:
                _fail(LocalErrorCode.COMMIT_UNKNOWN)
        elif (
            change.state not in _TERMINAL
            or change.stage is not job.stage
            or change.snapshot_id
            or change.publication_receipt_id
        ):
            _fail()
        if change.state in _TERMINAL and change.state is not LocalJobState.SUCCEEDED:
            for unit in job.units:
                attempt = unit.attempt
                if (
                    attempt
                    and attempt.reserved_at_utc
                    and attempt.state is not LocalAttemptState.VALIDATED
                ):
                    if change.state is not LocalJobState.UNKNOWN and (
                        not self._closing_proof_valid(connection, attempt)
                    ):
                        _fail(LocalErrorCode.CLEANUP_UNKNOWN)
            self._finish_attempts(connection, job, change.state, change.safe_error)
        connection.execute(
            local_job.update()
            .where(
                and_(
                    local_job.c.job_id == job_id,
                    local_job.c.owner_token == owner_token,
                    local_job.c.fencing_token == change.fencing_token,
                    local_job.c.state == change.expected_state.value,
                    local_job.c.stage == change.expected_stage.value,
                )
            )
            .values(
                state=change.state.value,
                stage=change.stage.value,
                safe_error=change.safe_error.value if change.safe_error else None,
                snapshot_id=change.snapshot_id,
                publication_receipt_id=change.publication_receipt_id,
            )
        )
        self._audit(connection, job.actor_ref, "job_transition", job_id, change.occurred_at_utc)
        return self._job(connection, job_id)

    def _transition_readback_tx(
        self, connection: Connection, job_id: str, owner_token: str, change: LocalTransition
    ) -> LocalJob | None:
        job = self._job(connection, job_id)
        return (
            job
            if (
                job.owner_token == owner_token
                and job.fencing_token == change.fencing_token
                and job.state is change.state
                and job.stage is change.stage
                and job.safe_error is change.safe_error
                and job.snapshot_id == change.snapshot_id
                and job.publication_receipt_id == change.publication_receipt_id
            )
            else None
        )

    def transition(self, job_id: str, owner_token: str, change: LocalTransition) -> LocalJob:
        if not isinstance(change, LocalTransition):
            _fail()
        return self._write(
            lambda connection: self._transition_tx(connection, job_id, owner_token, change),
            lambda connection: self._transition_readback_tx(
                connection, job_id, owner_token, change
            ),
        )
