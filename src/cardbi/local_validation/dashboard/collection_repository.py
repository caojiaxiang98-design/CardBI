"""Queue-gated l04 DML; confirmation reuses the original plan/job TX helper."""

from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any

from sqlalchemy import Connection, and_, func, or_, select

from cardbi.contracts.access import Principal
from cardbi.contracts.report_input import DateWindow, _canonical, _text, _utc
from cardbi.local_validation.contracts import LocalErrorCode, LocalJob, LocalPlan
from cardbi.local_validation.control_contracts import local_control_policy_sha256, PreviewPayload
from cardbi.local_validation.control_repository import _payload_sha256
from cardbi.local_validation.ports import LocalActorAuthority
from cardbi.local_validation.repository import (
    MySqlLocalJobRepository,
    _fail,
    _identity,
    _new_id,
    _validate_plan,
)
from cardbi.local_validation.schema import local_plan, local_control_request
from .collection_contracts import (
    CollectionClaim,
    CollectionRecord,
    HealthBinding,
    authorize,
    local_spec,
    payload_digest,
    phase_key,
)
from .collection_schema import (
    local_collection_request as requests,
    local_collection_institution as institutions,
    local_collection_health as health,
    local_collection_health_institution as health_institutions,
)
from .contracts import CollectionSpec, CollectionState, DashboardScope
from .health import WorkerHealth
from .publication_contracts import DashboardDatasetReceipt, scope_digest
from .schema import local_dashboard_publication

_ACTIVE = ("queued", "planning", "confirmed", "running")
_BINDING = (
    "binding_generation",
    "binding_sha256",
    "schema_sha256",
    "grants_sha256",
    "artifact_sha256",
    "capability_sha256",
    "policy_sha256",
)


def database_now(connection: Connection) -> datetime:
    value = connection.scalar(select(func.utc_timestamp(6)))
    if type(value) is not datetime:
        _fail(LocalErrorCode.SCHEMA_DRIFT)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    _utc(value)
    return value


def validate_plan_binding(record: CollectionRecord, plan: LocalPlan) -> None:
    _validate_plan(plan)
    if (
        plan.actor_ref != record.actor_ref
        or plan.request != local_spec(record.spec)
        or plan.created_at_utc < record.submitted_at
        or plan.binding_generation != record.binding.binding_generation
        or plan.artifact_sha256 != record.binding.artifact_sha256
        or plan.capability_sha256 != record.binding.capability_sha256
        or local_control_policy_sha256(plan.policy) != record.binding.policy_sha256
        or plan.retry_confirmations
        or any(unit.prior_attempt_id for unit in plan.units)
    ):
        _fail(LocalErrorCode.PLAN_STALE)


def validate_original_job(
    record: CollectionRecord, plan: LocalPlan, job: LocalJob, confirmed_at: datetime | None
) -> None:
    if (
        job.actor_ref != record.actor_ref
        or job.plan_id != plan.plan_id
        or job.request != local_spec(record.spec)
        or confirmed_at != job.created_at_utc
        or not record.submitted_at <= job.created_at_utc < record.consent_expires_at
        or not plan.created_at_utc <= job.created_at_utc < plan.expires_at_utc
    ):
        _fail(LocalErrorCode.COMMIT_UNKNOWN)


class MySqlCollectionRepository:
    def __init__(
        self,
        jobs: MySqlLocalJobRepository,
        authority: LocalActorAuthority,
        readiness: WorkerHealth,
        *,
        clock: Callable[[Connection], datetime] = database_now,
    ) -> None:
        self.jobs, self.authority, self.readiness, self.clock = jobs, authority, readiness, clock

    def _actor(self, reference: str, scope: tuple[str, ...]) -> Principal:
        actor = self.authority.current_principal(reference)
        if actor.actor_ref != reference:
            _fail(LocalErrorCode.UNAUTHORIZED, 403)
        authorize(actor, scope)
        return actor

    def _read(
        self, connection: Connection, identity: str, *, lock: bool = False
    ) -> CollectionRecord | None:
        statement = select(requests).where(requests.c.request_id == identity)
        row = (
            connection.execute(statement.with_for_update() if lock else statement)
            .mappings()
            .first()
        )
        if row is None:
            return None
        chosen = tuple(
            connection.execute(
                select(institutions.c.institution_id)
                .where(institutions.c.request_id == identity)
                .order_by(institutions.c.institution_id)
            ).scalars()
        )
        health_row = connection.execute(
            select(health.c.worker_ref).where(health.c.health_id == row["health_id"])
        ).one()
        health_scope = tuple(
            connection.execute(
                select(health_institutions.c.institution_id)
                .where(health_institutions.c.health_id == row["health_id"])
                .order_by(health_institutions.c.institution_id)
            ).scalars()
        )
        bound = HealthBinding(
            worker_ref=health_row.worker_ref,
            institution_ids=health_scope,
            source=row["source"],
            account_key=row["account_key"],
            **{field: row[field] for field in _BINDING},
        )
        if (
            bound.health_id != row["health_id"]
            or bound.generation_sha256 != row["health_generation_sha256"]
        ):
            _fail(LocalErrorCode.SCHEMA_DRIFT)
        spec = CollectionSpec(
            DashboardScope(DateWindow(row["window_start"], row["window_end"]), None, chosen),
            row["accepted_once"],
        )
        if (
            row["institution_count"] != len(chosen)
            or row["unit_count"] != len(local_spec(spec).launch_keys)
            or row["version"] != spec.version
        ):
            _fail(LocalErrorCode.SCHEMA_DRIFT)
        return CollectionRecord(
            identity,
            row["actor_ref"],
            spec,
            row["idempotency_key_sha256"],
            row["payload_sha256"],
            row["scope_sha256"],
            row["submitted_at_utc"],
            row["consent_expires_at_utc"],
            bound,
            CollectionState(row["state"]),
            row["correlation_id"],
            row["control_request_id"],
            row["plan_id"],
            row["job_id"],
            row["dashboard_build_id"],
            row["dashboard_snapshot_id"],
            LocalErrorCode(row["safe_error"]) if row["safe_error"] else None,
            row["lease_owner"],
            row["lease_generation"],
            row["lease_expires_at_utc"],
            row["receipt_id"],
            row["receipt_sha256"],
        )

    def submit(
        self, spec: CollectionSpec, actor: Principal, key: str, correlation: str
    ) -> CollectionRecord:
        authorize(actor, spec.scope.institution_ids)
        digest = payload_digest(spec)
        _identity(key)
        _text(correlation, 128)
        key_hash = sha256(key.encode()).hexdigest()
        identity = sha256(
            _canonical(("cardbi.collection-request.v1", actor.actor_ref, key_hash))
        ).hexdigest()

        def recover(connection: Connection) -> CollectionRecord | None:
            record = self._read(connection, identity)
            if record and (
                record.payload_sha256 != digest
                or record.key_sha256 != key_hash
                or record.actor_ref != actor.actor_ref
                or record.spec != spec
            ):
                _fail(LocalErrorCode.PLAN_STALE)
            return record

        def operation(connection: Connection) -> CollectionRecord:
            current = self._actor(actor.actor_ref, spec.scope.institution_ids)
            record = recover(connection)
            if record is not None:
                return record  # original deadline/generation, even after expiry
            ready, now = self.readiness.locked_ready(connection, current, self.clock)
            current = self._actor(actor.actor_ref, spec.scope.institution_ids)
            now = self.clock(connection)
            if not ready.heartbeat_at <= now < ready.expires_at:
                _fail(LocalErrorCode.SOURCE_INCOMPLETE)
            if not set(spec.scope.institution_ids) <= set(ready.binding.institution_ids):
                _fail(LocalErrorCode.UNAUTHORIZED, 403)
            bound = ready.binding
            connection.execute(
                requests.insert().values(
                    request_id=identity,
                    actor_ref=current.actor_ref,
                    version=spec.version,
                    idempotency_key_sha256=key_hash,
                    payload_sha256=digest,
                    scope_sha256=scope_digest(spec.scope),
                    window_start=spec.scope.window.start,
                    window_end=spec.scope.window.end,
                    institution_count=len(spec.scope.institution_ids),
                    unit_count=len(local_spec(spec).launch_keys),
                    accepted_once=True,
                    submitted_at_utc=now,
                    consent_expires_at_utc=now + timedelta(seconds=600),
                    state="queued",
                    correlation_id=correlation,
                    safe_error=None,
                    source=bound.source,
                    account_key=bound.account_key,
                    health_id=bound.health_id,
                    health_generation_sha256=bound.generation_sha256,
                    **{field: getattr(bound, field) for field in _BINDING},
                    lease_owner=None,
                    lease_generation=0,
                    lease_expires_at_utc=None,
                    control_request_id=None,
                    plan_id=None,
                    job_id=None,
                    dashboard_build_id=None,
                    dashboard_snapshot_id=None,
                    receipt_id=None,
                    receipt_sha256=None,
                )
            )
            connection.execute(
                institutions.insert(),
                [dict(request_id=identity, institution_id=i) for i in spec.scope.institution_ids],
            )
            self.jobs._audit(connection, current.actor_ref, "collection_submitted", identity, now)
            result = recover(connection)
            assert result is not None
            return result

        return self.jobs._write(operation, recover)

    def get(self, identity: str, actor: Principal) -> CollectionRecord:
        authorize(actor, ())
        _text(identity, 64)
        self._actor(actor.actor_ref, ())
        with self.jobs.engine.connect() as connection:
            # Ownership before loading relational scope/health details.
            owned = connection.execute(
                select(requests.c.request_id).where(
                    and_(requests.c.request_id == identity, requests.c.actor_ref == actor.actor_ref)
                )
            ).first()
            if owned is None:
                _fail(LocalErrorCode.UNAUTHORIZED, 403)
            scope = tuple(
                connection.execute(
                    select(institutions.c.institution_id)
                    .where(institutions.c.request_id == identity)
                    .order_by(institutions.c.institution_id)
                ).scalars()
            )
            self._actor(actor.actor_ref, scope)
            authorize(actor, scope)
            record = self._read(connection, identity)
            assert record is not None
            authorize(actor, record.spec.scope.institution_ids)
            return record

    def claim(self, now: datetime) -> CollectionClaim | None:
        _utc(now)
        owner = _new_id()
        selected: list[str] = []

        def recover(connection: Connection) -> CollectionClaim | None:
            if not selected:
                return None
            record = self._read(connection, selected[0])
            return (
                CollectionClaim(record, owner, record.fence)
                if record and record.owner == owner
                else None
            )

        def operation(connection: Connection) -> CollectionClaim | None:
            fresh = self.clock(connection)
            identity = connection.execute(
                select(requests.c.request_id)
                .where(
                    and_(
                        requests.c.state.in_(_ACTIVE),
                        or_(
                            requests.c.lease_owner.is_(None),
                            requests.c.lease_expires_at_utc <= fresh,
                        ),
                    )
                )
                .order_by(requests.c.submitted_at_utc, requests.c.request_id)
                .limit(1)
                .with_for_update(skip_locked=True)
            ).scalar_one_or_none()
            if identity is None:
                return None
            selected[:] = [identity]
            # Revocation must not prevent the worker from marking this request stopped.
            row = connection.execute(
                select(requests.c.lease_generation).where(requests.c.request_id == identity)
            ).one()
            connection.execute(
                requests.update()
                .where(requests.c.request_id == identity)
                .values(
                    lease_owner=owner,
                    lease_generation=row.lease_generation + 1,
                    lease_expires_at_utc=fresh + timedelta(seconds=30),
                )
            )
            record = self._read(connection, identity)
            assert record is not None
            return CollectionClaim(record, owner, record.fence)

        return self.jobs._write(operation, recover)

    def _locked(self, connection: Connection, claim: CollectionClaim) -> CollectionRecord:
        record = self._read(connection, claim.record.request_id, lock=True)
        now = self.clock(connection)
        if (
            record is None
            or record.owner != claim.owner
            or record.fence != claim.fence
            or record.lease_expires_at is None
            or record.lease_expires_at <= now
        ):
            _fail(LocalErrorCode.LEASE_LOST)
        if any(
            getattr(record, name) != getattr(claim.record, name)
            for name in (
                "request_id",
                "actor_ref",
                "spec",
                "key_sha256",
                "payload_sha256",
                "scope_sha256",
                "submitted_at",
                "consent_expires_at",
                "binding",
                "correlation_id",
            )
        ):
            _fail(LocalErrorCode.PLAN_STALE)
        return record

    def _save(
        self, connection: Connection, claim: CollectionClaim, values: Mapping[str, Any]
    ) -> CollectionRecord:
        changed = connection.execute(
            requests.update()
            .where(
                and_(
                    requests.c.request_id == claim.record.request_id,
                    requests.c.lease_owner == claim.owner,
                    requests.c.lease_generation == claim.fence,
                    requests.c.lease_expires_at_utc > func.utc_timestamp(6),
                )
            )
            .values(**values, lease_owner=None, lease_expires_at_utc=None)
        )
        if changed.rowcount != 1:
            _fail(LocalErrorCode.LEASE_LOST)
        result = self._read(connection, claim.record.request_id)
        assert result is not None
        return result

    def advance(
        self,
        claim: CollectionClaim,
        state: CollectionState,
        *,
        control_id: str | None = None,
        plan_id: str | None = None,
        build_id: str | None = None,
        error: LocalErrorCode | None = None,
    ) -> CollectionRecord:
        if state not in (CollectionState.PLANNING, CollectionState.RUNNING):
            _fail()
        values: dict[str, Any] = dict(state=state.value, safe_error=error.value if error else None)
        for name, value in (
            ("control_request_id", control_id),
            ("plan_id", plan_id),
            ("dashboard_build_id", build_id),
        ):
            if value is not None:
                values[name] = value

        def operation(connection: Connection) -> CollectionRecord:
            record = self._locked(connection, claim)
            actor = self._actor(record.actor_ref, record.spec.scope.institution_ids)
            ready, now = self.readiness.locked_ready(connection, actor, self.clock)
            self._actor(record.actor_ref, record.spec.scope.institution_ids)
            now = self.clock(connection)
            if not ready.heartbeat_at <= now < ready.expires_at:
                _fail(LocalErrorCode.SOURCE_INCOMPLETE)
            if record.lease_expires_at is None or now >= record.lease_expires_at:
                _fail(LocalErrorCode.LEASE_LOST)
            if ready.binding != record.binding:
                _fail(LocalErrorCode.PLAN_STALE)
            if record.job_id is None and now >= record.consent_expires_at:
                _fail(LocalErrorCode.PLAN_EXPIRED)
            for old, new in (
                (record.control_id, control_id),
                (record.plan_id, plan_id),
                (record.build_id, build_id),
            ):
                if old is not None and new not in (None, old):
                    _fail()
            return self._save(connection, claim, values)

        def recover(connection: Connection) -> CollectionRecord | None:
            record = self._read(connection, claim.record.request_id)
            return (
                record
                if record
                and record.owner is None
                and record.state is state
                and all(
                    new is None or old == new
                    for old, new in (
                        (record.control_id, control_id),
                        (record.plan_id, plan_id),
                        (record.build_id, build_id),
                    )
                )
                else None
            )

        return self.jobs._write(operation, recover)

    def _confirmation_guard(
        self,
        connection: Connection,
        claim: CollectionClaim,
        plan: LocalPlan,
        existing: LocalJob | None,
    ) -> datetime:
        record = self._locked(connection, claim)
        actor = self._actor(record.actor_ref, record.spec.scope.institution_ids)
        validate_plan_binding(record, plan)
        if record.plan_id != plan.plan_id or record.control_id is None:
            _fail()
        control = (
            connection.execute(
                select(local_control_request)
                .where(local_control_request.c.request_id == record.control_id)
                .with_for_update()
            )
            .mappings()
            .first()
        )
        if (
            control is None
            or control["kind"] != "preview"
            or control["actor_ref"] != record.actor_ref
            or control["result_plan_id"] != plan.plan_id
            or control["idempotency_key_sha256"]
            != sha256(phase_key(record.request_id, "preview").encode()).hexdigest()
            or control["payload_sha256"] != _payload_sha256(PreviewPayload(local_spec(record.spec)))
        ):
            _fail(LocalErrorCode.PLAN_STALE)
        if existing is not None:
            confirmed = connection.execute(
                select(local_plan.c.confirmed_at_utc).where(local_plan.c.plan_id == plan.plan_id)
            ).scalar_one()
            validate_original_job(record, plan, existing, confirmed)
            if record.job_id not in (None, existing.job_id):
                _fail(LocalErrorCode.COMMIT_UNKNOWN)
            return self.clock(connection)
        ready, now = self.readiness.locked_ready(connection, actor, self.clock)
        self._actor(record.actor_ref, record.spec.scope.institution_ids)
        now = self.clock(connection)
        if not ready.heartbeat_at <= now < ready.expires_at:
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)
        if record.lease_expires_at is None or now >= record.lease_expires_at:
            _fail(LocalErrorCode.LEASE_LOST)
        if ready.binding != record.binding or record.job_id is not None:
            _fail(LocalErrorCode.PLAN_STALE)
        if (
            now < record.submitted_at
            or now < plan.created_at_utc
            or now >= record.consent_expires_at
            or now >= plan.expires_at_utc
        ):
            _fail(LocalErrorCode.PLAN_EXPIRED)
        return now

    def confirm(
        self, claim: CollectionClaim, plan: LocalPlan, actor: Principal
    ) -> CollectionRecord:
        authorize(actor, claim.record.spec.scope.institution_ids)
        key = sha256(phase_key(claim.record.request_id, "confirm").encode()).hexdigest()

        def operation(connection: Connection) -> CollectionRecord:
            current = self._actor(claim.record.actor_ref, claim.record.spec.scope.institution_ids)
            job = self.jobs._confirm_plan_tx(
                connection,
                plan.plan_id,
                plan.plan_sha256,
                current,
                key,
                guard=lambda conn, frozen, prior: self._confirmation_guard(
                    conn, claim, frozen, prior
                ),
            )
            return self._save(
                connection, claim, dict(job_id=job.job_id, state="confirmed", safe_error=None)
            )

        def recover(connection: Connection) -> CollectionRecord | None:
            record = self._read(connection, claim.record.request_id)
            if record is None or record.job_id is None or record.plan_id != plan.plan_id:
                return None
            job = self.jobs._confirmed_plan_tx(
                connection, plan.plan_id, plan.plan_sha256, actor, key
            )
            if job is None or job.job_id != record.job_id:
                return None
            confirmed = connection.execute(
                select(local_plan.c.confirmed_at_utc).where(local_plan.c.plan_id == plan.plan_id)
            ).scalar_one()
            validate_original_job(record, plan, job, confirmed)
            return record

        return self.jobs._write(operation, recover)

    def fail(
        self, claim: CollectionClaim, state: CollectionState, error: LocalErrorCode
    ) -> CollectionRecord:
        if state not in (CollectionState.FAILED, CollectionState.UNKNOWN, CollectionState.EXPIRED):
            _fail()

        def operation(connection: Connection) -> CollectionRecord:
            self._locked(connection, claim)
            return self._save(connection, claim, dict(state=state.value, safe_error=error.value))

        return self.jobs._write(
            operation, lambda connection: self._terminal_readback(connection, claim, state, error)
        )

    def _terminal_readback(
        self,
        connection: Connection,
        claim: CollectionClaim,
        state: CollectionState,
        error: LocalErrorCode | None,
    ) -> CollectionRecord | None:
        record = self._read(connection, claim.record.request_id)
        return (
            record
            if record
            and record.state is state
            and record.safe_error is error
            and record.owner is None
            else None
        )

    def complete(
        self, claim: CollectionClaim, receipt: DashboardDatasetReceipt
    ) -> CollectionRecord:
        receipt.__post_init__()

        def operation(connection: Connection) -> CollectionRecord:
            record = self._locked(connection, claim)
            actor = self._actor(record.actor_ref, record.spec.scope.institution_ids)
            ready, now = self.readiness.locked_ready(connection, actor, self.clock)
            self._actor(record.actor_ref, record.spec.scope.institution_ids)
            now = self.clock(connection)
            if not ready.heartbeat_at <= now < ready.expires_at:
                _fail(LocalErrorCode.SOURCE_INCOMPLETE)
            if record.lease_expires_at is None or now >= record.lease_expires_at:
                _fail(LocalErrorCode.LEASE_LOST)
            if ready.binding != record.binding:
                _fail(LocalErrorCode.PLAN_STALE)
            if (
                receipt.build_id != record.build_id
                or receipt.actor_ref != record.actor_ref
                or receipt.scope_sha256 != record.scope_sha256
                or record.job_id is None
            ):
                _fail()
            proof = (
                connection.execute(
                    select(local_dashboard_publication).where(
                        local_dashboard_publication.c.snapshot_id == receipt.snapshot_id
                    )
                )
                .mappings()
                .first()
            )
            if proof is None or any(
                proof[field] != getattr(receipt, field) for field in proof.keys()
            ):
                _fail(LocalErrorCode.COMMIT_UNKNOWN)
            return self._save(
                connection,
                claim,
                dict(
                    state="succeeded",
                    dashboard_snapshot_id=receipt.snapshot_id,
                    receipt_id=receipt.receipt_id,
                    receipt_sha256=receipt.receipt_sha256,
                    safe_error=None,
                ),
            )

        def recover(connection: Connection) -> CollectionRecord | None:
            record = self._terminal_readback(connection, claim, CollectionState.SUCCEEDED, None)
            return (
                record
                if record
                and record.snapshot_id == receipt.snapshot_id
                and record.receipt_sha256 == receipt.receipt_sha256
                else None
            )

        return self.jobs._write(operation, recover)
