"""Bounded typed control persistence on the existing local queue gate.

Metadata candidates are never authenticated inputs. Native/file work belongs
outside transactions; coordinated effects use the queue repository's TX hooks.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json

from sqlalchemy import Connection, Engine, RowMapping, and_, exists, or_, select

from cardbi.contracts.report_input import DateWindow, SnapshotContractError, _digest, _utc
from cardbi.contracts.report_metrics import ReportFilters
from cardbi.contracts.access import ApplicationRole, Principal
from cardbi.local_validation.api_models import Pagination, decode_path_id
from cardbi.local_validation.contracts import (
    LocalAttempt,
    LocalAttemptState,
    LocalCleanupProof,
    LocalDimension,
    LocalDimensionOption,
    LocalDimensionOptions,
    LocalErrorCode,
    LocalInputReceipt,
    LocalJob,
    LocalJobState,
    LocalLaunchKey,
    LocalMerchantKey,
    LocalPlan,
    LocalPolicy,
    LocalReportSpec,
    LocalRetryReason,
    LocalTransition,
)
from cardbi.local_validation.control_contracts import (
    ControlKind,
    ControlState,
    ControlTerminalState,
    CoverageState,
    DimensionsPayload,
    LocalControlClaim,
    LocalControlPayload,
    LocalControlStatus,
    LocalControlWork,
    LocalCoverage,
    LocalCoverageUnit,
    LocalDimensionsResult,
    LocalJobSummary,
    LocalPage,
    LocalQueuedPreflight,
    LocalReportPointerCandidate,
    PreviewPayload,
    ReconcilePayload,
    ResumePayload,
    RetryPayload,
    local_control_policy_sha256,
)
from cardbi.local_validation.ports import LocalActorAuthority
from cardbi.local_validation.report_builder import local_report_request_sha256
from cardbi.reporting.reconciliation import local_report_identity
from cardbi.local_validation.repository import (
    LocalRepositoryError as LocalRepositoryError,
    MySqlLocalJobRepository,
    _fail,
    _source_id,
)
from cardbi.local_validation.schema import (
    local_control_request,
    local_control_value,
    local_event,
    local_input_version,
    local_job,
    local_plan,
    local_report_pointer,
    local_report_snapshot,
    local_source_attempt,
    local_source_unit,
)


def _event_id(domain: str, *parts: str | int) -> str:
    encoded = json.dumps([domain, *parts], ensure_ascii=False, separators=(",", ":"))
    return sha256(b"cardbi.local-control-event.v1\n" + encoded.encode("utf-8")).hexdigest()


_FILTER_COLUMNS = {
    "payment_channel_id": "payment_channel_ids",
    "owning_channel_id": "owning_channel_ids",
    "currency": "currencies",
    "card_type": "card_types",
    "payment_type_id": "payment_type_ids",
    "three_ds_tag": "three_ds_tags",
}
type _ValueRow = tuple[str, str, str, str]


def _selection_rows(spec: LocalReportSpec) -> tuple[_ValueRow, ...]:
    PreviewPayload(spec)
    values = [("SCOPE_INSTITUTION", "INSTITUTION", i, "") for i in spec.institution_ids]
    values.extend(
        ("FILTER", dim, "", value)
        for dim, attr in _FILTER_COLUMNS.items()
        for value in getattr(spec.filters, attr)
    )
    values.extend(
        ("MERCHANT", "merchant", k.institution_id, k.merchant_id) for k in spec.merchant_keys
    )
    return tuple(sorted(values))


def _spec_from_rows(
    window: DateWindow, comparison: DateWindow | None, rows: tuple[_ValueRow, ...]
) -> LocalReportSpec:
    institutions = tuple(sorted(r[2] for r in rows if r[0] == "SCOPE_INSTITUTION"))
    selected = {
        attr: tuple(r[3] for r in rows if r[0] == "FILTER" and r[1] == dim)
        for dim, attr in _FILTER_COLUMNS.items()
    }
    spec = LocalReportSpec(
        window,
        comparison,
        institutions,
        ReportFilters(
            window=window,
            institution_ids=institutions,
            merchant_ids=(),
            transaction_types=(),
            **selected,
        ),
        tuple(LocalMerchantKey(r[2], r[3]) for r in rows if r[0] == "MERCHANT"),
    )
    if _selection_rows(spec) != tuple(sorted(rows)):
        _fail(LocalErrorCode.SCHEMA_DRIFT)
    return spec


def _option_rows(options: tuple[LocalDimensionOption, ...]) -> tuple[_ValueRow, ...]:
    result: set[_ValueRow] = set()
    for option in options:
        option.__post_init__()
        merchant = option.merchant_key
        if (option.dimension is LocalDimension.MERCHANT) != (merchant is not None):
            _fail(LocalErrorCode.DIMENSIONS_NOT_READY)
        if merchant is not None and merchant.merchant_id != option.value:
            _fail(LocalErrorCode.DIMENSIONS_NOT_READY)
        result.add(
            (
                "OPTION",
                option.dimension.value,
                merchant.institution_id if merchant else "",
                option.value,
            )
        )
        if len(result) > 10_000:
            _fail(LocalErrorCode.LIMIT_EXCEEDED)
    return tuple(sorted(result, key=lambda r: (r[1], r[2], r[3])))


def _payload_sha256(payload: LocalControlPayload) -> str:
    payload.__post_init__()
    if isinstance(payload, (PreviewPayload, DimensionsPayload)):
        spec = payload.spec
        values: object = [
            payload.kind.value,
            payload.plan_id if isinstance(payload, DimensionsPayload) else None,
            spec.window.start.isoformat(),
            spec.window.end.isoformat(),
            spec.comparison_window.start.isoformat() if spec.comparison_window else None,
            spec.comparison_window.end.isoformat() if spec.comparison_window else None,
            _selection_rows(spec),
        ]
    elif isinstance(payload, RetryPayload):
        values = [
            payload.kind.value,
            payload.attempt_id,
            payload.reason.value,
            payload.remote_risk_accepted,
        ]
    elif isinstance(payload, ReconcilePayload):
        values = [payload.kind.value, payload.attempt_id]
    else:
        values = [payload.kind.value, payload.job_id]
    data = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
    return sha256(b"cardbi.local-control-payload.v1\n" + data.encode("utf-8")).hexdigest()


def _request_id(actor: str, kind: str, key: str) -> str:
    if (
        type(key) is not str
        or not 1 <= len(key) <= 128
        or any(ord(c) < 32 or ord(c) == 127 for c in key)
    ):
        _fail(LocalErrorCode.PLAN_STALE)
    return _event_id("request", actor, kind, sha256(key.encode("utf-8")).hexdigest())


@dataclass(frozen=True, slots=True, repr=False)
class _ControlEvent:
    event_id: str
    actor_ref: str
    action: str
    object_ref: str
    safe_code: LocalErrorCode | None
    correlation_id: str
    occurred_at_utc: datetime


@dataclass(frozen=True, slots=True, repr=False)
class _Chain:
    request: _ControlEvent
    claim: _ControlEvent | None
    claim_ordinal: int
    renew_ordinal: int
    lease_expires_at_utc: datetime | None
    terminal: _ControlEvent | None
    exhausted: bool
    last_at_utc: datetime


_REQUEST_ACTIONS = frozenset(
    "control_requested_" + kind
    for kind in (
        "preview",
        "dimensions",
        "retry_preview",
        "reconcile_local",
        "resume_offline",
    )
)
_TERMINAL_ACTIONS = frozenset(
    "control_" + state
    for state in (
        "completed",
        "reconciled",
        "unknown",
        "failed",
        "expired",
    )
)


def _validate_chain(events: tuple[_ControlEvent, ...], now: datetime) -> _Chain:
    """Reconstruct identities by contiguous ordinals, never SQL ordering ties."""
    _utc(now)
    if not events or len(events) > 256 or len({e.event_id for e in events}) != len(events):
        _fail(LocalErrorCode.LIMIT_EXCEEDED)
    requests = tuple(e for e in events if e.action in _REQUEST_ACTIONS)
    if len(requests) != 1:
        _fail(LocalErrorCode.SCHEMA_DRIFT)
    request = requests[0]
    for event in events:
        _utc(event.occurred_at_utc)
        if (
            event.correlation_id != request.event_id
            or event.occurred_at_utc > now
            or event.occurred_at_utc < request.occurred_at_utc
        ):
            _fail(LocalErrorCode.PLAN_STALE)
    remaining = {e.event_id: e for e in events if e != request}
    terminal = remaining.pop(_event_id("terminal", request.event_id), None)
    current = None
    n = m = 0
    last = request.occurred_at_utc
    deadline = None
    while (
        candidate := remaining.pop(_event_id("claim", request.event_id, n + 1), None)
    ) is not None:
        if (
            candidate.action != "control_claimed"
            or candidate.object_ref != request.event_id
            or candidate.safe_code is not None
            or candidate.occurred_at_utc < last
            or (deadline is not None and candidate.occurred_at_utc < deadline)
        ):
            _fail(LocalErrorCode.LEASE_LOST)
        current = candidate
        n += 1
        m = 0
        last = candidate.occurred_at_utc
        deadline = last + timedelta(seconds=30)
        while (
            renew := remaining.pop(_event_id("renew", current.event_id, m + 1), None)
        ) is not None:
            if (
                renew.action != "control_renewed"
                or renew.object_ref != current.event_id
                or renew.actor_ref != current.actor_ref
                or renew.safe_code is not None
                or not last <= renew.occurred_at_utc < deadline
            ):
                _fail(LocalErrorCode.LEASE_LOST)
            last = renew.occurred_at_utc
            deadline = last + timedelta(seconds=30)
            m += 1
    if remaining:
        _fail(LocalErrorCode.SCHEMA_DRIFT)
    if terminal is not None:
        if (
            terminal.action not in _TERMINAL_ACTIONS
            or terminal.occurred_at_utc < last
            or terminal.object_ref != (current.event_id if current else request.event_id)
            or (
                current is not None
                and (
                    terminal.actor_ref != current.actor_ref
                    or deadline is None
                    or terminal.occurred_at_utc >= deadline
                )
            )
            or (current is None and terminal.action != "control_expired")
        ):
            _fail(LocalErrorCode.LEASE_LOST)
        last = terminal.occurred_at_utc
    return _Chain(request, current, n, m, deadline, terminal, len(events) == 256, last)


def _key_digest(key: str) -> str:
    _request_id("validation", "preview", key)
    return sha256(key.encode("utf-8")).hexdigest()


def _page(page: Pagination) -> None:
    if not isinstance(page, Pagination):
        _fail(LocalErrorCode.LIMIT_EXCEEDED)
    LocalPage((), page.limit, page.offset, False)


def _coverage_state(
    committed_at: datetime | None,
    attempt_state: LocalAttemptState | None,
    historical: bool,
    now: datetime,
    policy: LocalPolicy,
    *,
    active: bool = True,
    reserved_at: datetime | None = None,
    key: LocalLaunchKey | None = None,
) -> CoverageState:
    if active and attempt_state is not None:
        if attempt_state in (
            LocalAttemptState.UNKNOWN,
            LocalAttemptState.LAUNCH_RESERVED,
            LocalAttemptState.CHILD_CONTAINED,
        ):
            return CoverageState.BLOCKED
        if attempt_state in (
            LocalAttemptState.PLANNED,
            LocalAttemptState.LAUNCHED,
            LocalAttemptState.EXTRACTED,
        ):
            return CoverageState.IN_FLIGHT
    if committed_at is not None:
        return (
            CoverageState.EXPIRED
            if now >= committed_at + timedelta(days=policy.data_retention_days)
            else CoverageState.COMMITTED
        )
    # The exact conservative legacy protection already enforced by C, not data
    # inferred from absent files or a fabricated reusable input.
    if (
        key is not None
        and key.institution_id == "100570000001"
        and key.business_date.isoformat() == "2026-08-09"
    ):
        return CoverageState.BLOCKED
    if active and attempt_state is not None:
        return CoverageState.BLOCKED
    if reserved_at is None and attempt_state in (
        LocalAttemptState.FAILED,
        LocalAttemptState.CANCELLED,
        LocalAttemptState.TIMED_OUT,
    ):
        return CoverageState.MISSING
    return (
        CoverageState.BLOCKED if historical or attempt_state is not None else CoverageState.MISSING
    )


def _validate_result_stamp(header: Mapping[str, object] | RowMapping, plan: LocalPlan) -> None:
    """Bind stored promotion metadata; this does not authenticate protected input files."""
    expected = {
        "result_plan_id": plan.plan_id,
        "coverage_generation": plan.coverage_generation,
        "binding_generation": plan.binding_generation,
        "artifact_sha256": plan.artifact_sha256,
        "capability_sha256": plan.capability_sha256,
        "policy_sha256": local_control_policy_sha256(plan.policy),
    }
    if any(header.get(key) != value for key, value in expected.items()):
        _fail(LocalErrorCode.PLAN_STALE)
    if type(header.get("result_complete")) is not bool or header["result_complete"] != all(
        unit.input_receipt is not None for unit in plan.units
    ):
        _fail(LocalErrorCode.PLAN_STALE)
    checked = header.get("checked_at_utc")
    _utc(checked)
    if not isinstance(checked, datetime) or checked < plan.created_at_utc:
        _fail(LocalErrorCode.PLAN_STALE)


class MySqlLocalControlRepository:
    """Web metadata queue and Worker control adapter; no source/file dependency."""

    def __init__(
        self,
        engine: Engine,
        *,
        actor_authority: LocalActorAuthority | None = None,
        policy: LocalPolicy | None = None,
        clock: Callable[[], datetime] | None = None,
        job_repository: MySqlLocalJobRepository | None = None,
    ) -> None:
        self.engine = engine
        self._jobs = job_repository or MySqlLocalJobRepository(engine)
        if self._jobs.engine is not engine:
            _fail(LocalErrorCode.PLAN_STALE)
        self._authority = actor_authority
        self._policy = policy or LocalPolicy()
        self._clock = clock or (lambda: datetime.now(UTC))

    def _now(self) -> datetime:
        now = self._clock()
        _utc(now)
        return now

    def record_html_download(self, snapshot_id: str, actor: Principal, correlation_id: str) -> None:
        """Confirm authorized release, never client receipt, before returning.

        Artifact authentication/expiry stays on the published READ boundary.
        CONTROL independently binds current authority and frozen publication
        metadata; historical snapshots need no current-pointer association.
        """
        _digest(snapshot_id)
        if (
            type(correlation_id) is not str
            or len(correlation_id) != 32
            or any(c not in "0123456789abcdef" for c in correlation_id)
        ):
            _fail(LocalErrorCode.PLAN_STALE)
        if not isinstance(actor, Principal):
            _fail(LocalErrorCode.UNAUTHORIZED, 403)
        actor.__post_init__()
        action = "html_download_authorized"
        identity = _event_id(action, correlation_id, actor.actor_ref, snapshot_id)
        expected: _ControlEvent | None = None

        def authorize(connection: Connection) -> tuple[datetime, datetime]:
            try:
                current = self._principal(actor.actor_ref)
            except LookupError:
                _fail(LocalErrorCode.UNAUTHORIZED, 403)
            if current != actor:
                _fail(LocalErrorCode.UNAUTHORIZED, 403)
            now = self._now()
            row = (
                connection.execute(
                    select(
                        local_report_snapshot.c.snapshot_id,
                        local_report_snapshot.c.mode,
                        local_report_snapshot.c.state,
                        local_report_snapshot.c.frozen_at_utc,
                        local_report_snapshot.c.published_at_utc,
                        local_report_snapshot.c.publication_receipt_id,
                        local_report_snapshot.c.request_sha256,
                        local_report_snapshot.c.report_id,
                        local_job.c.actor_ref.label("owner_actor_ref"),
                        local_job.c.plan_id,
                        local_plan.c.actor_ref.label("plan_actor_ref"),
                        local_plan.c.request_sha256.label("plan_request_sha256"),
                        local_plan.c.window_start,
                        local_plan.c.window_end,
                        local_plan.c.comparison_start,
                        local_plan.c.comparison_end,
                    )
                    .select_from(
                        local_report_snapshot.join(
                            local_job, local_report_snapshot.c.job_id == local_job.c.job_id
                        ).join(local_plan, local_job.c.plan_id == local_plan.c.plan_id)
                    )
                    .where(local_report_snapshot.c.snapshot_id == snapshot_id)
                )
                .mappings()
                .first()
            )
            if row is None:
                _fail(LocalErrorCode.UNAUTHORIZED, 404)
            assert row is not None
            if (
                row["owner_actor_ref"] != actor.actor_ref
                or row["plan_actor_ref"] != actor.actor_ref
            ):
                _fail(LocalErrorCode.UNAUTHORIZED, 403)
            spec = self._jobs._request(connection, row)
            self._authorize_spec(spec, current)
            digest = local_report_request_sha256(spec)
            if (
                row["snapshot_id"] != snapshot_id
                or row["mode"] != "local_nonformal"
                or row["state"] != "frozen"
                or row["frozen_at_utc"] is None
                or row["published_at_utc"] is None
                or row["publication_receipt_id"] is None
                or row["request_sha256"] != digest
                or row["plan_request_sha256"] != digest
                or row["report_id"] != local_report_identity(digest)
            ):
                _fail(LocalErrorCode.PLAN_STALE)
            _digest(row["publication_receipt_id"])
            _utc(row["frozen_at_utc"])
            _utc(row["published_at_utc"])
            if not row["frozen_at_utc"] <= row["published_at_utc"] <= now:
                _fail(LocalErrorCode.PLAN_STALE)
            return now, row["published_at_utc"]

        def observed(
            connection: Connection, now: datetime, published: datetime
        ) -> _ControlEvent | None:
            rows = (
                connection.execute(
                    select(local_event)
                    .where(
                        or_(
                            local_event.c.event_id == identity,
                            and_(
                                local_event.c.action == action,
                                local_event.c.correlation_id == correlation_id,
                            ),
                        )
                    )
                    .limit(2)
                )
                .mappings()
                .all()
            )
            if not rows:
                return None
            if len(rows) != 1:
                _fail(LocalErrorCode.PLAN_STALE)
            row = rows[0]
            _utc(row["occurred_at_utc"])
            if (
                row["event_id"] != identity
                or row["actor_ref"] != actor.actor_ref
                or row["action"] != action
                or row["object_ref"] != snapshot_id
                or row["safe_code"] is not None
                or row["correlation_id"] != correlation_id
                or not published <= row["occurred_at_utc"] <= now
            ):
                _fail(LocalErrorCode.PLAN_STALE)
            return _ControlEvent(
                row["event_id"],
                row["actor_ref"],
                row["action"],
                row["object_ref"],
                None,
                row["correlation_id"],
                row["occurred_at_utc"],
            )

        def recover(connection: Connection) -> bool | None:
            now, published = authorize(connection)
            durable = observed(connection, now, published)
            if durable is None:
                return None
            if expected is not None and durable != expected:
                _fail(LocalErrorCode.PLAN_STALE)
            return True

        def operation(connection: Connection) -> bool:
            nonlocal expected
            now, published = authorize(connection)
            expected = observed(connection, now, published)
            if expected is not None:
                return True
            expected = _ControlEvent(
                identity, actor.actor_ref, action, snapshot_id, None, correlation_id, now
            )
            self._insert_event(connection, expected)
            return True

        # _write's recovery sentinel is bool, not public None: an unconfirmed
        # INSERT must fail closed rather than resemble a successful void call.
        self._jobs._write(operation, recover)

    def peek_queued_for_preflight(self, now: datetime) -> LocalQueuedPreflight | None:
        if self._authority is None:
            _fail(LocalErrorCode.UNAUTHORIZED, 403)
        _utc(now)
        with self.engine.connect() as connection:
            identity = connection.execute(
                select(local_job.c.job_id)
                .where(and_(local_job.c.state == "queued", local_job.c.stage == "preflight"))
                .order_by(local_job.c.created_at_utc, local_job.c.job_id)
                .limit(1)
            ).scalar_one_or_none()
            if identity is None:
                return None
            job = self._jobs._job(connection, identity)
            plan = self._jobs._load_plan(connection, job.plan_id)
            if now < job.created_at_utc:
                _fail(LocalErrorCode.PLAN_STALE)
            return LocalQueuedPreflight(job, plan, self._jobs._coverage(connection, plan))

    def report_pointer(
        self, spec: LocalReportSpec, actor: Principal
    ) -> LocalReportPointerCandidate:
        if self._authority is None:
            _fail(LocalErrorCode.UNAUTHORIZED, 403)
        current = self._principal(actor.actor_ref)
        self._authorize_spec(spec, actor)
        self._authorize_spec(spec, current)
        report_id = local_report_identity(local_report_request_sha256(spec))
        with self.engine.connect() as connection:
            row = (
                connection.execute(
                    select(
                        local_report_pointer.c.snapshot_id,
                        local_report_pointer.c.revision,
                        local_job.c.actor_ref.label("owner_actor_ref"),
                        local_report_snapshot.c.state.label("snapshot_state"),
                        local_report_pointer.c.publication_receipt_id.label("pointer_receipt_id"),
                        local_report_snapshot.c.publication_receipt_id.label("snapshot_receipt_id"),
                        local_report_snapshot.c.report_id.label("snapshot_report_id"),
                    )
                    .select_from(
                        local_report_pointer.outerjoin(
                            local_report_snapshot,
                            local_report_pointer.c.snapshot_id
                            == local_report_snapshot.c.snapshot_id,
                        ).outerjoin(local_job, local_report_snapshot.c.job_id == local_job.c.job_id)
                    )
                    .where(local_report_pointer.c.report_id == report_id)
                    .limit(1)
                )
                .mappings()
                .first()
            )
            if row is None:
                return LocalReportPointerCandidate(None, 0)
            visible = (
                row["owner_actor_ref"] == current.actor_ref
                and row["snapshot_state"] == "frozen"
                and row["snapshot_report_id"] == report_id
                and row["pointer_receipt_id"] is not None
                and row["pointer_receipt_id"] == row["snapshot_receipt_id"]
            )
            return LocalReportPointerCandidate(
                row["snapshot_id"] if visible else None, row["revision"]
            )

    def _require_unavailable_actor(self, job: LocalJob, plan: LocalPlan) -> None:
        if self._authority is None:
            _fail(LocalErrorCode.UNAUTHORIZED, 403)
        if (
            job.plan_id != plan.plan_id
            or job.actor_ref != plan.actor_ref
            or job.request != plan.request
            or job.policy != plan.policy
        ):
            _fail(LocalErrorCode.PLAN_STALE)
        try:
            actor = self._authority.current_principal(job.actor_ref)
        except LookupError:
            return
        except LocalRepositoryError as error:
            if error.code not in (
                LocalErrorCode.UNAUTHORIZED,
                LocalErrorCode.AUTHENTICATION_REQUIRED,
            ):
                raise
            return
        except SnapshotContractError as error:
            if error.code != "UNAUTHORIZED":
                raise
            return
        if not isinstance(actor, Principal):
            return
        actor.__post_init__()
        if (
            actor.actor_ref == job.actor_ref
            and actor.role is ApplicationRole.ADMINISTRATOR
            and set(job.request.institution_ids) <= set(actor.institution_ids)
        ):
            _fail(LocalErrorCode.PLAN_STALE)

    def reject_unavailable_actor(self, job_id: str, plan_sha256: str, now: datetime) -> LocalJob:
        if self._authority is None:
            _fail(LocalErrorCode.UNAUTHORIZED, 403)
        decode_path_id(job_id)
        _digest(plan_sha256)
        _utc(now)

        def owner(connection: Connection) -> str:
            job = self._jobs._job(connection, job_id)
            plan = self._jobs._load_plan(connection, job.plan_id)
            if plan.plan_sha256 != plan_sha256:
                _fail(LocalErrorCode.PLAN_STALE)
            self._require_unavailable_actor(job, plan)
            return job.actor_ref

        def operation(connection: Connection) -> LocalJob:
            actor_ref = owner(connection)
            return self._jobs._reject_queued_preflight_tx(
                connection, job_id, actor_ref, plan_sha256, LocalErrorCode.UNAUTHORIZED, now
            )

        def readback(connection: Connection) -> LocalJob | None:
            actor_ref = owner(connection)
            return self._jobs._rejected_queued_preflight_readback_tx(
                connection, job_id, actor_ref, plan_sha256, LocalErrorCode.UNAUTHORIZED, now
            )

        return self._jobs._write(operation, readback)

    def _principal(self, actor_ref: str) -> Principal:
        if self._authority is None:
            _fail(LocalErrorCode.UNAUTHORIZED, 403)
        assert self._authority is not None
        actor = self._authority.current_principal(actor_ref)
        actor.__post_init__()
        if actor.actor_ref != actor_ref or actor.role is not ApplicationRole.ADMINISTRATOR:
            _fail(LocalErrorCode.UNAUTHORIZED, 403)
        return actor

    def _authorize_spec(self, spec: LocalReportSpec, actor: Principal) -> None:
        actor.__post_init__()
        PreviewPayload(spec)
        if actor.role is not ApplicationRole.ADMINISTRATOR or not set(spec.institution_ids) <= set(
            actor.institution_ids
        ):
            _fail(LocalErrorCode.UNAUTHORIZED, 403)

    def _chain(self, connection: Connection, request_id: str, now: datetime) -> _Chain:
        rows = (
            connection.execute(
                select(local_event).where(local_event.c.correlation_id == request_id).limit(257)
            )
            .mappings()
            .all()
        )
        if not rows:
            _fail(LocalErrorCode.UNAUTHORIZED, 404)
        return _validate_chain(
            tuple(
                _ControlEvent(
                    r["event_id"],
                    r["actor_ref"],
                    r["action"],
                    r["object_ref"],
                    LocalErrorCode(r["safe_code"]) if r["safe_code"] else None,
                    r["correlation_id"],
                    r["occurred_at_utc"],
                )
                for r in rows
            ),
            now,
        )

    def _header(self, connection: Connection, request_id: str) -> RowMapping | None:
        return (
            connection.execute(
                select(local_control_request).where(
                    local_control_request.c.request_id == request_id
                )
            )
            .mappings()
            .first()
        )

    def _work(self, connection: Connection, chain: _Chain) -> LocalControlWork:
        request = chain.request
        kind = ControlKind(request.action.removeprefix("control_requested_"))
        header = self._header(connection, request.event_id)
        payload: LocalControlPayload
        if kind in (ControlKind.PREVIEW, ControlKind.DIMENSIONS, ControlKind.RETRY_PREVIEW):
            if (
                header is None
                or header["actor_ref"] != request.actor_ref
                or header["kind"] != kind.value
                or header["created_at_utc"] != request.occurred_at_utc
            ):
                _fail(LocalErrorCode.SCHEMA_DRIFT)
            assert header is not None
            if kind is ControlKind.RETRY_PREVIEW:
                payload = RetryPayload(
                    header["prior_attempt_id"],
                    LocalRetryReason(header["retry_reason"]),
                    header["remote_risk_accepted"],
                )
                if payload.attempt_id != request.object_ref:
                    _fail(LocalErrorCode.SCHEMA_DRIFT)
            else:
                rows = (
                    connection.execute(
                        select(local_control_value)
                        .where(
                            and_(
                                local_control_value.c.request_id == request.event_id,
                                local_control_value.c.row_kind != "OPTION",
                            )
                        )
                        .limit(704)
                    )
                    .mappings()
                    .all()
                )
                if len(rows) > 702:
                    _fail(LocalErrorCode.LIMIT_EXCEEDED)
                spec = _spec_from_rows(
                    DateWindow(header["window_start"], header["window_end"]),
                    DateWindow(header["comparison_start"], header["comparison_end"])
                    if header["comparison_start"] is not None
                    else None,
                    tuple(
                        (r["row_kind"], r["dimension"], r["institution_id"], r["value"])
                        for r in rows
                    ),
                )
                payload = (
                    PreviewPayload(spec)
                    if kind is ControlKind.PREVIEW
                    else DimensionsPayload(request.object_ref, spec)
                )
                if kind is ControlKind.PREVIEW and request.object_ref != request.event_id:
                    _fail(LocalErrorCode.SCHEMA_DRIFT)
            if header["payload_sha256"] != _payload_sha256(payload):
                _fail(LocalErrorCode.SCHEMA_DRIFT)
            expiry = header["expires_at_utc"]
        else:
            if header is not None:
                _fail(LocalErrorCode.SCHEMA_DRIFT)
            payload = (
                ReconcilePayload(request.object_ref)
                if kind is ControlKind.RECONCILE_LOCAL
                else ResumePayload(request.object_ref)
            )
            expiry = request.occurred_at_utc + timedelta(seconds=600)
        return LocalControlWork(
            request.event_id, request.actor_ref, payload, request.occurred_at_utc, expiry
        )

    def _authorize_work(
        self, connection: Connection, work: LocalControlWork, actor: Principal
    ) -> None:
        if work.actor_ref != actor.actor_ref:
            _fail(LocalErrorCode.UNAUTHORIZED, 404)
        payload = work.payload
        if isinstance(payload, (PreviewPayload, DimensionsPayload)):
            self._authorize_spec(payload.spec, actor)
            if isinstance(payload, DimensionsPayload):
                plan = self._jobs._load_plan(connection, payload.plan_id)
                self._jobs._authorize(plan, actor)
                if plan.request != payload.spec:
                    _fail(LocalErrorCode.PLAN_STALE)
        elif isinstance(payload, (RetryPayload, ReconcilePayload)):
            attempt = self._jobs._attempt(connection, payload.attempt_id)
            self._jobs._authorize(self._jobs._job(connection, attempt.job_id), actor)
        else:
            self._jobs._authorize(self._jobs._job(connection, payload.job_id), actor)

    def _status(self, connection: Connection, chain: _Chain) -> LocalControlStatus:
        work = self._work(connection, chain)
        payload = work.payload
        state = ControlState.PROCESSING if chain.claim else ControlState.QUEUED
        error = None
        if chain.terminal:
            state = ControlState(chain.terminal.action.removeprefix("control_"))
            error = chain.terminal.safe_code
        elif chain.exhausted:
            state, error = ControlState.UNKNOWN, LocalErrorCode.LIMIT_EXCEEDED
        header = self._header(connection, work.request_id)
        target = None if isinstance(payload, PreviewPayload) else chain.request.object_ref
        return LocalControlStatus(
            work.request_id,
            payload.kind,
            state,
            target,
            header["result_plan_id"] if header else None,
            payload.job_id if isinstance(payload, ResumePayload) else None,
            error,
            work.created_at_utc,
            work.expires_at_utc,
            chain.terminal is not None,
        )

    def _insert_event(self, connection: Connection, event: _ControlEvent) -> None:
        connection.execute(
            local_event.insert().values(
                event_id=event.event_id,
                actor_ref=event.actor_ref,
                action=event.action,
                object_ref=event.object_ref,
                safe_code=event.safe_code.value if event.safe_code else None,
                correlation_id=event.correlation_id,
                occurred_at_utc=event.occurred_at_utc,
            )
        )

    def _pending(self, connection: Connection) -> tuple[str, ...]:
        terminal = local_event.alias("control_terminal")
        # Correlation and closed terminal actions, not timestamp ties, close a request.
        statement = (
            select(local_event.c.event_id)
            .where(
                and_(
                    local_event.c.action.in_(_REQUEST_ACTIONS),
                    ~exists(
                        select(terminal.c.event_id).where(
                            and_(
                                terminal.c.correlation_id == local_event.c.event_id,
                                terminal.c.action.in_(_TERMINAL_ACTIONS),
                            )
                        )
                    ),
                )
            )
            .order_by(local_event.c.occurred_at_utc, local_event.c.event_id)
            .limit(21)
        )
        return tuple(connection.execute(statement).scalars())

    def _submit(
        self, payload: LocalControlPayload, actor: Principal, key: str, correlation_id: str
    ) -> LocalControlStatus:
        decode_path_id(correlation_id)
        identity = _request_id(actor.actor_ref, payload.kind.value, key)
        digest = _payload_sha256(payload)
        now = self._now()
        work = LocalControlWork(
            identity, actor.actor_ref, payload, now, now + timedelta(seconds=600)
        )

        def existing(connection: Connection) -> LocalControlStatus | None:
            if (
                connection.execute(
                    select(local_event.c.event_id).where(local_event.c.event_id == identity)
                ).first()
                is None
            ):
                return None
            chain = self._chain(connection, identity, self._now())
            stored = self._work(connection, chain)
            self._authorize_work(connection, stored, actor)
            if _payload_sha256(stored.payload) != digest:
                _fail(LocalErrorCode.PLAN_STALE)
            return self._status(connection, chain)

        def operation(connection: Connection) -> LocalControlStatus:
            prior = existing(connection)
            if prior is not None:
                return prior
            self._authorize_work(connection, work, actor)
            if len(self._pending(connection)) >= 20:
                _fail(LocalErrorCode.LIMIT_EXCEEDED, 429)
            target = (
                identity
                if isinstance(payload, PreviewPayload)
                else payload.plan_id
                if isinstance(payload, DimensionsPayload)
                else payload.job_id
                if isinstance(payload, ResumePayload)
                else payload.attempt_id
            )
            self._insert_event(
                connection,
                _ControlEvent(
                    identity,
                    actor.actor_ref,
                    "control_requested_" + payload.kind.value,
                    target,
                    None,
                    identity,
                    now,
                ),
            )
            if isinstance(payload, (PreviewPayload, DimensionsPayload, RetryPayload)):
                spec = (
                    payload.spec
                    if isinstance(payload, (PreviewPayload, DimensionsPayload))
                    else None
                )
                connection.execute(
                    local_control_request.insert().values(
                        request_id=identity,
                        kind=payload.kind.value,
                        actor_ref=actor.actor_ref,
                        idempotency_key_sha256=_key_digest(key),
                        payload_sha256=digest,
                        window_start=spec.window.start if spec else None,
                        window_end=spec.window.end if spec else None,
                        comparison_start=spec.comparison_window.start
                        if spec and spec.comparison_window
                        else None,
                        comparison_end=spec.comparison_window.end
                        if spec and spec.comparison_window
                        else None,
                        prior_attempt_id=payload.attempt_id
                        if isinstance(payload, RetryPayload)
                        else None,
                        retry_reason=payload.reason.value
                        if isinstance(payload, RetryPayload)
                        else None,
                        remote_risk_accepted=payload.remote_risk_accepted
                        if isinstance(payload, RetryPayload)
                        else None,
                        created_at_utc=now,
                        expires_at_utc=work.expires_at_utc,
                        result_plan_id=None,
                        result_complete=None,
                        coverage_generation=None,
                        binding_generation=None,
                        artifact_sha256=None,
                        capability_sha256=None,
                        policy_sha256=None,
                        checked_at_utc=None,
                    )
                )
                if spec:
                    for row_kind, dimension, institution, value in _selection_rows(spec):
                        connection.execute(
                            local_control_value.insert().values(
                                request_id=identity,
                                row_kind=row_kind,
                                dimension=dimension,
                                institution_id=institution,
                                value=value,
                            )
                        )
            return self._status(connection, self._chain(connection, identity, now))

        return self._jobs._write(operation, existing)

    def submit_preview(
        self, spec: LocalReportSpec, actor: Principal, key: str, correlation_id: str
    ) -> LocalControlStatus:
        return self._submit(PreviewPayload(spec), actor, key, correlation_id)

    def submit_dimensions(
        self, plan_id: str, actor: Principal, key: str, correlation_id: str
    ) -> LocalControlStatus:
        plan = self.get_plan(plan_id, actor)
        return self._submit(DimensionsPayload(plan_id, plan.request), actor, key, correlation_id)

    def submit_retry(
        self,
        attempt_id: str,
        reason: LocalRetryReason,
        remote_risk_accepted: bool,
        actor: Principal,
        key: str,
        correlation_id: str,
    ) -> LocalControlStatus:
        return self._submit(
            RetryPayload(attempt_id, reason, remote_risk_accepted), actor, key, correlation_id
        )

    def submit_reconcile(
        self, attempt_id: str, actor: Principal, key: str, correlation_id: str
    ) -> LocalControlStatus:
        return self._submit(ReconcilePayload(attempt_id), actor, key, correlation_id)

    def submit_resume(
        self, job_id: str, actor: Principal, key: str, correlation_id: str
    ) -> LocalControlStatus:
        return self._submit(ResumePayload(job_id), actor, key, correlation_id)

    def get_plan(self, plan_id: str, actor: Principal) -> LocalPlan:
        decode_path_id(plan_id)
        with self.engine.connect() as connection:
            plan = self._jobs._load_plan(connection, plan_id)
            self._jobs._authorize(plan, actor)
            return plan

    def get_attempt(self, attempt_id: str, actor: Principal) -> LocalAttempt:
        decode_path_id(attempt_id)
        with self.engine.connect() as connection:
            attempt = self._jobs._attempt(connection, attempt_id)
            self._jobs._authorize(self._jobs._job(connection, attempt.job_id), actor)
            return attempt

    def get_control(self, request_id: str, actor: Principal) -> LocalControlStatus:
        decode_path_id(request_id)
        with self.engine.connect() as connection:
            chain = self._chain(connection, request_id, self._now())
            self._authorize_work(connection, self._work(connection, chain), actor)
            return self._status(connection, chain)

    def _current(self, connection: Connection, claim: LocalControlClaim, now: datetime) -> _Chain:
        claim.__post_init__()
        chain = self._chain(connection, claim.request_id, now)
        if (
            chain.terminal
            or chain.exhausted
            or chain.claim is None
            or chain.claim.event_id != claim.claim_event_id
            or chain.claim.actor_ref != claim.worker_id
            or chain.lease_expires_at_utc != claim.lease_expires_at_utc
            or now >= claim.lease_expires_at_utc
            or now >= self._work(connection, chain).expires_at_utc
        ):
            _fail(LocalErrorCode.LEASE_LOST)
        return chain

    def _eligible_control_actor(
        self, connection: Connection, work: LocalControlWork
    ) -> Principal | None:
        # Only lookup/authorization unavailability skips this request. Keep
        # repository reads and validation outside that catch boundary so their
        # failures cannot be mistaken for revocation (including SQL grant faults).
        try:
            actor = self._principal(work.actor_ref)
        except LookupError:
            return None
        except LocalRepositoryError as error:
            if error.code not in (
                LocalErrorCode.UNAUTHORIZED,
                LocalErrorCode.AUTHENTICATION_REQUIRED,
            ):
                raise
            return None
        except SnapshotContractError as error:
            if error.code != "UNAUTHORIZED":
                raise
            return None
        payload = work.payload
        if isinstance(payload, (PreviewPayload, DimensionsPayload)):
            spec = payload.spec
        elif isinstance(payload, (RetryPayload, ReconcilePayload)):
            attempt = self._jobs._attempt(connection, payload.attempt_id)
            spec = self._jobs._job(connection, attempt.job_id).request
        else:
            spec = self._jobs._job(connection, payload.job_id).request
        if not set(spec.institution_ids) <= set(actor.institution_ids):
            return None
        return actor

    def claim_control(self, worker_id: str, now: datetime) -> LocalControlClaim | None:
        if self._authority is None:
            _fail(LocalErrorCode.UNAUTHORIZED, 403)
        decode_path_id(worker_id)
        _utc(now)
        chosen: list[LocalControlClaim] = []

        def recover(connection: Connection) -> LocalControlClaim | None:
            if not chosen:
                return None
            chain = self._chain(connection, chosen[0].request_id, self._now())
            return (
                chosen[0]
                if chain.claim and chain.claim.event_id == chosen[0].claim_event_id
                else None
            )

        def operation(connection: Connection) -> LocalControlClaim | None:
            identities = self._pending(connection)
            if len(identities) > 20:
                _fail(LocalErrorCode.LIMIT_EXCEEDED)
            chains = [self._chain(connection, identity, now) for identity in identities]
            chains.sort(
                key=lambda chain: (
                    chain.request.action
                    not in (
                        "control_requested_reconcile_local",
                        "control_requested_resume_offline",
                    ),
                    chain.request.occurred_at_utc,
                    chain.request.event_id,
                )
            )
            for chain in chains:
                if chain.exhausted:
                    continue
                work = self._work(connection, chain)
                if chain.lease_expires_at_utc is not None and now < chain.lease_expires_at_utc:
                    continue
                if now >= work.expires_at_utc:
                    # An expired claimed request cannot invent a live owner terminal.
                    if chain.claim is None:
                        self._insert_event(
                            connection,
                            _ControlEvent(
                                _event_id("terminal", work.request_id),
                                worker_id,
                                "control_expired",
                                work.request_id,
                                LocalErrorCode.PLAN_EXPIRED,
                                work.request_id,
                                now,
                            ),
                        )
                    continue
                actor = self._eligible_control_actor(connection, work)
                if actor is None:
                    continue
                self._authorize_work(connection, work, actor)
                identity = _event_id("claim", work.request_id, chain.claim_ordinal + 1)
                self._insert_event(
                    connection,
                    _ControlEvent(
                        identity,
                        worker_id,
                        "control_claimed",
                        work.request_id,
                        None,
                        work.request_id,
                        now,
                    ),
                )
                result = LocalControlClaim(
                    work.request_id, identity, worker_id, now + timedelta(seconds=30)
                )
                chosen[:] = [result]
                return result
            return None

        return self._jobs._write(operation, recover)

    def load_control(self, claim: LocalControlClaim) -> LocalControlWork:
        with self.engine.connect() as connection:
            chain = self._current(connection, claim, self._now())
            work = self._work(connection, chain)
            self._authorize_work(connection, work, self._principal(work.actor_ref))
            return work

    def renew_control(self, claim: LocalControlClaim, now: datetime) -> LocalControlClaim:
        _utc(now)
        identity: list[str] = []
        result = LocalControlClaim(
            claim.request_id, claim.claim_event_id, claim.worker_id, now + timedelta(seconds=30)
        )

        def recover(connection: Connection) -> LocalControlClaim | None:
            if not identity:
                return None
            if (
                connection.execute(
                    select(local_event.c.event_id).where(local_event.c.event_id == identity[0])
                ).first()
                is None
            ):
                return None
            chain = self._chain(connection, claim.request_id, self._now())
            if (
                chain.claim
                and chain.claim.event_id == claim.claim_event_id
                and chain.lease_expires_at_utc == result.lease_expires_at_utc
            ):
                return result
            return None

        def operation(connection: Connection) -> LocalControlClaim:
            chain = self._current(connection, claim, now)
            work = self._work(connection, chain)
            self._authorize_work(connection, work, self._principal(work.actor_ref))
            event_id = _event_id("renew", claim.claim_event_id, chain.renew_ordinal + 1)
            identity[:] = [event_id]
            self._insert_event(
                connection,
                _ControlEvent(
                    event_id,
                    claim.worker_id,
                    "control_renewed",
                    claim.claim_event_id,
                    None,
                    claim.request_id,
                    now,
                ),
            )
            return result

        return self._jobs._write(operation, recover)

    def _terminal(
        self,
        connection: Connection,
        claim: LocalControlClaim,
        state: ControlTerminalState,
        error: LocalErrorCode | None,
        now: datetime,
    ) -> LocalControlStatus:
        self._insert_event(
            connection,
            _ControlEvent(
                _event_id("terminal", claim.request_id),
                claim.worker_id,
                "control_" + state.value,
                claim.claim_event_id,
                error,
                claim.request_id,
                now,
            ),
        )
        return self._status(connection, self._chain(connection, claim.request_id, now))

    def _finished(
        self,
        connection: Connection,
        claim: LocalControlClaim,
        state: ControlTerminalState,
        error: LocalErrorCode | None,
    ) -> LocalControlStatus | None:
        chain = self._chain(connection, claim.request_id, self._now())
        if chain.terminal is None:
            return None
        if (
            chain.terminal.object_ref != claim.claim_event_id
            or chain.terminal.actor_ref != claim.worker_id
            or chain.terminal.action != "control_" + state.value
            or chain.terminal.safe_code != error
        ):
            _fail(LocalErrorCode.LEASE_LOST)
        return self._status(connection, chain)

    def finish_control(
        self, claim: LocalControlClaim, state: ControlTerminalState, error: LocalErrorCode | None
    ) -> LocalControlStatus:
        if (
            not isinstance(state, ControlTerminalState)
            or state
            not in (
                ControlTerminalState.FAILED,
                ControlTerminalState.UNKNOWN,
                ControlTerminalState.EXPIRED,
            )
            or not isinstance(error, LocalErrorCode)
        ):
            _fail(LocalErrorCode.PLAN_STALE)

        def recover(connection: Connection) -> LocalControlStatus | None:
            return self._finished(connection, claim, state, error)

        def operation(connection: Connection) -> LocalControlStatus:
            prior = recover(connection)
            if prior is not None:
                return prior
            now = self._now()
            chain = self._current(connection, claim, now)
            work = self._work(connection, chain)
            self._authorize_work(connection, work, self._principal(work.actor_ref))
            return self._terminal(connection, claim, state, error, now)

        return self._jobs._write(operation, recover)

    def finish_plan(
        self, claim: LocalControlClaim, plan: LocalPlan, options: LocalDimensionOptions | None
    ) -> LocalControlStatus:
        plan.__post_init__()
        option_rows = _option_rows(options.options) if options else ()
        covered = tuple(u.reuse_key.launch_key for u in plan.units if u.input_receipt is not None)
        complete = set(covered) == set(plan.request.launch_keys)
        if options is not None:
            options.__post_init__()
            if (
                options.scope.request != plan.request
                or set(options.covered_units) != set(covered)
                or options.complete != complete
                or tuple(options.scope.receipts)
                != tuple(u.input_receipt for u in plan.units if u.input_receipt is not None)
            ):
                _fail(LocalErrorCode.DIMENSIONS_NOT_READY)

        def recover(connection: Connection) -> LocalControlStatus | None:
            status = self._finished(connection, claim, ControlTerminalState.COMPLETED, None)
            if status is None:
                return None
            header = self._header(connection, claim.request_id)
            if (
                header is None
                or header["result_plan_id"] != plan.plan_id
                or header["result_complete"] is not complete
                or header["policy_sha256"] != local_control_policy_sha256(plan.policy)
                or self._jobs._load_plan(connection, plan.plan_id) != plan
            ):
                _fail(LocalErrorCode.PLAN_STALE)
            assert header is not None
            _validate_result_stamp(header, plan)
            rows = self._stored_option_rows(connection, claim.request_id)
            if rows != option_rows:
                _fail(LocalErrorCode.PLAN_STALE)
            return status

        def operation(connection: Connection) -> LocalControlStatus:
            previous = recover(connection)
            if previous is not None:
                return previous
            now = self._now()
            chain = self._current(connection, claim, now)
            work = self._work(connection, chain)
            actor = self._principal(work.actor_ref)
            self._authorize_work(connection, work, actor)
            self._jobs._authorize(plan, actor)
            payload = work.payload
            if isinstance(payload, (PreviewPayload, DimensionsPayload)):
                if payload.spec != plan.request:
                    _fail(LocalErrorCode.PLAN_STALE)
                if isinstance(payload, DimensionsPayload) and options is None:
                    _fail(LocalErrorCode.DIMENSIONS_NOT_READY)
            elif isinstance(payload, RetryPayload):
                tickets = plan.retry_confirmations
                if (
                    len(tickets) != 1
                    or tickets[0].prior_attempt_id != payload.attempt_id
                    or tickets[0].reason != payload.reason
                    or tickets[0].remote_risk_accepted != payload.remote_risk_accepted
                ):
                    _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
            else:
                _fail(LocalErrorCode.PLAN_STALE)
            if (
                plan.created_at_utc < work.created_at_utc
                or plan.created_at_utc > now
                or local_control_policy_sha256(plan.policy)
                != local_control_policy_sha256(self._policy)
            ):
                _fail(LocalErrorCode.PLAN_STALE)
            self._jobs._save_plan_tx(connection, plan)
            for row_kind, dimension, institution, value in option_rows:
                if institution and institution not in plan.request.institution_ids:
                    _fail(LocalErrorCode.UNAUTHORIZED, 403)
                connection.execute(
                    local_control_value.insert().values(
                        request_id=claim.request_id,
                        row_kind=row_kind,
                        dimension=dimension,
                        institution_id=institution,
                        value=value,
                    )
                )
            connection.execute(
                local_control_request.update()
                .where(local_control_request.c.request_id == claim.request_id)
                .values(
                    result_plan_id=plan.plan_id,
                    result_complete=complete,
                    coverage_generation=plan.coverage_generation,
                    binding_generation=plan.binding_generation,
                    artifact_sha256=plan.artifact_sha256,
                    capability_sha256=plan.capability_sha256,
                    policy_sha256=local_control_policy_sha256(plan.policy),
                    checked_at_utc=now,
                )
            )
            return self._terminal(connection, claim, ControlTerminalState.COMPLETED, None, now)

        return self._jobs._write(operation, recover)

    def _stored_option_rows(self, connection: Connection, request_id: str) -> tuple[_ValueRow, ...]:
        rows = (
            connection.execute(
                select(local_control_value)
                .where(
                    and_(
                        local_control_value.c.request_id == request_id,
                        local_control_value.c.row_kind == "OPTION",
                    )
                )
                .order_by(
                    local_control_value.c.dimension,
                    local_control_value.c.institution_id,
                    local_control_value.c.value,
                )
                .limit(10_001)
            )
            .mappings()
            .all()
        )
        if len(rows) > 10_000:
            _fail(LocalErrorCode.LIMIT_EXCEEDED)
        return tuple((r["row_kind"], r["dimension"], r["institution_id"], r["value"]) for r in rows)

    def get_options(
        self, request_id: str, actor: Principal, page: Pagination
    ) -> LocalDimensionsResult:
        _page(page)
        decode_path_id(request_id)
        with self.engine.connect() as connection:
            chain = self._chain(connection, request_id, self._now())
            work = self._work(connection, chain)
            self._authorize_work(connection, work, actor)
            if not isinstance(work.payload, DimensionsPayload):
                _fail(LocalErrorCode.DIMENSIONS_NOT_READY)
            header = self._header(connection, request_id)
            if (
                chain.terminal is None
                or chain.terminal.action != "control_completed"
                or header is None
                or header["result_plan_id"] is None
            ):
                _fail(LocalErrorCode.DIMENSIONS_NOT_READY)
            assert header is not None
            plan = self._jobs._load_plan(connection, header["result_plan_id"])
            self._jobs._authorize(plan, actor)
            _validate_result_stamp(header, plan)
            rows = self._stored_option_rows(connection, request_id)
            selected = rows[page.offset : page.offset + page.limit]
            options = tuple(
                LocalDimensionOption(
                    LocalDimension(r[1]),
                    r[3],
                    LocalMerchantKey(r[2], r[3]) if r[1] == "merchant" else None,
                )
                for r in selected
            )
            return LocalDimensionsResult(
                request_id,
                work.payload.plan_id,
                plan.plan_id,
                tuple(u.input_receipt.input_version_id for u in plan.units if u.input_receipt),
                LocalPage(options, page.limit, page.offset, page.offset + page.limit < len(rows)),
                tuple(u.reuse_key.launch_key for u in plan.units if u.input_receipt),
                header["result_complete"],
                header["checked_at_utc"],
                plan.expires_at_utc,
            )

    def finish_reconcile(
        self, claim: LocalControlClaim, proof: LocalCleanupProof, actor: Principal
    ) -> LocalControlStatus:
        proof.__post_init__()
        state = (
            ControlTerminalState.RECONCILED
            if proof.containment_verified and proof.active_process_count == 0
            else ControlTerminalState.UNKNOWN
        )
        error = None if state is ControlTerminalState.RECONCILED else LocalErrorCode.CLEANUP_UNKNOWN

        def recover(connection: Connection) -> LocalControlStatus | None:
            status = self._finished(connection, claim, state, error)
            if status is None:
                return None
            if (
                self._jobs._reconciled_attempt_tx(connection, proof.attempt_id, proof, actor)
                is None
            ):
                _fail(LocalErrorCode.COMMIT_UNKNOWN)
            return status

        def operation(connection: Connection) -> LocalControlStatus:
            previous = recover(connection)
            if previous is not None:
                return previous
            now = self._now()
            chain = self._current(connection, claim, now)
            work = self._work(connection, chain)
            current_actor = self._principal(work.actor_ref)
            self._authorize_work(connection, work, current_actor)
            if (
                actor != current_actor
                or not isinstance(work.payload, ReconcilePayload)
                or work.payload.attempt_id != proof.attempt_id
            ):
                _fail(LocalErrorCode.UNAUTHORIZED, 403)
            self._jobs._reconcile_attempt_tx(connection, proof.attempt_id, proof, current_actor)
            return self._terminal(connection, claim, state, error, now)

        return self._jobs._write(operation, recover)

    def claim_offline(self, claim: LocalControlClaim, actor: Principal, now: datetime) -> LocalJob:
        owner = _event_id("offline-owner", claim.claim_event_id)
        expected: list[LocalJob] = []

        def recover(connection: Connection) -> LocalJob | None:
            if not expected:
                return None
            job = expected[0]
            return self._jobs._offline_claim_readback_tx(
                connection, job.job_id, actor, claim.worker_id, owner, job.fencing_token, now
            )

        def operation(connection: Connection) -> LocalJob:
            chain = self._current(connection, claim, now)
            work = self._work(connection, chain)
            current_actor = self._principal(work.actor_ref)
            self._authorize_work(connection, work, current_actor)
            if actor != current_actor or not isinstance(work.payload, ResumePayload):
                _fail(LocalErrorCode.UNAUTHORIZED, 403)
            job = self._jobs._claim_offline_tx(
                connection, work.payload.job_id, current_actor, claim.worker_id, owner, now
            )
            expected[:] = [job]
            return job

        return self._jobs._write(operation, recover)

    def begin_build(
        self, job_id: str, owner_token: str, fencing_token: int, now: datetime
    ) -> datetime:
        def operation(connection: Connection) -> datetime:
            return self._jobs._begin_build_tx(connection, job_id, owner_token, fencing_token, now)

        def recover(connection: Connection) -> datetime | None:
            job = self._jobs._job(connection, job_id)
            if job.owner_token != owner_token or job.fencing_token != fencing_token:
                return None
            return self._jobs._build_started_tx(connection, job_id)

        return self._jobs._write(operation, recover)

    def complete_reused_report(
        self, job_id: str, owner_token: str, fencing_token: int, snapshot_id: str, actor: Principal
    ) -> LocalJob:
        with self._jobs._hold_reuse_completion(
            job_id, owner_token, fencing_token, snapshot_id, actor
        ) as close:

            def recover(connection: Connection) -> LocalJob | None:
                job = self._jobs._job(connection, job_id)
                self._jobs._authorize(job, actor)
                if job.state is not LocalJobState.SUCCEEDED or job.snapshot_id != snapshot_id:
                    return None
                return close(connection)

            return self._jobs._write(close, recover)

    def finish_resume(
        self,
        claim: LocalControlClaim,
        job_id: str,
        actor: Principal,
        owner_token: str | None,
        change: LocalTransition | None,
    ) -> LocalControlStatus:
        if (change is None) != (owner_token is None):
            _fail(LocalErrorCode.LEASE_LOST)
        if change is None:
            with self._jobs._hold_terminal_resume_observation(job_id, actor) as close:
                return self._finish_resume_held(claim, job_id, actor, close, close)
        assert owner_token is not None

        def close_change(connection: Connection) -> LocalJob:
            return self._jobs._transition_tx(connection, job_id, owner_token, change)

        def readback_change(connection: Connection) -> LocalJob | None:
            return self._jobs._transition_readback_tx(connection, job_id, owner_token, change)

        return self._finish_resume_held(claim, job_id, actor, close_change, readback_change)

    def finish_resume_reused(
        self,
        claim: LocalControlClaim,
        job_id: str,
        actor: Principal,
        owner_token: str,
        fencing_token: int,
        snapshot_id: str,
    ) -> LocalControlStatus:
        claim.__post_init__()

        def binding(connection: Connection) -> LocalJob:
            # Also required for replay/readback, where _current deliberately
            # cannot accept a terminal chain or require a still-live lease.
            chain = self._chain(connection, claim.request_id, self._now())
            if (
                chain.claim is None
                or chain.claim.event_id != claim.claim_event_id
                or chain.claim.actor_ref != claim.worker_id
                or chain.lease_expires_at_utc != claim.lease_expires_at_utc
            ):
                _fail(LocalErrorCode.LEASE_LOST)
            work = self._work(connection, chain)
            current_actor = self._principal(work.actor_ref)
            self._authorize_work(connection, work, current_actor)
            if (
                actor != current_actor
                or type(work.payload) is not ResumePayload
                or work.payload.job_id != job_id
            ):
                _fail(LocalErrorCode.UNAUTHORIZED, 403)
            job = self._jobs._job(connection, job_id)
            self._jobs._authorize(job, actor)
            if job.owner_token != owner_token or job.fencing_token != fencing_token:
                _fail(LocalErrorCode.LEASE_LOST)
            if job.cancel_requested:
                _fail(LocalErrorCode.CANCELLED)
            return job

        with self._jobs._hold_reuse_completion(
            job_id, owner_token, fencing_token, snapshot_id, actor
        ) as held_close:

            def close(connection: Connection) -> LocalJob:
                binding(connection)
                return held_close(connection)

            def readback(connection: Connection) -> LocalJob | None:
                job = binding(connection)
                if job.state is not LocalJobState.SUCCEEDED or job.snapshot_id != snapshot_id:
                    return None
                # The succeeded branch only attests the held publication and
                # exact durable association. Never run its mutating branch on
                # the fresh unknown-ACK readback connection.
                return held_close(connection)

            return self._finish_resume_held(claim, job_id, actor, close, readback)

    def _finish_resume_held(
        self,
        claim: LocalControlClaim,
        job_id: str,
        actor: Principal,
        close: Callable[[Connection], LocalJob],
        readback: Callable[[Connection], LocalJob | None],
    ) -> LocalControlStatus:
        def recover(connection: Connection) -> LocalControlStatus | None:
            status = self._finished(connection, claim, ControlTerminalState.COMPLETED, None)
            if status is None:
                return None
            job = readback(connection)
            if job is None:
                _fail(LocalErrorCode.COMMIT_UNKNOWN)
            assert job is not None
            self._jobs._authorize(job, actor)
            if job.state not in (
                LocalJobState.SUCCEEDED,
                LocalJobState.CANCELLED,
                LocalJobState.FAILED,
            ):
                _fail(LocalErrorCode.COMMIT_UNKNOWN)
            return status

        def operation(connection: Connection) -> LocalControlStatus:
            previous = recover(connection)
            if previous is not None:
                return previous
            now = self._now()
            chain = self._current(connection, claim, now)
            work = self._work(connection, chain)
            current_actor = self._principal(work.actor_ref)
            self._authorize_work(connection, work, current_actor)
            if (
                actor != current_actor
                or not isinstance(work.payload, ResumePayload)
                or work.payload.job_id != job_id
            ):
                _fail(LocalErrorCode.UNAUTHORIZED, 403)
            job = close(connection)
            if job.state not in (
                LocalJobState.SUCCEEDED,
                LocalJobState.CANCELLED,
                LocalJobState.FAILED,
            ):
                _fail(LocalErrorCode.COMMIT_UNKNOWN)
            return self._terminal(connection, claim, ControlTerminalState.COMPLETED, None, now)

        return self._jobs._write(operation, recover)

    def list_jobs(self, actor: Principal, page: Pagination) -> LocalPage[LocalJobSummary]:
        _page(page)
        actor.__post_init__()
        if actor.role is not ApplicationRole.ADMINISTRATOR:
            _fail(LocalErrorCode.UNAUTHORIZED, 403)
        from cardbi.local_validation.schema import local_job_unit

        excluded = exists(
            select(local_job_unit.c.unit_id).where(
                and_(
                    local_job_unit.c.plan_id == local_job.c.plan_id,
                    local_job_unit.c.institution_id.not_in(actor.institution_ids),
                )
            )
        )
        with self.engine.connect() as connection:
            identities = tuple(
                connection.execute(
                    select(local_job.c.job_id)
                    .where(and_(local_job.c.actor_ref == actor.actor_ref, ~excluded))
                    .order_by(local_job.c.created_at_utc.desc(), local_job.c.job_id.desc())
                    .limit(page.limit + 1)
                    .offset(page.offset)
                ).scalars()
            )
            jobs = tuple(
                self._jobs._job(connection, identity) for identity in identities[: page.limit]
            )
            for job in jobs:
                self._jobs._authorize(job, actor)
            return LocalPage(
                tuple(
                    LocalJobSummary(
                        j.job_id,
                        j.plan_id,
                        j.state,
                        j.stage,
                        j.created_at_utc,
                        j.request.window,
                        j.request.comparison_window,
                        j.request.institution_ids,
                        all(u.input_receipt is not None for u in j.units),
                        j.cancel_requested,
                        j.safe_error,
                        j.snapshot_id,
                    )
                    for j in jobs
                ),
                page.limit,
                page.offset,
                len(identities) > page.limit,
            )

    def reuse_candidates(
        self, spec: LocalReportSpec, actor: Principal, page: Pagination
    ) -> LocalPage[LocalInputReceipt]:
        _page(page)
        self._authorize_spec(spec, actor)
        from sqlalchemy import or_

        conditions = tuple(
            and_(
                local_input_version.c.mode == key.mode.value,
                local_input_version.c.source == key.source,
                local_input_version.c.institution_id == key.institution_id,
                local_input_version.c.business_date == key.business_date,
            )
            for key in spec.launch_keys
        )
        with self.engine.connect() as connection:
            identities = tuple(
                connection.execute(
                    select(local_input_version.c.input_version_id)
                    .where(or_(*conditions))
                    .order_by(
                        local_input_version.c.committed_at_utc.desc(),
                        local_input_version.c.input_version_id.desc(),
                    )
                    .limit(page.limit + 1)
                    .offset(page.offset)
                ).scalars()
            )
            receipts = tuple(
                self._jobs._receipt(connection, identity) for identity in identities[: page.limit]
            )
            return LocalPage(receipts, page.limit, page.offset, len(identities) > page.limit)

    def coverage(self, spec: LocalReportSpec, actor: Principal) -> LocalCoverage:
        self._authorize_spec(spec, actor)
        units: list[LocalCoverageUnit] = []
        evidence: list[object] = []
        with self.engine.connect() as connection:
            for key in spec.launch_keys:
                row = (
                    connection.execute(
                        select(local_source_unit).where(
                            local_source_unit.c.source_unit_id == _source_id(key)
                        )
                    )
                    .mappings()
                    .first()
                )
                input_id = connection.execute(
                    select(local_input_version.c.input_version_id)
                    .where(
                        and_(
                            local_input_version.c.mode == key.mode.value,
                            local_input_version.c.source == key.source,
                            local_input_version.c.institution_id == key.institution_id,
                            local_input_version.c.business_date == key.business_date,
                        )
                    )
                    .order_by(
                        local_input_version.c.committed_at_utc.desc(),
                        local_input_version.c.input_version_id.desc(),
                    )
                    .limit(1)
                ).scalar_one_or_none()
                receipt = self._jobs._receipt(connection, input_id) if input_id else None
                attempt_id = row["active_attempt_id"] if row else None
                active = attempt_id is not None
                if not active:
                    attempt_id = connection.execute(
                        select(local_source_attempt.c.attempt_id)
                        .where(local_source_attempt.c.source_unit_id == _source_id(key))
                        .order_by(local_source_attempt.c.ordinal.desc())
                        .limit(1)
                    ).scalar_one_or_none()
                attempt = self._jobs._attempt(connection, attempt_id) if attempt_id else None
                state = _coverage_state(
                    receipt.committed_at_utc if receipt else None,
                    attempt.state if attempt else None,
                    row is not None,
                    self._now(),
                    self._policy,
                    active=active,
                    reserved_at=attempt.reserved_at_utc if attempt else None,
                    key=key,
                )
                units.append(
                    LocalCoverageUnit(
                        key, receipt, attempt_id, attempt.job_id if attempt else None, state
                    )
                )
                evidence.append(
                    [
                        _source_id(key),
                        row["generation"] if row else None,
                        active,
                        attempt_id,
                        attempt.state.value if attempt else None,
                        attempt.reserved_at_utc.isoformat()
                        if attempt and attempt.reserved_at_utc
                        else None,
                        input_id,
                    ]
                )
        generation = sha256(json.dumps(evidence, separators=(",", ":")).encode()).hexdigest()
        return LocalCoverage(tuple(units), generation, self._now())
