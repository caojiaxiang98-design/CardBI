"""Short MySQL ledger transactions; no source, file, ODS or publication authority."""

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
import json
import re
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import Connection, Engine, and_, select
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from cardbi.contracts.access import Principal
from cardbi.local_validation.contracts import LocalErrorCode, LocalLaunchKind, LocalPolicy
from cardbi.local_validation.repository import LocalRepositoryError, _fail
from ..collection_contracts import authorize
from .schema import events, runs, units

Row = Mapping[Any, Any]
_TERMINAL = ("ready", "failed", "unknown")
_ACTIONS = {kind.value for kind in LocalLaunchKind} | {
    "submitted", "claimed", "lease_expired", "unit_ready", "unit_reused", "unit_failed",
    "unit_unknown", "run_ready", "run_failed", "run_unknown", "unit_reused_existing",
    "unknown_released",
}
_PUBLIC_RUN = ("run_id", "actor_ref", "window_start", "window_end", "institution_ids",
               "state", "created_at_utc", "updated_at_utc", "report_id", "safe_error",
               "parent_run_id")
_PUBLIC_UNIT = ("unit_id", "run_id", "attempt_id", "institution_id", "business_date", "state",
                "prior_attempt_id", "reused_attempt_id", "raw_sha256", "safe_error",
                "reserved_at_utc", "source_slot")


def _token(value: str, size: int = 32) -> None:
    if not isinstance(value, str) or re.fullmatch(f"[0-9a-f]{{{size}}}", value) is None:
        _fail(LocalErrorCode.PLAN_STALE)


def _safe_error(value: str | None) -> None:
    if value is not None and value not in {code.value for code in LocalErrorCode}:
        _fail(LocalErrorCode.SCHEMA_DRIFT)


def _owned(row: Row, owner: str, fence: int | None, now: datetime) -> bool:
    return bool(row["state"] == "running" and row["owner"] == owner
                and (fence is None or type(fence) is int and fence > 0 and row["fence"] == fence)
                and row["lease_expires_at_utc"] is not None
                and row["lease_expires_at_utc"] > now)


def _view(row: Row, members: list[Row], *, worker: bool = False) -> dict[str, Any]:
    def clean(value: Any) -> Any:
        return value.isoformat() if isinstance(value, (date, datetime)) and not worker else value
    result = {name: clean(row.get(name)) for name in _PUBLIC_RUN}
    result.update(nonformal=True, coverage="unverified", authoritative_total=None)
    result["units"] = [{name: clean(unit.get(name)) for name in _PUBLIC_UNIT} for unit in members]
    if worker:
        result.update(owner=row["owner"], fence=row["fence"],
                      lease_expires_at_utc=row["lease_expires_at_utc"])
    return result


class LocalRunRepository:
    def __init__(self, engine: Engine, clock: Callable[[], datetime] | None = None) -> None:
        self.engine = engine.execution_options(isolation_level="REPEATABLE READ")
        self.clock = clock or (lambda: datetime.now(UTC))

    def _now(self) -> datetime:
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() != timedelta(0):
            _fail(LocalErrorCode.SCHEMA_DRIFT)
        return now

    @contextmanager
    def _tx(self, *, slot: bool = False) -> Iterator[Connection]:
        try:
            with self.engine.begin() as connection:
                yield connection
        except IntegrityError:
            raise LocalRepositoryError(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED if slot
                                       else LocalErrorCode.COMMIT_UNKNOWN) from None
        except SQLAlchemyError:
            raise LocalRepositoryError(LocalErrorCode.COMMIT_UNKNOWN) from None

    def _row(self, connection: Connection, identity: str, *, lock: bool = True) -> Row:
        query = select(runs).where(runs.c.run_id == identity)
        row = connection.execute(query.with_for_update() if lock else query).mappings().first()
        if row is None:
            _fail(LocalErrorCode.SOURCE_INCOMPLETE, 404)
        return row

    def _units(self, connection: Connection, identity: str) -> list[Row]:
        return list(connection.execute(select(units).where(units.c.run_id == identity)
                    .order_by(units.c.institution_id, units.c.business_date)).mappings().all())

    def _actor(self, row: Row, actor: Principal) -> None:
        authorize(actor, tuple(row["institution_ids"]))
        if row["actor_ref"] != actor.actor_ref:
            _fail(LocalErrorCode.UNAUTHORIZED, 403)

    def _audit(self, connection: Connection, row: Row, action: str, now: datetime,
               unit_id: str | None = None) -> None:
        connection.execute(events.insert().values(event_id=uuid4().hex, run_id=row["run_id"],
            actor_ref=row["actor_ref"], unit_id=unit_id, action=action, created_at_utc=now))

    def _scope(self, actor: Principal, spec: dict[str, Any]) -> tuple[date, date, list[str]]:
        authorize(actor, ())
        if (type(spec) is not dict or set(spec) != {
                "start_date", "end_date", "institution_ids", "accepted_once"}
                or spec["accepted_once"] is not True):
            _fail(LocalErrorCode.PLAN_STALE)
        try:
            start, end = date.fromisoformat(spec["start_date"]), date.fromisoformat(spec["end_date"])
        except (ValueError, TypeError):
            _fail(LocalErrorCode.PLAN_STALE)
        scope = spec["institution_ids"]
        policy = LocalPolicy()
        if (type(scope) is not list or not scope or any(type(i) is not str for i in scope)
                or len(scope) != len(set(scope)) or not set(scope) <= set(policy.institution_ids)
                or spec["start_date"] != start.isoformat() or spec["end_date"] != end.isoformat()
                or not 1 <= (end - start).days + 1 <= policy.max_days
                or ((end - start).days + 1) * len(scope) > policy.max_units
                or end >= self._now().astimezone(ZoneInfo(policy.source_timezone)).date()
                or start <= policy.frozen_window.end and end >= policy.frozen_window.start):
            _fail(LocalErrorCode.PLAN_STALE)
        authorize(actor, tuple(scope))
        return start, end, sorted(scope)

    def submit(self, actor: Principal, specdict: dict[str, Any], key: str,
               retry_of: str | None = None) -> dict[str, Any]:
        start, end, scope = self._scope(actor, specdict)
        if not isinstance(key, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key) is None:
            _fail(LocalErrorCode.PLAN_STALE)
        if retry_of is not None:
            _token(retry_of)
        key_hash = sha256(key.encode()).hexdigest()
        payload = sha256(json.dumps([start.isoformat(), end.isoformat(), scope, True, retry_of],
                                   separators=(",", ":")).encode()).hexdigest()
        identity = sha256((actor.actor_ref + ":" + key_hash).encode()).hexdigest()[:32]
        now = self._now()
        with self._tx() as connection:
            # Unique actor/key no-op serializes concurrent identical submissions.
            statement = insert(runs).values(run_id=identity, actor_ref=actor.actor_ref,
                idempotency_key_sha256=key_hash, payload_sha256=payload, window_start=start,
                window_end=end, institution_ids=scope, state="queued", owner=None, fence=0,
                lease_seconds=60, lease_expires_at_utc=None, created_at_utc=now,
                updated_at_utc=now, report_id=None, safe_error=None, parent_run_id=retry_of)
            connection.execute(statement.on_duplicate_key_update(run_id=identity))
            row = self._row(connection, identity)
            if row["payload_sha256"] != payload or row["parent_run_id"] != retry_of:
                _fail(LocalErrorCode.PLAN_STALE)
            members = self._units(connection, identity)
            if members:
                return _view(row, members)
            # InnoDB REPEATABLE READ next-key locks serialize bounded admission.
            active = connection.execute(select(runs.c.run_id).where(and_(
                runs.c.state.in_(("queued", "running")), runs.c.run_id != identity))
                .order_by(runs.c.state, runs.c.created_at_utc, runs.c.run_id)
                .limit(LocalPolicy().queue_limit).with_for_update()).mappings().all()
            if len(active) >= LocalPolicy().queue_limit:
                _fail(LocalErrorCode.LIMIT_EXCEEDED)
            previous: dict[tuple[str, date], Row] = {}
            if retry_of is not None:
                parent = self._row(connection, retry_of)
                self._actor(parent, actor)
                if (parent["state"] not in ("failed", "unknown") or parent["window_start"] != start
                        or parent["window_end"] != end or parent["institution_ids"] != scope):
                    _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
                previous = {(u["institution_id"], u["business_date"]): u
                            for u in self._units(connection, retry_of)}
            members = []
            for institution in scope:
                for offset in range((end - start).days + 1):
                    day = start + timedelta(days=offset)
                    prior = previous.get((institution, day))
                    member = dict(unit_id=uuid4().hex, run_id=identity, attempt_id=uuid4().hex,
                        institution_id=institution, business_date=day, state="pending",
                        prior_attempt_id=prior["attempt_id"] if prior else None,
                        reused_attempt_id=None, raw_sha256=None, safe_error=None,
                        source_slot=None, reserved_at_utc=None)
                    connection.execute(units.insert().values(**member))
                    members.append(member)
            self._audit(connection, row, "submitted", now)
            return _view(row, members)

    def get(self, run_id: str, actor: Principal) -> dict[str, Any]:
        authorize(actor, ())
        _token(run_id)
        with self._tx() as connection:
            row = self._row(connection, run_id, lock=False)
            self._actor(row, actor)
            return _view(row, self._units(connection, run_id))

    def list(self, actor: Principal) -> tuple[dict[str, Any], ...]:
        authorize(actor, ())
        with self._tx() as connection:
            rows = connection.execute(select(runs).where(runs.c.actor_ref == actor.actor_ref)
                .order_by(runs.c.created_at_utc.desc(), runs.c.run_id).limit(20)).mappings().all()
            result = []
            for row in rows:
                if set(row["institution_ids"]) <= set(actor.institution_ids):
                    result.append(_view(row, self._units(connection, row["run_id"])))
            return tuple(result)

    def claim(self, worker_id: str, lease_seconds: int = 60) -> dict[str, Any] | None:
        if (not isinstance(worker_id, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", worker_id) is None
                or type(lease_seconds) is not int or not 5 <= lease_seconds <= 300):
            _fail(LocalErrorCode.PLAN_STALE)
        now = self._now()
        with self._tx() as connection:
            stale = connection.execute(select(runs).where(and_(runs.c.state == "running",
                runs.c.lease_expires_at_utc <= now)).order_by(runs.c.run_id).limit(1)
                .with_for_update(skip_locked=True)).mappings().first()
            if stale:
                connection.execute(units.update().where(and_(units.c.run_id == stale["run_id"],
                    units.c.state == "reserved")).values(state="unknown", safe_error="LEASE_LOST"))
                connection.execute(runs.update().where(runs.c.run_id == stale["run_id"])
                    .values(state="unknown", owner=None, lease_expires_at_utc=None,
                            safe_error="LEASE_LOST", updated_at_utc=now))
                self._audit(connection, stale, "lease_expired", now)
            row = connection.execute(select(runs).where(runs.c.state == "queued")
                .order_by(runs.c.created_at_utc, runs.c.run_id).limit(1)
                .with_for_update(skip_locked=True)).mappings().first()
            if row is None:
                return None
            now = self._now()
            if now >= row["created_at_utc"] + timedelta(seconds=LocalPolicy().preview_ttl_seconds):
                connection.execute(runs.update().where(runs.c.run_id == row["run_id"])
                    .values(state="failed", safe_error="PLAN_EXPIRED", updated_at_utc=now))
                self._audit(connection, row, "run_failed", now)
                return None
            changes = dict(state="running", owner=uuid4().hex, fence=row["fence"] + 1,
                lease_seconds=lease_seconds, lease_expires_at_utc=now + timedelta(seconds=lease_seconds),
                updated_at_utc=now)
            connection.execute(runs.update().where(runs.c.run_id == row["run_id"]).values(**changes))
            self._audit(connection, row, "claimed", now)
            return _view({**row, **changes}, self._units(connection, row["run_id"]), worker=True)

    def renew(self, run_id: str, owner: str, fence: int) -> bool:
        _token(run_id)
        _token(owner)
        with self._tx() as connection:
            row = self._row(connection, run_id)
            now = self._now()
            if not _owned(row, owner, fence, now):
                return False
            expiry = max(row["lease_expires_at_utc"], now + timedelta(seconds=row["lease_seconds"]))
            connection.execute(runs.update().where(runs.c.run_id == run_id)
                .values(lease_expires_at_utc=expiry, updated_at_utc=now))
            return True

    def _unit_lease(self, connection: Connection, attempt_id: str, owner: str,
                    fence: int | None) -> tuple[Row, Row, datetime]:
        _token(attempt_id)
        _token(owner)
        query = select(units).where(units.c.attempt_id == attempt_id)
        hint = connection.execute(query).mappings().first()
        if hint is None:
            _fail(LocalErrorCode.SOURCE_INCOMPLETE, 404)
        row = self._row(connection, hint["run_id"])
        now = self._now()
        if not _owned(row, owner, fence, now):
            _fail(LocalErrorCode.LEASE_LOST)
        unit = connection.execute(query.with_for_update()).mappings().first()
        if unit is None:
            _fail(LocalErrorCode.SOURCE_INCOMPLETE, 404)
        return row, unit, now

    def reserve_launch(self, attempt_id: str, owner: str, *,
                       fence: int | None = None) -> dict[str, Any]:
        with self._tx(slot=True) as connection:
            row, unit, now = self._unit_lease(connection, attempt_id, owner, fence)
            if unit["state"] != "pending" or unit["source_slot"] is not None:
                _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
            if row["parent_run_id"] is None:
                # Current locking read: a fresh root POST is not renewed consent
                # for a previously launched failure, even after cleanup release.
                previous = connection.execute(select(units.c.unit_id).where(and_(
                    units.c.institution_id == unit["institution_id"],
                    units.c.business_date == unit["business_date"],
                    units.c.unit_id != unit["unit_id"],
                    units.c.reserved_at_utc.is_not(None),
                    units.c.state.in_(("failed", "unknown")),
                )).order_by(units.c.unit_id).limit(1).with_for_update()).mappings().first()
                if previous is not None:
                    _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
            connection.execute(units.update().where(units.c.unit_id == unit["unit_id"])
                .values(state="reserved", source_slot=1, reserved_at_utc=now))
            self._audit(connection, row, "reserved", now, unit["unit_id"])
            return {**{name: unit.get(name) for name in _PUBLIC_UNIT}, "state": "reserved",
                    "source_slot": 1, "reserved_at_utc": now,
                    "run_created_at_utc": row["created_at_utc"], "owner": owner, "fence": row["fence"]}

    def event(self, attempt_id: str, owner: str, action: str) -> None:
        if not isinstance(action, str) or action not in _ACTIONS:
            _fail(LocalErrorCode.SCHEMA_DRIFT)
        with self._tx() as connection:
            row, unit, now = self._unit_lease(connection, attempt_id, owner, None)
            if unit["state"] != "reserved":
                _fail(LocalErrorCode.PLAN_STALE)
            self._audit(connection, row, action, now, unit["unit_id"])

    def reuse_existing(self, attempt_id: str, owner: str, *, source_attempt_id: str,
                       raw_sha256: str, fence: int) -> None:
        """Worker-only validated-file handoff, not file/cleanup authenticity proof.

        Caller must authenticate original actor, scope, binding, bytes and cleanup
        through the strict private loader before invoking this port.
        """
        _token(source_attempt_id)
        _token(raw_sha256, 64)
        with self._tx() as connection:
            row, unit, now = self._unit_lease(connection, attempt_id, owner, fence)
            if unit["state"] != "pending" or unit["source_slot"] is not None:
                _fail(LocalErrorCode.PLAN_STALE)
            connection.execute(units.update().where(units.c.unit_id == unit["unit_id"])
                .values(state="reused", reused_attempt_id=source_attempt_id,
                        raw_sha256=raw_sha256, safe_error=None, source_slot=None))
            self._audit(connection, row, "unit_reused_existing", now, unit["unit_id"])

    def release_unknown(self, attempt_id: str, actor_ref: str, *,
                        containment_verified: bool, active_process_count: int) -> None:
        """Worker-only fresh native-inspector result; never resumes an old attempt.

        Booleans are not a native inspection implementation. The trusted worker
        must inspect the exact attempt immediately before calling this method.
        """
        _token(attempt_id)
        if (containment_verified is not True or type(active_process_count) is not int
                or active_process_count != 0):
            _fail(LocalErrorCode.CLEANUP_UNKNOWN)
        with self._tx() as connection:
            query = select(units).where(units.c.attempt_id == attempt_id)
            hint = connection.execute(query).mappings().first()
            if hint is None:
                _fail(LocalErrorCode.SOURCE_INCOMPLETE, 404)
            row = self._row(connection, hint["run_id"])
            unit = connection.execute(query.with_for_update()).mappings().first()
            if row["actor_ref"] != actor_ref:
                _fail(LocalErrorCode.UNAUTHORIZED, 403)
            if unit is None or unit["state"] != "unknown" or row["state"] not in _TERMINAL:
                _fail(LocalErrorCode.CLEANUP_UNKNOWN)
            connection.execute(units.update().where(units.c.unit_id == unit["unit_id"])
                .values(source_slot=None))
            self._audit(connection, row, "unknown_released", self._now(), unit["unit_id"])

    def finish_unit(self, attempt_id: str, owner: str, *, state: str,
                    raw_sha256: str | None = None, reused_attempt_id: str | None = None,
                    safe_error: str | None = None, cleanup_confirmed: bool = False,
                    confirmed_cleanup: bool | None = None, fence: int | None = None) -> None:
        if confirmed_cleanup is not None:
            cleanup_confirmed = confirmed_cleanup
        if state not in ("ready", "reused", "failed", "unknown") or type(cleanup_confirmed) is not bool:
            _fail(LocalErrorCode.PLAN_STALE)
        _safe_error(safe_error)
        if raw_sha256 is not None:
            _token(raw_sha256, 64)
        if reused_attempt_id is not None:
            _token(reused_attempt_id)
        if state in ("ready", "reused") and (raw_sha256 is None or not cleanup_confirmed or safe_error):
            _fail(LocalErrorCode.CLEANUP_UNKNOWN)
        with self._tx() as connection:
            row, unit, now = self._unit_lease(connection, attempt_id, owner, fence)
            if state == "reused":
                if (unit["state"] != "pending" or reused_attempt_id is None
                        or unit["prior_attempt_id"] is None):
                    _fail(LocalErrorCode.PLAN_STALE)
                prior = connection.execute(select(units).where(
                    units.c.attempt_id == unit["prior_attempt_id"]))
                prior_row = prior.mappings().first()
                if (prior_row is None or prior_row["run_id"] != row["parent_run_id"]
                        or prior_row["state"] not in ("ready", "reused")
                        or (prior_row["reused_attempt_id"] or prior_row["attempt_id"]) != reused_attempt_id
                        or prior_row["source_slot"] is not None or prior_row["raw_sha256"] != raw_sha256
                        or prior_row["institution_id"] != unit["institution_id"]
                        or prior_row["business_date"] != unit["business_date"]):
                    _fail(LocalErrorCode.PLAN_STALE)
            elif unit["state"] not in ("pending", "reserved") or (
                    state == "ready" and unit["state"] != "reserved") or reused_attempt_id:
                _fail(LocalErrorCode.PLAN_STALE)
            slot = None if state != "unknown" and cleanup_confirmed else unit["source_slot"]
            connection.execute(units.update().where(units.c.unit_id == unit["unit_id"])
                .values(state=state, raw_sha256=raw_sha256, reused_attempt_id=reused_attempt_id,
                        safe_error=safe_error, source_slot=slot))
            self._audit(connection, row, "unit_" + state, now, unit["unit_id"])

    def finish_run(self, run_id: str, owner: str, fence: int, *, state: str,
                   report_id: str | None = None, safe_error: str | None = None) -> None:
        _token(run_id)
        _token(owner)
        _safe_error(safe_error)
        if report_id is not None:
            _token(report_id, 64)
        if state not in _TERMINAL or state == "ready" and (report_id is None or safe_error):
            _fail(LocalErrorCode.PLAN_STALE)
        with self._tx() as connection:
            row = self._row(connection, run_id)
            now = self._now()
            if not _owned(row, owner, fence, now):
                _fail(LocalErrorCode.LEASE_LOST)
            members = self._units(connection, run_id)
            if (any(u["state"] == "reserved" for u in members)
                    or state == "ready" and (not members or any(
                        u["state"] not in ("ready", "reused") or u["source_slot"] is not None
                        for u in members))):
                _fail(LocalErrorCode.CLEANUP_UNKNOWN)
            connection.execute(runs.update().where(runs.c.run_id == run_id)
                .values(state=state, report_id=report_id, safe_error=safe_error,
                        owner=None, lease_expires_at_utc=None, updated_at_utc=now))
            self._audit(connection, row, "run_" + state, now)


Repo = LocalRunRepository
